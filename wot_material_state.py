# -*- coding: utf-8 -*-
"""Typed WoT material state synchronized with the Shader Editor node graph.

The Shader Editor is the structural source of truth.  The material RNA
collection exists only to provide a typed Material Properties UI and texture
export metadata that cannot be represented by a Texture Image node itself.
Legacy bw_* visual ID-properties are migrated and removed.
"""

import os
import re
import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    StringProperty,
)
from bpy.types import PropertyGroup

try:
    from .common.blender_compat import input_socket
except Exception:
    input_socket = None


PROP_TYPES = (
    ('TEXTURE', 'Texture', ''),
    ('VECTOR4', 'Vector4', ''),
    ('BOOL', 'Bool', ''),
    ('INT', 'Int', ''),
    ('FLOAT', 'Float', ''),
)

FRAME_DEFS = {
    'TEXTURE': ('BW_FRAME_Textures', 'BW TEXTURE PARAMETERS', (0.55, 0.24, 0.85), (-2600, 1000), 320),
    'BOOL': ('BW_FRAME_Bools', 'BW BOOL PARAMETERS', (0.18, 0.32, 0.95), (-2600, 2200), 120),
    'VECTOR4': ('BW_FRAME_Vector4', 'BW VECTOR4 PARAMETERS', (0.14, 0.62, 0.36), (-2600, -1200), 210),
    'FLOAT': ('BW_FRAME_Floats', 'BW FLOAT PARAMETERS', (0.95, 0.55, 0.18), (-2600, -2500), 120),
    'INT': ('BW_FRAME_Ints', 'BW INT PARAMETERS', (0.85, 0.25, 0.20), (-2600, -3600), 120),
}

_SYNC_GUARD = set()
_VECTOR_ORPHAN_CACHE = {}
_PROPERTY_META_CACHE = {}


def _mat_key(mat):
    try:
        return int(mat.as_pointer())
    except Exception:
        return id(mat)


def _guarded(mat):
    return _mat_key(mat) in _SYNC_GUARD


def _set_guard(mat, enabled):
    key = _mat_key(mat)
    if enabled:
        _SYNC_GUARD.add(key)
    else:
        _SYNC_GUARD.discard(key)


def _set_node_color(node, color):
    try:
        node.use_custom_color = True
        node.color = color
    except Exception:
        pass


def _frame_type(frame):
    if frame is None:
        return ''
    name = str(getattr(frame, 'name', '') or '')
    label = str(getattr(frame, 'label', '') or '')
    for prop_type, (frame_name, frame_label, _color, _loc, _spacing) in FRAME_DEFS.items():
        if name == frame_name or label == frame_label:
            return prop_type
    return ''


def material_has_wot_frames(mat):
    if mat is None or not getattr(mat, 'use_nodes', False) or not getattr(mat, 'node_tree', None):
        return False
    return any(_frame_type(n) for n in mat.node_tree.nodes if getattr(n, 'type', '') == 'FRAME')


def ensure_frame(mat, prop_type):
    if mat is None:
        return None
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    frame_name, frame_label, color, loc, _spacing = FRAME_DEFS[prop_type]
    frame = nodes.get(frame_name)
    if frame is None:
        for node in nodes:
            if getattr(node, 'type', '') == 'FRAME' and str(getattr(node, 'label', '') or '') == frame_label:
                frame = node
                break
    if frame is None:
        frame = nodes.new('NodeFrame')
        frame.name = frame_name
        frame.label = frame_label
        frame.location = loc
        _set_node_color(frame, color)
    return frame


def _next_rel_y(mat, prop_type):
    frame = ensure_frame(mat, prop_type)
    _name, _label, _color, _loc, spacing = FRAME_DEFS[prop_type]
    ys = []
    for node in mat.node_tree.nodes:
        if getattr(node, 'parent', None) == frame:
            try:
                ys.append(float(node.location.y))
            except Exception:
                pass
    return (min(ys) - spacing) if ys else 0.0


def find_item(mat, prop_name, prop_type=None):
    if mat is None or not hasattr(mat, 'wot_visual_properties'):
        return None
    name = str(prop_name or '')
    ptype = str(prop_type or '')
    for item in mat.wot_visual_properties:
        if item.property_name == name and (not ptype or item.prop_type == ptype):
            return item
    return None


def _meta_cache_key(mat, prop_name, prop_type):
    return (_mat_key(mat), str(prop_type or ''), str(prop_name or ''))


def _cache_item_metadata(mat, item):
    if mat is None or item is None:
        return
    if str(getattr(item, 'prop_type', '') or '') != 'TEXTURE':
        return
    _PROPERTY_META_CACHE[_meta_cache_key(mat, item.property_name, item.prop_type)] = {
        'imported_path': str(getattr(item, 'imported_path', '') or ''),
        'dds_format': str(getattr(item, 'dds_format', '') or ''),
        'dds_auto_format': str(getattr(item, 'dds_auto_format', '') or ''),
        'texture_fallback_name': str(getattr(item, 'texture_fallback_name', '') or ''),
    }


def _restore_item_metadata(mat, item):
    if mat is None or item is None:
        return
    meta = _PROPERTY_META_CACHE.get(_meta_cache_key(mat, item.property_name, item.prop_type))
    if not meta:
        return
    if item.prop_type == 'TEXTURE':
        item.imported_path = meta.get('imported_path', '')
        item.dds_format = meta.get('dds_format', '')
        item.dds_auto_format = meta.get('dds_auto_format', '')
        item.texture_fallback_name = meta.get('texture_fallback_name', '')


def ensure_item(mat, prop_name, prop_type):
    item = find_item(mat, prop_name, prop_type)
    if item is not None:
        return item
    # A property that moved between typed frames should keep one logical entry.
    for old in mat.wot_visual_properties:
        if old.property_name == prop_name:
            old.prop_type = prop_type
            _restore_item_metadata(mat, old)
            return old
    item = mat.wot_visual_properties.add()
    item.property_name = str(prop_name or '')
    item.prop_type = prop_type
    _restore_item_metadata(mat, item)
    return item


def _remove_item(mat, prop_name, prop_type=None):
    if mat is None or not hasattr(mat, 'wot_visual_properties'):
        return
    for idx in range(len(mat.wot_visual_properties) - 1, -1, -1):
        item = mat.wot_visual_properties[idx]
        if item.property_name == prop_name and (not prop_type or item.prop_type == prop_type):
            _cache_item_metadata(mat, item)
            mat.wot_visual_properties.remove(idx)


def find_property_nodes(mat, prop_name, prop_type):
    if mat is None or not getattr(mat, 'use_nodes', False) or not getattr(mat, 'node_tree', None):
        return ()
    nodes = mat.node_tree.nodes
    name = str(prop_name or '')
    if prop_type == 'VECTOR4':
        xyz = nodes.get(name + '.xyz')
        w = nodes.get(name + '.w')
        if xyz is not None and _frame_type(getattr(xyz, 'parent', None)) != 'VECTOR4':
            xyz = None
        if w is not None and _frame_type(getattr(w, 'parent', None)) != 'VECTOR4':
            w = None
        return tuple(n for n in (xyz, w) if n is not None)
    node = nodes.get(name)
    if node is not None and _frame_type(getattr(node, 'parent', None)) == prop_type:
        return (node,)
    # Preserve support for users who changed a node's display name but kept its label.
    for node in nodes:
        if _frame_type(getattr(node, 'parent', None)) != prop_type:
            continue
        if str(getattr(node, 'label', '') or '') == name:
            return (node,)
    return ()


def texture_node(mat, prop_name):
    found = find_property_nodes(mat, prop_name, 'TEXTURE')
    return found[0] if found else None


def image_name_to_dds(img):
    """The Blender Image datablock name is authoritative for export naming."""
    if img is None:
        return ''
    name = str(getattr(img, 'name', '') or '').strip()
    if not name:
        try:
            name = os.path.basename(bpy.path.abspath(img.filepath))
        except Exception:
            name = ''
    name = os.path.basename(name.replace('\\', '/'))
    # Blender duplicate suffix: foo.tga.001 -> foo.tga
    name = re.sub(r'\.\d{3}$', '', name)
    root, ext = os.path.splitext(name)
    if ext.lower() in {'.png', '.tga', '.bmp', '.jpg', '.jpeg', '.webp', '.dds', '.tif', '.tiff'}:
        return root + '.dds'
    return (name + '.dds') if name else ''


def _vector_values(xyz, w, fallback=(0.0, 0.0, 0.0, 0.0)):
    vals = list(fallback)[:4]
    while len(vals) < 4:
        vals.append(0.0)
    if xyz is not None:
        try:
            if input_socket is not None:
                vals[0] = float(input_socket(xyz, 'X', index=0).default_value)
                vals[1] = float(input_socket(xyz, 'Y', index=1).default_value)
                vals[2] = float(input_socket(xyz, 'Z', index=2).default_value)
            else:
                vals[0] = float(xyz.inputs[0].default_value)
                vals[1] = float(xyz.inputs[1].default_value)
                vals[2] = float(xyz.inputs[2].default_value)
        except Exception:
            pass
    if w is not None:
        try:
            vals[3] = float(w.outputs[0].default_value)
        except Exception:
            pass
    return tuple(vals[:4])


def add_property_nodes(mat, prop_type, prop_name, *, bool_value=False, int_value=0,
                       float_value=0.0, vector_value=(0.0, 0.0, 0.0, 0.0),
                       imported_path='', dds_format='', fallback_texture_name=''):
    if mat is None:
        return None
    prop_type = str(prop_type or '').upper()
    name = str(prop_name or '').strip()
    if prop_type not in FRAME_DEFS or not name:
        return None

    mat.use_nodes = True
    existing = find_property_nodes(mat, name, prop_type)
    if existing:
        item = ensure_item(mat, name, prop_type)
        if prop_type == 'TEXTURE':
            if imported_path != '':
                item.imported_path = normalize_resource_dir(imported_path)
            if dds_format:
                item.dds_format = dds_format
            if fallback_texture_name:
                item.texture_fallback_name = os.path.basename(fallback_texture_name.replace('\\', '/'))
        return item

    frame = ensure_frame(mat, prop_type)
    nodes = mat.node_tree.nodes
    _frame_name, _frame_label, color, _loc, _spacing = FRAME_DEFS[prop_type]
    y = _next_rel_y(mat, prop_type)

    if prop_type == 'TEXTURE':
        node = nodes.new('ShaderNodeTexImage')
        node.name = name
        node.label = name
        node.parent = frame
        node.location = (40, y)
        _set_node_color(node, color)
        try:
            node.extension = 'REPEAT'
        except Exception:
            pass
    elif prop_type == 'VECTOR4':
        vals = list(vector_value)[:4]
        while len(vals) < 4:
            vals.append(0.0)
        xyz = nodes.new('ShaderNodeCombineXYZ')
        xyz.name = name + '.xyz'
        xyz.label = name + '.xyz'
        xyz.parent = frame
        xyz.location = (40, y)
        xyz.inputs[0].default_value = float(vals[0])
        xyz.inputs[1].default_value = float(vals[1])
        xyz.inputs[2].default_value = float(vals[2])
        _set_node_color(xyz, color)
        w = nodes.new('ShaderNodeValue')
        w.name = name + '.w'
        w.label = name + '.w'
        w.parent = frame
        w.location = (340, y)
        w.outputs[0].default_value = float(vals[3])
        _set_node_color(w, color)
    else:
        node = nodes.new('ShaderNodeValue')
        node.name = name
        node.label = name
        node.parent = frame
        node.location = (40, y)
        if prop_type == 'BOOL':
            sock = node.outputs[0]
            sock.default_value = 1.0 if bool_value else 0.0
            # ShaderNodeValue is still a float socket; live RNA sync below
            # snaps every manual Shader Editor edit back to exact 0 or 1.
        elif prop_type == 'INT':
            node.outputs[0].default_value = float(int(int_value))
        else:
            node.outputs[0].default_value = float(float_value)
        _set_node_color(node, color)

    item = ensure_item(mat, name, prop_type)
    _set_guard(mat, True)
    try:
        if prop_type == 'TEXTURE':
            item.imported_path = normalize_resource_dir(imported_path)
            item.dds_format = str(dds_format or '')
            item.texture_fallback_name = os.path.basename(str(fallback_texture_name or '').replace('\\', '/'))
        elif prop_type == 'BOOL':
            item.bool_value = bool(bool_value)
        elif prop_type == 'INT':
            item.int_value = int(int_value)
        elif prop_type == 'FLOAT':
            item.float_value = float(float_value)
        elif prop_type == 'VECTOR4':
            item.vector_value = tuple(float(v) for v in list(vector_value)[:4])
    finally:
        _set_guard(mat, False)
    try:
        mat.wot_material_initialized = True
    except Exception:
        pass
    return item


def remove_property_nodes(mat, prop_name, prop_type=None):
    if mat is None or not getattr(mat, 'node_tree', None):
        return
    name = str(prop_name or '')
    types = (prop_type,) if prop_type else tuple(FRAME_DEFS.keys())
    nodes = mat.node_tree.nodes
    for typ in types:
        for node in list(find_property_nodes(mat, name, typ)):
            try:
                nodes.remove(node)
            except Exception:
                pass
        _remove_item(mat, name, typ)
        # Explicit panel/operator deletion is intentional; do not resurrect old
        # texture export metadata if a same-named property is created later.
        _PROPERTY_META_CACHE.pop(_meta_cache_key(mat, name, typ), None)
    _VECTOR_ORPHAN_CACHE.pop((_mat_key(mat), name), None)


def normalize_resource_dir(path):
    text = str(path or '').strip().replace('\\', '/')
    if not text:
        return ''
    # Imported .visual values may be passed here as a full texture resource.
    base = os.path.basename(text)
    if os.path.splitext(base)[1].lower() in {'.dds', '.tga', '.png', '.bmp', '.jpg', '.jpeg', '.webp', '.tif', '.tiff'}:
        text = os.path.dirname(text).replace('\\', '/')
    if re.match(r'^[A-Za-z]:/', text) or text.startswith('/'):
        return os.path.normpath(text).replace('\\', '/')
    return text.strip('/')


def resource_dir_from_selected_directory(path):
    """Convert a physical WoT res/res_mods folder to a visual resource path when possible."""
    text = os.path.abspath(bpy.path.abspath(str(path or ''))).replace('\\', '/')
    low = text.lower()
    marker = '/res_mods/'
    if marker in low:
        idx = low.index(marker)
        rest = text[idx + len(marker):].strip('/')
        parts = rest.split('/')
        if len(parts) >= 2:
            return '/'.join(parts[1:]).strip('/')
        return ''
    marker = '/res/'
    if marker in low:
        idx = low.index(marker)
        return text[idx + len(marker):].strip('/')
    return text.rstrip('/')


def texture_visual_path(mat, prop_name):
    node = texture_node(mat, prop_name)
    item = find_item(mat, prop_name, 'TEXTURE')
    filename = image_name_to_dds(getattr(node, 'image', None) if node else None)
    if not filename and item is not None:
        fallback = str(item.texture_fallback_name or '')
        if fallback:
            root, _ext = os.path.splitext(os.path.basename(fallback))
            filename = root + '.dds'
    if not filename:
        return ''
    directory = normalize_resource_dir(item.imported_path if item is not None else '')
    if directory and not os.path.isabs(directory):
        return (directory.rstrip('/') + '/' + filename).replace('\\', '/')
    # Absolute paths can never be serialized into a WoT visual.  If the chosen
    # folder is inside res/res_mods, derive the logical path; otherwise model-side.
    if directory and os.path.isabs(directory):
        logical = resource_dir_from_selected_directory(directory)
        if logical and not os.path.isabs(logical):
            return logical.rstrip('/') + '/' + filename
    return filename


def set_texture_metadata(mat, prop_name, imported_resource='', dds_format=''):
    item = ensure_item(mat, prop_name, 'TEXTURE')
    resource = str(imported_resource or '').replace('\\', '/')
    item.imported_path = normalize_resource_dir(resource)
    if resource:
        item.texture_fallback_name = os.path.basename(resource)
    if dds_format:
        item.dds_format = str(dds_format)
        if not str(getattr(item, 'dds_auto_format', '') or ''):
            item.dds_auto_format = str(dds_format)
    return item


def _legacy_prop_from_key(key):
    for prefix, typ in (
        ('bw_tex_', 'TEXTURE'),
        ('bw_bool_', 'BOOL'),
        ('bw_int_', 'INT'),
        ('bw_float_', 'FLOAT'),
        ('bw_vector4_', 'VECTOR4'),
        ('bw_vector_', 'VECTOR4'),
    ):
        if key.startswith(prefix) and len(key) > len(prefix):
            return typ, key[len(prefix):]
    return '', ''


def _parse_vec(raw):
    if isinstance(raw, str):
        parts = raw.replace(',', ' ').split()
    elif isinstance(raw, (list, tuple)):
        parts = raw
    else:
        parts = ()
    vals = []
    for value in parts:
        try:
            vals.append(float(value))
        except Exception:
            pass
    while len(vals) < 4:
        vals.append(0.0)
    return tuple(vals[:4])


def migrate_legacy_material(mat):
    """Move old visible bw_* material custom properties into typed RNA/node state."""
    if mat is None:
        return
    try:
        legacy_keys = [str(k) for k in mat.keys()]
    except Exception:
        legacy_keys = []

    # Metadata first.
    if 'bw_custom_fx' in legacy_keys:
        try:
            legacy_fx = str(mat.get('bw_custom_fx', '') or '')
            if legacy_fx:
                mat.BigWorld_Shader_Path = legacy_fx
        except Exception:
            pass
    if 'bw_material_identifier' in legacy_keys:
        try:
            mat.wot_material_identifier = str(mat.get('bw_material_identifier', '') or '')
        except Exception:
            pass
    if 'wot_material_initialized' in legacy_keys:
        try:
            mat.wot_material_initialized = bool(mat.get('wot_material_initialized', False))
        except Exception:
            pass

    for key in list(legacy_keys):
        typ, name = _legacy_prop_from_key(key)
        if not typ or name.startswith('dds_format_'):
            continue
        raw = mat.get(key)
        existing = find_property_nodes(mat, name, typ)
        if not existing:
            kwargs = {}
            if typ == 'TEXTURE':
                kwargs['imported_path'] = normalize_resource_dir(str(raw or ''))
                kwargs['fallback_texture_name'] = os.path.basename(str(raw or '').replace('\\', '/'))
                fmt_key = 'bw_dds_format_' + name
                kwargs['dds_format'] = str(mat.get(fmt_key, '') or '')
            elif typ == 'BOOL':
                if isinstance(raw, str):
                    kwargs['bool_value'] = raw.strip().lower() in {'true', '1', 'yes', 'on'}
                else:
                    kwargs['bool_value'] = bool(raw)
            elif typ == 'INT':
                try: kwargs['int_value'] = int(float(raw))
                except Exception: kwargs['int_value'] = 0
            elif typ == 'FLOAT':
                try: kwargs['float_value'] = float(raw)
                except Exception: kwargs['float_value'] = 0.0
            elif typ == 'VECTOR4':
                kwargs['vector_value'] = _parse_vec(raw)
            add_property_nodes(mat, typ, name, **kwargs)
        elif typ == 'TEXTURE':
            item = ensure_item(mat, name, typ)
            if not item.imported_path:
                item.imported_path = normalize_resource_dir(str(raw or ''))
            if not item.texture_fallback_name:
                item.texture_fallback_name = os.path.basename(str(raw or '').replace('\\', '/'))
            fmt = str(mat.get('bw_dds_format_' + name, '') or '')
            if fmt and not item.dds_format:
                item.dds_format = fmt

    # Remove only the superseded material-state custom properties.  Other addon
    # custom data is intentionally untouched.
    delete_prefixes = ('bw_tex_', 'bw_bool_', 'bw_int_', 'bw_float_', 'bw_vector4_', 'bw_vector_', 'bw_dds_format_')
    for key in list(legacy_keys):
        if key.startswith(delete_prefixes) or key in {'bw_custom_fx', 'bw_material_identifier', 'wot_material_initialized'}:
            try:
                del mat[key]
            except Exception:
                pass


def _scan_nodes(mat, cleanup_orphans=False, after_undo=False):
    records = {}
    if mat is None or not getattr(mat, 'use_nodes', False) or not getattr(mat, 'node_tree', None):
        return records
    nodes = mat.node_tree.nodes

    # Simple frame-owned parameters.
    for node in list(nodes):
        typ = _frame_type(getattr(node, 'parent', None))
        if typ not in {'TEXTURE', 'BOOL', 'INT', 'FLOAT'}:
            continue
        ntype = getattr(node, 'type', '')
        if typ == 'TEXTURE' and ntype != 'TEX_IMAGE':
            continue
        if typ in {'BOOL', 'INT', 'FLOAT'} and ntype != 'VALUE':
            continue
        name = str(getattr(node, 'name', '') or '').strip()
        if name:
            records[(typ, name)] = (node,)

    # Vector4 is represented by two nodes and is atomic.
    vec_frame = ensure_frame(mat, 'VECTOR4') if material_has_wot_frames(mat) else None
    xyz_by_name = {}
    w_by_name = {}
    if vec_frame is not None:
        for node in list(nodes):
            if getattr(node, 'parent', None) != vec_frame:
                continue
            name = str(getattr(node, 'name', '') or '')
            if getattr(node, 'type', '') == 'COMBXYZ' and name.endswith('.xyz'):
                xyz_by_name[name[:-4]] = node
            elif getattr(node, 'type', '') == 'VALUE' and name.endswith('.w'):
                w_by_name[name[:-2]] = node

    for name in sorted(set(xyz_by_name) | set(w_by_name)):
        xyz = xyz_by_name.get(name)
        w = w_by_name.get(name)
        cache_key = (_mat_key(mat), name)
        if xyz is not None and w is not None:
            vals = _vector_values(xyz, w)
            _VECTOR_ORPHAN_CACHE[cache_key] = vals
            records[('VECTOR4', name)] = (xyz, w)
            continue

        cached = _VECTOR_ORPHAN_CACHE.get(cache_key)
        item = find_item(mat, name, 'VECTOR4')
        fallback = tuple(item.vector_value) if item is not None else (cached or (0.0, 0.0, 0.0, 0.0))
        if after_undo and cached is not None:
            # A timer cleanup is outside Blender's native undo stack.  Recreate
            # the missing partner after Undo/Redo so the pair can never stay split.
            color = FRAME_DEFS['VECTOR4'][2]
            if xyz is None and w is not None:
                xyz = nodes.new('ShaderNodeCombineXYZ')
                xyz.name = name + '.xyz'; xyz.label = name + '.xyz'; xyz.parent = vec_frame
                xyz.location = (float(w.location.x) - 300.0, float(w.location.y))
                xyz.inputs[0].default_value = cached[0]; xyz.inputs[1].default_value = cached[1]; xyz.inputs[2].default_value = cached[2]
                _set_node_color(xyz, color)
            if w is None and xyz is not None:
                w = nodes.new('ShaderNodeValue')
                w.name = name + '.w'; w.label = name + '.w'; w.parent = vec_frame
                w.location = (float(xyz.location.x) + 300.0, float(xyz.location.y))
                w.outputs[0].default_value = cached[3]
                _set_node_color(w, color)
            if xyz is not None and w is not None:
                records[('VECTOR4', name)] = (xyz, w)
                continue

        if cleanup_orphans:
            _VECTOR_ORPHAN_CACHE[cache_key] = _vector_values(xyz, w, fallback)
            for node in (xyz, w):
                if node is not None:
                    try: nodes.remove(node)
                    except Exception: pass
        # No logical Vector4 is exposed while only half exists.

    return records


def sync_material_schema(mat, *, cleanup_orphans=False, after_undo=False, migrate=True):
    if mat is None:
        return {}
    if _guarded(mat):
        return {}
    _set_guard(mat, True)
    try:
        if migrate:
            migrate_legacy_material(mat)
        records = _scan_nodes(mat, cleanup_orphans=cleanup_orphans, after_undo=after_undo)
        present = set(records.keys())

        for (typ, name), nodes in records.items():
            item = ensure_item(mat, name, typ)
            if typ == 'TEXTURE':
                node = nodes[0]
                if not item.texture_fallback_name and getattr(node, 'image', None) is not None:
                    item.texture_fallback_name = image_name_to_dds(node.image)
            elif typ == 'BOOL':
                sock = nodes[0].outputs[0]
                raw = float(sock.default_value)
                canonical = 1.0 if raw > 0.5 else 0.0
                # The Shader Editor uses a Value node here, so canonicalize
                # its stored value immediately to an exact WoT boolean (0/1).
                if abs(raw - canonical) > 1.0e-7:
                    sock.default_value = canonical
                value = bool(canonical)
                if bool(item.bool_value) != value:
                    item.bool_value = value
            elif typ == 'INT':
                sock = nodes[0].outputs[0]
                raw = float(sock.default_value)
                value = int(round(raw))
                # Keep the Shader Editor representation consistent with the
                # declared WoT type instead of leaving 3.7 in an Int property.
                if abs(raw - float(value)) > 1.0e-7:
                    sock.default_value = float(value)
                if int(item.int_value) != value:
                    item.int_value = value
            elif typ == 'FLOAT':
                value = float(nodes[0].outputs[0].default_value)
                if abs(float(item.float_value) - value) > 1.0e-7:
                    item.float_value = value
            elif typ == 'VECTOR4':
                value = _vector_values(nodes[0], nodes[1], tuple(item.vector_value))
                current = tuple(float(v) for v in item.vector_value)
                if any(abs(current[i] - value[i]) > 1.0e-7 for i in range(4)):
                    item.vector_value = value

        # Node graph is structural truth: removing/moving a parameter node removes
        # it from the material panel as well.
        for idx in range(len(mat.wot_visual_properties) - 1, -1, -1):
            item = mat.wot_visual_properties[idx]
            if (item.prop_type, item.property_name) not in present:
                _cache_item_metadata(mat, item)
                mat.wot_visual_properties.remove(idx)

        if present and not bool(getattr(mat, 'wot_material_initialized', False)):
            try:
                mat.wot_material_initialized = True
            except Exception:
                pass
        return records
    finally:
        _set_guard(mat, False)


def collect_visual_properties(mat):
    """Return {name: (WoT XML type, serialized value)} directly from parameter nodes."""
    records = sync_material_schema(mat, cleanup_orphans=False, migrate=True)
    result = {}
    type_map = {'TEXTURE': 'Texture', 'VECTOR4': 'Vector4', 'BOOL': 'Bool', 'INT': 'Int', 'FLOAT': 'Float'}
    # Collection order is stable for the panel; export order is deterministic by type/name.
    for (typ, name), nodes in sorted(records.items(), key=lambda kv: (kv[0][0], kv[0][1].lower())):
        if typ == 'TEXTURE':
            value = texture_visual_path(mat, name)
            if value:
                result[name] = (type_map[typ], value)
        elif typ == 'BOOL':
            result[name] = ('Bool', 'true' if float(nodes[0].outputs[0].default_value) > 0.5 else 'false')
        elif typ == 'INT':
            result[name] = ('Int', str(int(round(float(nodes[0].outputs[0].default_value)))))
        elif typ == 'FLOAT':
            result[name] = ('Float', f"{float(nodes[0].outputs[0].default_value):.6f}")
        elif typ == 'VECTOR4':
            vals = _vector_values(nodes[0], nodes[1])
            result[name] = ('Vector4', ' '.join(f'{float(v):.6f}' for v in vals))
    return result


def texture_export_info(mat, prop_name):
    """Return node/item/current DDS name/original DDS format for one texture property."""
    node = texture_node(mat, prop_name)
    item = find_item(mat, prop_name, 'TEXTURE')
    image = getattr(node, 'image', None) if node is not None else None
    filename = image_name_to_dds(image)
    if not filename and item is not None and item.texture_fallback_name:
        root, _ext = os.path.splitext(os.path.basename(item.texture_fallback_name))
        filename = root + '.dds'
    return {
        'node': node,
        'item': item,
        'image': image,
        'filename': filename,
        'imported_path': normalize_resource_dir(item.imported_path if item is not None else ''),
        'dds_format': str(item.dds_format if item is not None else ''),
    }


def _apply_item_value(self, _context):
    mat = getattr(self, 'id_data', None)
    if mat is None or _guarded(mat):
        return
    nodes = find_property_nodes(mat, self.property_name, self.prop_type)
    if not nodes:
        return
    _set_guard(mat, True)
    try:
        if self.prop_type == 'BOOL':
            nodes[0].outputs[0].default_value = 1.0 if self.bool_value else 0.0
        elif self.prop_type == 'INT':
            nodes[0].outputs[0].default_value = float(int(self.int_value))
        elif self.prop_type == 'FLOAT':
            nodes[0].outputs[0].default_value = float(self.float_value)
        elif self.prop_type == 'VECTOR4' and len(nodes) == 2:
            vals = list(self.vector_value)
            xyz, w = nodes
            xyz.inputs[0].default_value = float(vals[0])
            xyz.inputs[1].default_value = float(vals[1])
            xyz.inputs[2].default_value = float(vals[2])
            w.outputs[0].default_value = float(vals[3])
    finally:
        _set_guard(mat, False)


class WOTMaterialVisualProperty(PropertyGroup):
    property_name: StringProperty(name='Property')
    prop_type: EnumProperty(name='Type', items=PROP_TYPES, default='FLOAT')
    imported_path: StringProperty(
        name='Imported Path',
        description='WoT resource/output directory only. The DDS filename is always taken from the Blender Image name.',
        default='',
    )
    dds_format: StringProperty(
        name='Export Format',
        description='DDS format passed to texconv on export. Kept as a string for backward compatibility with existing .blend files.',
        default='',
        options={'HIDDEN'},
    )
    # UI-only recommendation/original format marker.  Export continues to read
    # dds_format exactly as before; old .blend files simply see an empty value
    # here and derive the recommendation from their existing dds_format.
    dds_auto_format: StringProperty(name='Recommended DDS Format', default='', options={'HIDDEN'})
    texture_fallback_name: StringProperty(name='Imported Texture Name', default='', options={'HIDDEN'})
    bool_value: BoolProperty(name='Value', default=False, update=_apply_item_value)
    int_value: IntProperty(name='Value', default=0, update=_apply_item_value)
    float_value: FloatProperty(name='Value', default=0.0, update=_apply_item_value)
    vector_value: FloatVectorProperty(name='Value', size=4, default=(0.0, 0.0, 0.0, 0.0), update=_apply_item_value)
