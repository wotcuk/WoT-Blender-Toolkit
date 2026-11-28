# -*- coding: utf-8 -*-
import bpy
import json

from .constants import (
    PROP_MODEL_OWNER_UUID,
    ACTION_MARKER, ACTION_INSTANCE_ID, ACTION_SEQUENCE_UUID, ACTION_LAYER,
    ACTION_TARGET_UUID, ACTION_DURATION, FRAME_ORIGIN,
)
from .playback import begin_state_preview, stop_timeline_playback
from .resource import (
    root_from_object, instance_id, set_active_state, resource_from_object,
    resource_objects, object_uuid,
)
from .raw_storage import load_raw_prefab
from .schema import find_layer


def find_prefab_root(obj):
    return root_from_object(obj)


def _actions(instance_id_value, sequence_uuid, layer):
    out = []
    duration = 0.0
    for a in bpy.data.actions:
        if not a.get(ACTION_MARKER):
            continue
        if a.get(ACTION_INSTANCE_ID) != instance_id_value:
            continue
        if a.get(ACTION_SEQUENCE_UUID) != sequence_uuid:
            continue
        if a.get(ACTION_LAYER) != layer:
            continue
        out.append(a)
        duration = max(duration, float(a.get(ACTION_DURATION, 0.0) or 0.0))
    return out, duration



def _clear_previous_prefab_actions(instance_id_value, objects):
    """Clear all currently assigned Actions owned by this prefab instance.

    The N-panel has one active Sequence/state preview at a time. Therefore a
    newly selected state replaces the previous preview even when it belongs to a
    different BW::SequenceComponent or contains no Transform tracks.
    """
    for obj in objects:
        ad = getattr(obj, 'animation_data', None)
        act = getattr(ad, 'action', None) if ad is not None else None
        if act is None:
            continue
        try:
            if (
                act.get(ACTION_MARKER)
                and act.get(ACTION_INSTANCE_ID) == instance_id_value
            ):
                ad.action = None
        except Exception:
            pass


def _set_action_rotation_modes(target, action):
    """Pick the same rotation representation as the active Action FCurves.

    Different imported states can use Euler or legacy quaternion actions on
    the same bone.  Switching states must not leave the bone in the rotation
    mode assigned by whichever layer happened to be imported last.
    Existing Action curves/keys are never modified here.
    """
    paths = {fc.data_path for fc in action.fcurves}
    try:
        native_modes = json.loads(action.get('wot_prefab_euler_modes', '{}'))
        if not isinstance(native_modes, dict):
            native_modes = {}
    except Exception:
        native_modes = {}

    def apply_mode(item, prefix):
        path = prefix + '.' if prefix else ''
        if path + 'rotation_euler' in paths:
            # New imported native BW XYZ rotation uses Blender XZY basis.
            # For existing user-authored Euler Actions, keep their chosen
            # Euler rotation order rather than unexpectedly changing it.
            old = getattr(item, 'rotation_mode', 'XYZ')
            if prefix in native_modes:
                item.rotation_mode = native_modes[prefix]
            elif old in ('QUATERNION', 'AXIS_ANGLE'):
                item.rotation_mode = 'XYZ' 
        elif path + 'rotation_axis_angle' in paths:
            item.rotation_mode = 'AXIS_ANGLE'
        elif path + 'rotation_quaternion' in paths:
            item.rotation_mode = 'QUATERNION'

    if target.type == 'ARMATURE':
        for bone in target.pose.bones:
            quoted = bone.name.replace('\\', '\\\\').replace('"', '\\"')
            prefix = 'pose.bones["%s"]' % quoted
            apply_mode(bone, prefix)
    else:
        apply_mode(target, '')


def activate_state(root, sequence_uuid, layer, select_armature=True):
    # State switches are deterministic: stop playback, swap Actions, set frame 0
    # ONCE. After that the user owns the Timeline and may scrub freely.
    stop_timeline_playback()

    iid = instance_id(root)
    acts, duration = _actions(iid, sequence_uuid, layer)
    try:
        raw_layer = find_layer(load_raw_prefab(root), sequence_uuid, layer)
        if raw_layer is not None:
            duration = max(duration, float(raw_layer.get('duration', 0.0) or 0.0))
    except Exception:
        pass
    col = resource_from_object(root)
    objs = resource_objects(col) if col is not None else []

    # A Sequence state is a replacement set, not an additive overlay of the
    # previously selected state. Clear this prefab's previously assigned
    # Actions before attaching the selected state's Actions.
    _clear_previous_prefab_actions(iid, objs)

    activated = []

    for a in acts:
        tuid = a.get(ACTION_TARGET_UUID)
        target = None
        for o in objs:
            if o.type == 'ARMATURE' and o.get(PROP_MODEL_OWNER_UUID) == tuid:
                target = o
                break
        if target is None:
            for o in objs:
                if object_uuid(o) == tuid:
                    target = o
                    break
        if target is None:
            continue
        if not target.animation_data:
            target.animation_data_create()
        target.animation_data.action = a
        _set_action_rotation_modes(target, a)
        activated.append(target)

    set_active_state(root, sequence_uuid, layer)

    sc = bpy.context.scene
    fps = float(sc.render.fps) / float(sc.render.fps_base or 1.0)
    sc.frame_start = int(FRAME_ORIGIN)
    sc.frame_end = max(
        sc.frame_start + 1,
        int(round(FRAME_ORIGIN + duration * fps)),
    )
    try:
        sc.frame_set(int(FRAME_ORIGIN), subframe=0.0)
    except TypeError:
        sc.frame_set(int(FRAME_ORIGIN))

    begin_state_preview(root)

    if select_armature and activated:
        for o in bpy.context.selected_objects:
            o.select_set(False)
        preferred = next((o for o in activated if o.type == 'ARMATURE'), activated[0])
        try:
            preferred.hide_set(False)
        except Exception:
            pass
        preferred.select_set(True)
        bpy.context.view_layer.objects.active = preferred

    return len(activated)
