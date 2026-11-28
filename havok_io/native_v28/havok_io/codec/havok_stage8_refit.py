#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WoT Havok 2020.2: conservative in-place 4-byte BVH refit (experimental).

Does NOT rebuild topology, the top level Codec5 tree, mass/inertia, convex hulls,
fracture links or item tables. It edits existing quantized vertices, then refits
existing *section-local* Codec4 AABBs with the same node graph and byte length.

Strict conditions: changed geometry must stay within the original section AABB.
Any opaque section, tombstone, inconsistent vertex reference, or problematic tree
in an affected section -> fail closed. Never overwrites source.
"""
import argparse
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import struct
import sys

from .havok_stage6_codec import (MeshReader, FormatError, get_mesh, get_slot,
    pack_packed, pack_shared, q_from_coord, coord_from_q, sha, assert_same_container)
from .havok_stage4_mesh import vertex_packed, vertex_shared
from .havok_stage7_bvh import raw_item

VERSION = '8.1 EXPERIMENTAL'
ROUNDING_EPS = 1e-6  # 1 micrometre to absorb pre-existing float32 rounding at section endpoints

def require(test, message):
    if not test: raise FormatError(message)

def union(boxes):
    require(bool(boxes),'Cannot build bounding box from no primitives')
    return ([min(b[0][k] for b in boxes) for k in range(3)],
            [max(b[1][k] for b in boxes) for k in range(3)])

def points_box(pts):
    require(len(pts)>0,'No vertices for primitive')
    require(all(len(p)==3 and all(math.isfinite(x) for x in p) for p in pts),'Nonfinite vertex')
    return ([min(p[k] for p in pts) for k in range(3)],
            [max(p[k] for p in pts) for k in range(3)])

def inside(inner,outer,tol=0.0):
    return all(inner[0][k]>=outer[0][k]-tol and inner[1][k]<=outer[1][k]+tol for k in range(3))

def topology(raw,stride,num_keys):
    """Separate tree topology from quantized AABBs; do not trust stored bounds."""
    require(stride in (4,5) and len(raw)%stride==0 and 0<len(raw)//stride<3_000_000,'Bad node array')
    n=len(raw)//stride
    nodes={};visited=set();stack=[0]
    while stack:
        i=stack.pop()
        require(0<=i<n and i not in visited,'Invalid/cyclic BVH node %d'%i)
        visited.add(i); b=raw[stride*i:stride*(i+1)]
        if stride==4:
            branch=bool(b[3]&1)
            key=(b[3]>>1) if not branch else None
            right=i+(b[3]&0xfe) if branch else None
        else:
            payload=(b[3]<<8)|b[4];branch=bool(payload&0x8000)
            key=(payload&0x7fff) if not branch else None
            right=i+2*(payload&0x7fff) if branch else None
        if branch:
            require(i+1<right<n,'Invalid BVH child at node %d'%i)
            nodes[i]={'children':(i+1,right),'key':None}
            stack.extend((right,i+1))
        else:
            require(0<=key<num_keys,'BVH key outside range')
            nodes[i]={'children':None,'key':key}
    require(len(visited)==n,'Unreachable BVH nodes')
    leaves=[e['key'] for e in nodes.values() if e['key'] is not None]
    require(len(leaves)==num_keys and set(leaves)==set(range(num_keys)),
            'BVH does not cover every primitive exactly once')
    require(n==2*num_keys-1,'Non-binary BVH')
    return nodes

def encode_aabb(parent, target):
    """Enclose required AABB by squared 4-bit inset; return exact decoded bounds.

    For each coordinate choose the largest nibble that still conservatively
    covers the target; 0 always encodes the parent bound and is a safe fallback.
    """
    codes=[]; mn=[]; mx=[]
    for k in range(3):
        pmin=float(parent[0][k]);pmax=float(parent[1][k]);tmin=float(target[0][k]);tmax=float(target[1][k])
        require(all(map(math.isfinite,(pmin,pmax,tmin,tmax))),'Nonfinite AABB')
        require(pmin<=pmax and tmin<=tmax,'Inverted AABB')
        # Do not hide domain expansion with tolerance. Explicitly reject.
        require(tmin>=pmin-ROUNDING_EPS and tmax<=pmax+ROUNDING_EPS,'Changed vertex escapes existing BVH parent domain axis %d'%k)
        span=pmax-pmin
        if span==0:
            hi=lo=0; lo_val=pmin;hi_val=pmax
        else:
            hi=lo=0;lo_val=pmin;hi_val=pmax
            for n in range(1,16):
                v=pmin+(n*n/226.0)*span
                if v<=tmin:
                    hi=n;lo_val=v
                else:break
            for n in range(1,16):
                v=pmax-(n*n/226.0)*span
                if v>=tmax:
                    lo=n;hi_val=v
                else:break
        require(lo_val<=tmin+ROUNDING_EPS and hi_val>=tmax-ROUNDING_EPS,'Quantization not conservative')
        require(lo_val<=hi_val,'Quantization produced inverted bounds')
        codes.append((hi<<4)|lo); mn.append(lo_val);mx.append(hi_val)
    return bytes(codes),(mn,mx)

def primitive_aabbs(rd,mesh,si,tombstone_boxes=None):
    """Real geometry bounds from every primitive (not an approximate old BVH)."""
    sec=mesh['sections'][si]
    require(sec['flags']==0,'Opaque flag section cannot be refitted')
    refs=mesh['refs'];prims=rd.array(refs['primitives'],4)
    packed=rd.array(refs['packedVertices'],4);share_lookup=rd.array(refs['sharedVerticesIndex'],2)
    shared=rd.array(refs['sharedVertices'],8)
    start=sec['firstPrimitiveIndex'];count=sec['numPrimitives']
    require(start+count<=len(prims) and count>0,'Invalid primitive range')
    boxes=[];byte_offsets=set();coords={}
    packed_item=rd.item(refs['packedVertices']) if refs['packedVertices'] else None
    shared_item=rd.item(refs['sharedVertices']) if refs['sharedVertices'] else None
    def fetch(local):
        if local in coords:return coords[local]
        if local<sec['numPackedVertices']:
            i=sec['firstPackedVertexIndex']+local
            require(i<len(packed) and packed_item is not None,'Packed vertex outside ITEM')
            pt=vertex_packed(packed[i],sec['codecParms'])
            off=packed_item['data_offset_absolute']+i*4
        else:
            i=sec['firstSharedVertexIndex']+local-sec['numPackedVertices']
            require(i<len(share_lookup) and shared_item is not None,'Shared-local index outside ITEM')
            j=share_lookup[i]
            require(j<len(shared),'Shared-global index outside ITEM')
            d=mesh['domain'];pt=vertex_shared(shared[j],d['min'],d['max'])
            off=shared_item['data_offset_absolute']+j*8
        byte_offsets.add(off);coords[local]=pt
        return pt
    for key,pr in enumerate(prims[start:start+count]):
        if pr==0xADDEADDE:
            # Resizing exporter can supply conservative boxes for unused key slots.
            # The original fixed-count/refit path still refuses tombstones.
            require(tombstone_boxes is not None and key in tombstone_boxes,
                    'Tombstone primitive requires preserved BVH leaf envelope')
            boxes.append(tombstone_boxes[key])
            continue
        inds=(pr&255,(pr>>8)&255,(pr>>16)&255,(pr>>24)&255)
        boxes.append(points_box([fetch(v) for v in inds]))
    return boxes,byte_offsets

def refit_section(original_rd,modified_rd,mesh,section_i,raw_before):
    sec=mesh['sections'][section_i]
    domain=(sec['domain']['min'][:3],sec['domain']['max'][:3])
    nref=sec['nodes']['item_ref']
    old_nodes,item=raw_item(original_rd,nref,4)
    nodes=topology(old_nodes,4,sec['numPrimitives'])
    newboxes,new_offsets=primitive_aabbs(modified_rd,mesh,section_i)
    require(inside(union(newboxes),domain,ROUNDING_EPS),'Edited primitive escapes fixed section domain; full re-quantization required')
    # Independent preimage: same exact primitive keys and node graph.
    bounds={};order=[];stack=[0]
    while stack:
        i=stack.pop();order.append(i)
        ch=nodes[i]['children']
        if ch:stack.extend(ch)
    for i in reversed(order):
        ch=nodes[i]['children']
        bounds[i]=union([bounds[ch[0]],bounds[ch[1]]]) if ch else newboxes[nodes[i]['key']]
    updated=bytearray(old_nodes);recomputed={};clamped=0;quality=[]
    stack=[(0,domain)]
    while stack:
        i,parent=stack.pop()
        target=bounds[i]
        code,decoded=encode_aabb(parent,target)
        updated[i*4:i*4+3]=code
        recomputed[i]=decoded
        if nodes[i]['children']:
            l,r=nodes[i]['children'];stack.extend(((r,decoded),(l,decoded)))
        else:
            require(inside(newboxes[nodes[i]['key']],decoded,ROUNDING_EPS),
                    'Internal error: compressed leaf does not contain its actual vertices')
        a=sum(max(0.,decoded[1][k]-decoded[0][k]) for k in range(3))
        b=sum(max(0.,parent[1][k]-parent[0][k]) for k in range(3))
        if b>0:quality.append(a/b)
    require(len(recomputed)==len(nodes),'Not all BVH nodes refitted')
    # Node offsets and topology bytes (4th byte) are preserved byte-identically.
    require(all(updated[i*4+3]==old_nodes[i*4+3] for i in range(len(nodes))),
            'BVH topology payload changed')
    # Re-read new tree from on-disk candidate after writes in calling function.
    return {'item':nref,'start':item['data_offset_absolute'],'old':old_nodes,'new':bytes(updated),
            'nodes':len(nodes),'leaves':sec['numPrimitives'],'mean_parent_extent_ratio':sum(quality)/max(1,len(quality)),
            'vertex_bytes':new_offsets}

def make_patch(blob,edit_doc):
    require(isinstance(edit_doc,dict) and isinstance(edit_doc.get('edits'),list) and bool(edit_doc['edits']),
            'Patch JSON must contain nonempty edits')
    require('sha256' in edit_doc and edit_doc['sha256'].lower()==sha(blob),
            'SHA256 preimage is required to prevent editing a wrong Havok file')
    rd=MeshReader(blob)
    meshes=list(rd.meshes())
    mutable=bytearray(blob);edits=[];modified_offsets=set()
    for e in edit_doc['edits']:
        mesh=get_mesh(rd,int(e['data_item']),int(e.get('element',0)))
        section_i=int(e['section']);slot=get_slot(rd,mesh,section_i,int(e['local_vertex']))
        require(e.get('expected_raw') is not None,'expected_raw preimage required')
        require(int(str(e['expected_raw']),0)==slot['raw'],'Vertex preimage differs')
        q=tuple(e['quantized']) if 'quantized' in e else q_from_coord(e['coordinate'],slot)
        require(len(q)==3,'Invalid vertex coordinate')
        word=pack_packed(q) if slot['kind']=='packed' else pack_shared(q)
        start=slot['byte_offset'];size=4 if slot['kind']=='packed' else 8
        require(start not in modified_offsets,'Multiple edits on the same vertex')
        modified_offsets.add(start)
        new=word.to_bytes(size,'little');old=blob[start:start+size]
        mutable[start:start+size]=new
        edits.append({'kind':'vertex','offset':start,'old_hex':old.hex(),'new_hex':new.hex(),
                      'data_item':mesh['data_item'],'element':mesh['element'],'section':section_i,
                      'local_vertex':slot['local'],'old_xyz':slot['coordinate'],
                      'new_xyz':coord_from_q(q,slot)})
    if bytes(mutable)==blob:
        return blob,{'vertex_changes':0,'bvh_sections':0,'bvh_nodes':0,'changed_bytes':0},[]
    newrd=MeshReader(bytes(mutable)); affected=[];bvh_patches={}
    # Important: shared vertices can be used by multiple sections/meshes.
    # Scan *every section* and refit any section referencing a modified offset.
    for mesh in meshes:
        for si,sec in enumerate(mesh['sections']):
            # Most sections are unrelated to a vertex patch. Check ITEM ranges
            # FIRST; decoding every unrelated section (including tombstones) is
            # incorrect and needlessly slow.
            refs=mesh['refs']; may_affect=False
            pr=refs.get('packedVertices',0)
            if pr:
                it=rd.item(pr);base=it['data_offset_absolute']
                begin=base+4*sec['firstPackedVertexIndex']
                end=begin+4*sec['numPackedVertices']
                if any(begin<=off<end for off in modified_offsets):may_affect=True
            sr=refs.get('sharedVertices',0)
            if sr:
                it=rd.item(sr);base=it['data_offset_absolute'];end=base+8*it['count']
                if any(base<=off<end for off in modified_offsets):may_affect=True
            if not may_affect:continue
            if sec.get('flags'):
                # A modified shared vertex might affect this opaque section;
                # without a documented index map we must refuse that case.
                if mesh['refs']['sharedVertices']:
                    shared_ref=rd.item(mesh['refs']['sharedVertices'])
                    base=shared_ref['data_offset_absolute'];end=base+shared_ref['count']*8
                    require(not any(base<=off<end for off in modified_offsets),
                            'Edited shared vertex also belongs to an opaque section')
                continue
            _,used_offsets=primitive_aabbs(rd,mesh,si)
            if not used_offsets.intersection(modified_offsets):continue
            patched=refit_section(rd,newrd,mesh,si,bytes(mutable))
            start=patched['start'];end=start+len(patched['new'])
            key=(start,end)
            require(key not in bvh_patches,'BVH node ITEM shared between changed sections; unsupported')
            bvh_patches[key]=patched
            affected.append({'data_item':mesh['data_item'],'element':mesh['element'],
                             'section':si,'bvh_item':patched['item'],'node_count':patched['nodes'],
                             'mean_parent_extent_ratio':patched['mean_parent_extent_ratio']})
    require(len(affected)>0,'Edited vertex is not used by any ordinary BVH section')
    for (start,end),patched in bvh_patches.items():
        mutable[start:end]=patched['new']
        for ni in range(patched['nodes']):
            old=patched['old'][ni*4:ni*4+3];new=patched['new'][ni*4:ni*4+3]
            if old!=new:
                edits.append({'kind':'bvh_aabb','offset':start+ni*4,
                              'old_hex':old.hex(),'new_hex':new.hex(),
                              'item':patched['item'],'node':ni})
    result=bytes(mutable)
    assert_same_container(blob,result)
    # Complete bit-level reconciliation; changes must be exactly the documented slices.
    check=bytearray(blob)
    for ed in edits:
        st=ed['offset'];ob=bytes.fromhex(ed['old_hex']);nb=bytes.fromhex(ed['new_hex'])
        require(blob[st:st+len(ob)]==ob,'Patch preimage mismatch at %d'%st)
        require(len(ob)==len(nb),'Patch length changed')
        check[st:st+len(nb)]=nb
    require(bytes(check)==result,'Unreported bytes changed')
    # Verify every refitted section *against the actual resulting BVH bytes*
    finalrd=MeshReader(result)
    for x in affected:
        mesh=get_mesh(finalrd,x['data_item'],x['element']);sec=mesh['sections'][x['section']]
        root=(sec['domain']['min'][:3],sec['domain']['max'][:3])
        newraw,_=raw_item(finalrd,x['bvh_item'],4)
        nodes=topology(newraw,4,sec['numPrimitives'])
        prim_boxes,_=primitive_aabbs(finalrd,mesh,x['section'])
        work=[(0,root)];visited=0
        while work:
            i,parent=work.pop();visited+=1
            b=newraw[i*4:i*4+3]
            from .havok_stage7_bvh import decode_child_aabb
            child=decode_child_aabb(b,parent[0],parent[1])
            require(all(child[0][k]<=child[1][k] for k in range(3)),'Refit inverted AABB')
            ch=nodes[i]['children']
            if ch:work.extend(((ch[0],child),(ch[1],child)))
            else:require(inside(prim_boxes[nodes[i]['key']],child,ROUNDING_EPS),'Refit leaf clipping')
        require(visited==len(nodes),'Refit visitation failed')
    stat={'vertex_changes':len(modified_offsets),'bvh_sections':len(affected),
          'bvh_nodes':sum(p['nodes'] for p in bvh_patches.values()),
          'changed_bytes':sum(a!=b for a,b in zip(blob,result)),
          'unmodified_BYTE_length':len(blob),
          'rounding_epsilon_m':ROUNDING_EPS, 'notes':'Existing Codec4 BVH refit ONLY. 1 micrometre source float32 endpoint tolerance. Top tree, mass, contacts, connectivity and all other shape metadata unchanged. Not validated in-game.'}
    return result,stat,edits

def main():
    p=argparse.ArgumentParser(description='Experimental WoT Havok in-place section BVH refit')
    sp=p.add_subparsers(dest='cmd',required=True)
    a=sp.add_parser('edit');a.add_argument('--input',required=True);a.add_argument('--patch',required=True)
    a.add_argument('--out',required=True);a.add_argument('--manifest');
    a=sp.add_parser('verify');a.add_argument('--original',required=True);a.add_argument('--candidate',required=True)
    a.add_argument('--manifest',required=True)
    args=p.parse_args()
    try:
        if args.cmd=='edit':
            source=Path(args.input);dst=Path(args.out)
            require(source.resolve()!=dst.resolve(),'Refuse to overwrite source')
            b=source.read_bytes();doc=json.loads(Path(args.patch).read_text(encoding='utf-8-sig'))
            output,stats,edits=make_patch(b,doc)
            manifest={'version':VERSION,'source_sha256':sha(b),'output_sha256':sha(output),
                      'stats':stats,'changes':edits,'affected_sections':list(sorted(set((x['data_item'],x['element'],x['section'])
                                 for x in edits if x['kind']=='vertex'))),
                      'warning':'EXPERIMENTAL. BVH bounds refitted, not rebuilt. Physics mass and other shape fields may become stale; do not deploy as validated game asset.'}
            mp=Path(args.manifest) if args.manifest else Path(str(dst)+'.manifest.json')
            require(mp.resolve()!=dst.resolve() and mp.resolve()!=source.resolve(),'Invalid manifest path')
            dst.parent.mkdir(parents=True,exist_ok=True);mp.parent.mkdir(parents=True,exist_ok=True)
            dst.write_bytes(output);mp.write_text(json.dumps(manifest,indent=2,ensure_ascii=False),encoding='utf-8')
            print(json.dumps({'out':str(dst),'manifest':str(mp),'stats':stats},indent=2))
        else:
            source=Path(args.original).read_bytes();out=Path(args.candidate).read_bytes()
            doc=json.loads(Path(args.manifest).read_text(encoding='utf-8-sig'))
            require(sha(source)==doc['source_sha256'],'Original SHA mismatch')
            require(sha(out)==doc['output_sha256'],'Candidate SHA mismatch')
            assert_same_container(source,out)
            replay=bytearray(source)
            for c in doc['changes']:
                st=c['offset'];old=bytes.fromhex(c['old_hex']);new=bytes.fromhex(c['new_hex'])
                require(source[st:st+len(old)]==old and len(old)==len(new),'Diff preimage mismatch')
                replay[st:st+len(new)]=new
            require(bytes(replay)==out,'Unlisted bytes changed')
            print('PASS: every edit accounted for; length, TYPE, INDX, ITEM preserved. NOT in-game validation.')
    except (FormatError,ValueError,KeyError,IndexError) as exc:
        print('REJECTED:',exc,file=sys.stderr);sys.exit(2)

if __name__=='__main__':main()
