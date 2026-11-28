#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WoT Havok 2020.2 fixed-layout compressed vertex codec and byte-preserving experiment.

Commands:
  inspect    a Havok file, identify DATA item/section coordinate storage
  roundtrip  integer bit-field decoder/encoder identity, no physical rewrites
  patch      EXPERIMENTAL edits to individual vertex slots (BVH NOT refitted)
  verify     authoritatively check only declared bytes differ

Python 3.9+ stdlib. Requires the neighboring scanner, stage3, stage4 modules.
All offsets, ranges, and type definitions resolved from file, not hardcoded.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import struct
import sys
from collections import Counter

from . import wot_havok_scanner as hv
from .havok_stage3_graph import decode, iter_sources
from .havok_stage4_mesh import get_decoded_item, vertex_packed, vertex_shared, process_file

VERSION='6.2.0'
QMAX_PACKED=(2047,2047,1023)
QMAX_SHARED=(2097151,2097151,4194303)

class FormatError(Exception): pass

def sha(b):return hashlib.sha256(b).hexdigest()
def pack_bits(q,bits):
    if len(q)!=len(bits):raise FormatError('Wrong component count')
    shift=0;v=0
    for n,sz in zip(q,bits):
        if not isinstance(n,int) or isinstance(n,bool) or not 0<=n<(1<<sz):
            raise FormatError('Quantized component %r does not fit %d bits' %(n,sz))
        v|=n<<shift;shift+=sz
    return v

def unpack_packed(v):return (v&2047,(v>>11)&2047,(v>>22)&1023)
def unpack_shared(v):return (v&2097151,(v>>21)&2097151,(v>>42)&4194303)
def pack_packed(q):return pack_bits(q,(11,11,10))
def pack_shared(q):return pack_bits(q,(21,21,22))

def parse_file(blob):
    sections=hv.get_sections(blob); sm={s['tag']:s for s in sections}
    for k in ('TAG0','SDKV','DATA','TYPE','INDX','ITEM'):
        if k not in sm:raise FormatError('Missing '+k)
    types,_=hv.parse_types(blob,sm);items=hv.parse_items(blob,sm,types)
    bounds=(sm['DATA']['payload_offset'],sm['DATA']['end_offset'])
    return sm,types,items,bounds

class MeshReader:
    def __init__(self,b):
        self.b=b
        self.sections,self.types,self.items,self.bounds=parse_file(b)
        self.cache={}
    def item(self,idx):
        if not isinstance(idx,int) or idx<=0 or idx>=len(self.items):
            raise FormatError('Out-of-range ITEM reference %r' %idx)
        it=self.items[idx]
        if not it['estimated_within_DATA']:raise FormatError('ITEM outside DATA %d'%idx)
        return it
    def read(self,idx):
        if idx==0:return []
        if idx not in self.cache:
            it=self.item(idx)
            self.cache[idx]=get_decoded_item(self.b,it,self.types,self.bounds)
        return self.cache[idx]
    def ref(self,obj,label):
        if not isinstance(obj,dict) or label not in obj or not isinstance(obj[label],dict):
            raise FormatError('Missing reference '+label)
        r=obj[label].get('item_ref')
        if not isinstance(r,int):raise FormatError('Invalid ITEM ref '+label)
        return r
    def array(self,idx,stride):
        if not idx:return []
        it=self.item(idx)
        if it['stride_bytes']!=stride:raise FormatError('ITEM %d stride %s != %d'% (idx,it['stride_bytes'],stride))
        if it['count']>5_000_000:raise FormatError('Excessively large array')
        off=it['data_offset_absolute'];end=off+it['count']*stride
        if off<self.bounds[0] or end>self.bounds[1]:raise FormatError('Array outside DATA')
        return [v[0] for v in struct.iter_unpack('<'+{2:'H',4:'I',8:'Q'}[stride],self.b[off:end])]
    def meshes(self):
        for it in self.items[1:]:
            if it['type']!='hknpCompressedMeshShapeData':continue
            for elem,entity in enumerate(self.read(it['index'])):
                if not isinstance(entity,dict) or not isinstance(entity.get('meshTree'),dict):continue
                tree=entity['meshTree'];domain=tree['domain']
                r={k:self.ref(tree,k) for k in ('sections','primitives','packedVertices','sharedVertices','sharedVerticesIndex')}
                secs=self.read(r['sections']) if r['sections'] else []
                yield {'data_item':it['index'],'element':elem,'tree':tree,'domain':domain,'refs':r,'sections':secs}
    def slots(self,mesh,section_no,limit=0):
        if not 0<=section_no<len(mesh['sections']):raise FormatError('Section out of range')
        sect=mesh['sections'][section_no]
        if not isinstance(sect,dict):raise FormatError('Bad section')
        # WoT contains valid sections with flags=1 where the ordinary vertex-index
        # mapping does not apply. They MUST NOT be treated as normal mesh vertices.
        if sect.get('flags',0)!=0:
            raise FormatError('Unsupported section encoding flags=%s (raw bytes preserved)' % sect.get('flags'))
        refs=mesh['refs'];pri=self.array(refs['primitives'],4)
        packed_it=self.item(refs['packedVertices']) if refs['packedVertices'] else None
        shared_it=self.item(refs['sharedVertices']) if refs['sharedVertices'] else None
        si=self.array(refs['sharedVerticesIndex'],2)
        first_pr=sect['firstPrimitiveIndex'];np=sect['numPrimitives']
        fp=sect['firstPackedVertexIndex'];npacked=sect['numPackedVertices'];fs=sect['firstSharedVertexIndex']
        if any(not isinstance(x,int) or x<0 for x in (first_pr,np,fp,npacked,fs)):
            raise FormatError('Invalid section ranges')
        if first_pr+np>len(pri):raise FormatError('Primitive range exceeds ITEM')
        if npacked and (not packed_it or fp+npacked>packed_it['count']):
            raise FormatError('Packed vertex range exceeds ITEM')
        codec=sect['codecParms']
        if len(codec)<6:
            raise FormatError('Invalid codec parameter count')
        used=set()
        for v in pri[first_pr:first_pr+np]:
            if v==0xADDEADDE:
                # 0xADDEADDE is a tombstone/unused primitive in observed WoT
                # models. The stored triangle count matches exactly after skip.
                # Keep the raw u32 untouched; do NOT re-index/remove the record.
                continue
            used.update((v&255,(v>>8)&255,(v>>16)&255,(v>>24)&255))
        if limit:used=set(sorted(used)[:limit])
        if used and npacked and any(not math.isfinite(float(x)) for x in codec[:6]):
            raise FormatError('Nonfinite codec parameters on nonempty primitive section')
        for loc in sorted(used):
            if loc<npacked:
                index=fp+loc;off=packed_it['data_offset_absolute']+4*index
                raw=struct.unpack_from('<I',self.b,off)[0]
                q=unpack_packed(raw);coord=vertex_packed(raw,codec)
                yield {'local':loc,'kind':'packed','ref_item':refs['packedVertices'],
                       'index':index,'byte_offset':off,'raw':raw,'q':q,'coordinate':coord,
                       'codecs':tuple(codec[:6]),'maxq':QMAX_PACKED,'section':section_no}
            else:
                sri=fs+(loc-npacked)
                if sri>=len(si):raise FormatError('Shared-local index outside ITEM')
                if not shared_it:raise FormatError('Shared vertices are missing')
                index=si[sri]
                if index>=shared_it['count']:raise FormatError('Shared-global index outside ITEM')
                off=shared_it['data_offset_absolute']+8*index
                raw=struct.unpack_from('<Q',self.b,off)[0]
                q=unpack_shared(raw)
                amin=mesh['domain']['min'];amax=mesh['domain']['max']
                coord=vertex_shared(raw,amin,amax)
                yield {'local':loc,'kind':'shared','ref_item':refs['sharedVertices'],
                       'index':index,'shared_lookup_index':sri,'byte_offset':off,
                       'raw':raw,'q':q,'coordinate':coord,'domain_min':tuple(amin[:3]),
                       'domain_max':tuple(amax[:3]),'maxq':QMAX_SHARED,'section':section_no}

def json_slot(slot):
    return {k:(list(v) if isinstance(v,tuple) else v) for k,v in slot.items()}

def all_meshes_with_slots(reader):
    for mesh in reader.meshes():
        info={'data_item':mesh['data_item'],'element':mesh['element'],
              'section_count':len(mesh['sections']),'refs':mesh['refs'],'sections':[]}
        for i in range(len(mesh['sections'])):
            sl=list(reader.slots(mesh,i))
            info['sections'].append({'index':i,'referenced_vertex_slots':len(sl),'packed_slots':sum(s['kind']=='packed' for s in sl),
                                     'shared_slots':sum(s['kind']=='shared' for s in sl),
                                     'samples':[json_slot(x) for x in sl[:5]]})
        yield info

def get_mesh(reader,idx,elem):
    matches=[m for m in reader.meshes() if m['data_item']==idx and m['element']==elem]
    if len(matches)!=1:raise FormatError('No unique compressed mesh ITEM %d element %d'%(idx,elem))
    return matches[0]

def get_slot(reader,mesh,section,local):
    sl=[s for s in reader.slots(mesh,section) if s['local']==local]
    if len(sl)!=1:raise FormatError('Vertex %d not referenced by any section primitive'%local)
    return sl[0]

def q_from_coord(pos,old):
    if not isinstance(pos,(list,tuple)) or len(pos)!=3:raise FormatError('Coordinate must have 3 floats')
    coord=[]
    for v in pos:
        v=float(v)
        if not math.isfinite(v):raise FormatError('Nonfinite vertex coordinate')
        coord.append(v)
    q=[]
    for k,v in enumerate(coord):
        if old['kind']=='packed':
            base,delta=old['codecs'][k],old['codecs'][3+k]
            if delta<0:raise FormatError('Negative packed codec scale')
            if delta==0:
                if abs(v-base)>1e-7:raise FormatError('Fixed coordinate axis cannot change (codec scale=0)')
                quant=old['q'][k]
            else:quant=(v-base)/delta
        else:
            lo,hi=old['domain_min'][k],old['domain_max'][k]
            if hi<lo:raise FormatError('Invalid domain extent')
            if hi==lo:
                if abs(v-lo)>1e-7:raise FormatError('Fixed shared domain axis cannot change')
                quant=old['q'][k]
            else:quant=(v-lo)/(hi-lo)*old['maxq'][k]
        if not math.isfinite(quant) or quant<-1e-6 or quant>old['maxq'][k]+1e-6:
            raise FormatError('Coordinate %s outside representable range on axis %d' % (v,k))
        quant=round(quant)
        if not 0<=quant<=old['maxq'][k]:raise FormatError('Coordinate quantization overflow')
        q.append(quant)
    return tuple(q)

def coord_from_q(q,slot):
    raw=pack_packed(q) if slot['kind']=='packed' else pack_shared(q)
    if slot['kind']=='packed':return tuple(vertex_packed(raw,slot['codecs']))
    return tuple(vertex_shared(raw,slot['domain_min'],slot['domain_max']))

def parse_patch_doc(doc):
    if not isinstance(doc,dict) or not isinstance(doc.get('edits'),list) or not doc['edits']:
        raise FormatError('Patch JSON: expected {"edits": [...]}')
    return doc

def audit_geometry(blob,name='test'):
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as td:
        report=process_file(blob,name,Path(td),export_obj=False)
        # stage4 returns dict: {meshes, stats, issues}
        return report

def assert_same_container(old,new):
    if len(old)!=len(new):raise FormatError('File length changed')
    a,at,ai,_=parse_file(old);b,bt,bi,_=parse_file(new)
    for k in ('SDKV','TYPE','INDX'):
        sa=a[k];sb=b[k]
        if old[sa['header_offset']:sa['end_offset']]!=new[sb['header_offset']:sb['end_offset']]:
            raise FormatError('Protected %s bytes modified'%k)
    for k in ('DATA','TAG0'):
        if a[k]['payload_bytes']!=b[k]['payload_bytes']:raise FormatError('Section length changed')
    if len(ai)!=len(bi) or len(at)!=len(bt):raise FormatError('ITEM/TYPE length changed')

def cmd_inspect(args):
    b=Path(args.input).read_bytes();reader=MeshReader(b)
    rows=list(all_meshes_with_slots(reader))
    result={'source':str(args.input),'sha256':sha(b),'meshes':rows,'counts':{
        'meshes':len(rows),'sections':sum(len(x['sections']) for x in rows),
        'vertex_slots':sum(y['referenced_vertex_slots'] for x in rows for y in x['sections'])}}
    if args.out:
        Path(args.out).parent.mkdir(parents=True,exist_ok=True)
        Path(args.out).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'source':result['source'],'sha256':result['sha256'],'counts':result['counts'],
                      'examples':[{'data_item':x['data_item'],'element':x['element'],
                                  'sections':[{'index':y['index'],'vertex_slots':y['referenced_vertex_slots'],
                                               'samples':y['samples'][:1]} for y in x['sections'][:2]]} for x in rows[:3]]},
                      ensure_ascii=False,indent=2))

def cmd_roundtrip(args):
    """Separate byte-exact raw vertex storage from interpreted geometry.

    flags=1 sections and sentinel primitives are not an unsuccessful bit
    roundtrip: they indicate an unknown topology encoding. They are counted,
    preserved and NEVER silently promoted to a verified geometry roundtrip.
    """
    stats=Counter();issues=Counter();exceptions=[];samples=[];unresolved=[]
    for name,b in iter_sources(args.input,limit=args.limit,max_mb=args.max_file_mb):
        stats['files']+=1
        file_unresolved=False
        file_bad=False
        try:
            reader=MeshReader(b)
            seen_arrays=set()
            # Shape header carries authoritative expected triangle count, so a
            # flags=1 section with numTriangles=0 must not be fabricated as triangles.
            shape_triangles={}
            for it in reader.items[1:]:
                if it['type']!='hknpCompressedMeshShape':continue
                for entity in reader.read(it['index']):
                    if not isinstance(entity,dict):continue
                    ref=entity.get('data',{})
                    if not isinstance(ref,dict):continue
                    target=ref.get('item_ref')
                    nt=entity.get('numTriangles')
                    if isinstance(target,int) and target>0 and isinstance(nt,int):
                        shape_triangles.setdefault(target,set()).add(nt)
            for mesh in reader.meshes():
                stats['meshes']+=1
                for role,stride in (('packedVertices',4),('sharedVertices',8)):
                    ref=mesh['refs'][role]
                    if not ref or ref in seen_arrays:continue
                    seen_arrays.add(ref)
                    raw_words=reader.array(ref,stride)
                    stats[role+'_arrays']+=1
                    for v in raw_words:
                        reconstructed=(pack_packed(unpack_packed(v)) if stride==4 else
                                       pack_shared(unpack_shared(v)))
                        stats['all_raw_vertex_words']+=1
                        if reconstructed!=v:
                            stats['raw_mismatch']+=1;file_bad=True
                            if len(exceptions)<40:exceptions.append({'file':name,'array_item':ref,'issue':'Bitwise roundtrip mismatch'})
                expected=shape_triangles.get(mesh['data_item'],set())
                mesh_triangles=0
                mesh_geometry_unresolved=False
                for i,sect in enumerate(mesh['sections']):
                    stats['sections']+=1
                    issue=None
                    if not isinstance(sect,dict):
                        issue='Bad section schema'
                    elif sect.get('flags',0)!=0:
                        # This observed WoT variant carries 0 triangle shapes.
                        # Its sharedVerticesIndex payload does NOT map to the
                        # ordinary triangle indices; bytes are left untouched.
                        stats['nonstandard_flag_sections']+=1
                        if expected=={0}:
                            stats['zero_triangle_special_sections']+=1
                            continue
                        issue='Nonzero triangles or missing shape header with section flags=%s'%sect.get('flags')
                    else:
                        try:
                            pr=reader.array(mesh['refs']['primitives'],4)
                            first=sect['firstPrimitiveIndex'];num=sect['numPrimitives']
                            if first<0 or num<0 or first+num>len(pr):
                                issue='Primitive range exceeds ITEM'
                            else:
                                marker=sum(v==0xADDEADDE for v in pr[first:first+num])
                                stats['0xADDEADDE_primitives']+=marker
                                # Include triangle counts only for live primitives.
                                for v in pr[first:first+num]:
                                    if v==0xADDEADDE:continue
                                    a,b,c,d=v&255,(v>>8)&255,(v>>16)&255,(v>>24)&255
                                    if len({a,b,c})==3:mesh_triangles+=1
                                    if d!=c and len({a,c,d})==3:mesh_triangles+=1
                        except Exception as exc:
                            issue='Primitive ITEM parse: '+str(exc)
                    if issue is not None:
                        file_unresolved=True;mesh_geometry_unresolved=True
                        stats['geometry_unresolved_sections']+=1;issues[issue]+=1
                        if len(unresolved)<40:
                            unresolved.append({'file':name,'data_item':mesh['data_item'],'section':i,'reason':issue,
                                               'flags':sect.get('flags') if isinstance(sect,dict) else None,
                                               'expected_triangles':sorted(expected)})
                        continue
                    try:
                        for slot in reader.slots(mesh,i):
                            stats['vertex_occurrences']+=1
                            encoded=(pack_packed(slot['q']) if slot['kind']=='packed' else pack_shared(slot['q']))
                            if encoded!=slot['raw']:
                                stats['raw_mismatch']+=1;file_bad=True
                                if len(exceptions)<40:exceptions.append({'file':name,'data_item':mesh['data_item'],
                                                                       'section':i,'offset':slot['byte_offset'],
                                                                       'issue':'Decoded slot bit mismatch'})
                            try:
                                newq=q_from_coord(slot['coordinate'],slot)
                                if newq!=slot['q']:
                                    stats['float_requantization_mismatch']+=1
                                    if len(samples)<8:samples.append({'file':name,'item':mesh['data_item'],'kind':slot['kind'],
                                                                      'old_q':slot['q'],'float_q':newq})
                            except FormatError as e:
                                stats['float_requantization_invalid']+=1
                                if len(samples)<8:samples.append({'file':name,'item':mesh['data_item'],
                                                                  'kind':slot['kind'],'error':str(e)})
                            stats['vertex_unique_candidates']+=1
                        stats['geometry_resolved_sections']+=1
                    except Exception as e:
                        issue=str(e);file_unresolved=True;mesh_geometry_unresolved=True
                        stats['geometry_unresolved_sections']+=1;issues[issue]+=1
                        if len(unresolved)<40:
                            unresolved.append({'file':name,'data_item':mesh['data_item'],
                                               'section':i,'reason':issue,'flags':sect.get('flags'),
                                               'expected_triangles':sorted(expected)})
                if expected and not mesh_geometry_unresolved:
                    if len(expected)!=1 or mesh_triangles not in expected:
                        reason='Shape numTriangles mismatch: expected=%s decoded=%d'%(sorted(expected),mesh_triangles)
                        file_unresolved=True;issues['numTriangles mismatch']+=1
                        stats['meshes_triangle_count_mismatch']+=1
                        if len(unresolved)<40:
                            unresolved.append({'file':name,'data_item':mesh['data_item'],
                                               'reason':reason,'expected_triangles':sorted(expected)})
                    else:stats['meshes_triangle_count_verified']+=1
            stats['container_parsed']+=1
            if file_unresolved:stats['files_geometry_unresolved']+=1
            else:stats['files_geometry_resolved_by_this_test']+=1
            if file_bad:stats['files_raw_mismatch']+=1
            else:stats['files_raw_roundtrip_passed']+=1
        except Exception as ex:
            stats['files_failed']+=1
            if len(exceptions)<40:exceptions.append({'file':name,'error':str(ex)})
        if stats['files']%100==0:
            print('scanned',stats['files'],'meshes',stats['meshes'],'raw-errors',stats['files_failed']+stats['files_raw_mismatch'],
                  'geometry-unresolved-files',stats['files_geometry_unresolved'],flush=True)
    result={'tool':'WoT Havok stage 6.2 audit','input':str(args.input),'counts':dict(stats),
            'unresolved_reason_counts':dict(issues),'unresolved_examples':unresolved,
            'structural_errors':exceptions,'float_requantization_examples':samples,
            'meaning':{
                'files_raw_roundtrip_passed':'Only 32/64-bit raw vertex payloads encode to identical bits; independent of primitive-index decoding',
                'files_geometry_resolved_by_this_test':'All real triangle sections passed the current vertex-index interpretation and shape triangle counts; zero-triangle special sections remain opaque',
                'files_geometry_unresolved':'Unknown topology/index encoding or inconsistent triangle counts. These files are NOT necessarily corrupt.',
                'zero_triangle_special_sections':'Section.flags != 0 and header numTriangles=0; non-triangle payload is still semantically opaque and kept byte-for-byte.'},
            'warning':'NOT a Havok geometry serializer: BVH, collision shape masses, bounding boxes, fracture links remain unchanged.'}
    if args.out:
        Path(args.out).parent.mkdir(parents=True,exist_ok=True)
        Path(args.out).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))
    if stats['files_failed'] or stats['raw_mismatch']:
        raise FormatError('Structural or bitwise roundtrip failed; consult report')
    if getattr(args,'strict_geometry',False) and stats['files_geometry_unresolved']:
        raise FormatError('Geometry not resolved in %d file(s); consult report'%stats['files_geometry_unresolved'])

def cmd_patch(args):
    if not args.experimental_geometry:
        raise FormatError('This does not refit BVH. Add --experimental-geometry to acknowledge NON-GAME-VALIDATED edits.')
    source=Path(args.input);dst=Path(args.out)
    if source.resolve()==dst.resolve():raise FormatError('Cannot overwrite original')
    orig=source.read_bytes();reader=MeshReader(orig)
    doc=parse_patch_doc(json.loads(Path(args.patch).read_text(encoding='utf-8-sig')))
    if doc.get('sha256') and doc['sha256'].lower()!=sha(orig):raise FormatError('Source SHA mismatch')
    mutable=bytearray(orig);spans=[]
    for e in doc['edits']:
        mesh=get_mesh(reader,int(e['data_item']),int(e.get('element',0)))
        slot=get_slot(reader,mesh,int(e['section']),int(e['local_vertex']))
        if slot['kind']=='shared' and not args.allow_shared:
            raise FormatError('Shared vertices affect other sections/meshes; use --allow-shared for an explicit experiment')
        q=tuple(e['quantized']) if 'quantized' in e else q_from_coord(e['coordinate'],slot)
        newraw=pack_packed(q) if slot['kind']=='packed' else pack_shared(q)
        oldraw=slot['raw'];size=4 if slot['kind']=='packed' else 8
        if e.get('expected_raw') is not None and int(str(e['expected_raw']),0)!=oldraw:
            raise FormatError('Preimage expected_raw mismatch')
        off=slot['byte_offset']
        if any(not(off+size<=x['offset'] or off>=x['offset']+x['bytes']) for x in spans):
            raise FormatError('Overlapping edits')
        newbytes=newraw.to_bytes(size,'little');oldbytes=orig[off:off+size]
        mutable[off:off+size]=newbytes
        spans.append({'data_item':mesh['data_item'],'element':mesh['element'],
                      'section':slot['section'],'local_vertex':slot['local'],
                      'kind':slot['kind'],'source_item':slot['ref_item'],
                      'source_index':slot['index'],'offset':off,'bytes':size,
                      'old_hex':oldbytes.hex(),'new_hex':newbytes.hex(),
                      'old_q':list(slot['q']),'new_q':list(q),
                      'old_xyz':list(slot['coordinate']),'new_xyz':list(coord_from_q(q,slot))})
    modified=bytes(mutable);assert_same_container(orig,modified)
    replay=bytearray(orig)
    for x in spans:replay[x['offset']:x['offset']+x['bytes']]=bytes.fromhex(x['new_hex'])
    if bytes(replay)!=modified:raise FormatError('Undeclared bytes changed')
    # Make sure all mesh buffers remain addressable and indexes are valid after modifications.
    patched=MeshReader(modified)
    for x in spans:
        check=get_slot(patched,get_mesh(patched,x['data_item'],x['element']),x['section'],x['local_vertex'])
        if list(check['q'])!=x['new_q']:raise FormatError('Re-read quantized vertex mismatch')
    before_geo=audit_geometry(orig,'original');after_geo=audit_geometry(modified,'edited')
    if len(before_geo['meshes'])!=len(after_geo['meshes']):raise FormatError('Mesh count changed')
    for before,after in zip(before_geo['meshes'],after_geo['meshes']):
        for field in ('data_item','element','sections','primitive_quads','triangles'):
            if before[field]!=after[field]:raise FormatError('Geometry audit changed %s'%field)
        for field in ('out_of_bounds_vertices','invalid_primitives'):
            if after[field]>before[field]:raise FormatError('Geometry audit worsened %s'%field)
        if after['mismatched_triangles'] and not before['mismatched_triangles']:
            raise FormatError('New triangle count mismatch')
    dst.parent.mkdir(parents=True,exist_ok=True);dst.write_bytes(modified)
    manifest={'tool':'havok_stage6_codec','version':VERSION,
              'original':str(source),'edited':str(dst), 'original_sha256':sha(orig),
              'edited_sha256':sha(modified),'file_bytes':len(orig),'edits':spans,
              'geometry_audit_before':before_geo['stats'], 'geometry_audit_after':after_geo['stats'],
              'warning':'BVH and mass properties were NOT updated. Not verified in WoT. Topology must remain unchanged.'}
    mp=Path(args.manifest) if args.manifest else Path(str(dst)+'.manifest.json')
    if mp.resolve() in (source.resolve(),dst.resolve()):raise FormatError('Manifest path collision')
    mp.parent.mkdir(parents=True,exist_ok=True)
    mp.write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    print('EXPERIMENTAL patch written:',dst,'edits',len(spans),'SHA256',sha(modified),'manifest',mp)
    for x in spans:print('ITEM',x['data_item'],'section',x['section'],'vertex',x['local_vertex'],x['kind'],
                        'offset',hex(x['offset']),'old_xyz',x['old_xyz'],'new_xyz',x['new_xyz'])

def cmd_verify(args):
    original=Path(args.original).read_bytes();candidate=Path(args.candidate).read_bytes()
    manifest=json.loads(Path(args.manifest).read_text(encoding='utf-8-sig'))
    if sha(original)!=manifest['original_sha256'] or sha(candidate)!=manifest['edited_sha256']:
        raise FormatError('File SHA mismatch')
    assert_same_container(original,candidate)
    replay=bytearray(original)
    for x in manifest['edits']:
        off=x['offset'];size=x['bytes']
        if original[off:off+size].hex()!=x['old_hex']:raise FormatError('Original preimage mismatch')
        if len(bytes.fromhex(x['new_hex']))!=size:raise FormatError('Invalid manifest length')
        replay[off:off+size]=bytes.fromhex(x['new_hex'])
    if bytes(replay)!=candidate:raise FormatError('Other bytes were changed')
    print('PASS: only the %d listed vertex slots changed; original TYPE/INDX/SDKV preserved'%len(manifest['edits']))
    print('Note: BVH may be stale; this is NOT proof of in-game validity')

def main(argv=None):
    p=argparse.ArgumentParser(description='Experimental WoT Havok compressed vertex codec — no BVH writer')
    sp=p.add_subparsers(dest='command',required=True)
    a=sp.add_parser('inspect');a.add_argument('--input',required=True);a.add_argument('--out');a.set_defaults(fn=cmd_inspect)
    a=sp.add_parser('roundtrip');a.add_argument('--input',required=True);a.add_argument('--out');a.add_argument('--limit',type=int,default=0);a.add_argument('--max-file-mb',type=int,default=32);a.add_argument('--strict-geometry',action='store_true');a.set_defaults(fn=cmd_roundtrip)
    a=sp.add_parser('patch');a.add_argument('--input',required=True);a.add_argument('--patch',required=True);a.add_argument('--out',required=True)
    a.add_argument('--manifest');a.add_argument('--experimental-geometry',action='store_true');a.add_argument('--allow-shared',action='store_true');a.set_defaults(fn=cmd_patch)
    a=sp.add_parser('verify');a.add_argument('--original',required=True);a.add_argument('--candidate',required=True);a.add_argument('--manifest',required=True);a.set_defaults(fn=cmd_verify)
    args=p.parse_args(argv)
    try:args.fn(args)
    except (FormatError,ValueError,KeyError,IndexError,struct.error) as e:
        print('ERROR:',e,file=sys.stderr);return 2
    return 0

if __name__=='__main__':sys.exit(main())
