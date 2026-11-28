# -*- coding: utf-8 -*-
"""Export support for WoT segmented chassis resources.

A segmented chassis is a resource graph, not one baked model:
  chassis .model/.visual_processed/.primitives_processed
  segment model resource(s)
  one .track spline per left/right belt
  the vehicle XML splineDesc that connects those resources
"""

from __future__ import annotations

import copy
import json
import os
import re
import struct
import base64
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET

import bpy
from mathutils import Matrix

from ..common.XmlUnpacker import XmlUnpacker
from . import data as track_data


def _norm_resource(path):
    return str(path or '').replace('\\', '/').strip().lstrip('/')


def _model_stem(resource):
    base = os.path.basename(_norm_resource(resource))
    return os.path.splitext(base)[0]


def _ensure_parent(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)


def _read_xml_resource(path):
    raw = Path(path).read_bytes()
    if raw.lstrip().startswith(b'<'):
        return ET.fromstring(raw)
    return XmlUnpacker().read(BytesIO(raw))


def _xml_source_is_packed(path):
    try:
        with open(path, 'rb') as stream:
            raw = stream.read(4)
        return len(raw) == 4 and int.from_bytes(raw, 'little') == XmlUnpacker.PACKED_HEADER
    except Exception:
        return False


def _write_xml(root, path, packed=False):
    """Write normal XML or BigWorld packed XML atomically enough for mods.

    Vehicle item-def XML shipped in scripts.pkg is normally BigWorld packed
    DataSection data.  Matching the source format avoids relying on the client
    accepting a text XML override for a packed item-def resource.  Text .track
    files remain text unless their imported source was packed as well.
    """
    _ensure_parent(path)
    if packed:
        from ..seq_io.codec import packed_xml_bytes
        data = packed_xml_bytes(root)
        tmp = str(path) + '.tmp'
        with open(tmp, 'wb') as stream:
            stream.write(data)
        os.replace(tmp, path)
        return

    # Keep the existing human-readable writer for text resources.
    try:
        ET.indent(root, space='  ')
    except Exception:
        pass
    tree = ET.ElementTree(root)
    tmp = str(path) + '.tmp'
    tree.write(tmp, encoding='utf-8', xml_declaration=True)
    os.replace(tmp, path)



_TRACK_FLOAT_TAGS = {
    'meter',
    'visibility',
    'frame_rate',
    'start_time',
    'end_time',
}


def _track_dictionary_tags(root):
    seen = set()
    tags = []
    for parent in root.iter():
        for child in list(parent):
            tag = str(child.tag)
            if tag not in seen:
                seen.add(tag)
                tags.append(tag)
    return tags


def _track_descriptor(data_type, end_offset):
    if end_offset < 0 or end_offset > 0x0FFFFFFF:
        raise ValueError('Packed .track element is too large')
    return struct.pack(
        '<L',
        ((int(data_type) & 0xF) << 28) | int(end_offset),
    )


def _track_encode_leaf(tag, value):
    """Encode leaf values with the same DataSection types used by retail .track.

    Retail tracks are not just compressed text XML.  Important scalar fields
    such as ``meter`` and ``visibility`` are stored as float DataSection values,
    while FCOLLADA ``profile`` is stored as BigWorld's type-5 blob whose base64
    textual representation is literally ``FCOLLADA``.
    """
    tag = str(tag or '')
    raw = '' if value is None else str(value).strip()

    if tag in _TRACK_FLOAT_TAGS:
        try:
            values = [
                float(part)
                for part in raw.replace(',', ' ').split()
            ]
            return 3, b''.join(
                struct.pack('<f', float(value))
                for value in values
            )
        except Exception:
            pass

    if tag == 'profile':
        try:
            # The shipped FCOLLADA profile is encoded as DataSection type 5.
            return 5, base64.b64decode(raw, validate=True)
        except Exception:
            pass

    return 1, raw.encode('utf-8')


def _track_encode_container(element, dictionary_index):
    children = list(element)

    # Containers in the shipped .track resources use a normal string payload
    # for their own text.  This is important for <matrix>: it is a container
    # because it also owns <sid>matrix</sid>, while its 16 matrix numbers live
    # in the container's own string payload.
    own_payload = (element.text or '').strip().encode('utf-8')

    encoded_children = []
    for child in children:
        if list(child):
            child_type = 0
            payload = _track_encode_container(child, dictionary_index)
        else:
            child_type, payload = _track_encode_leaf(child.tag, child.text)
        encoded_children.append((child, child_type, payload))

    offset = len(own_payload)
    descriptors = []
    for child, child_type, payload in encoded_children:
        offset += len(payload)
        descriptors.append((
            dictionary_index[str(child.tag)],
            child_type,
            offset,
        ))

    header = bytearray()
    header += struct.pack('<H', len(children))
    header += _track_descriptor(1, len(own_payload))
    for name_index, child_type, end_offset in descriptors:
        header += struct.pack('<H', int(name_index))
        header += _track_descriptor(child_type, int(end_offset))

    data = bytearray(own_payload)
    for _child, _child_type, payload in encoded_children:
        data += payload

    return bytes(header + data)


def _packed_track_bytes(root):
    """Serialize a modern/legacy .track as retail BigWorld packed DataSection."""
    tags = _track_dictionary_tags(root)
    if len(tags) > 0xFFFF:
        raise ValueError('Packed .track dictionary exceeds 65535 names')

    dictionary_index = {tag: index for index, tag in enumerate(tags)}

    out = bytearray(struct.pack('<L', XmlUnpacker.PACKED_HEADER))
    out += b'\x00'
    for tag in tags:
        out += tag.encode('utf-8') + b'\x00'
    out += b'\x00'
    out += _track_encode_container(root, dictionary_index)
    return bytes(out)


def _write_packed_track(root, path):
    _ensure_parent(path)
    data = _packed_track_bytes(root)
    tmp = str(path) + '.tmp'
    with open(tmp, 'wb') as stream:
        stream.write(data)
    os.replace(tmp, path)

def chassis_model_meshes_and_nodes(chassis):
    """Return the normal chassis resource meshes, never runtime segment strips."""
    from .. import get_nodes_by_empty
    nodes = {}
    meshes = get_nodes_by_empty(chassis, nodes)
    meshes = [m for m in meshes if not m.get('wot_segmented_track', False) and not m.get('wot_physical_track_preview', False) and not m.get('wot_physical_track_template', False) and not m.get('wot_physical_collision_helper', False)]
    return meshes, nodes


def _segment_instance_key(obj):
    return (
        int(obj.get('wot_track_pair_idx', -1)),
        str(obj.get('wot_track_side', '')),
        int(obj.get('wot_track_segment_slot', 0)),
    )


def segment_model_entries(chassis):
    """Unique segment .model resources with one canonical preview instance each."""
    by_resource = {}
    for obj in track_data.iter_segment_objects(chassis):
        resource = _norm_resource(obj.get('wot_segment_model_resource', ''))
        if not resource:
            continue
        by_resource.setdefault(resource, {}).setdefault(_segment_instance_key(obj), []).append(obj)

    entries = []
    for resource in sorted(by_resource):
        instance_groups = by_resource[resource]
        key = sorted(instance_groups)[0]
        objects = sorted(instance_groups[key], key=lambda o: o.name)
        rep = objects[0]
        if 'wot_export_resource_enabled' not in rep:
            rep['wot_export_resource_enabled'] = True
        entries.append({'resource': resource, 'objects': objects, 'representative': rep, 'kind': 'SEGMENT'})
    return entries


def model_entries(chassis):
    track_data.ensure_export_flags(chassis)
    entries = []
    resource = _norm_resource(chassis.get('bw_model_resource_path', ''))
    entries.append({
        'resource': resource or (_model_stem(chassis.get('bw_export_filename', 'Chassis')) + '.model'),
        'objects': None,
        'representative': chassis,
        'kind': 'CHASSIS',
    })
    entries.extend(segment_model_entries(chassis))
    return entries


def _set_export_enabled_for_resource(chassis, resource, enabled):
    resource = _norm_resource(resource)
    for entry in segment_model_entries(chassis):
        if entry['resource'] == resource:
            for obj in entry['objects']:
                obj['wot_export_resource_enabled'] = bool(enabled)


def draw_manual_export_sections(operator, context, layout):
    chassis = context.active_object
    if not track_data.is_segmented_chassis(chassis):
        return
    track_data.ensure_export_flags(chassis)

    layout.separator()
    box = layout.box()
    box.label(text='Model Files', icon='FILE_3D')
    for entry in model_entries(chassis):
        if entry['kind'] == 'CHASSIS':
            box.prop(chassis, '["wot_export_model_enabled"]', text='Chassis — %s' % os.path.basename(entry['resource']))
        else:
            rep = entry['representative']
            box.prop(rep, '["wot_export_resource_enabled"]', text=os.path.basename(entry['resource']))
            sub = box.row()
            sub.enabled = False
            sub.label(text=entry['resource'])

    tbox = layout.box()
    tbox.label(text='Track Export', icon='CURVE_DATA')
    for curve in track_data.iter_track_curves(chassis):
        st = curve.wot_segment_track
        tbox.prop(
            curve, '["wot_export_track_enabled"]',
            text='P%d %s — %s' % (st.pair_index, 'L' if st.side == 'L' else 'R', os.path.basename(st.track_resource)),
        )

    layout.separator()
    layout.prop(chassis, '["wot_export_xml_enabled"]', text='Export Vehicle XML (splineDesc + physicalTracks)')


def _base_export_info(export_info, resource):
    info = dict(export_info)
    resource = _norm_resource(resource)
    info['original_filename'] = _model_stem(resource)
    info['wot_game_rel_dir_override'] = os.path.dirname(resource)
    info.pop('wot_base_path', None)

    # If this resource itself lives under a lodN directory, reuse the user's
    # LOD/parent settings. Resources outside a lod directory keep their exact
    # path and do not get an invented lod folder.
    m = re.match(r'^(.*?/)(lod\d+)/(?:[^/]+)\.model$', resource, re.IGNORECASE)
    if m:
        info['wot_base_path'] = m.group(1).rstrip('/')
    return info


def _temporary_segment_export_objects(objects):
    """Create neutral resource objects: mesh edits + object scale, no preview strip."""
    temp_col = bpy.data.collections.new('__WoT_SegmentExport_TMP')
    bpy.context.scene.collection.children.link(temp_col)
    duplicates = []
    for src in objects:
        dup = src.copy()
        dup.data = src.data.copy()
        # Bake object scale as real .model geometry. Placement/rotation belong to
        # splineDesc/.track preview and must not enter the segment resource.
        scale_matrix = Matrix.Diagonal((float(src.scale.x), float(src.scale.y), float(src.scale.z), 1.0))
        dup.data.transform(scale_matrix)
        for mod in list(dup.modifiers):
            dup.modifiers.remove(mod)
        dup.parent = None
        dup.matrix_world = Matrix.Identity(4)
        dup.location = (0.0, 0.0, 0.0)
        dup.rotation_euler = (0.0, 0.0, 0.0)
        dup.scale = (1.0, 1.0, 1.0)
        dup.name = str(src.get('wot_segment_source_name', src.name))
        temp_col.objects.link(dup)
        duplicates.append(dup)
    return temp_col, duplicates


def _cleanup_temp_collection(temp_col):
    if temp_col is None:
        return
    for obj in list(temp_col.objects):
        data = getattr(obj, 'data', None)
        bpy.data.objects.remove(obj, do_unlink=True)
        if data is not None and getattr(data, 'users', 1) == 0:
            try:
                bpy.data.meshes.remove(data)
            except Exception:
                pass
    try:
        bpy.data.collections.remove(temp_col)
    except Exception:
        pass


def export_model_entry(chassis, entry, model_filepath, export_info):
    from ..export_bw_primitives import BigWorldModelExporter
    exporter = BigWorldModelExporter()
    info = _base_export_info(export_info, entry['resource'])

    if entry['kind'] == 'CHASSIS':
        meshes, nodes = chassis_model_meshes_and_nodes(chassis)
        if not meshes:
            raise RuntimeError('Chassis has no exportable meshes')
        info['nodes'] = nodes
        info['root_matrix'] = chassis.matrix_world.copy()
        exporter.export(meshes, model_filepath, info)
        return

    temp_col = None
    try:
        temp_col, duplicates = _temporary_segment_export_objects(entry['objects'])
        info['nodes'] = {}
        info['root_matrix'] = Matrix.Identity(4)
        exporter.export(duplicates, model_filepath, info)
    finally:
        _cleanup_temp_collection(temp_col)


def _track_point_records(curve):
    try:
        names = json.loads(str(curve.get('wot_track_point_names_json', '[]') or '[]'))
    except Exception:
        names = []
    try:
        bones = json.loads(str(curve.get('wot_track_point_bones_json', '[]') or '[]'))
    except Exception:
        bones = []
    points = curve.data.splines[0].points if curve.data.splines else []
    records = []
    for i, p in enumerate(points):
        bone = bones[i] if i < len(bones) and bones[i] else 'V'
        name = names[i] if i < len(names) and names[i] else '%s_loc%d' % (bone, i + 1)
        records.append((name, (float(p.co.x), float(p.co.y), float(p.co.z))))
    return records


def _float_vector(text):
    if not text:
        return []
    return [float(v) for v in str(text).strip().replace(',', ' ').split()]


def _matrix4x4_transposed(text):
    values = _float_vector(text)
    if len(values) < 16:
        raise ValueError('Track matrix does not contain 16 floats')
    return Matrix((values[0:4], values[4:8], values[8:12], values[12:16])).transposed()


def _matrix_text_from_transposed(matrix):
    raw = matrix.transposed()
    values = []
    for row in range(4):
        for col in range(4):
            values.append(float(raw[row][col]))
    return ' '.join('%.9g' % value for value in values)


def _set_or_create_text(parent, tag, value):
    elem = parent.find(tag)
    if elem is None:
        elem = ET.SubElement(parent, tag)
    elem.text = str(value)
    return elem


def _modern_track_template(curve, records):
    """Create a current WoT COLLADA-like .track document for a new track.

    Current shipped tracks (including A191 Ares) store point transforms in
    4x4 matrices and declare centimeters through asset/unit/meter=0.01.
    """
    side = str(curve.wot_segment_track.side)
    resource = _norm_resource(curve.wot_segment_track.track_resource)
    basename = os.path.basename(resource) or ('left.track' if side == 'L' else 'right.track')
    root_name = 'L_loc' if side == 'L' else 'R_loc'

    root = ET.Element('root')
    _set_or_create_text(root, 'xmlns', 'http://www.collada.org/2005/11/COLLADASchema')
    _set_or_create_text(root, 'version', '1.4.1')
    asset = ET.SubElement(root, 'asset')
    contributor = ET.SubElement(asset, 'contributor')
    ET.SubElement(contributor, 'author')
    _set_or_create_text(contributor, 'authoring_tool', 'WoT Blender segmented chassis editor')
    unit = ET.SubElement(asset, 'unit')
    _set_or_create_text(unit, 'meter', '0.010000')
    _set_or_create_text(unit, 'name', 'centimeter')
    _set_or_create_text(asset, 'up_axis', 'Y_UP')

    library = ET.SubElement(root, 'library_visual_scenes')
    scene = ET.SubElement(library, 'visual_scene')
    _set_or_create_text(scene, 'id', basename)
    _set_or_create_text(scene, 'name', basename)
    parent = ET.SubElement(scene, 'node')
    _set_or_create_text(parent, 'name', root_name)
    _set_or_create_text(parent, 'id', root_name)
    _set_or_create_text(parent, 'sid', root_name)
    _set_or_create_text(parent, 'matrix', '1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1')

    # meter=0.01 means the textual matrix translation is in centimeters.
    for name, (x, y, z) in records:
        node = ET.SubElement(parent, 'node')
        _set_or_create_text(node, 'name', name)
        _set_or_create_text(node, 'id', name)
        _set_or_create_text(node, 'sid', name)
        matrix = Matrix.Identity(4)
        matrix[3][0] = float(x) * 100.0
        matrix[3][1] = float(z) * 100.0
        matrix[3][2] = -float(y) * 100.0
        _set_or_create_text(node, 'matrix', _matrix_text_from_transposed(matrix))
    return root


def _rewrite_modern_track(root, curve, records):
    """Preserve the source .track schema and replace only authored spline points."""
    scene = root.find('library_visual_scenes/visual_scene')
    if scene is None:
        raise ValueError('.track has no library_visual_scenes/visual_scene')
    parent = scene.find('node')
    if parent is None:
        raise ValueError('.track has no root visual-scene node')

    side = str(curve.wot_segment_track.side)
    root_name = 'L_loc' if side == 'L' else 'R_loc'
    _set_or_create_text(parent, 'name', root_name)
    if parent.find('id') is not None:
        _set_or_create_text(parent, 'id', root_name)
    if parent.find('sid') is not None:
        _set_or_create_text(parent, 'sid', root_name)

    resource = _norm_resource(curve.wot_segment_track.track_resource)
    basename = os.path.basename(resource)
    if basename:
        if scene.find('id') is not None:
            _set_or_create_text(scene, 'id', basename)
        if scene.find('name') is not None:
            _set_or_create_text(scene, 'name', basename)

    meter = 1.0
    try:
        meter = float(root.findtext('asset/unit/meter') or 1.0)
    except Exception:
        meter = 1.0
    parent_matrix_elem = parent.find('matrix')
    if parent_matrix_elem is None or not parent_matrix_elem.text:
        parent_matrix = Matrix.Identity(4)
    else:
        parent_matrix = _matrix4x4_transposed(parent_matrix_elem.text)
    root_matrix = float(meter) * parent_matrix
    try:
        root_inverse = root_matrix.inverted()
    except Exception:
        raise ValueError('.track root matrix is singular')

    existing_nodes = [child for child in list(parent) if child.tag == 'node']
    template = copy.deepcopy(existing_nodes[-1]) if existing_nodes else None
    for child in existing_nodes:
        parent.remove(child)

    for index, (name, (x, y, z)) in enumerate(records):
        if index < len(existing_nodes):
            node = copy.deepcopy(existing_nodes[index])
        elif template is not None:
            node = copy.deepcopy(template)
        else:
            node = ET.Element('node')
            _set_or_create_text(node, 'matrix', '1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1')

        _set_or_create_text(node, 'name', name)
        if node.find('id') is not None:
            _set_or_create_text(node, 'id', name)
        else:
            _set_or_create_text(node, 'id', name)
        if node.find('sid') is not None:
            _set_or_create_text(node, 'sid', name)
        else:
            _set_or_create_text(node, 'sid', name)

        matrix_elem = node.find('matrix')
        if matrix_elem is None:
            matrix_elem = ET.SubElement(node, 'matrix')
            child_matrix = Matrix.Identity(4)
        else:
            try:
                child_matrix = _matrix4x4_transposed(matrix_elem.text)
            except Exception:
                child_matrix = Matrix.Identity(4)

        # The importer computes combined = child @ (meter * root), then maps
        # combined row3 as Blender (x, -z, y).  Do the exact inverse here while
        # preserving the point node's existing rotation/orientation rows.
        combined = child_matrix @ root_matrix
        desired = [float(combined[3][i]) for i in range(4)]
        desired[0] = float(x)
        desired[1] = float(z)
        desired[2] = -float(y)
        # Row-vector multiplication: desired_combined_row @ root_inverse.
        # Do it explicitly instead of relying on Vector @ Matrix semantics.
        new_row = [
            sum(desired[k] * float(root_inverse[k][col]) for k in range(4))
            for col in range(4)
        ]
        child_matrix[3][0] = new_row[0]
        child_matrix[3][1] = new_row[1]
        child_matrix[3][2] = new_row[2]
        child_matrix[3][3] = new_row[3]
        matrix_elem.text = _matrix_text_from_transposed(child_matrix)
        parent.append(node)
    return root


def _rewrite_legacy_track(root, curve, records):
    scene = root.find('library_visual_scenes/visual_scene')
    if scene is None:
        raise ValueError('.track has no library_visual_scenes/visual_scene')
    parent = scene.find('node')
    if parent is None:
        parent = ET.SubElement(scene, 'node')
    _set_or_create_text(parent, 'name', 'left' if curve.wot_segment_track.side == 'L' else 'right')
    existing_nodes = [child for child in list(parent) if child.tag == 'node']
    template = copy.deepcopy(existing_nodes[-1]) if existing_nodes else None
    for child in existing_nodes:
        parent.remove(child)
    for index, (name, (x, y, z)) in enumerate(records):
        node = copy.deepcopy(existing_nodes[index]) if index < len(existing_nodes) else (copy.deepcopy(template) if template is not None else ET.Element('node'))
        _set_or_create_text(node, 'name', name)
        _set_or_create_text(node, 'position', '%.9g %.9g %.9g' % (x, z, y))
        parent.append(node)
    return root


def write_track_file(curve, filepath):
    """Export a game-compatible .track while preserving the imported format.

    The previous exporter always converted tracks to the old name+position
    layout.  Modern WoT tracks such as A191_Ares use a COLLADA-like layout with
    asset/unit metadata and one 4x4 matrix per control point.  Replacing that
    structure made the game ignore the override even though Blender could read
    the generated file back.  We now keep the source structure and only update
    point names/translations.  The override is deliberately written as plain,
    unpacked XML for easier verification in res_mods.
    """
    records = _track_point_records(curve)
    source = str(curve.get('wot_track_source_path', '') or '')

    if source and os.path.exists(source):
        root = _read_xml_resource(source)
        modern = root.find('asset') is not None and root.find('library_visual_scenes/visual_scene/node/matrix') is not None
        if modern:
            root = _rewrite_modern_track(root, curve, records)
            layout = 'COLLADA/matrix'
        else:
            root = _rewrite_legacy_track(root, curve, records)
            layout = 'legacy/position'
    else:
        root = _modern_track_template(curve, records)
        layout = 'COLLADA/matrix (new)'

    # Source repositories expose .track as readable XML, but the retail client
    # resource itself is BigWorld packed DataSection data (magic 45 4E A1 62).
    # A text-XML override can therefore look perfectly valid to Blender while
    # createSplineTrack() never consumes it.  Always write the runtime .track
    # in the retail packed representation.
    _write_packed_track(root, filepath)
    curve['wot_track_last_export_path'] = os.path.abspath(filepath)
    curve['wot_track_export_layout'] = layout
    curve['wot_track_export_format'] = 'PACKED'
    print('[WoT Segmented Chassis] track exported (%s, retail PACKED): %s' % (layout, filepath))


def _remove_children_by_tag(parent, tags):
    for child in list(parent):
        if child.tag in tags:
            parent.remove(child)


def _set_text(parent, tag, value):
    elem = ET.SubElement(parent, tag)
    elem.text = str(value)
    return elem


def _pair_model_sets_from_snapshot(pair):
    raw = pair.get('model_sets_json', '{}')
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {}


def _write_pair_node(node, pair, active_skin):
    _set_text(node, 'trackPairIdx', int(pair['track_pair_idx']))

    sets = _pair_model_sets_from_snapshot(pair)
    direct = {
        'segmentModelLeft': pair.get('segmentModelLeft', ''),
        'segmentModelRight': pair.get('segmentModelRight', ''),
        'segment2ModelLeft': pair.get('segment2ModelLeft', ''),
        'segment2ModelRight': pair.get('segment2ModelRight', ''),
    }
    # If a non-default skin is being edited, the direct fields still describe
    # the default set. Keep them intact and update only modelSets/<skin>.
    if active_skin and active_skin != 'default' and isinstance(sets.get('default'), dict):
        default_vals = sets.get('default') or {}
        for key in tuple(direct):
            if default_vals.get(key):
                direct[key] = default_vals[key]

    _set_text(node, 'segmentModelLeft', direct.get('segmentModelLeft', ''))
    _set_text(node, 'segmentModelRight', direct.get('segmentModelRight', ''))
    if direct.get('segment2ModelLeft'):
        _set_text(node, 'segment2ModelLeft', direct['segment2ModelLeft'])
    if direct.get('segment2ModelRight'):
        _set_text(node, 'segment2ModelRight', direct['segment2ModelRight'])
    _set_text(node, 'left', pair.get('left_track', ''))
    _set_text(node, 'right', pair.get('right_track', ''))
    _set_text(node, 'segmentLength', '%.9g' % float(pair.get('segment_length', 0.0)))
    _set_text(node, 'segmentOffset', '%.9g' % float(pair.get('segment_offset', 0.0)))
    if pair.get('segment2ModelLeft') or pair.get('segment2ModelRight') or abs(float(pair.get('segment2_offset', 0.0))) > 1e-12:
        _set_text(node, 'segment2Offset', '%.9g' % float(pair.get('segment2_offset', 0.0)))
    if not bool(pair.get('cast_shadows', True)):
        _set_text(node, 'castShadows', 'false')
    atlas = ET.SubElement(node, 'atlas')
    _set_text(atlas, 'UTiles', int(pair.get('atlas_u_tiles', 1)))
    _set_text(atlas, 'VTiles', int(pair.get('atlas_v_tiles', 1)))

    if active_skin and active_skin != 'default':
        sets.setdefault(active_skin, {})
        sets[active_skin]['segmentModelLeft'] = pair.get('segmentModelLeft', '')
        sets[active_skin]['segmentModelRight'] = pair.get('segmentModelRight', '')
        sets[active_skin]['segment2ModelLeft'] = pair.get('segment2ModelLeft', '')
        sets[active_skin]['segment2ModelRight'] = pair.get('segment2ModelRight', '')
    elif active_skin == 'default':
        sets['default'] = dict(direct)

    non_default = [k for k in sets.keys() if k != 'default']
    if non_default:
        model_sets = ET.SubElement(node, 'modelSets')
        for set_name in sorted(non_default):
            vals = sets.get(set_name) or {}
            set_node = ET.SubElement(model_sets, set_name)
            for key in ('segmentModelLeft', 'segmentModelRight', 'segment2ModelLeft', 'segment2ModelRight'):
                if vals.get(key):
                    _set_text(set_node, key, vals[key])




def validate_spline_state(chassis):
    """Validate authoring state against WoT SplineTrackPairDesc before XML write."""
    seen = set()
    for curve in track_data.iter_track_curves(chassis):
        st = curve.wot_segment_track
        key = (int(st.pair_index), str(st.side))
        if key in seen:
            raise RuntimeError('Duplicate track identity: P%d %s' % key)
        seen.add(key)
        if int(st.pair_index) < 0 or int(st.pair_index) > track_data.MAX_PAIR_INDEX:
            raise RuntimeError('Track pair index must be between 0 and %d' % track_data.MAX_PAIR_INDEX)
        if not str(st.track_resource or '').strip():
            raise RuntimeError('P%d %s has no .track resource path' % key)
        if not str(st.segment_model or '').strip():
            raise RuntimeError('P%d %s has no primary segment model' % key)

    pairs = track_data.current_pair_state(chassis)
    for pair in pairs:
        idx = int(pair['track_pair_idx'])
        if not pair.get('left_track') or not pair.get('right_track'):
            raise RuntimeError('P%d is incomplete: WoT splineDesc needs both Left and Right tracks before XML export' % idx)
        if not pair.get('segmentModelLeft') or not pair.get('segmentModelRight'):
            raise RuntimeError('P%d is incomplete: both Left and Right primary segment models are required' % idx)
    return True

def write_vehicle_xml(chassis, filepath):
    validate_spline_state(chassis)
    source = str(chassis.get('wot_vehicle_xml_source_path', '') or '')
    chassis_name = str(chassis.get('wot_chassis_name', '') or '')
    if not source or not os.path.exists(source):
        raise RuntimeError('Original vehicle XML source is unavailable')
    if not chassis_name:
        raise RuntimeError('Imported chassis XML name is unavailable')
    root = _read_xml_resource(source)
    chassis_root = root.find('chassis')
    if chassis_root is None:
        raise RuntimeError('Vehicle XML has no chassis section')
    chassis_node = chassis_root.find(chassis_name)
    if chassis_node is None:
        raise RuntimeError('Chassis %s not found in vehicle XML' % chassis_name)
    spline = chassis_node.find('splineDesc')
    if spline is None:
        spline = ET.SubElement(chassis_node, 'splineDesc')

    removable = {
        'trackPair', 'trackPairIdx', 'segmentModelLeft', 'segmentModelRight',
        'segment2ModelLeft', 'segment2ModelRight', 'left', 'right',
        'segmentLength', 'segmentOffset', 'segment2Offset', 'castShadows',
        'atlas', 'modelSets',
    }
    _remove_children_by_tag(spline, removable)
    active_skin = str(chassis.get('wot_segment_skin', 'default') or 'default')
    for pair in track_data.current_pair_state(chassis):
        node = ET.SubElement(spline, 'trackPair')
        _write_pair_node(node, pair, active_skin)

    # PhysicalTrack lives in the same vehicle XML but is a separate runtime
    # representation from splineDesc.  Patch only the imported PhysicalTrack
    # fields/path samples and preserve every unknown/native field from source.
    try:
        from .physical import write_physical_tracks_to_xml
        physical_updated = write_physical_tracks_to_xml(chassis, chassis_node)
        if physical_updated:
            print('[WoT Physical Track] XML updated: %d side(s)' % physical_updated)
    except Exception as physical_exc:
        raise RuntimeError('PhysicalTrack XML export failed: %s' % physical_exc)

    # Vehicle item-def overrides are exported as normal/unpacked XML on purpose.
    # The source may come out of scripts.pkg in BigWorld packed form, but the
    # res_mods override is kept human-readable so its splineDesc can be verified
    # directly and so we do not depend on our packed-XML writer matching every
    # DataSection detail used by the current client.
    _write_xml(root, filepath, packed=False)
    chassis['wot_vehicle_xml_export_format'] = 'TEXT'
    chassis['wot_vehicle_xml_last_export_path'] = os.path.abspath(filepath)
    print('[WoT Segmented Chassis] vehicle XML exported (unpacked text XML): %s' % filepath)
    print(
        '[WoT Segmented Chassis] NOTE: WoT caches VehicleType/item-def XML. '
        'Restart the game after changing splineDesc/physicalTracks values.'
    )


def _tank_root_prefix(resource):
    resource = _norm_resource(resource)
    m = re.match(r'^(vehicles/[^/]+/[^/]+)/(.*)$', resource, re.IGNORECASE)
    return (m.group(1), m.group(2)) if m else ('', resource)


def _manual_resource_destination(chassis, selected_dir, resource, extension=None):
    resource = _norm_resource(resource)
    ch_res = _norm_resource(chassis.get('bw_model_resource_path', ''))
    ch_root, _ = _tank_root_prefix(ch_res)
    if ch_root and resource.startswith(ch_root + '/'):
        suffix = resource[len(ch_root) + 1:]
        dest = os.path.join(selected_dir, *suffix.split('/'))
    else:
        dest = os.path.join(selected_dir, os.path.basename(resource))
    if extension:
        dest = os.path.splitext(dest)[0] + extension
    return os.path.normpath(dest)


def manual_export_segmented_chassis(chassis, selected_filepath, export_info, context):
    track_data.ensure_export_flags(chassis)
    selected_dir = os.path.dirname(os.path.abspath(selected_filepath))
    results = {'models': 0, 'tracks': 0, 'xml': 0}

    for entry in model_entries(chassis):
        enabled = bool(chassis.get('wot_export_model_enabled', True)) if entry['kind'] == 'CHASSIS' else bool(entry['representative'].get('wot_export_resource_enabled', True))
        if not enabled:
            continue
        if entry['kind'] == 'CHASSIS':
            dest = selected_filepath
        else:
            dest = _manual_resource_destination(chassis, selected_dir, entry['resource'], extension='.temp_model')
        _ensure_parent(dest)
        export_model_entry(chassis, entry, dest, export_info)
        results['models'] += 1

    for curve in track_data.iter_track_curves(chassis):
        if not bool(curve.get('wot_export_track_enabled', True)):
            continue
        dest = _manual_resource_destination(chassis, selected_dir, curve.wot_segment_track.track_resource, extension='.track')
        write_track_file(curve, dest)
        results['tracks'] += 1

    if bool(chassis.get('wot_export_xml_enabled', True)):
        xml_resource = _norm_resource(chassis.get('wot_vehicle_xml_resource', ''))
        dest = os.path.join(selected_dir, os.path.basename(xml_resource or 'vehicle.xml'))
        write_vehicle_xml(chassis, dest)
        results['xml'] = 1
    return results


def _auto_dest(res_mods_root, resource, extension=None):
    resource = _norm_resource(resource)
    if extension:
        resource = os.path.splitext(resource)[0] + extension
    return os.path.normpath(os.path.join(res_mods_root, *resource.split('/')))


def auto_export_segmented_for_tank(tank_root, res_mods_root, export_info, context):
    """Export segment models always; changed .track/XML resources only."""
    totals = {'models': 0, 'tracks': 0, 'xml': 0}
    chassis_list = [c for c in tank_root.children if track_data.is_segmented_chassis(c)]
    for chassis in chassis_list:
        # Segment resources are always exported during tank auto export.
        for entry in segment_model_entries(chassis):
            dest = _auto_dest(res_mods_root, entry['resource'], extension='.temp_model')
            _ensure_parent(dest)
            export_model_entry(chassis, entry, dest, export_info)
            totals['models'] += 1

        for curve in track_data.iter_track_curves(chassis):
            if track_data.track_changed(curve):
                dest = _auto_dest(res_mods_root, curve.wot_segment_track.track_resource, extension='.track')
                write_track_file(curve, dest)
                track_data.mark_track_exported(curve)
                totals['tracks'] += 1

        if track_data.xml_changed(chassis):
            xml_resource = _norm_resource(chassis.get('wot_vehicle_xml_resource', ''))
            if xml_resource:
                dest = _auto_dest(res_mods_root, xml_resource, extension='.xml')
                write_vehicle_xml(chassis, dest)
                track_data.mark_xml_exported(chassis)
                totals['xml'] += 1
    return totals
