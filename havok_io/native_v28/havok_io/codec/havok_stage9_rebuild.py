#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WoT Havok 2020.2: new Aabb4 BVH topology on *fixed-size* primitive arrays.

The Aabb4 index format encodes a leaf as (key<<1) and an internal node as
(2*left_subtree_leaf_count | 1). A full binary tree for N primitive keys has
2*N-1 nodes. Thus BVH connectivity can be rebuilt in-place with exactly the
same ITEM count when N remains unchanged (N <= 128).

This is NOT a variable-length Havok serializer. No section domains, mass/
contact properties, topology-dependent caches, top-level Codec5 trees,
non-triangle section formats or foreign ITEM references are rewritten.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import sys

from .havok_stage6_codec import (MeshReader, FormatError, get_mesh, get_slot,
    pack_packed, pack_shared, q_from_coord, coord_from_q, sha,
    assert_same_container)
from .havok_stage7_bvh import raw_item, decode_child_aabb
from .havok_stage8_refit import (topology, primitive_aabbs, union, inside,
    encode_aabb, require, ROUNDING_EPS)

VERSION = '9.0.0 EXPERIMENTAL'


def word_idxs(w):
    return (w & 255, (w>>8)&255, (w>>16)&255, (w>>24)&255)


def triangle_count(word):
    if word==0xADDEADDE:
        raise FormatError('Tombstone primitive is not writable')
    a,b,c,d=word_idxs(word)
    if len({a,b,c})<3:
        raise FormatError('Primitive first three indices are degenerate')
    if d==c:
        return 1
    if len({a,c,d})<3:
        raise FormatError('Primitive second triangle is degenerate')
    return 2


def build_codec4(boxes, domain):
    """Build a new binary BVH using longest-axis centroid median partition.

    All returned nodes are in Havok preorder and use squared-4-bit AABB bounds.
    Parent domains remain fixed; an unrepresentable geometry change is refused.
    """
    n=len(boxes)
    require(1<=n<=128,'Aabb4 byte leaf key supports 1..128 primitives, got %d'%n)
    require(all(len(b)==2 and all(math.isfinite(v) for end in b for v in end)
                for b in boxes), 'Nonfinite primitive AABB')
    require(inside(union(boxes),domain,ROUNDING_EPS),
            'Triangle outside original section domain; domain rebuild required')
    result=[]

    def emit(indices, parent, depth):
        require(depth<=32,'BVH builder unexpectedly deep')
        bbox=union([boxes[k] for k in indices])
        quantized,decoded=encode_aabb(parent,bbox)
        idx=len(result)
        result.append(None)
        if len(indices)==1:
            key=indices[0]
            result[idx]=quantized+bytes((key<<1,))
            require(inside(boxes[key],decoded,ROUNDING_EPS),'Leaf clipping after encoding')
            return
        centers=[tuple((boxes[k][0][a]+boxes[k][1][a])*.5 for a in range(3)) for k in indices]
        lo=[min(c[a] for c in centers) for a in range(3)]
        hi=[max(c[a] for c in centers) for a in range(3)]
        axis=max(range(3),key=lambda a:hi[a]-lo[a])
        ordered=sorted(indices,key=lambda k:((boxes[k][0][axis]+boxes[k][1][axis])*.5,k))
        half=len(indices)//2
        left,right=ordered[:half],ordered[half:]
        require(left and right and len(left)<=127,'Unencodable BVH split')
        payload=2*len(left)|1
        require(payload<=255,'Right-child offset overflow')
        result[idx]=quantized+bytes((payload,))
        emit(left,decoded,depth+1)
        right_start=len(result)
        require(right_start==idx+2*len(left), 'Internal BVH preorder mismatch')
        emit(right,decoded,depth+1)

    emit(list(range(n)),domain,0)
    raw=b''.join(result)
    require(len(raw)==(2*n-1)*4,'Invalid rebuilt node count')
    require(len(topology(raw,4,n))==2*n-1,'Rebuilt BVH topology not bijective')
    verify_tree(raw,boxes,domain)
    return raw


def verify_tree(raw, boxes, domain):
    """Validate rebuilt bytes independently through the persisted topology."""
    nodes=topology(raw,4,len(boxes))
    todo=[(0,domain)];checked=0
    while todo:
        idx,parent=todo.pop()
        child=decode_child_aabb(raw[4*idx:4*idx+3],parent[0],parent[1]);checked+=1
        require(all(child[0][k]<=child[1][k]+ROUNDING_EPS for k in range(3)),
                'Rebuilt node has inverted AABB at %d'%idx)
        ch=nodes[idx]['children']
        if ch:
            todo.extend(((ch[1],child),(ch[0],child)))
        else:
            require(inside(boxes[nodes[idx]['key']],child,ROUNDING_EPS),
                    'Rebuilt leaf does not enclose primitive %d'%nodes[idx]['key'])
    require(checked==len(nodes),'Rebuilt BVH traversal incomplete')


def parse_id(x):
    if isinstance(x,bool):raise FormatError('Boolean is not an integer')
    if isinstance(x,int):return x
    return int(str(x),0)


def _section_key(doc):
    return (int(doc['data_item']),int(doc.get('element',0)),int(doc['section']))


def edit_blob(blob,patch):
    require(isinstance(patch,dict) and str(patch.get('sha256','')).lower()==sha(blob),
            'Source SHA256 must match exactly')
    entries=patch.get('edits',[]);only_rebuild=patch.get('rebuild',[])
    require(isinstance(entries,list) and isinstance(only_rebuild,list) and (entries or only_rebuild),
            'Patch needs edits or rebuild targets')
    original=MeshReader(blob)
    meshes=list(original.meshes())
    changes=[];pending=bytearray(blob);touched=[];modified_vertices=set();modified_primitives=set()
    selected={_section_key(k) for k in only_rebuild}
    seen_offsets=set()
    for op in entries:
        kind=op.get('kind','vertex')
        m=get_mesh(original,int(op['data_item']),int(op.get('element',0)))
        si=int(op['section']);require(0<=si<len(m['sections']),'Section out of range')
        sec=m['sections'][si];require(sec['flags']==0,'Special section cannot be edited')
        selected.add((m['data_item'],m['element'],si))
        if kind=='vertex':
            slot=get_slot(original,m,si,int(op['local_vertex']))
            old_word=slot['raw'];expected=parse_id(op['expected_raw'])
            require(expected==old_word,'Vertex preimage mismatch')
            q=tuple(op['quantized']) if 'quantized' in op else q_from_coord(op['coordinate'],slot)
            require(len(q)==3,'Invalid quantized coordinate')
            new_word=pack_packed(q) if slot['kind']=='packed' else pack_shared(q)
            at=slot['byte_offset'];size=4 if slot['kind']=='packed' else 8
            modified_vertices.add(at)
            old=blob[at:at+size];new=new_word.to_bytes(size,'little')
            ext={'data_item':m['data_item'],'element':m['element'],'section':si,
                 'local_vertex':slot['local'],'before_xyz':list(slot['coordinate']),
                 'after_xyz':list(coord_from_q(q,slot))}
        elif kind=='primitive':
            ref=m['refs']['primitives'];require(ref>0,'Missing primitive ITEM')
            it=original.item(ref);require(it['stride_bytes']==4,'Primitive stride mismatch')
            pi=int(op['primitive']);require(0<=pi<sec['numPrimitives'],'Primitive index outside section')
            global_i=sec['firstPrimitiveIndex']+pi
            require(global_i<it['count'],'Primitive outside ITEM')
            at=it['data_offset_absolute']+global_i*4;size=4
            old=blob[at:at+4];old_word=int.from_bytes(old,'little')
            require(parse_id(op['expected_raw'])==old_word,'Primitive preimage mismatch')
            indices=op.get('indices');require(isinstance(indices,list) and len(indices)==4,
                                            'Primitive indices must contain four numbers')
            require(all(type(v) is int and 0<=v<=255 for v in indices),
                    'Primitive vertex indices must be u8 integers')
            new_word=sum(indices[i]<<(8*i) for i in range(4))
            require(triangle_count(new_word)==triangle_count(old_word),
                    'Triangle-versus-quad count changed; shape metadata would be stale')
            new=new_word.to_bytes(4,'little');modified_primitives.add(at)
            ext={'data_item':m['data_item'],'element':m['element'],'section':si,
                 'primitive':pi,'old_indices':word_idxs(old_word),'new_indices':indices}
        else:
            raise FormatError('Only vertex and primitive edits are supported')
        require(at not in seen_offsets,'Two edits at same absolute DATA offset')
        seen_offsets.add(at)
        pending[at:at+size]=new
        changes.append(dict(kind=kind,offset=at,old_hex=old.hex(),new_hex=new.hex(),**ext))
    changed_rd=MeshReader(bytes(pending))
    affected=[];node_patches={};skipped=[]
    for m in meshes:
        for si,sec in enumerate(m['sections']):
            identity=(m['data_item'],m['element'],si)
            check=identity in selected
            refs=m['refs']
            pref=refs.get('primitives',0)
            if pref and modified_primitives:
                it=original.item(pref);base=it['data_offset_absolute']+4*sec['firstPrimitiveIndex']
                if any(base<=a<base+4*sec['numPrimitives'] for a in modified_primitives):
                    check=True
            vref=refs.get('packedVertices',0)
            if vref and modified_vertices:
                it=original.item(vref);base=it['data_offset_absolute']+4*sec['firstPackedVertexIndex']
                if any(base<=a<base+4*sec['numPackedVertices'] for a in modified_vertices):check=True
            sref=refs.get('sharedVertices',0)
            if sref and modified_vertices:
                it=original.item(sref);base=it['data_offset_absolute']
                if any(base<=a<base+8*it['count'] for a in modified_vertices):
                    if sec.get('flags'):
                        raise FormatError('Changed shared vertex intersects semantically opaque section')
                    # Only rebuild if this shared vertex is referenced by its primitives.
                    _,used=primitive_aabbs(original,m,si)
                    if used.intersection(modified_vertices):check=True
            if not check:continue
            require(sec['flags']==0,'Affected section has unsupported flags')
            require(0<sec['numPrimitives']<=128,'Cannot rebuild section with >128 or 0 primitives')
            oldbvh,item=raw_item(original,sec['nodes']['item_ref'],4)
            topology(oldbvh,4,sec['numPrimitives'])
            # Source and output both require actual geometry, not only valid node counts.
            before_boxes,_=primitive_aabbs(original,m,si)
            output_m=get_mesh(changed_rd,m['data_item'],m['element'])
            after_boxes,_=primitive_aabbs(changed_rd,output_m,si)
            require(len(before_boxes)==len(after_boxes)==sec['numPrimitives'],'Primitive count changed')
            for k,(a,b) in enumerate(zip(before_boxes,after_boxes)):
                require(len(a)==2 and len(b)==2,'Invalid primitive at %d'%k)
            domain=(sec['domain']['min'][:3],sec['domain']['max'][:3])
            built=build_codec4(after_boxes,domain)
            require(len(built)==len(oldbvh),'New BVH size is not equal to original')
            start=item['data_offset_absolute'];end=start+len(built)
            pair=(start,end)
            require(pair not in node_patches,'Same BVH array shared by multiple affected sections')
            node_patches[pair]=(oldbvh,built)
            affected.append({'data_item':m['data_item'],'element':m['element'],'section':si,
                             'nodes_item':sec['nodes']['item_ref'],'nodes':len(built)//4,
                             'primitive_count':sec['numPrimitives'],
                             'topology_changed_nodes':sum(oldbvh[i]!=built[i] for i in range(3,len(built),4))})
    require(affected,'No editable sections selected')
    # An ITEM can be aliased by a different mesh/section. Overwriting its
    # BVH nodes must not silently alter an unselected graph.
    owner_ids={(x['data_item'],x['element'],x['section']) for x in affected}
    affected_ranges=set(node_patches)
    for owner in meshes:
        for si,s in enumerate(owner['sections']):
            if (owner['data_item'],owner['element'],si) in owner_ids:
                continue
            ref=s.get('nodes',{}).get('item_ref',0)
            if not ref:continue
            other=original.item(ref)
            other_range=(other['data_offset_absolute'],
                         other['data_offset_absolute']+4*other['count'])
            require(other_range not in affected_ranges,
                    'BVH node array shared with another unmodified section; refusing')
    for (start,end),(before,after) in node_patches.items():
        pending[start:end]=after
        for ni in range(len(before)//4):
            old=before[ni*4:ni*4+4];new=after[ni*4:ni*4+4]
            if old!=new:
                changes.append({'kind':'bvh_node','offset':start+4*ni,
                                'old_hex':old.hex(),'new_hex':new.hex(),
                                'node':ni})
    result=bytes(pending)
    assert_same_container(blob,result)
    replay=bytearray(blob)
    seen_positions=set()
    for edit in changes:
        off=edit['offset'];old=bytes.fromhex(edit['old_hex']);new=bytes.fromhex(edit['new_hex'])
        require(len(old)==len(new) and blob[off:off+len(old)]==old,'Binary patch preimage mismatch')
        require(not any(k in seen_positions for k in range(off,off+len(old))),
                'Patch byte ranges overlap')
        seen_positions.update(range(off,off+len(old)))
        replay[off:off+len(new)]=new
    require(bytes(replay)==result,'Undeclared change in binary output')
    verified=MeshReader(result)
    for x in affected:
        m=get_mesh(verified,x['data_item'],x['element']);sec=m['sections'][x['section']]
        boxes,_=primitive_aabbs(verified,m,x['section'])
        raw,_=raw_item(verified,x['nodes_item'],4)
        dom=(sec['domain']['min'][:3],sec['domain']['max'][:3])
        verify_tree(raw,boxes,dom)
    stats={'vertex_changes':len(modified_vertices),'primitive_changes':len(modified_primitives),
           'rebuild_sections':len(affected),'rebuilt_nodes':sum(x['nodes'] for x in affected),
           'changed_bytes':sum(a!=b for a,b in zip(blob,result)),
           'topology_changed_nodes':sum(x['topology_changed_nodes'] for x in affected),
           'byte_length':len(blob),
           'warning':'Same primitive count and fixed ITEM allocations ONLY; top-level BVH, masses, cached contacts etc unchanged; not verified in-game.'}
    return result,stats,changes,affected


def main():
    p=argparse.ArgumentParser(description='Experimental Havok Aabb4 BVH topology rebuild')
    sub=p.add_subparsers(dest='command',required=True)
    e=sub.add_parser('rebuild');e.add_argument('--input',required=True);e.add_argument('--patch',required=True)
    e.add_argument('--out',required=True);e.add_argument('--manifest')
    v=sub.add_parser('verify');v.add_argument('--original',required=True);v.add_argument('--candidate',required=True)
    v.add_argument('--manifest',required=True)
    args=p.parse_args()
    try:
        if args.command=='rebuild':
            src=Path(args.input);out=Path(args.out)
            require(src.resolve()!=out.resolve(),'Refuse to overwrite original file')
            mpath=Path(args.manifest) if args.manifest else Path(str(out)+'.manifest.json')
            require(mpath.resolve()!=out.resolve() and mpath.resolve()!=src.resolve(),'Invalid manifest path')
            old=src.read_bytes();patch=json.loads(Path(args.patch).read_text(encoding='utf-8-sig'))
            new,stats,changes,affected=edit_blob(old,patch)
            doc={'version':VERSION,'source_sha256':sha(old),'output_sha256':sha(new),
                 'stats':stats,'changes':changes,'affected_sections':affected,
                 'warning':'EXPERIMENTAL. BVH tree rebuilt but source ITEM sizes are fixed. No in-game validation.'}
            out.parent.mkdir(parents=True,exist_ok=True);mpath.parent.mkdir(parents=True,exist_ok=True)
            out.write_bytes(new);mpath.write_text(json.dumps(doc,ensure_ascii=False,indent=2),encoding='utf-8')
            print(json.dumps({'output':str(out),'manifest':str(mpath),'stats':stats},indent=2))
        else:
            old=Path(args.original).read_bytes();new=Path(args.candidate).read_bytes()
            manifest=json.loads(Path(args.manifest).read_text(encoding='utf-8-sig'))
            require(sha(old)==manifest['source_sha256'] and sha(new)==manifest['output_sha256'],
                    'SHA256 mismatch')
            assert_same_container(old,new)
            replay=bytearray(old)
            for c in manifest['changes']:
                at=c['offset'];ob=bytes.fromhex(c['old_hex']);nb=bytes.fromhex(c['new_hex'])
                require(len(ob)==len(nb) and old[at:at+len(ob)]==ob,'Patch manifest mismatch')
                replay[at:at+len(nb)]=nb
            require(bytes(replay)==new,'Unlisted data changed')
            rd=MeshReader(new)
            for c in manifest['affected_sections']:
                m=get_mesh(rd,c['data_item'],c['element']);sec=m['sections'][c['section']]
                boxes,_=primitive_aabbs(rd,m,c['section'])
                raw,_=raw_item(rd,c['nodes_item'],4)
                verify_tree(raw,boxes,(sec['domain']['min'][:3],sec['domain']['max'][:3]))
            print('PASS: byte diff, protected sections, rebuilt BVH topology and primitive AABB containment.')
    except (FormatError,ValueError,KeyError,IndexError,TypeError,OverflowError) as ex:
        print('REJECTED:',ex,file=sys.stderr);sys.exit(2)

if __name__=='__main__':main()
