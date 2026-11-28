# -*- coding: utf-8 -*-
"""Keep prefab working data synchronized with the live Blender scene.

The imported prefab JSON is schema/round-trip metadata.  Blender datablocks are
editor truth.  A datablock that was successfully created at import and is later
removed by the user is treated as DELETED, not merely MISSING.

A resource that never imported successfully is still MISSING and is preserved in
the working prefab so the user can repair it.
"""
import json
import bpy

from .constants import (
    PROP_MODEL_OWNER_UUID, PROP_DYNAMIC_MODEL,
    ACTION_MARKER, ACTION_INSTANCE_ID, ACTION_SEQUENCE_UUID, ACTION_LAYER,
    ACTION_TARGET_UUID,
)
from .raw_storage import load_raw_prefab, update_raw_prefab
from .resource import (
    instance_id, resource_from_object, resource_objects, object_uuid,
    live_registry as resource_live_registry, set_live_registry,
    sync_guard, set_sync_guard, all_roots, all_resources, idprop_to_json,
    mirror_game_object, is_serialized_prefab_object, is_prefab_runtime_member, root_object, nested_resource_for,
)
from .schema import (
    walk_game_objects, index_game_objects, sequence_owners, layer_name,
)
from .transforms import bl_matrix_to_transform_component
from .constraints import (
    DRIVER_TAG, DRIVER_OWNER_UUID, find_look_at_driver, find_look_at_constraint,
)


def _iid(root):
    return instance_id(root)


def _objects(root):
    col = resource_from_object(root)
    if col is not None:
        try:
            return resource_objects(col)
        except Exception:
            pass
    iid = _iid(root)
    try:
        return [o for o in bpy.data.objects if o.get('wot_prefab_instance_id') == iid]
    except Exception:
        return []


def _object(root, uid):
    return next((o for o in _objects(root) if object_uuid(o) == uid), None)


def _armature(root, model_uuid):
    return next((
        o for o in _objects(root)
        if o.type == 'ARMATURE' and o.get(PROP_MODEL_OWNER_UUID) == model_uuid
    ), None)


def _action_key(seq_uuid, lname, target_uuid):
    return '%s|%s|%s' % (seq_uuid, lname, target_uuid)


def _action_exists(root, seq_uuid, lname, target_uuid):
    iid = _iid(root)
    try:
        for a in bpy.data.actions:
            if (a.get(ACTION_MARKER) and a.get(ACTION_INSTANCE_ID) == iid and
                    a.get(ACTION_SEQUENCE_UUID) == seq_uuid and
                    a.get(ACTION_LAYER) == lname and
                    a.get(ACTION_TARGET_UUID) == target_uuid):
                return True
    except Exception:
        pass
    return False


def _parent_map(root_node):
    out = {}
    def rec(n, p=None):
        out[n.get('uuid')] = p
        for c in n.get('children', []) or []:
            rec(c, n)
    rec(root_node)
    return out


def _nearest_dynamic(node, parents):
    p = parents.get(node.get('uuid'))
    while p is not None:
        if isinstance((p.get('components') or {}).get('BW::DynamicModel'), dict):
            return p
        p = parents.get(p.get('uuid'))
    return None


def _lookat_live(root, data, node):
    uid = node.get('uuid') or ''
    comps = node.get('components') or {}
    if not isinstance(comps.get('BW::LookAtConstraintComponent'), dict):
        return False
    nl = comps.get('BW::NodeLeaderComponent')
    if isinstance(nl, dict):
        parents = _parent_map(data['objects'])
        dyn = _nearest_dynamic(node, parents)
        if dyn is None:
            return False
        arm = _armature(root, dyn.get('uuid'))
        if arm is None:
            return False
        pbone = arm.pose.bones.get(nl.get('nodeName') or '')
        if pbone is None:
            return False
        return find_look_at_constraint(pbone, uid) is not None
    obj = _object(root, uid)
    return obj is not None and find_look_at_constraint(obj, uid) is not None


def capture_live_registry(root, data=None):
    """Capture which Blender representations successfully existed after import."""
    if data is None:
        data = load_raw_prefab(root)
    objs = _objects(root)
    represented = sorted(set(
        str(object_uuid(o))
        for o in objs if object_uuid(o)
    ))

    models = {}
    for n in walk_game_objects(data['objects']):
        if not isinstance((n.get('components') or {}).get('BW::DynamicModel'), dict):
            continue
        uid = n.get('uuid') or ''
        anchor = next((o for o in objs if object_uuid(o) == uid), None)
        arm = _armature(root, uid)
        members = [o for o in objs if o.get(PROP_MODEL_OWNER_UUID) == uid]
        models[uid] = {
            'anchor': bool(anchor),
            'armature': bool(arm),
            'members': len(members),
            'model_path': str(((n.get('components') or {}).get('BW::DynamicModel') or {}).get('modelName') or ''),
        }

    bones = []
    parents = _parent_map(data['objects'])
    for n in walk_game_objects(data['objects']):
        nl = (n.get('components') or {}).get('BW::NodeLeaderComponent')
        if not isinstance(nl, dict):
            continue
        dyn = _nearest_dynamic(n, parents)
        if dyn is None:
            continue
        arm = _armature(root, dyn.get('uuid'))
        bone_name = nl.get('nodeName') or ''
        if arm is not None and arm.pose.bones.get(bone_name) is not None:
            bones.append('%s|%s|%s' % (n.get('uuid') or '', dyn.get('uuid') or '', bone_name))

    actions = []
    iid = _iid(root)
    try:
        for a in bpy.data.actions:
            if a.get(ACTION_MARKER) and a.get(ACTION_INSTANCE_ID) == iid:
                actions.append(_action_key(
                    a.get(ACTION_SEQUENCE_UUID, ''),
                    a.get(ACTION_LAYER, ''),
                    a.get(ACTION_TARGET_UUID, ''),
                ))
    except Exception:
        pass

    lookats = []
    for n in walk_game_objects(data['objects']):
        if isinstance((n.get('components') or {}).get('BW::LookAtConstraintComponent'), dict):
            if _lookat_live(root, data, n):
                lookats.append(n.get('uuid') or '')

    reg = {
        'objects': represented,
        'models': models,
        'bones': sorted(set(bones)),
        'actions': sorted(set(actions)),
        'lookats': sorted(set(lookats)),
    }
    set_live_registry(root, reg)
    return reg


def registry(root):
    return resource_live_registry(root)



def _animated_transform_targets(data):
    out = set()
    for owner, seq in sequence_owners(data['objects']):
        for layer in seq.get('layers', []) or []:
            for tr in layer.get('tracks', []) or []:
                if any(
                    p.get('component') == 'cgf::TransformComponent'
                    for p in (tr.get('parameters') or [])
                ):
                    out.add(tr.get('object') or '')
    return out


def _sync_live_scene_values(root, data):
    """Mirror safe Blender scene edits back into working prefab data.

    Object names are always safe to mirror. Static cgf::TransformComponent
    values are mirrored only when that serialized GO is not driven by a
    Sequence Transform track, preventing current-frame animation evaluation from
    overwriting the base transform.
    """
    idx = index_game_objects(data['objects'])
    animated = _animated_transform_targets(data)
    changed = False

    for obj in _objects(root):
        uid = object_uuid(obj)
        node = idx.get(uid)
        if node is None:
            continue

        # Blender Object.name is the editor-facing serialized GameObject name.
        if node.get('name') != obj.name:
            node['name'] = obj.name
            changed = True

        # Public Custom Properties are also a live representation of the
        # serialized GameObject. This lets advanced users edit component data
        # without using the N-panel; the N-panel will reflect the result on its
        # next draw because working prefab data is updated here.
        try:
            if 'components' in obj:
                live_components = idprop_to_json(obj.get('components'))
                if isinstance(live_components, dict) and live_components != (node.get('components') or {}):
                    node['components'] = live_components
                    changed = True
        except Exception:
            pass
        try:
            if 'flags' in obj:
                live_flags = idprop_to_json(obj.get('flags'))
                if isinstance(live_flags, list) and live_flags != (node.get('flags', []) or []):
                    node['flags'] = live_flags
                    changed = True
        except Exception:
            pass

        # GameObject-level prefab composition is not a component. Keep the
        # serialized external resource path live on the reference anchor. The
        # UUID-keyed overrides map is generated from the editable nested resource
        # during export, so it is never flattened into this parent scene graph.
        try:
            if 'prefab' in obj:
                live_prefab = str(obj.get('prefab') or '')
                if live_prefab and live_prefab != str(node.get('prefab') or ''):
                    node['prefab'] = live_prefab
                    changed = True
        except Exception:
            pass
        comps = node.get('components') or {}
        if uid in animated or 'cgf::TransformComponent' not in comps:
            continue
        try:
            live_tr = bl_matrix_to_transform_component(obj.matrix_basis)
            old_tr = comps.get('cgf::TransformComponent')
            if not isinstance(old_tr, dict):
                old_tr = {}
                comps['cgf::TransformComponent'] = old_tr

            # Sparse CGF serialization:
            # - untouched identity TransformComponent stays {}
            # - existing source fields stay omitted when they were omitted
            # - only a channel that differs from the value represented by the
            #   current working component is added/updated.
            defaults = {
                'position': {'x': 0.0, 'y': 0.0, 'z': 0.0},
                'rotation': {'x': 0.0, 'y': 0.0, 'z': 0.0},
                'scale': {'x': 1.0, 'y': 1.0, 'z': 1.0},
            }

            def channel_value(container, group, axis):
                grp = container.get(group)
                if isinstance(grp, dict) and axis in grp:
                    try:
                        return float(grp[axis])
                    except Exception:
                        pass
                return defaults[group][axis]

            local_changed = False
            for group in ('position', 'rotation', 'scale'):
                for axis in ('x', 'y', 'z'):
                    live_value = float(live_tr[group][axis])
                    old_value = channel_value(old_tr, group, axis)
                    eps = 1.0e-6 if group == 'rotation' else 1.0e-7
                    if abs(live_value - old_value) <= eps:
                        continue

                    grp = old_tr.get(group)
                    if not isinstance(grp, dict):
                        grp = {}
                        old_tr[group] = grp
                    grp[axis] = live_value
                    local_changed = True

            if local_changed:
                changed = True
        except Exception:
            pass

    # BW::DynamicModel.modelName is edited from two Blender-facing places:
    # the serialized anchor's components map and the imported Armature convenience
    # property. Keep them bidirectionally synchronized without letting a stale
    # alias overwrite a just-edited nested component value.
    reg = registry(root)
    active_obj = getattr(bpy.context, 'active_object', None)
    for node in walk_game_objects(data['objects']):
        dyn = (node.get('components') or {}).get('BW::DynamicModel')
        if not isinstance(dyn, dict):
            continue
        uid = node.get('uuid') or ''
        anchor = _object(root, uid)
        arm = _armature(root, uid)
        current = str(dyn.get('modelName') or '')
        last = str(((reg.get('models') or {}).get(uid) or {}).get('model_path', current) or '')
        anchor_alias = str(anchor.get(PROP_DYNAMIC_MODEL, current) or '') if anchor is not None else current
        arm_alias = str(arm.get(PROP_DYNAMIC_MODEL, current) or '') if arm is not None else current

        chosen = current
        # If the currently edited Armature alias changed while serialized data
        # stayed at the registry baseline, treat the Armature as the user's edit.
        if arm is not None and active_obj == arm and arm_alias != last and current == last:
            chosen = arm_alias
        # Nested components on the serialized anchor are export-facing truth.
        elif current != last:
            chosen = current
        elif anchor_alias != last:
            chosen = anchor_alias
        elif arm_alias != last:
            chosen = arm_alias

        if chosen != current:
            dyn['modelName'] = chosen
            current = chosen
            changed = True
        if anchor is not None:
            try:
                if str(anchor.get(PROP_DYNAMIC_MODEL, '') or '') != current:
                    anchor[PROP_DYNAMIC_MODEL] = current
                mirror_game_object(anchor, node)
            except Exception:
                pass
        if arm is not None:
            try:
                if str(arm.get(PROP_DYNAMIC_MODEL, '') or '') != current:
                    arm[PROP_DYNAMIC_MODEL] = current
            except Exception:
                pass

    return changed


def _remove_node_by_uuid(root_node, uid):
    children = root_node.get('children', []) or []
    for i, child in enumerate(list(children)):
        if child.get('uuid') == uid:
            removed = children.pop(i)
            root_node['children'] = children
            return removed
        removed = _remove_node_by_uuid(child, uid)
        if removed is not None:
            return removed
    return None


def _remove_track_refs(data, removed_uuids):
    for owner, seq in sequence_owners(data['objects']):
        for layer in seq.get('layers', []) or []:
            layer['tracks'] = [
                tr for tr in (layer.get('tracks', []) or [])
                if tr.get('object') not in removed_uuids
            ]


def _descendant_uuids(node):
    return set(n.get('uuid') for n in walk_game_objects(node))


def _prune_deleted_object(data, uid):
    node = index_game_objects(data['objects']).get(uid)
    if node is None or node is data['objects']:
        return set()
    removed = _remove_node_by_uuid(data['objects'], uid)
    if removed is None:
        return set()
    uids = _descendant_uuids(removed)
    _remove_track_refs(data, uids)

    # Remove LookAt components that point to a deleted helper/target.
    for n in walk_game_objects(data['objects']):
        comps = n.get('components') or {}
        c = comps.get('BW::LookAtConstraintComponent')
        if isinstance(c, dict) and (c.get('target') in uids or c.get('upRefObject') in uids):
            comps.pop('BW::LookAtConstraintComponent', None)
    return uids


def _prune_deleted_action(data, key):
    try:
        seq_uuid, lname, target_uuid = key.split('|', 2)
    except Exception:
        return False
    idx = index_game_objects(data['objects'])
    parents = _parent_map(data['objects'])
    changed = False
    for owner, seq in sequence_owners(data['objects']):
        if owner.get('uuid') != seq_uuid:
            continue
        for i, layer in enumerate(seq.get('layers', []) or []):
            if layer_name(layer, i) != lname:
                continue
            kept = []
            for tr in layer.get('tracks', []) or []:
                uid = tr.get('object')
                node = idx.get(uid) or {}
                comps = node.get('components') or {}
                nl = comps.get('BW::NodeLeaderComponent')
                track_target = uid
                if isinstance(nl, dict):
                    dyn = _nearest_dynamic(node, parents)
                    if dyn is not None:
                        track_target = dyn.get('uuid') or uid
                is_transform = any(
                    p.get('component') == 'cgf::TransformComponent'
                    for p in (tr.get('parameters') or [])
                ) or isinstance(nl, dict)
                if is_transform and track_target == target_uuid:
                    changed = True
                    continue
                kept.append(tr)
            layer['tracks'] = kept
    return changed


def _prune_deleted_lookat(data, uid):
    node = index_game_objects(data['objects']).get(uid)
    if node is None:
        return False
    comps = node.get('components') or {}
    if 'BW::LookAtConstraintComponent' not in comps:
        return False
    comps.pop('BW::LookAtConstraintComponent', None)
    return True


def detect_deleted(root, data=None):
    """Return registered Blender data that existed at import but is now gone."""
    if data is None:
        data = load_raw_prefab(root)
    reg = registry(root)
    if not reg:
        return {'objects': [], 'models': [], 'bones': [], 'actions': [], 'lookats': []}

    live_obj_uuids = set(
        str(object_uuid(o))
        for o in _objects(root) if object_uuid(o)
    )
    deleted_objects = [
        uid for uid in (reg.get('objects') or [])
        if uid and uid not in live_obj_uuids and uid != data['objects'].get('uuid')
    ]

    # A missing Armature while its serialized model anchor still exists is a
    # BROKEN/MISSING model, not a user deletion of the prefab element.  This is
    # intentionally kept in the panel for repair.  Deleting the serialized
    # model anchor itself is handled by deleted_objects above and removes the GO.
    deleted_models = []

    deleted_bones = []
    for key in reg.get('bones') or []:
        try:
            node_uid, model_uid, bone_name = key.split('|', 2)
        except Exception:
            continue
        arm = _armature(root, model_uid)
        # If the whole Armature is missing this remains a MISSING model.  Only
        # a bone removed from an otherwise live Armature is treated as DELETED.
        if arm is not None and arm.pose.bones.get(bone_name) is None:
            deleted_bones.append(node_uid)

    deleted_actions = []
    for key in reg.get('actions') or []:
        try:
            seq_uuid, lname, target_uuid = key.split('|', 2)
        except Exception:
            continue
        if not _action_exists(root, seq_uuid, lname, target_uuid):
            deleted_actions.append(key)

    idx = index_game_objects(data['objects'])
    deleted_lookats = []
    for uid in reg.get('lookats') or []:
        node = idx.get(uid)
        if node is not None and not _lookat_live(root, data, node):
            deleted_lookats.append(uid)

    return {
        'objects': deleted_objects,
        'models': deleted_models,
        'bones': deleted_bones,
        'actions': deleted_actions,
        'lookats': deleted_lookats,
    }


def _cleanup_live_lookat(root, node_uuid):
    try:
        from .live_edit import resolve_node_binding
        live = resolve_node_binding(root, node_uuid)
        owner = None
        if live:
            owner = live.get('bone') if live.get('kind') == 'BONE' else live.get('object')
        from .constraints import remove_live_look_at
        remove_live_look_at(owner, node_uuid)
    except Exception:
        pass


def _lookat_owners_referencing(data, target_uids):
    out = []
    target_uids = set(target_uids or ())
    for n in walk_game_objects(data['objects']):
        c = (n.get('components') or {}).get('BW::LookAtConstraintComponent')
        if isinstance(c, dict) and (c.get('target') in target_uids or c.get('upRefObject') in target_uids):
            out.append(n.get('uuid') or '')
    return out


def _remove_nested_resource_tree(col):
    """Delete one materialized nested prefab resource and its private runtime data."""
    if col is None:
        return
    try:
        for child in list(col.children):
            if is_resource_collection(child):
                _remove_nested_resource_tree(child)
    except Exception:
        pass

    try:
        iid = instance_id(col)
        for action in list(bpy.data.actions):
            try:
                if action.get(ACTION_INSTANCE_ID) == iid:
                    bpy.data.actions.remove(action)
            except Exception:
                pass
    except Exception:
        pass

    try:
        text_name = col.wot_prefab_resource.raw_text
        if text_name:
            text = bpy.data.texts.get(text_name)
            if text is not None:
                bpy.data.texts.remove(text)
    except Exception:
        pass

    try:
        for obj in list(col.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
    except Exception:
        pass
    try:
        bpy.data.collections.remove(col)
    except Exception:
        pass


def reconcile_deleted(root):
    """Apply explicit Blender deletions to working prefab data.

    Missing resources that never imported are not in the registry and therefore
    remain as MISSING.  Successfully imported data that the user deletes is
    removed from the working prefab and disappears from the N-panel.
    """
    if root is None or sync_guard(root):
        return False
    reg = registry(root)
    if not reg:
        return False

    try:
        set_sync_guard(root, True)
        data = load_raw_prefab(root)
        changed = _sync_live_scene_values(root, data)
        deleted = detect_deleted(root, data)
        removed_uuids = set()

        for uid in deleted['objects']:
            node_before = index_game_objects(data['objects']).get(uid)
            subtree = _descendant_uuids(node_before) if node_before is not None else {uid}
            # If this serialized GO is a prefab-reference anchor, remove only
            # its materialized child resource. The parent JSON deletion remains
            # the authoritative serialized operation below.
            try:
                nested = nested_resource_for(resource_from_object(root), uid)
                if nested is not None:
                    _remove_nested_resource_tree(nested)
            except Exception:
                pass
            for owner_uid in _lookat_owners_referencing(data, subtree):
                _cleanup_live_lookat(root, owner_uid)
            removed = _prune_deleted_object(data, uid)
            if removed:
                removed_uuids |= removed
                changed = True

        for uid in deleted.get('bones', []):
            _cleanup_live_lookat(root, uid)
            removed = _prune_deleted_object(data, uid)
            if removed:
                removed_uuids |= removed
                changed = True

        for key in deleted['actions']:
            if _prune_deleted_action(data, key):
                changed = True

        for uid in deleted['lookats']:
            _cleanup_live_lookat(root, uid)
            if _prune_deleted_lookat(data, uid):
                changed = True

        if changed:
            update_raw_prefab(root, data)
            # Rebuild registry from the new authoritative state so an intentional
            # deletion is not reported again on every depsgraph tick.
            capture_live_registry(root, data)
            try:
                from .proxies import build_proxies
                build_proxies(root, data)
            except Exception:
                pass
        return changed
    finally:
        try:
            set_sync_guard(root, False)
        except Exception:
            pass




_guard_messages = []
_guard_popup_pending = False


def _queue_guard_message(message):
    global _guard_popup_pending
    if not message:
        return
    if message not in _guard_messages:
        _guard_messages.append(message)
    print('[WoT Prefab Guard]', message)
    if _guard_popup_pending:
        return
    _guard_popup_pending = True
    try:
        bpy.app.timers.register(_show_guard_messages, first_interval=0.05)
    except Exception:
        _guard_popup_pending = False


def _show_guard_messages():
    global _guard_popup_pending
    _guard_popup_pending = False
    if not _guard_messages:
        return None
    messages = list(_guard_messages)
    del _guard_messages[:]
    try:
        def draw(self, context):
            for msg in messages[:6]:
                self.layout.label(text=msg)
        bpy.context.window_manager.popup_menu(draw, title='WoT Prefab', icon='ERROR')
    except Exception:
        pass
    return None


def _resource_root_for_uuid(uid, exclude=None):
    if not uid:
        return None
    for root in all_roots():
        col = resource_from_object(root)
        if col is None or col == exclude:
            continue
        try:
            if uid in index_game_objects(load_raw_prefab(root)['objects']):
                return root
        except Exception:
            pass
    return None


def _strip_external_refs(data, removed_ids):
    removed_ids = set(removed_ids or ())
    _remove_track_refs(data, removed_ids)
    for node in walk_game_objects(data['objects']):
        comps = node.get('components') or {}
        look = comps.get('BW::LookAtConstraintComponent')
        if isinstance(look, dict) and (
            look.get('target') in removed_ids or look.get('upRefObject') in removed_ids
        ):
            comps.pop('BW::LookAtConstraintComponent', None)


def _transfer_prefab_object_to_resource(obj, target_root, target_col, uid):
    """Adopt a serialized child GO dragged from another prefab Collection.

    Collection drag/drop has no explicit serialized parent target, so cross-
    resource adoption places the moved subtree under the destination prefab root.
    Users can then reparent it with the WoT Prefab Shift+A command.
    """
    source_root = _resource_root_for_uuid(uid, exclude=target_col)
    if source_root is None:
        return False
    source_data = load_raw_prefab(source_root)
    target_data = load_raw_prefab(target_root)
    if uid == source_data['objects'].get('uuid'):
        return False
    if uid in index_game_objects(target_data['objects']):
        _queue_guard_message('UUID collision while moving prefab GameObject; transfer rejected: %s' % uid)
        return False

    from .gameobject import detach_subtree
    subtree = index_game_objects(source_data['objects']).get(uid)
    if subtree is None:
        return False
    moved_ids = {n.get('uuid') for n in walk_game_objects(subtree) if n.get('uuid')}
    removed = detach_subtree(source_data, uid)
    if removed is None:
        return False
    _strip_external_refs(source_data, moved_ids)
    target_data['objects'].setdefault('children', []).append(removed)
    update_raw_prefab(source_root, source_data)
    update_raw_prefab(target_root, target_data)

    source_col = resource_from_object(source_root)
    target_iid = instance_id(target_root)
    # Move every live Blender member that belongs to the serialized subtree.
    for live in list(bpy.data.objects):
        live_uid = object_uuid(live)
        try:
            model_uid = str(live.get(PROP_MODEL_OWNER_UUID) or '')
        except Exception:
            model_uid = ''
        if live_uid not in moved_ids and model_uid not in moved_ids:
            continue
        try:
            if target_col not in live.users_collection:
                target_col.objects.link(live)
        except Exception:
            pass
        if source_col is not None:
            try:
                if source_col in live.users_collection:
                    source_col.objects.unlink(live)
            except Exception:
                pass
        try:
            if 'wot_prefab_instance_id' in live:
                live['wot_prefab_instance_id'] = target_iid
        except Exception:
            pass

    # The top serialized object becomes a root child in the destination.
    try:
        obj.parent = target_root
    except Exception:
        pass
    try:
        from .proxies import build_proxies
        build_proxies(source_root, source_data)
        build_proxies(target_root, target_data)
    except Exception:
        pass
    capture_live_registry(source_root, source_data)
    capture_live_registry(target_root, target_data)
    _queue_guard_message('Moved prefab GameObject "%s" into %s' % (obj.name, target_col.name))
    return True



def _is_valid_embedded_effect_member(obj, target_col, target_idx):
    """Allow editor-only EFF/VFX descendants imported from BW::Particle.

    They live in the prefab Collection for transform/editing purposes but are
    not serialized prefab GameObjects themselves. The serialized owner remains
    the BW::Particle GameObject.
    """
    cur = obj
    embedded_root = None
    while cur is not None:
        try:
            if bool(cur.get('wot_prefab_embedded_effect', False)):
                embedded_root = cur
                break
        except Exception:
            pass
        cur = getattr(cur, 'parent', None)
    if embedded_root is None:
        return False
    try:
        owner_uid = str(embedded_root.get('wot_prefab_owner_uuid', '') or '')
    except Exception:
        owner_uid = ''
    if not owner_uid or owner_uid not in target_idx:
        return False
    owner = getattr(embedded_root, 'parent', None)
    if owner is None or object_uuid(owner) != owner_uid:
        return False
    try:
        if target_col not in embedded_root.users_collection:
            return False
    except Exception:
        return False
    return True


def _is_valid_nested_prefab_parenting(obj, parent, target_col):
    """Allow a nested prefab resource root below its serialized ref anchor."""
    own_col = resource_from_object(obj)
    if own_col is None or own_col == target_col:
        return False
    try:
        meta = own_col.wot_prefab_resource
        if not meta.is_nested_instance:
            return False
        if root_object(own_col) != obj:
            return False
        if str(meta.parent_instance_id or '') != str(instance_id(target_col) or ''):
            return False
        if str(meta.reference_owner_uuid or '') != str(object_uuid(parent) or ''):
            return False
        return True
    except Exception:
        return False


def _guard_resource_collections():
    """Reject arbitrary Blender objects inside prefab resource Collections.

    Valid serialized prefab objects and imported DynamicModel runtime members are
    accepted. A serialized child dragged from another prefab is adopted into the
    destination resource root. Ordinary Blender data is unlinked from the prefab
    Collection and kept in the normal Scene Collection.
    """
    for target_root in all_roots():
        target_col = resource_from_object(target_root)
        if target_col is None:
            continue
        try:
            target_data = load_raw_prefab(target_root)
            target_idx = index_game_objects(target_data['objects'])
        except Exception:
            continue

        for obj in list(target_col.objects):
            uid = object_uuid(obj)
            try:
                model_uid = str(obj.get(PROP_MODEL_OWNER_UUID) or '')
            except Exception:
                model_uid = ''
            if uid in target_idx or model_uid in target_idx:
                continue

            # BW::Particle EFF/VFX trees are editor-only live descendants. They
            # belong to this resource Collection but must never be treated as
            # serialized GameObjects or removed by the prefab guard.
            if _is_valid_embedded_effect_member(obj, target_col, target_idx):
                continue

            # A serialized GameObject from another prefab may be transferred.
            if uid and is_serialized_prefab_object(obj):
                if _transfer_prefab_object_to_resource(obj, target_root, target_col, uid):
                    continue

            # Imported runtime members without a valid owner are also foreign.
            try:
                target_col.objects.unlink(obj)
            except Exception:
                continue
            try:
                if not obj.users_collection:
                    bpy.context.scene.collection.objects.link(obj)
            except Exception:
                pass
            _queue_guard_message(
                'Blender object "%s" is not a serialized prefab GameObject; it was removed from %s. Use Shift+A > WoT Prefab.' %
                (obj.name, target_col.name)
            )

    # Parenting alone can make an ordinary object appear inside the prefab
    # hierarchy even when Blender linked it to another Collection. Reject that
    # too; serialized ``children[]`` is the only legal prefab hierarchy source.
    for obj in list(bpy.data.objects):
        parent = getattr(obj, 'parent', None)
        if parent is None:
            continue
        target_col = resource_from_object(parent)
        if target_col is None:
            continue
        target_root = None
        for r in all_roots():
            if resource_from_object(r) == target_col:
                target_root = r
                break
        if target_root is None:
            continue
        own_col = resource_from_object(obj)
        if own_col == target_col:
            continue
        if _is_valid_nested_prefab_parenting(obj, parent, target_col):
            continue
        uid = object_uuid(obj)
        if uid and is_serialized_prefab_object(obj):
            # Link it temporarily so the same cross-resource adoption routine
            # can move serialized data and all runtime members together.
            try:
                if target_col not in obj.users_collection:
                    target_col.objects.link(obj)
            except Exception:
                pass
            if _transfer_prefab_object_to_resource(obj, target_root, target_col, uid):
                continue
        # Ordinary Blender hierarchy is not serialized prefab hierarchy.
        try:
            obj.parent = None
        except Exception:
            pass
        _queue_guard_message(
            'Blender object "%s" cannot be parented into prefab %s. Use Shift+A > WoT Prefab.' %
            (obj.name, target_col.name)
        )

_registered = False
_sync_timer_pending = False


def _run_scheduled_sync():
    global _sync_timer_pending
    _sync_timer_pending = False
    try:
        _guard_resource_collections()
        roots = [o for o in all_roots() if registry(o)]
        changed = False
        for root in roots:
            try:
                changed = reconcile_deleted(root) or changed
            except Exception:
                pass
        if changed:
            try:
                for area in bpy.context.screen.areas if bpy.context.screen else []:
                    area.tag_redraw()
            except Exception:
                pass
    except Exception:
        pass
    return None


def schedule_sync():
    global _sync_timer_pending
    if _sync_timer_pending:
        return
    _sync_timer_pending = True
    try:
        bpy.app.timers.register(_run_scheduled_sync, first_interval=0.03)
    except Exception:
        _sync_timer_pending = False


def _depsgraph_sync(scene, depsgraph):
    # Deletions/constraint changes are observed after Blender finishes the
    # current depsgraph update, never while the graph is being evaluated.
    schedule_sync()


def register():
    global _registered
    if _registered:
        return
    if _depsgraph_sync not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_depsgraph_sync)
    _registered = True


def unregister():
    global _registered, _sync_timer_pending
    try:
        if _depsgraph_sync in bpy.app.handlers.depsgraph_update_post:
            bpy.app.handlers.depsgraph_update_post.remove(_depsgraph_sync)
    except Exception:
        pass
    _registered = False
    _sync_timer_pending = False
