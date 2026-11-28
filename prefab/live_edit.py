# -*- coding: utf-8 -*-
"""Resolve prefab metadata to LIVE Blender scene data.

Design rule from v0.7 onward:
    Blender scene datablocks are the live/editor truth.
    Raw prefab JSON is source metadata + round-trip schema, not a second scene.

The N-panel queries this module every draw, therefore deleting/renaming Blender
objects, Armatures, Actions or Constraints is immediately reflected without a
manual refresh button.
"""
import bpy

from .constants import (
    PROP_INSTANCE_ID, PROP_MODEL_OWNER_UUID, PROP_SERIALIZED_UUID,
    PROP_DYNAMIC_MODEL,
    ACTION_MARKER, ACTION_INSTANCE_ID, ACTION_SEQUENCE_UUID, ACTION_LAYER,
    ACTION_TARGET_UUID,
)
from .raw_storage import load_raw_prefab
from .resource import (
    resource_from_object, resource_objects,
    instance_id as resource_instance_id,
    object_uuid,
)
from .schema import index_game_objects, layer_contents, walk_game_objects
from .constraints import find_look_at_constraint, find_lookat_driver, apply_one_look_at


def _parent_map(root):
    out = {}
    def rec(n, p=None):
        out[n.get('uuid')] = p
        for c in n.get('children', []) or []:
            rec(c, n)
    rec(root)
    return out


def _nearest_dynamic(node, parents):
    p = parents.get(node.get('uuid'))
    while p is not None:
        if isinstance((p.get('components') or {}).get('BW::DynamicModel'), dict):
            return p
        p = parents.get(p.get('uuid'))
    return None


def _instance_objects(root):
    """Return the live Blender objects owned by this prefab resource.

    Since v1.2 the prefab instance id lives on the resource Collection
    PropertyGroup, not on serialized GameObject Empties.  The Collection itself
    is therefore the canonical object-membership boundary.
    """
    col = resource_from_object(root)
    if col is not None:
        try:
            return resource_objects(col)
        except Exception:
            pass

    # Compatibility with pre-v1.2 .blend scenes.
    iid = resource_instance_id(root)
    if iid:
        try:
            return [
                o for o in bpy.data.objects
                if o.get(PROP_INSTANCE_ID) == iid
            ]
        except Exception:
            pass
    return []


def _armature(root, model_uuid):
    objs = _instance_objects(root)

    # Preferred binding: model importer marks all live resource members.
    for o in objs:
        try:
            if (
                o.type == 'ARMATURE'
                and str(o.get(PROP_MODEL_OWNER_UUID) or '') == str(model_uuid)
            ):
                return o
        except Exception:
            pass

    # Robust fallback: the serialized DynamicModel GameObject is an Empty
    # anchor and the imported Armature is parented somewhere below that anchor.
    # This also survives old/imported scenes whose runtime owner custom prop was
    # lost while the real Outliner hierarchy is still intact.
    anchor = None
    for o in objs:
        try:
            if object_uuid(o) == str(model_uuid):
                anchor = o
                break
        except Exception:
            pass

    if anchor is not None:
        descendants = []
        for o in objs:
            cur = getattr(o, 'parent', None)
            seen = set()
            while cur is not None and id(cur) not in seen:
                seen.add(id(cur))
                if cur == anchor:
                    descendants.append(o)
                    break
                cur = getattr(cur, 'parent', None)

        arms = [o for o in descendants if getattr(o, 'type', '') == 'ARMATURE']
        if arms:
            # Prefer the closest Armature below the DynamicModel anchor.
            def depth_from_anchor(obj):
                depth = 0
                cur = obj
                while cur is not None and cur != anchor:
                    cur = getattr(cur, 'parent', None)
                    depth += 1
                return depth
            arms.sort(key=depth_from_anchor)
            return arms[0]

    return None


def _object(root, uid):
    for o in _instance_objects(root):
        try:
            if object_uuid(o) == str(uid):
                return o
        except Exception:
            pass
    return None


def _action(root, seq_uuid, lname, target_uuid):
    # Action datablocks are not Collection members, so use the instance id from
    # the prefab resource Collection metadata.
    iid = resource_instance_id(root)
    try:
        for a in bpy.data.actions:
            if (
                a.get(ACTION_MARKER)
                and a.get(ACTION_INSTANCE_ID) == iid
                and a.get(ACTION_SEQUENCE_UUID) == seq_uuid
                and a.get(ACTION_LAYER) == lname
                and a.get(ACTION_TARGET_UUID) == target_uuid
            ):
                return a
    except Exception:
        pass
    return None


def _binding_for_node(root, node, parents):
    comps = node.get('components') or {}
    nl = comps.get('BW::NodeLeaderComponent')
    if isinstance(nl, dict):
        dyn = _nearest_dynamic(node, parents)
        if dyn is None:
            return None, None, None
        arm = _armature(root, dyn.get('uuid'))
        bone = nl.get('nodeName') or ''
        pbone = arm.pose.bones.get(bone) if arm is not None else None
        if pbone is None:
            return None, dyn, arm
        return {'kind': 'bone', 'armature': arm, 'bone': bone}, dyn, arm
    obj = _object(root, node.get('uuid'))
    if obj is None:
        return None, None, None
    return {'kind': 'object', 'object': obj}, None, None


def resolve_node_binding(root, node_uuid):
    """Resolve a serialized GameObject to its current Blender owner datablock."""
    data = load_raw_prefab(root)
    idx = index_game_objects(data['objects'])
    node = idx.get(node_uuid)
    if node is None:
        return None
    parents = _parent_map(data['objects'])
    binding, dyn, arm = _binding_for_node(root, node, parents)
    if binding is None:
        return None
    if binding.get('kind') == 'bone':
        pbone = arm.pose.bones.get(binding.get('bone') or '') if arm is not None else None
        return {
            'kind': 'BONE', 'node': node, 'armature': arm, 'bone': pbone,
            'model_uuid': dyn.get('uuid') if dyn else '',
        }
    return {
        'kind': 'OBJECT', 'node': node, 'object': binding.get('object'),
    }


def ensure_look_at(root, node_uuid):
    """Explicitly (re)build a CGF LookAt Blender preview.

    This is called during import and from an explicit editor action. Merely
    drawing the N-panel NEVER recreates a deleted constraint; deleting native
    Blender data must be visible to the editor instead of being silently undone.
    """
    try:
        data = load_raw_prefab(root)
        idx = index_game_objects(data['objects'])
        node = idx.get(node_uuid)
        if node is None:
            return None
        comp = (node.get('components') or {}).get('BW::LookAtConstraintComponent')
        if not isinstance(comp, dict):
            return None
        parents = _parent_map(data['objects'])
        binding, dyn, arm = _binding_for_node(root, node, parents)

        target_uid = comp.get('target')
        target_node = idx.get(target_uid)
        target_binding = None
        target_obj = None
        if target_node is not None:
            target_binding, _target_dyn, _target_arm = _binding_for_node(
                root, target_node, parents
            )
            if target_binding and target_binding.get('kind') == 'object':
                target_obj = target_binding.get('object')

        if binding is None or target_binding is None:
            return None
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass
        return apply_one_look_at(
            node_uuid,
            node,
            idx,
            {
                node_uuid: binding,
                target_uid: target_binding,
            },
            ({target_uid: target_obj} if target_obj is not None else {}),
            None
        )
    except Exception:
        return None


def resolve_animation(root, seq_uuid, lname, node_uuid):
    """Resolve one Sequence animation track to current Blender data."""
    data = load_raw_prefab(root)
    idx = index_game_objects(data['objects'])
    node = idx.get(node_uuid)
    if node is None:
        return None
    parents = _parent_map(data['objects'])
    comps = node.get('components') or {}
    nl = comps.get('BW::NodeLeaderComponent')

    if isinstance(nl, dict):
        dyn = _nearest_dynamic(node, parents)
        if dyn is None:
            return {
                'kind': 'BONE', 'node': node, 'armature': None, 'bone': None,
                'action': None, 'constraint': None, 'driver': None,
                'missing_reason': 'No DynamicModel ancestor in prefab metadata',
            }
        arm = _armature(root, dyn.get('uuid'))
        bone_name = nl.get('nodeName') or ''
        pbone = arm.pose.bones.get(bone_name) if arm is not None else None
        act = _action(root, seq_uuid, lname, dyn.get('uuid'))
        con = find_look_at_constraint(pbone, node_uuid) if pbone is not None else None
        drv = find_lookat_driver(pbone, node_uuid) if pbone is not None else None
        reason = ''
        if arm is None:
            reason = 'Imported DynamicModel armature was deleted/missing'
        elif pbone is None:
            reason = 'Target bone %s is missing from Armature' % bone_name
        elif act is None:
            reason = 'Blender Action for this state/model was deleted/missing'
        elif isinstance(comps.get('BW::LookAtConstraintComponent'), dict):
            if con is None:
                reason = 'Live Blender LookAt constraint is missing'
            elif getattr(con, 'target', None) is None:
                reason = 'LookAt target GameObject was deleted/missing'
        return {
            'kind': 'BONE', 'node': node, 'armature': arm, 'bone': pbone,
            'action': act, 'constraint': con, 'driver': (drv if drv is not None else pbone),
            'model_uuid': dyn.get('uuid'), 'missing_reason': reason,
        }

    obj = _object(root, node_uuid)
    act = _action(root, seq_uuid, lname, node_uuid)
    con = find_look_at_constraint(obj, node_uuid) if obj is not None else None
    reason = ''
    if obj is None:
        reason = 'Serialized prefab GameObject was deleted/missing from scene'
    elif act is None:
        reason = 'Blender Action for this state/object was deleted/missing'
    return {
        'kind': 'OBJECT', 'node': node, 'object': obj, 'action': act,
        'constraint': con, 'driver': obj, 'missing_reason': reason,
    }



def animation_time_range(root, live):
    """Return the current Blender key range (seconds) for this one track target."""
    if not live:
        return None
    action = live.get('action')
    if action is None:
        return None
    prefix = ''
    if live.get('kind') == 'BONE':
        bone = live.get('bone')
        if bone is None:
            return None
        escaped = bone.name.replace('\\', '\\\\').replace('"', '\\"')
        prefix = 'pose.bones["%s"]' % escaped
    frames = []
    try:
        for fc in action.fcurves:
            if prefix and not fc.data_path.startswith(prefix):
                continue
            for kp in fc.keyframe_points:
                frames.append(float(kp.co.x))
    except Exception:
        return None
    if not frames:
        return None
    sc = bpy.context.scene
    fps = float(sc.render.fps) / float(sc.render.fps_base or 1.0)
    if fps <= 1.0e-8:
        return None
    return (min(frames) / fps, max(frames) / fps)


def live_layer_contents(root, data, sequence_uuid, wanted_layer):
    """Raw Sequence catalog augmented with current Blender scene validity.

    We intentionally keep a missing serialized item visible as BROKEN rather
    than pretending it still exists. Future export uses the same live validity
    and will refuse/omit missing scene data instead of exporting ghosts.
    """
    contents = layer_contents(data, sequence_uuid, wanted_layer)
    for item in contents:
        item['live'] = True
        item['live_reason'] = ''
        if item['category'] == 'ANIMATION':
            try:
                live = resolve_animation(root, sequence_uuid, wanted_layer, item['object_uuid'])
            except Exception as exc:
                live = None
                item['live_reason'] = str(exc)
            if not live:
                item['live'] = False
                item['live_reason'] = item['live_reason'] or 'Target cannot be resolved in Blender scene'
            else:
                reason = live.get('missing_reason') or ''
                if reason:
                    item['live'] = False
                    item['live_reason'] = reason
                item['live_binding'] = live
                rng = animation_time_range(root, live)
                if rng is not None:
                    item['live_start'], item['live_end'] = rng
        elif item['category'] in {'MODEL'}:
            obj = _object(root, item['object_uuid'])
            if obj is None:
                item['live'] = False
                item['live_reason'] = 'Model/visibility target GameObject is missing from scene'
    return contents


def model_scene_status(root, data):
    """Return current scene status for every DynamicModel in the prefab.

    A DynamicModel is live when its serialized anchor exists and at least one
    imported runtime member exists below/bound to that anchor.  Armature lookup
    uses the same robust resolver as NodeLeader bindings.
    """
    objs = _instance_objects(root)
    result = []

    for node in walk_game_objects(data['objects']):
        dyn = (node.get('components') or {}).get('BW::DynamicModel')
        if not isinstance(dyn, dict):
            continue

        uid = str(node.get('uuid') or '')
        anchor = next(
            (o for o in objs if object_uuid(o) == uid),
            None
        )

        # Explicit owner metadata where present.
        model_members = []
        for o in objs:
            if o == anchor:
                continue
            try:
                if str(o.get(PROP_MODEL_OWNER_UUID) or '') == uid:
                    model_members.append(o)
            except Exception:
                pass

        # Hierarchy fallback: imported model members are parented below anchor.
        if anchor is not None:
            for o in objs:
                if o == anchor or o in model_members:
                    continue
                cur = getattr(o, 'parent', None)
                seen = set()
                while cur is not None and id(cur) not in seen:
                    seen.add(id(cur))
                    if cur == anchor:
                        model_members.append(o)
                        break
                    cur = getattr(cur, 'parent', None)

        arm = _armature(root, uid)
        if arm is not None and arm not in model_members:
            model_members.append(arm)

        ok = anchor is not None and bool(model_members)
        result.append({
            'uuid': uid,
            'name': node.get('name') or '<model>',
            'path': dyn.get('modelName') or '',
            'anchor': anchor,
            'armature': arm,
            'members': model_members,
            'live': ok,
            'reason': '' if ok else (
                'Model anchor missing'
                if anchor is None
                else 'Imported model objects were deleted'
            ),
        })

    return result


def target_object(root, uid):
    return _object(root, uid)
