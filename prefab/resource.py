# -*- coding: utf-8 -*-
"""Prefab resource-level Blender representation.

A WoT .prefab file is represented by a Blender Collection, not by a scene
Object.  The collection owns the prefab-file metadata (__type__, version,
versionModules).  The serialized ``objects`` value is represented by the root
CGF GameObject inside that collection.

Editor/runtime state is stored in a PropertyGroup on the Collection so it does
NOT pollute the root Empty's Custom Properties panel.
"""
import json
import os
import uuid
import bpy

from .constants import PREFAB_RAW_TYPE, ROOT_SERIALIZED_UUID


class WOTPrefabResourceMeta(bpy.types.PropertyGroup):
    is_resource: bpy.props.BoolProperty(default=False)
    instance_id: bpy.props.StringProperty(default='')
    source_path: bpy.props.StringProperty(default='')
    raw_text: bpy.props.StringProperty(default='')
    root_uuid: bpy.props.StringProperty(default=ROOT_SERIALIZED_UUID)
    # Nested .prefab instances are real editable prefab resources placed below
    # their serialized reference GameObject. Parent export uses these fields to
    # diff edits back into the parent's UUID-keyed ``overrides`` map without
    # flattening the referenced prefab.
    is_nested_instance: bpy.props.BoolProperty(default=False)
    parent_instance_id: bpy.props.StringProperty(default='')
    reference_owner_uuid: bpy.props.StringProperty(default='')
    reference_path: bpy.props.StringProperty(default='')
    active_sequence_uuid: bpy.props.StringProperty(default='')
    active_layer: bpy.props.StringProperty(default='')
    selected_content: bpy.props.StringProperty(default='')
    sync_guard: bpy.props.BoolProperty(default=False)
    live_registry_json: bpy.props.StringProperty(default='')


_registered = False
_ui_expanded = {}


def register():
    global _registered
    if _registered:
        return
    bpy.utils.register_class(WOTPrefabResourceMeta)
    bpy.types.Collection.wot_prefab_resource = bpy.props.PointerProperty(type=WOTPrefabResourceMeta)
    _registered = True


def unregister():
    global _registered
    if not _registered:
        return
    try:
        del bpy.types.Collection.wot_prefab_resource
    except Exception:
        pass
    try:
        bpy.utils.unregister_class(WOTPrefabResourceMeta)
    except Exception:
        pass
    _ui_expanded.clear()
    _registered = False


def is_resource_collection(col):
    try:
        return bool(col and col.wot_prefab_resource.is_resource)
    except Exception:
        return False


def _unique_collection_name(name):
    # bpy.data.collections.new already de-duplicates, but keeping the exact
    # source filename when possible makes the Outliner resource obvious.
    return name or 'New.prefab'


def create_resource_collection(context, basename, data=None, source_path='',
                               parent_collection=None, parent_instance_id='',
                               reference_owner_uuid='', reference_path=''):
    name = _unique_collection_name(basename)
    col = bpy.data.collections.new(name)
    if parent_collection is not None:
        parent_collection.children.link(col)
    else:
        context.scene.collection.children.link(col)

    meta = col.wot_prefab_resource
    meta.is_resource = True
    meta.instance_id = str(uuid.uuid4())
    meta.source_path = source_path or ''
    meta.root_uuid = ((data or {}).get('objects') or {}).get('uuid') or ROOT_SERIALIZED_UUID
    meta.is_nested_instance = bool(parent_collection is not None and reference_owner_uuid)
    meta.parent_instance_id = str(parent_instance_id or '')
    meta.reference_owner_uuid = str(reference_owner_uuid or '')
    meta.reference_path = str(reference_path or '')

    # These are actual serialized prefab-file fields, not editor bookkeeping.
    col['__type__'] = (data or {}).get('__type__', PREFAB_RAW_TYPE)
    col['version'] = int((data or {}).get('version', 5))
    try:
        col['versionModules'] = dict((data or {}).get('versionModules', {}) or {})
    except Exception:
        col['versionModules'] = {}

    return col


def resource_from_object(obj):
    if obj is None:
        return None
    try:
        for col in obj.users_collection:
            if is_resource_collection(col):
                return col
    except Exception:
        pass
    return None


def resource_from_root(root):
    return resource_from_object(root)


def resource_objects(root_or_col):
    """Return Blender Objects owned by exactly one prefab resource boundary.

    Collection.all_objects is recursive. Once nested prefab resources are
    represented as child Collections, using it directly makes a parent prefab
    accidentally see/edit/delete the child's objects. Membership is therefore
    filtered by the object's own resource Collection.
    """
    col = root_or_col if isinstance(root_or_col, bpy.types.Collection) else resource_from_object(root_or_col)
    if col is None:
        return []
    try:
        return [obj for obj in col.all_objects if resource_from_object(obj) == col]
    except Exception:
        return []


def nested_resource_for(parent_col, reference_owner_uuid):
    """Return the materialized child resource for one serialized prefab ref."""
    if parent_col is None:
        return None
    parent_iid = instance_id(parent_col)
    wanted = str(reference_owner_uuid or '')
    try:
        for child in parent_col.children:
            if not is_resource_collection(child):
                continue
            meta = child.wot_prefab_resource
            if (meta.is_nested_instance and
                    str(meta.parent_instance_id or '') == str(parent_iid or '') and
                    str(meta.reference_owner_uuid or '') == wanted):
                return child
    except Exception:
        pass
    return None


def root_object(col):
    if not is_resource_collection(col):
        return None
    uid = col.wot_prefab_resource.root_uuid
    try:
        for obj in col.objects:
            if object_uuid(obj) == uid:
                return obj
    except Exception:
        pass
    return None


def root_from_object(obj):
    col = resource_from_object(obj)
    return root_object(col) if col else None


def is_root_object(obj):
    col = resource_from_object(obj)
    return bool(col and root_object(col) == obj)


def all_resources():
    try:
        return [c for c in bpy.data.collections if is_resource_collection(c)]
    except Exception:
        return []


def all_roots():
    return [r for r in (root_object(c) for c in all_resources()) if r is not None]


def instance_id(root_or_col):
    col = root_or_col if isinstance(root_or_col, bpy.types.Collection) else resource_from_object(root_or_col)
    if col is not None and is_resource_collection(col):
        return col.wot_prefab_resource.instance_id
    # compatibility with old imported scenes
    try:
        return root_or_col.get('wot_prefab_instance_id', '') or ''
    except Exception:
        return ''


def source_path(root_or_col):
    col = root_or_col if isinstance(root_or_col, bpy.types.Collection) else resource_from_object(root_or_col)
    if col is not None and is_resource_collection(col):
        return col.wot_prefab_resource.source_path
    return ''


def set_raw_text(root_or_col, text_name):
    col = root_or_col if isinstance(root_or_col, bpy.types.Collection) else resource_from_object(root_or_col)
    if col is not None and is_resource_collection(col):
        col.wot_prefab_resource.raw_text = text_name or ''
        return
    try:
        root_or_col['wot_prefab_raw_text'] = text_name or ''
    except Exception:
        pass


def raw_text(root_or_col):
    col = root_or_col if isinstance(root_or_col, bpy.types.Collection) else resource_from_object(root_or_col)
    if col is not None and is_resource_collection(col):
        return col.wot_prefab_resource.raw_text
    try:
        return root_or_col.get('wot_prefab_raw_text', '') or ''
    except Exception:
        return ''


def set_active_state(root, sequence_uuid, layer):
    col = resource_from_object(root)
    if col is None:
        return
    meta = col.wot_prefab_resource
    meta.active_sequence_uuid = sequence_uuid or ''
    meta.active_layer = layer or ''


def active_state(root):
    col = resource_from_object(root)
    if col is None:
        return '', ''
    meta = col.wot_prefab_resource
    return meta.active_sequence_uuid, meta.active_layer


def set_selected_content(root, key):
    col = resource_from_object(root)
    if col is not None:
        col.wot_prefab_resource.selected_content = key or ''


def selected_content(root):
    col = resource_from_object(root)
    if col is None:
        return ''
    return col.wot_prefab_resource.selected_content or ''


def ui_expanded(root, key, default=True):
    iid = instance_id(root)
    return _ui_expanded.get((iid, str(key)), bool(default))


def toggle_ui(root, key):
    iid = instance_id(root)
    k = (iid, str(key))
    _ui_expanded[k] = not _ui_expanded.get(k, True)
    return _ui_expanded[k]


def live_registry(root):
    col = resource_from_object(root)
    if col is None:
        return {}
    raw = col.wot_prefab_resource.live_registry_json or ''
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


def set_live_registry(root, reg):
    col = resource_from_object(root)
    if col is not None:
        col.wot_prefab_resource.live_registry_json = json.dumps(reg or {}, ensure_ascii=False)


def sync_guard(root):
    col = resource_from_object(root)
    return bool(col and col.wot_prefab_resource.sync_guard)


def set_sync_guard(root, value):
    col = resource_from_object(root)
    if col is not None:
        col.wot_prefab_resource.sync_guard = bool(value)


def object_uuid(obj):
    try:
        if 'uuid' in obj:
            return str(obj.get('uuid') or '')
    except Exception:
        pass
    try:
        return str(obj.get('wot_prefab_uuid') or '')
    except Exception:
        return ''


def _json_to_idprop(value):
    """Convert arbitrary JSON into IDProperty-safe nested dictionaries.

    Blender ID properties support nested dictionaries but not JSON arrays of
    dictionaries. Arrays are therefore represented losslessly as a dictionary
    with __wot_json_type__='array' and numeric string keys. Export can reverse
    this representation later.
    """
    if value is None:
        return {'__wot_json_type__': 'null'}
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        # Nested Blender IDProperty groups may still route Python ints through
        # a 32-bit C-int conversion on some builds. Preserve larger WoT hashes
        # losslessly as a tagged decimal string and restore them on export.
        if value < -2147483648 or value > 2147483647:
            return {'__wot_json_type__': 'bigint', 'value': str(value)}
        return value
    if isinstance(value, (float, str)):
        return value
    if isinstance(value, list):
        out = {'__wot_json_type__': 'array', '__length__': len(value)}
        for i, item in enumerate(value):
            out[str(i)] = _json_to_idprop(item)
        return out
    if isinstance(value, dict):
        return {str(k): _json_to_idprop(v) for k, v in value.items()}
    return str(value)


def mirror_resource_fields(col, data):
    if col is None:
        return
    col['__type__'] = data.get('__type__', PREFAB_RAW_TYPE)
    col['version'] = int(data.get('version', 5))
    try:
        col['versionModules'] = _json_to_idprop(data.get('versionModules', {}) or {})
    except Exception:
        col['versionModules'] = {}


def mirror_game_object(obj, node):
    """Expose export-relevant serialized GO data in Blender Custom Properties."""
    if obj is None or node is None:
        return
    try:
        obj['uuid'] = node.get('uuid') or ''
        flags = node.get('flags', []) or []
        if flags:
            obj['flags'] = _json_to_idprop(flags)
        elif 'flags' in obj:
            del obj['flags']
        obj['components'] = _json_to_idprop(node.get('components', {}) or {})
        # GameObject-level prefab composition fields are serialized alongside
        # components, not inside them. Expose them for exact round-trip/export.
        if isinstance(node.get('prefab'), str) and node.get('prefab'):
            obj['prefab'] = str(node.get('prefab'))
        elif 'prefab' in obj:
            del obj['prefab']
    except Exception as exc:
        print('[WoT Prefab] custom-property mirror failed for %s: %s' % (getattr(obj, 'name', '?'), exc))


def clean_legacy_root_properties(root):
    """Remove editor bookkeeping that used to clutter root Custom Properties."""
    if root is None:
        return
    keep = {'uuid', 'flags', 'components', 'prefab'}
    for key in list(root.keys()):
        if key in keep:
            continue
        if str(key).startswith('wot_prefab_'):
            try:
                del root[key]
            except Exception:
                pass


def resource_basename(col):
    return col.name if col is not None else 'New.prefab'


def _walk_serialized(root_node):
    yield root_node
    for child in root_node.get('children', []) or []:
        for n in _walk_serialized(child):
            yield n


def mirror_scene_graph(root, data):
    """Refresh export-facing UUID/flags/components from working prefab data.

    N-panel edits write to working data first; this function mirrors those edits
    back onto the corresponding Blender Object/PoseBone custom properties.
    """
    col = resource_from_object(root)
    if col is None:
        return
    mirror_resource_fields(col, data)
    idx = {n.get('uuid'): n for n in _walk_serialized(data.get('objects') or {}) if n.get('uuid') is not None}

    try:
        for obj in resource_objects(col):
            uid = object_uuid(obj)
            node = idx.get(uid)
            if node is not None:
                mirror_game_object(obj, node)
    except Exception:
        pass

    # NodeLeader GameObjects are represented by PoseBones rather than duplicate
    # Empties, so refresh their serialized mirrors too.
    try:
        for obj in resource_objects(col):
            if obj.type != 'ARMATURE':
                continue
            for pbone in obj.pose.bones:
                uid = object_uuid(pbone)
                node = idx.get(uid)
                if node is not None:
                    mirror_game_object(pbone, node)
    except Exception:
        pass


def idprop_to_json(value):
    """Reverse _json_to_idprop for export/live custom-property edits."""
    # IDPropertyGroup exposes keys/get but is not always isinstance(dict).
    if hasattr(value, 'keys') and hasattr(value, 'get'):
        try:
            kind = value.get('__wot_json_type__')
        except Exception:
            kind = None
        if kind == 'null':
            return None
        if kind == 'bigint':
            try:
                return int(str(value.get('value', '0')))
            except Exception:
                return 0
        if kind == 'array':
            try:
                length = int(value.get('__length__', 0) or 0)
            except Exception:
                length = 0
            return [idprop_to_json(value.get(str(i))) for i in range(length)]
        out = {}
        try:
            for key in value.keys():
                if key in {'__wot_json_type__', '__length__'}:
                    continue
                out[str(key)] = idprop_to_json(value.get(key))
        except Exception:
            pass
        return out

    if hasattr(value, 'to_list'):
        try:
            return value.to_list()
        except Exception:
            pass

    if isinstance(value, (bool, int, float, str)) or value is None:
        return value

    try:
        return list(value)
    except Exception:
        return value


def selected_game_object_uuid(context):
    """Return serialized prefab GO UUID represented by the current Blender selection.

    PoseBones mirror NodeLeader GameObjects. Imported Armatures/Meshes resolve to
    their owning BW::DynamicModel GameObject. Ordinary prefab Empties expose
    their serialized ``uuid`` directly.
    """
    try:
        pbone = context.active_pose_bone
    except Exception:
        pbone = None
    if pbone is not None:
        uid = object_uuid(pbone)
        if uid:
            return uid

    obj = getattr(context, 'active_object', None)
    seen = set()
    while obj is not None and id(obj) not in seen:
        seen.add(id(obj))
        uid = object_uuid(obj)
        if uid:
            return uid
        try:
            uid = str(obj.get('wot_prefab_model_owner_uuid') or '')
        except Exception:
            uid = ''
        if uid:
            return uid
        obj = getattr(obj, 'parent', None)
    return ''


def is_serialized_prefab_object(obj):
    """Whether an Object itself mirrors a serialized GameObject."""
    if obj is None:
        return False
    try:
        return bool(object_uuid(obj) and 'components' in obj)
    except Exception:
        return False


def is_prefab_runtime_member(obj):
    """Imported model/mesh/armature belonging to a serialized DynamicModel GO."""
    if obj is None:
        return False
    try:
        return bool(obj.get('wot_prefab_model_owner_uuid'))
    except Exception:
        return False
