# -*- coding: utf-8 -*-
"""Blender-side scene representation for BigWorld ``.seq`` resources.

This module intentionally does *not* encode/decode .seq files.  It defines the
editor contract first so the eventual codec can map one-to-one onto stable
Blender objects without mixing sequence transforms with model bone animation.

SEQ hierarchy
-------------
SEQ root (special Armature/container, ``wot_seq_root``)
    MODEL    -> WoT Armature
    PARTICLE -> VFX root Empty
    LIGHT    -> Blender POINT/SPOT Light
    SOUND    -> Empty (sequence sound owner)
    SEQ      -> nested .seq playback-window instance(s)
    ROOT ANIM_PROCESSED -> Empty resource instance -> embedded MODEL Armature

The special SEQ Root is model-like for Position/Rotation/Scale/Visibility/Material
authoring, but it is not a real .model and owns no mesh directly.  Nested .seq
resources are legal both directly below the SEQ Root and below a MODEL member.
Each owner has one non-overlapping ``sequence`` interval lane.  Root-level
``anim_processed`` instances are different: they may overlap freely, each brings
its model from the compiled animation header, and their model stays visible outside
the authored animation interval while the pose holds at the interval boundary.

A sequence member's object transform is stored in a dedicated Action tagged
``wot_seq_action_type=TRANSFORM``.  Editable source Actions stay independent.
For Space-bar playback they are compiled into one generated active Action per
member, so transforms, pose animation and future SEQ key types all play together
without relying on NLA evaluation.
"""
from __future__ import annotations

import math
import os
import json
import hashlib
from pathlib import Path

import bpy
from bpy.app.handlers import persistent
from mathutils import Matrix


PROP_SEQ_ROOT = "wot_seq_root"
PROP_SEQ_NAME = "wot_seq_name"
PROP_SEQ_SOURCE = "wot_seq_source_path"
PROP_SEQ_MEMBER = "wot_seq_member_type"
PROP_SEQ_RESOURCE = "wot_seq_resource_path"
PROP_SEQ_CAST_SHADOW = "wot_seq_cast_shadow"
PROP_SEQ_TRANSFORM_ACTION = "wot_seq_transform_action"
PROP_SEQ_TRANSFORM_MARKER = "wot_seq_transform_marker"
PROP_SEQ_TRANSFORM_OWNER = "wot_seq_transform_owner"
PROP_SEQ_ACTION_TYPE = "wot_seq_action_type"
PROP_SEQ_ACTION_OWNER = "wot_seq_action_owner"
PROP_SEQ_TRACK_KEY = "wot_seq_track_key"
PROP_SEQ_TRACK_LABEL = "wot_seq_track_label"
PROP_SEQ_TRACK_MODE = "wot_seq_track_mode"
PROP_SEQ_TRACK_MEMBER = "wot_seq_track_member"
PROP_SEQ_TRACK_INSTANCE = "wot_seq_track_instance"
PROP_SEQ_TRACK_MULTI = "wot_seq_track_multi"
PROP_SEQ_VALUE_PROP = "wot_seq_value_property"
PROP_SEQ_VALUE_TYPE = "wot_seq_value_type"
PROP_SEQ_LIGHT_BASE_ENERGY = "wot_seq_light_base_energy"

# BigWorld light photometry.  From the verified Unified Editor sample:
#   394 lm -> <value> 31.353523
# which is exactly Phi/(4*pi).  Therefore the SEQ Multiplier curve is kept
# in the file-native value (candela-equivalent for an omni white source),
# while Blender Power remains preview-only radiant watts.
_BW_LUMENS_PER_MULTIPLIER = 4.0 * math.pi
# Blender documents ~2.1 W radiant power for a typical 800 lm white LED.
# This is only a white-light preview calibration; export always uses the
# authoritative BigWorld multiplier value and is never derived from Power.
_BLENDER_WHITE_LUMENS_PER_WATT = 800.0 / 2.1

def _bw_multiplier_to_lumens(value):
    return max(0.0, float(value)) * _BW_LUMENS_PER_MULTIPLIER

def _bw_multiplier_to_blender_power(value):
    return _bw_multiplier_to_lumens(value) / _BLENDER_WHITE_LUMENS_PER_WATT

def _blender_power_to_bw_multiplier(power):
    lumens = max(0.0, float(power)) * _BLENDER_WHITE_LUMENS_PER_WATT
    return lumens / _BW_LUMENS_PER_MULTIPLIER
PROP_SEQ_LIGHT_COLOR_ALPHA = "wot_seq_light_color_alpha"
PROP_SEQ_LOD_SHIFT_VALUE = "wot_seq_lod_shift"
PROP_SEQ_SWITCH_STATE = "wot_seq_switch_state"
PROP_SEQ_SWITCH_PAYLOADS = "wot_seq_switch_payloads"
PROP_SEQ_SWITCH_NEXT_ID = "wot_seq_switch_next_id"
PROP_SEQ_INTERVAL_PARENT_ACTION = "wot_seq_interval_parent_action"
PROP_SEQ_INTERVAL_KIND = "wot_seq_interval_kind"
PROP_SEQ_ATTACH_PARENT = "wot_seq_attach_parent"
PROP_SEQ_ATTACH_NODE = "wot_seq_attach_node"
PROP_SEQ_ATTACH_BASE_MATRIX = "wot_seq_attach_base_matrix"
PROP_SEQ_ATTACH_BIND_MATRIX = "wot_seq_attach_bind_matrix"
PROP_SEQ_ATTACH_BIND_TARGET = "wot_seq_attach_bind_target"
PROP_SEQ_ATTACH_BIND_FRAME = "wot_seq_attach_bind_frame"
PROP_SEQ_SOUND_PROJECT_COLLECTION = "wot_seq_sound_project_collection"
PROP_SEQ_SOUND_EVENT = "wot_seq_sound_event"
PROP_SEQ_SOUND_FADE = "wot_seq_sound_fade"
PROP_SEQ_SOUND_FADE_CURVE = "wot_seq_sound_fade_curve"
PROP_SEQ_SOUND_PLAY_TYPE = "wot_seq_sound_play_type"
PROP_SEQ_NLA_EDIT_ACTION = "wot_seq_nla_edit_action"
PROP_SEQ_EDITOR_ACTION = "wot_seq_editor_action"
PROP_SEQ_MATERIAL_NAME = "wot_seq_material_name"
PROP_SEQ_MATERIAL_PROP = "wot_seq_material_property"
PROP_SEQ_MATERIAL_PROP_TYPE = "wot_seq_material_property_type"
PROP_SEQ_SELECTED_POSE_ACTION = "wot_seq_selected_pose_action"
PROP_SEQ_PREVIEW_START = "wot_seq_preview_start"
PROP_SEQ_PREVIEW_END = "wot_seq_preview_end"
PROP_SEQ_PREVIEW_INIT = "wot_seq_preview_range_initialized"
PROP_SEQ_RUNTIME_COMPOSITE = "wot_seq_runtime_composite"
PROP_SEQ_RUNTIME_OWNER = "wot_seq_runtime_owner"
# A ``sequence`` interval lane may belong to the special SEQ Root or to a MODEL
# sequenceObject.  One owner has one lane containing any number of child .seq
# resource instances, provided their parent-time windows do not overlap.  Every
# child keeps its own local Start/End; the parent placement has an independent
# editable duration and may truncate the child without resizing that resource.
PROP_SEQ_NESTED = "wot_seq_nested"
PROP_SEQ_NESTED_PARENT_MODEL = "wot_seq_nested_parent_model"
PROP_SEQ_NESTED_CHILD = "wot_seq_nested_child"
PROP_SEQ_NESTED_ACTION = "wot_seq_nested_action"
PROP_SEQ_NESTED_ROOT = "wot_seq_nested_root"
PROP_SEQ_NESTED_VALID_START = "wot_seq_nested_valid_start"
PROP_SEQ_NESTED_VALID_DURATION = "wot_seq_nested_valid_duration"
PROP_SEQ_NESTED_SPEED = "wot_seq_nested_speed"
PROP_SEQ_ROOT_SYMBOLIC_NAME = "wot_seq_root_symbolic_name"
PROP_SEQ_ROOT_DIRECT_ACTION = "wot_seq_root_direct_transform_action"
PROP_SEQ_ROOT_ANIM_CONTAINER = "wot_seq_root_anim_processed_container"
PROP_SEQ_INTERNAL_ANIM_TARGET = "wot_seq_internal_animation_target"
PROP_SEQ_INTERVAL_ACTIVE = "wot_seq_interval_active"

# Special .seq Root-level anim_processed instances.  These are *not* MODEL-member
# pose resources: the compiled animation itself names the model it brings into the
# sequence.  Multiple instances may overlap because each owns its own model.
PROP_SEQ_ROOT_ANIM_INSTANCE = "wot_seq_root_animation"
PROP_SEQ_ROOT_ANIM_RESOURCE = "wot_seq_root_animation_resource"
PROP_SEQ_ROOT_ANIM_TARGET = "wot_seq_root_animation_target"
PROP_SEQ_ROOT_ANIM_ACTION = "wot_seq_root_animation_action"
PROP_SEQ_ROOT_ANIM_START = "wot_seq_root_animation_start"
PROP_SEQ_ROOT_ANIM_END = "wot_seq_root_animation_end"
PROP_SEQ_ROOT_ANIM_SPEED = "wot_seq_root_animation_speed"
PROP_SEQ_ROOT_ANIM_CLIP_START = "wot_seq_root_animation_clip_start"
PROP_SEQ_ROOT_ANIM_CLIP_END = "wot_seq_root_animation_clip_end"
PROP_SEQ_ROOT_ANIM_SOURCE = "wot_seq_root_animation_source_file"
PROP_SEQ_ROOT_ANIM_TIMING_ACTION = "wot_seq_root_animation_timing_action"
PROP_SEQ_ROOT_ANIM_VALID_START = "wot_seq_root_animation_valid_start"
PROP_SEQ_ROOT_ANIM_VALID_END = "wot_seq_root_animation_valid_end"

PROP_MODEL_ROOT = "wot_model_root"
PROP_MODEL_MESH = "wot_model_mesh"
PROP_ANIM_CONTAINER = "wot_animation_container"
PROP_ANIM_RESOURCE = "wot_animation_resource"
PROP_ANIM_ACTION = "wot_animation_action_name"

SEQ_TRANSFORM_ACTION_LABEL = "seq_Transform"
SEQ_NLA_TRACK = "seq_Transform"
SEQ_NLA_STRIP = "seq_Transform"
SEQ_POSE_NLA_TRACK = ".SEQ Pose Preview"
SEQ_POSE_NLA_STRIP = ".SEQ Pose Preview"
SEQ_NESTED_NLA_TRACK = "seq_ChildSEQ"
SEQ_NESTED_NLA_STRIP = "Child SEQ"
SEQ_ROOT_ANIM_NLA_PREFIX = ".SEQ Root Animation - "
SEQ_RUNTIME_ACTION_PREFIX = ".SEQ Runtime - "

MEMBER_MODEL = "MODEL"
MEMBER_PARTICLE = "PARTICLE"
MEMBER_LIGHT = "LIGHT"
MEMBER_SOUND = "SOUND"

_ALLOWED_PATHS = {
    MEMBER_MODEL: {"location", "rotation_euler", "rotation_quaternion", "scale"},
    MEMBER_PARTICLE: {"location", "rotation_euler", "rotation_quaternion"},
    MEMBER_LIGHT: {"location", "rotation_euler", "rotation_quaternion"},
    MEMBER_SOUND: {"location"},
}

# Editor-side animation kinds.  These are intentionally independent from the
# eventual .seq codec: the codec will map its records onto these stable source
# tracks later.  ``multi`` means the same kind can be added more than once.
# Everything else is unique per first-level SEQ member and disappears from the
# Shift+N Add Animation menu as soon as it exists.
_SEQ_TRACK_DEFS = {
    MEMBER_MODEL: (
        {"key": "VISIBILITY", "label": "Visibility", "mode": "BOOL", "multi": False, "icon": "HIDE_OFF"},
        {"key": "ATTACH", "label": "Attach", "mode": "INTERVAL", "multi": False, "icon": "CONSTRAINT"},
    ),
    MEMBER_PARTICLE: (
        {"key": "EMISSION", "label": "Emission", "mode": "CURVE", "multi": False, "icon": "FCURVE"},
        {"key": "ATTACH", "label": "Attach", "mode": "INTERVAL", "multi": False, "icon": "CONSTRAINT"},
    ),
    MEMBER_LIGHT: (
        {"key": "COLOR", "label": "Color", "mode": "CURVE", "multi": False, "icon": "COLOR"},
        {"key": "CONE_ANGLE", "label": "Cone Angle", "mode": "CURVE", "multi": False, "icon": "LIGHT"},
        {"key": "OUTER_RADIUS", "label": "Outer Radius", "mode": "CURVE", "multi": False, "icon": "LIGHT"},
        {"key": "INNER_RADIUS", "label": "Inner Radius", "mode": "CURVE", "multi": False, "icon": "LIGHT"},
        {"key": "MULTIPLIER", "label": "Multiplier", "mode": "CURVE", "multi": False, "icon": "FCURVE"},
        {"key": "CAST_SHADOW", "label": "Cast Shadow", "mode": "BOOL", "multi": False, "icon": "RESTRICT_RENDER_OFF"},
        {"key": "LOD_SHIFT", "label": "Lod Shift", "mode": "CURVE", "multi": False, "icon": "FCURVE"},
        {"key": "ATTACH", "label": "Attach", "mode": "INTERVAL", "multi": False, "icon": "CONSTRAINT"},
    ),
    MEMBER_SOUND: (
        {"key": "VOLUME", "label": "Volume", "mode": "CURVE", "multi": False, "icon": "SPEAKER"},
        {"key": "SOUND", "label": "Sound", "mode": "INTERVAL", "multi": True, "icon": "SPEAKER"},
        {"key": "RTPC", "label": "RTPC", "mode": "CURVE", "multi": True, "icon": "FCURVE"},
        {"key": "SWITCH", "label": "Switch", "mode": "TOGGLE", "multi": False, "icon": "FILE_REFRESH"},
        {"key": "ATTACH", "label": "Attach", "mode": "INTERVAL", "multi": False, "icon": "CONSTRAINT"},
    ),
}

_SEQ_TRACK_ACTION_NAMES = {
    "VISIBILITY": "seq_Visibility",
    "ATTACH": "seq_Attach",
    "COLOR": "seq_Color",
    "CONE_ANGLE": "seq_ConeAngle",
    "OUTER_RADIUS": "seq_OuterRadius",
    "INNER_RADIUS": "seq_InnerRadius",
    "MULTIPLIER": "seq_Multiplier",
    "CAST_SHADOW": "seq_CastShadow",
    "LOD_SHIFT": "seq_LodShift",
    "EMISSION": "seq_Emission",
    "VOLUME": "seq_Volume",
    "SOUND": "seq_Sound",
    "RTPC": "seq_RTPC",
    "SWITCH": "seq_Switch",
    "MATERIAL_PARAM": "seq_MaterialParam",
}

_guard = False
_last_frame_by_scene = {}
_last_transform = {}
_last_active_object_ptr = None
_timing_selection_by_scene = {}
_last_scene_range_by_scene = {}
_playback_active_by_scene = {}
_runtime_playback_state_by_scene = {}
_attach_static_basis_by_object = {}
_seq_sound_runtime_state_by_scene = {}
_seq_sound_runtime_errors = set()
_seq_addon_keymaps = []

_SEQ_SOUND_FADE_CURVES = (
    ("LOG3", "Log3"),
    ("SINE", "Sine"),
    ("LOG1", "Log1"),
    ("INVERSED_S_CURVE", "Inversed S Curve"),
    ("LINEAR", "Linear"),
    ("S_CURVE", "S Curve"),
    ("EXP1", "Exp1"),
    ("RECIPROCAL_SINE", "Reciprocal of sine curve"),
    ("EXP3", "Exp3"),
)
_SEQ_SOUND_PLAY_TYPES = (
    ("PLAY_TILL_END", "Play Till End"),
    ("ONE_SHOT", "One Shot"),
)


def _link_object(obj, collection=None):
    col = collection or getattr(bpy.context, "collection", None) or bpy.context.scene.collection
    if obj.name not in col.objects:
        col.objects.link(obj)
    return obj


def _parent_keep_local(obj, parent):
    obj.parent = parent
    obj.location = (0.0, 0.0, 0.0)
    obj.rotation_mode = 'XYZ'
    obj.rotation_euler = (0.0, 0.0, 0.0)
    obj.scale = (1.0, 1.0, 1.0)


def find_seq_root(obj):
    cur = obj
    while cur is not None:
        try:
            if bool(cur.get(PROP_SEQ_ROOT, False)):
                return cur
        except Exception:
            pass
        cur = getattr(cur, "parent", None)
    return None


def is_seq_member(obj):
    return bool(obj and obj.get(PROP_SEQ_MEMBER) in _ALLOWED_PATHS and find_seq_root(obj) is not None)


def _is_seq_sequence_owner(obj):
    """Return True for an object allowed to own a ``sequence`` interval lane.

    Unified Editor permits ``sequence`` tracks on the special resource Root and
    on ordinary MODEL sequenceObjects.  Because the Root intentionally carries
    MODEL-like transform controls, keep the distinction explicit instead of
    relying only on ``wot_seq_member_type``.
    """
    if obj is None:
        return False
    try:
        if bool(obj.get(PROP_SEQ_ROOT, False)):
            return True
    except Exception:
        pass
    return bool(is_seq_member(obj) and seq_member_type(obj) == MEMBER_MODEL)


def is_nested_seq_root(root):
    """True when a SEQ resource is placed by a parent Root/MODEL sequence lane."""
    if root is None:
        return False
    try:
        if not bool(root.get(PROP_SEQ_ROOT, False)):
            return False
    except Exception:
        return False
    parent = getattr(root, "parent", None)
    # Hierarchy is authoritative.  A child .seq may sit directly under the
    # special Root or under a normal MODEL sequenceObject.
    return bool(parent is not None and _is_seq_sequence_owner(parent))


def _nested_seq_roots_for_model(model):
    """Return all child SEQ resources scheduled by one Root/MODEL owner.

    The hierarchy is authoritative.  Older 3.0 experiments cached a single
    ``wot_seq_nested_child`` name on the model; that cache is intentionally not
    used for ownership anymore because the real SEQ grammar is one interval
    track with multiple non-overlapping frames/resources.
    """
    if model is None or not _is_seq_sequence_owner(model):
        return []
    roots = []
    for child in getattr(model, "children", ()):
        try:
            if bool(child.get(PROP_SEQ_ROOT, False)):
                roots.append(child)
        except Exception:
            continue

    # Stable editor ordering: parent-time placement first, hierarchy/name as a
    # deterministic fallback before an NLA strip exists.
    def _sort_key(root):
        try:
            action_name = str(root.get(PROP_SEQ_NESTED_ACTION, "") or "")
            action = bpy.data.actions.get(action_name) if action_name else None
            if action is not None and PROP_SEQ_NESTED_VALID_START in action:
                return (0, float(action.get(PROP_SEQ_NESTED_VALID_START, 0.0)), root.name)
        except Exception:
            pass
        return (1, 0.0, root.name)
    roots.sort(key=_sort_key)
    return roots


def _nested_seq_root_for_model(model):
    """Compatibility helper: return the first child SEQ, if any.

    New code that enumerates/schedules nested resources must use
    :func:`_nested_seq_roots_for_model`.
    """
    roots = _nested_seq_roots_for_model(model)
    return roots[0] if roots else None

def _nested_seq_parent_model(root):
    if root is None:
        return None
    parent = getattr(root, "parent", None)
    if parent is not None and _is_seq_sequence_owner(parent):
        return parent
    try:
        name = str(root.get(PROP_SEQ_NESTED_PARENT_MODEL, "") or "")
    except Exception:
        name = ""
    candidate = bpy.data.objects.get(name) if name else None
    return candidate if candidate is not None and _is_seq_sequence_owner(candidate) else None


def mark_nested_seq(root, model, scene=None, start_frame=None, duration_frames=None, speed=1.0):
    """Bind one SEQ resource below a SEQ Root/MODEL and create its parent-time block.

    ``root`` owns an independent local Start/End range.  The parent placement is
    a *playback window*, not a resize of that local resource: its duration may be
    shorter than the child SEQ and therefore deliberately truncate it.  Speed is
    stored independently from the visual NLA strip length.
    """
    if root is None or not bool(root.get(PROP_SEQ_ROOT, False)):
        raise ValueError("A WoT SEQ root is required")
    if model is None or not _is_seq_sequence_owner(model):
        raise ValueError("Nested SEQ resources may be owned only by a SEQ Root or MODEL")
    if root.parent != model:
        _parent_keep_local(root, model)
    root[PROP_SEQ_NESTED] = True
    root[PROP_SEQ_NESTED_PARENT_MODEL] = model.name
    # A child SEQ root is itself a model-like transform owner.  Do not lock its
    # G/R/S: those values belong to the child resource's special Root object.
    _apply_transform_locks(root)
    scene = scene or getattr(bpy.context, "scene", None)
    if start_frame is None:
        start_frame = float(getattr(scene, "frame_current", 1.0)) if scene is not None else 1.0
    strip = _nested_seq_strip(
        model, root, create=True, scene=scene, start_frame=float(start_frame),
        duration_frames=duration_frames, speed=speed,
    )
    if strip is None:
        raise RuntimeError("Could not create child SEQ NLA placement")
    return strip


def _ensure_root_animation_container(root, create=True):
    """Return the dedicated container for special SEQ-Root anim_processed instances.

    Root-level anim_processed resources are not ordinary MODEL sequenceObjects.
    Keep them under one explicit Empty so the Outliner mirrors Unified Editor's
    separate Root-animation domain and the loaded models never masquerade as
    direct children of the .seq resource.
    """
    if root is None:
        return None
    try:
        if not bool(root.get(PROP_SEQ_ROOT, False)):
            return None
    except Exception:
        return None
    for child in getattr(root, "children", ()):
        try:
            if bool(child.get(PROP_SEQ_ROOT_ANIM_CONTAINER, False)):
                return child
        except Exception:
            continue
    if not create:
        return None
    container = bpy.data.objects.new("Root anim_processed", None)
    _link_object(container, root.users_collection[0] if getattr(root, "users_collection", None) else None)
    container.empty_display_type = 'PLAIN_AXES'
    container.empty_display_size = 0.45
    container[PROP_SEQ_ROOT_ANIM_CONTAINER] = True
    container[PROP_SEQ_ACTION_OWNER] = root.name
    _parent_keep_local(container, root)
    return container


def _is_root_animation_marker_for(root, marker):
    if root is None or marker is None:
        return False
    try:
        if not bool(marker.get(PROP_SEQ_ROOT_ANIM_INSTANCE, False)):
            return False
    except Exception:
        return False
    return find_seq_root(marker) is root


def _tag_root_direct_transform_action(root, action):
    """Mark a normal Blender object Action as the SEQ Root's full transform Action.

    Unlike ordinary MODEL members, Root Position/Rotation/Scale are authored with
    Blender's native object keyframing (I / Auto Key).  We only tag the Action so
    nested-local-time playback and export can find it; no separate seq_Transform
    resource or Position/Rotation/Scale buttons are created.
    """
    if root is None or action is None:
        return None
    try:
        if not bool(root.get(PROP_SEQ_ROOT, False)):
            return None
    except Exception:
        return None
    try:
        action[PROP_SEQ_ACTION_TYPE] = "ROOT_TRANSFORM"
        action[PROP_SEQ_ACTION_OWNER] = root.name
        # Deliberately no PROP_SEQ_TRACK_KEY: this is native Blender object
        # animation, not a special Shift+N property track.
        action[PROP_SEQ_TRACK_LABEL] = "Root Transform"
        action[PROP_SEQ_TRACK_MODE] = "CURVE"
        action.use_fake_user = True
        root[PROP_SEQ_ROOT_DIRECT_ACTION] = action.name
    except Exception:
        pass
    return action


def _root_direct_transform_action(root, create=False):
    if root is None:
        return None
    try:
        if not bool(root.get(PROP_SEQ_ROOT, False)):
            return None
    except Exception:
        return None
    try:
        name = str(root.get(PROP_SEQ_ROOT_DIRECT_ACTION, "") or "")
    except Exception:
        name = ""
    action = bpy.data.actions.get(name) if name else None
    if action is None:
        # Migrate the immediately previous 3.0 representation where Root
        # transform tracks were stored as seq_Transform. Reuse the Action so
        # existing files do not lose keys, but detach it from the old contract.
        try:
            legacy = _get_seq_transform_action(root, create=False)
        except Exception:
            legacy = None
        if legacy is not None and _action_has_keys(legacy):
            action = legacy
            try:
                if PROP_SEQ_TRANSFORM_ACTION in root:
                    del root[PROP_SEQ_TRANSFORM_ACTION]
            except Exception:
                pass
            try:
                _remove_seq_nla_track(root, legacy)
            except Exception:
                pass
            _tag_root_direct_transform_action(root, action)
    if action is None:
        ad = getattr(root, "animation_data", None)
        current = getattr(ad, "action", None) if ad is not None else None
        if current is not None and not _is_seq_runtime_composite(current):
            try:
                special_key = str(current.get(PROP_SEQ_TRACK_KEY, "") or "")
                special_type = str(current.get(PROP_SEQ_ACTION_TYPE, "") or "")
                has_object_curves = any(
                    str(fc.data_path) in {"location", "rotation_euler", "rotation_quaternion", "scale"}
                    for fc in _action_fcurves(current)
                )
            except Exception:
                special_key = ""
                special_type = ""
                has_object_curves = False
            if (has_object_curves and not _has_pose_curves(current) and
                    not special_key and special_type not in {"ROOT_ANIM_INTERVAL"}):
                action = current
                _tag_root_direct_transform_action(root, action)
    if action is None and create:
        base = "Root Transform - %s" % root.name
        name = base
        idx = 1
        while bpy.data.actions.get(name) is not None:
            name = "%s.%03d" % (base, idx)
            idx += 1
        action = bpy.data.actions.new(name)
        _tag_root_direct_transform_action(root, action)
        root.animation_data_create()
        try:
            root.animation_data.action = action
            root.animation_data.use_nla = False
        except Exception:
            pass
    elif action is not None:
        _tag_root_direct_transform_action(root, action)
    return action


def _adopt_root_direct_transform_action(root):
    """Adopt native object-transform keyframes created directly on a SEQ Root."""
    return _root_direct_transform_action(root, create=False)


def _iter_root_animation_markers(root):
    """Return special Root-level anim_processed resource-instance Empties."""
    if root is None:
        return ()
    try:
        if not bool(root.get(PROP_SEQ_ROOT, False)):
            return ()
    except Exception:
        return ()
    container = _ensure_root_animation_container(root, create=False)
    parents = (container,) if container is not None else (root,)  # legacy scenes
    out = []
    for parent in parents:
        for child in getattr(parent, "children", ()):
            if _is_root_animation_marker_for(root, child):
                out.append(child)
    out.sort(key=lambda marker: (
        float(marker.get(PROP_SEQ_ROOT_ANIM_START, 0.0) or 0.0),
        int(marker.get("wot_seq_animation_instance_index", 0) or 0),
        marker.name,
    ))
    return tuple(out)


def _root_animation_target(marker):
    if marker is None:
        return None
    try:
        name = str(marker.get(PROP_SEQ_ROOT_ANIM_TARGET, "") or "")
    except Exception:
        name = ""
    target = bpy.data.objects.get(name) if name else None
    if target is not None:
        return target
    for child in getattr(marker, "children", ()):
        try:
            if bool(child.get(PROP_SEQ_INTERNAL_ANIM_TARGET, False)):
                marker[PROP_SEQ_ROOT_ANIM_TARGET] = child.name
                return child
        except Exception:
            continue
    return None


def _root_animation_action(marker):
    if marker is None:
        return None
    try:
        name = str(marker.get(PROP_SEQ_ROOT_ANIM_ACTION, "") or marker.get(PROP_ANIM_ACTION, "") or "")
    except Exception:
        name = ""
    action = bpy.data.actions.get(name) if name else None
    if action is None:
        target = _root_animation_target(marker)
        lane = _seq_model_animation_track(target) if target is not None else None
        if lane is not None:
            for strip in getattr(lane, "strips", ()):
                action = getattr(strip, "action", None)
                if action is not None:
                    break
    if action is not None:
        try:
            marker[PROP_SEQ_ROOT_ANIM_ACTION] = action.name
            marker[PROP_ANIM_ACTION] = action.name
        except Exception:
            pass
    return action


def _root_animation_local_range(marker, root=None):
    if marker is None:
        return (0.0, 1.0)
    root = root or find_seq_root(getattr(marker, "parent", None))
    default_start = float(root.get("wot_seq_start_frame", 0.0) or 0.0) if root is not None else 0.0
    default_end = default_start + 1.0
    try:
        start = float(marker.get(PROP_SEQ_ROOT_ANIM_START, default_start) or default_start)
    except Exception:
        start = default_start
    try:
        end = float(marker.get(PROP_SEQ_ROOT_ANIM_END, default_end) or default_end)
    except Exception:
        end = default_end
    if end <= start + 1.0e-6:
        end = start + 1.0e-3
    return (start, end)


def _root_animation_material_targets(root):
    """Models brought by Root-level anim_processed resources only."""
    targets = []
    seen = set()
    for marker in _iter_root_animation_markers(root):
        target = _root_animation_target(marker)
        if target is None:
            continue
        try:
            key = int(target.as_pointer())
        except Exception:
            key = target.name
        if key in seen:
            continue
        seen.add(key)
        targets.append(target)
    return tuple(targets)


def _root_animation_timing_action(marker, root=None, create=False):
    if marker is None:
        return None
    root = root or find_seq_root(getattr(marker, "parent", None))
    if root is None or not bool(root.get(PROP_SEQ_ROOT, False)):
        return None
    try:
        name = str(marker.get(PROP_SEQ_ROOT_ANIM_TIMING_ACTION, "") or "")
    except Exception:
        name = ""
    action = bpy.data.actions.get(name) if name else None

    # Recover timing Actions from older/broken builds by metadata instead of
    # creating another one.  Long resource names can be truncated by Blender,
    # so names are never a reliable identity key here.
    if action is None:
        matches = []
        for candidate in bpy.data.actions:
            try:
                if (str(candidate.get(PROP_SEQ_ACTION_TYPE, "") or "") == "ROOT_ANIM_INTERVAL" and
                        str(candidate.get(PROP_SEQ_ACTION_OWNER, "") or "") == root.name and
                        str(candidate.get(PROP_SEQ_ROOT_ANIM_TARGET, "") or "") == marker.name):
                    matches.append(candidate)
            except Exception:
                continue
        if matches:
            # Prefer an Action that is already used by an NLA strip.  This also
            # self-heals scenes polluted by the old long-name bug.
            def _users_key(candidate):
                try:
                    return (int(candidate.users), candidate.name)
                except Exception:
                    return (0, candidate.name)
            matches.sort(key=_users_key, reverse=True)
            action = matches[0]
            try:
                marker[PROP_SEQ_ROOT_ANIM_TIMING_ACTION] = action.name
            except Exception:
                pass

    if action is None and create:
        digest = hashlib.sha1((root.name + "\0" + marker.name).encode("utf-8", "replace")).hexdigest()[:10]
        # Keep the requested datablock name comfortably below Blender's 63-char
        # ID-name limit.  Identity is metadata-based, so this is display only.
        short_label = str(marker.name or "Animation")[:24]
        base = "seq_RootAnimWindow_%s_%s" % (digest, short_label)
        action = bpy.data.actions.new(base[:60])
        action.use_fake_user = True
        action[PROP_SEQ_ACTION_TYPE] = "ROOT_ANIM_INTERVAL"
        action[PROP_SEQ_ACTION_OWNER] = root.name
        action[PROP_SEQ_TRACK_KEY] = "ROOT_ANIM_INTERVAL"
        action[PROP_SEQ_TRACK_LABEL] = "Animation: %s" % marker.name
        action[PROP_SEQ_TRACK_MODE] = "INTERVAL"
        action[PROP_SEQ_ROOT_ANIM_TARGET] = marker.name
        action.use_frame_range = True
        action.frame_start = 0.0
        action.frame_end = 1.0
        marker[PROP_SEQ_ROOT_ANIM_TIMING_ACTION] = action.name
    return action


def _root_animation_nla_track_name(root, marker):
    """Return a deterministic NLA-track name that cannot hit Blender's limit."""
    digest = hashlib.sha1((root.name + "\0" + marker.name).encode("utf-8", "replace")).hexdigest()[:10]
    label = str(marker.name or "Animation")[:18]
    return (".SEQ RootAnim %s %s" % (digest, label))[:60]


def _root_animation_timing_strip(marker, root=None, create=False, scene=None):
    if marker is None:
        return None
    root = root or find_seq_root(getattr(marker, "parent", None))
    if root is None or not bool(root.get(PROP_SEQ_ROOT, False)):
        return None
    action = _root_animation_timing_action(marker, root, create=create)
    if action is None:
        return None
    root.animation_data_create()
    ad = root.animation_data

    # Collapse duplicate timing Actions left by the old long-name bug.  Those
    # Actions carry no animation payload; they are only interval metadata for
    # this exact marker, so exactly one is authoritative.
    if create:
        duplicate_actions = []
        for candidate in list(bpy.data.actions):
            if candidate == action:
                continue
            try:
                if (str(candidate.get(PROP_SEQ_ACTION_TYPE, "") or "") == "ROOT_ANIM_INTERVAL" and
                        str(candidate.get(PROP_SEQ_ACTION_OWNER, "") or "") == root.name and
                        str(candidate.get(PROP_SEQ_ROOT_ANIM_TARGET, "") or "") == marker.name):
                    duplicate_actions.append(candidate)
            except Exception:
                continue
        for duplicate_action in duplicate_actions:
            for tr in list(ad.nla_tracks):
                for st in list(getattr(tr, "strips", ())):
                    if getattr(st, "action", None) == duplicate_action:
                        try:
                            tr.strips.remove(st)
                        except Exception:
                            pass
                if len(getattr(tr, "strips", ())) == 0:
                    try:
                        ad.nla_tracks.remove(tr)
                    except Exception:
                        pass
            try:
                if getattr(ad, "action", None) == duplicate_action:
                    ad.action = None
            except Exception:
                pass
            try:
                duplicate_action.use_fake_user = False
            except Exception:
                pass
            try:
                if int(getattr(duplicate_action, "users", 0)) == 0:
                    bpy.data.actions.remove(duplicate_action)
            except Exception:
                pass

    # IMPORTANT: identify the authoring lane by the Action it contains, not by
    # its display name. Blender truncates long NLA-track names. The previous
    # code searched for the untruncated resource-derived name every timer tick,
    # failed to find it, and created .001/.002/... forever.
    containing = []
    for tr in list(ad.nla_tracks):
        strips = [st for st in list(getattr(tr, "strips", ())) if getattr(st, "action", None) == action]
        if strips:
            containing.append((tr, strips))

    track = containing[0][0] if containing else None
    strip = containing[0][1][0] if containing else None

    # Repair scenes produced by the broken build: keep one strip/lane for this
    # marker and remove every duplicate timing strip/lane using the same Action.
    if containing:
        keep_track = track
        keep_strip = strip
        for tr, strips in containing:
            for st in list(strips):
                if tr is keep_track and st is keep_strip:
                    continue
                try:
                    tr.strips.remove(st)
                except Exception:
                    pass
            if tr is not keep_track and len(getattr(tr, "strips", ())) == 0:
                try:
                    ad.nla_tracks.remove(tr)
                except Exception:
                    pass

    if track is None and create:
        track = ad.nla_tracks.new()
    if track is None:
        return None

    try:
        track.name = _root_animation_nla_track_name(root, marker)
        track.mute = True
        track.is_solo = False
    except Exception:
        pass

    if strip is None:
        strip = next((st for st in getattr(track, "strips", ()) if getattr(st, "action", None) == action), None)
    if strip is None and create:
        start, end = _root_animation_local_range(marker, root)
        strip = track.strips.new(str(marker.name or "Root Animation")[:48], int(round(start)), action)
        strip.frame_start = float(start)
        strip.frame_end = float(end)
        strip.extrapolation = 'NOTHING'
        strip.mute = False
        action[PROP_SEQ_ROOT_ANIM_VALID_START] = float(start)
        action[PROP_SEQ_ROOT_ANIM_VALID_END] = float(end)
    return strip


def _ensure_root_animation_timing_surface(marker, scene=None):
    root = find_seq_root(getattr(marker, "parent", None)) if marker is not None else None
    if root is None:
        return None
    strip = _root_animation_timing_strip(marker, root, create=True, scene=scene)
    if strip is None:
        return None
    start, end = _root_animation_local_range(marker, root)
    try:
        strip.frame_start = float(start)
        strip.frame_end = float(end)
        action = getattr(strip, "action", None)
        if action is not None:
            action[PROP_SEQ_ROOT_ANIM_VALID_START] = float(start)
            action[PROP_SEQ_ROOT_ANIM_VALID_END] = float(end)
    except Exception:
        pass
    return strip


def _sync_root_animation_authoring_strips(scene):
    """Accept NLA move/resize edits for Root anim_processed instance windows."""
    if scene is None or _scene_has_temp_nla_meta(scene):
        return
    changed = False
    for root in getattr(scene, "objects", ()):
        try:
            if not bool(root.get(PROP_SEQ_ROOT, False)):
                continue
        except Exception:
            continue
        for marker in _iter_root_animation_markers(root):
            strip = _root_animation_timing_strip(marker, root, create=True, scene=scene)
            if strip is None:
                continue
            action = getattr(strip, "action", None)
            try:
                start = float(strip.frame_start)
                end = max(start + 1.0e-3, float(strip.frame_end))
                old_start = float(action.get(PROP_SEQ_ROOT_ANIM_VALID_START, start) or start) if action is not None else start
                old_end = float(action.get(PROP_SEQ_ROOT_ANIM_VALID_END, end) or end) if action is not None else end
            except Exception:
                continue
            if abs(start - old_start) > 1.0e-5 or abs(end - old_end) > 1.0e-5:
                try:
                    marker[PROP_SEQ_ROOT_ANIM_START] = start
                    marker[PROP_SEQ_ROOT_ANIM_END] = end
                    if action is not None:
                        action[PROP_SEQ_ROOT_ANIM_VALID_START] = start
                        action[PROP_SEQ_ROOT_ANIM_VALID_END] = end
                    changed = True
                except Exception:
                    pass
    if changed:
        try:
            _sync_internal_seq_animation_timing(scene, _active_seq_root_from_context(bpy.context))
        except Exception:
            pass


def _seq_sound_project_collection(root, create=False):
    """Return the hidden Collection that stores one SEQ's Wwise project metadata."""
    if root is None or not bool(root.get(PROP_SEQ_ROOT, False)):
        return None
    name = str(root.get(PROP_SEQ_SOUND_PROJECT_COLLECTION, "") or "")
    col = bpy.data.collections.get(name) if name else None
    if col is not None:
        return col
    # Recover a renamed root/project from owner metadata before creating a new one.
    for candidate in bpy.data.collections:
        try:
            if str(candidate.get("wot_seq_sound_project_owner", "") or "") == root.name:
                # Do not mutate ID datablocks during enum/panel draw callbacks.
                if create:
                    root[PROP_SEQ_SOUND_PROJECT_COLLECTION] = candidate.name
                return candidate
        except Exception:
            pass
    if not create:
        return None
    base = ".SEQ Sound Project - %s" % root.name
    name = base
    i = 1
    while bpy.data.collections.get(name) is not None:
        name = "%s.%03d" % (base, i)
        i += 1
    col = bpy.data.collections.new(name)
    col["wot_seq_sound_project_owner"] = root.name
    root[PROP_SEQ_SOUND_PROJECT_COLLECTION] = col.name
    # Keep the collection persistent without cluttering/rendering the scene.
    try:
        bpy.context.scene.collection.children.link(col)
        col.hide_viewport = True
        col.hide_render = True
    except Exception:
        pass
    return col


def _seq_sound_project_for_object(obj, create=False):
    return _seq_sound_project_collection(find_seq_root(obj), create=create)


def _seq_sound_project_event_names(obj):
    col = _seq_sound_project_for_object(obj, create=False)
    if col is None:
        return ()
    try:
        from ..sound_io.project import project_event_names
        return tuple(project_event_names(col))
    except Exception:
        return ()


def _ensure_seq_sound_event(obj, event_name, context=None, *, create_new=False):
    """Ensure one SEQ Event exists in Blender's hidden Wwise project.

    Existing Events are resolved from the installed WoT audioww banks using the
    same import path as the prefab editor.  New Events use the existing Direct
    Audio/Wwise editor project format and may be populated afterwards in AUDIO.
    """
    name = str(event_name or "").strip()
    if obj is None or not name:
        raise RuntimeError("Sound Event name is empty")
    col = _seq_sound_project_for_object(obj, create=True)
    if col is None:
        raise RuntimeError("Could not create SEQ Wwise sound project")
    from ..sound_io.project import event_record
    rec = event_record(col, name)
    if rec is not None:
        return col, rec
    if create_new:
        from ..sound_io.prefab_bridge import add_empty_direct_event
        rec = add_empty_direct_event(col, name)
    else:
        from ..sound_io.prefab_bridge import import_event
        rec = import_event(col, name, context or bpy.context, "")
    return col, rec


def seq_member_type(obj):
    if obj is None:
        return ""
    return str(obj.get(PROP_SEQ_MEMBER, "") or "").upper()


def _symbolic_name(obj):
    return str(obj.get(PROP_SEQ_NAME, "") or obj.name)


def _member_resource_path(obj):
    for key in (PROP_SEQ_RESOURCE, "bw_model_resource_path", "wot_vfx_resource_path"):
        try:
            value = str(obj.get(key, "") or "").strip()
        except Exception:
            value = ""
        if value:
            return value.replace("\\", "/")
    return ""


def mark_seq_member(obj, member_type, seq_root, *, symbolic_name=None, resource_path=""):
    member_type = str(member_type or "").upper()
    if member_type not in _ALLOWED_PATHS:
        raise ValueError("Unsupported .seq member type: %s" % member_type)
    if seq_root is None or not seq_root.get(PROP_SEQ_ROOT):
        raise ValueError("A WoT SEQ root is required")

    if obj.parent != seq_root:
        _parent_keep_local(obj, seq_root)

    obj[PROP_SEQ_MEMBER] = member_type
    obj[PROP_SEQ_NAME] = str(symbolic_name or obj.name)
    if resource_path:
        obj[PROP_SEQ_RESOURCE] = str(resource_path).replace("\\", "/")

    if member_type == MEMBER_MODEL:
        obj[PROP_MODEL_ROOT] = True
        if PROP_SEQ_CAST_SHADOW not in obj:
            obj[PROP_SEQ_CAST_SHADOW] = False
    _apply_transform_locks(obj)
    _store_attach_static_basis(obj, obj.matrix_basis.copy())
    _snapshot(obj)
    return obj


def _detect_member_type(obj):
    if obj is None:
        return ""
    if obj.type == 'ARMATURE' and (obj.get(PROP_MODEL_ROOT) or "bw_model_source_path" in obj):
        return MEMBER_MODEL
    if obj.type == 'LIGHT' and getattr(obj.data, "type", "") in {'POINT', 'SPOT'}:
        return MEMBER_LIGHT
    if obj.type == 'EMPTY' and obj.get("wot_vfx_root"):
        return MEMBER_PARTICLE
    if obj.type == 'EMPTY' and obj.get("wot_seq_sound"):
        return MEMBER_SOUND
    return ""


def _auto_adopt_if_needed(obj):
    if obj is None or obj.get(PROP_SEQ_MEMBER) or obj.get(PROP_SEQ_INTERNAL_ANIM_TARGET):
        return
    cur = getattr(obj, "parent", None)
    scan = cur
    while scan is not None:
        try:
            if bool(scan.get(PROP_SEQ_ROOT_ANIM_INSTANCE, False)) or bool(scan.get(PROP_ANIM_CONTAINER, False)):
                obj[PROP_SEQ_INTERNAL_ANIM_TARGET] = True
                return
        except Exception:
            pass
        scan = getattr(scan, "parent", None)
    root = find_seq_root(cur)
    if root is None:
        return
    kind = _detect_member_type(obj)
    if kind:
        obj[PROP_SEQ_MEMBER] = kind
        obj[PROP_SEQ_NAME] = obj.name
        if kind == MEMBER_MODEL:
            obj[PROP_SEQ_CAST_SHADOW] = bool(obj.get(PROP_SEQ_CAST_SHADOW, False))
        resource = _member_resource_path(obj)
        if resource:
            obj[PROP_SEQ_RESOURCE] = resource
        _apply_transform_locks(obj)


def mark_wot_model_tree(armature):
    if armature is None or armature.type != 'ARMATURE':
        return
    armature[PROP_MODEL_ROOT] = True
    for child in armature.children_recursive:
        if child.type != 'MESH':
            continue
        child[PROP_MODEL_MESH] = True
        if "bw_renderSet_tawso" not in child:
            # A mesh manually created below a WoT Armature is assumed skinned.
            # Imported meshes keep the exact value read from the source visual.
            child["bw_renderSet_tawso"] = True


def _mark_mesh_if_under_wot_armature(obj):
    if obj is None or obj.type != 'MESH':
        return
    cur = obj.parent
    while cur is not None:
        if cur.type == 'ARMATURE' and (cur.get(PROP_MODEL_ROOT) or "bw_model_source_path" in cur):
            obj[PROP_MODEL_MESH] = True
            if "bw_renderSet_tawso" not in obj:
                obj["bw_renderSet_tawso"] = True
            return
        cur = cur.parent


def is_wot_model_mesh(obj):
    if obj is None or obj.type != 'MESH':
        return False
    if bool(obj.get(PROP_MODEL_MESH, False)):
        return True
    cur = obj.parent
    while cur is not None:
        if cur.type == 'ARMATURE' and (cur.get(PROP_MODEL_ROOT) or "bw_model_source_path" in cur):
            return True
        cur = cur.parent
    return False


def _apply_transform_locks(obj):
    kind = seq_member_type(obj)
    if not kind:
        return
    allow = _ALLOWED_PATHS[kind]
    rotation_allowed = bool({"rotation_euler", "rotation_quaternion"} & allow)
    obj.lock_rotation = (not rotation_allowed,) * 3
    obj.lock_scale = ("scale" not in allow,) * 3
    # Location exists in every currently supported SEQ object type.
    obj.lock_location = (False, False, False)


def _sanitize_transform(obj):
    """Enforce transforms/type constraints the .seq member can serialize."""
    kind = seq_member_type(obj)
    if not kind:
        return

    # .seq light objects are strictly BigWorld Omni/Spot.  Do not allow a
    # Blender SUN/AREA light to silently enter the editor representation even
    # if the user changes the native Light datablock type outside .SEQ Params.
    if kind == MEMBER_LIGHT and obj.type == 'LIGHT':
        try:
            kind_ui = str(getattr(obj, "wot_seq_light_kind", "POINT") or "POINT")
            if kind_ui not in {'POINT', 'SPOT'}:
                kind_ui = 'POINT'
            if obj.data.type not in {'POINT', 'SPOT'}:
                obj.data.type = kind_ui
            elif obj.data.type != kind_ui:
                # The native Blender POINT/SPOT choice is also accepted as a
                # legitimate edit and mirrored back into the .SEQ enum.
                obj.wot_seq_light_kind = obj.data.type
        except Exception:
            pass

    if kind == MEMBER_SOUND:
        if obj.rotation_mode == 'QUATERNION':
            obj.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
        else:
            obj.rotation_euler = (0.0, 0.0, 0.0)
        obj.scale = (1.0, 1.0, 1.0)
    elif kind in {MEMBER_PARTICLE, MEMBER_LIGHT}:
        obj.scale = (1.0, 1.0, 1.0)
    _apply_transform_locks(obj)


def _transform_state(obj):
    if obj.rotation_mode == 'QUATERNION':
        rot = tuple(float(v) for v in obj.rotation_quaternion)
        rmode = 'Q'
    else:
        rot = tuple(float(v) for v in obj.rotation_euler)
        rmode = 'E'
    return (
        tuple(float(v) for v in obj.location),
        rmode,
        rot,
        tuple(float(v) for v in obj.scale),
    )


def _snapshot(obj):
    try:
        _last_transform[obj.as_pointer()] = _transform_state(obj)
    except Exception:
        pass


def _transform_changed(obj, eps=1.0e-9):
    """Return whether the authored object transform differs from our snapshot.

    IMPORTANT: this function deliberately does *not* consume/update the
    snapshot.  Earlier 3.0 builds updated the snapshot even on a depsgraph pass
    where auto-capture was temporarily suppressed (first handler pass, frame
    evaluation, etc.).  A plain G/R/S edit could therefore be forgotten before
    a writable pass ever saw it.  Snapshots are now committed only after a
    successful capture or after intentional frame evaluation.
    """
    try:
        ptr = obj.as_pointer()
        now = _transform_state(obj)
        old = _last_transform.get(ptr)
        if old is None:
            _last_transform[ptr] = now
            return False
        flat_old = old[0] + old[2] + old[3]
        flat_now = now[0] + now[2] + now[3]
        return old[1] != now[1] or any(abs(a - b) > eps for a, b in zip(flat_old, flat_now))
    except Exception:
        return False


def _scene_playback_key(scene):
    try:
        return int(scene.as_pointer()) if scene is not None else 0
    except Exception:
        return 0


def _is_playing(scene=None):
    """Reliable playback state for handlers and timers.

    Do not rely on ``bpy.context.screen`` here.  depsgraph/timer callbacks can
    run without the window/screen context that owns playback, which made the
    old code think playback was stopped and keep the SEQ NLA track muted.

    ``animation_playback_pre/post`` are the authoritative source.  The window
    scan is only a fallback for hot-reload/register edge cases.
    """
    if scene is not None and _playback_active_by_scene.get(_scene_playback_key(scene), False):
        return True
    try:
        wm = bpy.context.window_manager
        for window in getattr(wm, "windows", ()):
            screen = getattr(window, "screen", None)
            if screen is not None and bool(getattr(screen, "is_animation_playing", False)):
                return True
    except Exception:
        pass
    return False


def _can_auto_capture(obj):
    if _is_playing(getattr(bpy.context, "scene", None)):
        return False
    try:
        return bpy.context.active_object == obj and obj.select_get()
    except Exception:
        return False


def _action_fcurves(action):
    try:
        return action.fcurves
    except Exception:
        return ()


def _find_fcurve(action, data_path, index):
    curves = _action_fcurves(action)
    try:
        fc = curves.find(data_path, index=index)
        if fc is not None:
            return fc
    except Exception:
        pass
    for fc in curves:
        if fc.data_path == data_path and int(fc.array_index) == int(index):
            return fc
    try:
        return curves.new(data_path=data_path, index=index, action_group=".SEQ Transform")
    except TypeError:
        return curves.new(data_path=data_path, index=index)


def _insert_point(fc, frame, value):
    frame = float(frame)
    for kp in fc.keyframe_points:
        if abs(float(kp.co.x) - frame) <= 1.0e-5:
            kp.co.y = float(value)
            # Preserve the user's interpolation/tangents; do not force LINEAR.
            try:
                fc.update()
            except Exception:
                pass
            return kp
    try:
        kp = fc.keyframe_points.insert(frame, float(value), options={'FAST'})
    except TypeError:
        kp = fc.keyframe_points.insert(frame, float(value))
    kp.interpolation = 'BEZIER'
    try:
        fc.update()
    except Exception:
        pass
    return kp


def _force_seq_transform_linear(action):
    """Legacy compatibility hook.

    SEQ files carry in/out tangents, so transform interpolation must remain
    authorable.  Earlier 3.0 test builds forced all transform keys to LINEAR;
    that behavior is intentionally disabled now.
    """
    return


def _action_key_bounds(action):
    values = []
    for fc in _action_fcurves(action):
        for kp in fc.keyframe_points:
            values.append(float(kp.co.x))
    if not values:
        return None
    return min(values), max(values)


def _legacy_seq_transform_markers(obj):
    """Return obsolete helper Empty objects created by early 3.0 test builds."""
    if obj is None:
        return []
    out = []
    for child in list(getattr(obj, "children", ())):
        try:
            if bool(child.get(PROP_SEQ_TRANSFORM_MARKER, False)):
                out.append(child)
        except Exception:
            pass
    return out


def _remove_legacy_seq_transform_markers(obj):
    """SEQ transform is an Action/NLA resource, never a scene Empty.

    Older test builds exposed ``seq_Transform`` by creating a child Empty.  It
    carried no scene meaning and also remained after every key was deleted.
    Remove those helpers automatically when an old test scene is opened.
    """
    for marker in _legacy_seq_transform_markers(obj):
        try:
            bpy.data.objects.remove(marker, do_unlink=True)
        except Exception:
            pass


def ensure_seq_transform_marker(obj, action):
    """Legacy compatibility shim. No marker object is created anymore."""
    _remove_legacy_seq_transform_markers(obj)
    return None


def _get_seq_transform_action(obj, create=True):
    _remove_legacy_seq_transform_markers(obj)
    name = str(obj.get(PROP_SEQ_TRANSFORM_ACTION, "") or "")
    action = bpy.data.actions.get(name) if name else None
    if action is not None and str(action.get(PROP_SEQ_ACTION_TYPE, "")) == "TRANSFORM":
        return action
    if not create:
        return None

    action = bpy.data.actions.new(SEQ_TRANSFORM_ACTION_LABEL)
    action.use_fake_user = True
    action[PROP_SEQ_ACTION_TYPE] = "TRANSFORM"
    action[PROP_SEQ_ACTION_OWNER] = obj.name
    action[PROP_SEQ_MEMBER] = seq_member_type(obj)
    action["wot_seq_display_name"] = SEQ_TRANSFORM_ACTION_LABEL
    obj[PROP_SEQ_TRANSFORM_ACTION] = action.name
    return action


def _remove_forbidden_fcurves(action, member_type):
    allowed = _ALLOWED_PATHS.get(member_type, set())
    curves = _action_fcurves(action)
    for fc in list(curves):
        if fc.data_path in {"location", "rotation_euler", "rotation_quaternion", "scale"} and fc.data_path not in allowed:
            try:
                curves.remove(fc)
            except Exception:
                pass


def _seq_nla_track(obj, create=False):
    ad = getattr(obj, "animation_data", None)
    if ad is None and create:
        obj.animation_data_create()
        ad = obj.animation_data
    if ad is None:
        return None
    track = None
    for candidate in ad.nla_tracks:
        if candidate.name in {SEQ_NLA_TRACK, ".SEQ Transform"}:
            track = candidate
            break
        try:
            if any(str(getattr(strip, "action", None).get(PROP_SEQ_ACTION_TYPE, "")) == "TRANSFORM"
                   for strip in candidate.strips if getattr(strip, "action", None) is not None):
                track = candidate
                break
        except Exception:
            pass
    if track is None and create:
        track = ad.nla_tracks.new()
    if track is not None:
        try:
            track.name = SEQ_NLA_TRACK
        except Exception:
            pass
    return track


def _remove_seq_nla_track(obj, action=None):
    ad = getattr(obj, "animation_data", None)
    if ad is None:
        return
    for track in list(ad.nla_tracks):
        owned = (track.name == SEQ_NLA_TRACK)
        if not owned and action is not None:
            owned = any(getattr(strip, "action", None) == action for strip in track.strips)
        if owned:
            try:
                ad.nla_tracks.remove(track)
            except Exception:
                pass


def _action_has_keys(action):
    if action is None:
        return False
    return any(bool(fc.keyframe_points) for fc in _action_fcurves(action))


def _identity_value(data_path, index):
    if data_path == "scale":
        return 1.0
    if data_path == "rotation_quaternion":
        return 1.0 if int(index) == 0 else 0.0
    return 0.0


def _action_is_identity_only(action, member_type, eps=1.0e-8):
    """True when every authored transform key is exactly the SEQ-root pose."""
    if not _action_has_keys(action):
        return True
    allowed = _ALLOWED_PATHS.get(member_type, set())
    saw = False
    for fc in _action_fcurves(action):
        if fc.data_path not in allowed:
            continue
        for kp in fc.keyframe_points:
            saw = True
            if abs(float(kp.co.y) - _identity_value(fc.data_path, fc.array_index)) > eps:
                return False
    return saw


def _object_is_identity_transform(obj, eps=1.0e-8):
    if obj is None:
        return True
    for value in obj.location:
        if abs(float(value)) > eps:
            return False
    if obj.rotation_mode == 'QUATERNION':
        q = tuple(float(v) for v in obj.rotation_quaternion)
        if abs(q[0] - 1.0) > eps or any(abs(v) > eps for v in q[1:]):
            return False
    else:
        if any(abs(float(v)) > eps for v in obj.rotation_euler):
            return False
    if any(abs(float(v) - 1.0) > eps for v in obj.scale):
        return False
    return True


def _safe_remove_action(action):
    """Remove an Action without provoking Blender ID user underflow warnings.

    Blender 4.3 can report ``id_us_min`` when an Action with a fake user is
    removed while an animation slot/strip still owns it.  SEQ Actions are ours,
    so explicitly unlink object users first, drop the fake user, and only remove
    the datablock once its real user count is zero.
    """
    if action is None:
        return False
    try:
        for owner in bpy.data.objects:
            ad = getattr(owner, "animation_data", None)
            if ad is None:
                continue
            if getattr(ad, "action", None) == action:
                try:
                    ad.action = None
                except Exception:
                    pass
            for track in list(getattr(ad, "nla_tracks", ())):
                for strip in list(getattr(track, "strips", ())):
                    if getattr(strip, "action", None) == action:
                        try:
                            track.strips.remove(strip)
                        except Exception:
                            pass
                if len(track.strips) == 0 and track.name in {SEQ_NLA_TRACK, SEQ_POSE_NLA_TRACK, str(action.name)}:
                    try:
                        ad.nla_tracks.remove(track)
                    except Exception:
                        pass
        try:
            action.use_fake_user = False
        except Exception:
            pass
        if int(getattr(action, "users", 0)) == 0:
            try:
                bpy.data.actions.remove(action, do_unlink=False)
            except TypeError:
                bpy.data.actions.remove(action)
            return True
    except Exception:
        pass
    return False


def _delete_seq_transform_action(obj, action=None):
    """Unlink and delete an empty/useless seq_Transform resource."""
    if obj is None:
        return
    action = action or _get_seq_transform_action(obj, create=False)
    ad = getattr(obj, "animation_data", None)
    if ad is not None:
        if getattr(ad, "action", None) == action:
            try:
                ad.action = None
            except Exception:
                pass
        _remove_seq_nla_track(obj, action)
    try:
        if PROP_SEQ_TRANSFORM_ACTION in obj:
            del obj[PROP_SEQ_TRANSFORM_ACTION]
    except Exception:
        pass
    _remove_legacy_seq_transform_markers(obj)
    if action is not None and str(action.get(PROP_SEQ_ACTION_TYPE, "")) == "TRANSFORM":
        _safe_remove_action(action)


def _cleanup_seq_transform_action(obj):
    """Keep no seq_Transform at all when it contains no meaningful keys."""
    action = _get_seq_transform_action(obj, create=False)
    if action is None:
        _remove_legacy_seq_transform_markers(obj)
        return None
    if not _action_has_keys(action):
        _delete_seq_transform_action(obj, action)
        return None
    # Auto-capture should disappear again if its only authored state is the
    # exact SEQ-root transform. Explicitly keyed identity frames are kept,
    # because they may be the intentional first key of a later animation.
    if (bool(action.get("wot_seq_auto_capture", False)) and
            not bool(action.get("wot_seq_explicit_keyed", False)) and
            _action_is_identity_only(action, seq_member_type(obj))):
        _delete_seq_transform_action(obj, action)
        return None
    return action


def _ensure_nla_strip(obj, action):
    """Always-live Blender playback mixer for a SEQ object transform.

    ``seq_Transform`` is represented only by an Action in a dedicated NLA
    track.  The track and strip are never muted and NLA evaluation is forced
    on.  On models a skeletal ``.anim_processed`` Action may remain active at
    the same time; because that Action contains pose-bone paths and this strip
    contains object transform paths Blender evaluates both concurrently.
    """
    if obj is None or action is None or not _action_has_keys(action):
        return
    bounds = _action_key_bounds(action)
    if not bounds:
        return
    key_start, key_end = bounds
    static = key_end <= key_start + 1.0e-6
    range_start = float(key_start)
    range_end = float(key_start + 1.0) if static else float(key_end)

    try:
        action["wot_seq_static_transform"] = bool(static)
        action["wot_seq_key_start"] = float(key_start)
        action["wot_seq_key_end"] = float(key_end)
        # Give a one-key Action a non-zero evaluation range for Blender NLA.
        # This does not add a second authored key; the strip still HOLDs the
        # single transform across the sequence.
        action.use_frame_range = True
        action.frame_start = range_start
        action.frame_end = range_end
    except Exception:
        pass

    obj.animation_data_create()
    ad = obj.animation_data
    try:
        ad.use_nla = True
    except Exception:
        pass

    # An old build may have left seq_Transform as the active Action. Keeping
    # the same Action both active and in NLA can mask/double its evaluation.
    # Only skeletal/other independent Actions are allowed to stay active.
    if getattr(ad, "action", None) == action:
        try:
            ad.action = None
        except Exception:
            pass

    track = _seq_nla_track(obj, create=True)
    if track is None:
        return
    # Remove duplicate legacy transform tracks before rebuilding the one live
    # mixer track. This repairs scenes saved with earlier 3.0 experiments.
    for duplicate in list(ad.nla_tracks):
        if duplicate == track:
            continue
        try:
            owns_transform = any(
                getattr(strip, "action", None) == action or
                (getattr(strip, "action", None) is not None and
                 str(strip.action.get(PROP_SEQ_ACTION_TYPE, "")) == "TRANSFORM")
                for strip in duplicate.strips
            )
        except Exception:
            owns_transform = False
        if owns_transform:
            try:
                ad.nla_tracks.remove(duplicate)
            except Exception:
                pass
    try:
        track.name = SEQ_NLA_TRACK
        track.mute = False
        track.is_solo = False
    except Exception:
        pass

    # Keep exactly one transform strip for this owner/action.
    strip = next((s for s in track.strips if getattr(s, "action", None) == action), None)
    for other in list(track.strips):
        if other is not strip and (other.name == SEQ_NLA_STRIP or str(getattr(other.action, "get", lambda *_: "")(PROP_SEQ_ACTION_TYPE, "")) == "TRANSFORM"):
            try:
                track.strips.remove(other)
            except Exception:
                pass
    if strip is None:
        try:
            strip = track.strips.new(SEQ_NLA_STRIP, int(round(range_start)), action)
        except Exception:
            return
    try:
        strip.name = SEQ_NLA_STRIP
        strip.action = action
        strip.action_frame_start = range_start
        strip.action_frame_end = range_end
        strip.frame_start = range_start
        strip.frame_end = range_end
        strip.scale = 1.0
        strip.repeat = 1.0
        strip.blend_type = 'REPLACE'
        strip.extrapolation = 'HOLD'
        strip.influence = 1.0
        strip.mute = False
    except Exception:
        pass


def _remember_pose_action(obj, action):
    """Remember which skeletal clip should play beside seq_Transform.

    Blender has only one active Action per Object.  We keep the two editor
    resources independent and switch only the *playback topology* depending on
    whether the Armature is being edited in Object Mode or Pose Mode.
    """
    if obj is None or getattr(obj, "type", "") != 'ARMATURE' or not _has_pose_curves(action):
        return
    try:
        obj[PROP_SEQ_SELECTED_POSE_ACTION] = action.name
    except Exception:
        pass
    # Keep an explicit ownership hint on real skeletal Actions.  The standalone
    # anim_processed exporter still validates bone RNA paths and does not rely
    # on this hint alone, but it makes manually-created Action/Action.001 clips
    # unambiguous when several SEQ Armatures exist in the same Blender scene.
    try:
        action["wot_anim_owner_armature"] = obj.name
    except Exception:
        pass


def _remembered_pose_action(obj):
    if obj is None or getattr(obj, "type", "") != 'ARMATURE':
        return None
    try:
        name = str(obj.get(PROP_SEQ_SELECTED_POSE_ACTION, "") or "")
    except Exception:
        name = ""
    action = bpy.data.actions.get(name) if name else None
    if _has_pose_curves(action):
        return action

    ad = getattr(obj, "animation_data", None)
    active = getattr(ad, "action", None) if ad else None
    if _has_pose_curves(active):
        _remember_pose_action(obj, active)
        return active

    # Imported .anim_processed Actions may already be present in NLA. Prefer
    # the first real pose clip, never the seq_Transform Action itself.
    for candidate in _iter_model_actions(obj) or ():
        if _has_pose_curves(candidate):
            _remember_pose_action(obj, candidate)
            return candidate
    return None


def _pose_preview_track(obj, create=False):
    ad = getattr(obj, "animation_data", None)
    if ad is None and create:
        obj.animation_data_create()
        ad = obj.animation_data
    if ad is None:
        return None
    track = next((t for t in ad.nla_tracks if t.name == SEQ_POSE_NLA_TRACK), None)
    if track is None and create:
        track = ad.nla_tracks.new()
        track.name = SEQ_POSE_NLA_TRACK
    return track


def _remove_pose_preview_track(obj):
    ad = getattr(obj, "animation_data", None)
    if ad is None:
        return
    for track in list(ad.nla_tracks):
        if track.name == SEQ_POSE_NLA_TRACK:
            try:
                ad.nla_tracks.remove(track)
            except Exception:
                pass


def _ensure_pose_preview_strip(obj, action):
    """Play one skeletal Action from NLA while seq_Transform is active.

    This is the inverse of the old broken arrangement.  Object transforms are
    authored as the *active* Action in Object Mode, so G/R/S and I-keying read
    the user's real edited value instead of an NLA strip replacing it before
    the key is captured.  The pose clip can safely live in NLA because Object
    Mode edits do not author pose-bone transforms.
    """
    if obj is None or action is None or not _has_pose_curves(action):
        _remove_pose_preview_track(obj)
        return
    bounds = _action_key_bounds(action)
    if not bounds:
        return
    start, end = map(float, bounds)
    if end <= start + 1.0e-6:
        end = start + 1.0

    obj.animation_data_create()
    ad = obj.animation_data
    try:
        ad.use_nla = True
    except Exception:
        pass
    track = _pose_preview_track(obj, create=True)
    if track is None:
        return
    try:
        track.name = SEQ_POSE_NLA_TRACK
        track.mute = False
        track.is_solo = False
    except Exception:
        pass

    strip = next((st for st in track.strips if getattr(st, "action", None) == action), None)
    for other in list(track.strips):
        if other is not strip:
            try:
                track.strips.remove(other)
            except Exception:
                pass
    if strip is None:
        try:
            strip = track.strips.new(SEQ_POSE_NLA_STRIP, int(round(start)), action)
        except Exception:
            return
    try:
        strip.name = SEQ_POSE_NLA_STRIP
        strip.action = action
        strip.action_frame_start = start
        strip.action_frame_end = end
        strip.frame_start = start
        strip.frame_end = end
        strip.scale = 1.0
        strip.repeat = 1.0
        strip.blend_type = 'REPLACE'
        strip.extrapolation = 'HOLD'
        strip.influence = 1.0
        strip.mute = False
    except Exception:
        pass



def _is_seq_runtime_composite(action):
    if action is None:
        return False
    try:
        return bool(action.get(PROP_SEQ_RUNTIME_COMPOSITE, False))
    except Exception:
        return False


def _clear_action_fcurves(action):
    if action is None:
        return
    curves = _action_fcurves(action)
    for fc in list(curves):
        try:
            curves.remove(fc)
        except Exception:
            pass


def _seq_track_def(member_kind, track_key):
    key = str(track_key or "").upper()
    for item in _SEQ_TRACK_DEFS.get(str(member_kind or "").upper(), ()): 
        if item["key"] == key:
            return item
    return None


def _iter_seq_track_actions(obj, track_key=None):
    """Yield editor source Actions owned by one first-level SEQ member."""
    if obj is None:
        return
    wanted = str(track_key or "").upper()
    for action in bpy.data.actions:
        if _is_seq_runtime_composite(action):
            continue
        try:
            if str(action.get(PROP_SEQ_ACTION_OWNER, "") or "") != obj.name:
                continue
            key = str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper()
            if not key:
                continue
            if wanted and key != wanted:
                continue
        except Exception:
            continue
        yield action


def _seq_track_action(obj, track_key):
    """Return the first editor source Action for one SEQ track key, or None."""
    return next(iter(_iter_seq_track_actions(obj, track_key) or ()), None)


def _seq_track_exists(obj, track_key):
    return _seq_track_action(obj, track_key) is not None


def _seq_available_track_defs(obj):
    if not is_seq_member(obj):
        return ()
    result = []
    for item in _SEQ_TRACK_DEFS.get(seq_member_type(obj), ()):
        if item.get("multi") or not _seq_track_exists(obj, item.get("key")):
            result.append(item)
    return tuple(result)


# Verified from the 2026-09 SEQ/visual corpus scan.  Shift+N must never expose
# arbitrary visual properties here: only parameters that are demonstrably used
# by .seq material-property tracks are authorable as SEQ animations.
#
# ``property_type`` is the type stored by .visual/.visual_processed.
# ``value_type`` controls the Blender editor UI/FCurve layout.  COLOR remains a
# Vector4 in the material, but is presented as RGBA while the three generic
# Vector4 parameters stay as four independent numeric channels.
_SEQ_MATERIAL_PARAM_SPECS = {
    "g_coldColor":        {"property_type": "VECTOR4", "value_type": "COLOR",   "seq_track_type": "material property color",   "icon": "COLOR"},
    "g_color":            {"property_type": "VECTOR4", "value_type": "COLOR",   "seq_track_type": "material property color",   "icon": "COLOR"},
    "g_emissiveParams":   {"property_type": "VECTOR4", "value_type": "VECTOR4", "seq_track_type": "material property vector4", "icon": "EMPTY_AXIS"},
    "g_glowColor":        {"property_type": "VECTOR4", "value_type": "COLOR",   "seq_track_type": "material property color",   "icon": "COLOR"},
    "g_hotColor":         {"property_type": "VECTOR4", "value_type": "COLOR",   "seq_track_type": "material property color",   "icon": "COLOR"},
    "g_lightMultipliers": {"property_type": "VECTOR4", "value_type": "VECTOR4", "seq_track_type": "material property vector4", "icon": "EMPTY_AXIS"},
    "g_lighting_params":  {"property_type": "VECTOR4", "value_type": "VECTOR4", "seq_track_type": "material property vector4", "icon": "EMPTY_AXIS"},
    "g_maskColor":        {"property_type": "VECTOR4", "value_type": "COLOR",   "seq_track_type": "material property color",   "icon": "COLOR"},
    "g_tint":             {"property_type": "VECTOR4", "value_type": "COLOR",   "seq_track_type": "material property color",   "icon": "COLOR"},
    "g_tintColor":        {"property_type": "VECTOR4", "value_type": "COLOR",   "seq_track_type": "material property color",   "icon": "COLOR"},
    "g_contrast":         {"property_type": "FLOAT",   "value_type": "FLOAT",   "seq_track_type": "material property float",   "icon": "FCURVE"},
    "g_deferredMult":     {"property_type": "FLOAT",   "value_type": "FLOAT",   "seq_track_type": "material property float",   "icon": "FCURVE"},
    "g_destroyTime":      {"property_type": "FLOAT",   "value_type": "FLOAT",   "seq_track_type": "material property float",   "icon": "FCURVE"},
    "g_dissolveFactor":   {"property_type": "FLOAT",   "value_type": "FLOAT",   "seq_track_type": "material property float",   "icon": "FCURVE"},
    "g_ditherCoeff":      {"property_type": "FLOAT",   "value_type": "FLOAT",   "seq_track_type": "material property float",   "icon": "FCURVE"},
    "g_effectPower":      {"property_type": "FLOAT",   "value_type": "FLOAT",   "seq_track_type": "material property float",   "icon": "FCURVE"},
    "g_emissionFactor":   {"property_type": "FLOAT",   "value_type": "FLOAT",   "seq_track_type": "material property float",   "icon": "FCURVE"},
    "g_forwardMult":      {"property_type": "FLOAT",   "value_type": "FLOAT",   "seq_track_type": "material property float",   "icon": "FCURVE"},
}

_MATERIAL_PROP_PREFIXES = (
    ("bw_vector4_", "VECTOR4"),
    ("bw_vector_", "VECTOR4"),
    ("bw_float_", "FLOAT"),
)


def _seq_material_param_aliases(param_name):
    """Return accepted .visual spellings for one verified SEQ parameter family.

    The corpus scan originally verified the SEQ-side ``g_*`` names.  Some WoT
    shaders expose the same material input in .visual without the ``g_``
    prefix (for example ``g_lightMultipliers`` in SEQ versus
    ``lightMultipliers`` in a LightOnly material).  The imported Blender
    custom property/node deliberately preserves the .visual spelling, so exact
    ``g_*`` matching would hide a real parameter from Shift+N.

    Keep this deliberately narrow: only the verified 18 families participate;
    this does *not* make arbitrary material properties animatable.
    """
    name = str(param_name or "")
    out = [name] if name else []
    if name.startswith("g_") and len(name) > 2:
        out.append(name[2:])
    # The existing LightOnly shader/import path accepts this historical WoT
    # spelling as TintColor as well.  Preserve it as an alias of g_tintColor.
    if name == "g_tintColor":
        out.extend(("TintColor", "TintlColor"))
    seen = set()
    result = []
    for item in out:
        folded = item.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        result.append(item)
    return tuple(result)


def _canonical_seq_material_param_name(prop_or_key):
    """Map an imported material property spelling back to one verified family."""
    actual = _material_prop_name_from_key(prop_or_key)
    folded = str(actual or "").casefold()
    if not folded:
        return ""
    for canonical in _SEQ_MATERIAL_PARAM_SPECS:
        if folded in {alias.casefold() for alias in _seq_material_param_aliases(canonical)}:
            return canonical
    return ""


def _material_prop_name_from_key(prop_key):
    key = str(prop_key or "")
    for prefix, _kind in _MATERIAL_PROP_PREFIXES:
        if key.startswith(prefix):
            return key[len(prefix):]
    return key


def _material_prop_type_from_key(prop_key):
    key = str(prop_key or "")
    for prefix, kind in _MATERIAL_PROP_PREFIXES:
        if key.startswith(prefix):
            return kind
    return ""


def _material_prop_key_for_verified_param(mat, param_name, spec=None):
    """Return a stable action key for a verified parameter that exists as a WoT node.

    The key keeps the historical bw_float_/bw_vector4_ spelling only inside SEQ
    Action metadata; the Material itself no longer stores those Custom Properties.
    """
    if mat is None:
        return ""
    name = str(param_name or "")
    canonical = name if name in _SEQ_MATERIAL_PARAM_SPECS else _canonical_seq_material_param_name(name)
    if not canonical:
        return ""
    spec = spec or _SEQ_MATERIAL_PARAM_SPECS.get(canonical)
    if not spec:
        return ""
    expected = str(spec.get("property_type", "") or "").upper()
    aliases = tuple(alias.casefold() for alias in _seq_material_param_aliases(canonical))

    try:
        from ..wot_material_state import sync_material_schema
        sync_material_schema(mat, cleanup_orphans=False)
        candidates = []
        for item in getattr(mat, 'wot_visual_properties', ()):
            if expected == 'VECTOR4' and item.prop_type != 'VECTOR4':
                continue
            if expected == 'FLOAT' and item.prop_type != 'FLOAT':
                continue
            actual = str(item.property_name or '')
            if actual.casefold() in aliases:
                candidates.append(actual)
        if candidates:
            actual = canonical if canonical in candidates else candidates[0]
            return ("bw_vector4_" if expected == "VECTOR4" else "bw_float_") + actual
    except Exception:
        pass

    # Compatibility for an old .blend that has not yet been migrated.
    prefixes = ("bw_vector4_", "bw_vector_") if expected == "VECTOR4" else ("bw_float_",)
    try:
        keys = [str(k) for k in mat.keys()]
    except Exception:
        keys = []
    for prefix in prefixes:
        exact = prefix + canonical
        if exact in keys:
            return exact
    for key in keys:
        for prefix in prefixes:
            if key.startswith(prefix) and key[len(prefix):].casefold() in aliases:
                return key
    return ""


def _model_materials(obj):
    """Return materials addressable by the selected MODEL-like SEQ owner.

    Ordinary MODEL members expose their own mesh subtree.  The special SEQ Root
    is intentionally different: its Material track targets only models brought
    by Root-level anim_processed instances, never unrelated MODEL members that
    merely live in the same sequence.
    """
    if obj is None or seq_member_type(obj) != MEMBER_MODEL:
        return ()
    mats = []
    seen = set()
    if bool(obj.get(PROP_SEQ_ROOT, False)):
        meshes = []
        for target in _root_animation_material_targets(obj):
            if getattr(target, "type", "") == 'MESH':
                meshes.append(target)
            meshes.extend(
                child for child in getattr(target, "children_recursive", ())
                if getattr(child, "type", "") == 'MESH'
            )
    else:
        meshes = [child for child in getattr(obj, "children_recursive", ()) if getattr(child, "type", "") == 'MESH']
        # A few imported model roots can themselves be a mesh. Keep that case valid.
        if getattr(obj, "type", "") == 'MESH':
            meshes.insert(0, obj)
    for mesh in meshes:
        for slot in getattr(mesh, "material_slots", ()):
            mat = getattr(slot, "material", None)
            if mat is None:
                continue
            try:
                key = int(mat.as_pointer())
            except Exception:
                key = mat.name
            if key in seen:
                continue
            seen.add(key)
            mats.append(mat)
    mats.sort(key=lambda m: str(getattr(m, "name", "")).lower())
    return tuple(mats)


def _material_animatable_params(mat):
    """Return only verified SEQ parameter families that really exist on *mat*."""
    if mat is None:
        return ()
    out = []
    for name, spec in _SEQ_MATERIAL_PARAM_SPECS.items():
        prop_key = _material_prop_key_for_verified_param(mat, name, spec)
        if not prop_key:
            continue
        material_name = _material_prop_name_from_key(prop_key)
        out.append({
            "key": prop_key,
            "name": name,                 # canonical verified SEQ family
            "material_name": material_name,  # exact .visual/node spelling
            "type": str(spec["property_type"]),
            "value_type": str(spec["value_type"]),
            "seq_track_type": str(spec["seq_track_type"]),
            "icon": str(spec.get("icon", "FCURVE")),
        })
    out.sort(key=lambda item: item.get("material_name", item["name"]).lower())
    return tuple(out)


def _seq_material_param_track_exists(obj, material_name, prop_key):
    wanted_actual = _material_prop_name_from_key(prop_key)
    wanted_canonical = _canonical_seq_material_param_name(prop_key)
    for action in _iter_seq_track_actions(obj, "MATERIAL_PARAM") or ():
        try:
            if str(action.get(PROP_SEQ_MATERIAL_NAME, "")) != str(material_name):
                continue
            existing_key = action.get(PROP_SEQ_MATERIAL_PROP, "")
            existing_actual = _material_prop_name_from_key(existing_key)
            existing_canonical = _canonical_seq_material_param_name(existing_key)
            if wanted_canonical and existing_canonical == wanted_canonical:
                return True
            if existing_actual.casefold() == wanted_actual.casefold():
                return True
        except Exception:
            pass
    return False


def _available_material_params(obj, mat):
    if obj is None or mat is None:
        return ()
    return tuple(
        item for item in _material_animatable_params(mat)
        if not _seq_material_param_track_exists(obj, mat.name, item["key"])
    )


def _parse_seq_material_vector(value, default=None):
    default = list(default or (0.0, 0.0, 0.0, 0.0))[:4]
    while len(default) < 4:
        default.append(0.0)
    if isinstance(value, str):
        parts = value.replace(",", " ").split()
        try:
            vals = [float(x) for x in parts[:4]]
        except Exception:
            vals = []
    else:
        try:
            vals = [float(x) for x in list(value)[:4]]
        except Exception:
            vals = []
    while len(vals) < 4:
        vals.append(default[len(vals)])
    return vals[:4]


def _seq_material_action_item(action, mat=None):
    if action is None:
        return None
    try:
        prop_key = str(action.get(PROP_SEQ_MATERIAL_PROP, "") or "")
    except Exception:
        return None
    canonical = _canonical_seq_material_param_name(prop_key)
    spec = _SEQ_MATERIAL_PARAM_SPECS.get(canonical)

    # Shift+N authoring remains strictly limited to the 18 corpus-verified
    # families, but an imported .seq can contain an older/editor-only material
    # parameter that is not in that allowlist.  Do not throw such a track away:
    # the importer stamps its exact type/presentation on the Action and this
    # fallback lets the normal Graph Editor/runtime binding edit/preserve it.
    if spec is None:
        try:
            prop_type = str(action.get(PROP_SEQ_MATERIAL_PROP_TYPE, "FLOAT") or "FLOAT").upper()
            value_type = str(action.get("wot_seq_material_value_type", "") or "").upper()
            if not value_type:
                value_type = "VECTOR4" if prop_type == "VECTOR4" else "FLOAT"
            track_type = str(action.get("wot_seq_material_track_type", "material property float") or "material property float")
        except Exception:
            return None
        material_name = _material_prop_name_from_key(prop_key)
        return {
            "key": prop_key,
            "name": material_name or prop_key,
            "material_name": material_name,
            "type": prop_type,
            "value_type": value_type,
            "seq_track_type": track_type,
            "icon": "COLOR" if value_type == "COLOR" else "FCURVE",
            "import_only": True,
        }

    if mat is not None:
        actual_key = _material_prop_key_for_verified_param(mat, canonical, spec)
        if actual_key:
            prop_key = actual_key
    material_name = _material_prop_name_from_key(prop_key)
    return {
        "key": prop_key,
        "name": canonical,
        "material_name": material_name,
        "type": str(spec["property_type"]),
        "value_type": str(spec["value_type"]),
        "seq_track_type": str(spec["seq_track_type"]),
        "icon": str(spec.get("icon", "FCURVE")),
    }


def _seq_material_for_action(obj, action):
    if action is None:
        return None
    name = str(action.get(PROP_SEQ_MATERIAL_NAME, "") or "")
    mat = bpy.data.materials.get(name) if name else None
    if mat is not None:
        # Creation already verifies that this material belongs to the model, and
        # Blender material names are globally unique.  Do not rescan every child
        # mesh/material slot on every evaluated frame just to prove membership
        # again; material tracks can be evaluated many times per second.
        return mat
    # Material may have been renamed after the track was authored. Resolve by
    # the unique verified property among this model's current materials. This
    # slower path is reached only after the stored material name stops resolving.
    item = _seq_material_action_item(action)
    if obj is not None and item is not None:
        matches = [m for m in _model_materials(obj) if _material_prop_key_for_verified_param(m, item["name"])]
        if len(matches) == 1:
            try:
                action[PROP_SEQ_MATERIAL_NAME] = matches[0].name
            except Exception:
                pass
            return matches[0]
    return None


def _read_seq_material_node_value(mat, item):
    """Read the value shown by the material parameter nodes, with custom-prop fallback."""
    if mat is None or item is None:
        return [0.0, 0.0, 0.0, 0.0] if item and item.get("type") == "VECTOR4" else 0.0
    name = item.get("material_name") or _material_prop_name_from_key(item.get("key", "")) or item["name"]
    nodes = getattr(getattr(mat, "node_tree", None), "nodes", None)
    if nodes is not None:
        if item["type"] == "FLOAT":
            node = nodes.get(name)
            if node is not None and len(getattr(node, "outputs", ())):
                try:
                    return float(node.outputs[0].default_value)
                except Exception:
                    pass
        else:
            xyz = nodes.get(name + ".xyz")
            w = nodes.get(name + ".w")
            if xyz is not None and len(getattr(xyz, "inputs", ())) >= 3:
                try:
                    vals = [float(xyz.inputs[i].default_value) for i in range(3)]
                    if w is not None and len(getattr(w, "outputs", ())):
                        vals.append(float(w.outputs[0].default_value))
                    else:
                        vals.append(0.0)
                    return vals
                except Exception:
                    pass
            # Compatibility with older RGB/Vector nodes used by earlier addon builds.
            node = nodes.get(name)
            if node is not None and len(getattr(node, "outputs", ())):
                try:
                    dv = node.outputs[0].default_value
                    if hasattr(dv, "__len__") and len(dv) >= 3:
                        return _parse_seq_material_vector(dv, (0.0, 0.0, 0.0, 1.0))
                except Exception:
                    pass
    try:
        raw = mat.get(item["key"])
    except Exception:
        raw = None
    if item["type"] == "VECTOR4":
        return _parse_seq_material_vector(raw, (0.0, 0.0, 0.0, 1.0 if item.get("value_type") == "COLOR" else 0.0))
    try:
        return float(raw)
    except Exception:
        return 0.0


def _write_seq_material_node_value(mat, item, value):
    """Push an evaluated SEQ value into the existing shading parameter node(s)."""
    if mat is None or item is None:
        return False
    nodes = getattr(getattr(mat, "node_tree", None), "nodes", None)
    if nodes is None:
        return False
    name = item.get("material_name") or _material_prop_name_from_key(item.get("key", "")) or item["name"]
    changed = False
    if item["type"] == "FLOAT":
        try:
            scalar = float(value)
        except Exception:
            scalar = 0.0
        node = nodes.get(name)
        if node is not None and len(getattr(node, "outputs", ())):
            try:
                node.outputs[0].default_value = scalar
                changed = True
            except Exception:
                pass
    else:
        vals = _parse_seq_material_vector(value, (0.0, 0.0, 0.0, 1.0 if item.get("value_type") == "COLOR" else 0.0))
        xyz = nodes.get(name + ".xyz")
        w = nodes.get(name + ".w")
        if xyz is not None and len(getattr(xyz, "inputs", ())) >= 3:
            for i in range(3):
                try:
                    xyz.inputs[i].default_value = float(vals[i])
                    changed = True
                except Exception:
                    pass
            if w is not None and len(getattr(w, "outputs", ())):
                try:
                    w.outputs[0].default_value = float(vals[3])
                    changed = True
                except Exception:
                    pass
        else:
            node = nodes.get(name)
            if node is not None and len(getattr(node, "outputs", ())):
                try:
                    dv = node.outputs[0].default_value
                    if hasattr(dv, "__len__"):
                        node.outputs[0].default_value = tuple(float(v) for v in vals)
                        changed = True
                except Exception:
                    pass
    if changed:
        try:
            mat.node_tree.update_tag()
        except Exception:
            pass
        try:
            mat.update_tag()
        except Exception:
            pass
    return changed


def _apply_seq_material_value(obj, action, value):
    mat = _seq_material_for_action(obj, action)
    if mat is None:
        return False
    item = _seq_material_action_item(action, mat)
    if item is None:
        return False
    return _write_seq_material_node_value(mat, item, value)


def _restore_seq_material_baseline(obj, action):
    mat = _seq_material_for_action(obj, action)
    if mat is None:
        return
    item = _seq_material_action_item(action, mat)
    if item is None:
        return
    # Custom properties are never overwritten by preview animation; therefore
    # they remain the exact imported .visual baseline and are safe to restore.
    try:
        raw = mat.get(item["key"])
    except Exception:
        raw = None
    if item["type"] == "VECTOR4":
        raw = _parse_seq_material_vector(raw, (0.0, 0.0, 0.0, 1.0 if item.get("value_type") == "COLOR" else 0.0))
    else:
        try:
            raw = float(raw)
        except Exception:
            raw = 0.0
    _write_seq_material_node_value(mat, item, raw)


def create_seq_material_animation_track(obj, material_name, prop_key, scene):
    if not is_seq_member(obj) or seq_member_type(obj) != MEMBER_MODEL:
        raise ValueError("Material animations are only available on MODEL members inside a WoT SEQ")
    mat = bpy.data.materials.get(str(material_name or ""))
    if mat is None or mat not in _model_materials(obj):
        raise ValueError("Material is not used by the selected SEQ model")
    item = next((p for p in _material_animatable_params(mat) if p["key"] == str(prop_key)), None)
    if item is None:
        raise ValueError("That material parameter is not one of the 18 verified SEQ parameters on this material")
    if _seq_material_param_track_exists(obj, mat.name, item["key"]):
        raise ValueError("%s / %s already has a SEQ animation" % (mat.name, item.get("material_name", item["name"])))

    action = bpy.data.actions.new(_next_seq_track_action_name("MATERIAL_PARAM"))
    label = "Material: %s / %s" % (mat.name, item.get("material_name", item["name"]))
    action[PROP_SEQ_ACTION_TYPE] = "MATERIAL_PARAM"
    action[PROP_SEQ_ACTION_OWNER] = obj.name
    action[PROP_SEQ_TRACK_KEY] = "MATERIAL_PARAM"
    action[PROP_SEQ_TRACK_LABEL] = label
    action[PROP_SEQ_TRACK_MODE] = "CURVE"
    action[PROP_SEQ_TRACK_MEMBER] = MEMBER_MODEL
    action[PROP_SEQ_TRACK_MULTI] = True
    action[PROP_SEQ_MATERIAL_NAME] = mat.name
    action[PROP_SEQ_MATERIAL_PROP] = item["key"]
    action[PROP_SEQ_MATERIAL_PROP_TYPE] = item["type"]
    action["wot_seq_material_value_type"] = item["value_type"]
    action["wot_seq_material_track_type"] = item["seq_track_type"]
    action.use_fake_user = True
    _safe_set_action_preview_range(action, scene)

    # Material tracks are normal source Actions: one object custom property is
    # the editable/compiled channel, and frame evaluation pushes that value into
    # the already-existing material parameter node.  This keeps Graph Editor,
    # runtime compilation and the shader graph in the same pipeline as light
    # and sound property tracks.
    frame = float(getattr(scene, "frame_current", 1.0)) if scene else 1.0
    _ensure_seq_value_property(obj, action, "MATERIAL_PARAM", "CURVE")
    insert_seq_track_key(obj, action, frame)
    _evaluate_seq_property_action_at_frame(obj, action, frame)
    return action

def _safe_set_action_preview_range(action, scene):
    if action is None or scene is None:
        return
    start = float(getattr(scene, "frame_start", 1.0))
    end = float(getattr(scene, "frame_end", max(start + 1.0, 250.0)))
    if end <= start:
        end = start + 1.0
    try:
        action[PROP_SEQ_PREVIEW_START] = start
        action[PROP_SEQ_PREVIEW_END] = end
        action[PROP_SEQ_PREVIEW_INIT] = True
    except Exception:
        pass
    # Give an empty Action a useful visible interval in the NLA editor without
    # inventing a fake animation key.
    try:
        action.use_frame_range = True
        action.frame_start = start
        action.frame_end = end
    except Exception:
        pass


def _ensure_seq_track_storage_strip(obj, action, label, scene):
    """Put a source Action in a *muted* NLA lane for organization only.

    The runtime mixer never relies on this strip for playback; it merely gives
    every SEQ animation kind a distinct, discoverable lane/name in Blender.
    """
    if obj is None or action is None:
        return None
    obj.animation_data_create()
    ad = obj.animation_data
    track_name = str(label or action.name)
    track = None
    for candidate in ad.nla_tracks:
        if candidate.name == track_name:
            for strip in candidate.strips:
                if getattr(strip, "action", None) == action:
                    track = candidate
                    break
        if track is not None:
            break
    if track is None:
        track = ad.nla_tracks.new()
        track.name = track_name
    try:
        track.mute = True
        track.is_solo = False
    except Exception:
        pass
    strip = next((st for st in track.strips if getattr(st, "action", None) == action), None)
    if strip is None:
        start = float(getattr(scene, "frame_start", 1.0)) if scene else 1.0
        try:
            strip = track.strips.new(track_name, int(round(start)), action)
        except Exception:
            strip = None
    if strip is not None:
        try:
            strip.name = track_name
            strip.mute = False
            strip.blend_type = 'REPLACE'
            strip.extrapolation = 'NOTHING'
            strip.influence = 1.0
            root = find_seq_root(obj)
            if root is not None:
                start = float(root.get("wot_seq_start_frame", getattr(scene, "frame_start", 1.0)))
                end = float(root.get("wot_seq_end_frame", getattr(scene, "frame_end", start + 1.0)))
            else:
                start = float(getattr(scene, "frame_start", 1.0))
                end = float(getattr(scene, "frame_end", start + 1.0))
            if end <= start:
                end = start + 1.0
            strip.frame_start = start
            strip.frame_end = end
        except Exception:
            pass
    return track


def _next_seq_track_action_name(track_key):
    base = _SEQ_TRACK_ACTION_NAMES.get(str(track_key or "").upper(), "seq_" + str(track_key or "Animation").title())
    if bpy.data.actions.get(base) is None:
        return base
    index = 1
    while bpy.data.actions.get("%s.%03d" % (base, index)) is not None:
        index += 1
    return "%s.%03d" % (base, index)




def _sanitize_prop_component(value):
    text = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in str(value or ""))
    return text.strip("_").lower() or "value"


def _track_default_value(obj, track_key):
    key = str(track_key or "").upper()
    if key == "VISIBILITY":
        try:
            return bool(not obj.hide_viewport)
        except Exception:
            return True
    if key == "COLOR":
        try:
            if getattr(obj, "type", "") == 'LIGHT':
                c = obj.data.color
                alpha = float(obj.get(PROP_SEQ_LIGHT_COLOR_ALPHA, 1.0))
                return [float(c[0]), float(c[1]), float(c[2]), alpha]
        except Exception:
            pass
        return [1.0, 1.0, 1.0, 1.0]
    if key == "CONE_ANGLE":
        # Unified Editor authors this value in degrees. Blender stores
        # Light.spot_size internally in radians, so conversion belongs only at
        # the preview binding boundary.
        try:
            return math.degrees(float(obj.data.spot_size))
        except Exception:
            return 45.0
    if key == "OUTER_RADIUS":
        try:
            value = float(getattr(obj.data, "cutoff_distance", 0.0))
            return value if value > 0.0 else 10.0
        except Exception:
            return 10.0
    if key == "INNER_RADIUS":
        try:
            return float(getattr(obj.data, "shadow_soft_size", 0.0))
        except Exception:
            return 0.0
    if key == "MULTIPLIER":
        # The curve is authored in the exact .seq file value.  Blender Power is
        # only a white-light preview conversion and must never become the
        # exported source of truth.
        try:
            return _blender_power_to_bw_multiplier(float(obj.data.energy))
        except Exception:
            return 31.353523
    if key == "CAST_SHADOW":
        try:
            if getattr(obj, "type", "") == 'LIGHT' and hasattr(obj.data, "use_shadow"):
                return bool(obj.data.use_shadow)
            return bool(obj.get(PROP_SEQ_CAST_SHADOW, False))
        except Exception:
            return False
    if key == "LOD_SHIFT":
        try:
            return float(obj.get(PROP_SEQ_LOD_SHIFT_VALUE, 0.0))
        except Exception:
            return 0.0
    if key == "EMISSION":
        try:
            return float(obj.get("wot_seq_emission", 1.0))
        except Exception:
            return 1.0
    if key == "VOLUME":
        return 1.0
    if key == "RTPC":
        return 0.0
    if key == "SWITCH":
        return 0.0
    return 0.0


def _seq_value_type_for_track(track_key, mode, action=None):
    key = str(track_key or "").upper()
    mode = str(mode or "CURVE").upper()
    if key == "MATERIAL_PARAM" and action is not None:
        item = _seq_material_action_item(action)
        if item is not None:
            return str(item.get("value_type", "FLOAT") or "FLOAT").upper()
    if key == "COLOR":
        return "COLOR"
    if mode == "BOOL":
        return "BOOL"
    if mode == "TOGGLE":
        return "EVENT"
    return "FLOAT"


def _bounded_seq_idprop_name(raw_name, *, prefix="wot_seq_value_", max_len=63):
    """Return a stable Blender IDProperty name that always fits the 63-char cap.

    Material identifiers and shader property names can both be long.  Earlier
    SEQ builds concatenated them verbatim and Blender then raised KeyError from
    frame_change_post.  Keep a readable prefix and add a deterministic hash so
    distinct long names can never alias after truncation.
    """
    text = _sanitize_prop_component(raw_name)
    candidate = str(prefix or "") + text
    if len(candidate) <= int(max_len):
        return candidate
    digest = hashlib.sha1(candidate.encode("utf-8", "replace")).hexdigest()[:10]
    room = max(1, int(max_len) - len(str(prefix or "")) - len(digest) - 1)
    return str(prefix or "") + text[:room] + "_" + digest


def _seq_value_prop_name(action, track_key):
    existing = ""
    try:
        existing = str(action.get(PROP_SEQ_VALUE_PROP, "") or "")
    except Exception:
        pass
    key = str(track_key or "").upper()
    # Early material-track scaffolding used one shared property for every
    # parameter. Treat that exact legacy name as unset. Also repair properties
    # written by the first SEQ 3.0 importer that exceed Blender's hard 63-char
    # IDProperty-name limit.
    if (existing and len(existing) <= 63 and
            not (key == "MATERIAL_PARAM" and existing == "wot_seq_value_material_param")):
        return existing

    if key == "MATERIAL_PARAM":
        mat_name = str(action.get(PROP_SEQ_MATERIAL_NAME, "") or "") if action is not None else ""
        prop_name = _material_prop_name_from_key(action.get(PROP_SEQ_MATERIAL_PROP, "")) if action is not None else ""
        identity = "material_%s_%s" % (
            _sanitize_prop_component(mat_name),
            _sanitize_prop_component(prop_name),
        )
        base = _bounded_seq_idprop_name(identity)
    elif key in {"RTPC", "SOUND"}:
        identity = "%s_%s" % (
            _sanitize_prop_component(track_key),
            _sanitize_prop_component(getattr(action, "name", "")),
        )
        base = _bounded_seq_idprop_name(identity)
    else:
        base = _bounded_seq_idprop_name(_sanitize_prop_component(track_key))

    # Repair Actions produced by the first importer build: their FCurves may
    # still point at the overlong IDProperty path even though Blender rejected
    # creation of that property.  Rewrite the path in-place so reopening an
    # already imported scene is enough; a full re-import is not required.
    if existing and existing != base:
        old_path = '["%s"]' % existing.replace('"', '\"')
        new_path = '["%s"]' % base.replace('"', '\"')
        for fc in _action_fcurves(action):
            try:
                if str(fc.data_path) == old_path:
                    fc.data_path = new_path
            except Exception:
                pass
    try:
        action[PROP_SEQ_VALUE_PROP] = base
    except Exception:
        pass
    return base


def _ensure_seq_value_property(obj, action, track_key, mode):
    """Create the editable owner property driven by one SEQ source Action."""
    if obj is None or action is None:
        return "", ""
    value_type = _seq_value_type_for_track(track_key, mode, action)
    prop_name = _seq_value_prop_name(action, track_key)
    key = str(track_key or "").upper()

    default_value = None
    if key == "MATERIAL_PARAM":
        mat = _seq_material_for_action(obj, action)
        item = _seq_material_action_item(action, mat) if mat is not None else _seq_material_action_item(action)
        default_value = _read_seq_material_node_value(mat, item) if mat is not None and item is not None else None
    if default_value is None:
        default_value = _track_default_value(obj, track_key)

    if value_type == "EVENT":
        if prop_name not in obj:
            obj[prop_name] = 0.0
    elif value_type in {"COLOR", "VECTOR4"}:
        wanted = _parse_seq_material_vector(
            default_value,
            (1.0, 1.0, 1.0, 1.0) if value_type == "COLOR" else (0.0, 0.0, 0.0, 0.0),
        )
        current_ok = False
        if prop_name in obj:
            try:
                current_ok = len(obj[prop_name]) >= 4
            except Exception:
                current_ok = False
        if not current_ok:
            obj[prop_name] = wanted
    elif prop_name not in obj:
        if value_type == "BOOL":
            obj[prop_name] = bool(default_value)
        else:
            try:
                obj[prop_name] = float(default_value)
            except Exception:
                obj[prop_name] = 0.0
    try:
        action[PROP_SEQ_VALUE_TYPE] = value_type
    except Exception:
        pass
    try:
        ui = obj.id_properties_ui(prop_name)
        if value_type == "COLOR":
            ui.update(min=0.0, max=1.0, soft_min=0.0, soft_max=1.0, subtype='COLOR')
        elif value_type == "VECTOR4":
            # Generic shader vectors (emissiveParams/lightMultipliers/etc.) are
            # not colors and can legitimately exceed 0..1.
            ui.update(soft_min=-1000.0, soft_max=10000.0)
        elif value_type == "BOOL":
            pass
        else:
            if key == "CONE_ANGLE":
                ui.update(min=0.0, max=180.0, soft_min=0.0, soft_max=180.0)
            elif key in {"OUTER_RADIUS", "INNER_RADIUS", "MULTIPLIER"}:
                ui.update(min=0.0, soft_min=0.0, soft_max=10000.0)
            else:
                # The Graph Editor should frame the actual authored value, not
                # a synthetic +/-10000 range. Material floats intentionally
                # remain unclamped because verified values include large ranges.
                ui.update(soft_min=-1000.0, soft_max=10000.0)
    except Exception:
        pass
    return prop_name, value_type


def _find_or_create_track_fcurve(action, data_path, index=0, group_name="SEQ"):
    curves = _action_fcurves(action)
    try:
        found = curves.find(data_path, index=int(index))
        if found is not None:
            return found
    except Exception:
        pass
    for fc in curves:
        try:
            if str(fc.data_path) == str(data_path) and int(fc.array_index) == int(index):
                return fc
        except Exception:
            pass
    try:
        return curves.new(data_path=data_path, index=int(index), action_group=str(group_name or "SEQ"))
    except TypeError:
        return curves.new(data_path=data_path, index=int(index))


def _insert_track_point(fc, frame, value, interpolation='BEZIER'):
    frame = float(frame)
    for kp in getattr(fc, "keyframe_points", ()):
        try:
            if abs(float(kp.co.x) - frame) <= 1.0e-5:
                kp.co.y = float(value)
                # BOOL/STEP must stay discrete.  Continuous curves keep the
                # user's chosen interpolation and Bezier tangents when a key
                # value is merely updated.
                if interpolation == 'CONSTANT':
                    kp.interpolation = 'CONSTANT'
                fc.update()
                return kp
        except Exception:
            pass
    try:
        kp = fc.keyframe_points.insert(frame, float(value), options={'FAST'})
    except TypeError:
        kp = fc.keyframe_points.insert(frame, float(value))
    try:
        kp.interpolation = interpolation
        fc.update()
    except Exception:
        pass
    return kp



def _keypoint_at_frame_local(fc, frame):
    if fc is None:
        return None
    for kp in getattr(fc, "keyframe_points", ()):
        try:
            if abs(float(kp.co.x) - float(frame)) <= 1.0e-5:
                return kp
        except Exception:
            pass
    return None


def _switch_payload_map(action):
    if action is None:
        return {}
    try:
        raw = str(action.get(PROP_SEQ_SWITCH_PAYLOADS, "") or "")
        data = json.loads(raw) if raw else {}
        return {str(k): str(v) for k, v in dict(data).items()}
    except Exception:
        return {}


def _store_switch_payload_map(action, mapping):
    if action is None:
        return
    try:
        action[PROP_SEQ_SWITCH_PAYLOADS] = json.dumps(
            {str(k): str(v) for k, v in dict(mapping).items()},
            ensure_ascii=False, separators=(",", ":"),
        )
    except Exception:
        pass


def _next_switch_payload_id(action, default_value=""):
    mapping = _switch_payload_map(action)
    try:
        next_id = int(action.get(PROP_SEQ_SWITCH_NEXT_ID, 1) or 1)
    except Exception:
        next_id = 1
    while str(next_id) in mapping:
        next_id += 1
    mapping[str(next_id)] = str(default_value or "")
    _store_switch_payload_map(action, mapping)
    try:
        action[PROP_SEQ_SWITCH_NEXT_ID] = int(next_id + 1)
    except Exception:
        pass
    return int(next_id)


def _switch_key_at_frame(action, frame, selected_first=True):
    fc = _track_fcurve(action, 0) if action is not None else None
    if fc is None:
        return None
    selected = []
    nearest = None
    nearest_d = None
    for kp in getattr(fc, "keyframe_points", ()):
        try:
            if bool(kp.select_control_point):
                selected.append(kp)
            d = abs(float(kp.co.x) - float(frame))
            if nearest_d is None or d < nearest_d:
                nearest_d = d; nearest = kp
        except Exception:
            pass
    if selected_first and selected:
        return selected[0]
    if nearest is not None and nearest_d is not None and nearest_d <= 0.50001:
        return nearest
    return nearest if selected_first and len(getattr(fc, "keyframe_points", ())) == 1 else None


def _switch_payload_for_key(action, kp):
    if action is None or kp is None:
        return ""
    try:
        pid = str(int(round(float(kp.co.y))))
    except Exception:
        return ""
    return _switch_payload_map(action).get(pid, "")


def _set_switch_payload_for_key(action, kp, value):
    if action is None or kp is None:
        return False
    try:
        pid = int(round(float(kp.co.y)))
    except Exception:
        pid = 0
    mapping = _switch_payload_map(action)
    if pid <= 0 or str(pid) not in mapping:
        pid = _next_switch_payload_id(action, "")
        try:
            kp.co.y = float(pid)
        except Exception:
            return False
        mapping = _switch_payload_map(action)
    mapping[str(pid)] = str(value or "")
    _store_switch_payload_map(action, mapping)
    return True


def insert_seq_track_key(obj, action, frame):
    """Insert/update the current editor value into one non-interval track."""
    if obj is None or action is None:
        return False
    key = str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper()
    mode = str(action.get(PROP_SEQ_TRACK_MODE, "CURVE") or "CURVE").upper()
    if mode == "INTERVAL":
        return False
    prop_name, value_type = _ensure_seq_value_property(obj, action, key, mode)
    if not prop_name:
        return False
    path = '["%s"]' % prop_name.replace('"', '\\"')
    label = str(action.get(PROP_SEQ_TRACK_LABEL, action.name) or action.name)

    if value_type == "EVENT":
        fc = _find_or_create_track_fcurve(action, path, 0, label)
        if key == "SWITCH":
            existing = _keypoint_at_frame_local(fc, frame)
            if existing is None:
                pid = _next_switch_payload_id(action, "")
                _insert_track_point(fc, frame, float(pid), 'CONSTANT')
            else:
                try:
                    existing.interpolation = 'CONSTANT'
                except Exception:
                    pass
        else:
            _insert_track_point(fc, frame, 1.0, 'CONSTANT')
    elif value_type in {"COLOR", "VECTOR4"}:
        try:
            values = list(obj[prop_name])
        except Exception:
            values = [1.0, 1.0, 1.0, 1.0] if value_type == "COLOR" else [0.0, 0.0, 0.0, 0.0]
        fill = 1.0 if value_type == "COLOR" else 0.0
        while len(values) < 4:
            values.append(fill)
        # BigWorld material Color and Vector4 tracks are both four-channel
        # curves. COLOR only changes the editor presentation, not storage.
        for index in range(4):
            fc = _find_or_create_track_fcurve(action, path, index, label)
            _insert_track_point(fc, frame, values[index], 'BEZIER')
    else:
        try:
            value = obj[prop_name]
        except Exception:
            value = _track_default_value(obj, key)
        interpolation = 'CONSTANT' if value_type == "BOOL" or mode in {"BOOL", "STEP"} else 'BEZIER'
        fc = _find_or_create_track_fcurve(action, path, 0, label)
        if value_type == "BOOL":
            value = 1.0 if bool(value) else 0.0
        _insert_track_point(fc, frame, float(value), interpolation)

    try:
        action.use_frame_range = False
    except Exception:
        pass
    return True


def _initialize_seq_value_track(obj, action, definition, scene):
    mode = str(definition.get("mode", "CURVE") or "CURVE").upper()
    if mode == "INTERVAL":
        return
    key = str(definition.get("key", "") or "").upper()
    _ensure_seq_value_property(obj, action, key, mode)
    # Version markers distinguish newly-authored values from the experimental
    # builds that stored Cone Angle in radians and Multiplier as a factor.
    if key == "CONE_ANGLE":
        action["wot_seq_cone_angle_degrees_v3"] = True
    elif key == "MULTIPLIER":
        action["wot_seq_multiplier_file_value_v4"] = True
    frame = float(getattr(scene, "frame_current", 1.0)) if scene else 1.0
    insert_seq_track_key(obj, action, frame)


def _track_fcurve(action, index=0):
    prop_name = str(action.get(PROP_SEQ_VALUE_PROP, "") or "") if action else ""
    if not prop_name:
        return None
    path = '["%s"]' % prop_name.replace('"', '\\"')
    try:
        return _action_fcurves(action).find(path, index=int(index))
    except Exception:
        pass
    for fc in _action_fcurves(action):
        try:
            if str(fc.data_path) == path and int(fc.array_index) == int(index):
                return fc
        except Exception:
            pass
    return None


def _selected_key_points(action):
    points = []
    if action is None:
        return points
    for fc in _action_fcurves(action):
        for kp in getattr(fc, "keyframe_points", ()):
            try:
                if bool(kp.select_control_point):
                    points.append((fc, kp))
            except Exception:
                pass
    return points


def _bool_key_state(action, frame=None):
    """Return (value, key_count, frame_label) for selected/current BOOL keys."""
    selected = _selected_key_points(action)
    if selected:
        values = [float(kp.co.y) >= 0.5 for _fc, kp in selected]
        frames = [float(kp.co.x) for _fc, kp in selected]
        return values[0], len(selected), frames[0]
    fc = _track_fcurve(action, 0)
    if fc is None:
        return False, 0, frame
    if frame is not None:
        for kp in getattr(fc, "keyframe_points", ()):
            if abs(float(kp.co.x) - float(frame)) <= 1.0e-5:
                return float(kp.co.y) >= 0.5, 1, float(kp.co.x)
    try:
        return float(fc.evaluate(float(frame or 0.0))) >= 0.5, 0, frame
    except Exception:
        return False, 0, frame


def _set_bool_keys(obj, action, frame, value):
    if obj is None or action is None:
        return False
    key = str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper()
    prop_name, _value_type = _ensure_seq_value_property(obj, action, key, "BOOL")
    path = '["%s"]' % prop_name.replace('"', '\\"')
    selected = _selected_key_points(action)
    targets = [kp for _fc, kp in selected]
    if targets:
        for kp in targets:
            kp.co.y = 1.0 if value else 0.0
            kp.interpolation = 'CONSTANT'
        for fc, _kp in selected:
            try:
                fc.update()
            except Exception:
                pass
    else:
        fc = _find_or_create_track_fcurve(action, path, 0, str(action.get(PROP_SEQ_TRACK_LABEL, action.name)))
        kp = _insert_track_point(fc, frame, 1.0 if value else 0.0, 'CONSTANT')
        try:
            kp.select_control_point = True
        except Exception:
            pass
    try:
        obj[prop_name] = bool(value)
    except Exception:
        pass
    _apply_seq_bound_value(obj, key, bool(value))
    return True


def _apply_seq_bound_value(obj, track_key, value):
    """Apply an authored SEQ parameter to the Blender object/data preview."""
    if obj is None:
        return
    key = str(track_key or "").upper()
    try:
        if key == "VISIBILITY":
            visible = bool(value)
            if bool(obj.get(PROP_SEQ_ROOT, False)):
                # Unified Editor Root visibility is intentionally *not* global
                # scene visibility.  It controls only the models materialized by
                # Root-level anim_processed resources.  Ordinary MODEL/LIGHT/
                # SOUND/PARTICLE members and nested SEQ resources are unaffected.
                targets = []
                for model in _root_animation_material_targets(obj):
                    targets.append(model)
                    targets.extend(getattr(model, "children_recursive", ()))
            else:
                targets = [obj]
                if seq_member_type(obj) == MEMBER_MODEL:
                    targets.extend(
                        child for child in getattr(obj, "children_recursive", ())
                        if getattr(child, "type", "") == 'MESH'
                    )
            seen = set()
            for target in targets:
                try:
                    ptr = int(target.as_pointer())
                except Exception:
                    ptr = id(target)
                if ptr in seen:
                    continue
                seen.add(ptr)
                try:
                    # Never animate the monitor-icon state. hide_viewport can
                    # remove the object from normal evaluation and made a model
                    # effectively one-way hidden in earlier test builds.
                    target.hide_viewport = False  # recover old scenes
                    target.hide_set(not visible)
                    target.hide_render = not visible
                except Exception:
                    pass
        elif key == "COLOR" and getattr(obj, "type", "") == 'LIGHT':
            vals = list(value) if isinstance(value, (list, tuple)) else [1.0, 1.0, 1.0, 1.0]
            while len(vals) < 4:
                vals.append(1.0)
            obj.data.color = (max(0.0, vals[0]), max(0.0, vals[1]), max(0.0, vals[2]))
            obj[PROP_SEQ_LIGHT_COLOR_ALPHA] = float(vals[3])
        elif key == "CONE_ANGLE" and getattr(obj, "type", "") == 'LIGHT':
            if getattr(obj.data, "type", "") == 'SPOT':
                # Authored/displayed in degrees; Blender RNA stores radians.
                obj.data.spot_size = max(1.0e-4, math.radians(float(value)))
        elif key == "OUTER_RADIUS" and getattr(obj, "type", "") == 'LIGHT':
            radius = max(0.0, float(value))
            if hasattr(obj.data, "cutoff_distance"):
                obj.data.cutoff_distance = radius
            if hasattr(obj.data, "use_custom_distance"):
                obj.data.use_custom_distance = True
            obj["wot_seq_outer_radius"] = radius
        elif key == "INNER_RADIUS" and getattr(obj, "type", "") == 'LIGHT':
            radius = max(0.0, float(value))
            if hasattr(obj.data, "shadow_soft_size"):
                obj.data.shadow_soft_size = radius
            obj["wot_seq_inner_radius"] = radius
        elif key == "MULTIPLIER" and getattr(obj, "type", "") == 'LIGHT':
            # Keep the authored value in BigWorld/.seq units.  For Blender
            # preview, convert it to a white-light radiant Power approximation.
            obj["wot_seq_multiplier"] = float(value)
            obj["wot_seq_lumens_preview"] = _bw_multiplier_to_lumens(value)
            obj.data.energy = _bw_multiplier_to_blender_power(value)
        elif key == "CAST_SHADOW" and getattr(obj, "type", "") == 'LIGHT':
            state = bool(value)
            obj[PROP_SEQ_CAST_SHADOW] = state
            if hasattr(obj.data, "use_shadow"):
                obj.data.use_shadow = state
        elif key == "LOD_SHIFT":
            obj[PROP_SEQ_LOD_SHIFT_VALUE] = float(value)
        elif key == "EMISSION" and seq_member_type(obj) == MEMBER_PARTICLE:
            # SEQ emission is a resource-level multiplier.  Keep it on the VFX
            # root without rewriting the imported .eff emitter schema itself.
            obj["wot_seq_emission"] = float(value)
        elif key == "VOLUME":
            obj["wot_seq_volume"] = float(value)
        elif key == "RTPC":
            obj["wot_seq_rtpc_value"] = float(value)
    except Exception:
        pass


def _evaluate_seq_property_action_at_frame(obj, action, frame):
    if obj is None or action is None:
        return
    key = str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper()
    mode = str(action.get(PROP_SEQ_TRACK_MODE, "CURVE") or "CURVE").upper()
    if mode == "INTERVAL":
        return
    prop_name, value_type = _ensure_seq_value_property(obj, action, key, mode)
    if value_type == "EVENT":
        fc = _track_fcurve(action, 0)
        count = 0
        if fc is not None:
            count = sum(1 for kp in fc.keyframe_points if float(kp.co.x) <= float(frame) + 1.0e-6)
        try:
            obj[PROP_SEQ_SWITCH_STATE] = bool(count % 2)
        except Exception:
            pass
        return
    if value_type in {"COLOR", "VECTOR4"}:
        try:
            vals = list(obj[prop_name])
        except Exception:
            if key == "MATERIAL_PARAM":
                mat = _seq_material_for_action(obj, action)
                item = _seq_material_action_item(action, mat) if mat is not None else None
                vals = list(_read_seq_material_node_value(mat, item)) if item is not None else []
            else:
                vals = list(_track_default_value(obj, key))
        fill = 1.0 if value_type == "COLOR" else 0.0
        while len(vals) < 4:
            vals.append(fill)
        for i in range(4):
            fc = _track_fcurve(action, i)
            if fc is not None:
                vals[i] = float(fc.evaluate(float(frame)))
        try:
            obj[prop_name] = vals[:4]
        except Exception:
            pass
        if key == "MATERIAL_PARAM":
            _apply_seq_material_value(obj, action, vals[:4])
        else:
            _apply_seq_bound_value(obj, key, vals[:4])
        return
    fc = _track_fcurve(action, 0)
    if fc is None:
        return
    value = float(fc.evaluate(float(frame)))
    if value_type == "BOOL":
        value = bool(value >= 0.5)
    try:
        obj[prop_name] = value
    except Exception:
        pass
    if key == "MATERIAL_PARAM":
        _apply_seq_material_value(obj, action, value)
    else:
        _apply_seq_bound_value(obj, key, value)


def _apply_runtime_seq_properties(obj):
    """Push runtime-composite custom-property values into Blender preview data."""
    for action in _iter_seq_track_actions(obj) or ():
        key = str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper()
        mode = str(action.get(PROP_SEQ_TRACK_MODE, "CURVE") or "CURVE").upper()
        if mode == "INTERVAL":
            continue
        prop_name = str(action.get(PROP_SEQ_VALUE_PROP, "") or "")
        value_type = str(action.get(PROP_SEQ_VALUE_TYPE, "") or "")
        if mode == "TOGGLE":
            continue
        if not prop_name or prop_name not in obj:
            continue
        try:
            value = obj[prop_name]
            if value_type in {"COLOR", "VECTOR4"}:
                value = list(value)
            if key == "MATERIAL_PARAM":
                _apply_seq_material_value(obj, action, value)
            else:
                _apply_seq_bound_value(obj, key, value)
        except Exception:
            pass

def _iter_nla_strips_recursive(strips):
    """Yield NLA strips including children temporarily wrapped in META strips.

    Blender's NLA transform operator can temporarily move selected strips under
    an internal ``Temp-Meta`` strip while G/S is modal.  SEQ editor maintenance
    must still regard those child strips as existing; otherwise every depsgraph
    update can mistake the Attach lane for an empty lane and manufacture a new
    interval block.
    """
    for strip in tuple(strips or ()):
        yield strip
        try:
            children = getattr(strip, "strips", None)
            if children is not None and len(children):
                yield from _iter_nla_strips_recursive(children)
        except Exception:
            pass


def _nla_track_has_temp_meta(track):
    if track is None:
        return False
    for strip in getattr(track, "strips", ()):
        try:
            if str(getattr(strip, "type", "") or "").upper() == "META" and str(getattr(strip, "name", "") or "").startswith("Temp-Meta"):
                return True
        except Exception:
            pass
    return False


def _scene_has_temp_nla_meta(scene):
    """True while Blender is performing a modal NLA strip transform."""
    if scene is None:
        return False
    for obj in getattr(scene, "objects", ()):
        ad = getattr(obj, "animation_data", None)
        if ad is None:
            continue
        for track in getattr(ad, "nla_tracks", ()):
            if _nla_track_has_temp_meta(track):
                return True
    return False


def _deselect_all_nla_strips(scene=None):
    """Clear NLA strip selection across all visible SEQ members.

    NLA selection is not scoped to the active object's lane.  Leaving an Attach
    strip selected on another SEQ member makes Blender move both blocks when the
    user presses G on the newly-focused one.
    """
    objects = getattr(scene, "objects", ()) if scene is not None else bpy.data.objects
    for candidate in objects:
        ad = getattr(candidate, "animation_data", None)
        if ad is None:
            continue
        for track in getattr(ad, "nla_tracks", ()):
            for strip in _iter_nla_strips_recursive(getattr(track, "strips", ())):
                try:
                    strip.select = False
                except Exception:
                    pass


def _attach_interval_actions(marker_action):
    """Return interval Actions belonging to an Attach source, strip or no strip."""
    if marker_action is None:
        return ()
    return tuple(
        action for action in bpy.data.actions
        if _is_attach_interval_action(action, marker_action)
    )


def _cleanup_attach_micro_artifacts(obj, marker_action):
    """Remove only the sub-frame ghost blocks created by the old Temp-Meta bug.

    Legitimate one-frame Attach intervals are preserved.  The bad builds made
    ~0.001-frame blocks while a real interval was being moved; those fragments
    have no useful frame in which they can evaluate.
    """
    track = _attach_nla_track(obj, marker_action, create=False)
    if track is None or _nla_track_has_temp_meta(track):
        return 0
    direct = [
        strip for strip in list(getattr(track, "strips", ()))
        if _is_attach_interval_action(getattr(strip, "action", None), marker_action)
    ]
    if len(direct) <= 1:
        return 0
    removed = 0
    for strip in direct:
        try:
            duration = float(strip.frame_end) - float(strip.frame_start)
        except Exception:
            continue
        if duration >= 0.01:
            continue
        action = getattr(strip, "action", None)
        try:
            track.strips.remove(strip)
            removed += 1
        except Exception:
            continue
        if action is not None:
            _safe_remove_action(action)
    return removed


def _is_attach_interval_action(action, marker_action=None):
    if action is None:
        return False
    try:
        parent_name = str(action.get(PROP_SEQ_INTERVAL_PARENT_ACTION, "") or "")
        if not parent_name or str(action.get(PROP_SEQ_INTERVAL_KIND, "") or "").upper() != "ATTACH":
            return False
        return marker_action is None or parent_name == marker_action.name
    except Exception:
        return False


def _attach_nla_track(obj, marker_action, create=False):
    if obj is None or marker_action is None or not hasattr(marker_action, "get"):
        return None
    obj.animation_data_create()
    ad = obj.animation_data
    label = str(marker_action.get(PROP_SEQ_TRACK_LABEL, "Attach") or "Attach")
    # Prefer tracks that already contain one of this marker's interval Actions.
    # Include children temporarily wrapped in Blender's internal Temp-Meta while
    # an NLA G/S transform is modal.
    for track in ad.nla_tracks:
        for strip in _iter_nla_strips_recursive(track.strips):
            if _is_attach_interval_action(getattr(strip, "action", None), marker_action):
                return track
    for track in ad.nla_tracks:
        if track.name == label:
            return track
    if not create:
        return None
    track = ad.nla_tracks.new()
    track.name = label
    track.mute = True  # editor surface only; runtime Attach is handled separately.
    track.is_solo = False
    return track


def _next_attach_interval_name(marker_action):
    base = "%s.Interval" % str(marker_action.name)
    if bpy.data.actions.get(base) is None:
        return base
    i = 1
    while bpy.data.actions.get("%s.%03d" % (base, i)) is not None:
        i += 1
    return "%s.%03d" % (base, i)


def _selected_attach_interval(obj, marker_action=None):
    if obj is None:
        return None, None
    markers = [marker_action] if marker_action is not None else list(_iter_seq_track_actions(obj, "ATTACH") or ())
    for marker in markers:
        if marker is None:
            continue
        track = _attach_nla_track(obj, marker, create=False)
        if track is None:
            continue
        for strip in _iter_nla_strips_recursive(track.strips):
            if _is_attach_interval_action(getattr(strip, "action", None), marker) and bool(getattr(strip, "select", False)):
                return strip, strip.action
    # Useful fallback when the NLA editor has no explicit strip selection yet.
    for marker in markers:
        if marker is None:
            continue
        track = _attach_nla_track(obj, marker, create=False)
        if track is None:
            continue
        for strip in _iter_nla_strips_recursive(track.strips):
            if _is_attach_interval_action(getattr(strip, "action", None), marker):
                return strip, strip.action
    return None, None


def _attach_strip_overlaps(track, start, end, ignore_strip=None):
    for strip in getattr(track, "strips", ()):
        if strip == ignore_strip:
            continue
        if not _is_attach_interval_action(getattr(strip, "action", None)):
            continue
        s = float(strip.frame_start)
        e = float(strip.frame_end)
        if float(start) < e - 1.0e-6 and float(end) > s + 1.0e-6:
            return strip
    return None


def add_attach_interval(obj, marker_action, scene, start_frame=None):
    """Create one non-overlapping Attach interval block in the NLA editor."""
    if obj is None or marker_action is None:
        raise ValueError("Attach animation source is missing")
    # First Attach block: capture the ordinary SEQ-root-local placement before
    # any interval can alter matrix_world.
    transform = _get_seq_transform_action(obj, create=False)
    if transform is None or not _action_has_keys(transform):
        _get_attach_static_basis(obj)
    track = _attach_nla_track(obj, marker_action, create=True)
    if _nla_track_has_temp_meta(track):
        raise ValueError("Finish the current NLA strip move/resize before adding another Attach block")
    root = find_seq_root(obj)
    rng = _seq_global_range(root, scene, create=False) if root is not None else None
    seq_start = float(rng[0]) if rng else float(getattr(scene, "frame_start", 1.0))
    seq_end = float(rng[1]) if rng else float(getattr(scene, "frame_end", seq_start + 1.0))
    start = float(getattr(scene, "frame_current", seq_start) if start_frame is None else start_frame)
    start = min(max(start, seq_start), max(seq_start, seq_end - 1.0e-3))

    # Default block length is one second, clipped to the next interval/global
    # end.  It is merely a visible authoring block; users can resize it freely.
    fps_base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
    fps = float(getattr(scene.render, "fps", 24.0) or 24.0) / fps_base
    end = min(seq_end, start + max(1.0, fps))

    # If the playhead is already inside an Attach block, place the new block
    # immediately after it instead of making the user hunt for a free frame.
    # Explicit free-frame placement is still honored exactly.
    existing_blocks = sorted(
        (st for st in getattr(track, "strips", ()) if _is_attach_interval_action(getattr(st, "action", None), marker_action)),
        key=lambda st: float(st.frame_start),
    )
    moved = True
    while moved:
        moved = False
        for existing in existing_blocks:
            es, ee = float(existing.frame_start), float(existing.frame_end)
            if es <= start < ee:
                start = ee
                end = min(seq_end, start + max(1.0, fps))
                moved = True
                break
    if start >= seq_end - 1.0e-6:
        raise ValueError("There is no free Attach interval after the current block")
    for existing in existing_blocks:
        es = float(existing.frame_start)
        if start < es < end:
            end = es
            break
    if end <= start + 1.0e-6:
        raise ValueError("There is no free Attach interval at this frame")

    interval = bpy.data.actions.new(_next_attach_interval_name(marker_action))
    interval[PROP_SEQ_ACTION_OWNER] = obj.name
    interval[PROP_SEQ_INTERVAL_PARENT_ACTION] = marker_action.name
    interval[PROP_SEQ_INTERVAL_KIND] = "ATTACH"
    interval[PROP_SEQ_ATTACH_PARENT] = "__ROOT__"
    interval[PROP_SEQ_ATTACH_NODE] = "__NONE__"
    interval.use_fake_user = True
    try:
        interval.use_frame_range = True
        interval.frame_start = 0.0
        interval.frame_end = 1.0
    except Exception:
        pass
    strip = track.strips.new("Attach", int(round(start)), interval)
    strip.name = "Attach"
    strip.frame_start = start
    strip.frame_end = end
    strip.mute = False
    strip.extrapolation = 'NOTHING'
    strip.blend_type = 'REPLACE'
    strip.influence = 1.0
    # Attach has no keep-world bind offset.  The target (object/bone) becomes
    # the member's local origin for the whole interval, so the member's own
    # seq_Transform is interpreted directly in target-local space.
    _clear_attach_bind(interval)
    # Select only the newly-created interval scene-wide.  NLA selections on
    # other SEQ members otherwise move together with this block.
    try:
        _deselect_all_nla_strips(scene)
        strip.select = True
    except Exception:
        pass
    return strip, interval


def _remove_attach_intervals(obj, marker_action):
    track = _attach_nla_track(obj, marker_action, create=False)
    actions = []
    if track is not None:
        for strip in list(track.strips):
            act = getattr(strip, "action", None)
            if _is_attach_interval_action(act, marker_action):
                if act is not None:
                    actions.append(act)
                try:
                    track.strips.remove(strip)
                except Exception:
                    pass
        if len(track.strips) == 0:
            try:
                obj.animation_data.nla_tracks.remove(track)
            except Exception:
                pass
    for act in actions:
        _safe_remove_action(act)

def _is_sound_interval_action(action, marker_action=None):
    if action is None:
        return False
    try:
        parent_name = str(action.get(PROP_SEQ_INTERVAL_PARENT_ACTION, "") or "")
        if not parent_name or str(action.get(PROP_SEQ_INTERVAL_KIND, "") or "").upper() != "SOUND":
            return False
        return marker_action is None or parent_name == marker_action.name
    except Exception:
        return False


def _sound_nla_track(obj, marker_action, create=False):
    if obj is None or marker_action is None or not hasattr(marker_action, "get"):
        return None
    obj.animation_data_create()
    ad = obj.animation_data
    label = str(marker_action.get(PROP_SEQ_TRACK_LABEL, "Sound") or "Sound")
    for track in ad.nla_tracks:
        for strip in _iter_nla_strips_recursive(track.strips):
            if _is_sound_interval_action(getattr(strip, "action", None), marker_action):
                return track
    for track in ad.nla_tracks:
        if track.name == label:
            return track
    if not create:
        return None
    track = ad.nla_tracks.new()
    track.name = label
    track.mute = True  # authoring surface only; audio preview is explicit.
    track.is_solo = False
    return track


def _next_sound_interval_name(marker_action):
    base = "%s.Interval" % str(marker_action.name)
    if bpy.data.actions.get(base) is None:
        return base
    i = 1
    while bpy.data.actions.get("%s.%03d" % (base, i)) is not None:
        i += 1
    return "%s.%03d" % (base, i)


def _sound_interval_actions(marker_action):
    if marker_action is None:
        return ()
    out = []
    for action in bpy.data.actions:
        if _is_sound_interval_action(action, marker_action):
            out.append(action)
    return tuple(out)


def _selected_sound_interval(obj, marker_action=None):
    if obj is None:
        return None, None
    markers = [marker_action] if marker_action is not None else list(_iter_seq_track_actions(obj, "SOUND") or ())
    for marker in markers:
        if marker is None:
            continue
        track = _sound_nla_track(obj, marker, create=False)
        if track is None:
            continue
        for strip in _iter_nla_strips_recursive(track.strips):
            if _is_sound_interval_action(getattr(strip, "action", None), marker) and bool(getattr(strip, "select", False)):
                return strip, strip.action
    for marker in markers:
        if marker is None:
            continue
        track = _sound_nla_track(obj, marker, create=False)
        if track is None:
            continue
        for strip in _iter_nla_strips_recursive(track.strips):
            if _is_sound_interval_action(getattr(strip, "action", None), marker):
                return strip, strip.action
    return None, None


def add_sound_interval(obj, marker_action, scene, start_frame=None, event_name=""):
    """Create one visible Sound event block. Different Sound sources may overlap."""
    if obj is None or marker_action is None:
        raise ValueError("Sound animation source is missing")
    track = _sound_nla_track(obj, marker_action, create=True)
    if _nla_track_has_temp_meta(track):
        raise ValueError("Finish the current NLA strip move/resize before adding another Sound block")
    root = find_seq_root(obj)
    rng = _seq_global_range(root, scene, create=False) if root is not None else None
    seq_start = float(rng[0]) if rng else float(getattr(scene, "frame_start", 1.0))
    seq_end = float(rng[1]) if rng else float(getattr(scene, "frame_end", seq_start + 1.0))
    start = float(getattr(scene, "frame_current", seq_start) if start_frame is None else start_frame)
    # Creating a Sound source while the playhead is outside the SEQ range must
    # not produce a 0.001-frame sliver at the end. Start at the sequence start
    # instead; the block can then be moved/resized normally.
    if start < seq_start or start >= seq_end:
        start = seq_start
    fps_base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
    fps = float(getattr(scene.render, "fps", 24.0) or 24.0) / fps_base
    # Unified Editor commonly exposes a 3-second authoring block. It remains
    # freely resizable and does not imply the Wwise media's natural duration.
    end = min(seq_end, start + max(1.0, fps * 3.0))
    if end <= start + 1.0e-6:
        end = min(seq_end, start + 1.0)

    interval = bpy.data.actions.new(_next_sound_interval_name(marker_action))
    interval[PROP_SEQ_ACTION_OWNER] = obj.name
    interval[PROP_SEQ_INTERVAL_PARENT_ACTION] = marker_action.name
    interval[PROP_SEQ_INTERVAL_KIND] = "SOUND"
    ev = str(event_name or marker_action.get(PROP_SEQ_TRACK_INSTANCE, "") or "").strip()
    interval[PROP_SEQ_SOUND_EVENT] = ev
    interval[PROP_SEQ_SOUND_FADE] = 0.0
    interval[PROP_SEQ_SOUND_FADE_CURVE] = "LINEAR"
    interval[PROP_SEQ_SOUND_PLAY_TYPE] = "PLAY_TILL_END"
    interval.use_fake_user = True
    try:
        interval.use_frame_range = True
        interval.frame_start = 0.0
        interval.frame_end = 1.0
    except Exception:
        pass
    strip = track.strips.new(ev or "Sound", int(round(start)), interval)
    strip.name = ev or "Sound"
    strip.frame_start = start
    strip.frame_end = end
    strip.mute = False
    strip.extrapolation = 'NOTHING'
    strip.blend_type = 'REPLACE'
    strip.influence = 1.0
    try:
        _deselect_all_nla_strips(scene)
        strip.select = True
    except Exception:
        pass
    return strip, interval


def _remove_sound_intervals(obj, marker_action):
    track = _sound_nla_track(obj, marker_action, create=False)
    actions = []
    if track is not None:
        for strip in list(track.strips):
            act = getattr(strip, "action", None)
            if _is_sound_interval_action(act, marker_action):
                if act is not None:
                    actions.append(act)
                try:
                    track.strips.remove(strip)
                except Exception:
                    pass
        if len(track.strips) == 0:
            try:
                obj.animation_data.nla_tracks.remove(track)
            except Exception:
                pass
    for act in actions:
        _safe_remove_action(act)


def _is_nested_seq_action(action, model=None, root=None):
    if action is None:
        return False
    try:
        if str(action.get(PROP_SEQ_ACTION_TYPE, "") or "").upper() != "NESTED_SEQ":
            return False
        if model is not None and str(action.get(PROP_SEQ_ACTION_OWNER, "") or "") != model.name:
            return False
        if root is not None and str(action.get(PROP_SEQ_NESTED_ROOT, "") or "") not in {"", root.name}:
            return False
        return True
    except Exception:
        return False


def _nested_seq_root_from_action(action):
    if not _is_nested_seq_action(action):
        return None
    try:
        name = str(action.get(PROP_SEQ_NESTED_ROOT, "") or "")
    except Exception:
        name = ""
    root = bpy.data.objects.get(name) if name else None
    if root is not None:
        try:
            if bool(root.get(PROP_SEQ_ROOT, False)):
                return root
        except Exception:
            pass
    owner = bpy.data.objects.get(str(action.get(PROP_SEQ_ACTION_OWNER, "") or ""))
    if owner is not None:
        for candidate in _nested_seq_roots_for_model(owner):
            try:
                if str(candidate.get(PROP_SEQ_NESTED_ACTION, "") or "") == action.name:
                    return candidate
            except Exception:
                pass
    return None


def _nested_seq_duration_frames(root, scene=None):
    """Intrinsic local duration of the child SEQ resource."""
    rng = _seq_global_range(root, scene, create=False) if root is not None else None
    if rng is None:
        return 1.0
    return max(1.0e-3, float(rng[1]) - float(rng[0]))


def _nested_seq_action_for_root(root, create=False, scene=None):
    model = _nested_seq_parent_model(root)
    if root is None or model is None:
        return None
    try:
        name = str(root.get(PROP_SEQ_NESTED_ACTION, "") or "")
    except Exception:
        name = ""
    action = bpy.data.actions.get(name) if name else None
    if not _is_nested_seq_action(action, model=model):
        action = None
    if action is None:
        for candidate in bpy.data.actions:
            if _is_nested_seq_action(candidate, model=model, root=root):
                action = candidate
                break
    if action is None and create:
        base = "seq_ChildSEQ - %s" % str(root.get(PROP_SEQ_NAME, root.name) or root.name)
        name = base
        i = 1
        while bpy.data.actions.get(name) is not None:
            name = "%s.%03d" % (base, i)
            i += 1
        action = bpy.data.actions.new(name)
        action[PROP_SEQ_ACTION_TYPE] = "NESTED_SEQ"
        action[PROP_SEQ_ACTION_OWNER] = model.name
        action[PROP_SEQ_TRACK_KEY] = "NESTED_SEQ"
        action[PROP_SEQ_TRACK_LABEL] = "Child SEQ: %s" % str(root.get(PROP_SEQ_NAME, root.name) or root.name)
        action[PROP_SEQ_TRACK_MODE] = "INTERVAL"
        action[PROP_SEQ_TRACK_MEMBER] = MEMBER_MODEL
        action[PROP_SEQ_NESTED_ROOT] = root.name
        action[PROP_SEQ_NESTED_VALID_DURATION] = _nested_seq_duration_frames(root, scene)
        action[PROP_SEQ_NESTED_SPEED] = 1.0
        action.use_fake_user = True
        try:
            root[PROP_SEQ_NESTED_ACTION] = action.name
        except Exception:
            pass
    if action is not None:
        # The Action range describes the child resource itself.  The NLA strip
        # length is a separate parent-time playback window and may be shorter.
        resource_duration = _nested_seq_duration_frames(root, scene)
        try:
            root[PROP_SEQ_NESTED] = True
            root[PROP_SEQ_NESTED_PARENT_MODEL] = model.name
            action.use_frame_range = True
            action.frame_start = 0.0
            action.frame_end = resource_duration
            action[PROP_SEQ_NESTED_ROOT] = root.name
            action[PROP_SEQ_ACTION_OWNER] = model.name
            root[PROP_SEQ_NESTED_ACTION] = action.name
            if PROP_SEQ_NESTED_VALID_DURATION not in action:
                action[PROP_SEQ_NESTED_VALID_DURATION] = resource_duration
            if PROP_SEQ_NESTED_SPEED not in action:
                action[PROP_SEQ_NESTED_SPEED] = 1.0
        except Exception:
            pass
    return action


def _nested_seq_placement_duration_frames(root, scene=None):
    action = _nested_seq_action_for_root(root, create=False, scene=scene)
    if action is not None:
        try:
            value = float(action.get(PROP_SEQ_NESTED_VALID_DURATION, 0.0) or 0.0)
            if value > 1.0e-6:
                return value
        except Exception:
            pass
    return _nested_seq_duration_frames(root, scene)


def _nested_seq_nla_track(model, create=False):
    if model is None:
        return None
    if create:
        model.animation_data_create()
    ad = getattr(model, "animation_data", None)
    if ad is None:
        return None
    track = next((t for t in ad.nla_tracks if t.name == SEQ_NESTED_NLA_TRACK), None)
    if track is None:
        for candidate in ad.nla_tracks:
            if any(_is_nested_seq_action(getattr(st, "action", None), model=model) for st in _iter_nla_strips_recursive(candidate.strips)):
                track = candidate
                break
    if track is None and create:
        track = ad.nla_tracks.new()
        track.name = SEQ_NESTED_NLA_TRACK
    if track is not None:
        try:
            track.name = SEQ_NESTED_NLA_TRACK
            track.mute = True  # authoring/timing surface only
            track.is_solo = False
        except Exception:
            pass
    return track


def _nested_seq_lane_items(model, scene=None):
    """Return ``(root, action, strip)`` tuples for one MODEL child-SEQ lane."""
    if model is None:
        return []
    track = _nested_seq_nla_track(model, create=False)
    strips_by_action = {}
    if track is not None:
        for strip in _iter_nla_strips_recursive(getattr(track, "strips", ())):
            action = getattr(strip, "action", None)
            if _is_nested_seq_action(action, model=model):
                strips_by_action[action] = strip
    out = []
    for root in _nested_seq_roots_for_model(model):
        action = _nested_seq_action_for_root(root, create=False, scene=scene)
        if action is not None:
            out.append((root, action, strips_by_action.get(action)))
    return out


def _nested_seq_overlap(model, start, end, ignore_action=None):
    """Return the first child-SEQ strip overlapping ``[start,end)``."""
    track = _nested_seq_nla_track(model, create=False)
    if track is None:
        return None
    for strip in _iter_nla_strips_recursive(getattr(track, "strips", ())):
        action = getattr(strip, "action", None)
        if not _is_nested_seq_action(action, model=model) or action == ignore_action:
            continue
        s = float(strip.frame_start)
        e = float(strip.frame_end)
        if float(start) < e - 1.0e-6 and float(end) > s + 1.0e-6:
            return strip
    return None


def _find_nested_seq_free_start(model, duration, desired_start, ignore_action=None):
    """Find a non-overlapping parent-time start nearest/after ``desired_start``.

    Child SEQ clips have fixed resource length, therefore unlike Attach they
    cannot be shortened to fit a gap.  Prefer the requested playhead position,
    then the first free gap after it; if none exists, use the closest free gap
    before it.  The parent SEQ duration does not silently resize here.
    """
    duration = max(1.0e-3, float(duration))
    desired = float(desired_start)
    track = _nested_seq_nla_track(model, create=False)
    blocks = []
    if track is not None:
        for strip in _iter_nla_strips_recursive(getattr(track, "strips", ())):
            action = getattr(strip, "action", None)
            if not _is_nested_seq_action(action, model=model) or action == ignore_action:
                continue
            blocks.append((float(strip.frame_start), float(strip.frame_end)))
    blocks.sort()
    if not blocks:
        return desired

    def free_at(start):
        end = start + duration
        return all(not (start < be - 1.0e-6 and end > bs + 1.0e-6) for bs, be in blocks)

    if free_at(desired):
        return desired

    cursor = desired
    for bs, be in blocks:
        if be <= cursor + 1.0e-6:
            continue
        if cursor + duration <= bs + 1.0e-6:
            return cursor
        cursor = max(cursor, be)
    if free_at(cursor):
        return cursor

    # Search backwards through gaps and choose the latest placement not after
    # the desired playhead.  Negative frames are legal Blender authoring data.
    cursor_end = desired
    for bs, be in reversed(blocks):
        if bs >= cursor_end - 1.0e-6:
            continue
        candidate = min(desired, cursor_end) - duration
        if candidate >= be - 1.0e-6 and free_at(candidate):
            return candidate
        cursor_end = min(cursor_end, bs)
    candidate = cursor_end - duration
    return candidate if free_at(candidate) else cursor


def _enforce_nested_seq_strip_length(model, root, strip=None, scene=None):
    """Validate one child-SEQ parent-time window without forcing resource length.

    The NLA strip is only an authoring/timing surface.  Its current length is the
    parent ``sequence/frame/duration`` and is intentionally allowed to be shorter
    than the child resource.  Move/resize is accepted only when it does not
    overlap another sequence frame in the same MODEL sequence lane.
    """
    if model is None or root is None:
        return None
    action = _nested_seq_action_for_root(root, create=False, scene=scene)
    if action is None:
        return None
    if strip is None:
        track = _nested_seq_nla_track(model, create=False)
        if track is not None:
            strip = next((st for st in _iter_nla_strips_recursive(track.strips)
                          if getattr(st, "action", None) == action), None)
    if strip is None:
        return None

    try:
        requested_start = float(strip.frame_start)
        requested_end = float(strip.frame_end)
    except Exception:
        return strip
    requested_duration = max(1.0e-3, requested_end - requested_start)
    previous_start = float(action.get(PROP_SEQ_NESTED_VALID_START, requested_start) or requested_start)
    previous_duration = float(action.get(PROP_SEQ_NESTED_VALID_DURATION, requested_duration) or requested_duration)
    previous_duration = max(1.0e-3, previous_duration)

    overlap = _nested_seq_overlap(
        model, requested_start, requested_start + requested_duration,
        ignore_action=action,
    )
    if overlap is not None:
        # Reject the modal edit atomically: keep both the last valid position and
        # the last valid duration.  This mirrors Unified Editor's one-active-
        # sequence-frame rule without silently stretching another resource.
        requested_start = previous_start
        requested_duration = previous_duration
        if _nested_seq_overlap(
                model, requested_start, requested_start + requested_duration,
                ignore_action=action) is not None:
            requested_start = _find_nested_seq_free_start(
                model, requested_duration, requested_start, ignore_action=action)
        try:
            strip.frame_start = requested_start
            strip.frame_end = requested_start + requested_duration
        except Exception:
            pass

    try:
        action[PROP_SEQ_NESTED_VALID_START] = float(requested_start)
        action[PROP_SEQ_NESTED_VALID_DURATION] = float(requested_duration)
        strip.name = str(root.get(PROP_SEQ_NAME, root.name) or root.name)
        strip.extrapolation = 'NOTHING'
        strip.blend_type = 'REPLACE'
        strip.mute = False
        # NLA scale is visual metadata only for this muted timing lane.  Never
        # reinterpret it as child SEQ speed; speed has its own source field.
        if PROP_SEQ_NESTED_SPEED not in action:
            action[PROP_SEQ_NESTED_SPEED] = 1.0
    except Exception:
        pass
    return strip


def _nested_seq_strip(model, root=None, create=False, scene=None, start_frame=None,
                      duration_frames=None, speed=None):
    if model is None:
        return None
    if root is None:
        roots = _nested_seq_roots_for_model(model)
        root = roots[0] if len(roots) == 1 else None
    if root is None:
        return None
    action = _nested_seq_action_for_root(root, create=create, scene=scene)
    if action is None:
        return None
    track = _nested_seq_nla_track(model, create=create)
    if track is None:
        return None
    strip = next((st for st in _iter_nla_strips_recursive(track.strips)
                  if getattr(st, "action", None) == action), None)
    if strip is None and create:
        if start_frame is None:
            start_frame = float(getattr(scene, "frame_current", 1.0)) if scene is not None else 1.0
        duration = float(duration_frames) if duration_frames is not None else _nested_seq_placement_duration_frames(root, scene)
        duration = max(1.0e-3, duration)
        start_frame = _find_nested_seq_free_start(model, duration, float(start_frame), ignore_action=action)
        try:
            strip = track.strips.new(SEQ_NESTED_NLA_STRIP, int(round(float(start_frame))), action)
            strip.frame_start = float(start_frame)
            strip.frame_end = float(start_frame) + duration
            action[PROP_SEQ_NESTED_VALID_START] = float(start_frame)
            action[PROP_SEQ_NESTED_VALID_DURATION] = float(duration)
            if speed is not None:
                action[PROP_SEQ_NESTED_SPEED] = float(speed)
        except Exception:
            strip = None
        try:
            _deselect_all_nla_strips(scene)
            if strip is not None:
                strip.select = True
        except Exception:
            pass
    elif strip is not None:
        try:
            if duration_frames is not None:
                duration = max(1.0e-3, float(duration_frames))
                strip.frame_end = float(strip.frame_start) + duration
                action[PROP_SEQ_NESTED_VALID_DURATION] = duration
            if speed is not None:
                action[PROP_SEQ_NESTED_SPEED] = float(speed)
        except Exception:
            pass
    return _enforce_nested_seq_strip_length(model, root, strip=strip, scene=scene) if strip is not None else None


def _sync_nested_seq_placement(root, scene=None):
    model = _nested_seq_parent_model(root)
    if model is None:
        return None
    return _nested_seq_strip(model, root, create=False, scene=scene)


def _sync_all_nested_seq_strips(scene):
    if scene is None or _scene_has_temp_nla_meta(scene):
        return
    for model in getattr(scene, "objects", ()):
        if not is_seq_member(model) or seq_member_type(model) != MEMBER_MODEL:
            continue
        for root in _nested_seq_roots_for_model(model):
            _sync_nested_seq_placement(root, scene)


def _seq_root_parent_root(root):
    model = _nested_seq_parent_model(root)
    return find_seq_root(model) if model is not None else None


def _seq_root_is_descendant_of(root, ancestor):
    if root is None or ancestor is None:
        return False
    cur = root
    seen = set()
    while cur is not None:
        if cur is ancestor:
            return True
        try:
            key = int(cur.as_pointer())
        except Exception:
            key = id(cur)
        if key in seen:
            break
        seen.add(key)
        cur = _seq_root_parent_root(cur) if is_nested_seq_root(cur) else None
    return False


def _seq_root_local_to_ancestor_frame(root, local_frame, ancestor, scene=None):
    """Lift ``root`` local time through placement windows up to ``ancestor``."""
    cur = root
    frame = float(local_frame)
    seen = set()
    while cur is not None and cur is not ancestor:
        try:
            key = int(cur.as_pointer())
        except Exception:
            key = id(cur)
        if key in seen or not is_nested_seq_root(cur):
            return None
        seen.add(key)
        model = _nested_seq_parent_model(cur)
        parent_root = find_seq_root(model) if model is not None else None
        strip = _nested_seq_strip(model, cur, create=False, scene=scene) if model is not None else None
        action = _nested_seq_action_for_root(cur, create=False, scene=scene)
        if parent_root is None or strip is None or action is None:
            return None
        rng = _seq_global_range(cur, scene, create=False) or (0.0, 1.0)
        speed = float(action.get(PROP_SEQ_NESTED_SPEED, 1.0) or 1.0)
        if abs(speed) <= 1.0e-9:
            speed = 1.0
        frame = float(strip.frame_start) + (frame - float(rng[0])) / speed
        cur = parent_root
    return frame if cur is ancestor else None


def _seq_root_local_frame(root, scene_frame, scene=None, preview_root=None, _seen=None):
    """Map the current preview timeline into one SEQ resource's local time.

    ``preview_root`` is the resource currently selected by the user.  Selecting
    a nested SEQ intentionally makes its own 0..duration range the Scene range,
    so that resource must behave as the temporary time origin instead of being
    forced through its parent placement offset.
    """
    if root is None or not bool(root.get(PROP_SEQ_ROOT, False)):
        return float(scene_frame), False
    if _seen is None:
        _seen = set()
    try:
        key = int(root.as_pointer())
    except Exception:
        key = id(root)
    if key in _seen:
        return float(scene_frame), False
    _seen.add(key)

    local_range = _seq_global_range(root, scene, create=False)
    local_start, local_end = local_range if local_range is not None else (0.0, 1.0)
    if preview_root is not None and root is not preview_root and _seq_root_is_descendant_of(preview_root, root):
        lifted = _seq_root_local_to_ancestor_frame(preview_root, scene_frame, root, scene)
        if lifted is not None:
            active = (float(lifted) >= float(local_start) - 1.0e-6 and float(lifted) <= float(local_end) + 1.0e-6)
            return float(lifted), active
    if root is preview_root or not is_nested_seq_root(root):
        frame = float(scene_frame)
        active = (frame >= float(local_start) - 1.0e-6 and frame <= float(local_end) + 1.0e-6)
        return frame, active

    # While editing one nested resource, sibling/ancestor nested placements do
    # not share its local clock.  Hide unrelated nested resources instead of
    # accidentally activating them at the same numeric frame.
    if preview_root is not None and is_nested_seq_root(preview_root) and not _seq_root_is_descendant_of(root, preview_root):
        return float(local_start), False

    model = _nested_seq_parent_model(root)
    parent_root = find_seq_root(model) if model is not None else None
    if parent_root is None or parent_root is root:
        return float(local_start), False
    parent_frame, parent_active = _seq_root_local_frame(parent_root, scene_frame, scene, preview_root, _seen)
    if not parent_active:
        return float(local_start), False
    strip = _nested_seq_strip(model, root, create=False, scene=scene)
    action = _nested_seq_action_for_root(root, create=False, scene=scene)
    if strip is None or action is None:
        return float(local_start), False
    start = float(strip.frame_start)
    end = float(strip.frame_end)
    if not (start - 1.0e-6 <= float(parent_frame) < end - 1.0e-6):
        return float(local_start), False
    speed = float(action.get(PROP_SEQ_NESTED_SPEED, 1.0) or 1.0)
    if abs(speed) <= 1.0e-9:
        speed = 1.0
    child_frame = float(local_start) + (float(parent_frame) - start) * speed
    if speed >= 0.0:
        intrinsic = child_frame <= float(local_end) + 1.0e-6
    else:
        intrinsic = child_frame >= float(local_start) - 1.0e-6
    return child_frame, bool(intrinsic)


def _seq_root_local_to_scene_frame(root, local_frame, scene=None, preview_root=None, _seen=None):
    """Inverse mapping used when temporarily retiming internal animation NLA."""
    if root is None or not bool(root.get(PROP_SEQ_ROOT, False)):
        return float(local_frame)
    if root is preview_root or not is_nested_seq_root(root):
        return float(local_frame)
    if _seen is None:
        _seen = set()
    try:
        key = int(root.as_pointer())
    except Exception:
        key = id(root)
    if key in _seen:
        return float(local_frame)
    _seen.add(key)
    model = _nested_seq_parent_model(root)
    parent_root = find_seq_root(model) if model is not None else None
    strip = _nested_seq_strip(model, root, create=False, scene=scene) if model is not None else None
    action = _nested_seq_action_for_root(root, create=False, scene=scene)
    if parent_root is None or strip is None or action is None:
        return float(local_frame)
    rng = _seq_global_range(root, scene, create=False) or (0.0, 1.0)
    child_start = float(rng[0])
    speed = float(action.get(PROP_SEQ_NESTED_SPEED, 1.0) or 1.0)
    if abs(speed) <= 1.0e-9:
        speed = 1.0
    parent_local = float(strip.frame_start) + (float(local_frame) - child_start) / speed
    return _seq_root_local_to_scene_frame(parent_root, parent_local, scene, preview_root, _seen)


def _seq_member_frame(obj, scene_frame, scene=None, preview_root=None):
    root = find_seq_root(obj)
    if root is None:
        return float(scene_frame), False
    return _seq_root_local_frame(root, scene_frame, scene, preview_root)


def _set_seq_interval_activity(obj, active):
    """Hide a resource outside its owning nested-SEQ placement window."""
    if obj is None:
        return
    state = bool(active)
    try:
        obj[PROP_SEQ_INTERVAL_ACTIVE] = state
    except Exception:
        pass
    targets = [obj]
    # Model resources and the special SEQ Root animation target own geometry
    # below them.  Visibility of the interval is a resource lifetime gate, so it
    # must affect that complete representation, not only the Armature icon.
    if seq_member_type(obj) == MEMBER_MODEL or bool(obj.get(PROP_SEQ_ROOT, False)):
        try:
            targets.extend(list(obj.children_recursive))
        except Exception:
            pass
    seen = set()
    owner_root = find_seq_root(obj)
    for target in targets:
        try:
            ptr = int(target.as_pointer())
        except Exception:
            ptr = id(target)
        if ptr in seen:
            continue
        seen.add(ptr)
        # Never cross into another nested SEQ resource while activating a parent
        # MODEL/root.  ``children_recursive`` is flat, so comparing the nearest
        # owning SEQ root is the reliable subtree boundary.
        if target is not obj and find_seq_root(target) is not owner_root:
            continue
        try:
            target.hide_set(not state)
            target.hide_render = not state
        except Exception:
            pass

def _sync_internal_seq_animation_timing(scene, preview_root=None):
    """Evaluate Root-level anim_processed instance timing without baking keys.

    The instance window belongs to the SEQ Root, while the compiled Action keeps
    its own source duration.  A short window truncates the pose and HOLDs the cut
    pose afterwards; a long window lets the source finish at native/specified
    speed and HOLDs the final pose for the rest of the window.  The model itself
    remains visible outside the window, exactly like Unified Editor.
    """
    if scene is None:
        return
    fps_base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
    fps = float(getattr(scene.render, "fps", 24.0) or 24.0) / fps_base
    if fps <= 0.0:
        fps = 24.0

    for root in getattr(scene, "objects", ()):
        try:
            if not bool(root.get(PROP_SEQ_ROOT, False)):
                continue
        except Exception:
            continue
        for marker in _iter_root_animation_markers(root):
            target = _root_animation_target(marker)
            action = _root_animation_action(marker)
            if target is None or action is None:
                continue
            lane = _seq_model_animation_track(target)
            if lane is None:
                continue
            strip = next((st for st in getattr(lane, "strips", ()) if getattr(st, "action", None) == action), None)
            if strip is None:
                continue

            local_start, local_window_end = _root_animation_local_range(marker, root)
            try:
                speed = float(marker.get(PROP_SEQ_ROOT_ANIM_SPEED, 1.0) or 1.0)
            except Exception:
                speed = 1.0
            if speed <= 1.0e-8:
                speed = 1.0e-8

            try:
                action_bounds = tuple(float(v) for v in action.frame_range)
            except Exception:
                action_bounds = (0.0, 1.0)
            try:
                src_start = float(marker.get(PROP_SEQ_ROOT_ANIM_CLIP_START, action_bounds[0]) or action_bounds[0])
            except Exception:
                src_start = action_bounds[0]
            try:
                src_end = float(marker.get(PROP_SEQ_ROOT_ANIM_CLIP_END, action_bounds[1]) or action_bounds[1])
            except Exception:
                src_end = action_bounds[1]
            if src_end <= src_start + 1.0e-6:
                src_start, src_end = action_bounds
            if src_end <= src_start + 1.0e-6:
                src_end = src_start + 1.0

            requested_window = max(1.0e-3, float(local_window_end) - float(local_start))
            source_span = max(1.0e-6, src_end - src_start)
            # Number of source frames that can advance before either the authored
            # instance window or the source clip itself ends.
            source_advance = min(source_span, requested_window * speed)
            effective_src_end = src_start + source_advance
            local_anim_end = local_start + source_advance / speed

            mapped_start = _seq_root_local_to_scene_frame(root, local_start, scene, preview_root)
            mapped_end = _seq_root_local_to_scene_frame(root, local_anim_end, scene, preview_root)
            if mapped_end <= mapped_start + 1.0e-6:
                mapped_end = mapped_start + 1.0e-3

            try:
                # Set source clipping before destination timing; Blender derives
                # strip.scale from the two spans, so preserve exactly the desired
                # speed/time mapping instead of stretching the animation to fill
                # the whole authoring window.
                strip.action_frame_start = float(src_start)
                strip.action_frame_end = float(effective_src_end)
                strip.frame_start = float(mapped_start)
                strip.frame_end = float(mapped_end)
                strip.extrapolation = 'HOLD_FORWARD'
                strip.blend_type = 'REPLACE'
                strip.influence = 1.0
                strip.mute = False
                lane.mute = False
                target.animation_data_create()
                target.animation_data.use_nla = True
                target.animation_data.action = None
                marker[PROP_SEQ_ROOT_ANIM_START] = float(local_start)
                marker[PROP_SEQ_ROOT_ANIM_END] = float(local_window_end)
                marker[PROP_SEQ_ROOT_ANIM_SPEED] = float(speed)
            except Exception:
                pass


def _focused_root_animation_marker(root):
    """Return the Root anim_processed marker owning the selected timing strip."""
    if root is None:
        return None
    try:
        if not bool(root.get(PROP_SEQ_ROOT, False)):
            return None
    except Exception:
        return None
    ad = getattr(root, "animation_data", None)
    if ad is None:
        return None
    for track in getattr(ad, "nla_tracks", ()):
        for strip in _iter_nla_strips_recursive(getattr(track, "strips", ())):
            if not bool(getattr(strip, "select", False)):
                continue
            action = getattr(strip, "action", None)
            if action is None:
                continue
            try:
                if str(action.get(PROP_SEQ_ACTION_TYPE, "") or "") != "ROOT_ANIM_INTERVAL":
                    continue
                marker_name = str(action.get(PROP_SEQ_ROOT_ANIM_TARGET, "") or "")
            except Exception:
                continue
            marker = bpy.data.objects.get(marker_name) if marker_name else None
            if marker is not None and _is_root_animation_marker_for(root, marker):
                return marker
    return None


def _focused_interval_marker(obj):
    """Resolve which interval source the NLA editor is currently editing."""
    if obj is None:
        return None
    # First trust an actually selected interval strip, so clicking a lane updates
    # the side panel even without using the arrow button again.
    ad = getattr(obj, "animation_data", None)
    if ad is not None:
        for track in getattr(ad, "nla_tracks", ()):
            for strip in _iter_nla_strips_recursive(track.strips):
                if not bool(getattr(strip, "select", False)):
                    continue
                interval = getattr(strip, "action", None)
                if interval is None:
                    continue
                if _is_nested_seq_action(interval, model=obj):
                    return interval
                parent = str(interval.get(PROP_SEQ_INTERVAL_PARENT_ACTION, "") or "") if hasattr(interval, "get") else ""
                marker = bpy.data.actions.get(parent) if parent else None
                if marker is not None:
                    return marker
    name = str(obj.get(PROP_SEQ_NLA_EDIT_ACTION, "") or "")
    marker = bpy.data.actions.get(name) if name else None
    if marker is not None:
        try:
            if str(marker.get(PROP_SEQ_ACTION_OWNER, "") or "") == obj.name and str(marker.get(PROP_SEQ_TRACK_MODE, "") or "").upper() == "INTERVAL":
                return marker
        except Exception:
            pass
    return None

def create_seq_animation_track(obj, track_key, scene, instance_name=""):
    """Create one independent editor source animation for a SEQ member."""
    if not is_seq_member(obj):
        raise ValueError("Active object is not a first-level WoT SEQ member")
    member = seq_member_type(obj)
    definition = _seq_track_def(member, track_key)
    if definition is None:
        raise ValueError("%s animation is not valid for SEQ %s" % (track_key, member.title()))
    if not definition.get("multi") and _seq_track_exists(obj, definition["key"]):
        raise ValueError("%s already exists on %s" % (definition["label"], obj.name))

    action = bpy.data.actions.new(_next_seq_track_action_name(definition["key"]))
    instance = str(instance_name or "").strip()
    label = definition["label"]
    if definition.get("multi") and instance:
        label = "%s: %s" % (label, instance)
    action[PROP_SEQ_ACTION_TYPE] = definition["key"]
    action[PROP_SEQ_ACTION_OWNER] = obj.name
    action[PROP_SEQ_TRACK_KEY] = definition["key"]
    action[PROP_SEQ_TRACK_LABEL] = label
    action[PROP_SEQ_TRACK_MODE] = definition["mode"]
    action[PROP_SEQ_TRACK_MEMBER] = member
    action[PROP_SEQ_TRACK_INSTANCE] = instance
    action[PROP_SEQ_TRACK_MULTI] = bool(definition.get("multi"))
    action.use_fake_user = True

    mode = str(definition.get("mode", "CURVE") or "CURVE").upper()
    if definition["key"] == "ATTACH":
        # One Attach source, many non-overlapping interval blocks.
        add_attach_interval(obj, action, scene)
    elif definition["key"] == "SOUND":
        # Each Sound source owns a visible interval block. Multiple Sound
        # sources may overlap because each lives on its own NLA lane.
        add_sound_interval(obj, action, scene, event_name=instance)
    else:
        # CURVE/BOOL/TOGGLE sources are real Actions immediately; opening the
        # editor never produces an empty channel.
        _initialize_seq_value_track(obj, action, definition, scene)
    return action


def remove_seq_animation_track(obj, action):
    if obj is None or action is None:
        return False
    try:
        if str(action.get(PROP_SEQ_ACTION_OWNER, "") or "") != obj.name:
            return False
        if not str(action.get(PROP_SEQ_TRACK_KEY, "") or ""):
            return False
    except Exception:
        return False
    key = str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper()
    try:
        if str(obj.get(PROP_SEQ_EDITOR_ACTION, "") or "") == action.name:
            del obj[PROP_SEQ_EDITOR_ACTION]
    except Exception:
        pass
    if key == "ATTACH":
        _remove_attach_intervals(obj, action)
    elif key == "SOUND":
        _remove_sound_intervals(obj, action)
    elif key == "MATERIAL_PARAM":
        _restore_seq_material_baseline(obj, action)
    ad = getattr(obj, "animation_data", None)
    if ad is not None:
        for track in list(ad.nla_tracks):
            removed = False
            for strip in list(track.strips):
                if getattr(strip, "action", None) == action:
                    try:
                        track.strips.remove(strip)
                        removed = True
                    except Exception:
                        pass
            if removed and len(track.strips) == 0:
                try:
                    ad.nla_tracks.remove(track)
                except Exception:
                    pass
    try:
        if getattr(ad, "action", None) == action:
            ad.action = None
    except Exception:
        pass
    return _safe_remove_action(action)


def _copy_fcurve_into_action(source_fc, dest_action):
    """Clone one FCurve into the generated playback Action.

    Source Actions remain the editable resources.  The runtime Action is only a
    compiled playback product, so rebuilding it is always safe.
    """
    if source_fc is None or dest_action is None:
        return None
    group_name = ""
    try:
        group_name = str(source_fc.group.name) if source_fc.group else ""
    except Exception:
        pass
    try:
        if group_name:
            dest_fc = dest_action.fcurves.new(
                data_path=source_fc.data_path,
                index=int(source_fc.array_index),
                action_group=group_name,
            )
        else:
            dest_fc = dest_action.fcurves.new(
                data_path=source_fc.data_path,
                index=int(source_fc.array_index),
            )
    except TypeError:
        dest_fc = dest_action.fcurves.new(source_fc.data_path, index=int(source_fc.array_index))

    for attr in ("extrapolation", "color_mode", "mute", "lock", "select"):
        try:
            setattr(dest_fc, attr, getattr(source_fc, attr))
        except Exception:
            pass
    try:
        dest_fc.color = source_fc.color
    except Exception:
        pass

    for kp in source_fc.keyframe_points:
        try:
            new_kp = dest_fc.keyframe_points.insert(float(kp.co.x), float(kp.co.y), options={'FAST'})
        except TypeError:
            new_kp = dest_fc.keyframe_points.insert(float(kp.co.x), float(kp.co.y))
        for attr in (
            "interpolation", "easing", "handle_left_type", "handle_right_type",
            "amplitude", "back", "period", "type",
        ):
            try:
                setattr(new_kp, attr, getattr(kp, attr))
            except Exception:
                pass
        try:
            new_kp.handle_left = kp.handle_left
            new_kp.handle_right = kp.handle_right
        except Exception:
            pass
    try:
        dest_fc.update()
    except Exception:
        pass
    return dest_fc



def _seq_model_animation_track(obj):
    """Return the SEQ-owned skeletal animation instance lane, if any."""
    ad = getattr(obj, "animation_data", None) if obj is not None else None
    if ad is None:
        return None
    for track in getattr(ad, "nla_tracks", ()):
        if str(getattr(track, "name", "")) == "seq_ModelAnimation":
            return track
    return None


def _iter_model_pose_strips(obj):
    track = _seq_model_animation_track(obj)
    if track is None:
        return []
    out = []
    for strip in getattr(track, "strips", ()):
        action = getattr(strip, "action", None)
        if action is not None and (_has_pose_curves(action) or bool(action.get('wot_seq_model_animation', False))):
            out.append(strip)
    return out


def _model_pose_strip_overlap(obj, start, end, ignore_action=None):
    for strip in _iter_model_pose_strips(obj):
        action = getattr(strip, "action", None)
        if action == ignore_action:
            continue
        s = float(strip.frame_start)
        e = float(strip.frame_end)
        if float(start) < e - 1.0e-6 and float(end) > s + 1.0e-6:
            return strip
    return None


def _find_model_pose_free_start(obj, duration, desired_start, ignore_action=None):
    duration = max(1.0e-3, float(duration))
    desired = float(desired_start)
    blocks = []
    for strip in _iter_model_pose_strips(obj):
        action = getattr(strip, "action", None)
        if action == ignore_action:
            continue
        blocks.append((float(strip.frame_start), float(strip.frame_end)))
    blocks.sort()
    if not blocks:
        return desired

    def free_at(start):
        end = start + duration
        return all(not (start < be - 1.0e-6 and end > bs + 1.0e-6) for bs, be in blocks)

    if free_at(desired):
        return desired
    cursor = desired
    for bs, be in blocks:
        if be <= cursor + 1.0e-6:
            continue
        if cursor + duration <= bs + 1.0e-6:
            return cursor
        cursor = max(cursor, be)
    if free_at(cursor):
        return cursor
    cursor_end = desired
    for bs, be in reversed(blocks):
        if bs >= cursor_end - 1.0e-6:
            continue
        candidate = min(desired, cursor_end) - duration
        if candidate >= be - 1.0e-6 and free_at(candidate):
            return candidate
        cursor_end = min(cursor_end, bs)
    candidate = cursor_end - duration
    return candidate if free_at(candidate) else cursor


def _sync_model_pose_action_display_range(obj, preferred_strip=None):
    """Repair the old display hack without mutating the authored SEQ window.

    An Action manual frame range is not a display-only annotation. Blender
    can rescale the NLA strip when that range changes. Snapshot *all* linked
    strips before disabling the stale preview range, then restore their SEQ
    windows and normal 1:1 source-time mapping.
    """
    if obj is None or _pose_undo_blocked:
        return False
    strips = list(_iter_model_pose_strips(obj))
    snapshots = []
    for st in strips:
        action = getattr(st, 'action', None)
        if action is None:
            continue
        try:
            snapshot = (st, float(st.frame_start), float(st.frame_end),
                        float(st.action_frame_start))
            if all(math.isfinite(v) for v in snapshot[1:]):
                snapshots.append(snapshot)
        except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
            pass
    changed = False
    seen_actions = set()
    for st, _win_start, _win_end, _src_start in snapshots:
        action = getattr(st, 'action', None)
        if action is None:
            continue
        try:
            key = action.as_pointer()
        except Exception:
            key = id(action)
        if key in seen_actions:
            continue
        seen_actions.add(key)
        try:
            was_preview = bool(action.get('_wot_seq_action_range_is_nla_preview', False))
            new_keyed = bool(action.get('wot_seq_new_animation', False)) and _has_pose_curves(action)
            if not was_preview and not (new_keyed and bool(action.use_frame_range)):
                continue
            if _has_pose_curves(action):
                # Blender now obtains true source bounds from the keyframes.
                action.use_frame_range = False
            if '_wot_seq_action_range_is_nla_preview' in action:
                del action['_wot_seq_action_range_is_nla_preview']
            changed = True
        except (AttributeError, KeyError, ReferenceError, RuntimeError, TypeError, ValueError):
            pass
    if changed:
        for st, win_start, win_end, src_start in snapshots:
            try:
                if hasattr(st, 'use_sync_length'):
                    st.use_sync_length = False
                st.action_frame_start = src_start
                st.frame_start = win_start
                st.frame_end = win_end
                _normalize_model_pose_nla_speed(st)
            except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
                pass
    return changed


def _normalize_model_pose_nla_speed(strip):
    """Make scene and source time advance 1:1, without NLA repetition.

    Dragging an NLA strip endpoint can change its *scale* or *repeat* instead
    of its source clip length. For SEQ this is wrong: resizing the window must
    truncate or HOLD a native-speed source, not time-stretch/loop the source.
    Keep the window's user-authored start/end, adjusting only the source end.
    """
    action = getattr(strip, 'action', None)
    if strip is None or action is None:
        return False
    try:
        dst_start = float(strip.frame_start)
        dst_end = float(strip.frame_end)
        src_start = float(strip.action_frame_start)
        desired_span = max(1.0e-3, dst_end - dst_start)
        target_src_end = src_start + desired_span
        if not all(math.isfinite(v) for v in (dst_start, dst_end, src_start, target_src_end)):
            return False
        scale = float(getattr(strip, 'scale', 1.0))
        repeat = float(getattr(strip, 'repeat', 1.0))
        src_end = float(strip.action_frame_end)
        need = (abs(scale-1.0) > 1.0e-5 or abs(repeat-1.0) > 1.0e-5 or
                abs(src_end-target_src_end) > 1.0e-4)
        if not need:
            return False
        # The source range is independent from the NLA scene window. Ensure
        # Blender won't synchronize the Action length back over our window.
        if hasattr(strip, 'use_sync_length'):
            strip.use_sync_length = False
        # Use no repetitions and clip at the original source rate. The order
        # avoids a transient scaling factor based on the previous clip length.
        strip.repeat = 1.0
        strip.scale = 1.0
        strip.action_frame_start = src_start
        strip.action_frame_end = target_src_end
        strip.frame_start = dst_start
        strip.frame_end = dst_end
        strip.repeat = 1.0
        strip.scale = 1.0
        strip.extrapolation = 'HOLD_FORWARD'
        return True
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
        return False


def _enforce_model_pose_strip_timing(obj, strip=None, scene=None):
    """Revert only the *edited* overlapping window, as Attach does.

    Processing unchanged tracks first moves the WRONG strip when a newly
    dragged clip temporarily overlaps an existing one. Respect each Action's
    last valid placement, then atomically reject only the changed interval.
    """
    if obj is None or obj.type != 'ARMATURE':
        return None
    clips = [strip] if strip is not None else list(_iter_model_pose_strips(obj))
    def changed(st):
        a = getattr(st, 'action', None)
        if a is None:
            return False
        start = float(st.frame_start)
        duration = max(0.001, float(st.frame_end)-start)
        return (abs(start-float(a.get('_wot_seq_pose_valid_start', start))) > 1.0e-6 or
                abs(duration-float(a.get('_wot_seq_pose_valid_duration', duration))) > 1.0e-6)
    clips.sort(key=lambda st: (not changed(st), float(st.frame_start)))
    for st in clips:
        action = getattr(st, 'action', None)
        if action is None:
            continue
        start = float(st.frame_start)
        duration = max(0.001, float(st.frame_end)-start)
        prev_start = float(action.get('_wot_seq_pose_valid_start', start))
        prev_duration = max(0.001, float(action.get('_wot_seq_pose_valid_duration', duration)))
        if _model_pose_strip_overlap(obj, start, start+duration, ignore_action=action) is not None:
            start, duration = prev_start, prev_duration
            if _model_pose_strip_overlap(obj, start, start+duration, ignore_action=action) is not None:
                start = _find_model_pose_free_start(obj, duration, start, ignore_action=action)
            try:
                st.frame_start = start
                st.frame_end = start+duration
            except Exception:
                pass
        # Always preserve the authored SEQ window at native Action speed.
        # This also repairs strips stretched by the previous shading hotfix.
        _normalize_model_pose_nla_speed(st)
        try:
            action['_wot_seq_pose_valid_start'] = float(start)
            action['_wot_seq_pose_valid_duration'] = float(duration)
        except Exception:
            pass
    return strip


def _ensure_seq_model_animation_strip(obj, action, scene=None):
    if obj is None or action is None or obj.type != 'ARMATURE':
        return None
    if not (is_seq_member(obj) and seq_member_type(obj) == MEMBER_MODEL and not bool(obj.get(PROP_SEQ_ROOT, False))):
        return None
    if not _has_pose_curves(action):
        return None
    for strip in _iter_model_pose_strips(obj):
        if getattr(strip, 'action', None) == action:
            return strip
    scene = scene or getattr(bpy.context, 'scene', None)
    obj.animation_data_create()
    lane = _seq_model_animation_track(obj)
    if lane is None:
        lane = obj.animation_data.nla_tracks.new()
        lane.name = 'seq_ModelAnimation'
    lane.mute = True
    lane.is_solo = False
    fps_base = float(getattr(getattr(scene, 'render', None), 'fps_base', 1.0) or 1.0)
    fps = float(getattr(getattr(scene, 'render', None), 'fps', 24.0) or 24.0) / fps_base if scene is not None else 24.0
    if fps <= 0.0:
        fps = 24.0
    default_duration = max(1.0, float(round(fps)))
    bounds = _action_key_bounds(action)
    if bounds is not None:
        clip_start = float(bounds[0])
        clip_end = max(float(bounds[1]), clip_start + 1.0)
    else:
        current = float(getattr(scene, 'frame_current', 1.0) if scene is not None else 1.0)
        clip_start = current
        clip_end = current + 1.0
    start = _find_model_pose_free_start(obj, default_duration, clip_start, ignore_action=action)
    strip = lane.strips.new(action.name, int(round(start)), action)
    strip.action_frame_start = float(clip_start)
    strip.action_frame_end = float(clip_end)
    strip.frame_start = float(start)
    strip.frame_end = float(start + default_duration)
    strip.extrapolation = 'HOLD_FORWARD'
    strip.blend_type = 'REPLACE'
    strip.influence = 1.0
    strip.mute = False
    try:
        action['_wot_seq_pose_valid_start'] = float(strip.frame_start)
        action['_wot_seq_pose_valid_duration'] = float(strip.frame_end - strip.frame_start)
        action['wot_seq_model_animation'] = True
        action[PROP_SEQ_ACTION_OWNER] = obj.name
    except Exception:
        pass
    return strip


def _copy_pose_strip_into_action(strip, dest_action):
    """Bake one muted seq_ModelAnimation NLA instance into the runtime Action.

    The imported .anim_processed Action remains an independent editable resource.
    The SEQ frame owns only placement/clip timing, so the generated runtime Action
    receives a temporary time-remapped copy of the pose curves.
    """
    source = getattr(strip, "action", None)
    if source is None or dest_action is None or not _has_pose_curves(source):
        return 0
    try:
        src_start = float(strip.action_frame_start)
        src_end = float(strip.action_frame_end)
        dst_start = float(strip.frame_start)
        dst_end = float(strip.frame_end)
    except Exception:
        return 0
    src_span = src_end - src_start
    dst_span = dst_end - dst_start
    if src_span <= 1.0e-8 or dst_span <= 1.0e-8:
        return 0
    # NLA window is a lifetime gate, NOT a speed/stretch setting. A shorter
    # interval clips the source; a longer interval freezes on its last pose.
    try:
        speed = max(1.0e-6, float(source.get('wot_seq_speed', source.get('wot_seq_animation_speed', 1.0)) or 1.0))
    except Exception:
        speed = 1.0
    src_end = min(src_end, src_start + dst_span * speed)
    copied = 0

    def map_x(x):
        return dst_start + (float(x) - src_start) / speed

    for source_fc in _action_fcurves(source):
        if not str(getattr(source_fc, "data_path", "")).startswith('pose.bones['):
            continue
        group_name = ""
        try:
            group_name = str(source_fc.group.name) if source_fc.group else ""
        except Exception:
            pass
        dest_fc = _find_or_create_track_fcurve(
            dest_action,
            str(source_fc.data_path),
            int(source_fc.array_index),
            group_name or "Pose",
        )
        try:
            dest_fc.extrapolation = 'CONSTANT'
        except Exception:
            pass

        # Before the first clip, a bone must remain in its unanimated rest
        # pose. Blender's FCurve default CONSTANT extrapolation would otherwise
        # apply the first animation key from frame 1 even if the strip starts 40.
        existing_points = list(getattr(dest_fc, 'keyframe_points', ()))
        if existing_points:
            try:
                existing_points[-1].interpolation = 'CONSTANT'
            except Exception:
                pass
        elif dst_start > 1.0 + 1.0e-6:
            path = str(getattr(source_fc, 'data_path', ''))
            index = int(getattr(source_fc, 'array_index', 0))
            neutral = 1.0 if path.endswith('scale') or (path.endswith('rotation_quaternion') and index == 0) else 0.0
            before = _insert_track_point(dest_fc, min(1.0, dst_start - 0.001), neutral, 'CONSTANT')
            try:
                before.interpolation = 'CONSTANT'
            except Exception:
                pass
        source_points = list(getattr(source_fc, "keyframe_points", ()))
        inside = [kp for kp in source_points if src_start - 1.0e-6 <= float(kp.co.x) <= src_end + 1.0e-6]
        # Guarantee exact values at clip boundaries even when adaptive source
        # keys do not land there.
        samples = []
        if not inside or abs(float(inside[0].co.x) - src_start) > 1.0e-5:
            try:
                samples.append((src_start, float(source_fc.evaluate(src_start)), None))
            except Exception:
                pass
        samples.extend((float(kp.co.x), float(kp.co.y), kp) for kp in inside)
        if not inside or abs(float(inside[-1].co.x) - src_end) > 1.0e-5:
            try:
                samples.append((src_end, float(source_fc.evaluate(src_end)), None))
            except Exception:
                pass

        for sx, sy, source_kp in samples:
            interpolation = 'LINEAR'
            if source_kp is not None:
                try:
                    interpolation = str(source_kp.interpolation)
                except Exception:
                    interpolation = 'LINEAR'
            new_kp = _insert_track_point(dest_fc, map_x(sx), sy, interpolation)
            if source_kp is not None:
                for attr in (
                    "easing", "handle_left_type", "handle_right_type",
                    "amplitude", "back", "period", "type",
                ):
                    try:
                        setattr(new_kp, attr, getattr(source_kp, attr))
                    except Exception:
                        pass
                try:
                    lx, ly = source_kp.handle_left
                    rx, ry = source_kp.handle_right
                    new_kp.handle_left = (map_x(lx), float(ly))
                    new_kp.handle_right = (map_x(rx), float(ry))
                except Exception:
                    pass
        try:
            dest_fc.update()
        except Exception:
            pass
        try:
            final_key = list(getattr(dest_fc, 'keyframe_points', ()))[-1]
            final_key.interpolation = 'CONSTANT'
        except Exception:
            pass
        copied += 1
    return copied

def _iter_seq_source_actions(obj):
    """Yield every independent Action that must play for this SEQ member.

    This deliberately does not depend on NLA being enabled.  NLA is merely an
    editor/storage surface.  Space-bar playback compiles these source Actions
    into one normal Blender Action, so TRANSFORM, future VISIBILITY,
    VISUAL_PARAM, LIGHT_PARAM, etc. can all evaluate together without NLA
    blending/state surprises.
    """
    if obj is None:
        return
    seen = set()

    def emit(action):
        if action is None or _is_seq_runtime_composite(action):
            return None
        try:
            ptr = int(action.as_pointer())
        except Exception:
            ptr = id(action)
        if ptr in seen:
            return None
        seen.add(ptr)
        return action

    # The special SEQ Root uses Blender's native object-transform Action.
    # Keep it as a first-class source without converting it into seq_Transform.
    if bool(obj.get(PROP_SEQ_ROOT, False)):
        root_transform = _root_direct_transform_action(obj, create=False)
        candidate = emit(root_transform)
        if candidate is not None and _action_has_keys(candidate):
            yield candidate

    # A MODEL animation imported from a SEQ is represented by timed strips in
    # seq_ModelAnimation and is baked separately by _build_seq_runtime_action.
    # Only fall back to the ordinary remembered pose resource when no such lane
    # owns pose strips (manual/standalone anim_processed preview).
    if getattr(obj, "type", "") == 'ARMATURE':
        pose_lane = _seq_model_animation_track(obj)
        has_timed_pose = bool(pose_lane and any(
            _has_pose_curves(getattr(strip, "action", None))
            for strip in getattr(pose_lane, "strips", ())
        ))
        if not has_timed_pose:
            pose = _remembered_pose_action(obj)
            candidate = emit(pose)
            if candidate is not None:
                yield candidate

    # The dedicated transform Action is authoritative even if its storage NLA
    # strip has been removed/hidden by the user.
    transform = None if bool(obj.get(PROP_SEQ_ROOT, False)) else _get_seq_transform_action(obj, create=False)
    candidate = emit(transform)
    if candidate is not None and _action_has_keys(candidate):
        yield candidate

    # Future SEQ Action types are discovered generically by owner/type tags.
    # They do not need another special playback handler.
    for action in bpy.data.actions:
        if _is_seq_runtime_composite(action):
            continue
        try:
            if str(action.get(PROP_SEQ_ACTION_OWNER, "") or "") != obj.name:
                continue
            if not str(action.get(PROP_SEQ_ACTION_TYPE, "") or ""):
                continue
        except Exception:
            continue
        candidate = emit(action)
        if candidate is not None and _action_has_keys(candidate):
            yield candidate

    # Also accept tagged Actions already represented in NLA.  This preserves
    # compatibility with earlier 3.0 test scenes and with future editor types
    # that choose NLA as their visible organization surface.
    ad = getattr(obj, "animation_data", None)
    if ad is not None:
        for track in getattr(ad, "nla_tracks", ()):
            for strip in getattr(track, "strips", ()):
                action = getattr(strip, "action", None)
                if not _is_seq_runtime_action(action):
                    continue
                candidate = emit(action)
                if candidate is not None and _action_has_keys(candidate):
                    yield candidate


def _runtime_action_for_object(obj, create=True):
    if obj is None:
        return None
    name = SEQ_RUNTIME_ACTION_PREFIX + obj.name
    action = bpy.data.actions.get(name)
    if action is not None and not _is_seq_runtime_composite(action):
        action = None
    if action is None and create:
        action = bpy.data.actions.new(name)
    if action is not None:
        try:
            action[PROP_SEQ_RUNTIME_COMPOSITE] = True
            action[PROP_SEQ_RUNTIME_OWNER] = obj.name
            action[PROP_SEQ_ACTION_OWNER] = obj.name
            action["wot_seq_generated"] = True
            action.use_fake_user = False
        except Exception:
            pass
    return action


def _build_seq_runtime_action(obj, include_pose=True):
    """Build runtime for SEQ properties/transforms, optionally legacy poses.

    For MODEL bone animations, include_pose=False is used during Space
    playback. Native NLA then evaluates the same windows as manual scrubbing.
    """
    sources = list(_iter_seq_source_actions(obj) or ())
    pose_lane = _seq_model_animation_track(obj) if include_pose else None
    pose_strips = [
        strip for strip in (getattr(pose_lane, "strips", ()) if pose_lane is not None else ())
        if _has_pose_curves(getattr(strip, "action", None))
    ]
    has_timed_pose = bool(pose_strips)
    if not sources and not has_timed_pose:
        return None

    # Do NOT use an imported Action directly as a playback source. Doing so
    # evaluates it at absolute scene time, ignoring the NLA start/end window.
    action = _runtime_action_for_object(obj, create=True)
    if action is None:
        return None
    _clear_action_fcurves(action)

    copied = 0
    for source in sources:
        for fc in _action_fcurves(source):
            # While native NLA owns bone poses, never put a pose FCurve on the
            # absolute-time runtime Action (not even via a remembered source).
            if not include_pose and str(getattr(fc, 'data_path', '')).startswith('pose.bones['):
                continue
            try:
                _copy_fcurve_into_action(fc, action)
                copied += 1
            except Exception:
                continue

    # Timed MODEL animation resources are stored as muted NLA strips so their
    # source .anim_processed Actions stay clean/editable. Bake those pose curves
    # into this transient runtime Action using the SEQ frame timing.
    if pose_lane is not None:
        ordered = sorted(
            list(getattr(pose_lane, "strips", ())),
            key=lambda st: float(getattr(st, "frame_start", 0.0)),
        )
        for strip in ordered:
            try:
                copied += _copy_pose_strip_into_action(strip, action)
            except Exception:
                continue

    if copied <= 0:
        return None

    bounds = _action_key_bounds(action)
    if bounds:
        try:
            action.use_frame_range = False
        except Exception:
            pass
    try:
        action["wot_seq_runtime_sources"] = "|".join(a.name for a in sources)
    except Exception:
        pass
    return action


def _capture_object_edit_state(obj):
    """Values to preserve when the generated playback Action is detached."""
    state = {}
    try:
        state["matrix_basis"] = obj.matrix_basis.copy()
    except Exception:
        pass
    try:
        state["hide_viewport"] = bool(obj.hide_viewport)
    except Exception:
        pass
    try:
        state["hide_render"] = bool(obj.hide_render)
    except Exception:
        pass
    return state


def _restore_object_edit_state(obj, state):
    if obj is None or not state:
        return
    try:
        if "matrix_basis" in state:
            obj.matrix_basis = state["matrix_basis"]
    except Exception:
        pass
    for key in ("hide_viewport", "hide_render"):
        if key in state:
            try:
                setattr(obj, key, state[key])
            except Exception:
                pass

def _is_seq_runtime_action(action):
    if action is None:
        return False
    try:
        return bool(str(action.get(PROP_SEQ_ACTION_TYPE, "") or ""))
    except Exception:
        return False


def _iter_seq_runtime_tracks(obj):
    """Yield NLA tracks owned by the SEQ runtime, not normal Blender clips.

    Today this is only ``TRANSFORM``.  Visibility, visual/material parameter,
    light and sound-property Actions can later join the same mixer simply by
    receiving ``wot_seq_action_type``; the playback lifecycle does not need to
    grow one special Space-bar hack per animation type.
    """
    ad = getattr(obj, "animation_data", None)
    if ad is None:
        return
    for track in getattr(ad, "nla_tracks", ()):
        try:
            if any(_is_seq_runtime_action(getattr(strip, "action", None)) for strip in track.strips):
                yield track
        except Exception:
            continue


def _set_seq_runtime_tracks_enabled(obj, enabled):
    for track in _iter_seq_runtime_tracks(obj) or ():
        try:
            track.mute = not bool(enabled)
            track.is_solo = False
        except Exception:
            pass
        for strip in getattr(track, "strips", ()):
            try:
                strip.mute = False
                strip.influence = 1.0
            except Exception:
                pass


def _set_seq_nla_enabled(obj, enabled):
    """Enable/disable only the seq_Transform NLA mixer track.

    Blender evaluates an unmuted REPLACE NLA strip continuously, even while
    playback is stopped.  That is exactly what prevented a keyed SEQ member
    from being moved with G/R/S after its first key: every depsgraph refresh
    immediately restored the evaluated NLA value.

    We therefore keep seq_Transform in NLA for playback, but mute that track
    while playback is stopped.  Paused-frame preview is evaluated explicitly
    by :func:`_evaluate_seq_transform_at_frame`, so editing remains completely
    free and Space playback still mixes every SEQ transform automatically.
    """
    track = _seq_nla_track(obj, create=False)
    if track is None:
        return
    try:
        track.mute = not bool(enabled)
        track.is_solo = False
    except Exception:
        pass
    for strip in track.strips:
        try:
            strip.mute = False
            strip.influence = 1.0
        except Exception:
            pass


def _evaluate_seq_transform_at_frame(obj, action, frame):
    """Evaluate ``action`` into the Object without binding it as active/NLA.

    This gives paused timeline scrubbing the same visible result as normal
    Blender animation while leaving the Object writable with G/R/S.  Only
    channels legal for the SEQ member are touched.
    """
    if obj is None or action is None or not _action_has_keys(action):
        return
    allowed = _ALLOWED_PATHS.get(seq_member_type(obj), set())
    grouped = {}
    for fc in _action_fcurves(action):
        path = str(fc.data_path)
        if path not in allowed:
            continue
        try:
            value = float(fc.evaluate(float(frame)))
        except Exception:
            continue
        grouped.setdefault(path, {})[int(fc.array_index)] = value

    try:
        if "location" in grouped:
            values = list(obj.location)
            for i, v in grouped["location"].items():
                if 0 <= i < len(values):
                    values[i] = v
            obj.location = values

        if "scale" in grouped:
            values = list(obj.scale)
            for i, v in grouped["scale"].items():
                if 0 <= i < len(values):
                    values[i] = v
            obj.scale = values

        if "rotation_quaternion" in grouped:
            if obj.rotation_mode != 'QUATERNION':
                obj.rotation_mode = 'QUATERNION'
            values = list(obj.rotation_quaternion)
            for i, v in grouped["rotation_quaternion"].items():
                if 0 <= i < len(values):
                    values[i] = v
            obj.rotation_quaternion = values
        elif "rotation_euler" in grouped:
            if obj.rotation_mode == 'QUATERNION':
                obj.rotation_mode = 'XYZ'
            values = list(obj.rotation_euler)
            for i, v in grouped["rotation_euler"].items():
                if 0 <= i < len(values):
                    values[i] = v
            obj.rotation_euler = values
    except Exception:
        pass

    _sanitize_transform(obj)


def _split_pose_curves_out_of_seq_transform(obj):
    """Repair an Armature whose seq_Transform accidentally received bone curves.

    Early 3.0 editor builds could leave seq_Transform as the active Action when
    entering Pose Mode.  Blender then authored ``pose.bones[...]`` channels into
    that object-level SEQ Action.  Move those curves into an independent normal
    Action so object transform and .anim_processed editing can coexist.
    """
    if obj is None or getattr(obj, "type", "") != 'ARMATURE':
        return None
    seq_action = _get_seq_transform_action(obj, create=False)
    if seq_action is None:
        return None
    pose_curves = [fc for fc in list(_action_fcurves(seq_action)) if str(fc.data_path).startswith('pose.bones[')]
    if not pose_curves:
        return None

    pose_action = _remembered_pose_action(obj)
    if pose_action is seq_action or _is_seq_runtime_action(pose_action):
        pose_action = None
    if pose_action is None:
        base = "%s.anim_processed" % obj.name
        name = base
        i = 1
        while bpy.data.actions.get(name) is not None:
            name = "%s.%03d" % (base, i)
            i += 1
        pose_action = bpy.data.actions.new(name)
        pose_action.use_fake_user = True

    for fc in pose_curves:
        try:
            existing = next((d for d in _action_fcurves(pose_action)
                             if d.data_path == fc.data_path and int(d.array_index) == int(fc.array_index)), None)
        except Exception:
            existing = None
        if existing is None:
            _copy_fcurve_into_action(fc, pose_action)
        try:
            _action_fcurves(seq_action).remove(fc)
        except Exception:
            pass

    _remember_pose_action(obj, pose_action)
    try:
        obj.animation_data_create()
        if str(getattr(obj, "mode", "OBJECT")) == 'POSE':
            obj.animation_data.action = pose_action
    except Exception:
        pass
    return pose_action


def _configure_seq_playback(obj, scene=None):
    """Maintain editable source Actions; playback itself uses a composite Action.

    NLA is retained only as an organization/storage surface for independent SEQ
    Actions.  Runtime SEQ NLA tracks stay muted at all times, so they can never
    fight G/R/S while paused and can never be the reason playback fails.  The
    animation_playback_pre handler compiles every source into one normal active
    Action and Blender evaluates that Action for every frame.

    IMPORTANT: while an Armature is in Pose Mode this function is deliberately
    *hands off*.  Reassigning ``animation_data.action`` or touching NLA mute/strip
    topology from a depsgraph/timer callback makes Blender re-evaluate the Action
    immediately.  At an unkeyed frame that re-evaluation overwrites the user's
    temporary bone transform, which is exactly the "green fields cannot be
    changed after the first key" lock.  Pose Mode therefore only performs the
    one-time safety step needed to detach a SEQ/object Action, then leaves Blender
    completely in charge until the user exits Pose Mode.
    """
    if obj is None or not is_seq_member(obj):
        return

    if getattr(obj, "type", "") == 'ARMATURE':
        _split_pose_curves_out_of_seq_transform(obj)

        # Never rebuild/mute/reassign animation topology while the user is
        # authoring bones.  The active pose Action is ordinary Blender state and
        # must remain untouched so G/R/S can create a temporary value at an
        # unkeyed frame before I/Auto-Key commits it.
        if str(getattr(obj, "mode", "OBJECT")) == 'POSE' and not _is_playing(scene):
            obj.animation_data_create()
            ad = obj.animation_data
            current = getattr(ad, "action", None)

            # A generated runtime composite or a SEQ property/object Action must
            # never receive bone keys.  Detach it once.  Do NOT repeatedly write
            # ad.action afterwards; even assigning the same Action can trigger
            # evaluation and snap the edited bone back to the FCurve value.
            if current is not None and (
                    _is_seq_runtime_composite(current) or
                    (_is_seq_runtime_action(current) and not _has_pose_curves(current))):
                try:
                    ad.action = None
                except Exception:
                    pass
                current = None

            # If Blender already has a normal Action (including a newly-created
            # empty Action before its first bone key), leave it alone.  Once it
            # contains pose curves remember it for composite playback/export.
            if current is not None:
                if _has_pose_curves(current):
                    _remember_pose_action(obj, current)
                return

            # Re-entering Pose Mode may start with no active Action even though a
            # skeletal source is already known.  Restore it exactly once; future
            # callbacks see it as current and take the branch above without any
            # animation_data writes.
            pose = _remembered_pose_action(obj)
            frame = float(getattr(scene, 'frame_current_final', getattr(scene, 'frame_current', 1.0)) or 1.0) if scene else 1.0
            strip = _pose_strip_at_frame(obj, frame)
            if pose is not None and strip is not None and getattr(strip, 'action', None) == pose:
                try:
                    ad.action = pose
                except Exception:
                    pass
            return

    is_root = bool(obj.get(PROP_SEQ_ROOT, False))
    action = _root_direct_transform_action(obj, create=False) if is_root else _get_seq_transform_action(obj, create=False)
    if action is not None and not _action_has_keys(action):
        action = None
    if action is not None and not is_root:
        # Ordinary MODEL-member seq_Transform remains the dedicated source used
        # by the existing editor contract. Root transforms are native Blender
        # keyframes and must preserve their authored Bezier handles.
        _force_seq_transform_linear(action)

    # seq_Transform no longer needs a visible NLA storage strip. Root has no
    # seq_Transform storage surface at all; its native object Action stays active.
    if not is_root:
        _remove_seq_nla_track(obj, action)

    obj.animation_data_create()
    ad = obj.animation_data

    # Runtime source NLA is *never* an evaluator now.  Keeping it muted makes
    # paused editing deterministic and avoids all previous REPLACE-strip races.
    _set_seq_runtime_tracks_enabled(obj, False)
    _set_seq_nla_enabled(obj, False)

    # During playback, NLA owns the bone poses and (if present) the temporary
    # Action owns only object/property curves. Don't rebind a remembered bone
    # Action or mute the NLA track on repeated configuration passes.
    if _is_playing(scene) and _iter_model_pose_strips(obj):
        return
    if _is_playing(scene) and _is_seq_runtime_composite(getattr(ad, "action", None)):
        return

    # Outside playback, Object Mode may keep the remembered skeletal source
    # active so it is available when the user enters Pose Mode.  Actual Pose
    # Mode never reaches this block: the early hands-off branch above owns that
    # case and intentionally performs no recurring Action/NLA writes.
    if obj.type == 'ARMATURE':
        current_active = getattr(ad, "action", None)
        if is_root and not _is_playing(scene) and current_active is None:
            direct = _root_direct_transform_action(obj, create=False)
            if direct is not None:
                try:
                    ad.action = direct
                    ad.use_nla = False
                    current_active = direct
                except Exception:
                    pass
        pinned_editor = _pinned_seq_source_action(obj)
        # Bone Actions have an NLA interval. A pinned bone Action evaluated in
        # the ordinary Action slot starts at its *own* frame 1 and defeats the
        # SEQ placement; only property/transform sources may stay pinned here.
        if any(getattr(st, 'action', None) == pinned_editor for st in _iter_model_pose_strips(obj)):
            if not bool(getattr(scene, 'is_nla_tweakmode', False)):
                pinned_editor = None

        # User editor intent survives every depsgraph pass and Space start/stop.
        # If Blender or another maintenance path restored the remembered pose
        # Action while paused, put the explicitly-opened source Action back.
        if not _is_playing(scene) and pinned_editor is not None and current_active is not pinned_editor:
            try:
                ad.action = pinned_editor
                ad.use_nla = False
                current_active = pinned_editor
            except Exception:
                pass

        # A MODEL member is normally an Armature, but its SEQ property tracks
        # (Visibility/material parameters/etc.) are ordinary editable source
        # Actions on that same Armature.  Do not replace the source Action that
        # the user explicitly opened with the > button by the remembered pose
        # Action.  Doing that made the Graph Editor/N-panel appear empty until
        # Space playback built the runtime composite, at which point all curves
        # suddenly became visible.
        current_is_seq_source = False
        if current_active is not None and not _is_seq_runtime_composite(current_active):
            try:
                current_is_seq_source = (
                    str(current_active.get(PROP_SEQ_ACTION_OWNER, "") or "") == obj.name and
                    bool(str(current_active.get(PROP_SEQ_TRACK_KEY, "") or ""))
                )
            except Exception:
                current_is_seq_source = False

        if current_is_seq_source:
            # The editor Action is intentional.  Pose Mode has its own early
            # hands-off branch above which detaches SEQ property Actions before
            # bone authoring, so preserving it here cannot steal bone keys.
            pass
        else:
            pose_strips = _iter_model_pose_strips(obj) if not is_root else []
            if pose_strips and not _is_playing(scene) and not bool(getattr(scene, 'is_nla_tweakmode', False)):
                # An active Action evaluates at absolute scene time, completely
                # bypassing NLA strip timing. Object Mode must use the NLA
                # preview instead; Pose Mode uses the active clip for editing.
                if current_active is not None and any(
                        getattr(st, 'action', None) == current_active for st in pose_strips):
                    try:
                        ad.action = None
                        current_active = None
                    except Exception:
                        pass
                try:
                    ad.use_nla = True
                    pose_lane = _seq_model_animation_track(obj)
                    if pose_lane is not None:
                        pose_lane.mute = False
                except Exception:
                    pass
            elif not bool(getattr(scene, 'is_nla_tweakmode', False)):
                if _has_pose_curves(current_active):
                    _remember_pose_action(obj, current_active)
                # An unbound/standalone model may use a normal Action. SEQ
                # models with a timed pose lane must never restore the source
                # as an absolute-time active Action.
                if not _iter_model_pose_strips(obj):
                    pose = _remembered_pose_action(obj)
                    if pose is not None and current_active is not pose and not _is_seq_runtime_composite(current_active):
                        try:
                            ad.action = pose
                        except Exception:
                            pass
    elif _is_seq_runtime_composite(getattr(ad, "action", None)):
        try:
            ad.action = None
        except Exception:
            pass

    _remove_pose_preview_track(obj)


def _ensure_seq_transform_playback(obj, action):
    """Ensure seq_Transform participates in normal Blender playback/editing."""
    if obj is None or action is None:
        return
    if not _action_has_keys(action):
        _delete_seq_transform_action(obj, action)
        return
    _configure_seq_playback(obj)


def capture_seq_transform(obj, frame=None):
    if not is_seq_member(obj):
        return None
    _sanitize_transform(obj)
    existing = _cleanup_seq_transform_action(obj)

    # Merely being a child of a .seq is not an animation.  If the object still
    # sits exactly on the SEQ root and there is no authored transform Action,
    # keep the scene clean: no seq_Transform Action and no NLA track.
    if existing is None and _object_is_identity_transform(obj):
        return None

    action = existing or _get_seq_transform_action(obj, create=True)
    if existing is None:
        action["wot_seq_auto_capture"] = True
    member_type = seq_member_type(obj)
    allowed = _ALLOWED_PATHS[member_type]

    if frame is None:
        frame = float(bpy.context.scene.frame_current)
    # A plain G/R/S edit with no previous transform animation becomes a single
    # key at the first timeline frame and therefore a static transform that is
    # held for the entire sequence. Later edits key the actual current frame.
    frame = float(bpy.context.scene.frame_start) if existing is None else float(frame)

    values = {
        "location": tuple(float(v) for v in obj.location),
        "scale": tuple(float(v) for v in obj.scale),
    }
    if obj.rotation_mode == 'QUATERNION':
        values["rotation_quaternion"] = tuple(float(v) for v in obj.rotation_quaternion)
    else:
        values["rotation_euler"] = tuple(float(v) for v in obj.rotation_euler)

    for path, vals in values.items():
        if path not in allowed:
            continue
        for index, value in enumerate(vals):
            _insert_point(_find_fcurve(action, path, index), frame, value)

    _remove_forbidden_fcurves(action, member_type)
    action = _cleanup_seq_transform_action(obj)
    if action is None:
        return None
    _ensure_seq_transform_playback(obj, action)
    _snapshot(obj)
    return action


def _copy_curve_to_seq(obj, source_fc):
    member_type = seq_member_type(obj)
    if source_fc.data_path not in _ALLOWED_PATHS.get(member_type, set()):
        return
    action = _get_seq_transform_action(obj, create=True)
    action["wot_seq_explicit_keyed"] = True
    action["wot_seq_auto_capture"] = False
    dest = _find_fcurve(action, source_fc.data_path, source_fc.array_index)
    for kp in source_fc.keyframe_points:
        new_kp = _insert_point(dest, kp.co.x, kp.co.y)
        # Preserve the exact Blender interpolation/Bezier handles.  The .seq
        # format carries inTangent/outTangent, so export can later derive them
        # from these handles instead of flattening everything to LINEAR.
        try:
            new_kp.interpolation = kp.interpolation
            new_kp.easing = kp.easing
            new_kp.handle_left_type = kp.handle_left_type
            new_kp.handle_right_type = kp.handle_right_type
            new_kp.handle_left = kp.handle_left
            new_kp.handle_right = kp.handle_right
        except Exception:
            pass
    try:
        dest.update()
    except Exception:
        pass
    _ensure_seq_transform_playback(obj, action)


def separate_object_transform_curves(obj):
    """Move ordinary MODEL-member object transforms into seq_Transform.

    The special SEQ Root is intentionally excluded: Root full transform is a
    normal Blender object Action authored directly with I/Auto-Key.
    """
    if not is_seq_member(obj):
        return False
    if bool(obj.get(PROP_SEQ_ROOT, False)):
        ad = getattr(obj, "animation_data", None)
        action = getattr(ad, "action", None) if ad else None
        direct = _root_direct_transform_action(obj, create=False)
        if action is None:
            return False
        if action is direct or str(action.get(PROP_SEQ_ACTION_TYPE, "") or "") == "ROOT_TRANSFORM":
            _tag_root_direct_transform_action(obj, action)
            return False
        object_curves = [
            fc for fc in list(_action_fcurves(action))
            if str(fc.data_path) in {"location", "rotation_euler", "rotation_quaternion", "scale"}
        ]
        if not object_curves:
            _adopt_root_direct_transform_action(obj)
            return False
        direct = direct or _root_direct_transform_action(obj, create=True)
        moved = False
        for fc in object_curves:
            existing = next((d for d in _action_fcurves(direct)
                             if d.data_path == fc.data_path and int(d.array_index) == int(fc.array_index)), None)
            if existing is not None:
                try:
                    _action_fcurves(direct).remove(existing)
                except Exception:
                    pass
            _copy_fcurve_into_action(fc, direct)
            try:
                _action_fcurves(action).remove(fc)
            except Exception:
                pass
            moved = True
        _tag_root_direct_transform_action(obj, direct)
        return moved
    ad = getattr(obj, "animation_data", None)
    action = getattr(ad, "action", None) if ad else None
    if action is None or action == _get_seq_transform_action(obj, create=False) or _is_seq_runtime_composite(action):
        return False
    curves = _action_fcurves(action)
    moved = False
    for fc in list(curves):
        if fc.data_path not in {"location", "rotation_euler", "rotation_quaternion", "scale"}:
            continue
        _copy_curve_to_seq(obj, fc)
        try:
            curves.remove(fc)
        except Exception:
            pass
        moved = True
    if moved:
        seq_action = _get_seq_transform_action(obj, create=False)
        if seq_action:
            _remove_forbidden_fcurves(seq_action, seq_member_type(obj))
        # If Blender created an object-only Action just for I-keying, leave no
        # empty active action behind. Pose actions keep their bone curves.
        try:
            if not list(_action_fcurves(action)):
                ad.action = None
        except Exception:
            pass
    return moved


def _has_pose_curves(action):
    if action is None or _is_seq_runtime_composite(action):
        return False
    return any(str(fc.data_path).startswith('pose.bones[') for fc in _action_fcurves(action))


def _animation_display_name(action):
    for key in ("bw_anim_resource_path", "bw_anim_source_path", "bw_anim_last_export_resource_path", "bw_anim_last_export_path"):
        try:
            value = str(action.get(key, "") or "").replace("\\", "/")
        except Exception:
            value = ""
        if value:
            return os.path.basename(value)
    name = str(action.name or "Animation")
    low = name.lower()
    if low.endswith('.anim_processed'):
        return name
    if low.endswith('.animation'):
        return name[:-10] + '.anim_processed'
    return name + '.anim_processed'


def ensure_animation_resource_marker(armature, action=None):
    """Expose skeletal Actions as Armature/Animation/<anim_processed> objects."""
    if armature is None or armature.type != 'ARMATURE':
        return None
    mark_wot_model_tree(armature)
    ad = getattr(armature, "animation_data", None)
    action = action or (getattr(ad, "action", None) if ad else None)
    if not _has_pose_curves(action):
        return None

    container = next((c for c in armature.children if c.get(PROP_ANIM_CONTAINER)), None)
    if container is None:
        container = bpy.data.objects.new("Animation", None)
        _link_object(container, armature.users_collection[0] if armature.users_collection else None)
        container.parent = armature
        container[PROP_ANIM_CONTAINER] = True
        container.empty_display_type = 'PLAIN_AXES'
        container.empty_display_size = 0.20
        container.hide_render = True
        container.lock_location = (True, True, True)
        container.lock_rotation = (True, True, True)
        container.lock_scale = (True, True, True)

    marker = next((c for c in container.children if str(c.get(PROP_ANIM_ACTION, "")) == action.name), None)
    if marker is None:
        marker = bpy.data.objects.new(_animation_display_name(action), None)
        _link_object(marker, container.users_collection[0] if container.users_collection else None)
        marker.parent = container
        marker[PROP_ANIM_RESOURCE] = True
        marker[PROP_ANIM_ACTION] = action.name
        marker.empty_display_type = 'CIRCLE'
        marker.empty_display_size = 0.15
        marker.hide_render = True
        marker.lock_location = (True, True, True)
        marker.lock_rotation = (True, True, True)
        marker.lock_scale = (True, True, True)
    else:
        marker.name = _animation_display_name(action)

    for key in ("bw_anim_resource_path", "bw_anim_source_path", "bw_anim_duration", "bw_anim_source_fps", "bw_anim_source_frame_count"):
        if key in action:
            try:
                marker[key] = action[key]
            except Exception:
                pass
    return marker


def _iter_model_actions(armature):
    seen = set()
    ad = getattr(armature, "animation_data", None)
    if ad is None:
        return
    action = getattr(ad, "action", None)
    if action and action.as_pointer() not in seen:
        seen.add(action.as_pointer())
        yield action
    for track in getattr(ad, "nla_tracks", ()):
        for strip in track.strips:
            action = getattr(strip, "action", None)
            if action and action.as_pointer() not in seen:
                seen.add(action.as_pointer())
                yield action


def ensure_model_animation_markers(armature):
    """Observe pose data, but do not mutate NLA/Objects from the depsgraph.

    Creating/removing tracks from this callback was a cause of Undo crashes.
    Mutations are queued for a later guarded main-thread timer, and validated
    again against the live object/action before executing.
    """
    if armature is None or armature.type != 'ARMATURE':
        return
    ad = getattr(armature, "animation_data", None)
    active = getattr(ad, "action", None) if ad else None
    if _has_pose_curves(active):
        _remember_pose_action(armature, active)
    if is_seq_member(armature) and seq_member_type(armature) == MEMBER_MODEL:
        if active is not None and _has_pose_curves(active):
            _queue_pose_strip_sync(armature, active)


_pending_pose_strips = set()
_pose_sync_timer_registered = False
_pose_undo_blocked = False


def _queue_pose_strip_sync(obj, action):
    global _pose_sync_timer_registered
    if (_pose_undo_blocked or obj is None or action is None or not _has_pose_curves(action)
            or not bool(action.get('wot_seq_model_animation', False))):
        return
    if not (is_seq_member(obj) and seq_member_type(obj) == MEMBER_MODEL):
        return
    if any(getattr(st, 'action', None) == action for st in _iter_model_pose_strips(obj)):
        return
    _pending_pose_strips.add((obj.name, action.name))
    if not _pose_sync_timer_registered:
        _pose_sync_timer_registered = True
        try:
            bpy.app.timers.register(_flush_pose_strip_sync, first_interval=0.15)
        except Exception:
            _pose_sync_timer_registered = False


def _flush_pose_strip_sync():
    global _pose_sync_timer_registered
    _pose_sync_timer_registered = False
    if _pose_undo_blocked:
        return None
    pending = list(_pending_pose_strips)
    _pending_pose_strips.clear()
    scene = getattr(bpy.context, 'scene', None)
    if scene is None:
        return None
    for obj_name, action_name in pending:
        obj = bpy.data.objects.get(obj_name)
        action = bpy.data.actions.get(action_name)
        if obj is None or action is None or not _has_pose_curves(action):
            continue
        # It may have been deleted, reparented or undone since queued.
        try:
            if obj not in scene.objects or not is_seq_member(obj):
                continue
            _ensure_seq_model_animation_strip(obj, action, scene)
        except (ReferenceError, RuntimeError, ValueError):
            pass
    return None


@persistent
def _seq_pose_undo_pre(_dummy):
    global _pose_undo_blocked
    _pose_undo_blocked = True
    _pending_pose_strips.clear()


@persistent
def _seq_pose_undo_post(_dummy):
    global _pose_undo_blocked
    _pending_pose_strips.clear()
    _pose_undo_blocked = False


def _animation_marker_action(obj):
    """Resolve selectable Blender animation markers to their owning Action."""
    if obj is None:
        return None, None, ""
    if bool(obj.get(PROP_ANIM_RESOURCE, False)):
        container = getattr(obj, "parent", None)
        armature = getattr(container, "parent", None) if container is not None else None
        if armature is not None and armature.type == 'ARMATURE':
            action = bpy.data.actions.get(str(obj.get(PROP_ANIM_ACTION, "") or ""))
            return armature, action, obj.name
    return None, None, ""


def _default_animation_preview_range(action, scene, *, pose=False):
    """Choose the initial *editor* range independently from authored keys.

    The central rule is that pressing I must never redefine Blender Start/End.
    Manually-created actions therefore inherit the current timeline range even
    if they already contain keys.  A real imported .anim_processed clip is the
    only exception: on first sight it can initialize from its imported/editor
    clip range, after which the user owns the range completely.
    """
    imported_pose = False
    if pose and action is not None:
        try:
            imported_pose = bool(
                action.get("bw_anim_source_path", "") or
                action.get("bw_anim_source_frame_count", 0) or
                action.get("bw_anim_editor_import_end_frame", 0)
            )
        except Exception:
            imported_pose = False
    if imported_pose:
        try:
            start = float(action.get("bw_anim_editor_import_start_frame", 0.0) or 0.0)
            end = float(action.get("bw_anim_editor_import_end_frame", 0.0) or 0.0)
        except Exception:
            start = end = 0.0
        if end > start + 1.0e-6:
            return start, end
        bounds = _action_key_bounds(action)
        if bounds and float(bounds[1]) > float(bounds[0]) + 1.0e-6:
            return float(bounds[0]), float(bounds[1])

    start = float(getattr(scene, "frame_start", 1))
    end = float(getattr(scene, "frame_end", max(250, int(start))))
    if end <= start:
        # Recover one-frame/collapsed timelines left by older 3.0 test builds.
        # Once stored on an Action the user may still deliberately choose any
        # range, including a one-frame range.
        end = max(start + 249.0, 250.0)
    return start, end


def _set_action_preview_range(action, start, end):
    if action is None:
        return
    start = float(start)
    end = float(end)
    if end < start:
        end = start
    try:
        action[PROP_SEQ_PREVIEW_START] = start
        action[PROP_SEQ_PREVIEW_END] = end
        action[PROP_SEQ_PREVIEW_INIT] = True
    except Exception:
        pass


def _action_preview_range(action, scene, *, pose=False, create=True):
    if action is None:
        return None
    try:
        initialized = bool(action.get(PROP_SEQ_PREVIEW_INIT, False))
    except Exception:
        initialized = False
    if initialized:
        try:
            start = float(action.get(PROP_SEQ_PREVIEW_START, scene.frame_start))
            end = float(action.get(PROP_SEQ_PREVIEW_END, scene.frame_end))
            if end < start:
                end = start
            return start, end
        except Exception:
            pass
    start, end = _default_animation_preview_range(action, scene, pose=pose)
    if create:
        _set_action_preview_range(action, start, end)
    return start, end


def _expand_action_preview_to_keys(action, scene, *, pose=False):
    """Keys may grow an animation range, but they never shrink it."""
    if action is None:
        return None
    current = _action_preview_range(action, scene, pose=pose, create=True)
    bounds = _action_key_bounds(action)
    if current is None:
        return bounds
    start, end = current
    if bounds:
        start = min(float(start), float(bounds[0]))
        end = max(float(end), float(bounds[1]))
        _set_action_preview_range(action, start, end)
    return start, end


def _animation_timing(action, scene, *, pose=False):
    if action is None:
        return None
    preview = _action_preview_range(action, scene, pose=pose, create=True)
    if preview is None:
        return None
    start, end = float(preview[0]), float(preview[1])
    fps_base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
    scene_fps = float(scene.render.fps) / fps_base if float(scene.render.fps) > 0 else 30.0
    fps = scene_fps
    if pose:
        try:
            editor_fps = float(action.get("bw_anim_editor_fps", scene_fps) or scene_fps)
            if editor_fps > 0.0:
                fps = editor_fps
        except Exception:
            pass
    duration = max(0.0, end - start) / fps if fps > 0.0 else 0.0
    return start, end, duration

def _selected_seq_source_nla(context):
    """Resolve any selected SEQ source NLA strip (Transform or special track)."""
    scene = getattr(context, "scene", None)
    if scene is None:
        return None, None, ""
    active = getattr(context, "active_object", None)
    matches = []
    for owner in _scene_members(scene):
        ad = getattr(owner, "animation_data", None)
        if ad is None:
            continue
        for track in ad.nla_tracks:
            for strip in track.strips:
                action = getattr(strip, "action", None)
                if action is None or not _is_seq_runtime_action(action):
                    continue
                if bool(getattr(strip, "select", False)):
                    try:
                        label = str(action.get(PROP_SEQ_TRACK_LABEL, "") or "")
                    except Exception:
                        label = ""
                    if not label:
                        label = SEQ_TRANSFORM_ACTION_LABEL if str(action.get(PROP_SEQ_ACTION_TYPE, "")) == "TRANSFORM" else action.name
                    matches.append((owner, action, label))
    if not matches:
        return None, None, ""
    for match in matches:
        if match[0] == active:
            return match
    return matches[0]


def _active_seq_transform_action(context):
    obj = getattr(context, "active_object", None)
    if obj is None or not is_seq_member(obj):
        return None, None, ""
    action = _get_seq_transform_action(obj, create=False)
    if action is None or not _action_has_keys(action):
        return None, None, ""
    ad = getattr(obj, "animation_data", None)
    if ad is not None and getattr(ad, "action", None) == action:
        return obj, action, SEQ_TRANSFORM_ACTION_LABEL
    return None, None, ""


def _resolve_selected_animation(context):
    obj = getattr(context, "active_object", None)
    owner, action, label = _animation_marker_action(obj)
    pose = bool(owner is not None and action is not None and obj is not None and obj.get(PROP_ANIM_RESOURCE, False))
    if owner is None or action is None:
        owner, action, label = _selected_seq_source_nla(context)
        pose = False
    if owner is None or action is None:
        owner, action, label = _active_seq_transform_action(context)
        pose = False
    return owner, action, label, pose


def _active_seq_root_from_context(context):
    obj = getattr(context, "active_object", None)
    if obj is None:
        return None
    try:
        if bool(obj.get(PROP_SEQ_ROOT, False)):
            return obj
    except Exception:
        pass
    return find_seq_root(obj)


def _seq_global_range(root, scene=None, create=True):
    if root is None or not root.get(PROP_SEQ_ROOT):
        return None
    scene = scene or getattr(bpy.context, "scene", None)
    fallback_start = float(getattr(scene, "frame_start", 1.0)) if scene else 1.0
    fallback_end = float(getattr(scene, "frame_end", max(250.0, fallback_start + 1.0))) if scene else 250.0
    try:
        start = float(root.get("wot_seq_start_frame", fallback_start))
        end = float(root.get("wot_seq_end_frame", fallback_end))
    except Exception:
        start, end = fallback_start, fallback_end
    # Old experimental builds stored 0/0 from selected-animation timing.  Treat
    # a collapsed range as uninitialized and inherit Blender's current range.
    if end <= start and create:
        start, end = fallback_start, fallback_end
        if end <= start:
            end = start + 1.0
        root["wot_seq_start_frame"] = float(start)
        root["wot_seq_end_frame"] = float(end)
    return float(start), float(end)


def _seq_global_duration(root, scene):
    """Pure duration query safe to call from Blender draw() callbacks.

    Blender forbids mutating ID datablocks while a Panel/Menu draw callback is
    running.  Duration is derived data, so UI code must calculate it instead of
    caching it on the SEQ root.
    """
    rng = _seq_global_range(root, scene, create=False)
    if rng is None or scene is None:
        return 0.0
    start, end = rng
    fps_base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
    fps = float(scene.render.fps) / fps_base if float(scene.render.fps) > 0 else 30.0
    return max(0.0, end - start) / fps if fps > 0.0 else 0.0


def _update_seq_global_duration(root, scene):
    """Cache duration outside draw callbacks for compatibility/inspection."""
    if root is None or scene is None:
        return 0.0
    duration = _seq_global_duration(root, scene)
    try:
        root["wot_seq_duration"] = float(duration)
    except (AttributeError, RuntimeError, TypeError):
        # Defensive fallback: callers that happen to execute in a read-only RNA
        # context still get the computed value without flooding the console.
        pass
    return duration


def sync_selected_animation_timing(context=None, force=False):
    """Bind Blender Scene Start/End to the *currently selected SEQ resource*.

    Scene Start/End are only a viewport/editor surface; every SEQ root stores its
    own independent local range.  Switching parent/child resources first commits
    edits that genuinely belonged to the previous root, then loads the selected
    root's saved range.  The explicit ``applied`` snapshot prevents a newly
    selected child's Scene range from leaking back into its parent (and vice
    versa) during selection/timer races.
    """
    global _last_active_object_ptr
    context = context or bpy.context
    scene = getattr(context, "scene", None)
    if scene is None:
        return False
    sid = scene.as_pointer()
    root = _active_seq_root_from_context(context)
    current = (float(scene.frame_start), float(scene.frame_end))
    state = _timing_selection_by_scene.get(sid)

    def _commit(target_root, rng):
        if target_root is None:
            return
        start, end = float(rng[0]), float(rng[1])
        if end <= start:
            end = start + 1.0
        target_root["wot_seq_start_frame"] = start
        target_root["wot_seq_end_frame"] = end
        _update_seq_global_duration(target_root, scene)
        if is_nested_seq_root(target_root):
            _sync_nested_seq_placement(target_root, scene)

    previous_root = state.get("root") if isinstance(state, dict) else None
    previous_applied = state.get("applied") if isinstance(state, dict) else None

    if root is None:
        # Commit an unobserved Start/End edit before leaving SEQ editing, but do
        # not invent ownership for an arbitrary Scene range.
        if previous_root is not None and previous_applied is not None and current != tuple(previous_applied):
            _commit(previous_root, current)
        _timing_selection_by_scene[sid] = None
        _last_scene_range_by_scene[sid] = current
        return False

    if previous_root == root:
        # While staying on the same resource, Scene Start/End edits ARE this
        # resource's local bounds.  ``force`` simply reasserts the binding.
        if force or previous_applied is None or current != tuple(previous_applied):
            start, end = current
            if end <= start:
                end = start + 1.0
                scene.frame_end = int(math.ceil(end))
            _commit(root, (start, end))
            applied = (float(scene.frame_start), float(scene.frame_end))
        else:
            applied = tuple(previous_applied)
    else:
        # Selection changed.  Only commit the old root if the Scene range has
        # changed since the exact range we loaded for it.  This is the key that
        # prevents parent/child Start/End cross-contamination.
        if previous_root is not None and previous_applied is not None and current != tuple(previous_applied):
            _commit(previous_root, current)

        start, end = _seq_global_range(root, scene, create=True)
        if end <= start:
            end = start + 1.0
            root["wot_seq_end_frame"] = end
        scene.frame_start = int(math.floor(start))
        scene.frame_end = int(math.ceil(end))
        applied = (float(scene.frame_start), float(scene.frame_end))
        _update_seq_global_duration(root, scene)
        if is_nested_seq_root(root):
            _sync_nested_seq_placement(root, scene)

    _timing_selection_by_scene[sid] = {"root": root, "applied": tuple(applied)}
    _last_scene_range_by_scene[sid] = tuple(applied)
    active = getattr(context, "active_object", None)
    _last_active_object_ptr = active.as_pointer() if active else 0
    return True

def recompute_seq_timing(root, scene=None):
    if root is None or not root.get(PROP_SEQ_ROOT):
        return
    scene = scene or getattr(bpy.context, "scene", None)
    if scene is not None:
        _update_seq_global_duration(root, scene)
        if is_nested_seq_root(root):
            _sync_nested_seq_placement(root, scene)


def _selection_watch_timer():
    if not _registered:
        return None
    try:
        scene = getattr(bpy.context, "scene", None)
        # Never rebuild/normalize editor topology while Space playback is
        # running.  The generated composite Action is already the sole source
        # of truth and touching NLA/Actions here only adds periodic stalls.
        if _pose_undo_blocked:
            return 0.15
        if scene is not None and _is_playing(scene):
            return 0.15
        # A bone keyframe changes an Action datablock, not necessarily its
        # Armature Object. Observing the active pose Action here closes the
        # missed-first-key path. Only queue: never edit NLA topology in a
        # depsgraph or undo handler.
        if scene is not None and not _pose_undo_blocked:
            for arm in list(_scene_members(scene)):
                if (getattr(arm, 'type', '') == 'ARMATURE' and
                        seq_member_type(arm) == MEMBER_MODEL):
                    ad = getattr(arm, 'animation_data', None)
                    active_pose = getattr(ad, 'action', None) if ad else None
                    if _has_pose_curves(active_pose) and not _is_seq_runtime_composite(active_pose):
                        _queue_pose_strip_sync(arm, active_pose)
                    # If the Action was pushed down or the selected Action
                    # changed before the first timer, it is still discoverable.
                    # Do not scan global Actions: only this Armature's own NLA.
        # This timer is selection/UI bookkeeping only.  Never normalize Actions
        # or NLA topology every 150 ms: doing so while the NLA editor is modal
        # causes visible seq_Transform flicker and can interfere with strip moves.
        sync_selected_animation_timing(bpy.context, force=False)
        if scene is not None:
            # Do not rewrite Action display ranges. The NLA window is the
            # timing authority and never changes source keyframe times.
            if (not _scene_has_temp_nla_meta(scene) and
                    not bool(getattr(scene, 'is_nla_tweakmode', False))):
                active_obj = getattr(bpy.context, 'active_object', None)
                if active_obj is not None and getattr(active_obj, 'type', '') == 'ARMATURE':
                    repaired = _sync_model_pose_action_display_range(active_obj)
                    # Avoid mutating Action/NLA datablocks at every timer tick:
                    # Blender's Undo and modal NLA editor depend on stable data.
                    if not _pose_undo_blocked:
                        for st in _iter_model_pose_strips(active_obj):
                            action = getattr(st, 'action', None)
                            if action is None:
                                continue
                            try:
                                s0 = float(st.frame_start)
                                span = float(st.frame_end) - s0
                                dirty = (abs(s0 - float(action.get('_wot_seq_pose_valid_start', s0))) > 1e-5 or
                                         abs(span - float(action.get('_wot_seq_pose_valid_duration', span))) > 1e-5 or
                                         abs(float(st.scale)-1.0) > 1e-5 or
                                         abs(float(st.repeat)-1.0) > 1e-5 or
                                         abs(float(st.action_frame_end)-float(st.action_frame_start)-span) > 1e-4)
                            except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
                                dirty = False
                            if dirty:
                                _enforce_model_pose_strip_timing(active_obj, scene=scene)
                                break
            _sync_all_nested_seq_strips(scene)
            _sync_root_animation_authoring_strips(scene)
            try:
                _sync_internal_seq_animation_timing(scene, _active_seq_root_from_context(bpy.context))
            except Exception:
                pass
    except Exception:
        pass
    return 0.15


def _scene_members(scene):
    for obj in scene.objects:
        if is_seq_member(obj):
            yield obj


def _sync_scene(scene, depsgraph=None, auto_capture=True):
    global _guard
    if _guard or _pose_undo_blocked or scene is None:
        return
    _guard = True
    try:
        current_frame = float(scene.frame_current)
        sid = scene.as_pointer()
        previous_frame = _last_frame_by_scene.get(sid)
        # The first depsgraph pass is initialization, not a timeline change.
        # Treating it as frame_changed used to suppress the very first G/R/S
        # auto-capture and then snapshot the edited value as if nothing changed.
        frame_changed = previous_frame is not None and abs(previous_frame - current_frame) > 1.0e-9
        _last_frame_by_scene[sid] = current_frame

        # Hot path: playback can generate several depsgraph callbacks per
        # displayed frame.  The compiled runtime Action is evaluated directly
        # by Blender, so none of the editor-maintenance work below is needed.
        # Running mark/adopt/NLA/marker/timing scans here was expensive enough
        # to make real-time playback visibly skip frames.
        if _is_playing(scene):
            return

        # Blender temporarily nests selected NLA strips in an internal
        # ``Temp-Meta`` while G/S is modal.  Do not run any SEQ topology
        # repair/upgrade during that window; the direct strips are temporarily
        # absent and older code interpreted that as "no Attach block", creating
        # tiny duplicate fragments on every depsgraph callback.
        if _scene_has_temp_nla_meta(scene):
            return

        # Paused timeline stepping/scrubbing is handled immediately by
        # seq_frame_change_post().  depsgraph_update_post is intentionally not
        # an animation evaluator: Blender can coalesce/delay these callbacks
        # while the user drags the playhead, which was the source of the visible
        # stair-step motion.  Consume the frame-change pass here without doing
        # any editor-maintenance work.
        if frame_changed:
            for obj in _scene_members(scene):
                _snapshot(obj)
            return

        updated_objects = set()
        if depsgraph is not None:
            for update in depsgraph.updates:
                item = getattr(update, "id", None)
                if isinstance(item, bpy.types.Object):
                    updated_objects.add(item)

        # New/reparented raw model meshes receive the same mesh contract as
        # imported model meshes, including TAWSO.
        candidates = updated_objects or set(scene.objects)
        for obj in candidates:
            if obj.type == 'ARMATURE' and (obj.get(PROP_MODEL_ROOT) or "bw_model_source_path" in obj):
                mark_wot_model_tree(obj)
            elif obj.type == 'MESH':
                _mark_mesh_if_under_wot_armature(obj)
            _auto_adopt_if_needed(obj)

        members = list(_scene_members(scene))
        for obj in members:
            # Bone authoring must behave exactly like stock Blender.  Do not run
            # SEQ Action/NLA cleanup, transform-curve separation or topology
            # normalization in response to every bone depsgraph update: those
            # operations can force an Action evaluation and overwrite an unkeyed
            # Pose Mode edit before the user can insert the next keyframe.
            if obj.type == 'ARMATURE' and str(getattr(obj, "mode", "OBJECT")) == 'POSE':
                _configure_seq_playback(obj, scene)
                active = getattr(getattr(obj, "animation_data", None), "action", None)
                if _has_pose_curves(active):
                    _remember_pose_action(obj, active)
                ensure_model_animation_markers(obj)
                continue

            _upgrade_seq_editor_tracks(obj, scene)
            # While a material source Action is open in Graph Editor, changing
            # its object-side value (or dragging a key) should update shading
            # immediately without requiring another frame step.
            try:
                active_action = getattr(getattr(obj, "animation_data", None), "action", None)
                if (active_action is not None and
                        not _is_seq_runtime_composite(active_action) and
                        str(active_action.get(PROP_SEQ_ACTION_OWNER, "") or "") == obj.name and
                        str(active_action.get(PROP_SEQ_TRACK_KEY, "") or "").upper() == "MATERIAL_PARAM"):
                    prop_name, value_type = _ensure_seq_value_property(obj, active_action, "MATERIAL_PARAM", "CURVE")
                    if prop_name and prop_name in obj:
                        value = obj[prop_name]
                        if value_type in {"COLOR", "VECTOR4"}:
                            value = list(value)
                        _apply_seq_material_value(obj, active_action, value)
            except Exception:
                pass
            _sanitize_transform(obj)
            separate_object_transform_curves(obj)
            if bool(obj.get(PROP_SEQ_ROOT, False)):
                _adopt_root_direct_transform_action(obj)
                seq_action = None
            else:
                seq_action = _cleanup_seq_transform_action(obj)
            if seq_action is not None:
                _remove_forbidden_fcurves(seq_action, seq_member_type(obj))
                seq_action = _cleanup_seq_transform_action(obj)
                if seq_action is not None:
                    _ensure_seq_transform_playback(obj, seq_action)
                    # Handlers/timers do not always have a playback-owning
                    # Screen context.  Re-apply the authoritative scene state
                    # after building the strip so playback_pre can never be
                    # undone by a depsgraph callback.
                    _set_seq_nla_enabled(obj, False)
                    # With playback stopped the seq_Transform NLA track is
                    # intentionally muted so G/R/S stays editable.  On an
                    # actual timeline change, evaluate the Action ourselves
                    # once to preserve normal paused scrubbing behavior.
                    if frame_changed and not _is_playing(scene):
                        _evaluate_seq_transform_at_frame(obj, seq_action, current_frame)

            changed = _transform_changed(obj)
            # G/R/S never creates a SEQ transform key automatically.  This is
            # deliberately identical to ordinary Blender editing: move the
            # object freely, then press I (or use Blender Auto Key) if that
            # transform should become animation data.  The previous 3.0 test
            # builds tried to auto-capture the very first placement, but the
            # resulting Action/NLA evaluation could fight Blender's modal
            # transform operator and make the object appear locked after the
            # first move.
            #
            # We only refresh our snapshot here.  Explicit object transform
            # keyframes on ordinary members are separated into seq_Transform;
            # SEQ Root keeps its native Blender object Action intact.
            was_updated = (not updated_objects) or (obj in updated_objects)
            if not frame_changed and not _is_playing(scene) and changed and was_updated:
                transform = (_root_direct_transform_action(obj, create=False)
                             if bool(obj.get(PROP_SEQ_ROOT, False))
                             else _get_seq_transform_action(obj, create=False))
                _st, active_interval = _active_attach_interval_at_frame(obj, current_frame)
                if (transform is None or not _action_has_keys(transform)) and active_interval is None:
                    # An unkeyed G/R/S edit is the member's static placement
                    # in SEQ-root space. Persist it so future Attach intervals
                    # use this value instead of their previous attached world pose.
                    _store_attach_static_basis(obj, obj.matrix_basis.copy())
                _snapshot(obj)

            if obj.type == 'ARMATURE':
                ensure_model_animation_markers(obj)

        # NLA authoring surfaces are independent from runtime pose strips.
        # Accept direct move/resize edits while paused so Root anim_processed
        # windows and nested sequence windows become authoritative immediately.
        try:
            _sync_all_nested_seq_strips(scene)
            _sync_root_animation_authoring_strips(scene)
            _sync_internal_seq_animation_timing(scene, _active_seq_root_from_context(bpy.context))
        except Exception:
            pass

        # Timing belongs to the animation object selected by the user, not the
        # union/max of every clip below this .seq.
        try:
            sync_selected_animation_timing(bpy.context, force=False)
        except Exception:
            pass

        # First evaluation at a new frame is playback/evaluation, not a user
        # transform edit. Refresh snapshots after Blender has evaluated Actions.
        if frame_changed:
            for obj in members:
                _snapshot(obj)
    finally:
        _guard = False


def _active_attach_interval_at_frame(obj, frame):
    marker = _seq_track_action(obj, "ATTACH")
    if marker is None:
        return None, None
    track = _attach_nla_track(obj, marker, create=False)
    if track is None:
        return None, None
    for strip in track.strips:
        action = getattr(strip, "action", None)
        if not _is_attach_interval_action(action, marker):
            continue
        if float(strip.frame_start) <= float(frame) < float(strip.frame_end):
            return strip, action
    return None, None


def _attach_selected_model(root, parent_name):
    if str(parent_name).startswith('__ROOT_ANIM__::') and root is not None:
        marker_name = str(parent_name).split('::', 1)[1]
        return _root_animation_target(bpy.data.objects.get(marker_name))
    return bpy.data.objects.get(parent_name)


def _attach_target_matrix(obj, interval):
    if obj is None or interval is None:
        return None
    root = find_seq_root(obj)
    parent_name = str(interval.get(PROP_SEQ_ATTACH_PARENT, "__ROOT__") or "__ROOT__")
    node_name = str(interval.get(PROP_SEQ_ATTACH_NODE, "__NONE__") or "__NONE__")
    if parent_name == "__ROOT__":
        try:
            return root.matrix_world.copy() if root is not None else None
        except Exception:
            return None
    target = _attach_selected_model(root, parent_name)
    if target is None:
        return None
    try:
        if node_name.startswith("BONE::") and getattr(target, "type", "") == 'ARMATURE':
            bone = target.pose.bones.get(node_name.split("::", 1)[1])
            if bone is not None:
                return target.matrix_world @ bone.matrix
        if node_name.startswith("OBJECT::"):
            child = bpy.data.objects.get(node_name.split("::", 1)[1])
            if child is not None:
                return child.matrix_world.copy()
        return target.matrix_world.copy()
    except Exception:
        return None


def _attach_bind_signature(interval):
    if interval is None:
        return ""
    try:
        parent_name = str(interval.get(PROP_SEQ_ATTACH_PARENT, "__ROOT__") or "__ROOT__")
        node_name = str(interval.get(PROP_SEQ_ATTACH_NODE, "__NONE__") or "__NONE__")
        return parent_name + "|" + node_name
    except Exception:
        return ""


def _clear_attach_bind(interval):
    if interval is None:
        return
    for key in (PROP_SEQ_ATTACH_BIND_MATRIX, PROP_SEQ_ATTACH_BIND_TARGET, PROP_SEQ_ATTACH_BIND_FRAME):
        try:
            if key in interval:
                del interval[key]
        except Exception:
            pass


def _capture_attach_bind(obj, interval, strip=None, target_matrix=None, frame=None):
    """Capture SEQ-root -> target-space conversion for one Attach block.

    The conversion is deliberately *not* the attached object's world matrix.
    At the bind instant: target @ bind @ seqLocal == root @ seqLocal, so Attach
    starts without a position/rotation jump.  Afterwards target/bone motion is
    inherited while the member's own seq_Transform keeps evaluating beneath it.
    """
    if obj is None or interval is None:
        return None
    root = find_seq_root(obj)
    if root is None:
        return None
    parent_name = str(interval.get(PROP_SEQ_ATTACH_PARENT, "__ROOT__") or "__ROOT__")
    if parent_name == "__ROOT__":
        bind = Matrix.Identity(4)
    else:
        if target_matrix is None:
            target_matrix = _attach_target_matrix(obj, interval)
        if target_matrix is None:
            return None
        try:
            bind = target_matrix.inverted_safe() @ root.matrix_world.copy()
        except Exception:
            return None
    flat = _matrix_to_flat_list(bind)
    if flat is None:
        return None
    try:
        interval[PROP_SEQ_ATTACH_BIND_MATRIX] = flat
        interval[PROP_SEQ_ATTACH_BIND_TARGET] = _attach_bind_signature(interval)
        if strip is not None:
            sampled_frame = frame
            if sampled_frame is None:
                try:
                    sampled_frame = float(bpy.context.scene.frame_current)
                except Exception:
                    sampled_frame = float(strip.frame_start)
            interval[PROP_SEQ_ATTACH_BIND_FRAME] = float(sampled_frame)
    except Exception:
        pass
    return bind


def _get_attach_bind(obj, interval, strip=None, target_matrix=None, frame=None):
    if obj is None or interval is None:
        return None
    signature = _attach_bind_signature(interval)
    try:
        stored_signature = str(interval.get(PROP_SEQ_ATTACH_BIND_TARGET, "") or "")
        stored = _matrix_from_flat_list(interval.get(PROP_SEQ_ATTACH_BIND_MATRIX, ()))
        stored_frame = float(interval.get(PROP_SEQ_ATTACH_BIND_FRAME, -1.0e30))
    except Exception:
        stored_signature, stored, stored_frame = "", None, -1.0e30

    start = float(strip.frame_start) if strip is not None else None
    start_changed = start is not None and abs(stored_frame - start) > 1.0e-6
    target_changed = stored_signature != signature
    if stored is None or target_changed:
        return _capture_attach_bind(obj, interval, strip=strip, target_matrix=target_matrix, frame=frame)

    # If the user moved the left edge of the interval, rebind when that exact
    # start frame is visited.  Until then keep the previous deterministic bind
    # rather than repeatedly deriving offsets from already-attached poses.
    if start_changed and frame is not None and abs(float(frame) - start) <= 1.0e-4:
        return _capture_attach_bind(obj, interval, strip=strip, target_matrix=target_matrix, frame=frame)
    return stored


def _object_cache_key(obj):
    try:
        return int(obj.as_pointer())
    except Exception:
        return obj.name


def _matrix_to_flat_list(matrix):
    try:
        return [float(matrix[r][c]) for r in range(4) for c in range(4)]
    except Exception:
        return None


def _matrix_from_flat_list(values):
    try:
        vals = list(values)
        if len(vals) != 16:
            return None
        return Matrix((
            vals[0:4],
            vals[4:8],
            vals[8:12],
            vals[12:16],
        ))
    except Exception:
        return None


def _store_attach_static_basis(obj, matrix=None):
    """Remember the member's ordinary SEQ-root-local transform.

    Attach preview must never use the already-attached matrix from the previous
    frame as its new local offset; doing so compounds the parent transform every
    frame (the 20x/30x movement bug).  For members without seq_Transform keys,
    this persistent matrix is the authoritative local placement.
    """
    if obj is None:
        return None
    if matrix is None:
        try:
            matrix = obj.matrix_basis.copy()
        except Exception:
            return None
    try:
        matrix = matrix.copy()
    except Exception:
        return None
    key = _object_cache_key(obj)
    _attach_static_basis_by_object[key] = matrix.copy()
    flat = _matrix_to_flat_list(matrix)
    if flat is not None:
        try:
            obj[PROP_SEQ_ATTACH_BASE_MATRIX] = flat
        except Exception:
            pass
    return matrix


def _get_attach_static_basis(obj):
    if obj is None:
        return None
    key = _object_cache_key(obj)
    cached = _attach_static_basis_by_object.get(key)
    if cached is not None:
        try:
            return cached.copy()
        except Exception:
            pass
    try:
        stored = _matrix_from_flat_list(obj.get(PROP_SEQ_ATTACH_BASE_MATRIX, ()))
    except Exception:
        stored = None
    if stored is not None:
        _attach_static_basis_by_object[key] = stored.copy()
        return stored.copy()
    try:
        return _store_attach_static_basis(obj, obj.matrix_basis.copy())
    except Exception:
        return None


def _seq_local_basis_at_frame(obj, frame):
    """Return the *unattached* SEQ-root-local basis for this frame.

    The function deliberately evaluates only the source seq_Transform action,
    never an already attached world matrix.  Missing transform channels fall
    back to the member's persistent static SEQ-root-local placement.
    """
    if obj is None:
        return None
    base = _get_attach_static_basis(obj)
    if base is None:
        try:
            base = obj.matrix_basis.copy()
        except Exception:
            return None
    try:
        obj.matrix_basis = base.copy()
    except Exception:
        pass
    if bool(obj.get(PROP_SEQ_ROOT, False)):
        action = _root_direct_transform_action(obj, create=False)
    else:
        action = _get_seq_transform_action(obj, create=False)
    if action is not None and _action_has_keys(action):
        _evaluate_seq_transform_at_frame(obj, action, frame)
    try:
        return obj.matrix_basis.copy()
    except Exception:
        return base.copy()


def _active_attach_parent_member(obj, frame, member_names):
    _strip, interval = _active_attach_interval_at_frame(obj, frame)
    if interval is None:
        return None
    parent_name = str(interval.get(PROP_SEQ_ATTACH_PARENT, "__ROOT__") or "__ROOT__")
    if parent_name in {"", "__ROOT__"}:
        return None
    return member_names.get(parent_name)


def _attach_evaluation_order(members, frame, frame_by_object=None):
    """Targets first, then members attached to them.

    Nested resources evaluate Attach in *their own local SEQ time*.  The optional
    ``frame_by_object`` mapping therefore supplies the already-resolved local
    frame for every member while retaining the old single-frame API elsewhere.
    """
    members = list(members or ())
    by_name = {obj.name: obj for obj in members if obj is not None}
    result, visiting, done = [], set(), set()

    def local_frame(obj):
        if frame_by_object is None:
            return float(frame)
        return float(frame_by_object.get(_object_cache_key(obj), frame))

    def visit(obj):
        key = _object_cache_key(obj)
        if key in done:
            return
        if key in visiting:
            # Cyclic Attach is invalid; break the cycle deterministically.
            return
        visiting.add(key)
        parent = _active_attach_parent_member(obj, local_frame(obj), by_name)
        if parent is not None and parent is not obj:
            visit(parent)
        visiting.discard(key)
        done.add(key)
        result.append(obj)

    for obj in members:
        if obj is not None:
            visit(obj)
    return result


def _apply_attach_preview(obj, frame, local_basis=None):
    """Interpret the member's SEQ transform directly in target-local space.

    Attach is a coordinate-space switch, not a keep-world parenting operation.
    While the interval is active the selected object/bone is the local origin:

        world = AttachTarget(frame) @ seqLocalTransform(frame)

    There is deliberately no bind/inverse matrix captured at the interval start.
    Therefore a target that is already translated/rotated when Attach begins is
    used as the origin immediately, instead of only copying the target's delta
    from the attach-start frame.  When the interval ends the member immediately
    returns to SEQ-root space using the same seqLocalTransform.

    ``local_basis`` is always evaluated from the unattached source transform, so
    target motion can never feed back into the next frame and compound.
    """
    if obj is None:
        return False
    if local_basis is None:
        local_basis = _seq_local_basis_at_frame(obj, frame)
    if local_basis is None:
        return False

    # Always establish the ordinary root-local state first.  This makes the
    # attach end boundary exact and prevents previous attached matrices from
    # leaking into the next frame's local offset.
    try:
        obj.matrix_basis = local_basis.copy()
    except Exception:
        pass

    strip, interval = _active_attach_interval_at_frame(obj, frame)
    if strip is None or interval is None:
        return False

    target_matrix = _attach_target_matrix(obj, interval)
    if target_matrix is None:
        return False
    try:
        # The selected target/node is the coordinate-system origin.  Reinterpret
        # the member's own SEQ-local transform in that space; do not preserve the
        # pre-attach world pose and do not apply a start-frame inverse/bind.
        obj.matrix_world = target_matrix @ local_basis
        return True
    except Exception:
        return False


def _evaluate_seq_member_paused_base(obj, frame):
    """Evaluate independent source tracks, but do not compose Attach yet."""
    local_basis = _seq_local_basis_at_frame(obj, frame)
    for action in _iter_seq_track_actions(obj) or ():
        _evaluate_seq_property_action_at_frame(obj, action, frame)
    return local_basis


def _evaluate_seq_member_paused(obj, frame):
    # Compatibility wrapper for call sites that need one member immediately.
    local_basis = _evaluate_seq_member_paused_base(obj, frame)
    _apply_attach_preview(obj, frame, local_basis=local_basis)
    _snapshot(obj)


def _apply_seq_member_runtime_base(obj, frame):
    """Restore/evaluate the member in its owning SEQ's *local* frame.

    Top-level runtime Actions are still useful for dense pose playback, but
    nested resources cannot trust Blender's global-frame custom-property values.
    Evaluate SEQ property Actions explicitly at the already-mapped local frame.
    """
    local_basis = _seq_local_basis_at_frame(obj, frame)
    for action in _iter_seq_track_actions(obj) or ():
        _evaluate_seq_property_action_at_frame(obj, action, frame)
    return local_basis


def _apply_seq_member_runtime_preview(obj, frame):
    # Compatibility wrapper. The scene handler below uses a two-pass target
    # first evaluation so chains of Attach intervals are deterministic.
    local_basis = _apply_seq_member_runtime_base(obj, frame)
    _apply_attach_preview(obj, frame, local_basis=local_basis)


def _seq_sound_runtime_key(obj, interval):
    try:
        return (int(obj.as_pointer()), int(interval.as_pointer()))
    except Exception:
        return (getattr(obj, "name", ""), getattr(interval, "name", ""))


def _iter_seq_sound_blocks(scene):
    """Yield authored Sound interval resources with their visible NLA range."""
    for obj in list(_scene_members(scene)):
        if seq_member_type(obj) != MEMBER_SOUND:
            continue
        for marker in list(_iter_seq_track_actions(obj, "SOUND") or ()):
            track = _sound_nla_track(obj, marker, create=False)
            if track is None:
                continue
            for strip in _iter_nla_strips_recursive(track.strips):
                interval = getattr(strip, "action", None)
                if not _is_sound_interval_action(interval, marker):
                    continue
                try:
                    start = float(strip.frame_start)
                    end = float(strip.frame_end)
                except Exception:
                    continue
                event_name = str(interval.get(PROP_SEQ_SOUND_EVENT, "") or "").strip()
                yield obj, marker, strip, interval, start, end, event_name


def _seq_sound_runtime_stop(scene=None):
    """Stop SEQ playback voices and discard their interval runtime state."""
    if scene is None:
        states = list(_seq_sound_runtime_state_by_scene.values())
        _seq_sound_runtime_state_by_scene.clear()
    else:
        sid = _scene_playback_key(scene)
        state = _seq_sound_runtime_state_by_scene.pop(sid, None)
        states = [state] if state else []
    # play_event() registers handles in sound_io.runtime too.  Clearing through
    # its public stop_all() prevents stopped handles from accumulating between
    # repeated Space-play tests.
    try:
        from ..sound_io.runtime import stop_all
        stop_all()
    except Exception:
        for state in states:
            if not state:
                continue
            for item in (state.get("active") or {}).values():
                try:
                    item.get("handle").stop()
                except Exception:
                    pass


def _seq_sound_runtime_event_record(obj, event_name):
    name = str(event_name or "").strip()
    if not name:
        return None, None
    try:
        return _ensure_seq_sound_event(obj, name, bpy.context, create_new=False)
    except Exception as exc:
        err_key = (getattr(obj, "name", ""), name, str(exc))
        if err_key not in _seq_sound_runtime_errors:
            _seq_sound_runtime_errors.add(err_key)
            print("[WoT SEQ Sound] Event %s could not be imported for %s: %s" % (name, getattr(obj, "name", "Sound"), exc))
        return None, None


def _seq_sound_runtime_start_block(scene, state, obj, strip, interval, event_name):
    name = str(event_name or "").strip()
    if not name:
        return None
    key = _seq_sound_runtime_key(obj, interval)
    if key in state.setdefault("active", {}):
        return state["active"][key]
    col, rec = _seq_sound_runtime_event_record(obj, name)
    if col is None or rec is None:
        return None
    try:
        from ..sound_io.runtime import play_event
        # Start with volume 1.0 so the returned handle's volume contains only
        # Wwise/HIRC gain. The SEQ Volume curve is multiplied on top every frame.
        handle = play_event(col, name, obj.matrix_world.translation.copy(), volume=1.0)
        try:
            event_gain = float(handle.volume)
        except Exception:
            event_gain = 1.0
        item = {
            "handle": handle,
            "object": obj,
            "strip": strip,
            "interval": interval,
            "event_name": name,
            "event_gain": event_gain,
        }
        state["active"][key] = item
        return item
    except Exception as exc:
        err_key = (getattr(obj, "name", ""), name, str(exc))
        if err_key not in _seq_sound_runtime_errors:
            _seq_sound_runtime_errors.add(err_key)
            print("[WoT SEQ Sound] playback %s: %s" % (name, exc))
        return None


def _seq_sound_switch_enabled(obj, frame):
    """Compatibility preview hook. A .seq Switch key is a Wwise string payload.

    It is not a boolean/toggle mute control. The Wwise preview runtime does not
    currently expose arbitrary Switch Group/State application, so authored
    switch keys remain export data and must never mute the owner by parity.
    """
    return True


def _seq_sound_runtime_update_voice(item, frame):
    if not item:
        return
    handle = item.get("handle")
    obj = item.get("object")
    if handle is None or obj is None:
        return
    volume = _seq_sound_current_volume(obj, frame)
    # Switch keys are Wwise string payloads, not boolean mute toggles. Until the
    # preview runtime supports Switch Group/State application they are export-only.
    enabled = _seq_sound_switch_enabled(obj, frame)
    try:
        handle.volume = max(0.0, float(item.get("event_gain", 1.0)) * float(volume) * (1.0 if enabled else 0.0))
    except Exception:
        pass
    try:
        # play_event() uses a real 3D source whenever the scene has a listener
        # camera. Keep that source on the final Attach/seq_Transform position.
        handle.location = tuple(obj.matrix_world.translation)
    except Exception:
        pass


def _seq_sound_runtime_begin(scene, frame):
    sid = _scene_playback_key(scene)
    _seq_sound_runtime_stop(scene)
    state = {"last_frame": float(frame), "active": {}}
    _seq_sound_runtime_state_by_scene[sid] = state

    # Resolve/import every referenced stock Event before frame playback starts;
    # decoding the actual WEM remains lazy in sound_io.runtime.play_event().
    blocks = list(_iter_seq_sound_blocks(scene))
    for obj, _marker, _strip, _interval, _start, _end, event_name in blocks:
        if event_name:
            _seq_sound_runtime_event_record(obj, event_name)

    # Starting Space from inside a Sound block should be audible immediately.
    # Wwise preview currently starts the Event at its beginning (no media seek),
    # which is deterministic and preferable to remaining silent until a loop.
    for obj, _marker, strip, interval, start, end, event_name in blocks:
        if start <= float(frame) < end:
            item = _seq_sound_runtime_start_block(scene, state, obj, strip, interval, event_name)
            _seq_sound_runtime_update_voice(item, frame)


def _seq_sound_runtime_tick(scene, frame):
    sid = _scene_playback_key(scene)
    state = _seq_sound_runtime_state_by_scene.get(sid)
    if state is None:
        _seq_sound_runtime_begin(scene, frame)
        state = _seq_sound_runtime_state_by_scene.get(sid)
        if state is None:
            return
    current = float(frame)
    previous = float(state.get("last_frame", current))

    # Timeline loop/restart/backward jump: old Event instances must not survive
    # into the new pass. Rebuild state from the new frame.
    if current < previous - 1.0e-6:
        _seq_sound_runtime_begin(scene, current)
        return

    for obj, _marker, strip, interval, start, _end, event_name in _iter_seq_sound_blocks(scene):
        key = _seq_sound_runtime_key(obj, interval)
        if key not in state["active"] and previous < start <= current + 1.0e-6:
            _seq_sound_runtime_start_block(scene, state, obj, strip, interval, event_name)

    # Volume/Switch and 3D position continue to follow their animated owner for
    # all voices posted during this playback pass. Event lifetime itself remains
    # Wwise/aud controlled; Play Till End/One Shot metadata is preserved for the
    # eventual .seq codec rather than guessed here.
    for item in list(state["active"].values()):
        _seq_sound_runtime_update_voice(item, current)

    state["last_frame"] = current


def _ensure_model_pose_preview_from_nla(obj):
    if obj is None or getattr(obj, 'type', '') != 'ARMATURE':
        return
    lane = _seq_model_animation_track(obj)
    if lane is None or not _iter_model_pose_strips(obj):
        return
    ad = getattr(obj, 'animation_data', None)
    if ad is None:
        return
    current = getattr(ad, 'action', None)
    # Legacy imported NLA windows used HOLD: Blender extrapolates the first
    # pose backwards to frame 1. Upgrade those strips to HOLD_FORWARD once,
    # preserving their authored start/end/source keys.
    for st in _iter_model_pose_strips(obj):
        try:
            if st.extrapolation != 'HOLD_FORWARD':
                st.extrapolation = 'HOLD_FORWARD'
        except Exception:
            pass
    is_pose_source = any(getattr(st, 'action', None) == current for st in _iter_model_pose_strips(obj))
    # Do not detach an independent SEQ object/material property source. Only
    # direct, absolute-time bone Actions and stale generated runtimes are wrong.
    if is_pose_source or _is_seq_runtime_composite(current):
        try:
            ad.action = None
        except Exception:
            return
    try:
        if not ad.use_nla:
            ad.use_nla = True
        if lane.mute:
            lane.mute = False
        lane.is_solo = False
    except Exception:
        pass


def _pose_strip_at_frame(obj, frame):
    return next((st for st in _iter_model_pose_strips(obj)
                 if float(st.frame_start) - 1.0e-6 <= float(frame) < float(st.frame_end) - 1.0e-6), None)


def _switch_model_pose_edit_by_frame(obj, frame):
    if obj is None or getattr(obj, 'type', None) != 'ARMATURE':
        return
    if str(getattr(obj, 'mode', 'OBJECT')) != 'POSE':
        return
    if bool(getattr(bpy.context.scene, 'is_nla_tweakmode', False)):
        return
    ad = getattr(obj, 'animation_data', None)
    if ad is None:
        return
    chosen = _pose_strip_at_frame(obj, frame)
    wanted = getattr(chosen, 'action', None) if chosen is not None else None
    current = getattr(ad, 'action', None)
    if current is wanted:
        return
    # Leave freshly created, not-yet-keyed Actions untouched, so Blender's
    # own I/Auto-Key event can finish before the deferred strip creation.
    if current is not None and not _has_pose_curves(current) and not _is_seq_runtime_composite(current):
        return
    try:
        if wanted is None and current is not None and not any(
                getattr(st, 'action', None) == current for st in _iter_model_pose_strips(obj)):
            return  # user has a separately authored Action; do not clobber it
        ad.action = wanted
        ad.use_nla = False
    except (ReferenceError, RuntimeError):
        pass




@persistent
def seq_frame_change_post(scene, depsgraph):
    """Evaluate every SEQ resource using its own local timeline.

    A nested SEQ is a scheduled resource instance, not a permanently-active
    child collection.  Parent scene time is mapped into that resource's local
    Start/End only while its ``sequence`` frame is active; outside the placement
    all of its members are deactivated immediately.
    """
    global _guard
    if scene is None or _guard or _pose_undo_blocked:
        return
    _guard = True
    try:
        scene_frame = float(scene.frame_current_final) if hasattr(scene, "frame_current_final") else float(scene.frame_current)
        playing = _is_playing(scene)
        members = list(_scene_members(scene))
        local_bases = {}
        local_frames = {}
        active_members = []
        try:
            preview_root = _active_seq_root_from_context(bpy.context)
        except Exception:
            preview_root = None
        _sync_internal_seq_animation_timing(scene, preview_root)
        # This runs on timeline changes, not on an Undo-sensitive depsgraph pass.
        if not playing and not bool(getattr(scene, 'is_nla_tweakmode', False)):
            for obj in members:
                if getattr(obj, 'type', None) == 'ARMATURE':
                    _enforce_model_pose_strip_timing(obj, scene=scene)

        # A paused, ordinary Action slot would play source keys at absolute
        # scene time (often starting at frame 1). Restore the native timed NLA
        # evaluator on every relevant frame change, but leave Pose Mode and
        # NLA Tweak Mode fully in Blender's hands while authoring.
        if not playing:
            for obj in members:
                try:
                    if (getattr(obj, 'type', '') == 'ARMATURE' and
                            seq_member_type(obj) == MEMBER_MODEL and
                            str(getattr(obj, 'mode', 'OBJECT')) != 'POSE' and
                            not bool(getattr(scene, 'is_nla_tweakmode', False))):
                        _ensure_model_pose_preview_from_nla(obj)
                    else:
                        _switch_model_pose_edit_by_frame(obj, scene_frame)
                except Exception:
                    pass

        # First pass: resolve each member's owning SEQ local time and lifetime.
        for obj in members:
            local_frame, active = _seq_member_frame(obj, scene_frame, scene, preview_root)
            key = _object_cache_key(obj)
            local_frames[key] = float(local_frame)
            _set_seq_interval_activity(obj, active)
            if not active:
                continue
            active_members.append(obj)
            if playing:
                basis = _apply_seq_member_runtime_base(obj, local_frame)
            else:
                basis = _evaluate_seq_member_paused_base(obj, local_frame)
            if basis is not None:
                local_bases[key] = basis.copy()

        # Second pass: Attach dependencies are evaluated in the same local time
        # domain as the object that owns the Attach track.
        for obj in _attach_evaluation_order(active_members, scene_frame, frame_by_object=local_frames):
            key = _object_cache_key(obj)
            basis = local_bases.get(key)
            local_frame = local_frames.get(key, scene_frame)
            _apply_attach_preview(obj, local_frame, local_basis=basis)
            if not playing:
                _snapshot(obj)

        # Sound posts after Attach so 3D Event emitters use the final world
        # position for this frame. Manual timeline scrubbing remains silent.
        if playing:
            _seq_sound_runtime_tick(scene, scene_frame)
    finally:
        _guard = False


@persistent
def seq_depsgraph_update(scene, depsgraph):
    _sync_scene(scene, depsgraph, auto_capture=True)


@persistent
def seq_animation_playback_pre(scene, depsgraph):
    """Use native NLA for bone poses and a runtime Action for other sources.

    Space playback must evaluate exactly the same seq_ModelAnimation strip
    windows that manual NLA scrubbing does. A temporary active Action may
    combine object/material tracks but it never contains model pose curves.
    """
    sid = _scene_playback_key(scene)
    _playback_active_by_scene[sid] = True
    scene_state = {}
    try:
        current_frame = float(scene.frame_current_final) if hasattr(scene, "frame_current_final") else float(scene.frame_current)
        try:
            _sync_internal_seq_animation_timing(scene, _active_seq_root_from_context(bpy.context))
        except Exception:
            pass
        for obj in list(_scene_members(scene)):
            # Never overwrite the remembered root-local placement with an
            # already-attached preview matrix. Only refresh static placement
            # outside Attach, and only for members without transform keys.
            transform = (_root_direct_transform_action(obj, create=False)
                         if bool(obj.get(PROP_SEQ_ROOT, False))
                         else _get_seq_transform_action(obj, create=False))
            _st, active_interval = _active_attach_interval_at_frame(obj, current_frame)
            if (transform is None or not _action_has_keys(transform)) and active_interval is None:
                try:
                    _store_attach_static_basis(obj, obj.matrix_basis.copy())
                except Exception:
                    pass
            else:
                _get_attach_static_basis(obj)
            _configure_seq_playback(obj, scene)
            # Native NLA is the ONLY bone-pose evaluator for both paused
            # scrubbing and Space playback. The temporary composite may still
            # carry SEQ transform/material curves, but never pose curves.
            native_pose = bool(
                getattr(obj, 'type', '') == 'ARMATURE' and
                any(_has_pose_curves(getattr(st, 'action', None))
                    for st in _iter_model_pose_strips(obj))
            )
            runtime = _build_seq_runtime_action(obj, include_pose=not native_pose)
            if runtime is None and not native_pose:
                continue

            obj.animation_data_create()
            ad = obj.animation_data
            try:
                key = int(obj.as_pointer())
            except Exception:
                key = obj.name
            scene_state[key] = {
                "object": obj,
                "previous_action": getattr(ad, "action", None),
                "use_nla": bool(getattr(ad, "use_nla", True)),
                "native_pose_nla": native_pose,
            }

            _set_seq_runtime_tracks_enabled(obj, False)
            try:
                # For pose: exactly the same native NLA evaluated when the user
                # drags the playhead; for all other sources: compiled Action.
                ad.action = runtime
                ad.use_nla = bool(native_pose)
                if native_pose:
                    pose_lane = _seq_model_animation_track(obj)
                    if pose_lane is not None:
                        pose_lane.mute = False
                        pose_lane.is_solo = False
                        for pose_strip in _iter_model_pose_strips(obj):
                            pose_strip.mute = False
                            pose_strip.extrapolation = 'HOLD_FORWARD'
            except (ReferenceError, RuntimeError, TypeError, ValueError):
                pass
        _runtime_playback_state_by_scene[sid] = scene_state
        _seq_sound_runtime_begin(scene, current_frame)
    except Exception:
        _runtime_playback_state_by_scene[sid] = scene_state


@persistent
def seq_animation_playback_post(scene, depsgraph):
    """Detach generated runtime Actions and return to ordinary edit mode."""
    sid = _scene_playback_key(scene)
    _playback_active_by_scene[sid] = False
    _seq_sound_runtime_stop(scene)
    state = _runtime_playback_state_by_scene.pop(sid, {})
    try:
        for item in state.values():
            obj = item.get("object")
            if obj is None:
                continue
            ad = getattr(obj, "animation_data", None)
            if ad is None:
                continue

            # Save the exact pose reached by the compiled Action before it is
            # detached, so stopping playback does not visually jump.
            held = _capture_object_edit_state(obj)
            previous = item.get("previous_action")
            if _is_seq_runtime_composite(previous):
                previous = None

            # The user may have opened a source track with > while playback was
            # already running.  In that case ``previous_action`` is deliberately
            # stale (it was captured by playback_pre), so restoring it would make
            # the Graph Editor and its WoT SEQ N-panel disappear on Space-stop.
            # The explicit editor pin is newer user intent and wins.
            pinned = _pinned_seq_source_action(obj)
            restore_action = pinned if pinned is not None else previous
            if _iter_model_pose_strips(obj) and not bool(getattr(scene, 'is_nla_tweakmode', False)):
                if (_is_seq_runtime_composite(restore_action) or
                    any(getattr(st, 'action', None) == restore_action for st in _iter_model_pose_strips(obj))):
                    restore_action = None
            try:
                ad.action = restore_action
            except Exception:
                pass
            try:
                ad.use_nla = False if pinned is not None else bool(item.get("use_nla", True))
            except Exception:
                pass
            _set_seq_runtime_tracks_enabled(obj, False)
            _set_seq_nla_enabled(obj, False)
            if _iter_model_pose_strips(obj) and restore_action is None:
                _ensure_model_pose_preview_from_nla(obj)
            _restore_object_edit_state(obj, held)
            _snapshot(obj)
    except Exception:
        pass

    # Objects without a compiled runtime Action still need their editor topology
    # normalized after playback (for example a model with only a pose clip).
    try:
        for obj in list(_scene_members(scene)):
            _configure_seq_playback(obj, scene)
    except Exception:
        pass


@persistent
def seq_load_post(_dummy):
    global _last_active_object_ptr
    _last_frame_by_scene.clear()
    _last_transform.clear()
    _timing_selection_by_scene.clear()
    _last_scene_range_by_scene.clear()
    _playback_active_by_scene.clear()
    _runtime_playback_state_by_scene.clear()
    _seq_sound_runtime_state_by_scene.clear()
    _seq_sound_runtime_errors.clear()
    _attach_static_basis_by_object.clear()
    _last_active_object_ptr = None
    try:
        _sync_scene(bpy.context.scene, None, auto_capture=False)
    except Exception:
        pass


def _selected_seq_root(context):
    obj = getattr(context, "active_object", None)
    return find_seq_root(obj)


def _create_empty(name, parent=None, display='PLAIN_AXES', size=0.5):
    obj = bpy.data.objects.new(name, None)
    _link_object(obj, parent.users_collection[0] if parent and parent.users_collection else None)
    obj.empty_display_type = display
    obj.empty_display_size = size
    if parent is not None:
        _parent_keep_local(obj, parent)
    return obj


def _select_only(context, obj):
    try:
        for item in context.selected_objects:
            item.select_set(False)
    except Exception:
        pass
    obj.select_set(True)
    context.view_layer.objects.active = obj


class WOT_OT_AddSeq(bpy.types.Operator):
    bl_idname = "wot_seq.add_resource"
    bl_label = "New WoT SEQ"
    bl_description = "Create a standalone WoT .seq, or a child .seq interval below the selected SEQ Root"
    bl_options = {'REGISTER', 'UNDO'}

    seq_name: bpy.props.StringProperty(name="SEQ Name", default="NewSequence")
    resource_path: bpy.props.StringProperty(name="SEQ Resource Path", default="")
    start_frame: bpy.props.IntProperty(name="Start Frame", default=1)
    end_frame: bpy.props.IntProperty(name="End Frame", default=250, min=1)

    @classmethod
    def poll(cls, context):
        active = getattr(context, "active_object", None)
        root = find_seq_root(active) if active is not None else None
        if active is not None:
            try:
                if bool(active.get(PROP_SEQ_ROOT, False)):
                    root = active
            except Exception:
                pass
        if root is None:
            return True  # ordinary standalone resource
        return bool(active is not None and bool(active.get(PROP_SEQ_ROOT, False)))

    def invoke(self, context, event):
        self.start_frame = int(context.scene.frame_start)
        self.end_frame = int(max(context.scene.frame_end, context.scene.frame_start + 1))
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        layout = self.layout
        box = layout.box()
        active = getattr(context, "active_object", None)
        nested = bool(active is not None and bool(active.get(PROP_SEQ_ROOT, False)) and find_seq_root(active) is not None)
        box.label(text=("Child WoT SEQ for %s" % active.name if nested else "WoT SEQ Resource"), icon='ANIM')
        box.prop(self, "seq_name")
        from ..wot_vfs.path_picker import draw_operator_path
        draw_operator_path(box, self, 'resource_path', kind='SEQ')
        timing = layout.box()
        timing.label(text=("Child SEQ Local Range" if nested else "Global SEQ Range"), icon='TIME')
        row = timing.row(align=True)
        row.prop(self, "start_frame")
        row.prop(self, "end_frame")
        contents = layout.box()
        contents.label(text="Sequence Objects", icon='OUTLINER_COLLECTION')
        contents.label(text="Model / Particle / Light / Sound / child SEQ can be added after creation.")
        if nested:
            contents.label(text="Parent placement starts at frame %s." % context.scene.frame_current, icon='NLA')
            contents.label(text="Parent placement may be moved or shortened; child local Start/End stay independent.", icon='INFO')
        layout.label(text="All values have valid defaults; press OK to create immediately.", icon='INFO')

    def execute(self, context):
        active = getattr(context, "active_object", None)
        containing_root = find_seq_root(active) if active is not None else None
        if active is not None:
            try:
                if bool(active.get(PROP_SEQ_ROOT, False)):
                    containing_root = active
            except Exception:
                pass
        parent_model = None
        if containing_root is not None:
            if active is None or not bool(active.get(PROP_SEQ_ROOT, False)):
                self.report({'ERROR'}, "Select the SEQ Root to add a child SEQ.")
                return {'CANCELLED'}
            parent_model = active

        name = self.seq_name.strip() or "NewSequence"
        data = bpy.data.armatures.new(name + "_SEQRoot")
        data.display_type = 'WIRE'
        root = bpy.data.objects.new(name, data)
        _link_object(root)
        root.show_in_front = True
        root[PROP_SEQ_ROOT] = True
        root[PROP_SEQ_MEMBER] = MEMBER_MODEL
        root[PROP_MODEL_ROOT] = True
        root[PROP_SEQ_NAME] = name
        root[PROP_SEQ_ROOT_SYMBOLIC_NAME] = "Root"
        root[PROP_SEQ_RESOURCE] = ""
        root[PROP_SEQ_CAST_SHADOW] = False
        root[PROP_SEQ_SOURCE] = self.resource_path.strip().replace("\\", "/")
        _apply_transform_locks(root)
        _store_attach_static_basis(root, root.matrix_basis.copy())
        _snapshot(root)
        start = float(self.start_frame)
        end = float(max(self.end_frame, self.start_frame + 1))
        root["wot_seq_start_frame"] = start
        root["wot_seq_end_frame"] = end
        fps_base = float(getattr(context.scene.render, "fps_base", 1.0) or 1.0)
        fps = float(context.scene.render.fps) / fps_base if float(context.scene.render.fps) > 0 else 30.0
        root["wot_seq_duration"] = max(0.0, end - start) / fps if fps > 0.0 else 0.0

        if parent_model is not None:
            placement_start = float(context.scene.frame_current)
            try:
                mark_nested_seq(root, parent_model, context.scene, placement_start)
            except Exception as exc:
                self.report({'ERROR'}, str(exc))
                try:
                    bpy.data.objects.remove(root, do_unlink=True)
                except Exception:
                    pass
                return {'CANCELLED'}
        else:
            root.location = context.scene.cursor.location

        _select_only(context, root)
        try:
            sync_selected_animation_timing(context, force=True)
        except Exception:
            pass
        return {'FINISHED'}


class WOT_OT_AddModel(bpy.types.Operator):
    bl_idname = "wot_seq.add_model"
    bl_label = "New WoT Model"
    bl_description = "Create a WoT model Armature; inside a SEQ it becomes a model sequenceObject"
    bl_options = {'REGISTER', 'UNDO'}

    object_name: bpy.props.StringProperty(name="Name", default="Model")
    resource_path: bpy.props.StringProperty(name="Model Resource Path", default="")
    casts_shadow: bpy.props.BoolProperty(name="SEQ Cast Shadow", default=False)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=500)

    def draw(self, context):
        layout = self.layout
        box = layout.box()
        box.label(text="WoT Model Resource", icon='ARMATURE_DATA')
        box.prop(self, "object_name")
        from ..wot_vfs.path_picker import draw_operator_path
        draw_operator_path(box, self, 'resource_path', kind='MODEL')
        if _selected_seq_root(context) is not None:
            seq = layout.box()
            seq.label(text="Initial .SEQ Parameters", icon='ANIM')
            seq.prop(self, "casts_shadow")
            seq.label(text="Initial local transform is the SEQ root origin.")
        layout.label(text="Meshes added below this Armature use the WoT model mesh contract.", icon='INFO')

    def execute(self, context):
        name = self.object_name.strip() or "Model"
        raw_resource = str(self.resource_path or '').strip()
        from .resource_paths import logical_resource
        resource = logical_resource(raw_resource)
        # Folder, blank field -> intentional new empty MODEL. Explicit .model
        # or related visual resource -> import the real model with its geometry.
        valid_ext = ('.model', '.visual', '.visual_processed', '.primitives', '.primitives_processed')
        if raw_resource and raw_resource.lower().endswith(valid_ext):
            physical_file = os.path.abspath(bpy.path.abspath(raw_resource)) if os.path.isfile(bpy.path.abspath(raw_resource)) else ''
            if not resource and not physical_file:
                self.report({'ERROR'}, 'Selected model was not found: ' + raw_resource)
                return {'CANCELLED'}
            try:
                from ..wot_vfs import _index
                from ..wot_vfs.import_session import resolve_model_entry
                idx = _index(context)
                if resource and idx.lookup(resource):
                    resource = resolve_model_entry(idx, resource)
                elif resource and not resource.lower().endswith('.model'):
                    for suffix in ('.visual_processed', '.primitives_processed', '.visual', '.primitives'):
                        if resource.lower().endswith(suffix):
                            resource = resource[:-len(suffix)] + '.model'
                            break
            except Exception as exc:
                if resource and not resource.lower().endswith('.model'):
                    self.report({'ERROR'}, str(exc))
                    return {'CANCELLED'}
            try:
                from .importer import Seq3Importer, ImportReport
                importer = Seq3Importer(context, ImportReport('Add ' + name))
                seq_root = _selected_seq_root(context)
                seq_dir = str(seq_root.get('wot_seq_source_file', '') or '') if seq_root else ''
                seq_dir = os.path.dirname(seq_dir) if seq_dir else os.getcwd()
                ref = type('_Resource', (), {})()
                ref.name = name
                ref.resource = resource or physical_file
                obj = importer._import_model_resource(ref, seq_dir)
                if importer.report.failed:
                    try: bpy.data.objects.remove(obj, do_unlink=True)
                    except Exception: pass
                    raise RuntimeError('; '.join(importer.report.failed[:2]))
                # A loose desktop model is allowed for editing, but its
                # absolute Windows path cannot be used as a WoT VFS identity.
                if not resource:
                    obj['bw_model_resource_path'] = ''
                    obj[PROP_SEQ_RESOURCE] = ''
                if seq_root is not None:
                    mark_seq_member(obj, MEMBER_MODEL, seq_root, symbolic_name=name, resource_path=resource)
                    obj[PROP_SEQ_CAST_SHADOW] = bool(self.casts_shadow)
                    if not resource:
                        self.report({'WARNING'}, 'Local model imported; export Model dependency to create a WoT resource path')
                else:
                    obj.location = context.scene.cursor.location
                _select_only(context, obj)
                return {'FINISHED'}
            except Exception as exc:
                self.report({'ERROR'}, 'Model import failed: %s' % exc)
                return {'CANCELLED'}
        data = bpy.data.armatures.new(name)
        data.display_type = 'WIRE'
        obj = bpy.data.objects.new(name, data)
        _link_object(obj)
        obj[PROP_MODEL_ROOT] = True
        obj["bw_model_source_path"] = ""
        if resource and resource.lower().endswith('.model'):
            obj["bw_model_resource_path"] = resource
            obj["bw_export_filename"] = Path(resource).stem
        else:
            obj["bw_model_resource_path"] = ""
            obj["bw_export_filename"] = name
        root = _selected_seq_root(context)
        if root is not None:
            mark_seq_member(obj, MEMBER_MODEL, root, symbolic_name=name, resource_path=resource if resource.lower().endswith('.model') else '')
            obj[PROP_SEQ_CAST_SHADOW] = bool(self.casts_shadow)
        else:
            obj.location = context.scene.cursor.location
        _select_only(context, obj)
        return {'FINISHED'}


class WOT_OT_AddParticle(bpy.types.Operator):
    bl_idname = "wot_seq.add_particle"
    bl_label = "New WoT Particle"
    bl_description = "Create a real editable WoT .vfx resource; inside a SEQ it also becomes a particle sequenceObject"
    bl_options = {'REGISTER', 'UNDO'}

    object_name: bpy.props.StringProperty(name="Name", default="NewEffect.vfx")
    resource_path: bpy.props.StringProperty(name="VFX Resource Path", default="")
    lod_name: bpy.props.StringProperty(name="Initial LOD", default="LOD_0")
    emitter_name: bpy.props.StringProperty(name="Initial Emitter", default="Emitter")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=500)

    def draw(self, context):
        layout = self.layout
        box = layout.box()
        box.label(text="WoT Particle / VFX Resource", icon='PARTICLES')
        box.prop(self, "object_name")
        from ..wot_vfs.path_picker import draw_operator_path
        draw_operator_path(box, self, 'resource_path', kind='VFX')
        row = box.row(align=True)
        row.prop(self, "lod_name")
        row.prop(self, "emitter_name")
        if _selected_seq_root(context) is not None:
            layout.label(text="Will be created at the selected SEQ root origin.", icon='CON_CHILDOF')
        else:
            layout.label(text="Standalone .vfx resource; existing WoT VFX N-panel is used.", icon='INFO')
        layout.label(text="All values have valid defaults; press OK to create immediately.", icon='INFO')

    def execute(self, context):
        name = self.object_name.strip() or "NewEffect.vfx"
        seq_root = _selected_seq_root(context)
        try:
            from ..vfx_io.import_bw_vfx import create_editor_vfx_resource
            root, settings_obj = create_editor_vfx_resource(
                context,
                name=name,
                resource_path=self.resource_path.strip(),
                parent=seq_root,
                lod_name=self.lod_name.strip() or "LOD_0",
                emitter_name=self.emitter_name.strip() or "Emitter",
            )
        except Exception as exc:
            self.report({'ERROR'}, "Could not create WoT Particle/VFX: %s" % exc)
            return {'CANCELLED'}

        if seq_root is not None:
            mark_seq_member(root, MEMBER_PARTICLE, seq_root, symbolic_name=name, resource_path=self.resource_path)
        else:
            root.location = context.scene.cursor.location

        # Imported VFX leaves the editor on a real emitter/settings object. Do
        # the same here so the existing WoT VFX N-panel is immediately useful.
        _select_only(context, settings_obj or root)
        return {'FINISHED'}


class WOT_OT_AddLight(bpy.types.Operator):
    bl_idname = "wot_seq.add_light"
    bl_label = "New WoT Light"
    bl_description = "Create a SEQ-only Omni/Spot light"
    bl_options = {'REGISTER', 'UNDO'}

    object_name: bpy.props.StringProperty(name="Name", default="Light")
    light_kind: bpy.props.EnumProperty(
        name="Type",
        items=(("POINT", "Omni", "BigWorld omni light"), ("SPOT", "Spot", "BigWorld spot light")),
        default="POINT",
    )
    light_color: bpy.props.FloatVectorProperty(
        name="Color", subtype='COLOR', size=3, min=0.0, max=1.0, default=(1.0, 1.0, 1.0)
    )
    light_power: bpy.props.FloatProperty(name="Power", default=1000.0, min=0.0)
    light_radius: bpy.props.FloatProperty(name="Radius", default=0.25, min=0.0)
    spot_size_deg: bpy.props.FloatProperty(name="Spot Size (degrees)", default=45.0, min=1.0, max=179.0)
    spot_blend: bpy.props.FloatProperty(name="Spot Blend", default=0.15, min=0.0, max=1.0)

    @classmethod
    def poll(cls, context):
        return _selected_seq_root(context) is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=380)

    def draw(self, context):
        layout = self.layout
        box = layout.box()
        box.label(text="SEQ Light", icon='LIGHT')
        box.prop(self, "object_name")
        box.prop(self, "light_kind", expand=True)
        look = layout.box()
        look.label(text="Initial Light Settings", icon='LIGHT_DATA')
        look.prop(self, "light_color")
        look.prop(self, "light_power")
        look.prop(self, "light_radius")
        if self.light_kind == 'SPOT':
            look.prop(self, "spot_size_deg")
            look.prop(self, "spot_blend")
        layout.label(text="SEQ lights serialize Position + Rotation; Scale is disabled.", icon='INFO')

    def execute(self, context):
        root = _selected_seq_root(context)
        if root is None:
            self.report({'ERROR'}, "WoT Light is .seq-only. Select a WoT SEQ root or one of its members.")
            return {'CANCELLED'}
        name = self.object_name.strip() or "Light"
        data = bpy.data.lights.new(name=name, type=self.light_kind)
        try:
            data.color = tuple(float(v) for v in self.light_color)
            data.energy = float(self.light_power)
            data.shadow_soft_size = float(self.light_radius)
            if self.light_kind == 'SPOT':
                data.spot_size = math.radians(float(self.spot_size_deg))
                data.spot_blend = float(self.spot_blend)
        except Exception:
            pass
        obj = bpy.data.objects.new(name, data)
        _link_object(obj, root.users_collection[0] if root.users_collection else None)
        mark_seq_member(obj, MEMBER_LIGHT, root, symbolic_name=name)
        obj.wot_seq_light_kind = self.light_kind
        _select_only(context, obj)
        return {'FINISHED'}


class WOT_OT_AddSound(bpy.types.Operator):
    bl_idname = "wot_seq.add_sound"
    bl_label = "New WoT Sound"
    bl_description = "Create a SEQ Sound object and immediately bind/import its first Wwise Event"
    bl_options = {'REGISTER', 'UNDO'}

    object_name: bpy.props.StringProperty(name="Name", default="Sound")
    event_mode: bpy.props.EnumProperty(
        name="Event Source",
        items=(
            ('EXISTING', "Existing WoT Event", "Find this Event by name in WoT audioww banks and import it into Blender"),
            ('NEW', "New Editable Event", "Create a new editable Wwise Event in this SEQ sound project"),
        ),
        default='EXISTING',
    )
    event_name: bpy.props.StringProperty(name="Event Name", default="")

    @classmethod
    def poll(cls, context):
        return _selected_seq_root(context) is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        layout = self.layout
        box = layout.box()
        box.label(text="SEQ Sound Object", icon='SPEAKER')
        box.prop(self, "object_name")
        event_box = layout.box()
        event_box.label(text="Initial Wwise Event", icon='SOUND')
        event_box.prop(self, "event_mode", expand=True)
        event_box.prop(self, "event_name")
        if self.event_mode == 'EXISTING':
            event_box.label(text="The Event is resolved from WoT audio banks immediately.", icon='IMPORT')
        else:
            event_box.label(text="The Wwise editor opens after creation so audio/HIRC can be authored.", icon='INFO')
        behavior = layout.box()
        behavior.label(text="Initial .SEQ Parameters", icon='ANIM')
        behavior.label(text="Transform: Position only")
        behavior.label(text="A Sound interval block is created automatically at the current SEQ frame.")
        layout.label(text="Space playback posts the Event when its Sound block is reached.", icon='PLAY')

    def execute(self, context):
        root = _selected_seq_root(context)
        if root is None:
            self.report({'ERROR'}, "WoT Sound is .seq-only. Create/select a WoT SEQ first. Standalone audio uses a .bnk resource.")
            return {'CANCELLED'}
        event_name = str(self.event_name or "").strip()
        if not event_name:
            self.report({'ERROR'}, "Event Name is required")
            return {'CANCELLED'}
        name = self.object_name.strip() or "Sound"
        obj = _create_empty(name, parent=root, display='CONE', size=0.40)
        obj["wot_seq_sound"] = True
        mark_seq_member(obj, MEMBER_SOUND, root, symbolic_name=name)
        _select_only(context, obj)

        marker = None
        try:
            # Sound resources are useful immediately: one object starts with one
            # real interval resource and one Blender-side Wwise Event record.
            marker = create_seq_animation_track(obj, "SOUND", context.scene, event_name)
            col, _rec = _ensure_seq_sound_event(
                obj, event_name, context,
                create_new=(self.event_mode == 'NEW'),
            )
        except Exception as exc:
            try:
                if marker is not None:
                    remove_seq_animation_track(obj, marker)
            except Exception:
                pass
            try:
                bpy.data.objects.remove(obj, do_unlink=True)
            except Exception:
                pass
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

        if self.event_mode == 'NEW':
            if not _open_seq_wwise_editor(context, col, event_name):
                self.report({'WARNING'}, "Sound created, but no 3D View was available to open the Wwise editor")
        else:
            self.report({'INFO'}, "Imported WoT Event: %s" % event_name)
        return {'FINISHED'}


class WOT_OT_AddEffResource(bpy.types.Operator):
    bl_idname = "wot_seq.add_eff_resource"
    bl_label = "New WoT EFF"
    bl_description = "Create a standalone editable modern .eff resource using the existing VFX/EFF editor"
    bl_options = {'REGISTER', 'UNDO'}

    object_name: bpy.props.StringProperty(name="EFF Name", default="NewEffect.eff")
    resource_path: bpy.props.StringProperty(name="EFF Resource Path", default="")
    create_initial_vfx: bpy.props.BoolProperty(name="Create Initial Particle/VFX", default=True)
    initial_vfx_name: bpy.props.StringProperty(name="Initial VFX Name", default="NewEffect.vfx")
    initial_vfx_path: bpy.props.StringProperty(name="Initial VFX Resource Path", default="")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=520)

    def draw(self, context):
        layout = self.layout
        box = layout.box()
        box.label(text="WoT EFF Resource", icon='FORCE_TURBULENCE')
        box.prop(self, "object_name")
        from ..wot_vfs.path_picker import draw_operator_path
        draw_operator_path(box, self, 'resource_path', kind='VFX')
        box.prop(self, "create_initial_vfx")
        if self.create_initial_vfx:
            sub = box.box()
            sub.label(text="Initial Deferred Content", icon='PARTICLES')
            sub.prop(self, "initial_vfx_name")
            draw_operator_path(sub, self, 'initial_vfx_path', kind='VFX')
        layout.label(text="Uses the same EFF/VFX hierarchy and N-panel as imported resources.", icon='INFO')
        layout.label(text="All values have valid defaults; press OK to create immediately.", icon='INFO')

    def execute(self, context):
        name = self.object_name.strip() or "NewEffect.eff"
        try:
            from ..vfx_io.import_bw_vfx import create_editor_vfx_resource
            from ..vfx_io.eff_io import create_editor_eff
            root, _settings = create_editor_eff(
                context,
                name=name,
                resource_path=self.resource_path.strip(),
                vfx_creator=create_editor_vfx_resource,
                initial_vfx_name=self.initial_vfx_name.strip() or "NewEffect.vfx",
                initial_vfx_path=self.initial_vfx_path.strip(),
                create_initial_vfx=bool(self.create_initial_vfx),
            )
        except Exception as exc:
            self.report({'ERROR'}, "Could not create WoT EFF: %s" % exc)
            return {'CANCELLED'}
        root.location = context.scene.cursor.location
        _select_only(context, root)
        return {'FINISHED'}


def _seq_material_from_menu_context(self, context):
    """Resolve the material selected in the Shift+N Material submenu.

    ``UILayout.operator_menu_enum`` asks for dynamic enum items while Blender is
    constructing the hover submenu.  At that moment hidden operator properties
    assigned *after* ``operator_menu_enum()`` are not guaranteed to be visible
    to the enum callback.  That produced a misleading ``No parameters`` submenu
    even though the parent menu had already found valid parameters.

    The parent row now also passes the real Material ID through a Blender
    context pointer.  Prefer the explicit operator property when it is already
    available, otherwise use that context pointer.
    """
    name = str(getattr(self, "material_name", "") or "")
    mat = bpy.data.materials.get(name) if name else None
    if mat is not None:
        return mat
    try:
        mat = getattr(context, "wot_seq_material", None)
    except Exception:
        mat = None
    return mat


def _material_param_enum_items(self, context):
    obj = getattr(context, "active_object", None)
    mat = _seq_material_from_menu_context(self, context)
    items = []
    if obj is None or mat is None:
        return [("__NONE__", "No parameters", "")]
    for index, item in enumerate(_available_material_params(obj, mat)):
        display = item.get("material_name", item["name"])
        canonical = item.get("name", display)
        description = item["type"] if display == canonical else "%s (verified SEQ family: %s)" % (item["type"], canonical)
        items.append((item["key"], display, description))
    if not items:
        return [("__NONE__", "All parameters already animated", "")]
    return items


def _seq_editor_area_type(mode):
    mode = str(mode or "CURVE").upper()
    if mode == "INTERVAL":
        return 'NLA_EDITOR'
    if mode in {"BOOL", "TOGGLE", "STEP"}:
        # Boolean/state keys and one-shot toggle events are easier to author in
        # the Action/Dope Sheet editor: the X position is the event frame while
        # the actual state/value is edited from our WoT SEQ N-panel.
        return 'DOPESHEET_EDITOR'
    return 'GRAPH_EDITOR'


def _find_seq_bottom_animation_area(screen):
    """Return the existing bottom animation area without splitting the UI.

    The Animation workspace normally owns a Timeline/Dope Sheet at the bottom.
    Once we repurpose it for Graph/NLA it no longer has that original type, so
    keep all of our supported animation editor types eligible on later clicks.
    """
    if screen is None:
        return None
    supported = {'TIMELINE', 'DOPESHEET_EDITOR', 'GRAPH_EDITOR', 'NLA_EDITOR'}
    areas = [area for area in screen.areas if area.type in supported]
    if not areas:
        return None
    # Blender's area.y grows upward.  Prefer the lowest area and, when several
    # share that row, the widest one.  This is the existing bottom timeline in
    # the stock Animation workspace rather than a new/split region.
    areas.sort(key=lambda area: (int(getattr(area, 'y', 0)), -int(getattr(area, 'width', 0))))
    return areas[0]


def _prepare_seq_graph_space(space):
    """Make the reused Animation-workspace Graph Editor show SEQ object curves.

    MODEL members are Armatures.  Blender's Graph/DopeSheet filter state is
    stored per editor area and can survive a Timeline -> Graph conversion.  In
    particular an Armature channel can remain filtered even though its Action
    is the active object Action.  Light tracks do not expose this as often
    because their owner is a LIGHT object, which is why creating/editing a
    second Light track could appear to "fix" the material editor.
    """
    if space is None:
        return
    try:
        space.mode = 'FCURVES'
    except Exception:
        pass
    ds = getattr(space, 'dopesheet', None)
    if ds is None:
        return
    # Keep this editor focused on the selected SEQ owner while removing stale
    # text/error/datablock filters inherited from whatever the bottom area was
    # used for previously.
    for attr, value in (
        ('show_only_selected', True),
        ('show_only_errors', False),
        ('show_hidden', True),
        ('show_armatures', True),
        ('show_lights', True),
        ('show_meshes', True),
        ('show_materials', True),
        ('show_nodes', True),
        ('show_transforms', True),
    ):
        try:
            setattr(ds, attr, value)
        except Exception:
            pass
    for attr in ('filter_text', 'filter_fcurve_name'):
        try:
            setattr(ds, attr, '')
        except Exception:
            pass
    try:
        ds.filter_collection = None
    except Exception:
        pass


def _refresh_seq_curve_editor(window, obj_name, action_name, attempts=0):
    """Deferred Graph Editor refresh after Action/area changes.

    Changing the Animation workspace and converting its bottom Timeline into a
    Graph Editor can finish one UI tick before that Graph Editor has rebuilt its
    channel tree for the newly assigned Armature Action.  Calling view_all in
    the same tick then frames an empty channel list.  Playback or creating a
    second animated object forced a later rebuild, which is why the curves only
    appeared after Space in the reported case.
    """
    try:
        if window is None:
            return None
        screen = getattr(window, 'screen', None)
        if screen is None:
            return None
        area = _find_seq_bottom_animation_area(screen)
        if area is None or area.type != 'GRAPH_EDITOR':
            return None
        obj = bpy.data.objects.get(str(obj_name or ''))
        action = bpy.data.actions.get(str(action_name or ''))
        if obj is None or action is None:
            return None

        # Reassert the exact source Action after Blender has finished the area
        # type/workspace switch.  This is intentionally editor-only; runtime
        # playback still swaps in the compiled Action on Space.
        try:
            bpy.ops.object.select_all(action='DESELECT')
        except Exception:
            pass
        try:
            obj.hide_set(False)
            obj.select_set(True)
            bpy.context.view_layer.objects.active = obj
        except Exception:
            pass
        try:
            obj.animation_data_create()
            if getattr(obj.animation_data, 'action', None) is not action:
                obj.animation_data.action = action
            obj.animation_data.use_nla = False
        except Exception:
            pass

        space = getattr(area.spaces, 'active', None)
        _prepare_seq_graph_space(space)
        try:
            space.show_region_ui = True
        except Exception:
            pass

        # Directly-created FCurves are valid immediately, but force an ID/depsgraph
        # refresh here so Graph Editor's channel tree does not wait for playback.
        try:
            action.update_tag()
        except Exception:
            pass
        try:
            obj.update_tag(refresh={'OBJECT'})
        except Exception:
            try:
                obj.update_tag()
            except Exception:
                pass
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass

        for fc in _action_fcurves(action):
            try:
                fc.hide = False
            except Exception:
                pass
            try:
                fc.mute = False
            except Exception:
                pass
            try:
                fc.select = True
            except Exception:
                pass
            try:
                if fc.group is not None:
                    fc.group.mute = False
                    fc.group.lock = False
                    fc.group.select = True
            except Exception:
                pass
            for kp in getattr(fc, 'keyframe_points', ()):
                try:
                    kp.select_control_point = True
                except Exception:
                    pass

        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        if region is not None:
            with bpy.context.temp_override(
                window=window,
                screen=screen,
                area=area,
                region=region,
                active_object=obj,
                object=obj,
            ):
                try:
                    bpy.ops.graph.reveal(select=True)
                except Exception:
                    pass
                try:
                    bpy.ops.graph.select_all(action='SELECT')
                except Exception:
                    pass
                try:
                    bpy.ops.graph.view_all(include_handles=True)
                except Exception:
                    pass
        try:
            area.tag_redraw()
        except Exception:
            pass

        # One extra pass catches machines/workspaces where the channel tree is
        # rebuilt on the redraw *after* this timer.  Stop after two retries.
        if int(attempts) < 2:
            nxt = int(attempts) + 1
            bpy.app.timers.register(
                lambda: _refresh_seq_curve_editor(window, obj_name, action_name, nxt),
                first_interval=0.05 if nxt == 1 else 0.12,
            )
    except Exception:
        pass
    return None


def _configure_seq_animation_workspace(window, obj_name, action_name, mode):
    """Deferred UI part of Edit SEQ Animation.

    Workspace switching replaces Window.screen.  Doing this in a timer means
    we always mutate the *new* Animation workspace's bottom timeline instead
    of accidentally replacing the 3D View that contained the button.
    """
    try:
        if window is None:
            return None
        screen = window.screen
        area = _find_seq_bottom_animation_area(screen)
        if area is None:
            return None

        wanted = _seq_editor_area_type(mode)
        if area.type != wanted:
            area.type = wanted

        # The RNA objects survive the editor-type switch, but resolve them by
        # name here because the timer runs after the invoking operator returns.
        obj = bpy.data.objects.get(str(obj_name or ""))
        action = bpy.data.actions.get(str(action_name or ""))
        if obj is None or action is None:
            return None

        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        space = getattr(area.spaces, 'active', None)

        # Workspace changes can trigger depsgraph/editor maintenance between
        # the > operator and this deferred callback.  Re-assert the selected
        # source Action on the new Animation workspace so the Graph Editor and
        # its N-panel always open on the exact track the user requested.
        if wanted != 'NLA_EDITOR':
            try:
                obj.animation_data_create()
                obj.animation_data.action = action
                obj.animation_data.use_nla = False
            except Exception:
                pass

        if space is not None:
            try:
                space.show_region_ui = True
            except Exception:
                pass
            if wanted == 'GRAPH_EDITOR':
                _prepare_seq_graph_space(space)
        # Make the freshly-created channels immediately visible/selectable.
        # Earlier builds opened the correct editor but left it looking empty
        # because no F-Curve/channel was selected.
        if wanted in {'GRAPH_EDITOR', 'DOPESHEET_EDITOR'}:
            for fc in _action_fcurves(action):
                try:
                    fc.select = True
                except Exception:
                    pass
                for kp in getattr(fc, 'keyframe_points', ()):
                    try:
                        kp.select_control_point = True
                    except Exception:
                        pass
        if wanted == 'DOPESHEET_EDITOR' and space is not None:
            try:
                space.mode = 'ACTION'
            except Exception:
                pass

        if region is not None:
            with bpy.context.temp_override(
                window=window,
                screen=screen,
                area=area,
                region=region,
                active_object=obj,
                object=obj,
            ):
                if wanted == 'GRAPH_EDITOR':
                    try:
                        bpy.ops.graph.reveal(select=True)
                    except Exception:
                        pass
                    try:
                        bpy.ops.graph.select_all(action='SELECT')
                    except Exception:
                        pass
                    try:
                        bpy.ops.graph.view_all(include_handles=True)
                    except Exception:
                        pass
                elif wanted == 'NLA_EDITOR':
                    try:
                        bpy.ops.nla.view_all()
                    except Exception:
                        pass
                elif wanted == 'DOPESHEET_EDITOR':
                    try:
                        bpy.ops.action.view_all()
                    except Exception:
                        try:
                            bpy.ops.action.view_selected()
                        except Exception:
                            pass
        if wanted == 'GRAPH_EDITOR':
            try:
                bpy.app.timers.register(
                    lambda: _refresh_seq_curve_editor(window, obj.name, action.name, 0),
                    first_interval=0.02,
                )
            except Exception:
                pass
    except Exception:
        pass
    return None


def _focus_seq_action_editor(context, obj, action, mode="CURVE"):
    """Switch to Animation and reuse its bottom timeline for this SEQ source.

    This intentionally never splits/duplicates an area.  The same bottom editor
    is reused and changes type between Graph, NLA and Dope Sheet as needed.

    MODEL members are Armatures, and the user can legitimately click a SEQ
    property/material track while that Armature is still in Pose Mode.  These
    SEQ tracks are *object/property* Actions, not skeletal pose Actions.  Leaving
    the Armature in Pose Mode is fatal here because ``_configure_seq_playback``
    intentionally detaches any non-pose Action while paused to protect normal
    bone editing.  That made the material curves exist only while the generated
    runtime Action was installed during Space playback.

    Enter Object Mode before opening a SEQ source editor.  Bone animation is not
    authored through this button (it remains the normal .anim_processed/Pose
    workflow), so this does not change the skeletal animation editor behaviour.
    """
    if obj is None or action is None:
        return False

    # Do this before changing workspace/area type, while the operator still has
    # the 3D View context that can reliably leave Pose Mode.  In Object Mode the
    # explicitly opened SEQ source Action survives paused depsgraph maintenance
    # and therefore remains visible in Graph Editor/N-panel after Space stops.
    if mode != 'POSE' and getattr(obj, "type", "") == 'ARMATURE' and str(getattr(obj, "mode", "OBJECT")) != 'OBJECT':
        try:
            # ``obj`` is the active object when the > operator is invoked.
            bpy.ops.object.mode_set(mode='OBJECT')
        except Exception:
            try:
                # Reassert active/selected state and retry once for files where
                # selection changed during an earlier editor operation.
                obj.hide_set(False)
                obj.select_set(True)
                context.view_layer.objects.active = obj
                bpy.ops.object.mode_set(mode='OBJECT')
            except Exception:
                pass

    try:
        bpy.ops.object.select_all(action='DESELECT')
        obj.hide_set(False)
        obj.select_set(True)
        context.view_layer.objects.active = obj
    except Exception:
        pass

    mode = str(mode or "CURVE").upper()
    if mode == 'POSE':
        mode = 'CURVE'
    obj.animation_data_create()
    ad = obj.animation_data

    # Self-heal unfinished/legacy curve tracks when the user explicitly opens
    # them.  A newly-created track already has one key, but older material
    # scaffolding could contain an empty Action.  Seed that Action from the
    # *current editor value* so Graph Editor immediately shows Blender's normal
    # one-key horizontal curve without requiring Space playback first.
    if mode != "INTERVAL":
        try:
            key = str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper()
            if key:
                _ensure_seq_value_property(obj, action, key, mode)
                if not _action_has_keys(action):
                    insert_seq_track_key(obj, action, float(getattr(context.scene, "frame_current", 1.0)))
                _evaluate_seq_property_action_at_frame(
                    obj, action, float(getattr(context.scene, "frame_current", 1.0))
                )
        except Exception:
            pass

    if mode == "INTERVAL":
        try:
            if PROP_SEQ_EDITOR_ACTION in obj:
                del obj[PROP_SEQ_EDITOR_ACTION]
        except Exception:
            pass
        # NLA is only the interval authoring surface. Clear any previously edited
        # property Action so it does not appear as an orange active-action row.
        try:
            ad.action = None
            ad.use_nla = True
            obj[PROP_SEQ_NLA_EDIT_ACTION] = action.name
        except Exception:
            pass

        key = str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper()
        chosen = None
        frame = float(getattr(context.scene, "frame_current", 0.0))
        if key == "ATTACH":
            track = _attach_nla_track(obj, action, create=False)
            has_interval = bool(track and any(_is_attach_interval_action(getattr(st, "action", None), action) for st in track.strips))
            if not has_interval:
                try:
                    add_attach_interval(obj, action, context.scene)
                except Exception:
                    pass
                track = _attach_nla_track(obj, action, create=False)
            if track is not None:
                candidates = [st for st in _iter_nla_strips_recursive(track.strips) if _is_attach_interval_action(getattr(st, "action", None), action)]
                chosen = next((st for st in candidates if float(st.frame_start) <= frame < float(st.frame_end)), None)
                if chosen is None and candidates:
                    chosen = candidates[0]
        elif key == "SOUND":
            track = _sound_nla_track(obj, action, create=False)
            has_interval = bool(track and any(_is_sound_interval_action(getattr(st, "action", None), action) for st in _iter_nla_strips_recursive(track.strips)))
            if not has_interval:
                try:
                    add_sound_interval(obj, action, context.scene, event_name=str(action.get(PROP_SEQ_TRACK_INSTANCE, "") or ""))
                except Exception:
                    pass
                track = _sound_nla_track(obj, action, create=False)
            if track is not None:
                candidates = [st for st in _iter_nla_strips_recursive(track.strips) if _is_sound_interval_action(getattr(st, "action", None), action)]
                chosen = next((st for st in candidates if float(st.frame_start) <= frame < float(st.frame_end)), None)
                if chosen is None and candidates:
                    chosen = candidates[0]
        elif str(action.get('wot_seq_model_animation', False)).lower() in {'true', '1'}:
            # Keep the explicitly requested instance if the same source Action
            # appears in multiple strips. Mouse selection remains authoritative
            # when there is no pending N-panel request.
            wanted_idx = -1
            try:
                if str(obj.get('_wot_seq_pending_pose_action', '') or '') == action.name:
                    wanted_idx = int(obj.get('_wot_seq_pending_pose_index', -1))
            except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
                pass
            chosen = _pose_strip_by_instance(obj, action, wanted_idx)
        elif key == "NESTED_SEQ":
            root = _nested_seq_root_from_action(action)
            chosen = _nested_seq_strip(obj, root, create=False, scene=context.scene) if root is not None else None
        elif str(action.get(PROP_SEQ_ACTION_TYPE, "") or "") == "ROOT_ANIM_INTERVAL":
            marker_name = str(action.get(PROP_SEQ_ROOT_ANIM_TARGET, "") or "")
            marker = bpy.data.objects.get(marker_name) if marker_name else None
            if marker is not None and _is_root_animation_marker_for(obj, marker):
                chosen = _root_animation_timing_strip(marker, obj, create=False, scene=context.scene)

        # NLA strip selection can span several Objects. Clear it scene-wide so
        # moving one Attach/Sound block never drags another member's interval.
        _deselect_all_nla_strips(context.scene)
        if chosen is not None:
            try:
                chosen.select = True
            except Exception:
                pass
    else:
        # CURVE / STEP / TOGGLE are source Actions.  Remember the user's editor
        # choice independently from animation_data.action: Space playback is
        # allowed to replace ad.action temporarily, but stopping playback must
        # return to this exact source Action rather than to stale pre-play state.
        try:
            obj[PROP_SEQ_EDITOR_ACTION] = action.name
        except Exception:
            pass
        try:
            ad.action = action
            ad.use_nla = False
            if PROP_SEQ_NLA_EDIT_ACTION in obj:
                del obj[PROP_SEQ_NLA_EDIT_ACTION]
        except Exception:
            pass

    window = getattr(context, "window", None)
    if window is None:
        return False

    animation_ws = bpy.data.workspaces.get('Animation')
    try:
        if animation_ws is not None and window.workspace != animation_ws:
            window.workspace = animation_ws
            # The window's Screen is replaced by the workspace switch.  Defer
            # one UI tick so the *new* bottom Timeline is the area we convert.
            obj_name = obj.name
            action_name = action.name
            bpy.app.timers.register(
                lambda: _configure_seq_animation_workspace(window, obj_name, action_name, mode),
                first_interval=0.0,
            )
            return True
    except Exception:
        pass

    # Already in Animation (or the workspace is unavailable): update the same
    # existing bottom editor immediately.  No area split/new inner window.
    _configure_seq_animation_workspace(window, obj.name, action.name, mode)
    return True




def _pinned_seq_source_action(obj):
    """Return the source Action explicitly opened by the user with the > button.

    The active Action cannot be used as the sole editor-state source because
    Space playback temporarily replaces it with the generated runtime composite.
    In particular, if the user clicks > *while playback is already running*, the
    playback-post handler used to restore the Action that was active before
    playback started and the Graph Editor/N-panel immediately went blank.
    """
    if obj is None:
        return None
    try:
        name = str(obj.get(PROP_SEQ_EDITOR_ACTION, "") or "")
    except Exception:
        name = ""
    if not name:
        return None
    action = bpy.data.actions.get(name)
    if action is None:
        try:
            del obj[PROP_SEQ_EDITOR_ACTION]
        except Exception:
            pass
        return None
    try:
        if str(action.get(PROP_SEQ_ACTION_OWNER, "") or "") != obj.name:
            return None
        if not str(action.get(PROP_SEQ_TRACK_KEY, "") or ""):
            return None
        if str(action.get(PROP_SEQ_TRACK_MODE, "") or "").upper() == "INTERVAL":
            return None
    except Exception:
        return None
    return action



def _active_seq_source_action(context):
    obj = getattr(context, "active_object", None)
    if not is_seq_member(obj):
        return None, None
    ad = getattr(obj, "animation_data", None)
    action = getattr(ad, "action", None) if ad is not None else None

    # Prefer the ordinary active source Action when it is one of ours.
    if action is not None and not _is_seq_runtime_composite(action):
        try:
            if (str(action.get(PROP_SEQ_ACTION_OWNER, "") or "") == obj.name and
                    bool(str(action.get(PROP_SEQ_TRACK_KEY, "") or ""))):
                return obj, action
        except Exception:
            pass

    # During playback Blender intentionally owns ad.action with the generated
    # composite.  The N-panel must nevertheless keep editing the source Action
    # selected by the > button, so resolve that independent editor pin here.
    pinned = _pinned_seq_source_action(obj)
    if pinned is not None:
        return obj, pinned
    return obj, None


def _enforce_discrete_track_interpolation(action):
    if action is None:
        return
    mode = str(action.get(PROP_SEQ_TRACK_MODE, "") or "").upper()
    if mode not in {"BOOL", "TOGGLE", "STEP"}:
        return
    for fc in _action_fcurves(action):
        changed = False
        for kp in getattr(fc, "keyframe_points", ()):
            try:
                if kp.interpolation != 'CONSTANT':
                    kp.interpolation = 'CONSTANT'
                    changed = True
            except Exception:
                pass
        if changed:
            try:
                fc.update()
            except Exception:
                pass


def _remove_special_source_storage_strips(obj, action):
    """Remove obsolete muted NLA storage lanes for property Actions.

    NLA is reserved for real interval authoring (Attach/Sound) and transform
    internals.  Property Actions are discoverable by owner tags and the 3D
    WoT SEQ list, so keeping one full-range strip per property only clutters the
    Attach editor.
    """
    ad = getattr(obj, "animation_data", None)
    if ad is None or action is None:
        return
    for track in list(ad.nla_tracks):
        removed = False
        for strip in list(track.strips):
            if getattr(strip, "action", None) == action:
                try:
                    track.strips.remove(strip)
                    removed = True
                except Exception:
                    pass
        if removed and len(track.strips) == 0:
            try:
                ad.nla_tracks.remove(track)
            except Exception:
                pass


def _upgrade_light_value_track(obj, action, key):
    """Migrate source Actions created by the immediately previous 3.0 builds."""
    key = str(key or "").upper()
    if key == "COLOR":
        prop_name, _ = _ensure_seq_value_property(obj, action, key, "CURVE")
        try:
            vals = list(obj[prop_name])
        except Exception:
            vals = [1.0, 1.0, 1.0]
        if len(vals) < 4:
            vals = vals[:3] + [float(obj.get(PROP_SEQ_LIGHT_COLOR_ALPHA, 1.0))]
            try:
                obj[prop_name] = vals
            except Exception:
                pass
        alpha_fc = _track_fcurve(action, 3)
        if alpha_fc is None:
            path = '["%s"]' % prop_name.replace('"', '\\"')
            alpha_fc = _find_or_create_track_fcurve(action, path, 3, str(action.get(PROP_SEQ_TRACK_LABEL, action.name)))
            rgb_fc = _track_fcurve(action, 0)
            frames = [float(kp.co.x) for kp in getattr(rgb_fc, "keyframe_points", ())] if rgb_fc else []
            if not frames:
                frames = [1.0]
            for frame in frames:
                _insert_track_point(alpha_fc, frame, vals[3], 'BEZIER')
    elif key == "CONE_ANGLE" and getattr(obj, "type", "") == 'LIGHT':
        if not bool(action.get("wot_seq_cone_angle_degrees_v3", False)):
            # Experimental builds authored this curve in radians. Convert the
            # source data once so the Graph Editor is degree-based.
            fc = _track_fcurve(action, 0)
            if fc is not None:
                for kp in fc.keyframe_points:
                    kp.co.y = math.degrees(float(kp.co.y))
                try:
                    fc.update()
                except Exception:
                    pass
            prop_name = str(action.get(PROP_SEQ_VALUE_PROP, "") or "")
            if prop_name and prop_name in obj:
                try:
                    obj[prop_name] = math.degrees(float(obj[prop_name]))
                except Exception:
                    pass
            action["wot_seq_cone_angle_degrees_v3"] = True
    elif key == "MULTIPLIER" and getattr(obj, "type", "") == 'LIGHT':
        if not bool(action.get("wot_seq_multiplier_file_value_v4", False)):
            prop_name = str(action.get(PROP_SEQ_VALUE_PROP, "") or "")
            fc = _track_fcurve(action, 0)
            # v3 temporarily authored the curve as Blender Power directly.
            # Convert those keys back to BigWorld file values once.
            if bool(action.get("wot_seq_multiplier_direct_power_v3", False)):
                if fc is not None:
                    for kp in fc.keyframe_points:
                        kp.co.y = _blender_power_to_bw_multiplier(float(kp.co.y))
                    try:
                        fc.update()
                    except Exception:
                        pass
                if prop_name and prop_name in obj:
                    try:
                        obj[prop_name] = _blender_power_to_bw_multiplier(float(obj[prop_name]))
                    except Exception:
                        pass
            elif bool(action.get("wot_seq_multiplier_factor_v2", False)):
                # Very early experimental build: factor * base Blender Power.
                base = float(obj.get(PROP_SEQ_LIGHT_BASE_ENERGY, getattr(obj.data, "energy", 1.0)) or 1.0)
                if fc is not None:
                    for kp in fc.keyframe_points:
                        kp.co.y = _blender_power_to_bw_multiplier(float(kp.co.y) * base)
                    try:
                        fc.update()
                    except Exception:
                        pass
                if prop_name and prop_name in obj:
                    try:
                        obj[prop_name] = _blender_power_to_bw_multiplier(float(obj[prop_name]) * base)
                    except Exception:
                        pass
            action["wot_seq_multiplier_file_value_v4"] = True
            action["wot_seq_multiplier_direct_power_v3"] = False



def _upgrade_seq_editor_tracks(obj, scene):
    """Upgrade tracks authored by earlier 3.0 editor test builds.

    This runs only from handlers/operators, never Panel.draw(), so it is safe to
    create ID properties/F-Curves/NLA interval blocks here.
    """
    if not is_seq_member(obj):
        return
    member = seq_member_type(obj)
    for action in list(_iter_seq_track_actions(obj) or ()):
        key = str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper()
        if key == "MATERIAL_PARAM":
            # Material animation was the unfinished 3.0 stage. Upgrade any
            # placeholder Actions without exposing/deleting unsupported data.
            mat = _seq_material_for_action(obj, action)
            item = _seq_material_action_item(action, mat) if mat is not None else None
            if item is None or not _material_prop_key_for_verified_param(mat, item["name"]):
                continue
            old_prop = str(action.get(PROP_SEQ_VALUE_PROP, "") or "")
            try:
                action[PROP_SEQ_TRACK_MODE] = "CURVE"
                action[PROP_SEQ_MATERIAL_PROP] = item["key"]
                action[PROP_SEQ_MATERIAL_PROP_TYPE] = item["type"]
                action["wot_seq_material_value_type"] = item["value_type"]
                action["wot_seq_material_track_type"] = item["seq_track_type"]
            except Exception:
                pass
            prop_name, _value_type = _ensure_seq_value_property(obj, action, key, "CURVE")
            if old_prop and old_prop != prop_name:
                old_path = '["%s"]' % old_prop.replace('"', '\\"')
                new_path = '["%s"]' % prop_name.replace('"', '\\"')
                for fc in _action_fcurves(action):
                    try:
                        if str(fc.data_path) == old_path:
                            fc.data_path = new_path
                    except Exception:
                        pass
            _remove_special_source_storage_strips(obj, action)
            if not _action_has_keys(action):
                try:
                    insert_seq_track_key(obj, action, float(getattr(scene, "frame_current", 1.0)))
                except Exception:
                    pass
            continue
        definition = _seq_track_def(member, key)
        if definition is None:
            continue
        mode = str(definition.get("mode", "CURVE") or "CURVE").upper()
        try:
            action[PROP_SEQ_TRACK_MODE] = mode
        except Exception:
            pass
        if member == MEMBER_LIGHT:
            try:
                _upgrade_light_value_track(obj, action, key)
            except Exception:
                pass
        if key == "ATTACH":
            # Remove the obsolete full-range storage strip that older builds
            # used for Attach; real Attach is now a set of interval blocks.
            ad = getattr(obj, "animation_data", None)
            if ad is not None:
                for track in list(ad.nla_tracks):
                    removed = False
                    for strip in list(track.strips):
                        if getattr(strip, "action", None) == action:
                            try:
                                track.strips.remove(strip)
                                removed = True
                            except Exception:
                                pass
                    if removed and len(track.strips) == 0:
                        try:
                            ad.nla_tracks.remove(track)
                        except Exception:
                            pass
            # Repair only old scenes that genuinely have no interval resource.
            # During an NLA transform Blender hides the real strip inside a
            # Temp-Meta; checking selection/direct strips here used to create a
            # fresh Attach block on every mouse update.
            _cleanup_attach_micro_artifacts(obj, action)
            track = _attach_nla_track(obj, action, create=False)
            has_temp_meta = _nla_track_has_temp_meta(track)
            has_interval_resource = bool(_attach_interval_actions(action))
            if not has_interval_resource and not has_temp_meta:
                try:
                    add_attach_interval(obj, action, scene)
                except Exception:
                    pass
            continue
        if key == "SOUND":
            # Older editor builds briefly initialized Sound like a value Action.
            # Sound is interval metadata only, so discard those obsolete curves.
            _clear_action_fcurves(action)
            # Older editor builds created Sound as an empty INTERVAL marker but
            # had no actual NLA event block. Upgrade that source once.
            ad = getattr(obj, "animation_data", None)
            if ad is not None:
                for track in list(ad.nla_tracks):
                    removed = False
                    for strip in list(track.strips):
                        if getattr(strip, "action", None) == action:
                            try:
                                track.strips.remove(strip)
                                removed = True
                            except Exception:
                                pass
                    if removed and len(track.strips) == 0:
                        try:
                            ad.nla_tracks.remove(track)
                        except Exception:
                            pass
            sound_intervals = list(_sound_interval_actions(action))
            has_sound_resource = bool(sound_intervals)
            if not has_sound_resource and not _scene_has_temp_nla_meta(scene):
                try:
                    _strip, created = add_sound_interval(obj, action, scene, event_name=str(action.get(PROP_SEQ_TRACK_INSTANCE, "") or ""))
                    sound_intervals = [created]
                except Exception:
                    pass
            # Populate metadata missing from early editor-only Sound blocks here,
            # never from Panel.draw().
            for interval in sound_intervals:
                try:
                    if PROP_SEQ_SOUND_EVENT not in interval:
                        interval[PROP_SEQ_SOUND_EVENT] = str(action.get(PROP_SEQ_TRACK_INSTANCE, "") or "")
                    if PROP_SEQ_SOUND_FADE not in interval:
                        interval[PROP_SEQ_SOUND_FADE] = 0.0
                    if PROP_SEQ_SOUND_FADE_CURVE not in interval:
                        interval[PROP_SEQ_SOUND_FADE_CURVE] = "LINEAR"
                    if PROP_SEQ_SOUND_PLAY_TYPE not in interval:
                        interval[PROP_SEQ_SOUND_PLAY_TYPE] = "PLAY_TILL_END"
                except Exception:
                    pass
            continue
        _remove_special_source_storage_strips(obj, action)
        if not str(action.get(PROP_SEQ_VALUE_PROP, "") or "") or not _action_has_keys(action):
            try:
                _initialize_seq_value_track(obj, action, definition, scene)
            except Exception:
                pass
        _enforce_discrete_track_interpolation(action)


class WOT_OT_InsertSeqTrackKey(bpy.types.Operator):
    bl_idname = "wot_seq.insert_track_key"
    bl_label = "Insert / Update SEQ Key"
    bl_description = "Insert the current SEQ parameter value at the current frame"
    bl_options = {'REGISTER', 'UNDO'}

    action_name: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return is_seq_member(getattr(context, "active_object", None))

    def execute(self, context):
        obj = context.active_object
        action = bpy.data.actions.get(self.action_name) if self.action_name else None
        if action is None:
            _obj, action = _active_seq_source_action(context)
        if action is None or str(action.get(PROP_SEQ_TRACK_MODE, "")).upper() == "INTERVAL":
            return {'CANCELLED'}
        if not insert_seq_track_key(obj, action, context.scene.frame_current):
            return {'CANCELLED'}
        _enforce_discrete_track_interpolation(action)
        try:
            _evaluate_seq_property_action_at_frame(obj, action, context.scene.frame_current)
        except Exception:
            pass
        self.report({'INFO'}, "SEQ key written at frame %s" % context.scene.frame_current)
        return {'FINISHED'}


class WOT_OT_SetSeqBoolKeyValue(bpy.types.Operator):
    bl_idname = "wot_seq.set_bool_key_value"
    bl_label = "Set SEQ Boolean Key"
    bl_description = "Set the selected boolean key(s), or create a key at the current frame"
    bl_options = {'REGISTER', 'UNDO'}

    action_name: bpy.props.StringProperty(options={'HIDDEN'})
    value: bpy.props.BoolProperty(name="Value", default=True)

    @classmethod
    def poll(cls, context):
        return is_seq_member(getattr(context, "active_object", None))

    def execute(self, context):
        obj = context.active_object
        action = bpy.data.actions.get(self.action_name) if self.action_name else None
        if action is None:
            _obj, action = _active_seq_source_action(context)
        if action is None or str(action.get(PROP_SEQ_TRACK_MODE, "")).upper() != "BOOL":
            return {'CANCELLED'}
        if not _set_bool_keys(obj, action, context.scene.frame_current, bool(self.value)):
            return {'CANCELLED'}
        return {'FINISHED'}



class WOT_OT_SetSeqSwitchValue(bpy.types.Operator):
    bl_idname = "wot_seq.set_switch_value"
    bl_label = "Set SEQ Switch Value"
    bl_description = "Edit the string payload attached to the selected Switch key"
    bl_options = {'REGISTER', 'UNDO'}

    action_name: bpy.props.StringProperty(options={'HIDDEN'})
    value: bpy.props.StringProperty(name="Switch Value", default="")

    @classmethod
    def poll(cls, context):
        return is_seq_member(getattr(context, "active_object", None))

    def invoke(self, context, event):
        action = bpy.data.actions.get(self.action_name) if self.action_name else None
        if action is None:
            _obj, action = _active_seq_source_action(context)
        if action is None or str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper() != "SWITCH":
            return {'CANCELLED'}
        kp = _switch_key_at_frame(action, context.scene.frame_current, selected_first=True)
        if kp is None:
            obj = context.active_object
            insert_seq_track_key(obj, action, context.scene.frame_current)
            kp = _switch_key_at_frame(action, context.scene.frame_current, selected_first=True)
        self.value = _switch_payload_for_key(action, kp)
        self.action_name = action.name
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        self.layout.prop(self, "value", text="Value")
        self.layout.label(text="Empty is a valid switch value and exports as <value/>.", icon='INFO')

    def execute(self, context):
        action = bpy.data.actions.get(self.action_name) if self.action_name else None
        if action is None:
            return {'CANCELLED'}
        kp = _switch_key_at_frame(action, context.scene.frame_current, selected_first=True)
        if kp is None:
            return {'CANCELLED'}
        if not _set_switch_payload_for_key(action, kp, self.value):
            return {'CANCELLED'}
        return {'FINISHED'}


class WOT_OT_AddAttachInterval(bpy.types.Operator):
    bl_idname = "wot_seq.add_attach_interval"
    bl_label = "Add Attach Interval"
    bl_description = "Add a new non-overlapping Attach block beginning at the current frame"
    bl_options = {'REGISTER', 'UNDO'}

    action_name: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return bool(is_seq_member(getattr(context, "active_object", None)) and _seq_track_exists(context.active_object, "ATTACH"))

    def execute(self, context):
        obj = context.active_object
        marker = bpy.data.actions.get(self.action_name) if self.action_name else _seq_track_action(obj, "ATTACH")
        if marker is None:
            return {'CANCELLED'}
        try:
            add_attach_interval(obj, marker, context.scene)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class WOT_OT_RemoveAttachInterval(bpy.types.Operator):
    bl_idname = "wot_seq.remove_attach_interval"
    bl_label = "Remove Attach Interval"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        strip, interval = _selected_attach_interval(getattr(context, "active_object", None))
        return strip is not None and interval is not None

    def execute(self, context):
        obj = context.active_object
        strip, interval = _selected_attach_interval(obj)
        if strip is None or interval is None:
            return {'CANCELLED'}
        marker = bpy.data.actions.get(str(interval.get(PROP_SEQ_INTERVAL_PARENT_ACTION, "") or ""))
        track = _attach_nla_track(obj, marker, create=False) if marker else None
        if track is not None:
            try:
                track.strips.remove(strip)
            except Exception:
                return {'CANCELLED'}
        _safe_remove_action(interval)
        return {'FINISHED'}


def _attach_parent_enum_items(self, context):
    obj = getattr(context, "active_object", None)
    items = [("__ROOT__", "Root", "Use the SEQ root coordinate space")]
    root = find_seq_root(obj) if obj is not None else None
    if root is None:
        return items
    for child in getattr(root, "children", ()):
        if not is_seq_member(child) or child == obj:
            continue
        label = str(child.get(PROP_SEQ_NAME, "") or child.name)
        items.append((child.name, label, "%s member" % seq_member_type(child).title()))
    for marker in _iter_root_animation_markers(root):
        target = _root_animation_target(marker)
        if target is not None and target != obj:
            symbolic = str(marker.get('wot_seq_export_model_name', '') or
                           'RootAnimModel_%02d' % (list(_iter_root_animation_markers(root)).index(marker) + 1))
            items.append(('__ROOT_ANIM__::' + marker.name, 'Animation model: ' + symbolic,
                          'Model from anim_processed (including skeleton and bones)'))
    return items


def _current_attach_interval_action(context):
    _strip, interval = _selected_attach_interval(getattr(context, "active_object", None))
    return interval


class WOT_OT_SetAttachParent(bpy.types.Operator):
    bl_idname = "wot_seq.set_attach_parent"
    bl_label = "Attach Parent"
    bl_options = {'REGISTER', 'UNDO'}

    parent_name: bpy.props.EnumProperty(name="Attach Parent", items=_attach_parent_enum_items)

    def execute(self, context):
        interval = _current_attach_interval_action(context)
        if interval is None:
            return {'CANCELLED'}
        interval[PROP_SEQ_ATTACH_PARENT] = self.parent_name
        interval[PROP_SEQ_ATTACH_NODE] = "__NONE__"
        # Old builds stored a keep-world bind matrix. Attach now deliberately
        # uses the chosen target directly as local origin, so discard it.
        _clear_attach_bind(interval)
        return {'FINISHED'}


def _attach_node_enum_items(self, context):
    items = [("__NONE__", "None", "Use the target object's root")]
    obj = getattr(context, "active_object", None)
    interval = _current_attach_interval_action(context)
    if obj is None or interval is None:
        return items
    parent_name = str(interval.get(PROP_SEQ_ATTACH_PARENT, "__ROOT__") or "__ROOT__")
    if parent_name == "__ROOT__":
        return items
    target = _attach_selected_model(find_seq_root(obj), parent_name)
    if target is None:
        return items
    if getattr(target, "type", "") == 'ARMATURE':
        for bone in getattr(target.data, "bones", ()):
            items.append(("BONE::" + bone.name, "Bone: " + bone.name, "Attach to armature bone"))
    for child in getattr(target, "children_recursive", ()):
        items.append(("OBJECT::" + child.name, "Object: " + child.name, "Attach to child object/node"))
    return items


class WOT_OT_SetAttachNode(bpy.types.Operator):
    bl_idname = "wot_seq.set_attach_node"
    bl_label = "Attach Node"
    bl_options = {'REGISTER', 'UNDO'}

    node_name: bpy.props.EnumProperty(name="Attach Node", items=_attach_node_enum_items)

    def execute(self, context):
        interval = _current_attach_interval_action(context)
        if interval is None:
            return {'CANCELLED'}
        interval[PROP_SEQ_ATTACH_NODE] = self.node_name
        # Target/node changes are immediate coordinate-space changes. No bind
        # offset is captured or preserved.
        _clear_attach_bind(interval)
        return {'FINISHED'}


def _draw_seq_value_editor(layout, context):
    obj, action = _active_seq_source_action(context)
    if obj is None or action is None:
        layout.label(text="Open a SEQ animation with the > button.", icon='INFO')
        return
    mode = str(action.get(PROP_SEQ_TRACK_MODE, "CURVE") or "CURVE").upper()
    if mode == "INTERVAL":
        layout.label(text="This source is edited as NLA interval blocks.", icon='INFO')
        return
    label = str(action.get(PROP_SEQ_TRACK_LABEL, action.name) or action.name)
    layout.label(text=label, icon='ACTION')
    prop_name = str(action.get(PROP_SEQ_VALUE_PROP, "") or "")
    value_type = str(action.get(PROP_SEQ_VALUE_TYPE, "") or "")

    if mode == "BOOL":
        state, selected_count, key_frame = _bool_key_state(action, context.scene.frame_current)
        box = layout.box()
        box.label(text=("Selected Key State" if selected_count else "State at Current Frame"), icon='CHECKBOX_HLT')
        row = box.row(align=True)
        op = row.operator(WOT_OT_SetSeqBoolKeyValue.bl_idname, text="False", depress=(not state), icon='CHECKBOX_DEHLT')
        op.action_name = action.name
        op.value = False
        op = row.operator(WOT_OT_SetSeqBoolKeyValue.bl_idname, text="True", depress=bool(state), icon='CHECKBOX_HLT')
        op.action_name = action.name
        op.value = True
        key_op = box.operator(WOT_OT_InsertSeqTrackKey.bl_idname, text="Insert / Update Key at Current Frame", icon='KEY_HLT')
        key_op.action_name = action.name
        if selected_count:
            box.label(text=("%d selected key(s)" % selected_count))
        else:
            box.label(text="Click False/True to create or update a key at frame %s." % context.scene.frame_current)
        box.label(text="State is held until the next key.", icon='INFO')
        return

    if mode == "TOGGLE":
        layout.label(text="Switch keys store a timed string payload from the .seq file.", icon='FILE_REFRESH')
        kp = _switch_key_at_frame(action, context.scene.frame_current, selected_first=True)
        if kp is not None:
            value = _switch_payload_for_key(action, kp)
            box = layout.box()
            box.label(text="Selected/nearest key: %.3f" % float(kp.co.x), icon='KEY_HLT')
            box.label(text=("Value: %s" % value) if value else "Value: (empty)")
            edit = box.operator(WOT_OT_SetSeqSwitchValue.bl_idname, text="Edit Switch Value", icon='GREASEPENCIL')
            edit.action_name = action.name
        else:
            layout.label(text="No switch key selected.", icon='INFO')
        op = layout.operator(WOT_OT_InsertSeqTrackKey.bl_idname, text="Add Switch Key", icon='KEY_HLT')
        op.action_name = action.name
        layout.label(text="Move the key in the Dope Sheet; its string value stays attached to it.", icon='INFO')
        return

    if prop_name and prop_name in obj:
        try:
            value_label = "RGBA" if value_type == "COLOR" else ("Vector4" if value_type == "VECTOR4" else "Value")
            layout.prop(obj, '["%s"]' % prop_name.replace('"', '\\"'), text=value_label)
            key = str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper()
            if key == "MATERIAL_PARAM":
                mat_name = str(action.get(PROP_SEQ_MATERIAL_NAME, "") or "")
                param_name = _material_prop_name_from_key(action.get(PROP_SEQ_MATERIAL_PROP, ""))
                layout.label(text="%s -> %s" % (mat_name, param_name), icon='MATERIAL')
                layout.label(text="Curve drives the existing shading parameter node; the visual baseline stays unchanged.", icon='INFO')
            elif value_type == "COLOR":
                layout.label(text="BigWorld Color is RGBA; Blender Light preview uses RGB and preserves A.", icon='INFO')
            else:
                layout.label(text="Edit the value, then insert/update a key.", icon='INFO')
        except Exception:
            layout.label(text="Editor value is unavailable.", icon='ERROR')
    op = layout.operator(WOT_OT_InsertSeqTrackKey.bl_idname, text="Insert / Update Key", icon='KEY_HLT')
    op.action_name = action.name
    layout.label(text="Current frame: %s" % context.scene.frame_current)


class GRAPH_PT_wot_seq_track_editor(bpy.types.Panel):
    bl_label = "WoT SEQ Track"
    bl_idname = "GRAPH_PT_wot_seq_track_editor"
    bl_space_type = 'GRAPH_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'WoT SEQ'

    @classmethod
    def poll(cls, context):
        obj, action = _active_seq_source_action(context)
        return bool(obj and action and str(action.get(PROP_SEQ_TRACK_MODE, "CURVE")).upper() in {"CURVE"})

    def draw(self, context):
        _draw_seq_value_editor(self.layout, context)


class DOPESHEET_PT_wot_seq_track_editor(bpy.types.Panel):
    bl_label = "WoT SEQ Track"
    bl_idname = "DOPESHEET_PT_wot_seq_track_editor"
    bl_space_type = 'DOPESHEET_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'Action'

    @classmethod
    def poll(cls, context):
        obj, action = _active_seq_source_action(context)
        return bool(obj and action and str(action.get(PROP_SEQ_TRACK_MODE, "")).upper() in {"BOOL", "TOGGLE", "STEP"})

    def draw(self, context):
        _draw_seq_value_editor(self.layout, context)


class NLA_PT_wot_seq_attach_editor(bpy.types.Panel):
    bl_label = "WoT SEQ Attach"
    bl_idname = "NLA_PT_wot_seq_attach_editor"
    bl_space_type = 'NLA_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'WoT SEQ'

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "active_object", None)
        marker = _focused_interval_marker(obj) if is_seq_member(obj) else None
        return bool(marker is not None and str(marker.get(PROP_SEQ_TRACK_KEY, "") or "").upper() == "ATTACH")

    def draw(self, context):
        layout = self.layout
        obj = getattr(context, "active_object", None)
        if not is_seq_member(obj):
            layout.label(text="Select a first-level SEQ member.", icon='INFO')
            return
        marker = _seq_track_action(obj, "ATTACH")
        if marker is None:
            layout.label(text="Attach source is missing.", icon='ERROR')
            return

        track = _attach_nla_track(obj, marker, create=False)
        intervals = []
        if track is not None:
            intervals = [st for st in track.strips if _is_attach_interval_action(getattr(st, "action", None), marker)]

        row = layout.row(align=True)
        add = row.operator(WOT_OT_AddAttachInterval.bl_idname, text="Add Attach Block", icon='ADD')
        add.action_name = marker.name
        row.label(text="%d block(s)" % len(intervals))

        strip, interval = _selected_attach_interval(obj, marker)
        if strip is None or interval is None:
            layout.label(text="No block selected. Add one or select an Attach strip.", icon='INFO')
            return

        row = layout.row(align=True)
        row.label(text=strip.name or "Attach", icon='NLA')
        row.operator(WOT_OT_RemoveAttachInterval.bl_idname, text="", icon='X')

        timing = layout.box()
        timing.label(text="Interval", icon='TIME')
        timing.prop(strip, "frame_start", text="Start")
        timing.prop(strip, "frame_end", text="End")
        overlap = _attach_strip_overlaps(track, strip.frame_start, strip.frame_end, ignore_strip=strip) if track else None
        if overlap is not None:
            timing.label(text="Invalid: Attach intervals cannot overlap.", icon='ERROR')

        parent_value = str(interval.get(PROP_SEQ_ATTACH_PARENT, "__ROOT__") or "__ROOT__")
        node_value = str(interval.get(PROP_SEQ_ATTACH_NODE, "__NONE__") or "__NONE__")
        target = layout.box()
        target.label(text="Attach Target", icon='CONSTRAINT')
        target.operator_menu_enum(
            WOT_OT_SetAttachParent.bl_idname,
            "parent_name",
            text=("Root" if parent_value == "__ROOT__" else parent_value),
            icon='OBJECT_ORIGIN',
        )
        if parent_value != "__ROOT__":
            node_label = "None" if node_value == "__NONE__" else (node_value.split("::", 1)[1] if "::" in node_value else node_value)
            target.operator_menu_enum(WOT_OT_SetAttachNode.bl_idname, "node_name", text=node_label, icon='BONE_DATA')
        else:
            row = target.row()
            row.enabled = False
            row.label(text="Attach Node: None")
        target.label(text="Target/Bone becomes the local origin; then target space -> seq_Transform -> model pose.", icon='INFO')



def _current_sound_interval_action(context):
    obj = getattr(context, "active_object", None)
    marker = _focused_interval_marker(obj) if is_seq_member(obj) else None
    if marker is None or str(marker.get(PROP_SEQ_TRACK_KEY, "") or "").upper() != "SOUND":
        return None, None, None
    strip, interval = _selected_sound_interval(obj, marker)
    return strip, interval, marker


def _seq_sound_current_volume(obj, frame):
    action = _seq_track_action(obj, "VOLUME")
    if action is None:
        try:
            return float(obj.get("wot_seq_volume", 1.0))
        except Exception:
            return 1.0
    fc = _track_fcurve(action, 0)
    if fc is not None:
        try:
            return max(0.0, float(fc.evaluate(float(frame))))
        except Exception:
            pass
    try:
        prop = str(action.get(PROP_SEQ_VALUE_PROP, "") or "")
        if prop and prop in obj:
            return max(0.0, float(obj[prop]))
    except Exception:
        pass
    return 1.0


def _set_sound_interval_event(strip, interval, event_name):
    if interval is None:
        return
    name = str(event_name or "").strip()
    interval[PROP_SEQ_SOUND_EVENT] = name
    if strip is not None:
        try:
            strip.name = name or "Sound"
        except Exception:
            pass


def _open_seq_wwise_editor(context, collection, event_name):
    """Open the existing Wwise editor in a real 3D View, as that editor requires."""
    if collection is None or not event_name:
        return False
    wm = getattr(context, "window_manager", None)
    if wm is None:
        return False
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type != 'VIEW_3D':
                continue
            region = next((r for r in area.regions if r.type == 'WINDOW'), None)
            if region is None:
                continue
            try:
                with bpy.context.temp_override(window=win, screen=win.screen, area=area, region=region, space_data=area.spaces.active):
                    bpy.ops.wot_sound.edit_audio(
                        'INVOKE_DEFAULT',
                        event_name=str(event_name),
                        collection_name=collection.name,
                        editor_scope='EVENT',
                        start_tab='HIRC',
                    )
                return True
            except Exception:
                continue
    return False


def _seq_sound_fade_curve_items(self, context):
    return [(key, label, "") for key, label in _SEQ_SOUND_FADE_CURVES]


def _seq_sound_play_type_items(self, context):
    return [(key, label, "") for key, label in _SEQ_SOUND_PLAY_TYPES]


def _seq_sound_project_event_items(self, context):
    obj = getattr(context, "active_object", None)
    names = _seq_sound_project_event_names(obj)
    if not names:
        return [("__NONE__", "<No imported Wwise Events>", "")]
    return [(name, name, "Imported/created Event in this SEQ sound project") for name in sorted(names)]


class WOT_OT_SetSeqSoundFadeCurve(bpy.types.Operator):
    bl_idname = "wot_seq.set_sound_fade_curve"
    bl_label = "Sound Fade Curve"
    bl_options = {'REGISTER', 'UNDO'}

    curve: bpy.props.EnumProperty(name="Fade Curve", items=_seq_sound_fade_curve_items)

    def execute(self, context):
        _strip, interval, _marker = _current_sound_interval_action(context)
        if interval is None:
            return {'CANCELLED'}
        interval[PROP_SEQ_SOUND_FADE_CURVE] = self.curve
        return {'FINISHED'}


class WOT_OT_SetSeqSoundPlayType(bpy.types.Operator):
    bl_idname = "wot_seq.set_sound_play_type"
    bl_label = "Sound Play Type"
    bl_options = {'REGISTER', 'UNDO'}

    play_type: bpy.props.EnumProperty(name="Play Type", items=_seq_sound_play_type_items)

    def execute(self, context):
        _strip, interval, _marker = _current_sound_interval_action(context)
        if interval is None:
            return {'CANCELLED'}
        interval[PROP_SEQ_SOUND_PLAY_TYPE] = self.play_type
        return {'FINISHED'}


class WOT_OT_SeqSoundChooseProjectEvent(bpy.types.Operator):
    bl_idname = "wot_seq.choose_sound_project_event"
    bl_label = "Choose Wwise Event"
    bl_options = {'REGISTER', 'UNDO'}

    event_name: bpy.props.EnumProperty(name="Sound", items=_seq_sound_project_event_items)

    def execute(self, context):
        if self.event_name == "__NONE__":
            return {'CANCELLED'}
        strip, interval, _marker = _current_sound_interval_action(context)
        if interval is None:
            return {'CANCELLED'}
        _set_sound_interval_event(strip, interval, self.event_name)
        return {'FINISHED'}


class WOT_OT_SeqSoundImportExisting(bpy.types.Operator):
    bl_idname = "wot_seq.import_existing_sound_event"
    bl_label = "Import Existing Wwise Event"
    bl_description = "Find an existing WoT Wwise Event automatically, or import it from a selected BNK"
    bl_options = {'REGISTER', 'UNDO'}

    event_name: bpy.props.StringProperty(name="Event")
    source_bnk: bpy.props.StringProperty(name="Source BNK (optional)")

    def invoke(self, context, event):
        strip, interval, _marker = _current_sound_interval_action(context)
        if interval is not None:
            self.event_name = str(interval.get(PROP_SEQ_SOUND_EVENT, "") or "")
        return context.window_manager.invoke_props_dialog(self, width=520)

    def draw(self, context):
        self.layout.prop(self, "event_name")
        from ..wot_vfs.path_picker import draw_operator_path
        draw_operator_path(self.layout, self, 'source_bnk', kind='SOUND')
        self.layout.label(text="Leave BNK empty to search the installed WoT audioww banks.", icon='INFO')

    def execute(self, context):
        obj = getattr(context, "active_object", None)
        strip, interval, _marker = _current_sound_interval_action(context)
        if obj is None or interval is None:
            return {'CANCELLED'}
        name = str(self.event_name or "").strip()
        if not name:
            self.report({'ERROR'}, "Event name is empty")
            return {'CANCELLED'}
        col = _seq_sound_project_for_object(obj, create=True)
        try:
            from ..sound_io.prefab_bridge import import_event
            from ..wot_vfs.path_picker import resource_as_windows_path
            with resource_as_windows_path(self.source_bnk, context) as bank_path:
                import_event(col, name, context, bank_path)
            _set_sound_interval_event(strip, interval, name)
            self.report({'INFO'}, "Wwise Event imported: %s" % name)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class WOT_OT_SeqSoundNewEvent(bpy.types.Operator):
    bl_idname = "wot_seq.new_sound_event"
    bl_label = "New Editable Wwise Event"
    bl_description = "Create a new Event in this SEQ's sound project and open the existing Wwise editor"
    bl_options = {'REGISTER', 'UNDO'}

    event_name: bpy.props.StringProperty(name="New Event", default="mod_seq_event")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=420)

    def execute(self, context):
        obj = getattr(context, "active_object", None)
        strip, interval, _marker = _current_sound_interval_action(context)
        if obj is None or interval is None:
            return {'CANCELLED'}
        name = str(self.event_name or "").strip()
        if not name:
            self.report({'ERROR'}, "Event name is empty")
            return {'CANCELLED'}
        col = _seq_sound_project_for_object(obj, create=True)
        try:
            from ..sound_io.prefab_bridge import add_empty_direct_event
            from ..sound_io.project import event_record
            if event_record(col, name) is None:
                add_empty_direct_event(col, name)
            _set_sound_interval_event(strip, interval, name)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if not _open_seq_wwise_editor(context, col, name):
            self.report({'WARNING'}, "Event created, but no 3D View was available to open the Wwise editor")
        return {'FINISHED'}


class WOT_OT_SeqSoundEditEvent(bpy.types.Operator):
    bl_idname = "wot_seq.edit_sound_event"
    bl_label = "Edit Wwise Event"
    bl_options = {'REGISTER'}

    def execute(self, context):
        obj = getattr(context, "active_object", None)
        _strip, interval, _marker = _current_sound_interval_action(context)
        if obj is None or interval is None:
            return {'CANCELLED'}
        name = str(interval.get(PROP_SEQ_SOUND_EVENT, "") or "").strip()
        if not name:
            self.report({'ERROR'}, "This Sound block has no Event")
            return {'CANCELLED'}
        col = _seq_sound_project_for_object(obj, create=True)
        try:
            from ..sound_io.project import event_record
            if event_record(col, name) is None:
                # Typing an existing stock Event name is enough: resolve it from
                # WoT automatically, matching the prefab sound workflow.
                from ..sound_io.prefab_bridge import import_event
                import_event(col, name, context, "")
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if not _open_seq_wwise_editor(context, col, name):
            self.report({'ERROR'}, "Open an Animation/Layout workspace containing a 3D View")
            return {'CANCELLED'}
        return {'FINISHED'}


class WOT_OT_SeqSoundPreviewEvent(bpy.types.Operator):
    bl_idname = "wot_seq.preview_sound_event"
    bl_label = "Preview Wwise Event"
    bl_options = {'REGISTER'}

    def execute(self, context):
        obj = getattr(context, "active_object", None)
        _strip, interval, _marker = _current_sound_interval_action(context)
        if obj is None or interval is None:
            return {'CANCELLED'}
        name = str(interval.get(PROP_SEQ_SOUND_EVENT, "") or "").strip()
        if not name:
            self.report({'ERROR'}, "This Sound block has no Event")
            return {'CANCELLED'}
        col = _seq_sound_project_for_object(obj, create=True)
        try:
            from ..sound_io.project import event_record
            if event_record(col, name) is None:
                from ..sound_io.prefab_bridge import import_event
                import_event(col, name, context, "")
            from ..sound_io.runtime import play_event
            volume = _seq_sound_current_volume(obj, context.scene.frame_current)
            play_event(col, name, obj.matrix_world.translation.copy(), volume=volume)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class WOT_OT_SeqSoundStopPreview(bpy.types.Operator):
    bl_idname = "wot_seq.stop_sound_preview"
    bl_label = "Stop Sound Preview"

    def execute(self, context):
        try:
            from ..sound_io.runtime import stop_all
            stop_all()
        except Exception:
            pass
        return {'FINISHED'}


class WOT_OT_SeqSoundExportBank(bpy.types.Operator):
    bl_idname = "wot_seq.export_sound_bank"
    bl_label = "Export SEQ Sound Bank"
    bl_description = "Export all Wwise Events referenced by this SEQ to one BNK"

    filepath: bpy.props.StringProperty(name="File Path", subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default="*.bnk", options={'HIDDEN'})

    def invoke(self, context, event):
        obj = getattr(context, "active_object", None)
        root = find_seq_root(obj) if obj is not None else None
        base = str(root.get(PROP_SEQ_NAME, root.name) if root is not None else "sequence")
        if not base.lower().endswith('.bnk'):
            base += '.bnk'
        self.filepath = os.path.join(os.path.expanduser('~'), base)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        obj = getattr(context, "active_object", None)
        root = find_seq_root(obj) if obj is not None else None
        if root is None:
            return {'CANCELLED'}
        col = _seq_sound_project_collection(root, create=False)
        if col is None:
            self.report({'ERROR'}, "This SEQ has no Wwise sound project")
            return {'CANCELLED'}
        names = []
        for member in getattr(root, "children", ()):
            if not is_seq_member(member) or seq_member_type(member) != MEMBER_SOUND:
                continue
            for marker in _iter_seq_track_actions(member, "SOUND") or ():
                for interval in _sound_interval_actions(marker):
                    name = str(interval.get(PROP_SEQ_SOUND_EVENT, "") or "").strip()
                    if name and name not in names:
                        names.append(name)
        try:
            from ..sound_io.project import load_project
            from ..sound_io.bank_builder import build_bank
            events = load_project(col).get('events', {})
            missing = [name for name in names if not isinstance(events.get(name), dict)]
            if missing:
                raise RuntimeError("SEQ Event(s) are not imported/created in Blender: %s" % ", ".join(missing[:8]))
            if not names:
                raise RuntimeError("This SEQ does not reference any Sound Events")
            path = str(self.filepath or "").strip()
            if not path.lower().endswith('.bnk'):
                path += '.bnk'
            result = build_bank(path, [(name, events[name]) for name in names])
            try:
                col.wot_sound_bank_output = result['path']
            except Exception:
                pass
            root["wot_seq_sound_bank_output"] = result['path']
            self.report({'INFO'}, "SEQ BNK exported: %s" % result['path'])
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NLA_PT_wot_seq_sound_editor(bpy.types.Panel):
    bl_label = "WoT SEQ Sound"
    bl_idname = "NLA_PT_wot_seq_sound_editor"
    bl_space_type = 'NLA_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'WoT SEQ'

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "active_object", None)
        marker = _focused_interval_marker(obj) if is_seq_member(obj) else None
        return bool(marker is not None and str(marker.get(PROP_SEQ_TRACK_KEY, "") or "").upper() == "SOUND")

    def draw(self, context):
        layout = self.layout
        obj = getattr(context, "active_object", None)
        marker = _focused_interval_marker(obj)
        if obj is None or marker is None:
            return
        strip, interval = _selected_sound_interval(obj, marker)
        if strip is None or interval is None:
            layout.label(text="No Sound block selected.", icon='INFO')
            return

        row = layout.row(align=True)
        row.label(text=strip.name or "Sound", icon='SPEAKER')
        row.operator(WOT_OT_SeqSoundPreviewEvent.bl_idname, text="", icon='PLAY')
        row.operator(WOT_OT_SeqSoundStopPreview.bl_idname, text="", icon='CANCEL')

        timing = layout.box()
        timing.label(text="Sound Block", icon='TIME')
        timing.prop(strip, "frame_start", text="Start")
        timing.prop(strip, "frame_end", text="End")
        fps_base = float(getattr(context.scene.render, "fps_base", 1.0) or 1.0)
        fps = float(getattr(context.scene.render, "fps", 24.0) or 24.0) / fps_base
        duration = max(0.0, float(strip.frame_end) - float(strip.frame_start)) / fps if fps > 0.0 else 0.0
        timing.label(text="Duration: %.6f s" % duration)

        props = layout.box()
        props.label(text="Event", icon='SPEAKER')
        if PROP_SEQ_SOUND_EVENT in interval:
            props.prop(interval, '["%s"]' % PROP_SEQ_SOUND_EVENT, text="Sound")
        else:
            props.label(text="Sound: (not set)")
        row = props.row(align=True)
        row.operator(WOT_OT_SeqSoundImportExisting.bl_idname, text="Import Existing", icon='IMPORT')
        row.operator(WOT_OT_SeqSoundNewEvent.bl_idname, text="New Event", icon='ADD')
        row = props.row(align=True)
        row.operator_menu_enum(WOT_OT_SeqSoundChooseProjectEvent.bl_idname, "event_name", text="Project Events", icon='DOWNARROW_HLT')
        row.operator(WOT_OT_SeqSoundEditEvent.bl_idname, text="Edit Wwise", icon='SPEAKER')

        behavior = layout.box()
        behavior.label(text="Playback", icon='PLAY')
        if PROP_SEQ_SOUND_FADE in interval:
            behavior.prop(interval, '["%s"]' % PROP_SEQ_SOUND_FADE, text="Fade")
        else:
            behavior.label(text="Fade: 0.0")
        fade_key = str(interval.get(PROP_SEQ_SOUND_FADE_CURVE, "LINEAR") or "LINEAR")
        fade_label = dict(_SEQ_SOUND_FADE_CURVES).get(fade_key, "Linear")
        behavior.operator_menu_enum(WOT_OT_SetSeqSoundFadeCurve.bl_idname, "curve", text=fade_label, icon='IPO_BEZIER')
        play_key = str(interval.get(PROP_SEQ_SOUND_PLAY_TYPE, "PLAY_TILL_END") or "PLAY_TILL_END")
        play_label = dict(_SEQ_SOUND_PLAY_TYPES).get(play_key, "Play Till End")
        behavior.operator_menu_enum(WOT_OT_SetSeqSoundPlayType.bl_idname, "play_type", text=play_label, icon='PLAY')

        auto = layout.box()
        auto.label(text="Wwise-derived (read only)", icon='INFO')
        auto.label(text="Attenuation: automatic from Event")
        auto.label(text="Duration Min/Max: automatic from Event media")
        auto.label(text="SEQ block duration stays independently editable above.")

        volume = _seq_track_action(obj, "VOLUME")
        rtpcs = list(_iter_seq_track_actions(obj, "RTPC") or ())
        extra = layout.box()
        extra.label(text="Sound Object Curves", icon='FCURVE')
        extra.label(text="Volume: %s" % ("authored" if volume is not None else "not added"))
        extra.label(text="RTPC: %d curve(s)" % len(rtpcs))
        extra.label(text="Preview uses the current Volume curve value; RTPC remains export-authoring data.", icon='INFO')
        extra.operator(WOT_OT_SeqSoundExportBank.bl_idname, text="Export SEQ Sound Bank (.bnk)", icon='EXPORT')


class WOT_OT_SelectNestedSeq(bpy.types.Operator):
    bl_idname = "wot_seq.select_nested_seq"
    bl_label = "Edit Child SEQ"
    bl_description = "Select the child SEQ resource so its own Start/End and inner dynamic editors become active"
    bl_options = {'REGISTER'}

    root_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        root = bpy.data.objects.get(str(self.root_name or ""))
        if root is None:
            return {'CANCELLED'}
        try:
            if not bool(root.get(PROP_SEQ_ROOT, False)):
                return {'CANCELLED'}
        except Exception:
            return {'CANCELLED'}
        _select_only(context, root)
        try:
            sync_selected_animation_timing(context, force=True)
        except Exception:
            pass
        return {'FINISHED'}


class NLA_PT_wot_seq_nested_seq_editor(bpy.types.Panel):
    bl_label = "WoT Child SEQ"
    bl_idname = "NLA_PT_wot_seq_nested_seq_editor"
    bl_space_type = 'NLA_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'WoT SEQ'

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "active_object", None)
        if not is_seq_member(obj) or seq_member_type(obj) != MEMBER_MODEL:
            return False
        marker = _focused_interval_marker(obj)
        return bool(marker is not None and _is_nested_seq_action(marker, model=obj))

    def draw(self, context):
        layout = self.layout
        model = getattr(context, "active_object", None)
        marker = _focused_interval_marker(model)
        root = _nested_seq_root_from_action(marker) if marker is not None else _nested_seq_root_for_model(model)
        if model is None or root is None:
            layout.label(text="Child SEQ placement is missing.", icon='ERROR')
            return
        strip = _nested_seq_strip(model, root, create=False, scene=context.scene)
        if strip is None:
            layout.label(text="Child SEQ NLA block is missing.", icon='ERROR')
            return

        head = layout.row(align=True)
        head.label(text=str(root.get(PROP_SEQ_NAME, root.name) or root.name), icon='ANIM')
        op = head.operator(WOT_OT_SelectNestedSeq.bl_idname, text="Edit Contents", icon='RIGHTARROW')
        op.root_name = root.name

        timing = layout.box()
        timing.label(text="Parent Placement", icon='TIME')
        timing.prop(strip, "frame_start", text="Start")
        timing.prop(strip, "frame_end", text="End")
        placement_frames = max(1.0e-3, float(strip.frame_end) - float(strip.frame_start))
        fps_base = float(getattr(context.scene.render, "fps_base", 1.0) or 1.0)
        fps = float(getattr(context.scene.render, "fps", 24.0) or 24.0) / fps_base
        timing.label(text="Window: %.3f frames (%.6f s)" % (placement_frames, placement_frames / fps if fps > 0.0 else 0.0))
        if marker is not None:
            try:
                timing.prop(marker, '["%s"]' % PROP_SEQ_NESTED_SPEED, text="Speed")
            except Exception:
                pass
        timing.label(text="Resize/move changes only the parent playback window; child Start/End stay unchanged.", icon='INFO')

        child = layout.box()
        child.label(text="Child SEQ Range", icon='ANIM')
        rng = _seq_global_range(root, context.scene, create=False)
        if rng is not None:
            child.label(text="Start: %.3f" % float(rng[0]))
            child.label(text="End: %.3f" % float(rng[1]))
        resource = str(root.get(PROP_SEQ_SOURCE, "") or "")
        child.label(text="Resource: %s" % (resource or "(not set)"))
        child.label(text="Select/Edit Contents to switch the dynamic timeline to this child resource.", icon='INFO')


class NLA_PT_wot_seq_root_animation_editor(bpy.types.Panel):
    bl_label = "WoT Root anim_processed"
    bl_idname = "NLA_PT_wot_seq_root_animation_editor"
    bl_space_type = 'NLA_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'WoT SEQ'

    @classmethod
    def poll(cls, context):
        root = getattr(context, "active_object", None)
        return bool(root is not None and root.get(PROP_SEQ_ROOT, False) and _focused_root_animation_marker(root) is not None)

    def draw(self, context):
        layout = self.layout
        root = context.active_object
        marker = _focused_root_animation_marker(root)
        if marker is None:
            layout.label(text="Select a Root animation timing strip.", icon='INFO')
            return
        strip = _root_animation_timing_strip(marker, root, create=False, scene=context.scene)
        resource = str(marker.get(PROP_SEQ_ROOT_ANIM_RESOURCE, marker.name) or marker.name)
        head = layout.row(align=True)
        head.label(text=os.path.basename(resource) or marker.name, icon='ACTION')
        sel = head.operator(WOT_OT_SelectSeqRootAnimationTarget.bl_idname, text="", icon='RESTRICT_SELECT_OFF')
        sel.marker_name = marker.name

        timing = layout.box()
        timing.label(text="Root-local Animation Window", icon='TIME')
        if strip is not None:
            timing.prop(strip, "frame_start", text="Start")
            timing.prop(strip, "frame_end", text="End")
        else:
            timing.prop(marker, "wot_seq_root_anim_start", text="Start")
            timing.prop(marker, "wot_seq_root_anim_end", text="End")
        timing.prop(marker, "wot_seq_root_anim_speed", text="Speed")
        target = _root_animation_target(marker)
        timing.label(text="Model: %s" % (target.name if target is not None else "unresolved"),
                     icon='ARMATURE_DATA' if target is not None else 'ERROR')
        timing.label(text="Overlaps with other Root animations are allowed.", icon='INFO')
        timing.label(text="Short window cuts/holds; long window finishes then holds.", icon='INFO')



class WOT_OT_AddSeqRootTransformChannel(bpy.types.Operator):
    bl_idname = "wot_seq.add_root_transform_channel"
    bl_label = "Add SEQ Root Transform"
    bl_description = "Create/edit one transform component on the special SEQ Root"
    bl_options = {'REGISTER', 'UNDO'}

    channel: bpy.props.EnumProperty(
        name="Channel",
        items=(
            ('POSITION', "Position", "Root Position track"),
            ('ROTATION', "Rotation", "Root Rotation track"),
            ('SCALE', "Scale", "Root Scale track"),
        ),
        default='POSITION',
    )

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "active_object", None)
        return bool(obj is not None and obj.get(PROP_SEQ_ROOT, False))

    def execute(self, context):
        root = context.active_object
        action = _get_seq_transform_action(root, create=True)
        action["wot_seq_explicit_keyed"] = True
        action["wot_seq_auto_capture"] = False
        frame = float(context.scene.frame_current)
        if self.channel == 'POSITION':
            path = "location"
            values = tuple(float(v) for v in root.location)
        elif self.channel == 'SCALE':
            path = "scale"
            values = tuple(float(v) for v in root.scale)
        else:
            root.rotation_mode = 'XYZ'
            path = "rotation_euler"
            values = tuple(float(v) for v in root.rotation_euler)
        for index, value in enumerate(values):
            _insert_point(_find_fcurve(action, path, index), frame, value)
        _ensure_seq_transform_playback(root, action)
        _snapshot(root)
        try:
            _focus_seq_action_editor(context, root, action, "CURVE")
        except Exception:
            pass
        return {'FINISHED'}


class WOT_OT_AddSeqRootAnimationProcessed(bpy.types.Operator):
    bl_idname = "wot_seq.add_root_anim_processed"
    bl_label = "Add Root anim_processed"
    bl_description = "Add an anim_processed resource directly to the selected SEQ Root; the animation brings its own model"
    bl_options = {'REGISTER', 'UNDO'}

    resource_path: bpy.props.StringProperty(name="anim_processed Resource", default="", subtype='FILE_PATH')
    start_frame: bpy.props.FloatProperty(name="Start", default=0.0)
    end_frame: bpy.props.FloatProperty(name="End", default=24.0)
    speed: bpy.props.FloatProperty(name="Speed", default=1.0, min=0.000001)

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "active_object", None)
        return bool(obj is not None and obj.get(PROP_SEQ_ROOT, False))

    def invoke(self, context, event):
        self.start_frame = float(context.scene.frame_current)
        try:
            root_end = float(context.active_object.get("wot_seq_end_frame", context.scene.frame_end))
        except Exception:
            root_end = float(context.scene.frame_end)
        fps_base = float(getattr(context.scene.render, "fps_base", 1.0) or 1.0)
        fps = float(getattr(context.scene.render, "fps", 24.0) or 24.0) / fps_base
        self.end_frame = max(self.start_frame + max(1.0, fps), min(root_end, self.start_frame + max(1.0, fps)))
        return context.window_manager.invoke_props_dialog(self, width=520)

    def draw(self, context):
        layout = self.layout
        layout.label(text="SEQ Root anim_processed", icon='ACTION')
        from ..wot_vfs.path_picker import draw_operator_path
        draw_operator_path(layout, self, 'resource_path', kind='ANIM')
        row = layout.row(align=True)
        row.prop(self, "start_frame")
        row.prop(self, "end_frame")
        layout.prop(self, "speed")
        layout.label(text="The compiled animation must contain a model resource path.", icon='INFO')
        layout.label(text="Instances may overlap. The brought model stays visible outside this interval.", icon='INFO')

    def execute(self, context):
        root = context.active_object
        if self.end_frame <= self.start_frame + 1.0e-6:
            self.report({'ERROR'}, "End must be greater than Start")
            return {'CANCELLED'}
        try:
            from .importer import add_root_animation_processed
            marker, report = add_root_animation_processed(
                root, self.resource_path, self.start_frame, self.end_frame,
                speed=self.speed, context=context,
            )
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if marker is None:
            details = "; ".join((report.failed or report.warnings)[:2]) if report is not None else ""
            self.report({'WARNING'}, details or "Root anim_processed eklenemedi")
            return {'CANCELLED'}
        if report is not None:
            try:
                report.write_to_blender()
            except Exception:
                pass
        self.report({'INFO'}, "Added Root anim_processed: %s" % marker.name)
        return {'FINISHED'}


class WOT_OT_SelectSeqRootAnimationTarget(bpy.types.Operator):
    bl_idname = "wot_seq.select_root_anim_target"
    bl_label = "Select Root Animation Model"
    bl_description = "Select the model brought by this Root-level anim_processed resource"

    marker_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        marker = bpy.data.objects.get(str(self.marker_name or ""))
        target = _root_animation_target(marker)
        if target is None:
            return {'CANCELLED'}
        _select_only(context, target)
        return {'FINISHED'}


class WOT_OT_RemoveSeqRootAnimationProcessed(bpy.types.Operator):
    bl_idname = "wot_seq.remove_root_anim_processed"
    bl_label = "Remove Root anim_processed"
    bl_options = {'REGISTER', 'UNDO'}

    marker_name: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        root = getattr(context, "active_object", None)
        return bool(root is not None and root.get(PROP_SEQ_ROOT, False))

    def execute(self, context):
        root = context.active_object
        marker = bpy.data.objects.get(str(self.marker_name or ""))
        if marker is None or not _is_root_animation_marker_for(root, marker):
            return {'CANCELLED'}
        target = _root_animation_target(marker)
        action = _root_animation_action(marker)
        objects = []
        if target is not None:
            try:
                objects.extend(list(target.children_recursive))
            except Exception:
                pass
            objects.append(target)
        # Remove deepest first, then the resource-instance Empty.
        for obj in reversed(objects):
            try:
                bpy.data.objects.remove(obj, do_unlink=True)
            except Exception:
                pass
        try:
            bpy.data.objects.remove(marker, do_unlink=True)
        except Exception:
            return {'CANCELLED'}
        if action is not None:
            try:
                if action.users == 0:
                    bpy.data.actions.remove(action)
            except Exception:
                pass
        return {'FINISHED'}


def _pose_strip_by_instance(obj, action, strip_index=-1):
    """Resolve the requested INSTANCE, not the first clip using an Action.

    The N panel may contain multiple strips backed by the same Action. A key
    editor must not silently switch to its first copy when navigating via >.
    """
    strips = _iter_model_pose_strips(obj) if obj is not None else []
    if 0 <= int(strip_index) < len(strips):
        candidate = strips[int(strip_index)]
        if getattr(candidate, 'action', None) == action:
            return candidate
    if action is None:
        return None
    selected = [st for st in strips if getattr(st, 'action', None) == action
                and bool(getattr(st, 'select', False))]
    if len(selected) == 1:
        return selected[0]
    return next((st for st in strips if getattr(st, 'action', None) == action), None)


def _select_model_pose_instance(obj, action, strip_index=-1, scene=None):
    """Reproduce the NLA editor's exclusive strip/track selection.

    This changes ONLY editor selection. It never modifies Action timing,
    keyframes, strip boundaries, speed, repeat or exported resources.
    """
    if bool(getattr(scene, 'is_nla_tweakmode', False)):
        # Never change NLA selection underneath a live Blender keyframe edit.
        return None
    strip = _pose_strip_by_instance(obj, action, strip_index)
    if strip is None:
        return None
    _deselect_all_nla_strips(scene)
    try:
        for track in getattr(getattr(obj, 'animation_data', None), 'nla_tracks', ()):
            track.select = (track == _seq_model_animation_track(obj))
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
        pass
    try:
        strip.select = True
        obj[PROP_SEQ_NLA_EDIT_ACTION] = action.name
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
        return None
    return strip


def _finish_pose_tweak_before_n_panel_selection(context, obj):
    """Finish Blender's current NLA edit session *before* changing strips.

    A selected/active NLA strip is not a new editable clip while Tweak Mode
    is running.  In particular, setting strip.select or replacing the bottom
    editor during Tweak Mode can leave Blender's old active Action and its
    newly selected strip out of agreement (a green strip with wrong keys).

    Do not mutate the source Action, strip timing, repeat, scale, or any keys.
    Return (success, message). A failed exit must abort the navigation.
    """
    scene = getattr(context, 'scene', None)
    if not bool(getattr(scene, 'is_nla_tweakmode', False)):
        return True, ''
    window = getattr(context, 'window', None)
    screen = getattr(window, 'screen', None) if window else None
    area = _find_seq_bottom_animation_area(screen) if screen else None
    if area is None:
        return False, 'Cannot find the Animation editor to finish keyframe editing'

    # NLA tweakmode_exit is an NLA-editor operator.  A Dope Sheet / Action
    # editor cannot execute it, even if it displays the currently tweaked
    # action. Switch the existing area (never create a second area).
    previous_type = area.type
    try:
        if area.type != 'NLA_EDITOR':
            area.type = 'NLA_EDITOR'
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        if region is None:
            raise RuntimeError('NLA editor has no WINDOW region')
        obj.select_set(True)
        context.view_layer.objects.active = obj
        with bpy.context.temp_override(window=window, screen=screen, area=area,
                                       region=region, active_object=obj, object=obj):
            if not bpy.ops.nla.tweakmode_exit.poll():
                raise RuntimeError('Blender refuses to finish NLA Tweak Mode')
            result = bpy.ops.nla.tweakmode_exit(isolate_action=False)
        if 'FINISHED' not in result or bool(getattr(scene, 'is_nla_tweakmode', False)):
            raise RuntimeError('NLA Tweak Mode did not finish')
    except (RuntimeError, ValueError, TypeError, ReferenceError, AttributeError) as exc:
        # Restore the original editor on failure, and most importantly leave
        # the active strip selection alone. The user may then manually press
        # Finish Keyframe Editing without damaging Action state.
        try:
            if previous_type != area.type:
                area.type = previous_type
        except (RuntimeError, ValueError, ReferenceError):
            pass
        return False, str(exc)

    try:
        for key in ('wot_seq_pose_tweak_action', 'wot_seq_pose_tweak_strip_index',
                    '_wot_seq_pending_pose_action', '_wot_seq_pending_pose_index'):
            if key in obj:
                del obj[key]
    except (KeyError, RuntimeError, ReferenceError, TypeError):
        pass
    return True, ''


def _finish_n_panel_pose_selection(window, obj_name, action_name, strip_index, attempts=0):
    """Reapply the intended strip AFTER Animation workspace switches settle.

    The older arrow selected its strip before the deferred workspace change;
    Blender could then restore the previously active NLA channel. A click in
    the NLA editor worked because it selected in the new context instead.
    """
    if window is None:
        return None
    obj = bpy.data.objects.get(obj_name)
    action = bpy.data.actions.get(action_name)
    if obj is None or action is None:
        return None
    if (str(obj.get('_wot_seq_pending_pose_action', '') or '') != action_name or
            int(obj.get('_wot_seq_pending_pose_index', -1)) != int(strip_index)):
        return None  # superseded by another user selection
    if bool(getattr(getattr(window, 'scene', None), 'is_nla_tweakmode', False)):
        # A stale timer must never reselect an NLA strip during keyframe edit.
        # This is particularly important when N-panel arrows are clicked fast.
        return None
    area = _find_seq_bottom_animation_area(getattr(window, 'screen', None))
    if area is None or area.type != 'NLA_EDITOR':
        if attempts < 12:
            bpy.app.timers.register(
                lambda: _finish_n_panel_pose_selection(window, obj_name, action_name,
                                                       strip_index, attempts + 1),
                first_interval=0.08)
        return None
    selected = _select_model_pose_instance(obj, action, strip_index,
                                           getattr(window, 'scene', None))
    if selected is not None:
        try:
            del obj['_wot_seq_pending_pose_action']
            del obj['_wot_seq_pending_pose_index']
        except (KeyError, ReferenceError, RuntimeError):
            pass
        try:
            area.tag_redraw()
        except (ReferenceError, RuntimeError):
            pass
    return None


class WOT_OT_ActivateModelPoseAnimation(bpy.types.Operator):
    bl_idname = 'wot_seq.activate_model_pose_animation'
    bl_label = 'Edit Model Bone Animation'
    bl_description = 'Select this anim_processed interval in the NLA editor, like an Attach block'
    bl_options = {'REGISTER'}

    action_name: bpy.props.StringProperty(options={'HIDDEN'})
    strip_index: bpy.props.IntProperty(options={'HIDDEN'}, default=-1)

    @classmethod
    def poll(cls, context):
        obj = getattr(context, 'active_object', None)
        return bool(obj is not None and obj.type == 'ARMATURE')

    def execute(self, context):
        obj = context.active_object
        action = bpy.data.actions.get(self.action_name)
        if action is None:
            return {'CANCELLED'}
        try:
            # Do not select another strip while Blender is still editing the
            # previous Action.  The manual NLA click naturally leaves Tweak
            # Mode first; the N-panel arrow must do the same.
            ok, reason = _finish_pose_tweak_before_n_panel_selection(context, obj)
            if not ok:
                self.report({'WARNING'}, 'Finish Keyframe Editing first: ' + reason)
                return {'CANCELLED'}
            obj.animation_data_create()
            desired = _pose_strip_by_instance(obj, action, self.strip_index)
            if desired is None:
                self.report({'ERROR'}, 'NLA strip for this animation is missing')
                return {'CANCELLED'}
            # Selection is applied now and again once the deferred NLA editor
            # is created. The > button is a SELECT operation, not Pose editing.
            strips = _iter_model_pose_strips(obj)
            instance = strips.index(desired)
            obj['_wot_seq_pending_pose_action'] = action.name
            obj['_wot_seq_pending_pose_index'] = int(instance)
            _select_model_pose_instance(obj, action, instance, context.scene)
            if _focus_seq_action_editor(context, obj, action, 'INTERVAL'):
                window = context.window
                obj_name, action_name = obj.name, action.name
                bpy.app.timers.register(
                    lambda: _finish_n_panel_pose_selection(window, obj_name,
                                                          action_name, instance),
                    first_interval=0.12)
                return {'FINISHED'}
            return {'CANCELLED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class WOT_OT_RemoveModelPoseAnimation(bpy.types.Operator):
    bl_idname = 'wot_seq.remove_model_pose_animation'
    bl_label = 'Remove Model Bone Animation'
    bl_options = {'REGISTER', 'UNDO'}

    action_name: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        obj = getattr(context, 'active_object', None)
        return bool(obj is not None and obj.type == 'ARMATURE')

    def execute(self, context):
        obj = getattr(context, 'active_object', None)
        action = bpy.data.actions.get(str(self.action_name or ''))
        if obj is None or action is None:
            return {'CANCELLED'}
        lane = _seq_model_animation_track(obj)
        if lane is not None:
            for strip in list(getattr(lane, 'strips', ())):
                if getattr(strip, 'action', None) == action:
                    try:
                        lane.strips.remove(strip)
                    except Exception:
                        pass
        try:
            ad = getattr(obj, 'animation_data', None)
            if ad is not None and getattr(ad, 'action', None) == action:
                ad.action = None
        except Exception:
            pass
        # Removing a strip is an explicit user operation; do not re-enqueue it
        # while the source Action remains on Blender's old active-action slot.
        _pending_pose_strips.discard((obj.name, action.name))
        return {'FINISHED'}


class WOT_OT_RenameModelPoseAnimation(bpy.types.Operator):
    bl_idname = 'wot_seq.rename_model_pose_animation'
    bl_label = 'Rename Animation'
    bl_options = {'REGISTER', 'UNDO'}
    action_name: bpy.props.StringProperty(options={'HIDDEN'})
    new_name: bpy.props.StringProperty(name='Animation Name', default='')

    def invoke(self, context, event):
        action = bpy.data.actions.get(str(self.action_name or ''))
        if action is None:
            return {'CANCELLED'}
        self.new_name = action.name
        return context.window_manager.invoke_props_dialog(self, width=400)

    def draw(self, context):
        self.layout.prop(self, 'new_name')

    def execute(self, context):
        action = bpy.data.actions.get(str(self.action_name or ''))
        name = str(self.new_name or '').strip()
        if action is None or not name:
            return {'CANCELLED'}
        old_name = action.name
        action.name = name
        obj = getattr(context, 'active_object', None)
        if obj is not None:
            for st in _iter_model_pose_strips(obj):
                if getattr(st, 'action', None) == action:
                    st.name = action.name
            for container in getattr(obj, 'children', ()):
                if not container.get(PROP_ANIM_CONTAINER, False):
                    continue
                for marker in container.children:
                    if str(marker.get(PROP_ANIM_ACTION, '')) == old_name:
                        marker[PROP_ANIM_ACTION] = action.name
                        marker.name = action.name
        return {'FINISHED'}


def _model_pose_edit_retry(window, obj_name, action_name, attempts, strip_index=-1):
    """One-shot, bounded retry, not a depsgraph/undo-time NLA mutation."""
    if attempts > 24:
        print('[WoT SEQ] Edit Keyframes could not enter NLA Tweak Mode after 25 attempts. '
              'Select the model and NLA strip, then retry.')
        return None
    try:
        bpy.app.timers.register(
            lambda: _open_model_pose_tweak(window, obj_name, action_name,
                                           attempts, strip_index),
            first_interval=0.1,
        )
    except (ReferenceError, RuntimeError, ValueError) as exc:
        print('[WoT SEQ] Cannot schedule NLA editor:', exc)
    return None


def _model_pose_scene_window(strip):
    """The *displayed* SEQ range, never the source Action manual frame range."""
    if strip is None:
        return None
    try:
        a, b = float(strip.frame_start), float(strip.frame_end)
        if math.isfinite(a) and math.isfinite(b) and b > a:
            return (a, b)
    except (AttributeError, ReferenceError, RuntimeError, ValueError, TypeError):
        pass
    return None


def _open_model_pose_tweak(window, obj_name, action_name, attempts=0, strip_index=-1):
    """Reliably enter NLA Tweak first, then Pose Mode; do not alter Action time.

    Switching Animation workspace/editor is asynchronous in Blender 4.3.
    The old implementation gave up after the FIRST failed poll/operation, so
    the user sometimes had to click random places until the editor opened.
    """
    if window is None:
        return None
    if _pose_undo_blocked:
        return _model_pose_edit_retry(window, obj_name, action_name, attempts + 1, strip_index)
    obj = bpy.data.objects.get(obj_name)
    action = bpy.data.actions.get(action_name)
    if obj is None or action is None:
        return None
    strip = _pose_strip_by_instance(obj, action, strip_index)
    if strip is None:
        print('[WoT SEQ] Edit Keyframes: no NLA strip for', action_name)
        return None
    screen = getattr(window, 'screen', None)
    area = _find_seq_bottom_animation_area(screen) if screen is not None else None
    if area is None:
        return _model_pose_edit_retry(window, obj_name, action_name, attempts + 1, strip_index)
    scene = getattr(window, 'scene', None) or getattr(bpy.context, 'scene', None)

    # Repeated clicks must not attempt to ENTER Tweak Mode a second time.
    if bool(getattr(scene, 'is_nla_tweakmode', False)):
        selected_action = str(obj.get('wot_seq_pose_tweak_action', '') or '')
        selected_instance = int(obj.get('wot_seq_pose_tweak_strip_index', -1))
        target_instance = _iter_model_pose_strips(obj).index(strip)
        if selected_action == action.name and selected_instance == target_instance:
            if area.type != 'DOPESHEET_EDITOR':
                area.type = 'DOPESHEET_EDITOR'
            try:
                area.spaces.active.mode = 'ACTION'
                area.spaces.active.show_region_ui = True
            except (AttributeError, RuntimeError, TypeError, ValueError):
                pass
            _enter_model_pose_mode(window, obj)
            return None
        # Another clip is being edited. Finish it before selecting this strip.
        if area.type != 'NLA_EDITOR':
            area.type = 'NLA_EDITOR'
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        if region is None:
            return _model_pose_edit_retry(window, obj_name, action_name, attempts + 1, strip_index)
        try:
            with bpy.context.temp_override(window=window, screen=screen, area=area, region=region):
                if bpy.ops.nla.tweakmode_exit.poll():
                    bpy.ops.nla.tweakmode_exit(isolate_action=False)
        except (RuntimeError, ValueError, TypeError) as exc:
            print('[WoT SEQ] Could not finish previous Tweak Mode:', exc)
        if bool(getattr(scene, 'is_nla_tweakmode', False)):
            return _model_pose_edit_retry(window, obj_name, action_name, attempts + 1, strip_index)

    if area.type != 'NLA_EDITOR':
        # Once the workspace is settled, convert the bottom editor directly.
        try:
            area.type = 'NLA_EDITOR'
        except (RuntimeError, ValueError, TypeError):
            return _model_pose_edit_retry(window, obj_name, action_name, attempts + 1, strip_index)
        return _model_pose_edit_retry(window, obj_name, action_name, attempts + 1, strip_index)
    region = next((r for r in area.regions if r.type == 'WINDOW'), None)
    if region is None:
        return _model_pose_edit_retry(window, obj_name, action_name, attempts + 1, strip_index)

    try:
        # Do not touch Action.use_frame_range or Action.frame_start/end here.
        # They are source metadata, not SEQ timing controls.
        if _select_model_pose_instance(obj, action, strip_index, scene) is None:
            return _model_pose_edit_retry(window, obj_name, action_name,
                                          attempts + 1, strip_index)
        obj.animation_data_create()
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        obj.animation_data.action = None
        obj.animation_data.use_nla = True
        lane = _seq_model_animation_track(obj)
        if lane is not None:
            lane.mute = False
        with bpy.context.temp_override(window=window, screen=screen, area=area, region=region,
                                       active_object=obj, object=obj):
            if not bpy.ops.nla.tweakmode_enter.poll():
                return _model_pose_edit_retry(window, obj_name, action_name, attempts + 1, strip_index)
            result = bpy.ops.nla.tweakmode_enter(
                isolate_action=False, use_upper_stack_evaluation=False)
        if 'FINISHED' not in result or not bool(getattr(scene, 'is_nla_tweakmode', False)):
            return _model_pose_edit_retry(window, obj_name, action_name, attempts + 1, strip_index)
        # A Blender-active strip is read-only in the Python API: selecting a
        # strip is not always enough to change the internal active element.
        # Never open the WRONG Action if the old active strip survived.
        actual = getattr(getattr(obj, 'animation_data', None), 'action', None)
        active_instance = next((st for st in _iter_model_pose_strips(obj)
                                if bool(getattr(st, 'active', False))), None)
        if (actual is not None and actual != action) or (active_instance is not None and active_instance != strip):
            print('[WoT SEQ] Tweak selected a different NLA instance:',
                  getattr(active_instance, 'name', None),
                  '(expected', getattr(strip, 'name', None), ')')
            try:
                with bpy.context.temp_override(window=window, screen=screen,
                                               area=area, region=region,
                                               active_object=obj, object=obj):
                    bpy.ops.nla.tweakmode_exit(isolate_action=False)
            except (RuntimeError, ValueError, TypeError):
                pass
            return _model_pose_edit_retry(window, obj_name, action_name,
                                          attempts + 1, strip_index)
        obj['wot_seq_pose_tweak_action'] = action.name
        obj['wot_seq_pose_tweak_strip_index'] = _iter_model_pose_strips(obj).index(strip)
        area.type = 'DOPESHEET_EDITOR'
        try:
            area.spaces.active.mode = 'ACTION'
            area.spaces.active.show_region_ui = True
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
        _enter_model_pose_mode(window, obj)
    except (RuntimeError, ValueError, TypeError, ReferenceError) as exc:
        if attempts < 24:
            return _model_pose_edit_retry(window, obj_name, action_name, attempts + 1, strip_index)
        print('[WoT SEQ] NLA Tweak Mode unavailable:', exc)
    return None


class WOT_OT_ExitModelPoseKeys(bpy.types.Operator):
    bl_idname = 'wot_seq.exit_model_pose_keys'
    bl_label = 'Finish Editing Animation Keys'
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return bool(getattr(context.scene, 'is_nla_tweakmode', False))

    def execute(self, context):
        obj = getattr(context, 'active_object', None)
        screen = getattr(context.window, 'screen', None)
        area = _find_seq_bottom_animation_area(screen) if screen is not None else None
        if area is None:
            return {'CANCELLED'}
        area.type = 'NLA_EDITOR'
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        if region is None:
            return {'CANCELLED'}
        try:
            with context.temp_override(window=context.window, screen=screen, area=area, region=region,
                                       active_object=obj, object=obj):
                bpy.ops.nla.tweakmode_exit(isolate_action=False)
            if obj is not None:
                for key in ('wot_seq_pose_tweak_action', 'wot_seq_pose_tweak_strip_index'):
                    if key in obj:
                        del obj[key]
            return {'FINISHED'}
        except (RuntimeError, TypeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class DOPESHEET_PT_wot_seq_model_pose_tweak(bpy.types.Panel):
    bl_label = 'WoT Model Animation Keys'
    bl_idname = 'DOPESHEET_PT_wot_seq_model_pose_tweak'
    bl_space_type = 'DOPESHEET_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'WoT SEQ'

    @classmethod
    def poll(cls, context):
        return bool(getattr(context.scene, 'is_nla_tweakmode', False))

    def draw(self, context):
        layout = self.layout
        obj = getattr(context, 'active_object', None)
        strip = _focused_model_pose_strip(obj) if obj is not None else None
        if strip is not None:
            timing = layout.box()
            timing.label(text='SEQ Scene Window: %.2f .. %.2f' %
                         (float(strip.frame_start), float(strip.frame_end)), icon='TIME')
            timing.label(text='Source Action: %.2f .. %.2f' %
                         (float(strip.action_frame_start), float(strip.action_frame_end)))
            timing.label(text='Orange guides: SEQ scene Start/End (from the NLA strip).', icon='INFO')
            timing.label(text='Blender Manual Frame Range = source Action, not SEQ playback.', icon='INFO')
        else:
            layout.label(text='Keys use NLA strip time remapping.', icon='TIME')
        layout.operator(WOT_OT_ExitModelPoseKeys.bl_idname,
                        text='Finish Keyframe Editing', icon='CHECKMARK')


class WOT_OT_EditModelPoseKeys(bpy.types.Operator):
    bl_idname = 'wot_seq.edit_model_pose_keys'
    bl_label = 'Edit Animation Keyframes'
    bl_description = 'Edit source pose keys; NLA window remains the exported timing authority'
    bl_options = {'REGISTER'}
    action_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        obj = getattr(context, 'active_object', None)
        action = bpy.data.actions.get(str(self.action_name or ''))
        if obj is None or action is None:
            return {'CANCELLED'}
        if context.window is None:
            self.report({'ERROR'}, 'A Blender window is required to edit NLA keyframes')
            return {'CANCELLED'}
        strip = _focused_model_pose_strip(obj)
        if strip is None or getattr(strip, 'action', None) != action:
            strip = _pose_strip_by_instance(obj, action)
        if strip is None:
            self.report({'ERROR'}, 'Selected animation has no NLA interval')
            return {'CANCELLED'}
        instance = _iter_model_pose_strips(obj).index(strip)
        obj['_wot_seq_pending_pose_action'] = action.name
        obj['_wot_seq_pending_pose_index'] = int(instance)
        _select_model_pose_instance(obj, action, instance, context.scene)
        if not _focus_seq_action_editor(context, obj, action, 'INTERVAL'):
            self.report({'ERROR'}, 'Cannot focus the model NLA editor')
            return {'CANCELLED'}
        window = context.window
        bpy.app.timers.register(
            lambda: _open_new_or_imported_pose_edit(window, obj.name, action.name,
                                                    strip_index=instance),
            first_interval=0.14)
        return {'FINISHED'}


class NLA_PT_wot_seq_model_pose_editor(bpy.types.Panel):
    bl_label = 'WoT Model Animation'
    bl_idname = 'NLA_PT_wot_seq_model_pose_editor'
    bl_space_type = 'NLA_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'WoT SEQ'

    @classmethod
    def poll(cls, context):
        obj = getattr(context, 'active_object', None)
        if obj is None or not (is_seq_member(obj) and seq_member_type(obj) == MEMBER_MODEL):
            return False
        return bool(_focused_model_pose_strip(obj) is not None)

    def draw(self, context):
        obj = context.active_object
        strip = _focused_model_pose_strip(obj)
        if strip is None:
            return
        action = strip.action
        layout = self.layout
        row = layout.row(align=True)
        row.label(text=str(action.name), icon='ACTION')
        rename = row.operator(WOT_OT_RenameModelPoseAnimation.bl_idname, text='', icon='GREASEPENCIL')
        rename.action_name = action.name
        timing = layout.box()
        timing.label(text='SEQ Model Animation Window', icon='TIME')
        timing.prop(strip, 'frame_start', text='Start')
        timing.prop(strip, 'frame_end', text='End')
        conflict = _model_pose_strip_overlap(obj, strip.frame_start, strip.frame_end, ignore_action=action)
        if conflict is not None:
            timing.label(text='Overlaps %s: move or shorten this interval.' % conflict.name, icon='ERROR')
        fps = float(context.scene.render.fps) / max(1.0e-6, float(context.scene.render.fps_base))
        timing.label(text='%.2f seconds' % ((float(strip.frame_end)-float(strip.frame_start))/fps))
        timing.label(text='Before Start: rest pose; after End: last evaluated pose.', icon='INFO')
        timing.label(text='Short window cuts; long window holds final keyed pose.', icon='INFO')
        row = layout.row(align=True)
        edit = row.operator(WOT_OT_EditModelPoseKeys.bl_idname, text='Edit Keyframes', icon='ACTION')
        edit.action_name = action.name
        layout.label(text='Keyframes belong to the source Action, not the window.', icon='INFO')


def _focused_model_pose_strip(obj):
    strips = _iter_model_pose_strips(obj)
    if not strips:
        return None
    scene = getattr(bpy.context, 'scene', None)
    if bool(getattr(scene, 'is_nla_tweakmode', False)):
        idx = int(obj.get('wot_seq_pose_tweak_strip_index', -1))
        if 0 <= idx < len(strips):
            return strips[idx]
    for st in strips:
        if bool(getattr(st, 'select', False)):
            return st
    name = str(obj.get(PROP_SEQ_NLA_EDIT_ACTION, '') or '')
    return next((st for st in strips if st.action.name == name), None)




def _new_seq_model_pose_action(obj, scene, name, requested_start):
    """Create an explicit editable clip, never a synthetic bone keyframe.

    Returns (Action, NLA strip). This is called only by Shift+N / Add Animation,
    never from depsgraph callbacks, avoiding undo-time structural writes.
    """
    if obj is None or obj.type != 'ARMATURE':
        raise ValueError('Select a model Armature')
    obj.animation_data_create()
    name = (str(name or '').strip() or 'NewAnimation').replace('/', '_').replace('\\', '_')
    if not name.lower().endswith('.anim_processed'):
        name += '.anim_processed'
    fps_base = float(getattr(scene.render, 'fps_base', 1.0) or 1.0)
    fps = float(scene.render.fps) / fps_base
    duration = max(1, int(round(fps if fps > 0.0 else 24.0)))
    inside = bool(is_seq_member(obj) and seq_member_type(obj) == MEMBER_MODEL)
    start = _find_model_pose_free_start(obj, duration, max(0.0, float(requested_start))) if inside else float(requested_start)
    # Blender auto-suffixes duplicate ID names after .anim_processed; put the
    # suffix before the extension so the logical resource remains valid.
    stem = name[:-len('.anim_processed')]
    candidate = name
    suffix = 2
    while bpy.data.actions.get(candidate) is not None:
        candidate = '%s_%03d.anim_processed' % (stem, suffix)
        suffix += 1
    action = bpy.data.actions.new(candidate)
    try:
        action.use_fake_user = True
        action['wot_seq_model_animation'] = True
        action[PROP_SEQ_ACTION_OWNER] = obj.name
        action['wot_anim_owner_armature'] = obj.name
        action['wot_seq_new_animation'] = True
        action['wot_seq_animation_resource'] = action.name
        action['wot_seq_animation_compiled_resource'] = action.name
        action['wot_seq_animation_speed'] = 1.0
        action['wot_seq_speed'] = 1.0
        # Preserve a one-second authoring window even with zero FCurves.
        try:
            action.use_frame_range = True
            action.frame_start = int(round(start))
            action.frame_end = int(round(start)) + duration
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
        if not inside:
            obj.animation_data.action = action
            return action, None
        lane = _seq_model_animation_track(obj)
        if lane is None:
            lane = obj.animation_data.nla_tracks.new()
            lane.name = 'seq_ModelAnimation'
        lane.mute = True
        lane.is_solo = False
        strip = lane.strips.new(action.name, int(round(start)), action)
        strip.action_frame_start = float(start)
        strip.action_frame_end = float(start + duration)
        strip.frame_start = float(start)
        strip.frame_end = float(start + duration)
        strip.extrapolation = 'HOLD_FORWARD'
        strip.blend_type = 'REPLACE'
        strip.influence = 1.0
        strip.mute = False
        action['_wot_seq_pose_valid_start'] = float(start)
        action['_wot_seq_pose_valid_duration'] = float(duration)
        # No unrequested 0..250 edit range and no synthetic pose keys.
        scene.frame_set(int(round(start)))
        return action, strip
    except Exception:
        # A failed NLA insertion must not leave a broken registered clip.
        try:
            if obj.animation_data and obj.animation_data.action == action:
                obj.animation_data.action = None
        except Exception:
            pass
        try:
            bpy.data.actions.remove(action)
        except Exception:
            pass
        raise


def _enter_model_pose_mode(window, obj):
    """Pose Mode needs a VIEW_3D area; an NLA sidebar is not that context."""
    if window is None or obj is None or obj.type != 'ARMATURE':
        return False
    try:
        screen = window.screen
        area = next((a for a in screen.areas if a.type == 'VIEW_3D'), None)
        if area is None:
            return False
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        if region is None:
            return False
        obj.hide_set(False)
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        with bpy.context.temp_override(window=window, screen=screen, area=area, region=region,
                                       active_object=obj, object=obj):
            if obj.mode != 'POSE':
                result = bpy.ops.object.mode_set(mode='POSE')
                if 'FINISHED' not in result:
                    return False
        return obj.mode == 'POSE'
    except (RuntimeError, ReferenceError, TypeError, ValueError) as exc:
        print('[WoT SEQ] Pose Mode unavailable:', exc)
        return False


def _open_new_or_imported_pose_edit(window, obj_name, action_name,
                                   attempts=0, strip_index=-1):
    """Open edit only after Blender has settled the NLA editor transition."""
    if _pose_undo_blocked or window is None:
        return None
    obj = bpy.data.objects.get(obj_name)
    action = bpy.data.actions.get(action_name)
    if obj is None or action is None:
        return None
    screen = window.screen
    area = _find_seq_bottom_animation_area(screen)
    if area is None or area.type != 'NLA_EDITOR':
        if attempts < 24:
            bpy.app.timers.register(
                lambda: _open_new_or_imported_pose_edit(window, obj_name, action_name,
                                                                 attempts + 1, strip_index),
                first_interval=0.10)
        else:
            print('[WoT SEQ] Could not focus NLA editor for', action_name)
        return None
    # NLA Tweak Mode requires real editable channels in some Blender builds.
    # For an empty new Action use native Pose Mode + Action Editor until the user
    # inserts the first bone key; do not inject an artificial keyframe.
    if _has_pose_curves(action):
        _open_model_pose_tweak(window, obj_name, action_name,
                               strip_index=strip_index)
    else:
        _enter_model_pose_mode(window, obj)
        try:
            obj.animation_data_create()
            obj.animation_data.action = action
            obj.animation_data.use_nla = False
            area.type = 'DOPESHEET_EDITOR'
            area.spaces.active.mode = 'ACTION'
            obj['wot_seq_pose_tweak_action'] = action.name
        except (RuntimeError, ReferenceError, TypeError, ValueError) as exc:
            print('[WoT SEQ] New empty Action selection failed:', exc)
    return None


class WOT_OT_BindAnimProcessedToModel(bpy.types.Operator):
    bl_idname = "wot_seq.bind_anim_processed_model"
    bl_label = "Add Animation (.anim_processed)"
    bl_description = "Choose an existing anim_processed file, or leave Resource empty to create a new one-second bone animation"
    bl_options = {'REGISTER', 'UNDO'}

    resource_path: bpy.props.StringProperty(name="anim_processed Resource (optional)", default="")
    new_name: bpy.props.StringProperty(name="New Animation Name", default="NewAnimation")
    start_frame: bpy.props.FloatProperty(name="SEQ Start Frame", default=0.0)

    @classmethod
    def poll(cls, context):
        obj = getattr(context, 'active_object', None)
        # Armature outside SEQ is supported. SEQ Root has its own importer.
        return bool(obj is not None and obj.type == 'ARMATURE' and
                    not obj.get(PROP_SEQ_ROOT, False))

    def invoke(self, context, event):
        self.start_frame = float(context.scene.frame_current)
        return context.window_manager.invoke_props_dialog(self, width=530)

    def draw(self, context):
        box = self.layout.box()
        box.label(text='Import or Create anim_processed', icon='ACTION')
        from ..wot_vfs.path_picker import draw_operator_path
        draw_operator_path(box, self, 'resource_path', kind='ANIM')
        if not str(self.resource_path or '').strip():
            box.prop(self, 'new_name')
            box.label(text='No resource: create a new 1-second editable bone Action.', icon='INFO')
        obj = getattr(context, 'active_object', None)
        inside = bool(obj is not None and is_seq_member(obj) and
                      seq_member_type(obj) == MEMBER_MODEL)
        if inside:
            box.prop(self, 'start_frame')
            box.label(text='Non-overlapping SEQ animation interval; edit bones in Pose Mode.', icon='INFO')
        else:
            box.label(text='Creates an editable pose Action on this model.', icon='INFO')

    def execute(self, context):
        obj = getattr(context, 'active_object', None)
        if obj is None or obj.type != 'ARMATURE':
            return {'CANCELLED'}
        from .resource_paths import logical_resource
        raw = str(self.resource_path or '').strip()
        inside = is_seq_member(obj) and seq_member_type(obj) == MEMBER_MODEL
        root = find_seq_root(obj) if inside else None
        if not raw:
            try:
                action, strip = _new_seq_model_pose_action(
                    obj, context.scene, self.new_name, self.start_frame)
                # The editor uses the same armature, selected in Pose Mode.
                if inside and strip is not None:
                    _focus_seq_action_editor(context, obj, action, 'INTERVAL')
                    window = context.window
                    if window is not None:
                        bpy.app.timers.register(
                            lambda: _open_new_or_imported_pose_edit(window, obj.name, action.name),
                            first_interval=0.15)
                else:
                    _enter_model_pose_mode(context.window, obj)
                self.report({'INFO'}, 'Created 1-second animation: ' + action.name)
                return {'FINISHED'}
            except Exception as exc:
                self.report({'ERROR'}, 'Cannot create animation: %s' % exc)
                return {'CANCELLED'}
        resource = logical_resource(raw)
        if not resource or not resource.lower().endswith('.anim_processed'):
            self.report({'ERROR'}, 'Select a .anim_processed resource file, or leave the field empty')
            return {'CANCELLED'}
        try:
            from .importer import Seq3Importer, ImportReport
            from ..animation_io.importer import load_bw_animation
            importer = Seq3Importer(context, ImportReport('Bind animation'))
            root_source = str(root.get('wot_seq_source_file', '') or '') if root else ''
            seq_dir = os.path.dirname(root_source) if root_source else os.getcwd()
            resolved, logical = importer.resolve_animation_resource(raw, seq_dir)
            if not resolved:
                resolved, logical = importer.resolve_animation_resource(resource, seq_dir)
            if not resolved:
                raise FileNotFoundError(resource)
            scene = context.scene
            scene_range = (scene.frame_start, scene.frame_end, scene.frame_current)
            obj.animation_data_create()
            previous = obj.animation_data.action
            try:
                action = load_bw_animation(resolved, logical_resource_path=logical or resource,
                                           target_armature=obj, create_resource_marker=True)
            finally:
                # The skeletal importer sets scene range as a side effect; a
                # SEQ's range must not be overwritten by importing a clip.
                scene.frame_start, scene.frame_end = scene_range[:2]
                scene.frame_set(scene_range[2])
                if inside:
                    obj.animation_data.action = previous
            if not isinstance(action, bpy.types.Action):
                raise RuntimeError('Animation has no matching skeletal curves for this model')
            action.use_fake_user = True
            action['wot_seq_animation_resource'] = logical or resource
            action['wot_seq_animation_compiled_resource'] = logical or resource
            action['wot_seq_animation_source_file'] = resolved
            if inside:
                action['wot_seq_model_animation'] = True
                action[PROP_SEQ_ACTION_OWNER] = obj.name
                action['wot_seq_animation_speed'] = 1.0
                action['wot_seq_speed'] = 1.0
                lane = _seq_model_animation_track(obj)
                if lane is None:
                    lane = obj.animation_data.nla_tracks.new()
                    lane.name = 'seq_ModelAnimation'
                lane.mute = True
                lane.is_solo = False
                try:
                    bounds = tuple(float(x) for x in action.frame_range)
                except Exception:
                    bounds = (0.0, 1.0)
                span = max(1.0, bounds[1] - bounds[0])
                # Only the placement is shifted into the SEQ timeline; the
                # source pose action remains independently editable.
                start = _find_model_pose_free_start(obj, span, max(0.0, float(self.start_frame)), ignore_action=action)
                strip = lane.strips.new(action.name, int(round(start)), action)
                strip.action_frame_start = bounds[0]
                strip.action_frame_end = bounds[1] if bounds[1] > bounds[0] else bounds[0] + 1.0
                strip.frame_start = start
                strip.frame_end = start + span
                strip.extrapolation = 'HOLD_FORWARD'
                strip.mute = False
                try:
                    action['_wot_seq_pose_valid_start'] = float(strip.frame_start)
                    action['_wot_seq_pose_valid_duration'] = float(strip.frame_end - strip.frame_start)
                except Exception:
                    pass
                try:
                    _sync_internal_seq_animation_timing(scene, root)
                except Exception:
                    pass
                _focus_seq_action_editor(context, obj, action, 'INTERVAL')
                window = context.window
                if window is not None:
                    bpy.app.timers.register(
                        lambda: _open_new_or_imported_pose_edit(window, obj.name, action.name),
                        first_interval=0.15)
                self.report({'INFO'}, 'Bound SEQ model animation: ' + action.name)
            else:
                obj.animation_data.action = action
                _enter_model_pose_mode(context.window, obj)
                self.report({'INFO'}, 'Bound model animation: ' + action.name)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, 'Animation binding failed: %s' % exc)
            return {'CANCELLED'}


class WOT_OT_AddSeqMaterialAnimationTrack(bpy.types.Operator):
    bl_idname = "wot_seq.add_material_animation_track"
    bl_label = "Add Material SEQ Animation"
    bl_description = "Create one SEQ animation source for a material parameter used by the selected model"
    bl_options = {'REGISTER', 'UNDO'}

    material_name: bpy.props.StringProperty(options={'HIDDEN'})
    material_param: bpy.props.EnumProperty(name="Parameter", items=_material_param_enum_items)

    @classmethod
    def poll(cls, context):
        obj = getattr(context, "active_object", None)
        return bool(is_seq_member(obj) and seq_member_type(obj) == MEMBER_MODEL)

    def execute(self, context):
        if self.material_param == "__NONE__":
            return {'CANCELLED'}
        mat = _seq_material_from_menu_context(self, context)
        material_name = str(getattr(mat, "name", "") or self.material_name or "")
        if not material_name:
            self.report({'ERROR'}, "Material context was lost while opening the SEQ parameter submenu")
            return {'CANCELLED'}
        try:
            action = create_seq_material_animation_track(
                context.active_object, material_name, self.material_param, context.scene
            )
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, "Added %s" % str(action.get(PROP_SEQ_TRACK_LABEL, action.name)))
        return {'FINISHED'}


class WOT_OT_EditSeqAnimationTrack(bpy.types.Operator):
    bl_idname = "wot_seq.edit_animation_track"
    bl_label = "Edit SEQ Animation"
    bl_description = "Open the Blender editor appropriate for this SEQ animation source"

    action_name: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return is_seq_member(getattr(context, "active_object", None))

    def execute(self, context):
        obj = context.active_object
        action = bpy.data.actions.get(self.action_name)
        if action is None:
            return {'CANCELLED'}
        mode = str(action.get(PROP_SEQ_TRACK_MODE, "CURVE") or "CURVE")
        if str(action.get(PROP_SEQ_ACTION_TYPE, "")) == "TRANSFORM":
            mode = "CURVE"
        if not _focus_seq_action_editor(context, obj, action, mode):
            return {'CANCELLED'}
        return {'FINISHED'}


class VIEW3D_MT_wot_seq_material_animation_add(bpy.types.Menu):
    bl_idname = "VIEW3D_MT_wot_seq_material_animation_add"
    bl_label = "Material"

    def draw(self, context):
        layout = self.layout
        obj = getattr(context, "active_object", None)
        if not is_seq_member(obj) or seq_member_type(obj) != MEMBER_MODEL:
            layout.label(text="Material animation is available for SEQ models only.", icon='INFO')
            return
        mats = _model_materials(obj)
        if not mats:
            layout.label(text="This model does not use any materials.", icon='INFO')
            return
        any_available = False
        for mat in mats:
            supported = _material_animatable_params(mat)
            available = _available_material_params(obj, mat)
            if available:
                any_available = True
                # Pass the Material ID through context as well as the hidden
                # operator property.  The enum callback can be evaluated before
                # Blender has propagated ``op.material_name`` to the hover
                # submenu, while context pointers are available during submenu
                # construction.
                row = layout.row()
                row.context_pointer_set("wot_seq_material", mat)
                op = row.operator_menu_enum(
                    WOT_OT_AddSeqMaterialAnimationTrack.bl_idname,
                    "material_param",
                    text=mat.name,
                    icon='MATERIAL',
                )
                op.material_name = mat.name
            else:
                row = layout.row()
                row.enabled = False
                if supported:
                    row.label(text=mat.name + " (all added)", icon='CHECKMARK')
                else:
                    row.label(text=mat.name + " (no verified SEQ params)", icon='INFO')
        if not any_available:
            layout.separator()
            layout.label(text="No unused animatable parameters remain.", icon='CHECKMARK')


class WOT_OT_AddSeqAnimationTrack(bpy.types.Operator):
    bl_idname = "wot_seq.add_animation_track"
    bl_label = "Add SEQ Animation"
    bl_description = "Add an independent animation source to the selected first-level SEQ object"
    bl_options = {'REGISTER', 'UNDO'}

    track_key: bpy.props.StringProperty(options={'HIDDEN'})
    instance_name: bpy.props.StringProperty(name="Name", default="")
    sound_event_mode: bpy.props.EnumProperty(
        name="Event Source",
        items=(
            ('EXISTING', "Existing WoT Event", "Import this Event by name from WoT audioww banks"),
            ('NEW', "New Editable Event", "Create a new Event in this SEQ Wwise project"),
        ),
        default='EXISTING',
    )

    @classmethod
    def poll(cls, context):
        return is_seq_member(getattr(context, "active_object", None))

    def invoke(self, context, event):
        obj = context.active_object
        definition = _seq_track_def(seq_member_type(obj), self.track_key)
        if definition is None:
            return {'CANCELLED'}
        if definition.get("multi"):
            self.instance_name = ""
            return context.window_manager.invoke_props_dialog(self, width=380)
        return self.execute(context)

    def draw(self, context):
        definition = _seq_track_def(seq_member_type(context.active_object), self.track_key)
        layout = self.layout
        if definition:
            layout.label(text="New %s Animation" % definition["label"], icon=definition.get("icon", 'ACTION'))
        key = str(self.track_key or "").upper()
        if key == "SOUND":
            layout.prop(self, "sound_event_mode", expand=True)
            layout.prop(self, "instance_name", text="Event Name")
            if self.sound_event_mode == 'EXISTING':
                layout.label(text="The Event is imported from WoT immediately.", icon='IMPORT')
            else:
                layout.label(text="The Event is created and the Wwise editor opens immediately.", icon='INFO')
        elif key == "RTPC":
            layout.prop(self, "instance_name", text="RTPC Name")
            layout.label(text="RTPC name is required because multiple RTPC curves may coexist.", icon='INFO')
        else:
            layout.prop(self, "instance_name")
            layout.label(text="This animation type may have multiple instances.", icon='INFO')

    def execute(self, context):
        obj = context.active_object
        key = str(self.track_key or "").upper()
        instance = str(self.instance_name or "").strip()
        if key == "RTPC" and not instance:
            self.report({'ERROR'}, "RTPC name is required")
            return {'CANCELLED'}
        if key == "SOUND" and not instance:
            self.report({'ERROR'}, "Sound Event name is required")
            return {'CANCELLED'}
        action = None
        try:
            action = create_seq_animation_track(obj, self.track_key, context.scene, instance)
            if key == "SOUND":
                col, _rec = _ensure_seq_sound_event(
                    obj, instance, context,
                    create_new=(self.sound_event_mode == 'NEW'),
                )
                if self.sound_event_mode == 'NEW':
                    _open_seq_wwise_editor(context, col, instance)
        except Exception as exc:
            if action is not None:
                try:
                    remove_seq_animation_track(obj, action)
                except Exception:
                    pass
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        label = str(action.get(PROP_SEQ_TRACK_LABEL, action.name))
        self.report({'INFO'}, "Added %s" % label)
        return {'FINISHED'}


class WOT_OT_RemoveSeqAnimationTrack(bpy.types.Operator):
    bl_idname = "wot_seq.remove_animation_track"
    bl_label = "Remove SEQ Animation"
    bl_options = {'REGISTER', 'UNDO'}

    action_name: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return is_seq_member(getattr(context, "active_object", None))

    def execute(self, context):
        action = bpy.data.actions.get(self.action_name)
        if action is None or not remove_seq_animation_track(context.active_object, action):
            return {'CANCELLED'}
        return {'FINISHED'}


class WOT_OT_ShowSeqAnimationAdd(bpy.types.Operator):
    bl_idname = "wot_seq.show_animation_add"
    bl_label = "Add SEQ Animation"
    bl_description = "Open the context-sensitive SEQ animation menu (Shift+N)"

    @classmethod
    def poll(cls, context):
        obj = getattr(context, 'active_object', None)
        return bool(is_seq_member(obj) or (obj is not None and obj.type == 'ARMATURE'))

    def execute(self, context):
        bpy.ops.wm.call_menu(name=VIEW3D_MT_wot_seq_animation_add.bl_idname)
        return {'FINISHED'}


class VIEW3D_MT_wot_seq_animation_add(bpy.types.Menu):
    bl_idname = "VIEW3D_MT_wot_seq_animation_add"
    bl_label = "Add WoT SEQ Animation"

    def draw(self, context):
        layout = self.layout
        obj = getattr(context, "active_object", None)
        if not is_seq_member(obj):
            if obj is not None and obj.type == 'ARMATURE':
                prev_ctx = layout.operator_context
                layout.operator_context = 'INVOKE_DEFAULT'
                layout.operator(WOT_OT_BindAnimProcessedToModel.bl_idname,
                                text='Existing anim_processed...', icon='ACTION')
                layout.operator_context = prev_ctx
            else:
                layout.label(text="Select a WoT Model or first-level SEQ member.", icon='INFO')
            return

        # The .seq Root has a deliberately different authoring surface from a
        # normal MODEL.  It is a model-like coordinate-space owner, may directly
        # schedule nested SEQs, and may own overlapping anim_processed instances
        # that bring their own models.
        if bool(obj.get(PROP_SEQ_ROOT, False)):
            layout.label(text="SEQ Root", icon='ANIM')
            layout.separator()
            previous_context = layout.operator_context
            layout.operator_context = 'INVOKE_DEFAULT'
            layout.operator(WOT_OT_AddSeqRootAnimationProcessed.bl_idname, text="Animation", icon='ACTION')
            layout.operator_context = previous_context
            if _seq_track_action(obj, "VISIBILITY") is None:
                op = layout.operator(WOT_OT_AddSeqAnimationTrack.bl_idname, text="Visibility", icon='HIDE_OFF')
                op.track_key = "VISIBILITY"
            else:
                row = layout.row()
                row.enabled = False
                row.label(text="Visibility (already added)", icon='CHECKMARK')
            previous_context = layout.operator_context
            layout.operator_context = 'INVOKE_DEFAULT'
            layout.operator(WOT_OT_AddSeq.bl_idname, text="Sequence", icon='ANIM')
            layout.operator_context = previous_context
            layout.menu(VIEW3D_MT_wot_seq_material_animation_add.bl_idname, text="Material", icon='MATERIAL')
            return

        kind = seq_member_type(obj)
        layout.label(text="%s Animations" % kind.title(), icon={'MODEL':'ARMATURE_DATA','PARTICLE':'PARTICLES','LIGHT':'LIGHT','SOUND':'SPEAKER'}.get(kind, 'ACTION'))
        layout.separator()
        if kind == MEMBER_MODEL:
            prev_ctx = layout.operator_context
            layout.operator_context = 'INVOKE_DEFAULT'
            layout.operator(WOT_OT_BindAnimProcessedToModel.bl_idname,
                            text='Animation (.anim_processed)...', icon='ACTION')
            layout.operator_context = prev_ctx
            layout.separator()
        available = _seq_available_track_defs(obj)
        for definition in available:
            op = layout.operator(
                WOT_OT_AddSeqAnimationTrack.bl_idname,
                text=definition["label"] + ("..." if definition.get("multi") else ""),
                icon=definition.get("icon", 'ACTION'),
            )
            op.track_key = definition["key"]

        material_available = False
        if kind == MEMBER_MODEL:
            mats = _model_materials(obj)
            material_available = any(bool(_available_material_params(obj, mat)) for mat in mats)
            if available:
                layout.separator()
            layout.menu(
                VIEW3D_MT_wot_seq_material_animation_add.bl_idname,
                text="Material",
                icon='MATERIAL',
            )

        if not available and not material_available and kind != MEMBER_MODEL:
            layout.label(text="All unique animation types are already present.", icon='CHECKMARK')


class VIEW3D_PT_wot_seq_animation_sources(bpy.types.Panel):
    bl_label = "SEQ Animations"
    bl_idname = "VIEW3D_PT_wot_seq_animation_sources"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'WoT SEQ'

    @classmethod
    def poll(cls, context):
        return is_seq_member(getattr(context, "active_object", None))

    def draw(self, context):
        layout = self.layout
        obj = context.active_object
        kind = seq_member_type(obj)
        row = layout.row()
        if bool(obj.get(PROP_SEQ_ROOT, False)):
            row.label(text="SEQ Root: %s" % obj.name, icon='ANIM')
        else:
            row.label(text="%s: %s" % (kind.title(), obj.name), icon={'MODEL':'ARMATURE_DATA','PARTICLE':'PARTICLES','LIGHT':'LIGHT','SOUND':'SPEAKER'}.get(kind, 'ACTION'))
        row = layout.row()
        row.menu(VIEW3D_MT_wot_seq_animation_add.bl_idname, text="Add Animation", icon='ADD')
        row.label(text="Shift+N")
        root = find_seq_root(obj)
        if root is not None:
            duration = _seq_global_duration(root, context.scene)
            timing = layout.box()
            timing.label(text="Global SEQ Range", icon='TIME')
            row = timing.row(align=True)
            row.prop(context.scene, "frame_start", text="Start")
            row.prop(context.scene, "frame_end", text="End")
            timing.label(text="Duration: %.6f s" % duration)

        if bool(obj.get(PROP_SEQ_ROOT, False)):
            visibility = _seq_track_action(obj, "VISIBILITY")
            if visibility is not None:
                row = layout.row(align=True)
                row.label(text="Visibility (Root anim_processed models)", icon='HIDE_OFF')
                edit = row.operator(WOT_OT_EditSeqAnimationTrack.bl_idname, text="", icon='RIGHTARROW')
                edit.action_name = visibility.name
                rem = row.operator(WOT_OT_RemoveSeqAnimationTrack.bl_idname, text="", icon='X')
                rem.action_name = visibility.name
            anim_box = layout.box()
            anim_box.label(text="Root anim_processed Instances", icon='ACTION')
            markers = _iter_root_animation_markers(obj)
            if not markers:
                anim_box.label(text="None. These resources may overlap and each brings its own model.", icon='INFO')
            for marker in markers:
                card = anim_box.box()
                head = card.row(align=True)
                resource = str(marker.get(PROP_SEQ_ROOT_ANIM_RESOURCE, marker.get(PROP_ANIM_RESOURCE, marker.name)) or marker.name)
                head.label(text=os.path.basename(resource) or marker.name, icon='ACTION')
                timing_action = _root_animation_timing_action(marker, obj, create=False)
                if timing_action is not None:
                    edit = head.operator(WOT_OT_EditSeqAnimationTrack.bl_idname, text="", icon='NLA')
                    edit.action_name = timing_action.name
                sel = head.operator(WOT_OT_SelectSeqRootAnimationTarget.bl_idname, text="", icon='RESTRICT_SELECT_OFF')
                sel.marker_name = marker.name
                rem = head.operator(WOT_OT_RemoveSeqRootAnimationProcessed.bl_idname, text="", icon='X')
                rem.marker_name = marker.name
                row = card.row(align=True)
                row.prop(marker, "wot_seq_root_anim_start", text="Start")
                row.prop(marker, "wot_seq_root_anim_end", text="End")
                card.prop(marker, "wot_seq_root_anim_speed", text="Speed")
                target = _root_animation_target(marker)
                if target is not None:
                    card.label(text="Model: %s" % target.name, icon='ARMATURE_DATA')
                else:
                    card.label(text="Model unresolved (anim_processed must embed a model path)", icon='ERROR')
            anim_box.label(text="If the source finishes early it holds its last pose; a short interval cuts it and holds that pose.", icon='INFO')
            anim_box.label(text="Brought models remain visible outside their animation intervals.", icon='INFO')

            child_box = layout.box()
            child_box.label(text="Direct Child SEQ Intervals", icon='ANIM')
            child_roots = _nested_seq_roots_for_model(obj)
            if not child_roots:
                child_box.label(text="None. Root -> SEQ is valid; use Shift+A or Shift+N > Sequence.", icon='INFO')
            for child_root in child_roots:
                row = child_box.row(align=True)
                row.label(text=str(child_root.get(PROP_SEQ_NAME, child_root.name) or child_root.name), icon='ANIM')
                action = _nested_seq_action_for_root(child_root, create=False, scene=context.scene)
                if action is not None:
                    edit = row.operator(WOT_OT_EditSeqAnimationTrack.bl_idname, text="", icon='NLA')
                    edit.action_name = action.name
                select = row.operator(WOT_OT_SelectNestedSeq.bl_idname, text="", icon='RIGHTARROW')
                select.root_name = child_root.name
                strip = _nested_seq_strip(obj, child_root, create=False, scene=context.scene)
                if strip is not None:
                    child_box.label(text="  %.3f .. %.3f" % (float(strip.frame_start), float(strip.frame_end)))
            child_box.label(text="Sequence blocks in this lane may be resized/moved but may not overlap.", icon='INFO')

            mat_box = layout.box()
            mat_box.label(text="Root Material Animations", icon='MATERIAL')
            mat_box.menu(VIEW3D_MT_wot_seq_material_animation_add.bl_idname, text="Material", icon='MATERIAL')
            mats = _model_materials(obj)
            if not mats:
                mat_box.label(text="No materials from Root anim_processed models are available yet.", icon='INFO')
            else:
                mat_box.label(text="Only materials belonging to Root anim_processed models are targeted.", icon='INFO')
            return

        box = layout.box()
        box.label(text="Animation Sources", icon='ACTION')
        transform = _get_seq_transform_action(obj, create=False)
        if transform is not None and _action_has_keys(transform):
            row = box.row(align=True)
            row.label(text=SEQ_TRANSFORM_ACTION_LABEL, icon='ORIENTATION_GLOBAL')
            op = row.operator(WOT_OT_EditSeqAnimationTrack.bl_idname, text="", icon='RIGHTARROW')
            op.action_name = transform.name

        actions = [a for a in (_iter_seq_track_actions(obj) or ()) if str(a.get(PROP_SEQ_TRACK_KEY, "") or "").upper() != "NESTED_SEQ"]
        pose_strips = _iter_model_pose_strips(obj) if kind == MEMBER_MODEL else []
        has_any = bool(actions) or bool(pose_strips)
        if not has_any:
            if transform is None or not _action_has_keys(transform):
                box.label(text="No special animations yet.", icon='INFO')
        else:
            order = {d["key"]: i for i, d in enumerate(_SEQ_TRACK_DEFS.get(kind, ()))}
            actions.sort(key=lambda a: (order.get(str(a.get(PROP_SEQ_TRACK_KEY, "")), 999), a.name))
            for action in actions:
                row = box.row(align=True)
                label = str(action.get(PROP_SEQ_TRACK_LABEL, action.name))
                mode = str(action.get(PROP_SEQ_TRACK_MODE, ""))
                row.label(text=label, icon='ACTION')
                if mode:
                    row.label(text=mode)
                if str(action.get(PROP_SEQ_TRACK_KEY, "") or "").upper() == "ATTACH":
                    add = row.operator(WOT_OT_AddAttachInterval.bl_idname, text="", icon='ADD')
                    add.action_name = action.name
                edit = row.operator(WOT_OT_EditSeqAnimationTrack.bl_idname, text="", icon='RIGHTARROW')
                edit.action_name = action.name
                op = row.operator(WOT_OT_RemoveSeqAnimationTrack.bl_idname, text="", icon='X')
                op.action_name = action.name
            if pose_strips:
                for pose_strip in pose_strips:
                    pose_action = getattr(pose_strip, 'action', None)
                    if pose_action is None:
                        continue
                    row = box.row(align=True)
                    row.label(text=str(pose_action.name), icon='ACTION')
                    row.label(text='%.2f .. %.2f' % (float(pose_strip.frame_start), float(pose_strip.frame_end)))
                    rename = row.operator(WOT_OT_RenameModelPoseAnimation.bl_idname, text='', icon='GREASEPENCIL')
                    rename.action_name = pose_action.name
                    edit = row.operator(WOT_OT_ActivateModelPoseAnimation.bl_idname, text='', icon='RIGHTARROW')
                    edit.action_name = pose_action.name
                    edit.strip_index = _iter_model_pose_strips(obj).index(pose_strip)
                    rem = row.operator(WOT_OT_RemoveModelPoseAnimation.bl_idname, text='', icon='X')
                    rem.action_name = pose_action.name
                box.label(text='Model bone animations use the NLA seq_ModelAnimation lane and may not overlap.', icon='INFO')

        if kind == MEMBER_MODEL:
            mat_box = layout.box()
            mat_box.label(text="Material Animations", icon='MATERIAL')
            mat_box.menu(
                VIEW3D_MT_wot_seq_material_animation_add.bl_idname,
                text="Material",
                icon='MATERIAL',
            )
            mats = _model_materials(obj)
            if not mats:
                mat_box.label(text="No materials are used by this model.", icon='INFO')
            layout.label(text='Edit model bone clips from the Action/Graph editor; timing lives on the NLA seq_ModelAnimation lane.', icon='INFO')
        elif kind == MEMBER_LIGHT:
            layout.label(text="Light materials are intentionally not part of this stage.", icon='INFO')


class WOT_OT_CaptureSeqTransform(bpy.types.Operator):
    bl_idname = "wot_seq.capture_transform"
    bl_label = "Capture SEQ Transform Key"
    bl_description = "Capture the current allowed object transform into the independent seq_Transform Action"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return is_seq_member(context.active_object)

    def execute(self, context):
        action = capture_seq_transform(context.active_object, context.scene.frame_current)
        if action is None:
            return {'CANCELLED'}
        self.report({'INFO'}, "Captured %s at frame %s" % (SEQ_TRANSFORM_ACTION_LABEL, context.scene.frame_current))
        return {'FINISHED'}


def _root_anim_start_get(self):
    try:
        return float(self.get(PROP_SEQ_ROOT_ANIM_START, 0.0) or 0.0)
    except Exception:
        return 0.0


def _root_anim_start_set(self, value):
    try:
        self[PROP_SEQ_ROOT_ANIM_START] = float(value)
    except Exception:
        pass


def _root_anim_end_get(self):
    try:
        return float(self.get(PROP_SEQ_ROOT_ANIM_END, 1.0) or 1.0)
    except Exception:
        return 1.0


def _root_anim_end_set(self, value):
    try:
        self[PROP_SEQ_ROOT_ANIM_END] = float(value)
    except Exception:
        pass


def _root_anim_speed_get(self):
    try:
        return float(self.get(PROP_SEQ_ROOT_ANIM_SPEED, 1.0) or 1.0)
    except Exception:
        return 1.0


def _root_anim_speed_set(self, value):
    try:
        self[PROP_SEQ_ROOT_ANIM_SPEED] = max(1.0e-8, float(value))
    except Exception:
        pass


def _update_root_animation_timing(self, context):
    try:
        if not bool(self.get(PROP_SEQ_ROOT_ANIM_INSTANCE, False)):
            return
        start, end = _root_animation_local_range(self, find_seq_root(getattr(self, "parent", None)))
        self[PROP_SEQ_ROOT_ANIM_START] = float(start)
        self[PROP_SEQ_ROOT_ANIM_END] = float(end)
        self[PROP_SEQ_ROOT_ANIM_SPEED] = max(1.0e-8, float(self.get(PROP_SEQ_ROOT_ANIM_SPEED, 1.0) or 1.0))
        scene = getattr(context, "scene", None) if context is not None else getattr(bpy.context, "scene", None)
        if scene is not None:
            _ensure_root_animation_timing_surface(self, scene)
            _sync_internal_seq_animation_timing(scene, _active_seq_root_from_context(context or bpy.context))
            try:
                scene.frame_set(scene.frame_current)
            except Exception:
                pass
    except Exception:
        pass


def _update_light_kind(self, context):
    if getattr(self, "type", None) != 'LIGHT' or not self.get(PROP_SEQ_MEMBER) == MEMBER_LIGHT:
        return
    try:
        kind = str(self.wot_seq_light_kind)
        if kind in {'POINT', 'SPOT'} and self.data.type != kind:
            self.data.type = kind
    except Exception:
        pass


class OBJECT_PT_wot_seq_params(bpy.types.Panel):
    bl_label = ".SEQ Params"
    bl_idname = "OBJECT_PT_wot_seq_params"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "object"

    @classmethod
    def poll(cls, context):
        obj = context.object
        return bool(obj and (
            obj.get(PROP_SEQ_ROOT) or is_seq_member(obj) or obj.get(PROP_ANIM_RESOURCE)
        ))

    def draw(self, context):
        layout = self.layout
        obj = context.object

        owner, action, label = _animation_marker_action(obj)
        if owner is not None and action is not None:
            pose = bool(obj.get(PROP_ANIM_RESOURCE, False))
            layout.label(
                text=("anim_processed Animation" if pose else "SEQ Transform Animation"),
                icon=('ACTION' if pose else 'ORIENTATION_GLOBAL'),
            )
            layout.label(text="Owner: " + owner.name)
            layout.label(text="Animation: " + (label or action.name))
            bounds = _action_key_bounds(action)
            info = layout.box()
            info.label(text="Animation Content", icon='KEY_HLT')
            if bounds:
                info.label(text="First key: %.3f" % float(bounds[0]))
                info.label(text="Last key: %.3f" % float(bounds[1]))
            else:
                info.label(text="No keys yet.", icon='INFO')
            root = find_seq_root(owner)
            if root is not None:
                duration = _seq_global_duration(root, context.scene)
                timing_box = layout.box()
                timing_box.label(text="Global SEQ Range", icon='TIME')
                timing_box.prop(context.scene, "frame_start", text="Start")
                timing_box.prop(context.scene, "frame_end", text="End")
                timing_box.label(text="Duration: %.6f s" % duration)
                timing_box.label(text="Keys outside this range stay authored but are not played by this SEQ.", icon='INFO')
            return

        if obj.get(PROP_SEQ_ROOT):
            layout.label(text="WoT SEQ Resource", icon='ANIM')
            layout.prop(obj, '["wot_seq_name"]', text="Name")
            duration = _seq_global_duration(obj, context.scene)
            timing = layout.box()
            timing.label(text="Global SEQ Range", icon='TIME')
            timing.prop(context.scene, "frame_start", text="Start")
            timing.prop(context.scene, "frame_end", text="End")
            timing.label(text="Duration: %.6f s" % duration)
            timing.label(text="Every Transform / Attach / property / anim_processed source shares this range.", icon='INFO')
            timing.label(text="Animation keys may exist outside it, but those frames are clipped during SEQ playback.", icon='INFO')
            return

        kind = seq_member_type(obj)
        layout.label(text="SEQ %s" % kind.title(), icon={'MODEL':'ARMATURE_DATA','PARTICLE':'PARTICLES','LIGHT':'LIGHT','SOUND':'SPEAKER'}.get(kind, 'OBJECT_DATA'))
        layout.prop(obj, '["wot_seq_name"]', text="SEQ Name")
        root = find_seq_root(obj)
        if root is not None:
            duration = _seq_global_duration(root, context.scene)
            timing = layout.box()
            timing.label(text="Global SEQ Range", icon='TIME')
            timing.prop(context.scene, "frame_start", text="Start")
            timing.prop(context.scene, "frame_end", text="End")
            timing.label(text="Duration: %.6f s" % duration)
        if kind in {MEMBER_MODEL, MEMBER_PARTICLE}:
            if PROP_SEQ_RESOURCE in obj:
                resource_row = layout.row(align=True)
                resource_row.prop(obj, '["wot_seq_resource_path"]', text="Resource")
                button = resource_row.operator('wot_vfs.pick_path', text='', icon='FILE_FOLDER')
                button.owner_type = 'OBJECT'
                button.owner_name = obj.name
                button.property_name = '["wot_seq_resource_path"]'
                button.filter_kind = 'MODEL' if kind == MEMBER_MODEL else 'VFX'
            else:
                layout.label(text="Resource: " + (_member_resource_path(obj) or "(not set)"), icon='INFO')
        if kind == MEMBER_MODEL:
            row = layout.row(align=True)
            row.operator_context = 'INVOKE_DEFAULT'
            row.operator(WOT_OT_BindAnimProcessedToModel.bl_idname,
                         text='Add anim_processed to Model', icon='ACTION')
            if PROP_SEQ_CAST_SHADOW in obj:
                layout.prop(obj, '["wot_seq_cast_shadow"]', text="Cast Shadow")
            else:
                layout.label(text="Cast Shadow: False", icon='INFO')
            child_roots = _nested_seq_roots_for_model(obj)
            nested = layout.box()
            nested.label(text="Child SEQ Intervals", icon='ANIM')
            if not child_roots:
                nested.label(text="None (Shift+A on this MODEL to create one).", icon='INFO')
            else:
                for child_root in child_roots:
                    row = nested.row(align=True)
                    row.label(text=str(child_root.get(PROP_SEQ_NAME, child_root.name) or child_root.name))
                    action = _nested_seq_action_for_root(child_root, create=False, scene=context.scene)
                    if action is not None:
                        op = row.operator(WOT_OT_EditSeqAnimationTrack.bl_idname, text="", icon='NLA')
                        op.action_name = action.name
                    op = row.operator(WOT_OT_SelectNestedSeq.bl_idname, text="", icon='RIGHTARROW')
                    op.root_name = child_root.name
            layout.label(text="Pose/bone clips stay .anim_processed; object transforms stay seq_Transform.", icon='INFO')
        elif kind == MEMBER_LIGHT:
            layout.prop(obj, "wot_seq_light_kind", text="Type")
        elif kind == MEMBER_SOUND:
            layout.label(text="Sound owner is an Empty; only Position is serializable.", icon='INFO')

        box = layout.box()
        box.label(text="SEQ Transform", icon='ORIENTATION_GLOBAL')
        action = _get_seq_transform_action(obj, create=False)
        box.label(text=(SEQ_TRANSFORM_ACTION_LABEL + " (independent source; compiled for playback)" if action else "Created after explicit transform keying"))
        box.operator(WOT_OT_CaptureSeqTransform.bl_idname, icon='KEY_HLT')
        allow = _ALLOWED_PATHS.get(kind, set())
        readable = []
        if 'location' in allow: readable.append('Position')
        if 'rotation_euler' in allow or 'rotation_quaternion' in allow: readable.append('Rotation')
        if 'scale' in allow: readable.append('Scale')
        box.label(text="Allowed: " + " + ".join(readable))

        anim_box = layout.box()
        anim_box.label(text="Special SEQ Animations", icon='ACTION')
        anim_box.menu(VIEW3D_MT_wot_seq_animation_add.bl_idname, text="Add Animation (Shift+N)", icon='ADD')
        available = _seq_available_track_defs(obj)
        if kind == MEMBER_MODEL:
            anim_box.menu(
                VIEW3D_MT_wot_seq_material_animation_add.bl_idname,
                text="Material",
                icon='MATERIAL',
            )
        if not available and kind != MEMBER_MODEL:
            anim_box.label(text="All unique types already added.", icon='CHECKMARK')



def menu_add(self, context):
    # VIEW3D_MT_add can inherit an EXEC operator context from surrounding menu
    # code. Explicit INVOKE is required so every resource opens its Prefab-like
    # creation dialog instead of immediately accepting defaults.
    layout = self.layout
    previous_context = layout.operator_context
    layout.operator_context = 'INVOKE_DEFAULT'
    try:
        layout.operator(WOT_OT_AddModel.bl_idname, text="WoT Model", icon='ARMATURE_DATA')
        if (getattr(context, 'active_object', None) is not None and
                context.active_object.type == 'ARMATURE' and
                not context.active_object.get(PROP_SEQ_ROOT, False) and
                not is_seq_member(context.active_object)):
            # Outside a SEQ keep this convenient entry. Inside the SEQ the
            # animation belongs to the N panel / Shift+N animation menu.
            layout.operator(WOT_OT_BindAnimProcessedToModel.bl_idname,
                            text='Bind anim_processed to selected Model', icon='ACTION')
        layout.operator(WOT_OT_AddParticle.bl_idname, text="WoT Particle", icon='PARTICLES')
        layout.operator(WOT_OT_AddLight.bl_idname, text="WoT Light", icon='LIGHT')
        layout.operator(WOT_OT_AddSound.bl_idname, text="WoT Sound", icon='SPEAKER')
        layout.separator()
        active = getattr(context, "active_object", None)
        containing_root = find_seq_root(active) if active is not None else None
        if active is not None:
            try:
                if bool(active.get(PROP_SEQ_ROOT, False)):
                    containing_root = active
            except Exception:
                pass
        if containing_root is None:
            layout.operator(WOT_OT_AddSeq.bl_idname, text="WoT SEQ", icon='ANIM')
        elif active is not None and bool(active.get(PROP_SEQ_ROOT, False)):
            layout.operator(WOT_OT_AddSeq.bl_idname, text="WoT Child SEQ", icon='ANIM')
        # Root/MODEL sequence lanes accept many child resources, but their
        # parent-time windows may not overlap.
        layout.operator(WOT_OT_AddEffResource.bl_idname, text="WoT EFF", icon='FORCE_TURBULENCE')
    finally:
        layout.operator_context = previous_context


CLASSES = (
    WOT_OT_AddSeq,
    WOT_OT_AddModel,
    WOT_OT_AddParticle,
    WOT_OT_AddLight,
    WOT_OT_AddSound,
    WOT_OT_AddEffResource,
    WOT_OT_InsertSeqTrackKey,
    WOT_OT_SetSeqBoolKeyValue,
    WOT_OT_SetSeqSwitchValue,
    WOT_OT_AddAttachInterval,
    WOT_OT_RemoveAttachInterval,
    WOT_OT_SetAttachParent,
    WOT_OT_SetAttachNode,
    GRAPH_PT_wot_seq_track_editor,
    DOPESHEET_PT_wot_seq_track_editor,
    NLA_PT_wot_seq_attach_editor,
    NLA_PT_wot_seq_nested_seq_editor,
    NLA_PT_wot_seq_root_animation_editor,
    WOT_OT_SelectNestedSeq,
    WOT_OT_SetSeqSoundFadeCurve,
    WOT_OT_SetSeqSoundPlayType,
    WOT_OT_SeqSoundChooseProjectEvent,
    WOT_OT_SeqSoundImportExisting,
    WOT_OT_SeqSoundNewEvent,
    WOT_OT_SeqSoundEditEvent,
    WOT_OT_SeqSoundPreviewEvent,
    WOT_OT_SeqSoundStopPreview,
    WOT_OT_SeqSoundExportBank,
    NLA_PT_wot_seq_sound_editor,
    WOT_OT_AddSeqRootTransformChannel,
    WOT_OT_AddSeqRootAnimationProcessed,
    WOT_OT_SelectSeqRootAnimationTarget,
    WOT_OT_RemoveSeqRootAnimationProcessed,
    WOT_OT_ActivateModelPoseAnimation,
    WOT_OT_RemoveModelPoseAnimation,
    WOT_OT_RenameModelPoseAnimation,
    WOT_OT_EditModelPoseKeys,
    WOT_OT_ExitModelPoseKeys,
    DOPESHEET_PT_wot_seq_model_pose_tweak,
    NLA_PT_wot_seq_model_pose_editor,
    WOT_OT_BindAnimProcessedToModel,
    WOT_OT_AddSeqMaterialAnimationTrack,
    WOT_OT_EditSeqAnimationTrack,
    WOT_OT_AddSeqAnimationTrack,
    WOT_OT_RemoveSeqAnimationTrack,
    WOT_OT_ShowSeqAnimationAdd,
    VIEW3D_MT_wot_seq_material_animation_add,
    VIEW3D_MT_wot_seq_animation_add,
    WOT_OT_CaptureSeqTransform,
    OBJECT_PT_wot_seq_params,
    VIEW3D_PT_wot_seq_animation_sources,
)

_model_pose_range_draw_handle = None


def _draw_model_pose_scene_window():
    """Draw the true scene-time SEQ window without changing source key times.

    Manual Frame Range in Blender's Action sidebar is a *source Action* range.
    Overwriting it with NLA Start/End caused time compression and repeated
    playback. This GPU overlay renders correct SEQ boundaries independently.
    """
    try:
        ctx = bpy.context
        area = getattr(ctx, 'area', None)
        region = getattr(ctx, 'region', None)
        scene = getattr(ctx, 'scene', None)
        obj = getattr(ctx, 'active_object', None)
        if (area is None or area.type != 'DOPESHEET_EDITOR' or region is None or
                region.type != 'WINDOW' or scene is None or
                not bool(getattr(scene, 'is_nla_tweakmode', False)) or
                obj is None or obj.type != 'ARMATURE'):
            return
        space = area.spaces.active
        if str(getattr(space, 'mode', '')) != 'ACTION':
            return
        wanted = str(obj.get('wot_seq_pose_tweak_action', '') or '')
        if not wanted:
            return
        strips = _iter_model_pose_strips(obj)
        idx = int(obj.get('wot_seq_pose_tweak_strip_index', -1))
        strip = strips[idx] if 0 <= idx < len(strips) and strips[idx].action.name == wanted else next(
            (st for st in strips if getattr(getattr(st, 'action', None), 'name', '') == wanted), None)
        bounds = _model_pose_scene_window(strip)
        if bounds is None:
            return
        a, b = bounds
        width, height = int(region.width), int(region.height)
        if width <= 0 or height <= 0:
            return
        v2d = region.view2d
        left = float(v2d.view_to_region(a, 0.0, clip=False)[0])
        right = float(v2d.view_to_region(b, 0.0, clip=False)[0])
        if not (math.isfinite(left) and math.isfinite(right)):
            return
        import gpu
        from gpu_extras.batch import batch_for_shader
        shader = gpu.shader.from_builtin('UNIFORM_COLOR')
        def quad(x0, x1):
            x0, x1 = max(0.0, min(float(width), x0)), max(0.0, min(float(width), x1))
            if x1 <= x0:
                return
            batch = batch_for_shader(shader, 'TRIS', {'pos': [
                (x0, 0), (x1, 0), (x1, height),
                (x0, 0), (x1, height), (x0, height),
            ]})
            shader.bind()
            shader.uniform_float('color', (0.08, 0.095, 0.12, 0.29))
            batch.draw(shader)
        gpu.state.blend_set('ALPHA')
        quad(0.0, left)
        quad(right, float(width))
        coords = []
        for x in (left, right):
            if 0.0 <= x <= float(width):
                coords.extend(((x, 0.0), (x, float(height))))
        if coords:
            batch = batch_for_shader(shader, 'LINES', {'pos': coords})
            shader.bind()
            shader.uniform_float('color', (1.0, 0.67, 0.18, 0.93))
            batch.draw(shader)
        gpu.state.blend_set('NONE')
    except Exception:
        # Never break a Blender viewport render because of a SEQ overlay.
        try:
            import gpu
            gpu.state.blend_set('NONE')
        except Exception:
            pass


def _register_model_pose_range_overlay():
    global _model_pose_range_draw_handle
    if _model_pose_range_draw_handle is not None:
        return
    try:
        _model_pose_range_draw_handle = bpy.types.SpaceDopeSheetEditor.draw_handler_add(
            _draw_model_pose_scene_window, (), 'WINDOW', 'POST_PIXEL')
    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
        print('[WoT SEQ] Could not install Action Editor SEQ range overlay:', exc)


def _unregister_model_pose_range_overlay():
    global _model_pose_range_draw_handle
    if _model_pose_range_draw_handle is None:
        return
    try:
        bpy.types.SpaceDopeSheetEditor.draw_handler_remove(_model_pose_range_draw_handle, 'WINDOW')
    except (RuntimeError, ValueError, TypeError, AttributeError):
        pass
    _model_pose_range_draw_handle = None


_registered = False


def register():
    global _registered
    if _registered:
        return
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Object.wot_seq_light_kind = bpy.props.EnumProperty(
        name="SEQ Light Type",
        items=(("POINT", "Omni", "BigWorld omni light"), ("SPOT", "Spot", "BigWorld spot light")),
        default="POINT",
        update=_update_light_kind,
    )
    bpy.types.Object.wot_seq_root_anim_start = bpy.props.FloatProperty(
        name="Start", get=_root_anim_start_get, set=_root_anim_start_set, update=_update_root_animation_timing,
    )
    bpy.types.Object.wot_seq_root_anim_end = bpy.props.FloatProperty(
        name="End", get=_root_anim_end_get, set=_root_anim_end_set, update=_update_root_animation_timing,
    )
    bpy.types.Object.wot_seq_root_anim_speed = bpy.props.FloatProperty(
        name="Speed", min=0.000001, get=_root_anim_speed_get, set=_root_anim_speed_set, update=_update_root_animation_timing,
    )
    bpy.types.VIEW3D_MT_add.append(menu_add)
    # Shift+N is context-sensitive only in Object Mode.  It leaves Mesh Edit
    # Mode's native Shift+N (recalculate normals) untouched.
    try:
        kc = bpy.context.window_manager.keyconfigs.addon
        if kc is not None:
            km = kc.keymaps.new(name='Object Mode', space_type='EMPTY')
            kmi = km.keymap_items.new(WOT_OT_ShowSeqAnimationAdd.bl_idname, 'N', 'PRESS', shift=True)
            _seq_addon_keymaps.append((km, kmi))
    except Exception:
        pass
    if _seq_pose_undo_pre not in bpy.app.handlers.undo_pre:
        bpy.app.handlers.undo_pre.append(_seq_pose_undo_pre)
    if _seq_pose_undo_post not in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.append(_seq_pose_undo_post)
    if seq_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(seq_depsgraph_update)
    if seq_frame_change_post not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(seq_frame_change_post)
    if seq_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(seq_load_post)
    if seq_animation_playback_pre not in bpy.app.handlers.animation_playback_pre:
        bpy.app.handlers.animation_playback_pre.append(seq_animation_playback_pre)
    if seq_animation_playback_post not in bpy.app.handlers.animation_playback_post:
        bpy.app.handlers.animation_playback_post.append(seq_animation_playback_post)
    try:
        _sync_scene(bpy.context.scene, None, auto_capture=False)
    except Exception:
        pass
    _registered = True
    _register_model_pose_range_overlay()
    try:
        if not bpy.app.timers.is_registered(_selection_watch_timer):
            bpy.app.timers.register(_selection_watch_timer, first_interval=0.15)
    except Exception:
        try:
            bpy.app.timers.register(_selection_watch_timer, first_interval=0.15)
        except Exception:
            pass


def unregister():
    global _registered, _last_active_object_ptr
    if not _registered:
        return
    _registered = False
    _unregister_model_pose_range_overlay()
    try:
        if bpy.app.timers.is_registered(_selection_watch_timer):
            bpy.app.timers.unregister(_selection_watch_timer)
    except Exception:
        pass
    _pending_pose_strips.clear()
    for handlers, fn in (
        (bpy.app.handlers.undo_pre, _seq_pose_undo_pre),
        (bpy.app.handlers.undo_post, _seq_pose_undo_post),
        (bpy.app.handlers.depsgraph_update_post, seq_depsgraph_update),
        (bpy.app.handlers.frame_change_post, seq_frame_change_post),
        (bpy.app.handlers.load_post, seq_load_post),
        (bpy.app.handlers.animation_playback_pre, seq_animation_playback_pre),
        (bpy.app.handlers.animation_playback_post, seq_animation_playback_post),
    ):
        try:
            handlers.remove(fn)
        except Exception:
            pass
    for km, kmi in list(_seq_addon_keymaps):
        try:
            km.keymap_items.remove(kmi)
        except Exception:
            pass
    _seq_addon_keymaps.clear()
    try:
        bpy.types.VIEW3D_MT_add.remove(menu_add)
    except Exception:
        pass
    for _prop_name in (
        "wot_seq_root_anim_start", "wot_seq_root_anim_end", "wot_seq_root_anim_speed",
        "wot_seq_light_kind",
    ):
        try:
            delattr(bpy.types.Object, _prop_name)
        except Exception:
            pass
    for cls in reversed(CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    _last_frame_by_scene.clear()
    _last_transform.clear()
    _timing_selection_by_scene.clear()
    _last_scene_range_by_scene.clear()
    _playback_active_by_scene.clear()
    _runtime_playback_state_by_scene.clear()
    try:
        _seq_sound_runtime_stop(None)
    except Exception:
        pass
    _seq_sound_runtime_state_by_scene.clear()
    _seq_sound_runtime_errors.clear()
    _last_active_object_ptr = None

__all__ = [
    "PROP_SEQ_ROOT", "PROP_SEQ_MEMBER", "PROP_SEQ_NAME", "PROP_SEQ_RESOURCE",
    "PROP_SEQ_NESTED", "PROP_SEQ_NESTED_PARENT_MODEL", "PROP_SEQ_NESTED_CHILD", "PROP_SEQ_NESTED_VALID_START",
    "PROP_SEQ_NESTED_ACTION", "PROP_SEQ_NESTED_ROOT",
    "MEMBER_MODEL", "MEMBER_PARTICLE", "MEMBER_LIGHT", "MEMBER_SOUND",
    "find_seq_root", "is_seq_member", "is_nested_seq_root", "mark_nested_seq", "mark_seq_member", "mark_wot_model_tree",
    "is_wot_model_mesh", "capture_seq_transform", "separate_object_transform_curves",
    "ensure_seq_transform_marker", "ensure_animation_resource_marker",
    "sync_selected_animation_timing", "recompute_seq_timing",
    "create_seq_animation_track", "remove_seq_animation_track", "register", "unregister",
]
