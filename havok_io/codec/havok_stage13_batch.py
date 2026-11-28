# SPDX-License-Identifier: MIT
"""Havok 2020.2 multi-section batch writer.

Separately validates each edited Blender section, processes count-changing sections
with the existing relocatable DATA/ITEM writer, then applies remaining fixed
count geometry edits. Never treats unmodified imports as a request to alter bits.
"""
import math
import hashlib
from collections import defaultdict
from .havok_stage6_codec import MeshReader
from .havok_blender_bridge import extract_section, f32, sha, write_fixed_vertex_edits
from .havok_stage12_multi_resize import resize_one_section
from .havok_stage10_dynamic import export_model, grow_mesh
from .havok_stage11_requant import _make_packed_codec, _to_packed, _pad_box
from .havok_stage6_codec import unpack_packed
from .havok_stage8_refit import require


def _changed(before, obj):
    if len(before['faces'])!=len(obj['faces']) or len(before['vertices'])!=len(obj['vertices']): return True
    if [tuple(x) for x in before['faces']]!=[tuple(x) for x in obj['faces']]:return True
    # A Blender f32 roundtrip is a valid no-op for source coordinates.
    return any(any(abs(f32(float(x))-float(y))>1e-6 for x,y in zip(a,b)) for a,b in zip(obj['vertices'],before['vertices']))


def _relink(raw, obj):
    rd=MeshReader(raw)
    mesh=next((m for m in rd.meshes() if (m['data_item'],m['element'])==(obj['data_item'],obj['element'])),None)
    require(mesh is not None,'Rebased Havok mesh no longer exists')
    cur=extract_section(rd,mesh,obj['section'])
    require(len(obj['vertices'])>=3 and len(obj['faces'])>=1,'Empty output section is unsupported')
    # Existing Blender order must still represent the same positions as prior to
    # this section's edit; all preceding writes leave other section vertex order.
    return {**obj, 'local_slots':cur['local_slots']}


def _single_packed_resize(raw, obj):
    """Stage10 path for one-section packed mesh (no shared arrays)."""
    from .havok_stage6_codec import MeshReader
    from .havok_stage4_mesh import vertex_packed
    from collections import defaultdict,deque
    import struct
    di,el=obj['data_item'],obj['element']
    rd=MeshReader(raw)
    mesh=next(m for m in rd.meshes() if (m['data_item'],m['element'])==(di,el))
    doc=export_model(raw,di,el,0)
    pts=[(float(x),float(z),-float(y)) for x,y,z in obj['vertices']]
    require(all(math.isfinite(v) for p in pts for v in p),'Nonfinite vertex')
    codec=_make_packed_codec(pts)
    coords=[list(unpack_packed(_to_packed(pt,codec))) for pt in pts]
    base=(mesh['domain']['min'][:3],mesh['domain']['max'][:3])
    dom,_=_pad_box(base,pts,0.01)
    prim=[]
    for poly in obj['faces']:
        vs=list(poly)
        require(len(vs) in (3,4) and len(set(vs))==len(vs),'Only triangles and quads')
        if len(vs)==3:vs.append(vs[-1])
        prim.append(vs)
    # The raw primitive array may contain unused key slots invisible in Blender.
    # Reinsert them at their original positions, never make them real faces.
    from .havok_stage12_multi_resize import _preserve_tombstones
    old_words=rd.array(mesh['refs']['primitives'],4)
    rec_words,_=_preserve_tombstones(old_words,[int.from_bytes(bytes(row),'little') for row in prim])
    prim=[list(w.to_bytes(4,'little')) for w in rec_words]
    owners=[]
    for it in rd.items[1:]:
        if it['type']=='hknpCompressedMeshShape':
            for i,o in enumerate(rd.read(it['index'])):
                if o.get('data',{}).get('item_ref')==di:owners.append(o)
    require(len(owners)==1,'Ambiguous compressed mesh owner')
    it=rd.item(owners[0]['triangleIsInterior']['words']['item_ref'])
    bits=int.from_bytes(raw[it['data_offset_absolute']:it['data_offset_absolute']+it['count']*4],'little')
    lookup=defaultdict(deque);pos=0
    for i,old in enumerate(doc['primitives']):
        if old==[0xde,0xad,0xde,0xad]:continue
        n=1 if old[2]==old[3] else 2
        offset=2*i if any(v==[0xde,0xad,0xde,0xad] for v in doc['primitives']) else pos
        lookup[tuple(old)].append([(bits>>(offset+j))&1 for j in range(n)])
        pos+=n
    interior=[]
    for row in prim:
        if row==[0xde,0xad,0xde,0xad]:continue
        n=1 if row[2]==row[3] else 2
        q=lookup.get(tuple(row));interior.extend(q.popleft() if q else [0]*n)
    doc.update(packed_vertices_q=coords,codec_parms=codec,mesh_domain=dom,section_domain=dom,
               primitives=prim,triangle_interior_bits=interior)
    return grow_mesh(raw,doc)


def batch_export(source, objects):
    """Returns (new_binary, report). Supports more than one changed section.

    Edits to the same shared raw vertex from multiple sections are checked for
    collisions by the fixed-coordinate writer. A vertex slot may not be deleted
    from one section while another relies on it without an explicit remapping.
    """
    rd=MeshReader(source)
    meshes={(m['data_item'],m['element']):m for m in rd.meshes()}
    identities=set();pending=[]
    for obj in objects:
        key=(int(obj['data_item']),int(obj['element']),int(obj['section']))
        require(key not in identities,'Duplicate imported Havok section')
        identities.add(key)
        require(key[:2] in meshes and 0<=key[2]<len(meshes[key[:2]]['sections']),'Unknown Havok section')
        before=extract_section(rd,meshes[key[:2]],key[2])
        require(list(obj['local_slots'])==before['local_slots'],'Source-to-Blender slot identity changed')
        require(all(len(f) in (3,4) and len(set(f))==len(f) and all(type(k)==int and 0<=k<len(obj['vertices']) for k in f) for f in obj['faces']),
                'Only valid triangles or quads supported')
        require(all(math.isfinite(v) for p in obj['vertices'] for v in p),'Nonfinite vertex')
        if _changed(before,obj) or obj.get('force_resize'):
            ids=obj.get('vertex_orig_ids', list(range(1,len(obj['vertices'])+1)))
            resized=(obj.get('force_resize',False) or ids!=list(range(1,len(before['vertices'])+1)) or
                     len(obj['vertices'])!=len(before['vertices']) or
                     len(obj['faces'])!=len(before['faces']) or
                     any(len(x)!=len(y) for x,y in zip(obj['faces'],before['faces'])))
            # Fixed-topology rebuild/refit is deliberately tombstone-unaware.
            # An edited section containing opaque reserved key slots must use
            # the tombstone-preserving dynamic serializer even for vertex motion.
            if not resized:
                sec=meshes[key[:2]]['sections'][key[2]]
                words=rd.array(meshes[key[:2]]['refs']['primitives'],4)
                start=sec['firstPrimitiveIndex']
                resized=(0xADDEADDE in words[start:start+sec['numPrimitives']])
            pending.append((key,obj,resized))
    output=source
    steps=[]
    # Process all count-changing sections first. Each stage reopens the latest
    # binary, so the second change sees the new DATA and ITEM positions.
    for key,obj,resized in pending:
        if not resized:continue
        fresh=_relink(output,obj)
        r=MeshReader(output)
        mm=next(m for m in r.meshes() if (m['data_item'],m['element'])==key[:2])
        if (len(mm['sections'])==1 and mm['refs']['sharedVertices']==0 and mm['refs']['sharedVerticesIndex']==0):
            output,stat=_single_packed_resize(output,fresh)
            kind='packed_single'
        else:
            output,stat=resize_one_section(output,fresh)
            kind='shared_multi'
        steps.append({'item':key[0],'element':key[1],'section':key[2],'op':'resize','method':kind,
                      'bytes_after':len(output),'details':stat})
    # Apply non-count-changing edits after structural operations. Rebase slot IDs
    # to the current file because preceding resize operations may reassign slots.
    fixed=[_relink(output,obj) for key,obj,resized in pending if not resized]
    if fixed:
        output,rep=write_fixed_vertex_edits(output,fixed)
        steps.append({'op':'move_or_reindex','sections':len(fixed),'details':rep})
    # Full structural parse and 2D face/vertex cardinality verification of every
    # changed section, not merely the one last edited.
    vr=MeshReader(output)
    vmeshes={(m['data_item'],m['element']):m for m in vr.meshes()}
    for key,obj,resized in pending:
        sect=extract_section(vr,vmeshes[key[:2]],key[2])
        require(len(sect['vertices'])==len(obj['vertices']),'Post-export vertex count disagreement '+str(key))
        require(len(sect['faces'])==len(obj['faces']),'Post-export face count disagreement '+str(key))
    report={'version':'0.14 EXPERIMENTAL','source_sha256':sha(source),
            'output_sha256':sha(output),'original_bytes':len(source),'output_bytes':len(output),
            'edited_sections':len(pending),'resized_sections':sum(r for _,_,r in pending),
            'changed_bytes':sum(a!=b for a,b in zip(source,output))+abs(len(output)-len(source)),
            'steps':steps,'warning':'Existing Havok mesh shapes only. New islands can be merged into an existing section; does not create new independent physics shapes, and SIMD/mass caches are not rebuilt.'}
    return output,report
