#!/usr/bin/env python3
# coding: utf-8
"""World of Tanks Havok 2020.2: lossless raw inspection and read-only compressed mesh OBJ extraction.

Decodes section-packed (11/11/10) and shared (21/21/22) vertices and primitive quads.
Does not reconstruct BVH, materials, or write edited Havok files.
Requires the accompanying `wot_havok_scanner.py` and `havok_stage3_graph.py` modules.
"""
import argparse
import csv
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import traceback

from . import wot_havok_scanner as hv
from .havok_stage3_graph import decode, iter_sources

MAX_ARRAY_ELEMENTS = 3_000_000


def u_array(blob, info, expected_stride, signed=False):
    if info['stride_bytes'] != expected_stride:
        raise ValueError('ITEM %d unexpected stride %r, expected %d' % (info['index'], info['stride_bytes'], expected_stride))
    count = info['count']
    if count > MAX_ARRAY_ELEMENTS or not info['estimated_within_DATA']:
        raise ValueError('ITEM %d count out of bounds %r' % (info['index'], count))
    start = info['data_offset_absolute']; end=start+expected_stride*count
    raw=blob[start:end]
    if len(raw)!=expected_stride*count:raise ValueError('short array')
    if expected_stride==1:return list(raw)
    fmt={2:'H',4:'I',8:'Q'}[expected_stride]
    if signed:fmt=fmt.lower()
    return [x[0] for x in struct.iter_unpack('<'+fmt,raw)]


def vertex_shared(v, amin, amax):
    # 21/21/22 quantization. Axis order is x (LSBs), y, z (MSBs).
    qx=v&0x1fffff; qy=(v>>21)&0x1fffff; qz=(v>>42)&0x3fffff
    return (amin[0]+(amax[0]-amin[0])*(qx/0x1fffff),
            amin[1]+(amax[1]-amin[1])*(qy/0x1fffff),
            amin[2]+(amax[2]-amin[2])*(qz/0x3fffff))


def vertex_packed(v, codec):
    return (codec[0]+(v&0x7ff)*codec[3],
            codec[1]+((v>>11)&0x7ff)*codec[4],
            codec[2]+((v>>22)&0x3ff)*codec[5])


def get_decoded_item(blob, item, types, dbounds):
    if not item['estimated_within_DATA']:
        raise ValueError('ITEM %d lies outside DATA' % item['index'])
    t=types[item['type_index']]
    count=item['count'];stride=item['stride_bytes']
    if not isinstance(stride,int) or stride<=0 or count>100_000:
        raise ValueError('Invalid typed ITEM stride/count')
    return [decode(blob,item['data_offset_absolute']+j*stride,t,types,dbounds) for j in range(count)]


def check_bound(pos, amin,amax, eps=0.02):
    return all(amin[k]-eps <= pos[k] <= amax[k]+eps for k in range(3))


def process_file(blob, name, outfolder, export_obj=True, blender_axes=False, max_meshes=15000):
    sections=hv.get_sections(blob); smap={s['tag']:s for s in sections}
    types,typemeta=hv.parse_types(blob,smap)
    items=hv.parse_items(blob,smap,types)
    dbounds=(smap['DATA']['payload_offset'],smap['DATA']['end_offset'])
    stat=Counter();meshes=[];issues=[]; geom=[]
    item_cache={}
    def at(idx):
        if idx==0:return []
        if not 0<idx<len(items):raise ValueError('invalid ITEM reference %r' % idx)
        if idx not in item_cache:item_cache[idx]=get_decoded_item(blob,items[idx],types,dbounds)
        return item_cache[idx]
    def raw(idx,typ):
        if idx==0:return []
        if not 0<idx<len(items):raise ValueError('invalid ITEM reference %r' % idx)
        return u_array(blob,items[idx],typ)
    def index(v):
        return int(v.get('item_ref',0))
    shape_index_by_data={}
    for item in items[1:]:
        if item['type']=='hknpCompressedMeshShape':
            for si,ent in enumerate(at(item['index'])):
                try:di=index(ent['data'])
                except (KeyError,ValueError,TypeError):continue
                shape_index_by_data.setdefault(di,[]).append((item['index'],si,ent))
    for item in items[1:]:
        if item['type']!='hknpCompressedMeshShapeData':continue
        for mesh_idx,entity in enumerate(at(item['index'])):
            if len(meshes)>=max_meshes:raise ValueError('max mesh limit')
            result={'file':name,'data_item':item['index'],'element':mesh_idx,'shape_items':[], 'sections':0,
                    'primitive_quads':0,'triangles':0,'vertices':0,'out_of_bounds_vertices':0,
                    'invalid_primitives':0,'mismatched_triangles':False,'special_sections_skipped':0,'sentinel_primitives_skipped':0,'issues':[]}
            refs=shape_index_by_data.get(item['index'],[])
            shapes=[ent for idx,k,ent in refs]
            result['shape_items']=[idx for idx,k,_ in refs]
            try:
                mt=entity['meshTree']
                domain=mt['domain']; amin=domain['min'];amax=domain['max']
                secidx=index(mt['sections']);priidx=index(mt['primitives']);paiidx=index(mt['packedVertices']);
                shridx=index(mt['sharedVertices']);sixidx=index(mt['sharedVerticesIndex'])
                secs=at(secidx);prim=raw(priidx,4);packed=raw(paiidx,4);shared=raw(shridx,8);share_indices=raw(sixidx,2)
                # Primitive payload is four u8 indices (one triangle if d==c, otherwise a quad).
                result['sections']=len(secs);result['primitive_quads']=len(prim)
                vertices=[];faces=[]
                for sect_no,s in enumerate(secs):
                    if not isinstance(s,dict) or 'codecParms' not in s:
                        raise ValueError('invalid decoded hkcdStaticMeshTree::Section')
                    # flags=1 in observed WoT files identifies a special
                    # non-triangle section when the owning shape says
                    # numTriangles=0. It must not be treated as vertex indices.
                    expected_triangles=[ent.get('numTriangles') for ent in shapes if isinstance(ent.get('numTriangles'),int)]
                    if s.get('flags',0)!=0:
                        if expected_triangles and all(n==0 for n in expected_triangles):
                            result['special_sections_skipped']+=1
                            continue
                        raise ValueError('Unresolved section flags=%r with shape numTriangles=%r'%(s.get('flags'),expected_triangles))
                    codec=s['codecParms']; locpacked=s['firstPackedVertexIndex']; locshared=s['firstSharedVertexIndex']
                    numpacked=s['numPackedVertices'];pfirst=s['firstPrimitiveIndex'];pcount=s['numPrimitives']
                    if not isinstance(locpacked,int) or not isinstance(locshared,int):raise ValueError('section offsets not int')
                    if pfirst+pcount>len(prim) or locpacked+numpacked>len(packed):
                        raise ValueError('section arrays out of range')
                    vertex_lookup={}
                    def vpoint(local):
                        if local in vertex_lookup:return vertex_lookup[local]
                        if local<numpacked:
                            v=vertex_packed(packed[locpacked+local],codec)
                        else:
                            si=locshared+(local-numpacked)
                            if si<0 or si>=len(share_indices):raise ValueError('section shared vertex index out of range')
                            gi=share_indices[si]
                            if gi>=len(shared):raise ValueError('global shared vertex index out of range')
                            v=vertex_shared(shared[gi],amin,amax)
                        if not all(math.isfinite(x) for x in v):raise ValueError('nonfinite vertex')
                        if not check_bound(v,amin,amax):result['out_of_bounds_vertices']+=1
                        vertex_lookup[local]=len(vertices)
                        vertices.append(v)
                        return vertex_lookup[local]
                    for pr in prim[pfirst:pfirst+pcount]:
                        if pr==0xADDEADDE:
                            # In-range tombstone; skipping matches the shape's
                            # actual triangle count in the verified WoT samples.
                            result['sentinel_primitives_skipped']+=1
                            continue
                        locs=[pr&255,(pr>>8)&255,(pr>>16)&255,(pr>>24)&255]
                        try:
                            a,b,c,d=(vpoint(v) for v in locs)
                        except ValueError as ex:
                            result['invalid_primitives']+=1
                            if len(result['issues'])<5:result['issues'].append(str(ex))
                            continue
                        # Havok quads split into 2 triangles; degenerate final index denotes triangle.
                        if len({a,b,c})==3:faces.append((a,b,c))
                        if d!=c and len({a,c,d})==3:faces.append((a,c,d))
                result['vertices']=len(vertices);result['triangles']=len(faces)
                expected=[int(s.get('numTriangles')) for s in shapes if isinstance(s.get('numTriangles'),int)]
                if expected and not all(x==len(faces) for x in expected):
                    result['mismatched_triangles']=True
                    result['issues'].append('Shape header numTriangles=%r, generated=%d'%(expected,len(faces)))
                result['domain']={'min':amin[:3],'max':amax[:3]}
                if vertices:
                    bb_min=[min(p[k] for p in vertices) for k in range(3)]
                    bb_max=[max(p[k] for p in vertices) for k in range(3)]
                    result['extracted_bounds']={'min':bb_min,'max':bb_max}
                if faces and export_obj:
                    # Unique output name is per-file path hash + ITEM index. OBJ may be opened directly in Blender.
                    short=hashlib.sha256(name.encode('utf-8')).hexdigest()[:10]
                    filename=re.sub('[^A-Za-z0-9_-]','_',Path(name.split(' :: ')[-1]).stem)[:50]
                    dest=outfolder/'meshes'/('%s_%s_item%d_%d.obj'%(filename,short,item['index'],mesh_idx))
                    dest.parent.mkdir(parents=True,exist_ok=True)
                    with dest.open('w',encoding='ascii') as f:
                        f.write('# WoT Havok 2020 compressed collision mesh; NO material/BVH; coordinates are %s\n'%('Blender XYZ' if blender_axes else 'Havok XYZ (Y-up)'))
                        f.write('o HavokCompressedMesh_ITEM%d\n'%item['index'])
                        for x,y,z in vertices:
                            if blender_axes: x,y,z=x,-z,y
                            f.write('v %.9g %.9g %.9g\n'%(x,y,z))
                        for x,y,z in faces:f.write('f %d %d %d\n'%(x+1,y+1,z+1))
                    result['obj']=str(dest.relative_to(outfolder))
                stat.update({'compressed_data_objects':1,'sections':len(secs),'triangles':len(faces),
                             'out_of_bounds_vertices':result['out_of_bounds_vertices'],
                             'invalid_primitives':result['invalid_primitives'],
                             'mismatched_triangles':int(result['mismatched_triangles'])})
            except Exception as ex:
                result['issues'].append('Exception: '+repr(ex))
                stat['mesh_errors']+=1
            meshes.append(result)
    return {'name':name,'bytes':len(blob),'sha256':hashlib.sha256(blob).hexdigest(),
            'sdk':blob[smap['SDKV']['payload_offset']:smap['SDKV']['end_offset']].decode('ascii','replace'),
            'number_of_items':len(items), 'meshes':meshes,'stats':dict(stat),
            'limitations':['OBJ is a geometry view only; original Havok contains more metadata',
                          'No BVH reconstruction, serializer or modified Havok export',
                          'Decoded primitive winding and quantization are checked numerically, not game tested']}


def main():
    p=argparse.ArgumentParser(description='WoT Havok compressed mesh OBJ extractor (read only)')
    p.add_argument('--input',required=True,help='Havok_Asama2.zip, .havok file, .pkg, or WoT root folder')
    p.add_argument('--out',default='havok_asama4')
    p.add_argument('--limit',type=int,default=50,help='max files to inspect, 0 for all')
    p.add_argument('--max-file-mb',type=int,default=32)
    p.add_argument('--max-meshes',type=int,default=15000)
    p.add_argument('--blender-axes',action='store_true',help='rotate native XYZ into Blender XYZ = x,-z,y')
    p.add_argument('--no-obj',action='store_true',help='metadata report only, no OBJ files')
    a=p.parse_args();dest=Path(a.out);dest.mkdir(exist_ok=True,parents=True)
    records=[];errors=[];totals=Counter()
    with (dest/'meshes_report.jsonl').open('w',encoding='utf8') as out:
        for i,(name,blob) in enumerate(iter_sources(a.input,a.limit,a.max_file_mb),1):
            try:
                r=process_file(blob,name,dest,not a.no_obj,a.blender_axes,a.max_meshes)
                records.append({k:v for k,v in r.items() if k!='meshes'})
                totals.update(r['stats']);totals['files_parsed']+=1
                out.write(json.dumps(r,ensure_ascii=False,allow_nan=False)+'\n')
                print('[%d] %s: %s'%(i,name,r['stats']),flush=True)
            except Exception as e:
                errors.append({'file':name,'error':repr(e)})
                print('[ERROR]',name,repr(e),flush=True)
    # Lightweight spreadsheet-friendly quality report, kept separate from the full JSONL graph.
    with (dest/'mesh_audit.csv').open('w',newline='',encoding='utf-8-sig') as csvfile:
        writer=csv.writer(csvfile)
        writer.writerow(['file','data_item','element','sections','primitive_quads','vertices','triangles',
                         'out_of_bounds_vertices','invalid_primitives','mismatched_triangles','obj','issues'])
        for src in (dest/'meshes_report.jsonl').open(encoding='utf8'):
            item=json.loads(src)
            for mesh in item['meshes']:
                writer.writerow([item['name'],mesh['data_item'],mesh['element'],mesh['sections'],
                                 mesh['primitive_quads'],mesh['vertices'],mesh['triangles'],
                                 mesh['out_of_bounds_vertices'],mesh['invalid_primitives'],
                                 mesh['mismatched_triangles'],mesh.get('obj',''),' ; '.join(mesh['issues'])])
    summary={'input':a.input,'parsed_files':len(records),'errors':errors,'totals':dict(totals),
             'samples':records,'note':'Read-only. OBJ mesh exports are NOT round-trip Havok exports.'}
    (dest/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf8')
    print('Done:',len(records),'files; meshes:',totals['compressed_data_objects'],'triangles:',totals['triangles'], 'errors:',len(errors),'|',dest)

if __name__=='__main__':main()
