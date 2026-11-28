# -*- coding: utf-8 -*-
"""WoT 2020.2 source-graph-aware destruction collision geometry link (V5.2).

A Destruction root's hkndStaticShape and its children are *not* the same
links as hknpPhysicsSystemData::ExtendedBodyCinfo.shape. Maintain all three.
This is an existing-hierarchy replacement, NOT creation of new fracture links.
UUID/name/bone bindings/materials/connections stay in the original graph.
"""
import math
import struct
import numpy as np
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import GrowingTagfile
from .havok_editor_graph import ref
from .havok_graph_build import _copy, _new, _set, _fields
from .havok_convex_rebuild import SCHEMA
from .havok_export_geometry import hull, solid_properties, pack_vector, pack_axes, unpack_vector
from .havok_destruction_compound_export import _locate_destruction_root


def _hierarchy_pieces(rd, root_index):
    root_item, ri, body_item, _old, _sys = _locate_destruction_root(rd, root_index)
    root = rd.read(root_item)[ri]
    instance_item = ref(root, 'hInstance')
    if not instance_item or rd.item(instance_item)['type'] != 'hkndHierarchyInstance':
        raise ValueError('Destruction root has no native hierarchy instance')
    inst = rd.read(instance_item)
    if len(inst) != 1: raise ValueError('Ambiguous destruction hierarchy instance')
    hierarchy_item = ref(inst[0], 'hierarchy')
    if not hierarchy_item or rd.item(hierarchy_item)['type'] != 'hkndHierarchy':
        raise ValueError('Destruction hierarchy missing')
    h = rd.read(hierarchy_item)
    if len(h) != 1: raise ValueError('Ambiguous destruction hierarchy')
    piece_item = ref(h[0], 'fracturePieces')
    if not piece_item or rd.item(piece_item)['type'] != 'hkndFracturePiece':
        raise ValueError('Fracture piece table missing')
    pieces = rd.read(piece_item)
    roots = [i for i, p in enumerate(pieces) if p['parentId']['value'] == 65535]
    if roots != [0]: raise ValueError('Unsupported fracture topology: expected one root at index 0')
    ordered = []
    seen = set()
    i = pieces[0]['firstChildId']['value']
    while i != 65535:
        if not (0 < i < len(pieces)) or i in seen:
            raise ValueError('Broken/cyclic fracture child chain')
        seen.add(i)
        p = pieces[i]
        if p['parentId']['value'] != 0 or p['firstChildId']['value'] != 65535:
            raise ValueError('Nested destruction fracture hierarchy is not supported')
        ordered.append((i, p))
        i = p['nextSiblingId']['value']
    if len(ordered) != len(pieces) - 1:
        raise ValueError('Fracture hierarchy has unaccounted pieces')
    return piece_item, pieces, ordered


def _mass_record(volume, centroid, inertia_unit, mass):
    eig, axes = np.linalg.eigh(np.asarray(inertia_unit, dtype=float) * float(mass) / float(volume))
    if eig[0] <= 0 or not np.isfinite(eig).all():
        raise ValueError('Invalid generated fracture inertia')
    eig = eig[::-1]
    axes = axes[:, ::-1]
    if np.linalg.det(axes) < 0: axes[:, 2] *= -1
    packed = pack_vector(centroid) + pack_vector(eig) + pack_axes(axes) + struct.pack('<2f', float(mass), float(volume))
    c, step = unpack_vector(packed[:8])
    if max(abs(c - centroid)) > max(step * 1.01, 1.e-6):
        raise ValueError('Fracture COM packing check failed')
    return packed


def link_destruction_collision(raw, report, root_index=0):
    """Link an already-created Compound Body to its EXISTING fracture hierarchy.

    Requires one new convex per existing child fracture piece. The ordered
    Blender Parts map to the current hierarchy's firstChild/nextSibling order.
    Existing visual/bone names, UUIDs and fracture connections are preserved.
    Returns new bytes and a roundtrip-verified change manifest.
    """
    rd = MeshReader(raw)
    shape_ids = list(report['shape_items'])
    comp_id = int(report['compound_item'])
    body_item = int(report['body_item'])
    body_idx = int(report['body_index'])
    root_item, ri, linked_body_item, active_idx, _system = _locate_destruction_root(rd, root_index)
    if body_item != linked_body_item or active_idx != body_idx:
        raise ValueError('Selected Destruction root is not bound to the generated Body')
    body = rd.read(body_item)[body_idx]
    if ref(body, 'shape') != comp_id or rd.item(comp_id)['type'] != 'hknpCompoundShape':
        raise ValueError('Body Compound Shape reference mismatch')
    compound = rd.read(comp_id)[0]
    instance_id = ref(compound['instances'], 'elements')
    instances = rd.read(instance_id)
    if len(instances) != len(shape_ids) or [ref(i, 'shape') for i in instances] != shape_ids:
        raise ValueError('Compound instance ordering mismatch')

    piece_item, pieces, children = _hierarchy_pieces(rd, root_index)
    if len(children) != len(shape_ids):
        raise ValueError('Root %d has %d existing fracture children, but the new Body has %d Parts; '
                         'geometry linkage requires 1:1 Part mapping (existing UUID/bone/connection topology is preserved).'
                         % (root_index, len(children), len(shape_ids)))
    root_static_id = ref(pieces[0], 'shape')
    if not root_static_id or rd.item(root_static_id)['type'] != 'hkndStaticShape':
        raise ValueError('Root fracture piece does not point at an hkndStaticShape')
    old_root_comp = ref(rd.read(root_static_id)[0], 'physicsShape')
    if not old_root_comp or rd.item(old_root_comp)['type'] != 'hknpCompoundShape':
        raise ValueError('Existing Destruction root physicsShape is not a Compound')
    if rd.read(old_root_comp)[0]['type'] != compound['type']:
        raise ValueError('Destruction Compound TYPE mismatch')

    native_rows = []
    generated_solids = []
    densities = []
    for (index, piece), new_sid in zip(children, shape_ids):
        static_id = ref(piece, 'shape')
        if not static_id or rd.item(static_id)['type'] != 'hkndStaticShape' or rd.item(static_id)['count'] != 1:
            raise ValueError('Child %d has no unambiguous hkndStaticShape' % index)
        src_sid = ref(rd.read(static_id)[0], 'physicsShape')
        if not src_sid or rd.item(src_sid)['type'] != 'hknpConvexShape' or rd.item(src_sid)['count'] != 1:
            raise ValueError('Child %d physicsShape is not a single native convex' % index)
        original = rd.read(src_sid)[0]
        src_props_id = ref(original['properties'], 'properties')
        if not src_props_id or rd.item(src_props_id)['type'] != 'hknpShapeProperties::Entry':
            raise ValueError('Fracture child is missing native shape properties')
        properties = rd.read(src_props_id)
        types = [(rd.item(ref(p, 'object'))['type'], ref(p, 'object')) for p in properties]
        if len(types) != 4 or [t for t, _ in types] != ['hknpShapeMassProperties', 'hknpDestructionShapeName',
                                                       'hknpDestructionShapeUuid', 'hknpDestructionShapeProperties']:
            raise ValueError('Unsupported fracture-child properties at %d' % index)
        old_mass = rd.read(types[0][1])[0]['compressedMassProperties']
        if old_mass['volume'] <= 0 or old_mass['mass'] <= 0:
            raise ValueError('Invalid source fracture mass or volume at %d' % index)
        dest_shape = rd.read(new_sid)[0]
        if rd.item(new_sid)['type'] != 'hknpConvexShape' or rd.item(new_sid)['count'] != 1:
            raise ValueError('Generated convex reference corrupted')
        # Recover its exact native vertex positions. The generated hull is
        # convex; hull() recovers closed faces for new mass/inertia integration.
        points = [(p['x'], p['y'], p['z']) for p in rd.read(ref(dest_shape['hull'], 'vertices'))]
        vv, ff = hull(points)
        volume, com, inert = solid_properties(vv, ff)
        generated_solids.append((volume, com, inert))
        densities.append(float(old_mass['mass']) / float(old_mass['volume']))
        native_rows.append((index, static_id, src_sid, src_props_id, types[0][1], new_sid))

    weights = [d * s[0] for d, s in zip(densities, generated_solids)]
    if sum(weights) <= 0: raise ValueError('Fracture mass weights are invalid')
    body_mass = float(body['mass'])
    if not math.isfinite(body_mass) or body_mass <= 0:
        raise ValueError('Generated Body has invalid mass')
    masses = [body_mass * wi / sum(weights) for wi in weights]
    writer = GrowingTagfile(raw)
    new_fracture_shapes = []
    for row, solid, target_mass in zip(native_rows, generated_solids, masses):
        index, static_id, source_sid, props_id, mass_item, generated_sid = row
        generated = rd.read(generated_sid)[0]
        source = rd.read(source_sid)[0]
        source_b = _copy(rd, source_sid)
        sf = _fields(rd, source_sid)
        if sf.get('hull') != 24 or len(source_b) != 52:
            raise ValueError('Unknown fracture convex layout')
        # Give every fracture Shape *its own* hull buffers. The original
        # geometry and the generated ordinary-Body convex remain unchanged.
        array_ids = []
        for key in SCHEMA:
            arr_item = ref(generated['hull'], key)
            it = rd.item(arr_item)
            if (it['type'], it['stride_bytes']) != SCHEMA[key]:
                raise ValueError('Generated hull native array layout mismatch: ' + key)
            payload = rd.b[it['data_offset_absolute']:it['data_offset_absolute'] + it['count'] * it['stride_bytes']]
            array_ids.append(_new(writer, arr_item, payload, it['count']))
        for k, aid in enumerate(array_ids):
            struct.pack_into('<I', source_b, 24 + 4*k, aid)
        # Preserve each child UUID/name/destruction flags; clone only the mass
        # and property ENTRY table. Material identity stays on hkndFracturePiece.
        mass_b = _copy(rd, mass_item)
        _set(mass_b, _fields(rd, mass_item), 'compressedMassProperties', '32s',
             _mass_record(*solid, target_mass))
        new_mass_id = _new(writer, mass_item, mass_b)
        prop_it = rd.item(props_id)
        props_b = bytearray(rd.b[prop_it['data_offset_absolute']:prop_it['data_offset_absolute']
                                 + prop_it['count'] * prop_it['stride_bytes']])
        struct.pack_into('<I', props_b, _fields(rd, props_id)['object'], new_mass_id)
        new_props_id = _new(writer, props_id, props_b, prop_it['count'])
        _set(source_b, sf, 'properties', 'I', new_props_id)
        new_sid = _new(writer, source_sid, source_b)
        new_fracture_shapes.append(new_sid)
        ss = rd.item(static_id)
        off = ss['data_offset_absolute'] + _fields(rd, static_id)['physicsShape']
        writer.modify(off, struct.pack('<I', new_sid), 'Fracture child %d -> new Convex' % index)
    # Root uses the same Compound as generated Body. Children use clones with
    # source-preserved per-piece destruction metadata, not generic convexes.
    root = rd.item(root_static_id)
    writer.modify(root['data_offset_absolute'] + _fields(rd, root_static_id)['physicsShape'],
                  struct.pack('<I', comp_id), 'Fracture root -> new Compound')
    instances_item = rd.item(instance_id)
    if instances_item['stride_bytes'] != 64:
        raise ValueError('Unexpected Compound shape-instance stride')
    inst_offset = _fields(rd, instance_id)['shape']
    for k, sid in enumerate(new_fracture_shapes):
        writer.modify(instances_item['data_offset_absolute'] + k*64 + inst_offset,
                      struct.pack('<I', sid), 'Compound instance %d -> destruction convex' % k)
    out = writer.produce()
    chk = MeshReader(out)
    if (chk.read(root_item)[root_index]['rigidBodyIndex'] != body_idx or
        ref(chk.read(root_static_id)[0], 'physicsShape') != comp_id or
        ref(chk.read(body_item)[body_idx], 'shape') != comp_id or
        [ref(x,'shape') for x in chk.read(instance_id)] != new_fracture_shapes):
        raise ValueError('Linked Destruction Compound failed roundtrip')
    for (i, p), row, sid in zip(children, native_rows, new_fracture_shapes):
        if ref(chk.read(row[1])[0], 'physicsShape') != sid:
            raise ValueError('Fracture child shape link failed at %d' % i)
        pp = chk.read(sid)[0]
        newprops = chk.read(ref(pp['properties'], 'properties'))
        oldprops = rd.read(ref(rd.read(row[2])[0]['properties'], 'properties'))
        if [ref(z,'object') for z in newprops[1:]] != [ref(z,'object') for z in oldprops[1:]]:
            raise ValueError('Original fracture UUID/name/property link changed')
    return out, {'root_index':root_index, 'root_shape_item':root_static_id,
                 'compound_item':comp_id, 'fracture_piece_item':piece_item,
                 'part_count':len(children), 'fracture_shape_items':new_fracture_shapes,
                 'mass_sum':sum(masses), 'new_native_item_count':len(chk.items)-len(rd.items)}
