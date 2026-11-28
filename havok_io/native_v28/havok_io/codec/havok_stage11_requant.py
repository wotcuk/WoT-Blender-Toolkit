# SPDX-License-Identifier: MIT
"""Experimental Havok 2020.2 multi-section adaptive coordinate domain writer.

Maintains ITEM indices/counts and triangle/quad counts. Supports vertex motion beyond
old quantization domains, using fresh packed codecs, shared domain, section Codec4
and root Codec5 trees. SIMD midphase is disabled for affected meshes as a best-effort
workaround: this is NOT proof that the WoT runtime accepts the result.
"""
import math
import struct
from collections import defaultdict

from .havok_stage6_codec import MeshReader, FormatError, sha, pack_packed, pack_shared, unpack_packed, unpack_shared
from .havok_stage4_mesh import vertex_packed, vertex_shared
from .havok_stage8_refit import primitive_aabbs, union, inside, encode_aabb, topology, require
from .havok_stage9_rebuild import build_codec4, verify_tree
from .havok_blender_bridge import blender_xyz, havok_xyz, f32, extract_section, reverse_face as face


def _aabb_union(a,b):
    return ([min(a[0][i],b[0][i]) for i in range(3)],[max(a[1][i],b[1][i]) for i in range(3)])

def _aabb(pts):
    return ([min(p[k] for p in pts) for k in range(3)], [max(p[k] for p in pts) for k in range(3)])

def _pad_box(base, points, min_pad=0.0001):
    lo=[float(x) for x in base[0][:3]];hi=[float(x) for x in base[1][:3]]
    for p in points:
        for k in range(3):
            lo[k]=min(lo[k],p[k]); hi[k]=max(hi[k],p[k])
    changed=any(lo[k]<base[0][k]-1e-8 or hi[k]>base[1][k]+1e-8 for k in range(3))
    if changed:
        for k in range(3):
            pad=max(min_pad,(hi[k]-lo[k])*0.001)
            if lo[k]<base[0][k]-1e-8:lo[k]-=pad
            if hi[k]>base[1][k]+1e-8:hi[k]+=pad
    return (lo,hi),changed

def _pack_aabb(box):
    # hkAabb: two float4 vectors, the fourth component is reserved and preserved
    return struct.pack('<3f',*box[0])+struct.pack('<3f',*box[1])

def _write_aabb(buf,at,box):
    for k in range(3):
        struct.pack_into('<f',buf,at+4*k,f32(box[0][k]))
        struct.pack_into('<f',buf,at+16+4*k,f32(box[1][k]))

def _quant(v,lo,hi,qmax):
    if hi==lo:
        require(abs(v-lo)<0.0001,'Unrepresentable zero-width quantization')
        return 0
    val=round((v-lo)/(hi-lo)*qmax)
    require(0<=val<=qmax,'New quantization domain still too small')
    return val

def _make_packed_codec(coords):
    lo=[];sc=[]
    for k,qmax in enumerate((2047,2047,1023)):
        vals=[p[k] for p in coords]
        vmin,vmax=min(vals),max(vals)
        span=vmax-vmin
        pad=max(2e-6,span*0.001)
        start=f32(vmin-pad);stop=f32(vmax+pad)
        scale=f32((stop-start)/qmax)
        require(math.isfinite(scale) and scale>0,'Invalid packed codec scale')
        lo.append(start);sc.append(scale)
    return lo+sc

def _to_packed(pt,codec):
    q=[]
    for k,lim in enumerate((2047,2047,1023)):
        qval=round((pt[k]-codec[k])/codec[3+k]);require(0<=qval<=lim,'Packed rebase overflow')
        q.append(int(qval))
    return pack_packed(q)

def _to_shared(pt,domain):
    return pack_shared([_quant(pt[k],domain[0][k],domain[1][k],mx)
                        for k,mx in enumerate((2097151,2097151,4194303))])

def build_codec5(boxes,domain):
    """Codec5: preorder node; internal payload 0x8000 | number of left leaves.
    Following child = current + 1; right child = current + 2*left_leaf_count.
    """
    count=len(boxes)
    require(1<=count<=32767,'Codec5 section count exceeds addressable range')
    require(inside(union(boxes),domain,2e-5),'Section outside mesh domain')
    out=[]
    def emit(keys,parent,depth):
        require(depth<=64,'Codec5 depth too large')
        bounds=union([boxes[i] for i in keys])
        q,decoded=encode_aabb(parent,bounds)
        at=len(out);out.append(None)
        if len(keys)==1:
            out[at]=q+struct.pack('>H',keys[0])
            return
        axis=max(range(3),key=lambda d:max((boxes[i][0][d]+boxes[i][1][d])/2 for i in keys)-min((boxes[i][0][d]+boxes[i][1][d])/2 for i in keys))
        keys=sorted(keys,key=lambda i:((boxes[i][0][axis]+boxes[i][1][axis])/2,i))
        left=keys[:len(keys)//2];right=keys[len(keys)//2:]
        out[at]=q+struct.pack('>H',0x8000 | len(left))
        emit(left,decoded,depth+1)
        require(len(out)==at+2*len(left),'Codec5 preorder disagreement')
        emit(right,decoded,depth+1)
    emit(list(range(count)),domain,0)
    raw=b''.join(out)
    topology(raw,5,count)
    return raw


def free_vertex_export(source, objects):
    """Edited objects: dicts from Blender bridge._snapshot. Keeps all original ITEMS.

    An omitted object is treated as an unchanged section. If the same shared vertex
    appears in multiple objects, only explicitly changed copies drive its new value.
    """
    rd=MeshReader(source)
    mesh_map={(m['data_item'],m['element']):m for m in rd.meshes()}
    groups=defaultdict(list)
    for obj in objects:
        di,el,si=(int(obj[k]) for k in ('data_item','element','section'))
        require((di,el) in mesh_map and 0<=si<len(mesh_map[(di,el)]['sections']),'Unknown mesh section')
        groups[(di,el)].append(obj)
    data=bytearray(source)
    touched=[]; reports=[];used_offsets={}
    # Meshes may share array ITEMs. Reject edits to aliased storage with different domains.
    item_owners=defaultdict(set)
    for mesh_id,mesh in mesh_map.items():
        for name in ('packedVertices','sharedVertices','sharedVerticesIndex','primitives','sections'):
            if mesh['refs'].get(name):item_owners[mesh['refs'][name]].add(mesh_id)
    for mid,changes in groups.items():
        mesh=mesh_map[mid]
        rd_mesh=rd.read(mid[0])[mid[1]]
        sections=mesh['sections']; refs=mesh['refs']
        planned_packed={};planned_shared={};planned_prim={};edited_sects=set()
        for obj in changes:
            si=int(obj['section']);section=sections[si]
            require(section['flags']==0,'Special section is opaque')
            before=extract_section(rd,mesh,si)
            require(list(obj['local_slots'])==before['local_slots'],'Havok local slot mapping changed')
            require(len(obj['faces'])==len(before['faces']) and len(obj['vertices'])==len(before['vertices']),
                    'Changing vertex/face COUNT on shared/multi-section mesh requires new allocator (not supported by free-move writer)')
            old_slots={x['local']:x for x in rd.slots(mesh,si)}
            for i,(old,new) in enumerate(zip(before['vertices'],obj['vertices'])):
                require(len(new)==3 and all(math.isfinite(float(v)) for v in new),'Nonfinite/invalid vertex')
                if all(f32(float(a))==float(b) for a,b in zip(new,old)):continue
                slot=old_slots[before['local_slots'][i]]
                at=slot['byte_offset'];pt=havok_xyz(new)
                target=planned_packed if slot['kind']=='packed' else planned_shared
                if at in target:
                    require(max(abs(pt[k]-target[at][1][k]) for k in range(3))<1e-6,
                            'Two Blender objects changed the same shared vertex differently')
                target[at]=(slot,pt)
                edited_sects.add(si)
            for j,(old,new) in enumerate(zip(before['faces'],obj['faces'])):
                new=tuple(new);old=tuple(old)
                require(len(new)==len(old),'Triangle/quad classification cannot change in fixed-topology mode')
                require(all(type(k)==int and 0<=k<len(before['local_slots']) for k in new) and len(set(new))==len(new),
                        'Invalid face vertex indices')
                if new==old:continue
                primidx=section['firstPrimitiveIndex']+before['primitive_positions'][j]
                pri=rd.item(refs['primitives']);off=pri['data_offset_absolute']+4*primidx
                l=[before['local_slots'][k] for k in face(new)]
                if len(l)==3:l.append(l[-1])
                require(off not in planned_prim,'Overlapping primitive edits')
                planned_prim[off]=bytes(l)
                edited_sects.add(si)
        if not edited_sects:
            continue
        # Indexed arrays may be reused elsewhere. A domain rebase must not change
        # geometry of a different mesh without visiting its dependent BVHs.
        for nm in ('packedVertices','sharedVertices','sections','primitives'):
            idx=refs.get(nm,0)
            if idx:require(item_owners[idx]=={mid},'Aliased %s ITEM %d cannot be rebased safely'%(nm,idx))
        for at,new in planned_prim.items():data[at:at+4]=new
        # Gather packed originals and edited physical coordinates PER SECTION.
        packed_by_sec={};new_packed_codecs={}
        pitem=rd.item(refs['packedVertices']) if refs['packedVertices'] else None
        if pitem:
            raw_packed=rd.array(refs['packedVertices'],4)
            for si,s in enumerate(sections):
                if s['flags']:continue
                pts=[]
                for k in range(s['numPackedVertices']):
                    index=s['firstPackedVertexIndex']+k
                    require(index<len(raw_packed),'Packed range exceeds array')
                    off=pitem['data_offset_absolute']+4*index
                    pts.append(planned_packed[off][1] if off in planned_packed else vertex_packed(raw_packed[index],s['codecParms']))
                packed_by_sec[si]=pts
        # Decide whether the global 21/21/22-bit domain must grow.
        old_domain=(mesh['domain']['min'][:3],mesh['domain']['max'][:3])
        moves=[p for _,p in list(planned_packed.values())+list(planned_shared.values())]
        # Always make a conservative root when the geometry changes: an old root
        # may coincide with a section bound, so widening only the moved axis
        # would leave the section's BVH domain slightly outside its parent.
        all_old_bounds=[old_domain]+[(s['domain']['min'][:3],s['domain']['max'][:3]) for s in sections]
        root_base=union(all_old_bounds)
        for pt in moves:
            root_base=_aabb_union(root_base,(pt,pt))
        root_lo=[];root_hi=[]
        for k in range(3):
            pad=max(0.01,0.002*(root_base[1][k]-root_base[0][k]))
            root_lo.append(f32(root_base[0][k]-pad))
            root_hi.append(f32(root_base[1][k]+pad))
        root=(root_lo,root_hi)
        root_expanded=True
        mesh_off=rd.item(mid[0])['data_offset_absolute']+mid[1]*128
        if root_expanded:_write_aabb(data,mesh_off+16,root)
        # All shared entries must be re-quantized if the global domain grows.
        shareditem=rd.item(refs['sharedVertices']) if refs['sharedVertices'] else None
        if shareditem:
            raw_shared=rd.array(refs['sharedVertices'],8)
            for i,val in enumerate(raw_shared):
                off=shareditem['data_offset_absolute']+8*i
                if not root_expanded and off not in planned_shared:continue
                pt=planned_shared[off][1] if off in planned_shared else vertex_shared(val,*old_domain)
                struct.pack_into('<Q',data,off,_to_shared(pt,root))
        elif planned_shared:raise FormatError('Shared edit has no shared ITEM')
        # Expand the packed-vertex codec only for affected/overflowing sections.
        for si,s in enumerate(sections):
            if s['flags']:continue
            pts=packed_by_sec.get(si,[])
            if not pts:continue
            from .havok_stage6_codec import q_from_coord
            needs_rebase=False
            for k,pt in enumerate(pts):
                off=pitem['data_offset_absolute']+4*(s['firstPackedVertexIndex']+k)
                if off not in planned_packed:continue
                slot=planned_packed[off][0]
                try:q_from_coord(pt,slot)
                except FormatError: needs_rebase=True
            if not needs_rebase:
                for k,pt in enumerate(pts):
                    off=pitem['data_offset_absolute']+4*(s['firstPackedVertexIndex']+k)
                    if off in planned_packed:
                        q=q_from_coord(pt,planned_packed[off][0]);struct.pack_into('<I',data,off,pack_packed(q))
            else:
                codec=_make_packed_codec(pts)
                for k,pt in enumerate(pts):
                    off=pitem['data_offset_absolute']+4*(s['firstPackedVertexIndex']+k)
                    require(off not in used_offsets,'Packed ITEM vertex alias across sections')
                    used_offsets[off]=mid
                    struct.pack_into('<I',data,off,_to_packed(pt,codec))
                sn_item=rd.item(refs['sections'])
                at=sn_item['data_offset_absolute']+si*96+48
                struct.pack_into('<6f',data,at,*codec)
                new_packed_codecs[si]=codec
        # Decode new geometry, then build each affected section BVH.
        mid_reader=MeshReader(bytes(data))
        mid_mesh=next(m for m in mid_reader.meshes() if (m['data_item'],m['element'])==mid)
        sec_item=rd.item(refs['sections'])
        section_boxes=[]
        for si,s in enumerate(sections):
            if s['flags']:
                require(not root_expanded,'Opaque section would require top-level BVH rebuild')
                section_boxes.append((s['domain']['min'][:3],s['domain']['max'][:3]));continue
            geometry,offsets=primitive_aabbs(mid_reader,mid_mesh,si)
            require(len(geometry)==s['numPrimitives'],'Primitive count mismatch')
            box=union(geometry)
            old_box=(s['domain']['min'][:3],s['domain']['max'][:3])
            new_box,expand=_pad_box(old_box,box,min_pad=0.0001)
            # If root was expanded, root includes original section bounds and new positions.
            require(inside(new_box,root,0.0005),'Section domain escaped updated root')
            if expand:
                _write_aabb(data,sec_item['data_offset_absolute']+si*96+16,new_box)
                touched.append({'mesh':mid,'section':si,'section_domain_expanded':True})
            else:new_box=old_box
            section_boxes.append(new_box)
            if (si in edited_sects or root_expanded or expand or si in new_packed_codecs):
                built=build_codec4(geometry,new_box)
                nodes=rd.item(s['nodes']['item_ref'])
                require(nodes['count']*4==len(built),'Codec4 node count requires reallocating')
                data[nodes['data_offset_absolute']:nodes['data_offset_absolute']+len(built)]=built
                touched.append({'mesh':mid,'section':si,'section_bvh_rebuilt':True,'nodes':nodes['count']})
        # Rebuild two-level global tree, with unchanged Codec5 node cardinality.
        toproot=rd_mesh['meshTree']['nodes']['item_ref']
        require(toproot!=0,'Cannot modify a nonempty mesh with no Codec5 tree')
        topitem=rd.item(toproot)
        new_top=build_codec5(section_boxes,root)
        require(topitem['count']*5==len(new_top),'Codec5 count differs; relocation required')
        data[topitem['data_offset_absolute']:topitem['data_offset_absolute']+len(new_top)]=new_top
        # Section.leafIndex must track Codec5 leaf positions after topological
        # rebuild, otherwise the runtime may address a stale leaf.
        for node,desc in topology(new_top,5,len(sections)).items():
            key=desc['key']
            if key is not None:
                require(node<=65535,'Codec5 leaf index does not fit uint16')
                struct.pack_into('<H',data,sec_item['data_offset_absolute']+96*key+92,node)
        # SIMD accelerator is stale after editing. Stage10 uses same invalidation;
        # not claimed runtime-safe; validation must be carried out in game.
        if rd_mesh['hasSimdTree']:
            struct.pack_into('<I',data,mesh_off+96,0)
            data[mesh_off+116]=0
        reports.append({'mesh':mid,'root_expanded':root_expanded,'packed_sections_rebased':list(new_packed_codecs),
                        'edited_sections':sorted(edited_sects),'simd_tree_disabled':bool(rd_mesh['hasSimdTree']),
                        'top_nodes_rebuilt':topitem['count']})
    out=bytes(data)
    require(len(out)==len(source),'Fixed-topology adaptive writer cannot change Havok length')
    check=MeshReader(out)
    for report in reports:
        mid=tuple(report['mesh']);m=next(m for m in check.meshes() if (m['data_item'],m['element'])==mid)
        boxes=[]
        for si,s in enumerate(m['sections']):
            if s['flags']:
                boxes.append((s['domain']['min'][:3],s['domain']['max'][:3]));continue
            primboxes,_=primitive_aabbs(check,m,si)
            domain=(s['domain']['min'][:3],s['domain']['max'][:3])
            if si in report['edited_sections'] or report['root_expanded'] or si in report['packed_sections_rebased']:
                from .havok_stage7_bvh import raw_item
                br,_=raw_item(check,s['nodes']['item_ref'],4)
                verify_tree(br,primboxes,domain)
            boxes.append(domain)
        if boxes:
            rawitem=check.item(check.read(mid[0])[mid[1]]['meshTree']['nodes']['item_ref'])
            raw=out[rawitem['data_offset_absolute']:rawitem['data_offset_absolute']+5*rawitem['count']]
            topology(raw,5,len(boxes))
    return out,{'version':'0.12-beta','source_sha256':sha(source),'output_sha256':sha(out),
                'changed_bytes':sum(x!=y for x,y in zip(source,out)),'meshes':reports,
                'notes':'Fixed vertex/face cardinality. Global and section domains can expand. SIMD invalidated, game runtime not verified.'}
