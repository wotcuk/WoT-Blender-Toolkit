#!/usr/bin/env python3
# coding: utf-8
"""WoT Havok 2020.2 BVH structural + optional geometric auditor.

Reads 4-byte section-local Codec3Axis4 and 5-byte mesh top-level Codec3Axis5
nodes. Decodes topology and tentative squared-nibble AABB quantization.
NEVER writes, patches or replaces a .havok. Data/metadata/unsupported shapes
retain the original bytes because this tool only reads its inputs.

Dependencies beside this script: stage 6.2 source, stage 4, stage 3, scanner.
Python 3.9+ stdlib. Formats validated on shipped sample WoT Havok files;
not a proof of every unobserved BVH variant.
"""
import argparse
from collections import Counter
import csv
import hashlib
import json
import math
from pathlib import Path
import struct
import sys

from .havok_stage6_codec import MeshReader, FormatError
from .havok_stage3_graph import iter_sources
from .havok_stage4_mesh import vertex_packed, vertex_shared

VERSION = '7.0.0'
MAX_NODES = 3_000_000


def raw_item(reader, ref, expected_stride):
    if ref == 0:
        raise FormatError('Missing BVH ITEM reference')
    it = reader.item(ref)
    if it['stride_bytes'] != expected_stride:
        raise FormatError('BVH ITEM %d stride %r rather than %d' %
                          (ref, it['stride_bytes'], expected_stride))
    if not 0 <= it['count'] <= MAX_NODES:
        raise FormatError('Invalid BVH node count %r' % it['count'])
    begin = it['data_offset_absolute']
    end = begin + expected_stride * it['count']
    if end > reader.bounds[1] or begin < reader.bounds[0]:
        raise FormatError('BVH ITEM crosses DATA boundary')
    return reader.b[begin:end], it


def decode_child_aabb(code_xyz, parent_min, parent_max):
    """Squaring 4-bit deltas; 226.0 denominator is tentative Havok codec rule.

    Bounds are a *conservative* envelope; source floats and quantized bounds
    may differ from original mesh AABB. Geometry containment must be verified.
    """
    child_min, child_max = [], []
    for axis in range(3):
        byte = code_xyz[axis]
        high = byte >> 4
        low = byte & 15
        span = parent_max[axis] - parent_min[axis]
        child_min.append(parent_min[axis] + span * high * high / 226.0)
        child_max.append(parent_max[axis] - span * low * low / 226.0)
    return child_min, child_max


def contains_box(parent, child, tol):
    return all(child[0][k] >= parent[0][k]-tol and
               child[1][k] <= parent[1][k]+tol for k in range(3))


def contains_point(box, pos, tol):
    return all(box[0][k]-tol <= pos[k] <= box[1][k]+tol for k in range(3))


def walk_tree(raw, stride, domain, max_key, validate_bounds=True):
    """Traverse all reachable node indices; return leaf key + decoded bounds.

    Aabb4: odd data = internal, left=i+1, right=i+(data&0xFE);
           even data = primitive key data>>1.
    Aabb5: bit 15 set = internal, right=i+2*(low15), left=i+1;
           otherwise 16-bit leaf key = section index.
    """
    count = len(raw) // stride
    if stride not in (4,5) or count*stride != len(raw):
        raise FormatError('BVH stride mismatch')
    if count <= 0 or count > MAX_NODES:
        raise FormatError('BVH has no valid root or too many nodes')
    if len(domain) != 2 or len(domain[0])<3 or len(domain[1])<3:
        raise FormatError('Invalid root domain')
    mn = tuple(float(a) for a in domain[0][:3]); mx = tuple(float(a) for a in domain[1][:3])
    if any(not math.isfinite(v) for v in mn+mx) or any(mn[k] > mx[k] for k in range(3)):
        raise FormatError('Bad BVH root AABB')
    todo = [(0,(mn,mx),0)]; visited = set(); leaves = []
    internal = 0; depth_max = 0; severe = []
    # Bounds for nodes are reconstructed recursively from parents; for each
    # internal node, child nodes store their own 3-byte quantized delta.
    while todo:
        idx, parent, depth = todo.pop()
        if idx < 0 or idx >= count:
            raise FormatError('Node child index %d outside %d nodes' % (idx,count))
        if idx in visited:
            raise FormatError('BVH node %d reached twice (cycle/overlap)' % idx)
        visited.add(idx); depth_max = max(depth_max,depth)
        b = raw[idx*stride:(idx+1)*stride]
        child = decode_child_aabb(b[:3], parent[0], parent[1])
        if any(child[0][k]>child[1][k]+1e-6 for k in range(3)):
            raise FormatError('BVH node %d has inverted quantized bounds'%idx)
        if stride == 4:
            v=b[3]; branch=bool(v&1)
            right=idx+(v&0xFE) if branch else -1
            key=(v>>1) if not branch else -1
        else:
            v=(b[3]<<8)|b[4]; branch=bool(v&0x8000)
            right=idx+2*(v&0x7FFF) if branch else -1
            key=(v&0x7FFF) if not branch else -1
        if branch:
            internal += 1
            if right <= idx+1:
                raise FormatError('BVH internal node %d has invalid right child %d'%(idx,right))
            todo.append((right, child, depth+1))
            todo.append((idx+1, child, depth+1))
        else:
            if key < 0 or key >= max_key:
                raise FormatError('BVH leaf node %d key %d outside 0..%d'%(idx,key,max_key-1))
            leaves.append({'node':idx,'key':key,'bbox':[child[0],child[1]],'depth':depth})
    if len(visited) != count:
        raise FormatError('BVH has %d unreachable nodes of %d'%(count-len(visited),count))
    keys=[l['key'] for l in leaves]
    if len(keys) != max_key or len(set(keys)) != max_key:
        raise FormatError('BVH leaves do not bijectively cover %d keys (found %d leaves / %d unique)'%
                          (max_key,len(keys),len(set(keys))))
    if count != 2*len(leaves)-1 or internal != len(leaves)-1:
        raise FormatError('BVH is not complete full binary tree')
    return {'nodes':count,'internal':internal,'leaves':len(leaves),
            'max_depth':depth_max,'records':leaves}


def tolerance_for(domain, eps):
    dims=[abs(domain[1][i]-domain[0][i]) for i in range(3)]
    return max(eps,max(dims or [0])*1e-6)


def analyze_file(blob, name, validate_vertices=False, epsilon=.002):
    rd=MeshReader(blob)
    stats=Counter(); problems=[]; detail=[]
    stats['files']=1
    for mi,mesh in enumerate(rd.meshes()):
        stats['meshes']+=1
        mt=mesh['tree']; sections=mesh['sections']
        topitem=mt['nodes'].get('item_ref',0)
        if not topitem: raise FormatError('Mesh %d has no top-level BVH nodes' % mi)
        topraw, topmeta=raw_item(rd,topitem,5)
        root_domain=(mt['domain']['min'],mt['domain']['max'])
        top=walk_tree(topraw,5,root_domain,len(sections))
        stats['top_nodes']+=top['nodes'];stats['top_leaves']+=top['leaves']
        stats['top_max_depth']=max(stats['top_max_depth'],top['max_depth'])
        by_section={lf['key']:lf for lf in top['records']}
        local_examples=[]
        prim=shared_idx=packed=shared=None
        if validate_vertices:
            refs=mesh['refs']
            prim=rd.array(refs['primitives'],4)
            shared_idx=rd.array(refs['sharedVerticesIndex'],2)
            packed=rd.array(refs['packedVertices'],4)
            shared=rd.array(refs['sharedVertices'],8)
        for si, sec in enumerate(sections):
            stats['sections']+=1
            bbox=(sec['domain']['min'][:3],sec['domain']['max'][:3])
            tolerance=tolerance_for(root_domain,epsilon)
            if not contains_box(by_section[si]['bbox'],bbox,tolerance):
                stats['top_bounds_failures']+=1
                if len(problems)<30:problems.append({'mesh':mi,'section':si,'kind':'section AABB outside top-level BVH leaf',
                                                     'section_domain':bbox,'top_leaf':by_section[si]['bbox']})
            nref=sec['nodes'].get('item_ref',0)
            raw,nitem=raw_item(rd,nref,4)
            primitive_count=sec['numPrimitives']
            local=walk_tree(raw,4,bbox,primitive_count)
            stats['section_nodes']+=local['nodes'];stats['section_leaves']+=local['leaves']
            stats['section_max_depth']=max(stats['section_max_depth'],local['max_depth'])
            if len(local_examples)<2:
                local_examples.append({'section_index':si,'nodes_ITEM':nref,'node_count':local['nodes'],
                                       'depth_max':local['max_depth'],'primitive_count':primitive_count,
                                       'first_leaves':local['records'][:2]})
            flag=sec.get('flags',0)
            if flag:
                stats['opaque_flagged_sections']+=1
                stats['flag_'+str(flag)]+=1
                # A valid tree is NOT proof the non-triangle payload semantics are known.
                continue
            stats['ordinary_sections']+=1
            if not validate_vertices:continue
            for leaf in local['records']:
                pi=sec['firstPrimitiveIndex']+leaf['key']
                if pi >= len(prim):raise FormatError('Primitive leaf outside global ITEM')
                p=prim[pi]
                if p==0xADDEADDE:
                    stats['tombstone_leaves']+=1
                    continue
                coords=[]
                for v in (p&255,(p>>8)&255,(p>>16)&255,(p>>24)&255):
                    if v<sec['numPackedVertices']:
                        ix=sec['firstPackedVertexIndex']+v
                        if ix>=len(packed):raise FormatError('Packed vertex out of range')
                        pos=vertex_packed(packed[ix],sec['codecParms'])
                    else:
                        ix=sec['firstSharedVertexIndex']+v-sec['numPackedVertices']
                        if ix>=len(shared_idx):raise FormatError('Shared local index out of range')
                        ix=shared_idx[ix]
                        if ix>=len(shared):raise FormatError('Shared global index out of range')
                        pos=vertex_shared(shared[ix],root_domain[0],root_domain[1])
                    coords.append(pos)
                tolerance=tolerance_for(bbox,epsilon)
                stats['primitive_leaves_checked']+=1
                for pos in coords:
                    stats['vertex_containment_checks']+=1
                    if not all(math.isfinite(v) for v in pos) or not contains_point(leaf['bbox'],pos,tolerance):
                        stats['vertex_containment_failures']+=1
                        if len(problems)<30: problems.append({'mesh':mi,'section':si,'primitive':leaf['key'],
                                                             'kind':'vertex outside BVH leaf',
                                                             'coordinate':pos,'bbox':leaf['bbox']})
        if len(detail)<6:
            detail.append({'mesh_index':mi,'shape_data_ITEM':mesh['data_item'],
                           'section_count':len(sections), 'top_tree_ITEM':topitem,
                           'top_nodes':top['nodes'],'top_max_depth':top['max_depth'],
                           'first_top_leaves':[{'key':l['key'],'node':l['node'],'bbox':l['bbox']} for l in top['records'][:3]],
                           'local_BVH_examples':local_examples})
    return {'name':name,'sha256':hashlib.sha256(blob).hexdigest(),'bytes':len(blob),
            'counts':dict(stats),'issues':problems,'examples':detail}


def main():
    ap=argparse.ArgumentParser(description='WoT Havok 2020.2 BVH topology and bounding-volume auditor (READ ONLY)')
    ap.add_argument('--input',required=True,help='WoT root directory, .pkg, .havok, or samples .zip')
    ap.add_argument('--out',default='Havok_Asama7_Rapor')
    ap.add_argument('--limit',type=int,default=0,help='file limit; 0 = all')
    ap.add_argument('--max-file-mb',type=int,default=32)
    ap.add_argument('--validate-vertices',action='store_true',help='expensive: compare each primitive vertex against BVH leaf AABB')
    ap.add_argument('--epsilon',type=float,default=0.002,help='absolute AABB containment tolerance in WoT units')
    args=ap.parse_args()
    if not math.isfinite(args.epsilon) or args.epsilon<0:ap.error('--epsilon must be non-negative finite')
    out=Path(args.out);out.mkdir(parents=True,exist_ok=True)
    counts=Counter();error_counts=Counter(); examples=[];errors=[]
    with (out/'files_bvh.jsonl').open('w',encoding='utf8') as fh, (out/'issues.csv').open('w',encoding='utf-8-sig',newline='') as fc:
        cw=csv.writer(fc);cw.writerow(['file','kind','message','mesh','section','primitive'])
        for n,(name,blob) in enumerate(iter_sources(args.input,args.limit,args.max_file_mb),1):
            try:
                obj=analyze_file(blob,name,args.validate_vertices,args.epsilon)
                counts.update(obj['counts'])
                if obj['issues']:
                    counts['files_with_containment_issues']+=1
                    for issue in obj['issues'][:30]:
                        cw.writerow([name,'containment',issue['kind'],issue.get('mesh'),issue.get('section'),issue.get('primitive')])
                if len(examples)<20:
                    examples.append({'file':name,'counts':obj['counts'],'examples':obj['examples'][:2],
                                     'issues':obj['issues'][:3]})
                # Compact stream: not every node of every tree. No gigabyte reports.
                fh.write(json.dumps({'file':name,'bytes':obj['bytes'],'sha256':obj['sha256'],
                                     'counts':obj['counts'],'issues':obj['issues'][:30]},
                                     ensure_ascii=False,allow_nan=False)+'\n')
            except Exception as exc:
                counts['files_failed']+=1;error_counts[type(exc).__name__]+=1
                error={'file':name,'error':str(exc),'type':type(exc).__name__}
                if len(errors)<200:errors.append(error)
                cw.writerow([name,'exception',type(exc).__name__+': '+str(exc),'','',''])
            if n%100==0:print('scanned',n,'meshes',counts['meshes'],'failed',counts['files_failed'],
                              'bbox_issues',counts['top_bounds_failures']+counts['vertex_containment_failures'],flush=True)
    summary={'version':VERSION,'source':args.input,'validate_vertices':args.validate_vertices,
             'epsilon':args.epsilon,'counts':dict(counts),'error_types':dict(error_counts),
             'error_samples':errors,'representative_samples':examples,
             'status':'BVH READ-ONLY AUDIT, NOT A GEOMETRY WRITER',
             'limits':[
                 'The topology rules and squared nibble AABB decoder have been tested on selected game samples, not formally proven for every Havok variant.',
                 'Section.flags != 0 remains semantically opaque; topology is checked without interpreting its geometry.',
                 'Two nested BVH arrays (top-level Codec5, local Codec4) are checked; hkcdSimdTree, dynamic/fracture BVHs and other trees are not rebuilt.',
                 'Editing vertices invalidates old collision bounds. No .havok files are written.',
                 'Containment is necessary but not sufficient to prove exact tree reconstruction or in-game collision correctness.']}
    (out/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf8')
    print('DONE files',counts['files'],'meshes',counts['meshes'],'top nodes',counts['top_nodes'],
          'section nodes',counts['section_nodes'],'errors',counts['files_failed'],
          'bbox issues',counts['top_bounds_failures']+counts['vertex_containment_failures'])
    print('Reports:',out.resolve())
    return int(bool(counts['files_failed'] or counts['top_bounds_failures'] or counts['vertex_containment_failures']))

if __name__=='__main__':sys.exit(main())
