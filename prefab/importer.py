# -*- coding: utf-8 -*-
"""Generic WoT CGF prefab importer.

v1.0 object-graph rule
======================
The serialized ``objects`` tree is a GameObject tree.  We must reconstruct that
tree FIRST, then interpret each GameObject's components.

Important distinction:

    objects.children[] item:
        {
            "name": "...",
            "uuid": "...",
            "components": {...}
        }
        -> serialized CGF GameObject

    BW::SequenceComponent -> layer -> track -> parameters[]:
        {
            "component": "cgf::TransformComponent",
            "property": [...],
            "keys": [...]
        }
        -> property animation DATA, NOT another GameObject

Blender representations used currently:
    BW::DynamicModel                         -> Empty anchor + imported model/Armature
    BW::NodeLeaderComponent                  -> real imported model PoseBone
    ordinary/spatial cgf::TransformComponent -> Empty
    Sound / Particle / collision helpers     -> Empty for now, preserving hierarchy
    non-spatial data-only components         -> remain prefab metadata

This is deliberately generic; F135 is only one test resource.
"""

import json
import os
import uuid

import bpy
from mathutils import Matrix

from .constants import (
    CURRENT_KNOWN_VERSION,
    PROP_IS_ROOT,
    PROP_IS_GO,
    PROP_INSTANCE_ID,
    PROP_SERIALIZED_UUID,
    PROP_SOURCE_PATH,
    PROP_VERSION,
    PROP_VERSION_MODULES,
    PROP_COMPONENT_TYPES,
)
from .schema import (
    load_prefab_file,
    walk_game_objects,
    sequence_owners,
    layer_name,
    index_game_objects,
)
from .raw_storage import store_raw_prefab
from .resource import (
    create_resource_collection, mirror_game_object, clean_legacy_root_properties,
    instance_id as resource_instance_id, resource_from_object, resource_objects, object_uuid,
)
from .transforms import apply_transform_component
from .model_import import import_dynamic_model, apply_state_switcher_visibility
from .animation_import import import_sequence
from .animation_runtime import activate_state
from .constraints import apply_look_at_constraints
from .proxies import build_proxies
from .scene_sync import capture_live_registry
from .live_edit import ensure_look_at
from .prefab_reference import (
    MAX_REFERENCE_DEPTH, prefab_reference_nodes,
    resolve_prefab_resource, normalized_reference_key,
    load_prefab_instance_data,
)


PROP_SERIALIZED_NAME = 'wot_prefab_serialized_name'
PROP_SERIALIZED_PATH = 'wot_prefab_serialized_path'
PROP_FLAGS_JSON = 'wot_prefab_flags_json'
PROP_REPRESENTATION = 'wot_prefab_representation'


def _parents(root):
    out = {}

    def rec(node, parent=None):
        out[node.get('uuid')] = parent
        for child in node.get('children', []) or []:
            rec(child, node)

    rec(root)
    return out


def _paths(root):
    out = {}

    def rec(node, parent_path=''):
        name = node.get('name') or '<unnamed>'
        path = (parent_path + '/' + name) if parent_path else name
        out[node.get('uuid')] = path
        for child in node.get('children', []) or []:
            rec(child, path)

    rec(root)
    return out


def _dynamic_nodes(root):
    return [
        node for node in walk_game_objects(root)
        if isinstance(
            (node.get('components') or {}).get('BW::DynamicModel'),
            dict
        )
    ]


def _nodeleader(node):
    value = (node.get('components') or {}).get('BW::NodeLeaderComponent')
    return value if isinstance(value, dict) else None


def _nearest_dynamic_ancestor(node, parents, dyn_by_uuid):
    parent = parents.get(node.get('uuid'))
    while parent is not None:
        if parent.get('uuid') in dyn_by_uuid:
            return parent
        parent = parents.get(parent.get('uuid'))
    return None


def _is_spatial_game_object(node, root_uuid):
    """Return whether this serialized GO gets a Blender Object representation.

    NodeLeader GameObjects are represented by the target PoseBone instead of a
    duplicate Empty.  Everything else that owns a Transform, a DynamicModel, or
    child GameObjects is a real scene/hierarchy node.
    """
    uid = node.get('uuid')
    comps = node.get('components') or {}

    if uid == root_uuid:
        return True

    # NodeLeader is a serialized GO, but its Blender scene representation is the
    # actual node/bone from the imported DynamicModel.
    if _nodeleader(node):
        return False

    if isinstance(comps.get('BW::DynamicModel'), dict):
        return True

    # GameObject-level prefab references are real instance anchors even when
    # they omit a local TransformComponent/children. The referenced resource is
    # materialized as a nested prefab Collection below this anchor.
    if isinstance(node.get('prefab'), str) and node.get('prefab').strip():
        return True

    if 'cgf::TransformComponent' in comps:
        return True

    # Keep hierarchy/container GameObjects even when their transform component
    # is omitted by serialization defaults.
    if node.get('children'):
        return True

    return False


def _scene_uuid_set(root):
    root_uuid = root.get('uuid')
    return {
        node.get('uuid')
        for node in walk_game_objects(root)
        if node.get('uuid') and _is_spatial_game_object(node, root_uuid)
    }


def _empty_style(node):
    """Small semantic viewport representation for non-model CGF GameObjects."""
    comps = set((node.get('components') or {}).keys())

    if any('Sound' in name for name in comps):
        return 'CIRCLE', 0.12

    if any(('Particle' in name) or ('VFX' in name) or ('Effect' in name)
           for name in comps):
        return 'CONE', 0.12

    if any(('Collider' in name) or ('Collision' in name)
           for name in comps):
        return 'CUBE', 0.12

    if any('Visibility' in name for name in comps):
        return 'CUBE', 0.08

    # A pure TransformComponent is commonly a target/pivot/helper point:
    # F135 support_target is exactly this case.
    if comps == {'cgf::TransformComponent'}:
        return 'SPHERE', 0.10

    return 'PLAIN_AXES', 0.20


def _mark_game_object(obj, node, instance_id, path, representation='EMPTY'):
    # Export-facing data only. Runtime/editor bookkeeping lives on the prefab
    # Collection PropertyGroup or imported model members, not on serialized GO
    # Custom Properties.
    mirror_game_object(obj, node)


def _create_scene_object(node, parent_obj, collection, instance_id, path):
    name = node.get('name') or 'PrefabGO'
    obj = bpy.data.objects.new(name, None)
    collection.objects.link(obj)
    obj.parent = parent_obj

    style, size = _empty_style(node)
    obj.empty_display_type = style
    obj.empty_display_size = size

    _mark_game_object(obj, node, instance_id, path, 'EMPTY')
    apply_transform_component(
        obj,
        (node.get('components') or {}).get('cgf::TransformComponent') or {}
    )

    return obj


def _mark_nodeleader_bone(pbone, node, instance_id, path):
    # A NodeLeader GameObject is represented by the actual PoseBone. UUID and
    # components are enough for round-trip/edit binding; do not clutter it with
    # editor-only wot_prefab_* fields.
    try:
        mirror_game_object(pbone, node)
    except Exception:
        pass


def _write_report(prefab_name, lines):
    name = 'WOT_PREFAB_IMPORT::%s' % prefab_name
    txt = bpy.data.texts.get(name) or bpy.data.texts.new(name)
    txt.clear()
    txt.write('\n'.join(lines) + '\n')


def import_prefab(filepath, context, _parent_collection=None, _parent_object=None,
                  _data_override=None, _reference_stack=None,
                  _reference_owner_uuid='', _reference_path=''):
    # Public imports load the source file directly. Nested prefab instances pass
    # an effective private copy with their UUID-keyed overrides already applied.
    data = _data_override if isinstance(_data_override, dict) else load_prefab_file(filepath)
    root_node = data['objects']
    idx = index_game_objects(root_node)

    basename = os.path.basename(filepath)
    prefab_name = os.path.splitext(basename)[0]
    iid = ''  # assigned by the prefab resource Collection below

    reference_stack = list(_reference_stack or [])
    current_ref_key = normalized_reference_key(filepath)
    if current_ref_key and current_ref_key not in reference_stack:
        reference_stack.append(current_ref_key)

    report = [
        '=== WoT PREFAB IMPORT %s ===' % basename,
        'schema version: %s' % data.get('version'),
        'OBJECT GRAPH MODE: serialized objects.children hierarchy first',
    ]

    # The .prefab file itself is a Blender Collection resource. The serialized
    # data['objects'] value becomes the root CGF GameObject inside it.
    parent_iid = resource_instance_id(_parent_collection) if _parent_collection is not None else ''
    collection = create_resource_collection(
        context, basename, data, filepath,
        parent_collection=_parent_collection,
        parent_instance_id=parent_iid,
        reference_owner_uuid=_reference_owner_uuid,
        reference_path=_reference_path,
    )
    iid = collection.wot_prefab_resource.instance_id

    parents = _parents(root_node)
    paths = _paths(root_node)
    dyn_nodes = _dynamic_nodes(root_node)
    dyn_by_uuid = {node.get('uuid'): node for node in dyn_nodes}
    scene_uuids = _scene_uuid_set(root_node)

    # ------------------------------------------------------------------
    # 1) Reconstruct the serialized GameObject hierarchy FIRST.
    # ------------------------------------------------------------------
    blender_go = {}

    def ensure_scene_go(uid):
        if uid in blender_go:
            return blender_go[uid]

        node = idx.get(uid)
        if node is None or uid not in scene_uuids:
            return None

        parent_obj = None
        parent_node = parents.get(uid)

        if parent_node is not None:
            parent_uid = parent_node.get('uuid')

            if parent_uid in scene_uuids:
                parent_obj = ensure_scene_go(parent_uid)
            else:
                # Parent may be a NodeLeader represented by a PoseBone rather
                # than an Empty. Until the model exists, attach to the nearest
                # represented serialized ancestor. The binding itself remains
                # preserved by UUID metadata.
                ancestor = parent_node
                while ancestor is not None:
                    ancestor_uid = ancestor.get('uuid')
                    if ancestor_uid in scene_uuids:
                        parent_obj = ensure_scene_go(ancestor_uid)
                        break
                    ancestor = parents.get(ancestor_uid)

        obj = _create_scene_object(
            node,
            parent_obj,
            collection,
            iid,
            paths.get(uid, '')
        )
        blender_go[uid] = obj

        report.append(
            'SCENE GO: %s | %s | components=%s' % (
                paths.get(uid, node.get('name') or uid),
                uid,
                ', '.join(sorted((node.get('components') or {}).keys()))
            )
        )

        return obj

    # Important: instantiate EVERY represented GameObject, not only ancestors
    # that happen to be requested later.  v0.4-v0.9 marked support_target as
    # "needed" but never called ensure_struct() for it, causing the false
    # LookAt [MISSING] state.
    for node in walk_game_objects(root_node):
        uid = node.get('uuid')
        if uid in scene_uuids:
            ensure_scene_go(uid)

    root_obj = blender_go[root_node.get('uuid')]
    if _parent_object is not None:
        # Keep the nested resource's serialized root transform local to the
        # prefab-reference GameObject. This mirrors prefab composition without
        # flattening either resource into the other.
        root_obj.parent = _parent_object
        try:
            root_obj.matrix_parent_inverse = Matrix.Identity(4)
        except Exception:
            pass

    # Legacy markers remain only during import so older helper modules can bind.
    # They are stripped from the root before returning to Blender.
    root_obj[PROP_IS_ROOT] = True
    root_obj[PROP_SOURCE_PATH] = filepath
    root_obj[PROP_VERSION] = int(data.get('version', 0))
    root_obj[PROP_VERSION_MODULES] = json.dumps(data.get('versionModules', {}), ensure_ascii=False)

    store_raw_prefab(root_obj, data, iid, basename)

    # Explicit diagnostic for the F135-style transform-only target case, but
    # generic enough to report every pure Transform marker.
    for node in walk_game_objects(root_node):
        comps = node.get('components') or {}
        if set(comps.keys()) == {'cgf::TransformComponent'}:
            obj = blender_go.get(node.get('uuid'))
            report.append(
                'TRANSFORM MARKER: %s -> %s' % (
                    node.get('name') or node.get('uuid'),
                    obj.name if obj is not None else 'NOT REPRESENTED'
                )
            )

    # ------------------------------------------------------------------
    # 2) Attach/import components onto those GameObjects.
    # ------------------------------------------------------------------
    model_bindings = {}
    prefab_dir = os.path.dirname(filepath)

    for node in dyn_nodes:
        uid = node.get('uuid')

        # DynamicModel is a component OF the serialized GameObject, so the
        # previously created GO object is reused as the model anchor.
        anchor = blender_go.get(uid)
        if anchor is None:
            # Defensive fallback for unusual data-only roots.
            anchor = ensure_scene_go(uid)

        parent_obj = anchor.parent if anchor is not None else root_obj

        binding = import_dynamic_model(
            node,
            parent_obj,
            collection,
            iid,
            prefab_dir,
            report,
            existing_anchor=anchor,
        )

        model_bindings[uid] = binding
        blender_go[uid] = binding['anchor']

    # Prefab import intentionally does NOT materialize EFF/VFX resources.
    # BW::Particle and its serialized effect resource path remain in prefab data,
    # so export/round-trip keeps the original reference without flooding the scene
    # with the VFX editor object tree.
    report.append('EFF/VFX PREFAB IMPORT: SKIPPED')

    # ------------------------------------------------------------------
    # 2b) Materialize GameObject-level nested .prefab references.
    # ------------------------------------------------------------------
    # Each referenced prefab remains its own Blender Collection/resource. This
    # preserves its own Sequence/Animator/component behavior and gives repeated
    # instances independent runtime state. The parent keeps only its serialized
    # ``prefab`` path + ``overrides`` map, exactly like the game resource.
    prefab_dir = os.path.dirname(filepath)
    for ref_node in prefab_reference_nodes(root_node):
        owner_uuid = str(ref_node.get('uuid') or '')
        owner_obj = blender_go.get(owner_uuid)
        ref_path = str(ref_node.get('prefab') or '')
        if owner_obj is None:
            report.append('PREFAB REF UNREPRESENTED: %s -> %s' % (owner_uuid, ref_path))
            continue
        if len(reference_stack) >= MAX_REFERENCE_DEPTH:
            report.append('PREFAB REF DEPTH LIMIT: %s -> %s' % (ref_node.get('name') or owner_uuid, ref_path))
            continue

        resolved = resolve_prefab_resource(ref_path, prefab_dir)
        if not resolved:
            report.append('PREFAB REF MISSING: %s -> %s' % (ref_node.get('name') or owner_uuid, ref_path))
            continue

        resolved_key = normalized_reference_key(resolved)
        if resolved_key in reference_stack:
            report.append('PREFAB REF CYCLE SKIPPED: %s -> %s' % (ref_node.get('name') or owner_uuid, ref_path))
            continue

        try:
            child_data, override_stats = load_prefab_instance_data(
                resolved, ref_node.get('overrides') or {}
            )
            child_root, child_warning = import_prefab(
                resolved, context,
                _parent_collection=collection,
                _parent_object=owner_obj,
                _data_override=child_data,
                _reference_stack=reference_stack,
                _reference_owner_uuid=owner_uuid,
                _reference_path=ref_path,
            )
            report.append(
                'PREFAB REF OK: %s -> %s | overrides=%d/%d%s' % (
                    ref_node.get('name') or owner_uuid,
                    ref_path,
                    int(override_stats.get('applied', 0)),
                    int(override_stats.get('requested', 0)),
                    (' | missing override UUIDs=%d' % len(override_stats.get('missing', [])))
                    if override_stats.get('missing') else '',
                )
            )
            if child_warning:
                report.append('PREFAB REF WARNING: %s' % child_warning)
        except Exception as exc:
            report.append('PREFAB REF FAILED: %s -> %s | %s' % (
                ref_node.get('name') or owner_uuid, ref_path, exc
            ))

    apply_state_switcher_visibility(
        root_node, model_bindings, report
    )

    # ------------------------------------------------------------------
    # 3) Resolve serialized GameObjects to LIVE Blender owners.
    # ------------------------------------------------------------------
    target_bindings = {}

    for uid, obj in blender_go.items():
        target_bindings[uid] = {
            'kind': 'object',
            'object': obj,
        }

    for node in walk_game_objects(root_node):
        nl = _nodeleader(node)
        if not nl:
            continue

        model_node = _nearest_dynamic_ancestor(
            node, parents, dyn_by_uuid
        )
        if model_node is None:
            report.append(
                'NODELEADER UNRESOLVED: %s -> no DynamicModel ancestor' %
                (node.get('name') or node.get('uuid'))
            )
            continue

        model_binding = model_bindings.get(model_node.get('uuid'))
        armature = (
            model_binding.get('armature')
            if model_binding else None
        )
        bone_name = nl.get('nodeName') or ''
        pbone = (
            armature.pose.bones.get(bone_name)
            if armature is not None else None
        )

        if pbone is None:
            report.append(
                'NODELEADER UNRESOLVED: %s -> %s' %
                (node.get('name'), bone_name)
            )
            continue

        _mark_nodeleader_bone(
            pbone,
            node,
            iid,
            paths.get(node.get('uuid'), '')
        )

        target_bindings[node.get('uuid')] = {
            'kind': 'bone',
            'armature': armature,
            'bone': bone_name,
            'model_uuid': model_node.get('uuid'),
            'model_name': model_node.get('name') or armature.name,
        }

        report.append(
            'NODELEADER BONE: %s -> %s.%s | uuid=%s' % (
                node.get('name'),
                model_node.get('name'),
                bone_name,
                node.get('uuid')
            )
        )

    # ------------------------------------------------------------------
    # 4) Build constraints only after the whole object graph exists.
    # ------------------------------------------------------------------
    try:
        context.view_layer.update()
    except Exception:
        pass

    for node in walk_game_objects(root_node):
        comp = (node.get('components') or {}).get(
            'BW::LookAtConstraintComponent'
        )
        if not isinstance(comp, dict):
            continue

        target_uid = comp.get('target')
        target_obj = blender_go.get(target_uid)
        report.append(
            'LOOKAT INPUT: owner=%s ownerBinding=%s target=%s '
            'targetObject=%s targetPath=%s' % (
                node.get('name') or node.get('uuid'),
                target_bindings.get(node.get('uuid'), {}).get('kind'),
                idx.get(target_uid, {}).get('name', target_uid),
                target_obj.name if target_obj is not None else 'NONE',
                paths.get(target_uid, ''),
            )
        )

    lookat_count = apply_look_at_constraints(
        root_node,
        idx,
        target_bindings,
        blender_go,
        report,
    )
    report.append('LOOKAT TOTAL: %d' % lookat_count)

    # ------------------------------------------------------------------
    # 5) Sequence parameters become Blender Actions/F-Curves.
    # They are NOT extra scene GameObjects.
    # ------------------------------------------------------------------
    fps = (
        float(context.scene.render.fps) /
        float(context.scene.render.fps_base or 1.0)
    )

    for owner, sequence in sequence_owners(root_node):
        import_sequence(
            prefab_name,
            iid,
            owner,
            sequence,
            idx,
            target_bindings,
            fps,
            report,
        )

    build_proxies(root_obj, data)

    # Activate serialized initial layer.
    for owner, sequence in sequence_owners(root_node):
        layers = sequence.get('layers', []) or []
        if not layers:
            continue

        raw = int(sequence.get('activeLayer', 1) or 1)
        layer_index = min(max(raw - 1, 0), len(layers) - 1)

        activate_state(
            root_obj,
            owner.get('uuid', ''),
            layer_name(layers[layer_index], layer_index),
            select_armature=False,
        )
        break

    # Action activation may update the model hierarchy. Re-evaluate LookAt with
    # the same already-created support/helper targets.
    try:
        context.view_layer.update()
    except Exception:
        pass

    apply_look_at_constraints(
        root_node,
        idx,
        target_bindings,
        blender_go,
        report,
    )

    # Live resolver validation used by the N-panel.
    for uid, node in idx.items():
        comp = (node.get('components') or {}).get(
            'BW::LookAtConstraintComponent'
        )
        if not isinstance(comp, dict):
            continue

        con = ensure_look_at(root_obj, uid)
        report.append(
            'LOOKAT LIVE CHECK: %s -> %s' % (
                node.get('name') or uid,
                'OK' if con is not None else 'UNRESOLVED'
            )
        )

    reg = capture_live_registry(root_obj, data)
    report.append(
        'LIVE REGISTRY: objects=%d models=%d actions=%d lookats=%d' % (
            len(reg.get('objects', [])),
            len(reg.get('models', {})),
            len(reg.get('actions', [])),
            len(reg.get('lookats', [])),
        )
    )

    _write_report(prefab_name, report)

    root_obj.select_set(True)
    context.view_layer.objects.active = root_obj

    warning = None
    if data.get('version') != CURRENT_KNOWN_VERSION:
        warning = (
            'Prefab version %s imported best-effort; verified schema is %s.' %
            (data.get('version'), CURRENT_KNOWN_VERSION)
        )

    # Root Custom Properties now describe only the serialized GameObject.
    # Runtime/editor state lives on the Collection resource/PropertyGroup.
    clean_legacy_root_properties(root_obj)
    mirror_game_object(root_obj, root_node)

    # Sound3DComponent Event names are automatically resolved against WoT's
    # audioww banks. This only records an offline Blender sound project; it
    # does not modify the serialized prefab or the game install.
    try:
        from ..sound_io.prefab_bridge import auto_import_prefab_events
        imported = auto_import_prefab_events(root_obj, context)
        report.append('WWISE AUTO IMPORT: %d Event(s)' % imported)
    except Exception as exc:
        report.append('WWISE AUTO IMPORT WARNING: %s' % exc)

    return root_obj, warning

# ---------------------------------------------------------------------------
# Live editor: materialize a newly-spatial serialized GameObject on demand
# ---------------------------------------------------------------------------

def ensure_scene_game_object(root_obj, node_uuid):
    """Ensure one serialized non-NodeLeader GameObject exists in Blender.

    The editor can add Sound/VFX objects or add cgf::TransformComponent to a
    previously data-only GameObject after import. Those edits must immediately
    create the corresponding scene Empty instead of waiting for a re-import.
    """
    from .raw_storage import load_raw_prefab

    data = load_raw_prefab(root_obj)
    root_node = data['objects']
    idx = index_game_objects(root_node)
    node = idx.get(node_uuid)
    if node is None:
        return None

    comps = node.get('components') or {}
    if isinstance(comps.get('BW::NodeLeaderComponent'), dict):
        # Its scene representation is a model PoseBone, never a duplicate Empty.
        return None

    iid = resource_instance_id(root_obj)
    resource_col = resource_from_object(root_obj)
    candidates = resource_objects(resource_col) if resource_col is not None else list(bpy.data.objects)
    for obj in candidates:
        try:
            if object_uuid(obj) == node_uuid:
                return obj
        except Exception:
            pass

    parent_map = _parents(root_node)
    paths = _paths(root_node)
    parent_obj = None
    parent = parent_map.get(node_uuid)
    while parent is not None:
        puid = parent.get('uuid')
        if puid == root_node.get('uuid'):
            parent_obj = root_obj
            break
        for obj in candidates:
            try:
                if object_uuid(obj) == puid:
                    parent_obj = obj
                    break
            except Exception:
                pass
        if parent_obj is not None:
            break
        parent = parent_map.get(puid)

    collection = resource_col or bpy.context.scene.collection

    obj = _create_scene_object(
        node, parent_obj, collection, iid, paths.get(node_uuid, '')
    )
    try:
        bpy.context.view_layer.update()
    except Exception:
        pass
    return obj
