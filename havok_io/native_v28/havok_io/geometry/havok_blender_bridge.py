# SPDX-License-Identifier: MIT
"""Pure-Python WoT Havok collision geometry -> Blender adapter (no bpy dependency).

Supports ordinary sections with packed and shared vertices. The *fixed topology*
editor only writes vertex coordinates; it does not claim semantic support for
convex shapes, mass, destruction, flagged sections or unrecognized object types.
"""
import math
import struct
from ...havok_axis import polar, axial, face as reverse_face
from .havok_stage6_codec import MeshReader, q_from_coord, sha
from .havok_stage9_rebuild import edit_blob


def f32(value):
    return struct.unpack('<f', struct.pack('<f', float(value)))[0]


def blender_xyz(point):
    # Source Havok XYZ -> Blender XYZ. Represent as float32 as Blender mesh does.
    return tuple(f32(x) for x in polar(point))


def havok_xyz(point):
    return polar(point)

def havok_angular(point):return axial(point)

def blender_angular(point):return axial(point)


def extract_section(reader, mesh, section_idx):
    s = mesh['sections'][section_idx]
    if s.get('flags', 0):
        raise ValueError('Opaque section flags=%d (geometry deliberately not decoded)' % s['flags'])
    used = list(reader.slots(mesh, section_idx))
    coords = [blender_xyz(s['coordinate']) for s in used]
    locals_ = [s['local'] for s in used]
    remap = {k: i for i, k in enumerate(locals_)}
    prim = reader.array(mesh['refs']['primitives'], 4)
    start, n = s['firstPrimitiveIndex'], s['numPrimitives']
    faces = []
    raw_indices = []
    skipped = 0
    primitive_positions=[]
    for primitive_position,word in enumerate(prim[start:start+n]):
        if word == 0xADDEADDE:
            skipped += 1
            continue
        abcd = (word & 255, (word >> 8) & 255, (word >> 16) & 255, (word >> 24) & 255)
        try:
            row = tuple(remap[k] for k in (abcd[:3] if abcd[3] == abcd[2] else abcd))
        except KeyError as exc:
            raise ValueError('Primitive refers to undecoded local vertex slot %s' % exc)
        # Retain primitive face order and quad vertex order. Stage 9 fixed export
        # requires those faces to remain identical, but allows vertex motion.
        if len(set(row)) < 3 or (len(row) == 4 and len(set(row)) < 4):
            raise ValueError('Degenerate primitive not safely representable as Blender polygon')
        faces.append(reverse_face(row))
        raw_indices.append(abcd)
        primitive_positions.append(primitive_position)
    return {
        'data_item': mesh['data_item'], 'element': mesh['element'],
        'section': section_idx, 'section_count': len(mesh['sections']),
        'section_flags': s['flags'], 'local_slots': locals_,
        'vertices': coords, 'faces': faces, 'original_indices': raw_indices,
        'primitive_positions': primitive_positions,
        'packed_slots': sum(x['kind']=='packed' for x in used),
        'shared_slots': sum(x['kind']=='shared' for x in used),
        'skipped_tombstones': skipped,
        'triangle_count': sum(1 if a[2]==a[-1] else 2 for a in raw_indices),
    }


def extract_scene(raw):
    rd = MeshReader(raw)
    result = {'source_sha256': sha(raw), 'objects': [], 'errors': [], 'meshes_total': 0,
              'sections_total': 0, 'sections_opaque': 0}
    for m in rd.meshes():
        result['meshes_total'] += 1
        for si in range(len(m['sections'])):
            result['sections_total'] += 1
            try:
                res = extract_section(rd, m, si)
                if res['faces']:
                    result['objects'].append(res)
            except Exception as ex:
                result['errors'].append({'data_item':m['data_item'],'element':m['element'],
                                         'section':si,'error':str(ex)})
                result['sections_opaque'] += 1
    return result


def plan_fixed_vertex_edits(raw, edited_objects):
    """edited_objects: iterable of dicts {'data_item','element','section','local_slots',
       'faces','vertices'}, with Blender-space *world* float coordinates.
       Enforces original vertex/primitive counts and detects aliases/conflicts.
       Avoids re-quantizing Blender's original float32 coordinates, which would
       incorrectly overflow exact domain endpoints in many real models.
    """
    reader = MeshReader(raw)
    meshes = {(m['data_item'],m['element']):m for m in reader.meshes()}
    byoffset = {}
    seen = set()
    for obj in edited_objects:
        di,el,si = (int(obj[k]) for k in ('data_item','element','section'))
        identity = (di,el,si)
        if identity in seen:
            raise ValueError('The same Havok section is imported more than once: %s'% (identity,))
        seen.add(identity)
        if (di,el) not in meshes:
            raise ValueError('Missing source mesh ITEM %d element %d'%(di,el))
        original = extract_section(reader,meshes[(di,el)],si)
        old_slots = original['local_slots']; old_faces = original['faces'];old_verts=original['vertices']
        if list(obj['local_slots'])!=old_slots:
            raise ValueError('Vertex slot mapping changed for ITEM %d section %d'%(di,si))
        if len(obj['faces'])!=len(old_faces):
            raise ValueError('Face count changed for ITEM %d section %d: fixed-count writer only'%(di,si))
        if len(obj['vertices'])!=len(old_verts):
            raise ValueError('Vertex count changed for ITEM %d section %d: fixed-count writer only'%(di,si))
        # Primitive indices may change, but the original primitive count and each
        # triangle/quad classification must remain unchanged so that numTriangles,
        # triangleIsInterior and primitive keys stay consistent.
        for j,(face,oldface) in enumerate(zip(obj['faces'],old_faces)):
            newface=tuple(face)
            if len(newface)!=len(oldface):
                raise ValueError('Triangle/quad classification changed for ITEM %d section %d face %d'%(di,si,j))
            if newface == oldface:
                continue
            if len(newface) not in (3,4) or len(set(newface))!=len(newface):
                raise ValueError('Invalid or degenerate face')
            if any(type(k) is not int or k<0 or k>=len(old_slots) for k in newface):
                raise ValueError('Primitive references an unknown vertex')
            source_locals=[old_slots[k] for k in reverse_face(newface)]
            if len(source_locals)==3:source_locals.append(source_locals[-1])
            old_indices=original['original_indices'][j]
            oldword=sum(int(old_indices[k])<<(8*k) for k in range(4))
            primitive_ordinal=original['primitive_positions'][j]
            ref=meshes[(di,el)]['refs']['primitives']
            pi=reader.item(ref)
            index=meshes[(di,el)]['sections'][si]['firstPrimitiveIndex']+primitive_ordinal
            byteoff=pi['data_offset_absolute']+4*index
            if byteoff in byoffset:
                raise ValueError('Aliased primitive modified twice')
            byoffset[byteoff]={
               'kind':'primitive','data_item':di,'element':el,'section':si,
               'primitive':primitive_ordinal,'expected_raw':hex(oldword),
               'indices':source_locals}
        slots = {s['local']:s for s in reader.slots(meshes[(di,el)],si)}
        for i,(cur,previous) in enumerate(zip(obj['vertices'],old_verts)):
            if len(cur)!=3 or not all(math.isfinite(float(v)) for v in cur):
                raise ValueError('Invalid/nonfinite coordinate')
            # A no-op float32 roundtrip must preserve *exact* original q values.
            if all(f32(a)==b for a,b in zip(cur,previous)):
                continue
            slot = slots[old_slots[i]]
            q = q_from_coord(havok_xyz(cur),slot)
            if q == slot['q']:
                continue
            off=slot['byte_offset']
            edit = {'kind':'vertex','data_item':di,'element':el,'section':si,
                    'local_vertex':slot['local'],'expected_raw':hex(slot['raw']),
                    'quantized':list(q)}
            if off in byoffset:
                # Shared global vertices can be displayed in multiple sections.
                # If only one duplicate was changed and the other still has its
                # original coordinate, that is acceptable; stage 9 propagates
                # the change across all referring sections' BVHs. Two different
                # desired values on the same raw vertex are a conflict.
                if byoffset[off].get('quantized') != edit['quantized']:
                    raise ValueError('Conflicting edits for shared vertex offset %d'%off)
            else:
                byoffset[off]=edit
    return list(byoffset.values())


def write_fixed_vertex_edits(raw, edited_objects):
    """Stage11 adaptive exporter. Fixed counts, but free coordinate range.

    Regenerates local and root BVHs and requantizes shared/packed domains.
    Does not rebuild SIMD caches or physical mass properties.
    """
    from .havok_stage11_requant import free_vertex_export
    return free_vertex_export(raw, edited_objects)
