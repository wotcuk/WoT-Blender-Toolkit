# SPDX-License-Identifier: MIT
"""Experimental mesh-section topology count editor for WoT Havok 2020.2.

Updates one existing normal section's count in a shared/multisection mesh.
Rebuilds physical DATA/ITEM arrays for primitives, shared vertex/index, material
run and local Codec4; rebuilds all local and top Codec5 BVHs, coordinates,
section offsets and shape's triangle/key header. Keeps other unknown bytes.

Not a universal file creator: section count stays fixed, requires existing shared
vertex arrays and one material run per section, and disables stale SIMD trees.
"""
import math
import struct
from .havok_stage6_codec import MeshReader, FormatError, pack_shared, sha
from .havok_stage4_mesh import vertex_packed, vertex_shared
from .havok_stage8_refit import primitive_aabbs, union, inside, require
from .havok_stage9_rebuild import build_codec4, verify_tree
from .havok_stage10_dynamic import GrowingTagfile, check_field
from .havok_stage11_requant import _to_shared, _write_aabb, build_codec5, f32
from .havok_blender_bridge import extract_section, havok_xyz, reverse_face as face
from .havok_stage7_bvh import raw_item, walk_tree
from .havok_stage8_refit import topology


def _physical_triangle_count(words):
    """Physical triangles: tombstones are unused keys, NOT quads."""
    return sum(0 if w==0xADDEADDE else
               (1 if ((w>>16)&255)==((w>>24)&255) else 2) for w in words)


def _preserve_tombstones(original_words, new_face_words):
    """Keep opaque primitive records at their original local key positions.

    An edited Blender mesh contains only visible triangles/quads, not tombstone
    placeholders. Existing holes retain their original key/position, while
    new faces are inserted into the non-hole slots and appended at the end.
    For deletions that would move the last hole, fail closed (explicit key
    migration is a separate operation with more cache/reference implications).
    """
    holes=[i for i,w in enumerate(original_words) if w==0xADDEADDE]
    if not holes:
        return list(new_face_words),[]
    last_hole=max(holes)
    needed=(last_hole+1)-len(holes)
    require(len(new_face_words)>=needed,
            'Cannot delete this many faces: existing tombstone key slots must retain their local indices')
    output=[];face=iter(new_face_words)
    for i in range(last_hole+1):
        output.append(0xADDEADDE if i in holes else next(face))
    output.extend(face)
    return output,holes


def _tombstone_boxes(reader,mesh,si):
    """Use original BVH envelopes for unused primitive keys, never invent vertices."""
    section=mesh['sections'][si]
    start=section['firstPrimitiveIndex'];count=section['numPrimitives']
    words=reader.array(mesh['refs']['primitives'],4)[start:start+count]
    holes={i for i,w in enumerate(words) if w==0xADDEADDE}
    if not holes:return {}
    node_raw,_=raw_item(reader,section['nodes']['item_ref'],4)
    domain=(section['domain']['min'][:3],section['domain']['max'][:3])
    topo=walk_tree(node_raw,4,domain,count)
    by_key={rec['key']:rec['bbox'] for rec in topo['records']}
    require(holes.issubset(by_key),'Tombstone key not reachable in original BVH')
    return {key:by_key[key] for key in holes}


def resize_one_section(blob,edited):
    rd=MeshReader(blob)
    di=int(edited['data_item']);el=int(edited['element']);si=int(edited['section'])
    mesh=next((m for m in rd.meshes() if (m['data_item'],m['element'])==(di,el)),None)
    require(mesh is not None and 0<=si<len(mesh['sections']),'Requested section missing')
    secs=mesh['sections'];refs=mesh['refs'];s=secs[si]
    require(all(x['flags']==0 and 0<x['numPrimitives']<=128 and x['numDataRuns']==1 for x in secs),
            'Nonstandard/opaque section or material run; cannot safely resize')
    require(refs['primitives'] and refs['sections'] and refs['sharedVertices'] and refs['sharedVerticesIndex'],
            'This mesh lacks the shared vertex/index ITEM arrays required by this resizing path')
    faces=[face(f) for f in edited['faces']]
    verts=[havok_xyz(p) for p in edited['vertices']]
    require(1<=len(faces)<=128,'1..128 visible faces per section; section splitting not yet implemented')
    require(3<=len(verts)<=255,'3..255 local vertices per section; section splitting not yet implemented')
    require(all(len(f) in (3,4) and len(set(f))==len(f) and all(type(i)==int and 0<=i<len(verts) for i in f) for f in faces),
            'Only valid triangle/quad faces referencing this section vertices')
    require(all(math.isfinite(v) for xyz in verts for v in xyz),'Invalid coordinate')
    original=extract_section(rd,mesh,si)
    require(list(edited['local_slots'])==original['local_slots'],'Original local slot correspondence lost')
    old_num_prim=s['numPrimitives']
    old_section_words=rd.array(refs['primitives'],4)[s['firstPrimitiveIndex']:s['firstPrimitiveIndex']+old_num_prim]
    orig=rd.read(di)[el];tree=orig['meshTree']
    # Aliased vertex/section/primitive data would need another owner's cache rebuild.
    for name in ('sections','primitives','sharedVertices','sharedVerticesIndex','primitiveDataRuns'):
        idx=(refs.get(name) if name in refs else tree['primitiveDataRuns']['item_ref'])
        owners=0
        for other in rd.meshes():
            o=other['refs'].get(name,0) if name in refs else rd.read(other['data_item'])[other['element']]['meshTree']['primitiveDataRuns']['item_ref']
            owners+=int(bool(idx) and idx==o)
        require(owners==1,'Aliased %s ITEM would corrupt other shape geometry'%name)
    old_dom=(mesh['domain']['min'][:3],mesh['domain']['max'][:3])
    # Always widen all root axes: keeps re-encoded shared endpoints inside
    # both section and top-level domain after float32 rounding.
    sect_exts=[(x['domain']['min'][:3],x['domain']['max'][:3]) for x in secs]
    combined=union([old_dom]+sect_exts+[(list(v),list(v)) for v in verts])
    root=([f32(combined[0][k]-max(.01,.002*(combined[1][k]-combined[0][k]))) for k in range(3)],
          [f32(combined[1][k]+max(.01,.002*(combined[1][k]-combined[0][k]))) for k in range(3)])
    # Preserve real shared-vertex identity for every retained original vertex.
    # Stage12 previously allocated fresh shared records for *all* vertices of
    # the edited section, silently severing aliases across neighboring sections.
    old_shared=rd.array(refs['sharedVertices'],8)
    original_slots=list(rd.slots(mesh,si))
    original_ids=edited.get('vertex_orig_ids')
    if original_ids is None:
        if len(verts)<len(original_slots):
            raise FormatError('Stable imported vertex IDs required for vertex deletion; reimport from v0.15')
        original_ids=list(range(1,len(original_slots)+1))+[0]*(len(verts)-len(original_slots))
    require(len(original_ids)==len(verts) and
            len([v for v in original_ids if v>0])==len(set(v for v in original_ids if v>0)),
            'Blender vertex origin IDs invalid or duplicated')
    old_positions=[vertex_shared(q,*old_dom) for q in old_shared]
    source_reuse={}
    added=[]
    local_shared=[]
    for vertex_number,(pt,vid) in enumerate(zip(verts,original_ids)):
        if vid>0:
            require(vid<=len(original_slots),'Invalid original vertex ID')
            old_slot=original_slots[vid-1]
        else:
            old_slot=None
        if old_slot is not None and old_slot['kind']=='shared':
            global_index=old_slot['index']
            if global_index in source_reuse:
                require(all(abs(source_reuse[global_index][k]-pt[k])<=1e-5 for k in range(3)),
                        'Two local aliases reference same shared vertex with conflicting coordinates')
            source_reuse[global_index]=pt
            local_shared.append(global_index)
        else:
            # New vertices, and old packed-only vertices converted to shared
            # representation to handle freely resized section topology.
            global_index=len(old_shared)+len(added)
            added.append(pt)
            local_shared.append(global_index)
    for idx,pt in source_reuse.items(): old_positions[idx]=pt
    new_shared=[_to_shared(pt,root) for pt in old_positions+added]
    require(len(new_shared)<=65535,'Shared vertex index exceeds uint16')
    new_idx=rd.array(refs['sharedVerticesIndex'],2)
    first_new_shared=len(new_idx)
    new_idx.extend(local_shared)
    # Build a local quad/triangle primitive list where every referenced vertex
    # is shared (packed count is set to zero for this section only).
    new_words=[]
    for f in faces:
        inds=list(f)
        if len(inds)==3:inds.append(inds[-1])
        new_words.append(bytes(inds))
    old_prims=rd.array(refs['primitives'],4)
    current_words,holes=_preserve_tombstones(old_section_words,[int.from_bytes(w,'little') for w in new_words])
    require(1<=len(current_words)<=128,'BVH supports at most 128 primitive keys including tombstones')
    delta_prim=len(current_words)-old_num_prim
    fst=s['firstPrimitiveIndex']
    require(fst+old_num_prim<=len(old_prims),'Old primitive range invalid')
    remapped=old_prims[:fst]+current_words+old_prims[fst+old_num_prim:]
    all_primitive_bytes=b''.join(struct.pack('<I',v) for v in remapped)
    # Tombstone keys may consume 1 OR 2 historical triangle keys. Preserve
    # this pre-existing key reservation, while counting real triangles only.
    old_tri=_physical_triangle_count(old_prims)
    new_tri=_physical_triangle_count(remapped)
    delta_tri=new_tri-old_tri
    old_key_count=tree['numPrimitiveKeys']
    require(old_key_count>=old_tri,'Original primitive-key count below real triangle count')
    new_key_count=old_key_count+delta_tri
    require(new_key_count>=new_tri,'Primitive-key reservations underflow')
    lastsec=secs[-1]
    final_last_words=(current_words
                      if si==len(secs)-1 else old_prims[lastsec['firstPrimitiveIndex']:lastsec['firstPrimitiveIndex']+lastsec['numPrimitives']])
    require(bool(final_last_words),'Last section has no primitive')
    last_word=final_last_words[-1]
    final_local_key=2*(len(final_last_words)-1) + (1 if last_word==0xADDEADDE else int(((last_word>>16)&255)!=((last_word>>24)&255)))
    maxkey=(len(secs)-1)*256+final_local_key
    needed_bits=max(1,maxkey.bit_length())
    require(maxkey<0xffffffff and needed_bits<=32,'Primitive key exceeds representable uint32')
    # Owner shape fields contain triangleInterior bits keyed by section index
    # times 256 + local primitive*2; not a densely packed triangle ordinal.
    owners=[]
    for it in rd.items[1:]:
        if it['type']!='hknpCompressedMeshShape':continue
        for k,o in enumerate(rd.read(it['index'])):
            if o.get('data',{}).get('item_ref')==di:owners.append((it,k,o))
    require(len(owners)==1,'Ambiguous hknpCompressedMeshShape owner')
    shape_item,shape_element,shape=owners[0]
    require(shape['numTriangles']==old_tri,'Original shape triangle count inconsistent')
    bitref=shape['triangleIsInterior']['words']['item_ref']
    require(bitref!=0,'Shape has no triangle interior bitmap')
    oldbits=rd.array(bitref,4)
    bits=int.from_bytes(b''.join(struct.pack('<I',v) for v in oldbits),'little')
    # Explicitly clear target section's 256-bit key slot. Other section flags
    # stay attached to their original local keys despite moved primitive ranges.
    mask=((1<<256)-1)<<(si*256)
    bits &= ~mask
    new_num_bits=maxkey+1
    bits &= (1<<new_num_bits)-1
    bit_count=(new_num_bits+31)//32
    new_bit_bytes=bits.to_bytes(bit_count*4,'little')
    # Reusable material run format (usually [0xffff,0,numPrimitives]). Make a
    # dedicated run instead of overwriting a run referenced by another section.
    runref=tree['primitiveDataRuns']['item_ref']
    run=rd.item(runref)
    require(run['stride_bytes']==4,'Unknown primitive material run layout')
    runs=rd.array(runref,4)
    require(s['firstDataRunIndex']<len(runs),'Invalid section material run')
    oldrun=struct.pack('<I',runs[s['firstDataRunIndex']])
    require(oldrun[2]==0 and oldrun[3]==old_num_prim,'Material run not a full primitive range')
    new_run=bytes((oldrun[0],oldrun[1],0,len(current_words)))
    require(len(runs)<0xffffffff,'Too many material runs')
    newrunidx=len(runs)
    newrunraw=b''.join(struct.pack('<I',v) for v in runs)+new_run
    gw=GrowingTagfile(blob)
    for typ,fields in (
        ('hkcdStaticMeshTree::Section',{'domain':16,'firstSharedVertexIndex':76,'firstPrimitiveIndex':80,'firstDataRunIndex':84,'numPackedVertices':88,'numPrimitives':89,'leafIndex':92}),
        ('hkcdStaticMeshTree::Base',{'domain':16,'numPrimitiveKeys':48,'bitsPerKey':52,'maxKeyValue':56}),
        ('hknpCompressedMeshShape',{'numTriangles':40,'triangleIsInterior':32}),
        ('hknpCompressedMeshShapeData',{'hasSimdTree':116}),
    ):
        for field,off in fields.items():check_field(rd,typ,field,off)
    gw.relocate(refs['primitives'],all_primitive_bytes,len(remapped))
    gw.relocate(refs['sharedVertices'],b''.join(struct.pack('<Q',v) for v in new_shared),len(new_shared))
    gw.relocate(refs['sharedVerticesIndex'],b''.join(struct.pack('<H',v) for v in new_idx),len(new_idx))
    gw.relocate(runref,newrunraw,len(runs)+1)
    gw.relocate(bitref,new_bit_bytes,bit_count)
    secit=rd.item(refs['sections'])
    require(secit['stride_bytes']==96,'Section ITEM stride changed')
    for k,sec in enumerate(secs):
        pos=secit['data_offset_absolute']+96*k
        if k==si:
            gw.modify(pos+76,struct.pack('<I',first_new_shared),'section.firstSharedVertexIndex')
            gw.modify(pos+84,struct.pack('<I',newrunidx),'section.firstDataRunIndex')
            gw.modify(pos+88,b'\0','section.numPackedVertices')
            gw.modify(pos+89,bytes((len(current_words),)),'section.numPrimitives')
        elif k>si:
            gw.modify(pos+80,struct.pack('<I',sec['firstPrimitiveIndex']+delta_prim),'section.firstPrimitiveIndex')
    dataoff=rd.item(di)['data_offset_absolute']+128*el
    gw.modify(dataoff+48,struct.pack('<I',new_key_count),'mesh.numPrimitiveKeys')
    gw.modify(dataoff+56,struct.pack('<I',maxkey),'mesh.maxKeyValue')
    if needed_bits>tree['bitsPerKey']:
        gw.modify(dataoff+52,struct.pack('<I',needed_bits),'mesh.bitsPerKey')
    orgshapeoff=shape_item['data_offset_absolute']+shape_element*shape_item['stride_bytes']
    gw.modify(orgshapeoff+40,struct.pack('<I',new_tri),'shape.numTriangles')
    gw.modify(orgshapeoff+36,struct.pack('<I',new_num_bits),'shape.triangleIsInterior.numBits')
    # Domain patch uses complete existing float4 payload and preserves W.
    for k in range(3):
        gw.modify(dataoff+16+4*k,struct.pack('<f',root[0][k]),'mesh.domain.min')
        gw.modify(dataoff+32+4*k,struct.pack('<f',root[1][k]),'mesh.domain.max')
    if orig['hasSimdTree']:
        gw.modify(dataoff+96,struct.pack('<I',0),'simdTree.nodes=null')
        gw.modify(dataoff+116,b'\0','hasSimdTree=false')
    # Decode new physical positions; update every section AABB and BVH. Arrays
    # are now relocated so all their addresses are resolved from new ITEM table.
    intermediate=gw.produce();newrd=MeshReader(intermediate)
    newmesh=next(m for m in newrd.meshes() if (m['data_item'],m['element'])==(di,el))
    require(len(newmesh['sections'])==len(secs),'Section count unexpectedly changed')
    sector_boxes=[];node_updates=[]
    for k,sec in enumerate(newmesh['sections']):
        old_holes=_tombstone_boxes(rd,mesh,k)
        boxes,_=primitive_aabbs(newrd,newmesh,k,old_holes)
        geom=union(boxes)
        original_domain=(secs[k]['domain']['min'][:3],secs[k]['domain']['max'][:3])
        # Keep original section domain, but expand and pad on ALL axes so
        # float32 re-quantization cannot escape tight parent boxes.
        lo=[];hi=[]
        for ax in range(3):
            mn=min(geom[0][ax],original_domain[0][ax]);mx=max(geom[1][ax],original_domain[1][ax]);
            pad=max(.0001,.001*(mx-mn));lo.append(f32(mn-pad));hi.append(f32(mx+pad))
        secdomain=(lo,hi)
        require(inside(secdomain,root,.001),'Section exceeds expanded root domain')
        # Patch section domain and rebuild its local Codec4 tree. If the node
        # count changes, change the ITEM allocation instead of truncating.
        original_at=secit['data_offset_absolute']+96*k
        for ax in range(3):
            gw.modify(original_at+16+4*ax,struct.pack('<f',lo[ax]),'section.domain.min')
            gw.modify(original_at+32+4*ax,struct.pack('<f',hi[ax]),'section.domain.max')
        built=build_codec4(boxes,secdomain)
        node_item=secs[k]['nodes']['item_ref']
        require(node_item!=0,'Missing local BVH')
        it=rd.item(node_item)
        if len(built)!=4*it['count']:
            gw.relocate(node_item,built,len(built)//4)
        else:
            gw.modify(it['data_offset_absolute'],built,'section.Codec4')
        sector_boxes.append(secdomain)
        node_updates.append({'section':k,'nodes':len(built)//4})
    topraw=build_codec5(sector_boxes,root)
    topitem=tree['nodes']['item_ref'];top=rd.item(topitem)
    require(top['count']*5==len(topraw),'Top Codec5 node count changed')
    gw.modify(top['data_offset_absolute'],topraw,'top.Codec5')
    for node,desc in topology(topraw,5,len(secs)).items():
        key=desc['key']
        if key is not None:
            require(node<=65535,'Section leafIndex exceeds u16')
            gw.modify(secit['data_offset_absolute']+96*key+92,struct.pack('<H',node),'section.leafIndex')
    final=gw.produce()
    verify=MeshReader(final)
    vm=next(m for m in verify.meshes() if (m['data_item'],m['element'])==(di,el))
    require(verify.read(di)[el]['meshTree']['numPrimitiveKeys']==new_key_count,'Changed primitive key count inconsistent')
    require(verify.read(shape_item['index'])[shape_element]['numTriangles']==new_tri,'Changed shape triangle count inconsistent')
    require(len(verify.array(refs['primitives'],4))==len(remapped),'Rebuilt primitives wrong')
    from .havok_stage7_bvh import walk_tree
    top_raw,_=raw_item(verify,topitem,5)
    topv=walk_tree(top_raw,5,(vm['domain']['min'],vm['domain']['max']),len(vm['sections']))
    require(topv['leaves']==len(vm['sections']),'Codec5 leaf coverage mismatch')
    for k,section in enumerate(vm['sections']):
        boxes,_=primitive_aabbs(verify,vm,k,_tombstone_boxes(rd,mesh,k))
        raw,_=raw_item(verify,section['nodes']['item_ref'],4)
        verify_tree(raw,boxes,(section['domain']['min'][:3],section['domain']['max'][:3]))
    return final,{'version':'12.0 EXPERIMENTAL','source_sha256':sha(blob),'output_sha256':sha(final),
                  'old_size':len(blob),'new_size':len(final),'old_primitives':len(old_prims),
                  'new_primitives':len(remapped),'old_triangles':old_tri,'new_triangles':new_tri,
                  'updated_section':si,'preserved_tombstone_keys':holes,'new_vertices_in_section':len(verts),
                  'new_shared_vertices_total':len(new_shared),'relocations':gw.relocations,
                  'local_bvh':node_updates,'simd_disabled':bool(orig['hasSimdTree']),
                  'warning':'Same number of sections; 1..128 faces/section, <=255 vertices; SIMD disabled; physics caches stale; not game validated.'}
