# -*- coding: utf-8 -*-
"""Initial live Blender -> WoT .prefab exporter.

The raw imported prefab is used as the schema/preservation base, while Blender
scene datablocks are the editor truth for fields we currently understand:

* prefab resource fields (__type__, version, versionModules)
* serialized GameObject name / flags / components / static Transform
* explicit Blender deletions already reconciled by scene_sync
* BW::SequenceComponent Transform parameters from Blender Actions/F-Curves

Unknown components and data are preserved from the working prefab JSON.
"""
import copy
import json
import math
import os

import bpy
from mathutils import Matrix, Quaternion, Euler, Vector

from .constants import PREFAB_RAW_TYPE, FRAME_ORIGIN
from .raw_storage import load_raw_prefab, update_raw_prefab
from .resource import (
    is_resource_collection, root_object, idprop_to_json,
    nested_resource_for, source_path,
)
from .scene_sync import reconcile_deleted
from .schema import (
    walk_game_objects, index_game_objects, sequence_owners, layer_name,
)
from .live_edit import resolve_animation
from .prefab_reference import (
    prefab_reference_nodes, build_instance_overrides, resolve_prefab_resource,
)
from .schema import load_prefab_file
from .transforms import (
    bl_matrix_to_bw, bw_transform_to_bl_matrix, bw_values_to_matrix,
    clean_angle_deg, clean_time_seconds,
)


_EPS = 1.0e-4
_DEFAULT_SCALAR_TANGENT = 1.5707999467849731
_DEFAULT_ROT_TANGENT = 1.1754900067970481e-38


def _fps(scene):
    return float(scene.render.fps) / float(scene.render.fps_base or 1.0)


def _path_parts(parameter):
    out = []
    for item in parameter.get('property', []) or []:
        if isinstance(item, dict) and '__cvalue__' in item:
            out.append(str(item.get('__cvalue__')))
    return out


def _frame_window(track, fps):
    start = float(track.get('startTime', 0.0) or 0.0)
    end = float(track.get('endTime', start) or start)
    return (
        float(FRAME_ORIGIN) + start * fps,
        float(FRAME_ORIGIN) + end * fps,
        start,
    )


def _target_prefix(live):
    if live and live.get('kind') == 'BONE':
        bone = live.get('bone')
        if bone is None:
            return None
        qname = bone.name.replace('\\', '\\\\').replace('"', '\\"')
        return 'pose.bones["%s"]' % qname
    return ''


def _transform_curves(action, live):
    if action is None:
        return []
    prefix = _target_prefix(live)
    if prefix is None:
        return []
    paths = {
        (prefix + '.' if prefix else '') + 'location',
        (prefix + '.' if prefix else '') + 'rotation_quaternion',
        (prefix + '.' if prefix else '') + 'rotation_euler',
        (prefix + '.' if prefix else '') + 'rotation_axis_angle',
        (prefix + '.' if prefix else '') + 'scale',
    }
    return [fc for fc in action.fcurves if fc.data_path in paths]



def _rotation_source(action, live):
    """Resolve active Blender rotational F-Curve representation.

    Important for existing .blend projects: imported Actions often contain
    quaternion curves even after the user has switched the object/bone to Euler.
    Those stale curves must not override the values visible in Blender.
    """
    target = live.get('bone') if live.get('kind') == 'BONE' else live.get('object')
    prefix = _target_prefix(live)
    if target is None or prefix is None:
        return None
    prefix = (prefix + '.') if prefix else ''
    names = ('rotation_euler', 'rotation_quaternion', 'rotation_axis_angle')
    available = {
        name: any(fc.data_path == prefix + name for fc in action.fcurves)
        for name in names
    }
    mode = getattr(target, 'rotation_mode', 'QUATERNION')
    preferred = ('rotation_quaternion' if mode == 'QUATERNION' else
                 'rotation_axis_angle' if mode == 'AXIS_ANGLE' else
                 'rotation_euler')
    if available.get(preferred):
        return preferred
    # Never silently export stale quaternion/euler F-Curves after the user
    # switches the bone's Blender rotation mode. They are NOT equivalent
    # channels and do not automatically convert with rotation_mode.
    stale = [name for name in names if available[name]]
    if stale:
        raise ValueError(
            'WoT prefab export: %s has rotation_mode=%s but Action %s '
            'contains only %s rotation F-Curves. Key the active rotation mode '
            'and remove/disconnect stale curves, or restore the matching mode.'
            % (getattr(target, 'name', '<unknown>'), mode,
               getattr(action, 'name', '<unnamed>'), ', '.join(stale)))
    return None


def _track_frames(action, live, track, fps):
    lo, hi, _ = _frame_window(track, fps)
    frames = set()
    for fc in _transform_curves(action, live):
        for kp in fc.keyframe_points:
            frame = float(kp.co.x)
            if lo - _EPS <= frame <= hi + _EPS:
                frames.add(frame)
    return sorted(frames)


def _curve(action, path, index):
    try:
        return action.fcurves.find(path, index=index)
    except Exception:
        return None


def _eval_vector(action, path, size, frame, defaults):
    vals = list(defaults)
    for i in range(size):
        fc = _curve(action, path, i)
        if fc is not None:
            vals[i] = float(fc.evaluate(frame))
    return vals


def _export_euler_values(action, live, values):
    """Return the authored Blender Euler coordinates without changing pose.

    Inverting an angle is NOT equivalent to choosing the same-pose Euler
    winding (plus/minus whole turns); it changes the actual 3D orientation.
    The Blender-to-WoT basis conversion remains in _evaluate_live_bw_matrix.
    """
    return list(values)


def _compose(loc, quat, scale):
    q = Quaternion(quat)
    try:
        q.normalize()
    except Exception:
        pass
    return (
        Matrix.Translation(Vector(loc)) @
        q.to_matrix().to_4x4() @
        Matrix.Diagonal((float(scale[0]), float(scale[1]), float(scale[2]), 1.0))
    )


def _rest_local(arm, bone_name):
    bone = arm.data.bones.get(bone_name) if arm is not None else None
    if bone is None:
        return None
    if bone.parent is not None:
        return bone.parent.matrix_local.inverted() @ bone.matrix_local
    return bone.matrix_local.copy()


def _evaluate_live_bw_matrix(live, node, action, frame):
    """Evaluate one Action target at one frame and return its local BW matrix."""
    if live.get('kind') == 'BONE':
        arm = live.get('armature')
        pbone = live.get('bone')
        if arm is None or pbone is None:
            return None
        prefix = _target_prefix(live)
        # On a model CHILD, an absent F-Curve component is NOT zero.
        # Blender retains the unkeyed value on the PoseBone itself. Older
        # code used (0,0,0)/(1,1,1) here, whereas _authored_rotation_values
        # already read from the PoseBone, so both representations disagreed.
        is_child = getattr(pbone, 'parent', None) is not None
        loc_defaults = tuple(pbone.location) if is_child else (0.0, 0.0, 0.0)
        scale_defaults = tuple(pbone.scale) if is_child else (1.0, 1.0, 1.0)
        loc = _eval_vector(action, prefix + '.location', 3, frame, loc_defaults)
        scale = _eval_vector(action, prefix + '.scale', 3, frame, scale_defaults)

        src = _rotation_source(action, live)
        if src == 'rotation_quaternion':
            quat_defaults = tuple(pbone.rotation_quaternion) if is_child else (1.0, 0.0, 0.0, 0.0)
            quat = _eval_vector(action, prefix + '.rotation_quaternion', 4, frame,
                                quat_defaults)
        elif src == 'rotation_axis_angle':
            aa_defaults = tuple(pbone.rotation_axis_angle) if is_child else (0.0, 0.0, 1.0, 0.0)
            aa = _eval_vector(action, prefix + '.rotation_axis_angle', 4, frame,
                              aa_defaults)
            axis = Vector((aa[1], aa[2], aa[3]))
            if axis.length_squared < 1.0e-20:
                axis = Vector((0.0, 1.0, 0.0))
            axis.normalize()
            q = Quaternion(axis, aa[0])
            quat = (q.w, q.x, q.y, q.z)
        else:
            mode = pbone.rotation_mode
            if mode in {'QUATERNION', 'AXIS_ANGLE'}:
                mode = 'XYZ'
            eul_defaults = tuple(pbone.rotation_euler) if is_child else (0.0, 0.0, 0.0)
            eul = _eval_vector(action, prefix + '.rotation_euler', 3, frame,
                               eul_defaults)
            eul = _export_euler_values(action, live, eul)
            q = Euler(eul, mode).to_quaternion()
            quat = (q.w, q.x, q.y, q.z)

        basis = _compose(loc, quat, scale)
        rest = _rest_local(arm, pbone.name)
        if rest is None:
            return None
        # Normal bones retain the proven native rotation/export logic.
        # Model-child NodeLeader tracks are authored *relative to their own*
        # first local pose, NOT relative to the current/world parent pose.
        # The game itself performs the model-node parent/child composition.
        predicted = bl_matrix_to_bw(rest @ basis)
        anchor = live.get('_wot_model_child_anchor')
        if anchor is not None:
            delta = anchor['predicted_start'].inverted_safe() @ predicted
            return anchor['native_start'] @ delta
        return predicted

    obj = live.get('object')
    if obj is None:
        return None
    base_bl = bw_transform_to_bl_matrix(
        ((node.get('components') or {}).get('cgf::TransformComponent') or {})
    )
    base_loc, base_quat, base_scale = base_bl.decompose()

    loc = _eval_vector(action, 'location', 3, frame, base_loc)
    scale = _eval_vector(action, 'scale', 3, frame, base_scale)
    src = _rotation_source(action, live)
    if src == 'rotation_quaternion':
        quat = _eval_vector(action, 'rotation_quaternion', 4, frame,
                            (base_quat.w, base_quat.x, base_quat.y, base_quat.z))
    elif src == 'rotation_axis_angle':
        aa = _eval_vector(action, 'rotation_axis_angle', 4, frame,
                          (0.0, 0.0, 1.0, 0.0))
        axis = Vector((aa[1], aa[2], aa[3]))
        if axis.length_squared < 1.0e-20:
            axis = Vector((0.0, 1.0, 0.0))
        axis.normalize()
        q = Quaternion(axis, aa[0])
        quat = (q.w, q.x, q.y, q.z)
    else:
        mode = obj.rotation_mode
        if mode in {'QUATERNION', 'AXIS_ANGLE'}:
            mode = 'XYZ'
        base_e = base_quat.to_euler(mode)
        eul = _eval_vector(action, 'rotation_euler', 3, frame, base_e)
        eul = _export_euler_values(action, live, eul)
        q = Euler(eul, mode).to_quaternion()
        quat = (q.w, q.x, q.y, q.z)
    return bl_matrix_to_bw(_compose(loc, quat, scale))


def _bw_values(matrix):
    """Values derived only from the current LIVE Blender transform."""
    loc, quat, scale = matrix.decompose()
    eul = quat.to_euler('XYZ')

    def z(v):
        v = float(v)
        return 0.0 if abs(v) <= 1.0e-10 else v

    return {
        'position': {'x': z(loc.x), 'y': z(loc.y), 'z': z(loc.z)},
        'rotation': {
            'x': clean_angle_deg(math.degrees(float(eul.x))),
            'y': clean_angle_deg(math.degrees(float(eul.y))),
            'z': clean_angle_deg(math.degrees(float(eul.z))),
        },
        'scale': {'x': z(scale.x), 'y': z(scale.y), 'z': z(scale.z)},
    }


def _child_native_reference(track, action, live, node, frames, fps):
    """Re-anchor model-child Action motion to the first native Sequence pose.

    Existing WoT prefabs provide the native local transform as a first key.
    Using the same native starting pose and only this child's subsequent
    *relative* Action motion prevents mixing a parent model-node transform
    into the child's keys.  No Blender keyframes are added or altered.

    When no matching source key exists (new authoring), return None rather
    than guessing native rest/origin data.
    """
    bone = live.get('bone')
    if (live.get('kind') != 'BONE' or bone is None or
            bone.parent is None or not frames):
        return None
    first = float(frames[0])
    predicted_start = _evaluate_live_bw_matrix(live, node, action, first)
    if predicted_start is None:
        return None
    values = _bw_values(predicted_start)
    start_sec = float(track.get('startTime', 0.0) or 0.0)
    relative = (first - float(FRAME_ORIGIN)) / fps - start_sec
    copied = []
    for param in track.get('parameters', []) or []:
        if param.get('component') != 'cgf::TransformComponent':
            continue
        parts = _path_parts(param)
        if parts != ['rotation'] and not (
                len(parts) == 2 and parts[0] in ('position', 'scale') and
                parts[1] in ('x', 'y', 'z')):
            continue
        keys = param.get('keys') or []
        key = next((k for k in keys
                    if abs(float(k.get('time', -1e8)) - relative) < 0.002), None)
        if key is None:
            continue
        val = (key.get('value') or {}).get('__cvalue__')
        if parts == ['rotation'] and isinstance(val, dict):
            try:
                values['rotation'] = {axis: float(val[axis]) for axis in 'xyz'}
                copied.append('rotation')
            except (KeyError, ValueError, TypeError):
                pass
        elif len(parts) == 2:
            try:
                values[parts[0]][parts[1]] = float(val)
                copied.append('.'.join(parts))
            except (ValueError, TypeError):
                pass
    # Without an original rotation anchor the model-node rest orientation is
    # unknown. Do not derive it from current parent/world animation.
    if 'rotation' not in copied:
        return None
    original_start = bw_values_to_matrix({
        kind + '.' + axis: values[kind][axis]
        for kind in ('position', 'rotation', 'scale') for axis in 'xyz'
    })
    return {'predicted_start': predicted_start,
            'native_start': original_start,
            'native_rotation': dict(values['rotation']),
            'preserved': tuple(copied), 'first_frame': first}


def _child_native_axis_angle(action, live, node, frame):
    """Keep a model CHILD's native Euler branch fixed for a single-axis hinge.

    Some native child rests have XYZ Y=+/-90 (Euler gimbal singularity).
    Converting each endpoint independently through Quaternion.to_euler('XYZ')
    can produce three simultaneously changing native angles for ONE authored
    bone-local axis. WoT SpecialRotation then follows the wrong trajectory.

    The original native first key is the reference. For each later authored
    key try changing exactly ONE of its native angle coordinates. Accept only
    a candidate that matches the actual local 3D orientation, INCLUDING
    intermediate Action evaluations. No extra Sequence keys are created.
    """
    anchor = live.get('_wot_model_child_anchor')
    if not anchor:
        return None, 'no native first-key reference'
    start = float(anchor['first_frame'])
    base = anchor.get('native_rotation')
    if base is None:
        return None, 'missing native reference rotation'
    if abs(float(frame)-start) <= _EPS:
        return dict(base), 'exact first native rotation'
    if float(frame) < start:
        return None, 'frame before native reference'

    source = _rotation_source(action, live)
    raw_delta_deg = None
    if source in ('rotation_euler', 'rotation_axis_angle'):
        old = _authored_rotation_values(action, live, node, start)
        now = _authored_rotation_values(action, live, node, frame)
        if old[0] != now[0] or old[1] != now[1] or old[2] is None or now[2] is None:
            return None, 'rotation source changed'
        indices = (0, 1, 2) if source == 'rotation_euler' else (0,)
        moving = [i for i in indices if abs(float(old[2][i])-float(now[2][i])) > 1e-7]
        if not moving:
            return dict(base), 'returned to first authored child orientation'
        if len(moving) != 1:
            return None, 'motion not confined to one authored angle'
        raw_delta_deg = abs(math.degrees(float(now[2][moving[0]])-
                                         float(old[2][moving[0]])))
        if raw_delta_deg < 1.0e-6:
            return dict(base), 'constant authored child rotation'

    ref_rot = anchor['native_start'].to_quaternion()
    target_mat = _evaluate_live_bw_matrix(live, node, action, frame)
    if target_mat is None:
        return None, 'could not evaluate child transform'
    target_rot = target_mat.to_quaternion()
    rel = ref_rot.conjugated() @ target_rot
    rel.normalize()
    if rel.w < 0.0:
        rel.negate()
    shortest = math.degrees(2.0 * math.atan2(
        math.sqrt(float(rel.x)**2+float(rel.y)**2+float(rel.z)**2),
        abs(float(rel.w))))
    if raw_delta_deg is None:
        # Quaternion cannot contain a 360*N winding count; infer only the
        # shortest rotation and validate intermediate actual poses.
        raw_delta_deg = shortest
    if raw_delta_deg < 1.0e-6:
        return dict(base), 'no relative child rotation'

    # A native-axis hinge must match a single-component Euler change from
    # the first native pose. Do not assume that Blender's local Y is native Y;
    # the model's rest orientation can permute the axes.
    actual = _bw_values(target_mat)['rotation']
    matches = []
    for axis in 'xyz':
        for sign in (-1.0, +1.0):
            candidate = dict(base)
            candidate[axis] = clean_angle_deg(float(base[axis])+sign*raw_delta_deg)
            if not _rotation_matches_native(candidate, actual, tol=1e-6):
                continue
            # Several Euler branches are equivalent at Y=90. Verify the
            # actual Blender motion between the keys, WITHOUT adding keys.
            valid = True
            for fraction in (0.191, 0.397, 0.683, 0.821):
                probe_f = start+(float(frame)-start)*fraction
                probe_mat = _evaluate_live_bw_matrix(live, node, action, probe_f)
                if probe_mat is None:
                    valid=False
                    break
                if source in ('rotation_euler', 'rotation_axis_angle'):
                    probe = _authored_rotation_values(action, live, node, probe_f)
                    if probe[0] != source or probe[2] is None:
                        valid=False
                        break
                    probe_delta = abs(math.degrees(float(probe[2][moving[0]])-
                                                        float(old[2][moving[0]])))
                else:
                    qprobe = ref_rot.conjugated() @ probe_mat.to_quaternion()
                    qprobe.normalize()
                    probe_delta = math.degrees(2.0 * math.atan2(
                        math.sqrt(float(qprobe.x)**2 + float(qprobe.y)**2 + float(qprobe.z)**2),
                        abs(float(qprobe.w))))
                probe_candidate = dict(base)
                probe_candidate[axis] = clean_angle_deg(
                    float(base[axis])+sign*probe_delta)
                if not _rotation_matches_native(
                        probe_candidate, _bw_values(probe_mat)['rotation'], tol=1e-5):
                    valid=False
                    break
            if valid:
                # If multiple axes are equivalent at the reference gimbal
                # pose, choose the one involving least changes relative to
                # the existing previous key, keeping motion continuous.
                matches.append((axis, sign, candidate))
    if not matches:
        return None, 'child hinge needs coupled native angles; fallback'
    prev = live.get('_wot_model_child_prev_rotation') or base
    matches.sort(key=lambda item: (
        sum((float(item[2][k])-float(prev[k]))**2 for k in 'xyz'),
        'xyz'.index(item[0])))
    axis, sign, result = matches[0]
    return result, 'native single-axis hinge %s (%s)' % (axis, '+' if sign > 0 else '-')


def _point_interpolation(action, live, frame, rotation=False):
    prefix = _target_prefix(live)
    if prefix is None:
        return 'SpecialRotation' if rotation else 'Linear'
    names = []
    if rotation:
        source = _rotation_source(action, live)
        names = [((prefix + '.') if prefix else '') + source] if source else []
    else:
        names = [
            (prefix + '.' if prefix else '') + 'location',
            (prefix + '.' if prefix else '') + 'scale',
        ]
    seen_bezier = False
    for fc in action.fcurves:
        if fc.data_path not in names:
            continue
        for kp in fc.keyframe_points:
            if abs(float(kp.co.x) - frame) <= _EPS:
                if kp.interpolation == 'CONSTANT':
                    return 'Step'
                if kp.interpolation == 'BEZIER':
                    seen_bezier = True
    if rotation:
        # WoT uses SpecialRotation for ordinary rotational interpolation.
        return 'SpecialRotation'
    return 'CubicBezier' if seen_bezier else 'Linear'


def _default_tangents(rotation=False):
    v = _DEFAULT_ROT_TANGENT if rotation else _DEFAULT_SCALAR_TANGENT
    return {
        'left': {'x': v, 'y': v, 'z': v},
        'right': {'x': v, 'y': v, 'z': v},
    }


def _old_key_template(parameter, rel_time):
    keys = parameter.get('keys', []) or []
    if not keys:
        return None
    best = min(keys, key=lambda k: abs(float(k.get('time', 0.0) or 0.0) - rel_time))
    if abs(float(best.get('time', 0.0) or 0.0) - rel_time) <= 1.0e-4:
        return best
    return keys[0]


def _new_key(parameter, rel_time, value, action, live, frame, rotation=False):
    old = _old_key_template(parameter, rel_time)
    tangents = copy.deepcopy((old or {}).get('tangents') or _default_tangents(rotation))
    typ = _point_interpolation(action, live, frame, rotation=rotation)
    if rotation:
        wrapped = {'__ctype__': 'BW::Vector3', '__cvalue__': value}
    elif isinstance(value, dict):
        # Vector property support for future scanned prefab variants.
        wrapped = {'__ctype__': 'BW::Vector3', '__cvalue__': value}
    else:
        wrapped = {'__ctype__': 'float', '__cvalue__': float(value)}
    return {
        'tangents': tangents,
        'time': clean_time_seconds(rel_time),
        'type': typ,
        'value': wrapped,
    }


def _parameter_value(parts, vals):
    if parts == ['rotation']:
        return vals['rotation'], True
    if parts == ['position']:
        return vals['position'], False
    if parts == ['scale']:
        return vals['scale'], False
    if len(parts) == 2 and parts[0] in {'position', 'scale'} and parts[1] in {'x', 'y', 'z'}:
        return vals[parts[0]][parts[1]], False
    return None, False



# Rotation curves retain the exact Blender-authored key times. Do not add
# intermediate animation keys or bake the animation to one key per frame.
def _rotation_track_frames(action, live, track, fps):
    prefix = _target_prefix(live)
    source = _rotation_source(action, live)
    if prefix is None or source is None:
        return []
    path = (prefix + '.' if prefix else '') + source
    lo, hi, _start = _frame_window(track, fps)
    return sorted({float(kp.co.x)
                   for fc in action.fcurves if fc.data_path == path
                   for kp in fc.keyframe_points
                   if lo - _EPS <= float(kp.co.x) <= hi + _EPS})


# Unlike a Quaternion or a rotation Matrix, Euler and Axis-Angle animation
# channels can retain unlimited full revolutions. Write the authored signed
# ANGLES directly whenever the Blender->BW basis conversion is algebraically
# compatible with the native BW::Sequence XYZ Euler Vector3. Never bake keys.
_NATIVE_AXIS = {0: 'x', 1: 'z', 2: 'y'}


def _rotation_matches_native(native, canonical, tol=1.0e-6):
    """Check endpoint POSE while retaining native winding (+/- 360*N)."""
    try:
        qa = Euler(tuple(math.radians(float(native[k])) for k in 'xyz'), 'XYZ').to_quaternion()
        qb = Euler(tuple(math.radians(float(canonical[k])) for k in 'xyz'), 'XYZ').to_quaternion()
        return 1.0 - abs(float(qa.dot(qb))) <= tol
    except Exception:
        return False


def _authored_rotation_values(action, live, node, frame):
    """Read ACTIVE Blender rotation F-Curves in their original units.

    Evaluating the live Quaternion / matrix here would erase 360*N winding.
    """
    src = _rotation_source(action, live)
    prefix = _target_prefix(live)
    if src not in ('rotation_euler', 'rotation_axis_angle') or prefix is None:
        return None, None, None
    prefix = (prefix + '.') if prefix else ''
    target = live.get('bone') if live.get('kind') == 'BONE' else live.get('object')
    if target is None:
        return None, None, None
    if src == 'rotation_euler':
        if live.get('kind') == 'BONE':
            defaults = tuple(target.rotation_euler)
        else:
            base = bw_transform_to_bl_matrix(
                ((node.get('components') or {}).get('cgf::TransformComponent') or {}))
            defaults = tuple(base.decompose()[1].to_euler(target.rotation_mode))
        return src, getattr(target, 'rotation_mode', 'XYZ'), _eval_vector(
            action, prefix + src, 3, frame, defaults)
    return src, 'AXIS_ANGLE', _eval_vector(
        action, prefix + src, 4, frame, tuple(target.rotation_axis_angle))


def _native_direct_path_valid(action, live, node, start_frame, end_frame,
                              source, make_native):
    """Validate intermediate POSES without inserting any native keys."""
    if start_frame is None or abs(float(end_frame)-float(start_frame)) <= 1.0e-8:
        return True
    for fraction in (0.191, 0.397, 0.683, 0.821):
        f = float(start_frame) + (float(end_frame)-float(start_frame))*fraction
        try:
            vals = _authored_rotation_values(action, live, node, f)
            if vals[0] != source:
                return False
            candidate = make_native(vals[2])
            mat = _evaluate_live_bw_matrix(live, node, action, f)
            if mat is None or not _rotation_matches_native(
                    candidate, _bw_values(mat)['rotation'], tol=1.0e-5):
                return False
        except Exception:
            return False
    return True


def _native_unwrapped_rotation(action, live, node, frame, canonical,
                               previous_frame=None, previous_native=None):
    """Exact frame-key transfer, never creating an intermediate Sequence key.

    XZY Blender Euler -> XYZ BW Euler is a signed Y/Z permutation, including
    full turns. A single-axis Euler track in ANY of Blender's six modes is
    also exact when only that native axis is affected. Axis-angle curves
    work for native-aligned axes. For other cases defer to the existing
    quaternion/path branch selector rather than claiming an exact mapping.
    """
    source, mode, raw = _authored_rotation_values(action, live, node, frame)
    if source is None:
        return None, None
    if source == 'rotation_euler':
        # C @ Euler_XZY(x,z,y) @ C = Euler_XYZ(-x,-z,-y), with
        # C swapping Y/Z. This is valid for ANY signed angles (e.g. 3600).
        # For armatures, a non-identity bone rest matrix may invalidate the
        # direct local pose mapping; check against the ACTUAL exported pose.
        if mode == 'XZY' or sum(abs(float(a)) > 1.0e-7 for a in raw) <= 1:
            def converted(e):
                return {
                    'x': clean_angle_deg(-math.degrees(float(e[0]))),
                    'y': clean_angle_deg(-math.degrees(float(e[2]))),
                    'z': clean_angle_deg(-math.degrees(float(e[1]))),
                }
            value = converted(raw)
            if (_rotation_matches_native(value, canonical) and
                    _native_direct_path_valid(action, live, node,
                                              previous_frame, frame,
                                              source, converted)):
                return value, 'exact native-angle mapping (%s Euler)' % mode
        if previous_native is not None and previous_frame is not None:
            src_prev, prev_mode, prev_raw = _authored_rotation_values(
                action, live, node, previous_frame)
            if src_prev == source and prev_mode == mode:
                changes = [i for i in range(3)
                           if abs(float(raw[i])-float(prev_raw[i])) > 1.0e-8]
                if len(changes) == 1:
                    axis = changes[0]
                    candidate = dict(previous_native)
                    delta = math.degrees(float(raw[axis])-float(prev_raw[axis]))
                    candidate[_NATIVE_AXIS[axis]] = clean_angle_deg(
                        candidate[_NATIVE_AXIS[axis]] - delta)
                    # An endpoint match alone proves nothing for 10 turns:
                    # test the ACTUAL between-key rotation against the same
                    # analytic 1-axis mapping. This only READS intermediate
                    # values; never inserts an intermediate key.
                    if _rotation_matches_native(candidate, canonical):
                        prefix = _target_prefix(live)
                        checks = True
                        for part in (0.191, 0.397, 0.683, 0.821):
                            probe_frame = float(previous_frame) + (
                                float(frame) - float(previous_frame)) * part
                            try:
                                probe_mat = _evaluate_live_bw_matrix(
                                    live, node, action, probe_frame)
                                probe_can = _bw_values(probe_mat)['rotation']
                                probe_raw = _authored_rotation_values(
                                    action, live, node, probe_frame)[2]
                                probe_angle = math.degrees(
                                    float(probe_raw[axis])-float(prev_raw[axis]))
                                probe_candidate = dict(previous_native)
                                probe_candidate[_NATIVE_AXIS[axis]] = (
                                    probe_candidate[_NATIVE_AXIS[axis]] - probe_angle)
                                if not _rotation_matches_native(
                                        probe_candidate, probe_can, tol=1.0e-5):
                                    checks = False
                                    break
                            except Exception:
                                checks = False
                                break
                        if checks:
                            return candidate, 'exact single-axis winding (%s Euler)' % mode
    elif source == 'rotation_axis_angle':
        # Blender source axis uses (x,y,z), BW swaps Y/Z and flips the sign
        # (basis has negative determinant). Arbitrarily many turns survive.
        axis = Vector((float(raw[1]),float(raw[2]),float(raw[3])))
        if axis.length_squared > 1.0e-12:
            axis.normalize()
            abs_axis = [abs(float(axis[i])) for i in range(3)]
            dominant = max(range(3), key=lambda i: abs_axis[i])
            if abs_axis[dominant] >= 1.0 - 1.0e-6:
                mapped = {k: 0.0 for k in 'xyz'}
                mapped[_NATIVE_AXIS[dominant]] = clean_angle_deg(
                    -math.degrees(float(raw[0])) * float(axis[dominant]))
                def converted_axis(e):
                    value = {k: 0.0 for k in 'xyz'}
                    value[_NATIVE_AXIS[dominant]] = clean_angle_deg(
                        -math.degrees(float(e[0])) * float(axis[dominant]))
                    return value
                if (_rotation_matches_native(mapped, canonical) and
                        _native_direct_path_valid(action, live, node,
                                                  previous_frame, frame,
                                                  source, converted_axis)):
                    return mapped, 'exact native-aligned axis-angle'
            # If rotation has a nonzero static basis, use the same per-key
            # unwrapped angle difference, but only when a native axis and
            # all intermediate orientations verify the mapping.
            if previous_native is not None and previous_frame is not None and abs_axis[dominant] >= 1.0 - 1.0e-6:
                src_prev, _, old = _authored_rotation_values(
                    action, live, node, previous_frame)
                if src_prev == source:
                    old_axis = Vector((float(old[1]),float(old[2]),float(old[3])))
                    if old_axis.length_squared > 1.e-12:
                        old_axis.normalize()
                    if (old_axis - axis).length_squared < 1.e-8:
                        candidate = dict(previous_native)
                        candidate[_NATIVE_AXIS[dominant]] -= math.degrees(
                            float(raw[0])-float(old[0]))*float(axis[dominant])
                        if _rotation_matches_native(candidate, canonical):
                            checks = True
                            for frac in (0.191,0.397,0.683,0.821):
                                f = previous_frame + (frame-previous_frame)*frac
                                try:
                                    pm = _evaluate_live_bw_matrix(live,node,action,f)
                                    actual = _bw_values(pm)['rotation']
                                    r = _authored_rotation_values(action,live,node,f)[2]
                                    test = dict(previous_native)
                                    test[_NATIVE_AXIS[dominant]] -= math.degrees(
                                        float(r[0])-float(old[0]))*float(axis[dominant])
                                    if not _rotation_matches_native(test,actual,tol=1.e-5):
                                        checks=False
                                        break
                                except Exception:
                                    checks=False
                                    break
                            if checks:
                                return {k:clean_angle_deg(float(v)) for k,v in candidate.items()}, 'exact single-axis axis-angle'
    return None, None


def _action_basis_quaternion(action, live, node, frame):
    """Get Action rotation without decomposing away its signed quaternion.

    This preserves the q/-q choice and even/odd winding parity where the
    authored curves contain it. It cannot recover a lost 720-degree revolution.
    """
    source = _rotation_source(action, live)
    prefix = _target_prefix(live)
    if source is None or prefix is None:
        return None
    prefix = (prefix + '.') if prefix else ''
    target = live.get('bone') if live.get('kind') == 'BONE' else live.get('object')
    if target is None:
        return None
    base_quat = None
    if live.get('kind') != 'BONE':
        mat = bw_transform_to_bl_matrix(
            ((node.get('components') or {}).get('cgf::TransformComponent') or {}))
        _loc, base_quat, _scale = mat.decompose()
    if source == 'rotation_quaternion':
        defaults = ((base_quat.w, base_quat.x, base_quat.y, base_quat.z)
                    if base_quat is not None else (1.0, 0.0, 0.0, 0.0))
        if live.get('kind') == 'BONE' and getattr(target, 'parent', None) is not None:
            defaults = tuple(target.rotation_quaternion)
        q = Quaternion(_eval_vector(action, prefix + source, 4, frame, defaults))
    elif source == 'rotation_axis_angle':
        aa_defaults = (tuple(target.rotation_axis_angle)
                       if live.get('kind') == 'BONE' and getattr(target, 'parent', None) is not None
                       else (0.0, 0.0, 1.0, 0.0))
        aa = _eval_vector(action, prefix + source, 4, frame, aa_defaults)
        axis = Vector((aa[1], aa[2], aa[3]))
        if axis.length_squared <= 1.0e-20:
            return None
        axis.normalize()
        q = Quaternion(axis, aa[0])
    else:
        mode = getattr(target, 'rotation_mode', 'XYZ')
        if mode in {'QUATERNION', 'AXIS_ANGLE'}:
            mode = 'XYZ'
        if base_quat is not None:
            defaults = base_quat.to_euler(mode)
        else:
            defaults = (0.0, 0.0, 0.0)
        if live.get('kind') == 'BONE' and getattr(target, 'parent', None) is not None:
            defaults = tuple(target.rotation_euler)
        angles = _eval_vector(action, prefix + source, 3, frame, defaults)
        angles = _export_euler_values(action, live, angles)
        q = Euler(angles, mode).to_quaternion()
    # mathutils.Quaternion does NOT expose a .length attribute in Blender 4.3.
    # Use an explicit norm to avoid export-time AttributeError.
    norm_sq = sum(float(v) * float(v) for v in (q.w, q.x, q.y, q.z))
    if norm_sq <= 1.0e-20:
        return None
    q.normalize()
    return q


def _equivalent_bw_eulers(canonical, previous, max_turns=1):
    """XYZ-equivalent endpoint angles. Never shorten an authored winding.

    For each endpoint use the two true XYZ Euler branches. Then enumerate
    the usual nearby continuation and additional whole-turns on ONE axis;
    this avoids the 9**3 explosion and permits signed multi-turn hinges.
    """
    x, y, z = [float(canonical[k]) for k in ('x', 'y', 'z')]
    prior = [float(previous[k]) for k in ('x', 'y', 'z')]
    for base in ((x, y, z), (x + 180.0, 180.0 - y, z + 180.0)):
        center = [int(round((p - b) / 360.0)) for p, b in zip(prior, base)]
        variants = set()
        for a in (-1, 0, 1):
            for b in (-1, 0, 1):
                for c in (-1, 0, 1):
                    variants.add((center[0] + a, center[1] + b, center[2] + c))
        for axis in range(3):
            for d in range(-max_turns, max_turns + 1):
                extra = center[:]
                extra[axis] += d
                variants.add(tuple(extra))
        for v in variants:
            yield dict(zip(('x', 'y', 'z'),
                           (base[i] + 360.0 * v[i] for i in range(3))))


def _preserved_original_rotation(parameter, rel_time, canonical, previous=None):
    """Keep exact imported winding only when its orientation still matches.

    In an old .blend project imported from a prefab, Quaternion F-Curves can
    discard original Euler winding. The imported raw JSON is still present.
    Never re-use that raw angle after user changed the endpoint pose.
    """
    old = None
    for key in parameter.get('keys', []) or []:
        if abs(float(key.get('time', 0.0) or 0.0) - rel_time) <= 2.0e-4:
            old = key
            break
    if not old:
        return None
    raw = (old.get('value') or {}).get('__cvalue__')
    if not isinstance(raw, dict) or any(k not in raw for k in 'xyz'):
        return None
    try:
        old_q = Euler(tuple(math.radians(float(raw[k])) for k in 'xyz'), 'XYZ').to_quaternion()
        new_q = Euler(tuple(math.radians(float(canonical[k])) for k in 'xyz'), 'XYZ').to_quaternion()
        if abs(old_q.dot(new_q)) < 1.0 - 1.0e-5:
            return None
        original = {k: float(raw[k]) for k in 'xyz'}
        if previous is not None:
            # The old exporter used (x,y,z) -> (x+180,180-y,z+180)
            # interchangeably on consecutive keys, making a one-axis hinge
            # sweep rotate about all three axes between its endpoints.
            # Keep a stored branch ONLY when it is locally continuous;
            # NEVER blindly copy the bad legacy branch back out.
            raw_deltas = [abs(original[k] - previous[k]) for k in 'xyz']
            best_deltas = min(
                ([abs(e[k] - previous[k]) for k in 'xyz']
                 for e in _equivalent_bw_eulers(canonical, previous)),
                key=lambda ds: (sum(d > 90.0 for d in ds), sum(d*d for d in ds)))
            if (sum(d > 90.0 for d in raw_deltas) >= 2 and
                    sum(d > 90.0 for d in best_deltas) < sum(d > 90.0 for d in raw_deltas)):
                return None
        return original
    except Exception:
        return None


def _blender_rotation_probes(action, live, node, begin_frame, end_frame):
    """Read Blender's actual Euler path to choose the serialized winding.

    These evaluations do NOT create keys, change timing, or modify Blender.
    Non-rational probe fractions distinguish 360, 540, 720-degree routes.
    """
    probes = []
    # Respect Blender's actual keyed easing without inserting or baking keys.
    # For a single dominant authored Euler hinge, compare the BW candidate at
    # the normalized angular progress (not the linear clock fraction).
    # Otherwise fall back to the former time-fraction comparison.
    drive = None
    source = _rotation_source(action, live)
    if source in ('rotation_euler', 'rotation_axis_angle'):
        prefix = _target_prefix(live)
        path = (prefix + '.' if prefix else '') + source
        motions = []
        indices = range(3) if source == 'rotation_euler' else (0,)
        for axis in indices:
            fc = _curve(action, path, axis)
            if fc is not None:
                delta = float(fc.evaluate(end_frame)) - float(fc.evaluate(begin_frame))
                motions.append((abs(delta), fc, delta))
        motions.sort(key=lambda row: row[0], reverse=True)
        if (motions and motions[0][0] > 1.0e-6 and
                (len(motions) == 1 or motions[1][0] < 1.0e-4)):
            drive = (motions[0][1], motions[0][2],
                     float(motions[0][1].evaluate(begin_frame)))
    for fraction in (0.19, 0.37, 0.61, 0.83):
        try:
            frame = begin_frame + (end_frame - begin_frame) * fraction
            mat = _evaluate_live_bw_matrix(live, node, action, frame)
            if mat is not None:
                amount = fraction
                if drive is not None:
                    fc, delta, begin_value = drive
                    amount = (float(fc.evaluate(frame)) - begin_value) / delta
                probes.append((amount, mat.decompose()[1]))
        except Exception:
            pass
    return probes


def _signed_rotation_euler(canonical, previous, prev_basis, basis, path_probes=None,
                           max_turns=1):
    """Choose one Euler representation of each AUTHORED key (never add keys).

    First match Blender's evaluated intermediate orientations where the Action
    still carries that path. Then use signed Action quaternion parity and the
    preference for keeping unanimated axes fixed. A single endpoint rotation
    can have infinitely many equivalent Euler windings; it cannot reveal a
    completely lost turn count on its own.
    """
    if previous is None:
        return canonical, 'initial'
    desired = None
    if prev_basis is not None and basis is not None:
        rel = prev_basis.conjugated() @ basis
        # Reflection across Blender<->BW basis: axial quaternion conversion.
        desired = Quaternion((rel.w, -rel.x, -rel.z, -rel.y))
        desired.normalize()
    old_angles = tuple(math.radians(float(previous[k])) for k in 'xyz')
    old_rot = Euler(old_angles, 'XYZ').to_quaternion()
    probes = path_probes or []
    best = None
    for candidate in _equivalent_bw_eulers(canonical, previous, max_turns=max_turns):
        new_angles = tuple(math.radians(float(candidate[k])) for k in 'xyz')
        new_rot = Euler(new_angles, 'XYZ').to_quaternion()
        rel = old_rot.conjugated() @ new_rot
        signed_dot = rel.dot(desired) if desired is not None else 0.0
        probe_error = 0.0
        for fraction, actual in probes:
            interp = Euler(tuple(math.radians(
                float(previous[k]) + fraction * (float(candidate[k]) - float(previous[k])))
                for k in 'xyz'), 'XYZ').to_quaternion()
            # Rotation equality ignores q/-q; every candidate reaches the
            # same endpoint but not the same in-between orientation.
            probe_error += 1.0 - abs(interp.dot(actual))
        delta = [candidate[k]-previous[k] for k in 'xyz']
        # Fewer simultaneously animated Euler axes -> avoids Euler-branch
        # flips that were observed in the original Proto prefab.
        nactive = sum(abs(d) > 1.0 for d in delta)
        off_axis = sum(sorted((abs(d) for d in delta))[:2])
        displacement = sum(d*d for d in delta)
        parity_error = (1.0 - signed_dot) if desired is not None else 0.0
        if probes:
            # Euler/axis-angle FCurves are authoritative about multi-turn route.
            # Parity and minimum angle are only tie breakers, never primary.
            rank = (round(probe_error, 12), nactive, off_axis, parity_error, displacement)
        else:
            rank = (parity_error, nactive, off_axis, displacement)
        if best is None or rank < best[0]:
            best = (rank, candidate)
    if best is None:
        return canonical, 'unresolved'
    # Do NOT normalize to [-180, 180] or the intentional winding disappears.
    result = {k: clean_angle_deg(best[1][k]) for k in 'xyz'}
    return result, 'winding-selected'



# Optional signed Euler winding instructions saved directly on a Blender Action.
# They do NOT change Action F-Curves, keyframe counts, or imported .blend files.
# Format (JSON string, per named bone/GO and existing key time):
# {"FLHL_BlendBone": {"2.5": {"z": -1}, "3.375": {"z": -1}}}
# -1 means canonical angle minus 360 degrees, +1 means plus 360 degrees.
_ACTION_WINDING_PROPERTY = 'wot_prefab_rotation_winding'


def _signed_winding_override(action, live, rel_time, value):
    """Honor explicit winding only at a user-authored rotation key.

    Quaternion key poses cannot distinguish +165 from -195 without extra
    metadata. The user can supply a winding *choice* for those two existing
    keys, not insert intermediate keys or modify the animation itself.
    """
    if action is None:
        return value, None
    try:
        raw = action.get(_ACTION_WINDING_PROPERTY)
        if not raw:
            return value, None
        table = json.loads(raw) if isinstance(raw, str) else None
        if not isinstance(table, dict):
            return value, 'invalid JSON winding metadata'
        target = live.get('bone') if live.get('kind') == 'BONE' else live.get('object')
        if target is None:
            return value, None
        per_target = table.get(str(target.name), {})
        if not isinstance(per_target, dict):
            return value, None
        requested = None
        for t, turns in per_target.items():
            try:
                if abs(float(t) - float(rel_time)) <= 0.0002:
                    requested = turns
                    break
            except (ValueError, TypeError):
                continue
        if requested is None:
            return value, None
        if not isinstance(requested, dict):
            return value, 'invalid per-key winding'
        result = dict(value)
        details = []
        for axis in ('x', 'y', 'z'):
            if axis not in requested:
                continue
            turns = requested[axis]
            if type(turns) is not int or not -8 <= turns <= 8:
                return value, 'winding for %s must be integer from -8 to 8' % axis
            # Choose the explicit 360-degree branch relative to [-180,180).
            # No Euler basis/rotation-axis values are otherwise modified.
            v = ((float(result[axis]) + 180.0) % 360.0) - 180.0
            result[axis] = clean_angle_deg(v + 360.0 * turns)
            details.append('%s=%d' % (axis, turns))
        return result, 'explicit signed winding (' + ','.join(details) + ')'
    except Exception as exc:
        return value, 'invalid rotation winding property: %s' % exc


def _native_special_rotation_hinge(canonical, previous, previous_basis, current_basis):
    """Choose the native SpecialRotation numeric winding for a quaternion hinge.

    In the verified Proto case Blender->BW matrices give the correct endpoint,
    but WoT plays equivalent +165 and -195 degree Vector3 rotation keys along
    opposite arcs. Therefore Blender-style Euler interpolation probes must not
    decide this native *numeric* winding. Use the signed local quaternion-axis
    delta, reflected into BW axes, ONLY for a clearly single-axis movement.

    Keep endpoint orientation, non-moving axes and existing frame/key count.
    Unknown / non-hinge motion falls back to the existing general chooser.
    """
    if previous is None or previous_basis is None or current_basis is None:
        return None
    local = previous_basis.conjugated() @ current_basis
    local.normalize()
    # Reflection (det=-1) reverses axial rotation direction; BW axis Y/Z swap.
    native = Quaternion((local.w, -local.x, -local.z, -local.y))
    native.normalize()
    vec = [float(native.x), float(native.y), float(native.z)]
    if native.w < 0.0:
        vec = [-v for v in vec]
    magnitude = math.sqrt(sum(v*v for v in vec))
    if magnitude < 1.0e-6:
        # Identical authored orientations: continue the existing Euler branch.
        candidates = list(_equivalent_bw_eulers(canonical, previous, max_turns=0))
        return min(candidates, key=lambda c: sum((c[k]-previous[k])**2
                                                  for k in ('x','y','z'))) if candidates else None
    dominant = max(range(3), key=lambda a: abs(vec[a]))
    if abs(vec[dominant]) / magnitude < 0.98:
        return None
    keys=('x','y','z'); axis=keys[dominant]
    signed_direction = 1.0 if vec[dominant] > 0.0 else -1.0
    shortest_degrees = math.degrees(2.0*math.atan2(magnitude, abs(float(native.w))))
    best=None
    for candidate in _equivalent_bw_eulers(canonical, previous, max_turns=1):
        delta={k: candidate[k]-previous[k] for k in keys}
        active = abs(delta[axis]) > 1.0e-3
        mismatch = (not active) or (delta[axis]*signed_direction <= 0.0)
        others = sum(delta[k]**2 for k in keys if k!=axis)
        rank=(mismatch, others, abs(abs(delta[axis])-shortest_degrees),
              sum(d*d for d in delta.values()))
        if best is None or rank < best[0]:
            best=(rank,candidate)
    return ({k: clean_angle_deg(float(best[1][k])) for k in keys}
            if best is not None else None)



def _child_quaternion_gimbal_continuity(rotation_key_frames, action, live, report, label):
    """Re-express *existing* gimbal-locked child keys in a continuous branch.

    A BW XYZ rotation (0,+90,0) is IDENTICAL in pose to (-90,+90,-90).
    If the next key is (-90,31,-90), the former representation makes the
    native Euler interpolation rotate all three channels, whereas the latter
    changes only Y. Both have the same key orientations; only the *numeric
    interpolation path* differs.

    This is a post-process of the original quaternion Action's native keys:
    - no extra keyframes, key-time edits or Blender Action modifications;
    - no edits to authored Euler/axis-angle winding or non-child animations;
    - adopt a new representation ONLY when quaternion endpoint orientations
      match and sampled native XYZ interpolation is significantly improved.
    """
    if (_rotation_source(action, live) != 'rotation_quaternion' or
            live.get('kind') != 'BONE' or
            getattr(live.get('bone'), 'parent', None) is None or
            len(rotation_key_frames) < 2):
        return

    names = ('x', 'y', 'z')
    values = []
    for _frame, key in rotation_key_frames:
        val = (key.get('value') or {}).get('__cvalue__')
        if not isinstance(val, dict) or any(k not in val for k in names):
            return
        values.append({k: float(val[k]) for k in names})

    def make_q(v):
        return Euler(tuple(math.radians(v[k]) for k in names), 'XYZ').to_quaternion()

    def score(current):
        error = 0.0
        for a, b in zip(current, current[1:]):
            qa, qb = make_q(a), make_q(b)
            for t in (0.25, 0.5, 0.75):
                # What a smooth single-axis quaternion motion would do.
                expect = qa.slerp(qb, t)
                # What native interpolated XYZ Euler values would do.
                interp = {k: a[k] + (b[k] - a[k]) * t for k in names}
                actual = make_q(interp)
                dot = min(1.0, abs(float(expect.dot(actual))))
                error += math.degrees(2.0 * math.acos(dot))
        return error

    # A consecutive set of gimbal-locked keys is one independent group. Find
    # its closest NON-GIMBAL neighbor, then align the X/Z values with it.
    # At +90 Y, X and Z may both shift by the same amount without changing
    # pose; at -90 Y, the shifts must have opposite signs.
    groups = []
    i = 0
    while i < len(values):
        y = values[i]['y']
        if abs(math.cos(math.radians(y))) > 2.0e-5:
            i += 1
            continue
        sign = 1.0 if math.sin(math.radians(y)) >= 0.0 else -1.0
        j = i + 1
        while (j < len(values) and
               abs(math.cos(math.radians(values[j]['y']))) <= 2.0e-5 and
               math.sin(math.radians(values[j]['y'])) * sign > 0.0):
            j += 1
        groups.append((i, j, sign))
        i = j

    if not groups:
        return

    def normalized_shift(angle):
        return (float(angle) + 180.0) % 360.0 - 180.0

    original_error = score(values)
    total_changes = 0
    for lo, hi, sign in groups:
        # The nearest non-singular key on either side gives us the desired
        # numeric X/Z branch. Do not move any non-singular key.
        refs = [idx for idx in range(len(values))
                if idx < lo or idx >= hi
                if abs(math.cos(math.radians(values[idx]['y']))) > 2.0e-5]
        if not refs:
            continue
        refs.sort(key=lambda idx: min(abs(idx - lo), abs(idx - (hi - 1))))
        candidate_shifts = [0.0]
        base = values[lo]
        for idx in refs[:2]:
            target = values[idx]
            candidate_shifts.extend([
                normalized_shift(target['x'] - base['x']),
                normalized_shift((target['z'] - base['z']) * sign),
            ])
        best = (score(values), 0.0, values)
        for theta in candidate_shifts:
            if abs(theta) <= 1.0e-5:
                continue
            trial = [dict(v) for v in values]
            valid = True
            for idx in range(lo, hi):
                ref = values[idx]
                trial[idx]['x'] = ref['x'] + theta
                trial[idx]['z'] = ref['z'] + sign * theta
                if not _rotation_matches_native(trial[idx], ref, tol=1.0e-6):
                    valid = False
                    break
            if not valid:
                continue
            new_error = score(trial)
            if new_error < best[0] - 1.0e-5:
                best = (new_error, theta, trial)
        if abs(best[1]) <= 1.0e-5:
            continue
        before = score(values)
        values = best[2]
        after = best[0]
        total_changes += (hi - lo)
        report.append('ANIM CHILD GIMBAL BRANCH %s: keys %d..%d; '
                      'equivalent Euler X/Z shift %.3f deg; '
                      'native interpolation error %.4f -> %.4f deg' %
                      (label, lo, hi - 1, best[1], before, after))

    if total_changes:
        for idx, (_frame, key) in enumerate(rotation_key_frames):
            # Mutate only original key values. Time, tangents, type and count
            # remain exactly as authored by the existing export pipeline.
            for k in names:
                key['value']['__cvalue__'][k] = clean_angle_deg(values[idx][k])
        report.append('ANIM CHILD GIMBAL BRANCH %s: %d existing keys '
                      'rewritten with identical endpoint orientations '
                      '(original path error %.4f deg)' %
                      (label, total_changes, original_error))



def _child_native_start_locked_hinge(rotation_key_frames, before_branch, action, live,
                                     report, label):
    """Experimental WoT-native hinge branch anchored at the original start pose.

    In the real-game Proto test, Blender-XYZ-equivalent gimbal keys produce
    DIFFERENT WoT starting poses. Therefore the quaternion-equivalent rewrite
    in _child_quaternion_gimbal_continuity cannot be assumed runtime-equivalent.

    Only when its result is a PURE Y numeric hinge (constant native X and Z),
    retain the original known-good native X and Z baseline at EVERY existing
    key. Keep the solved numeric Y sweep, times and key count. Never apply
    this to authored Euler/Axis-Angle winding, non-child bones, or multi-axis
    quaternion motions. The WoT engine's actual endpoint is intentionally
    left for game testing; we must NOT claim this is equal to Blender XYZ
    quaternions, because the preceding in-game experiment disproved that.
    """
    if (_rotation_source(action, live) != 'rotation_quaternion' or
            live.get('kind') != 'BONE' or
            getattr(live.get('bone'), 'parent', None) is None or
            len(rotation_key_frames) < 2 or
            len(rotation_key_frames) != len(before_branch)):
        return False
    try:
        start = before_branch[0]
        after = [key['value']['__cvalue__'] for _f, key in rotation_key_frames]
        if abs(math.cos(math.radians(float(start['y'])))) > 2.0e-5:
            return False
        if (abs(float(start['x']) - float(after[0]['x'])) < 1.0e-3 and
                abs(float(start['z']) - float(after[0]['z'])) < 1.0e-3):
            return False
        if abs(float(start['y']) - float(after[0]['y'])) > 1.0e-3:
            return False
        if any(abs(float(v['x']) - float(after[0]['x'])) > 1.0e-3 or
               abs(float(v['z']) - float(after[0]['z'])) > 1.0e-3
               for v in after):
            return False
        if all(abs(float(v['y']) - float(after[0]['y'])) < 1.0e-3
               for v in after):
            return False
        for native in after:
            native['x'] = clean_angle_deg(float(start['x']))
            native['z'] = clean_angle_deg(float(start['z']))
        report.append('ANIM CHILD NATIVE START LOCK %s: retained original first '
                      'native X/Z (%.3f, %.3f) and pure Y sweep; '
                      'no extra keys; WOT RUNTIME VERIFICATION REQUIRED' % (
                          label, float(start['x']), float(start['z'])))
        return True
    except (KeyError, TypeError, ValueError, OverflowError):
        return False



def _child_native_engine_euler_quat(value):
    """CGF native YPR-like Euler composition, NOT Blender's XYZ branch.

    The old exporter used Euler(...,'XYZ') for BW::Vector3 keys.  The
    WoT garage test shows that this gives the wrong node orientation at
    the Y=90 native rest pose; for the tested CGF node the order behaves
    as intrinsic XYZ, equivalent to Blender's reverse-order ZYX Euler.
    This is an engine-order hypothesis pending full WoT runtime tests.
    """
    return Euler(tuple(math.radians(float(value[k])) for k in 'xyz'),
                 'ZYX').to_quaternion()


def _child_native_engine_rotation_keys(keys, action, live, node, report, label):
    """Export a *model-local* single-axis rotation on ANY descendant bone.

    The Scene Root's immediate children retain the existing (verified) export.
    A real descendant has a non-root parent in the MODEL armature, regardless
    of CGF prefab GameObject hierarchy. Bone name, rest angle, and chain depth
    never enter the axis selection.

    Unlike the former ZYX Euler hypothesis, the calculation uses the relative
    Blender Action quaternion directly, reflected through the BW basis. Its
    signed native hinge axis is x/y/z of the resulting LOCAL quaternion.
    Retain the first native rotation vector *exactly*, then modify the single
    appropriate angle component. Other axes and all key times remain intact.

    Multi-axis compound rotation is NOT inferred from a single hinge test.
    Such rotations fall back unchanged, with an explicit warning. This is a
    limitation until CGF SpecialRotation's composition is independently proven.
    """
    pb = live.get('bone') if live.get('kind') == 'BONE' else None
    parent = getattr(pb, 'parent', None) if pb is not None else None
    # The parent can be an arbitrary model node; only the model Scene Root's
    # direct children use the old, already-working first-level transform path.
    if parent is None or getattr(parent, 'parent', None) is None or len(keys) < 2:
        return False
    source = _rotation_source(action, live)
    if source not in ('rotation_quaternion', 'rotation_euler', 'rotation_axis_angle'):
        return False
    native_start = dict(keys[0][1]['value']['__cvalue__'])
    anchor = live.get('_wot_model_child_anchor')
    if anchor is not None and anchor.get('native_rotation') is not None:
        native_start = dict(anchor['native_rotation'])
    first_frame = float(keys[0][0])
    first = _action_basis_quaternion(action, live, node, first_frame)
    if first is None:
        return False

    # Absolute Action bone-local quaternion difference. Parent pose/world
    # transforms must NOT be multiplied into this delta: the WoT model's
    # skeletal hierarchy already handles that, at arbitrary nesting depth.
    rotated = []
    nonzero_axis = None
    for frame, _key in keys:
        frame = float(frame)
        qnow = _action_basis_quaternion(action, live, node, frame)
        if qnow is None:
            return False
        delta = first.conjugated() @ qnow
        delta.normalize()
        # The BW <-> Blender basis swaps Y and Z and reverses handedness.
        # For an axial quaternion this is (w, -x, -z, -y).
        qbw = Quaternion((delta.w, -delta.x, -delta.z, -delta.y))
        qbw.normalize()
        if qbw.w < 0.0:
            qbw.negate()
        xyz = (float(qbw.x), float(qbw.y), float(qbw.z))
        amount = math.sqrt(sum(v * v for v in xyz))
        if amount < 1.0e-8:
            rotated.append((frame, None, 0.0))
            continue
        axis_idx = max(range(3), key=lambda i: abs(xyz[i]))
        if abs(xyz[axis_idx]) / amount < 0.9995:
            report.append('ANIM CHILD LOCAL AXIS UNSUPPORTED %s frame %.3f: '
                          'compound local rotation (not a single hinge); '
                          'no axis guessed' % (label, frame))
            return False
        axis = 'xyz'[axis_idx]
        if nonzero_axis is not None and axis != nonzero_axis:
            report.append('ANIM CHILD LOCAL AXIS UNSUPPORTED %s frame %.3f: '
                          'authored hinge axis changes (%s -> %s)' %
                          (label, frame, nonzero_axis, axis))
            return False
        nonzero_axis = axis
        radians_signed = 2.0 * math.atan2(xyz[axis_idx], float(qbw.w))
        rotated.append((frame, axis, math.degrees(radians_signed)))

    if nonzero_axis is None:
        # A Quaternion cannot express 360N turns without intermediate keys;
        # an Euler/axis-angle curve *can*. Handle the latter below.
        if source == 'rotation_quaternion':
            return False

    # Preserve explicit signed FULL turns authored as Euler/axis-angle values.
    # The signed input angle is a bone-LOCAL rotation; C's handedness reversal
    # changes its sign, and it maps x->x, y->z, z->y. Verify the resulting
    # native hinge matches the quaternion-derived direction where possible.
    authored = None
    if source in ('rotation_euler', 'rotation_axis_angle'):
        prefix = _target_prefix(live)
        data_path = ((prefix + '.') if prefix else '') + source
        fc_by_axis = [fc for fc in action.fcurves if fc.data_path == data_path]
        active = []
        for fc in fc_by_axis:
            idx = int(fc.array_index)
            if any(abs(float(fc.evaluate(float(f))) - float(fc.evaluate(first_frame))) > 1.0e-7
                   for f, _k in keys[1:]):
                active.append(idx)
        if source == 'rotation_euler' and len(active) == 1:
            src_index = active[0]
            native_index = (0, 2, 1)[src_index]
            # Full 360N turns are invisible in a quaternion, so infer the
            # native axis from the explicit LOCAL Euler F-Curve instead.
            if nonzero_axis is None or 'xyz'[native_index] == nonzero_axis:
                authored = (data_path, src_index, 'xyz'[native_index])
        elif source == 'rotation_axis_angle':
            # Axis-angle: the changing angle is channel 0. Its physical axis
            # must still be independently identified from the quaternion.
            if nonzero_axis is not None and 0 in active:
                authored = (data_path, 0, nonzero_axis)

    result = []
    for frame, axis, shortest_deg in rotated:
        value = dict(native_start)
        chosen_axis = axis or nonzero_axis or (authored[2] if authored else None)
        delta_deg = shortest_deg
        if authored is not None and chosen_axis == authored[2]:
            raw = _curve(action, authored[0], authored[1])
            if raw is not None:
                raw_deg = math.degrees(float(raw.evaluate(frame)) -
                                       float(raw.evaluate(first_frame)))
                if source == 'rotation_euler':
                    # Reflection flips rotation handedness for every axis.
                    delta_deg = -raw_deg
                elif source == 'rotation_axis_angle':
                    # Determine sign from a nonzero quaternion sample rather
                    # than guessing the local axis-angle direction.
                    nonzero = next((item for item in rotated
                                    if item[1] == nonzero_axis and
                                    abs(item[2]) > 1.0e-5), None)
                    if nonzero is not None:
                        raw_first = math.degrees(float(raw.evaluate(nonzero[0])) -
                                                 float(raw.evaluate(first_frame)))
                        if abs(raw_first) > 1.0e-5:
                            delta_deg = raw_deg * (1.0 if raw_first * nonzero[2] > 0.0 else -1.0)
        if chosen_axis is not None:
            value[chosen_axis] = clean_angle_deg(float(value[chosen_axis]) + float(delta_deg))
        result.append(value)

    # All-or-nothing: do not mutate a key until the entire curve passed.
    for (_frame, key), value in zip(keys, result):
        key['value']['__cvalue__'].update(value)
    report.append('ANIM CHILD MODEL LOCAL %s: native hinge %s, %d original '
                  'key(s), chain depth independent; no parent motion baked' %
                  (label, nonzero_axis or (authored[2] if authored else 'static'), len(keys)))
    return True

def _stabilize_rotation_winding(action, live, node, frame, previous_frame,
                                previous_native, candidate, canonical):
    """Drop accidental Euler full turns introduced by branch selection.

    The original Action is authoritative.  For an authored Euler or axis-angle
    interval with less than 180 degrees of motion, selecting a native branch
    which rotates >180 degrees around any native axis can only create a motion
    that Blender did NOT author.  With Quaternion Actions the endpoint cannot
    identify whole turns; prefer the shortest branch unless a preceding exact
    source-angle transfer already supplied a valid unwrapped rotation.

    Work only with ALTERNATE EULER REPRESENTATIONS of the exact same pose.
    Never add samples, keys or modify the Action.  This is not a guarantee
    that two different Euler interpolation models have identical between-key
    paths, but it prevents the demonstrable +360/+720 artifact.
    """
    if previous_native is None or previous_frame is None:
        return candidate, None
    try:
        src = _rotation_source(action, live)
    except Exception:
        return candidate, None
    limit = 180.0
    if src in ('rotation_euler', 'rotation_axis_angle'):
        old_src, old_mode, old_vals = _authored_rotation_values(
            action, live, node, previous_frame)
        now_src, now_mode, now_vals = _authored_rotation_values(
            action, live, node, frame)
        if old_src != now_src or old_mode != now_mode or not old_vals or not now_vals:
            return candidate, None
        indices = (0,) if src == 'rotation_axis_angle' else (0, 1, 2)
        raw_sweep = max(abs(math.degrees(float(now_vals[i])-float(old_vals[i])))
                        for i in indices)
        # An explicitly keyed long rotation must NOT be shortened.  Only
        # constrain values when the Action gives no evidence for a full turn.
        if raw_sweep > 180.01:
            return candidate, None
    elif src != 'rotation_quaternion':
        return candidate, None

    def dist(v):
        return [abs(float(v[k])-float(previous_native[k])) for k in 'xyz']
    old_delta = dist(candidate)
    if max(old_delta) <= limit + 0.001:
        return candidate, None

    # The alternate Euler branch plus nearby +/-360 representations describes
    # the same EXACT endpoint transform.  Only the path between keys changes.
    # Prefer the most local candidate when there is no authored >180 motion.
    options = []
    for value in _equivalent_bw_eulers(canonical, previous_native, max_turns=0):
        ds = dist(value)
        if max(ds) <= limit + 0.01 and _rotation_matches_native(value, canonical):
            options.append((sum(d*d for d in ds), max(ds), tuple(ds), value))
    if not options:
        # Do not silently invent/erase motion if no safe equivalent exists.
        return candidate, 'WARNING: non-local native rotation branch has no safe equivalent'
    best = min(options, key=lambda item: item[:3])[3]
    fixed = {k: clean_angle_deg(float(best[k])) for k in 'xyz'}
    if max(abs(float(fixed[k])-float(candidate[k])) for k in 'xyz') <= 1.0e-6:
        return candidate, None
    return fixed, ('removed implicit native full turn; '
                   'no >180 degree turn exists in active Blender Action keys')


def _rotation_parameter_from_action(track, action, live, fps, report, label):
    """Create a missing native rotation parameter only for authored rotation keys.

    Existing prefabs and already-authored rotation parameter definitions remain
    untouched.  In particular do not add keys to position-only actions.
    """
    if _rotation_source(action, live) is None:
        return None
    frames = _rotation_track_frames(action, live, track, fps)
    if len(frames) < 2:
        return None
    # The importer's Location-only tracks also carry constant *display*
    # quaternion curves. Never turn that implicit static pose into an
    # invented native rotation animation. A real authored rotation must
    # change at least one Euler/axis-angle/quaternion channel.
    source = _rotation_source(action, live)
    prefix = _target_prefix(live)
    path = (prefix + '.' if prefix else '') + source
    driven = [fc for fc in action.fcurves if fc.data_path == path]
    if not any(abs(float(fc.evaluate(frame)) - float(fc.evaluate(frames[0])))
               > 1.0e-6 for fc in driven for frame in frames[1:]):
        return None
    params = track.setdefault('parameters', [])
    for par in params:
        if (par.get('component') == 'cgf::TransformComponent' and
                _path_parts(par) == ['rotation']):
            return par
    par = {
        'component': 'cgf::TransformComponent',
        'property': [{'__ctype__': 'std::string', '__cvalue__': 'rotation'}],
        'keys': [],
    }
    params.append(par)
    report.append('ANIM AUTO ROTATION %s: missing Sequence rotation parameter '
                  'created from %d existing Blender rotation keys' % (label, len(frames)))
    return par


def sync_transform_actions(root, data, scene, report=None):
    """Write live Blender transform F-Curves back to Sequence parameters."""
    report = report if report is not None else []
    fps = _fps(scene)
    if fps <= 1.0e-8:
        return 0
    idx = index_game_objects(data['objects'])
    changed = 0

    for owner, seq in sequence_owners(data['objects']):
        seq_uid = owner.get('uuid') or ''
        for li, layer in enumerate(seq.get('layers', []) or []):
            lname = layer_name(layer, li)
            target_rotation_seen = {}
            for ti, track in enumerate(layer.get('tracks', []) or []):
                uid = track.get('object') or ''
                if any(_path_parts(p) == ['rotation'] for p in
                       track.get('parameters', []) or []):
                    if uid in target_rotation_seen:
                        report.append('ANIM ROTATION WARNING %s: duplicate rotation '
                                      'target %s in tracks %d and %d; '
                                      'WoT may evaluate competing keys' % (
                            lname, uid, target_rotation_seen[uid], ti))
                    else:
                        target_rotation_seen[uid] = ti
                node = idx.get(uid)
                if node is None:
                    continue
                live = resolve_animation(root, seq_uid, lname, uid)
                action = live.get('action') if live else None
                if live is None or action is None:
                    report.append('ANIM EXPORT SKIP %s/%s track %d: no live Action' % (lname, node.get('name', uid), ti))
                    continue
                if live.get('kind') == 'BONE' and live.get('bone') is not None:
                    pb = live['bone']
                    parent_bone = getattr(pb, 'parent', None)
                    if parent_bone is not None:
                        report.append('ANIM BONE LOCAL %s/%s: parent bone %s; '
                                      'export uses parent-local rest @ Action basis' % (
                            lname, getattr(pb, 'name', '<bone>'), parent_bone.name))
                        active_source = _rotation_source(action, live)
                        if active_source:
                            source_path = _target_prefix(live) + '.' + active_source
                            count = 4 if active_source != 'rotation_euler' else 3
                            missing = [str(i) for i in range(count)
                                       if _curve(action, source_path, i) is None]
                            if missing:
                                report.append(
                                    'ANIM CHILD UNKEYED %s/%s: %s missing component(s) [%s]; '
                                    'using PoseBone static values, not zero/identity' % (
                                        lname, getattr(pb, 'name', '<bone>'),
                                        active_source, ','.join(missing)))
                _rotation_parameter_from_action(
                    track, action, live, fps, report,
                    '%s/%s track %d' % (lname, node.get('name', uid), ti))
                transform_params = [
                    p for p in (track.get('parameters', []) or [])
                    if p.get('component') == 'cgf::TransformComponent'
                ]
                if not transform_params:
                    continue
                frames = _track_frames(action, live, track, fps)
                if not frames:
                    report.append('ANIM EXPORT KEEP %s/%s track %d: no Blender keys in track window' % (lname, node.get('name', uid), ti))
                    continue
                start = float(track.get('startTime', 0.0) or 0.0)
                # The source Sequence already knows the model-child native
                # local rest pose. Read it *before* replacing its keys.
                # Anchor against the first authored ROTATION key, not a
                # preceding location/scale-only key. Otherwise model-child
                # quaternions lose their native starting-pose reference.
                native_rotation_frames = _rotation_track_frames(action, live, track, fps)
                child_anchor = _child_native_reference(
                    track, action, live, node,
                    native_rotation_frames if native_rotation_frames else frames, fps)
                if child_anchor is not None:
                    live['_wot_model_child_anchor'] = child_anchor
                    report.append('ANIM CHILD LOCAL %s/%s: native first key retained; '
                                  'subsequent child-only Action delta (model parent handled by WoT)' % (
                                      lname, node.get('name', uid)))
                elif live.get('kind') == 'BONE' and live.get('bone') is not None and live['bone'].parent is not None:
                    report.append('ANIM CHILD LOCAL WARNING %s/%s: source native first '
                                  'rotation key missing; using rest-local Action export' % (
                                      lname, node.get('name', uid)))
                try:
                    matrices = []
                    for frame in frames:
                        mat = _evaluate_live_bw_matrix(live, node, action, frame)
                        if mat is not None:
                            matrices.append((frame, _bw_values(mat)))
                    if not matrices:
                        continue

                    # Preserve existing position/scale export. For rotation use
                    # ONLY the user's rotation Action keys (no union with position
                    # keys, no between-key samples, no new generated keyframes).
                    rotation_frames = _rotation_track_frames(action, live, track, fps)
                    matrix_map = {frame: vals for frame, vals in matrices}
                    for par in transform_params:
                        parts = _path_parts(par)
                        new_keys = []
                        if parts == ['rotation']:
                            prev_euler = None
                            prev_basis = None
                            prev_frame = None
                            source = _rotation_source(action, live)
                            rotation_key_frames = []
                            direct_count = 0
                            for frame in rotation_frames:
                                vals = matrix_map.get(frame)
                                if vals is None:
                                    continue
                                basis = _action_basis_quaternion(action, live, node, frame)
                                abs_t = (float(frame) - float(FRAME_ORIGIN)) / fps
                                rel_t = clean_time_seconds(max(0.0, abs_t - start))
                                # First transfer native-compatible Blender
                                # Euler/Axis-Angle ANGLES directly, including
                                # 360*N turns. Quaternion/matrix decomposition
                                # cannot recover the winding count.
                                child_value, child_verdict = _child_native_axis_angle(
                                    action, live, node, frame)
                                authored_value, authored_verdict = _native_unwrapped_rotation(
                                    action, live, node, frame, vals['rotation'],
                                    previous_frame=prev_frame, previous_native=prev_euler)
                                # Do not restore an old +165 Euler key solely
                                # because its endpoint matches -195: on WoT native
                                # SpecialRotation these can animate oppositely.
                                native_hinge = (
                                    _native_special_rotation_hinge(
                                        vals['rotation'], prev_euler, prev_basis, basis)
                                    if source == 'rotation_quaternion' else None)
                                if child_value is not None:
                                    # Prefer the verified native single-axis
                                    # trajectory to gimbal-singular Euler
                                    # decompositions or equivalent endpoints.
                                    value, verdict = child_value, child_verdict
                                elif authored_value is not None:
                                    value, verdict = authored_value, authored_verdict
                                elif native_hinge is not None:
                                    value, verdict = native_hinge, 'native-hinge-signed-winding'
                                else:
                                    probes = (_blender_rotation_probes(action, live, node,
                                              prev_frame, frame)
                                              if prev_frame is not None else [])
                                    turns = 1
                                    if source in ('rotation_euler', 'rotation_axis_angle') and prev_frame is not None:
                                        path = _target_prefix(live)
                                        path = (path + '.') if path else ''
                                        channel = path + source
                                        size = 3 if source == 'rotation_euler' else 1
                                        swing = 0.0
                                        for axis in range(size):
                                            fc = _curve(action, channel, axis)
                                            if fc is not None:
                                                swing = max(swing, abs(float(fc.evaluate(frame)) -
                                                                       float(fc.evaluate(prev_frame))))
                                        turns = max(1, min(12, int(math.ceil(swing / (2.0 * math.pi))) + 2))
                                    value, verdict = _signed_rotation_euler(
                                        vals['rotation'], prev_euler, prev_basis, basis, probes,
                                        max_turns=turns)
                                # Do not apply any winding limiter to an exact
                                # native-angle conversion: it may deliberately
                                # contain +3600 degrees with only two authored keys.
                                # For the heuristic fallback, reject the imaginary
                                # 360-degree turns that appeared in new bone Actions.
                                if authored_value is None and child_value is None:
                                    value, winding_info = _stabilize_rotation_winding(
                                        action, live, node, frame, prev_frame,
                                        prev_euler, value, vals['rotation'])
                                    if winding_info:
                                        report.append('ANIM ROTATION WINDING %s/%s frame %.3f: %s' % (
                                            lname, node.get('name', uid), float(frame), winding_info))
                                if authored_value is not None or child_value is not None:
                                    direct_count += 1
                                if live.get('_wot_model_child_anchor') is not None:
                                    if child_value is not None:
                                        report.append('ANIM CHILD HINGE %s/%s frame %.3f: %s' % (
                                            lname, node.get('name', uid), frame, child_verdict))
                                    else:
                                        report.append('ANIM CHILD HINGE FALLBACK %s/%s frame %.3f: %s' % (
                                            lname, node.get('name', uid), frame, child_verdict))
                                # Explicit winding metadata belongs ONLY to legacy
                                # quaternion Actions. Blender-authored Euler and
                                # axis-angle F-Curves already carry the real signed
                                # turns; the old helper must not override them.
                                # Old experimental per-key quaternion direction
                                # metadata cannot override the actual authored path.
                                override_info = None
                                if override_info:
                                    report.append('ANIM ROTATION WINDING %s/%s time %.6f: %s' % (
                                        lname, node.get('name', uid), rel_t, override_info))
                                if verdict == 'native-hinge-signed-winding':
                                    report.append('ANIM NATIVE HINGE %s/%s frame %.3f: '
                                                  'XYZ=(%.3f, %.3f, %.3f)' %
                                                  (lname, node.get('name',uid),float(frame),
                                                   value['x'],value['y'],value['z']))
                                # Defensive pose invariant: changing the Euler
                                # winding must NEVER change the 3D end orientation.
                                expected = Euler(tuple(math.radians(float(vals['rotation'][k]))
                                                       for k in ('x', 'y', 'z')), 'XYZ').to_quaternion()
                                output = Euler(tuple(math.radians(float(value[k]))
                                                     for k in ('x', 'y', 'z')), 'XYZ').to_quaternion()
                                if 1.0 - abs(float(expected.dot(output))) > 1.0e-6:
                                    raise RuntimeError(
                                        'WoT prefab export: rotation winding changed endpoint pose '
                                        'at %s/%s frame %s' %
                                        (lname, node.get('name', uid), frame))
                                if (live.get('_wot_model_child_anchor') is not None and
                                        prev_euler is not None and prev_basis is not None and
                                        basis is not None):
                                    q_native_old = Euler(tuple(math.radians(float(prev_euler[k]))
                                                for k in 'xyz'), 'XYZ').to_quaternion()
                                    q_native_new = Euler(tuple(math.radians(float(value[k]))
                                                for k in 'xyz'), 'XYZ').to_quaternion()
                                    src_dot = min(1.0, abs(float(prev_basis.dot(basis))))
                                    native_dot = min(1.0, abs(float(q_native_old.dot(q_native_new))))
                                    source_deg = math.degrees(2.0*math.acos(src_dot))
                                    native_deg = math.degrees(2.0*math.acos(native_dot))
                                    report.append('ANIM CHILD ANGLE %s/%s frame %.3f: '
                                                  'Blender Action delta %.3f deg / '
                                                  'WoT native delta %.3f deg' % (
                                           lname,node.get('name',uid),float(frame),
                                           source_deg,native_deg))
                                    if abs(source_deg-native_deg)>1.0:
                                        report.append('ANIM CHILD ANGLE WARNING %s/%s: '
                                                      'target rotation differs by %.3f deg; '
                                                      'inspect rotation channels and constraints' % (
                                              lname,node.get('name',uid),
                                              abs(source_deg-native_deg)))
                                rotation_key_frames.append((frame, _new_key(
                                    par, rel_t, value, action, live, frame, rotation=True)))
                                if 'unresolved' in verdict:
                                    report.append('ANIM ROTATION WARNING %s/%s frame %s: %s' % (
                                        lname, node.get('name', uid), frame, verdict))
                                if live.get('_wot_model_child_anchor') is not None:
                                    live['_wot_model_child_prev_rotation'] = dict(value)
                                prev_euler, prev_basis, prev_frame = value, basis, frame
                            # Choose the same-pose gimbal Euler branch using
                            # the full original key sequence (look-ahead). The
                            # earlier per-key chooser cannot see this option.
                            # Keep a copy of the ORIGINAL WoT-native first
                            # branch before the Blender-XYZ continuity chooser.
                            # WoT's actual SpecialRotation runtime treats
                            # quaternion-equivalent gimbal branches differently.
                            before_branch = [
                                dict(key['value']['__cvalue__'])
                                for _f, key in rotation_key_frames
                            ]
                            # Model descendants: convert relative Blender Action
                            # rotation into a BW-LOCAL native hinge. No Euler
                            # composition-order guess and no per-bone axis rule.
                            # Only a proven single-axis path is rewritten.
                            engine_fixed = _child_native_engine_rotation_keys(
                                rotation_key_frames, action, live, node, report,
                                '%s/%s' % (lname, node.get('name', uid)))
                            if not engine_fixed:
                                # Do NOT run the old experimental gimbal
                                # rewrite/start-lock branches: real-game tests
                                # showed both change pose or hinge axis.
                                if (live.get('kind') == 'BONE' and
                                        getattr(live.get('bone'),'parent',None) is not None and
                                        source == 'rotation_quaternion'):
                                    report.append('ANIM CHILD ENGINE ORDER WARNING %s/%s: '
                                                  'could not establish native local single-axis hinge; '
                                                  'retained old per-key result' % (
                                                  lname,node.get('name',uid)))
                            new_keys = [key for _frame, key in rotation_key_frames]
                            if len(new_keys) != len(rotation_frames):
                                raise RuntimeError(
                                    'WoT prefab rotation: expected exactly %d authored '
                                    'keys, got %d for %s/%s' %
                                    (len(rotation_frames), len(new_keys), lname,
                                     node.get('name', uid)))
                            if source in ('rotation_euler', 'rotation_axis_angle'):
                                report.append('ANIM ROTATION DIRECT %s/%s: %d/%d authored keys '
                                              'mapped without quaternion angle reduction' %
                                              (lname, node.get('name', uid), direct_count, len(rotation_frames)))
                                report.append('ANIM ROTATION SOURCE %s/%s: %s; '
                                              'native angle winding used where pose-compatible; '
                                              'original Blender key count retained' %
                                              (lname, node.get('name', uid), source))
                            if source == 'rotation_quaternion':
                                quat_prefix = _target_prefix(live)
                                quat_path = ((quat_prefix + '.') if quat_prefix else '') + 'rotation_quaternion'
                                for qframe in rotation_frames:
                                    rawq = _eval_vector(action, quat_path, 4, qframe, (1.0, 0.0, 0.0, 0.0))
                                    rawlen = math.sqrt(sum(float(v)*float(v) for v in rawq))
                                    if abs(rawlen - 1.0) > 1.0e-3:
                                        report.append(
                                            'ANIM ROTATION WARNING %s/%s frame %.3f: '
                                            'unnormalized quaternion length %.6f; W is NOT '
                                            'an angle and is normalized when evaluated' %
                                            (lname, node.get('name', uid), qframe, rawlen))
                                report.append(
                                    'ANIM ROTATION NOTE %s/%s: quaternion keys do not reliably '
                                    'encode full-turn count; only single-axis native '
                                    'signed interpolation branches are resolved. Author Euler/axis-angle '
                                    'curves for new explicit 360/720-degree turns.' %
                                    (lname, node.get('name', uid)))
                        else:
                            for frame, vals in matrices:
                                value, rotation = _parameter_value(parts, vals)
                                if value is None:
                                    continue
                                abs_t = (float(frame) - float(FRAME_ORIGIN)) / fps
                                rel_t = clean_time_seconds(max(0.0, abs_t - start))
                                new_keys.append(_new_key(
                                    par, rel_t, value, action, live, frame, rotation=rotation))
                        if new_keys:
                            par['keys'] = new_keys
                            changed += 1
                    report.append('ANIM EXPORT %s/%s track %d: %d original frame(s), %d rotation key(s)' % (
                        lname, node.get('name', uid), ti, len(matrices), len(rotation_frames)
                    ))
                finally:
                    live.pop('_wot_model_child_anchor', None)
                    live.pop('_wot_model_child_prev_rotation', None)
    return changed


def sync_custom_sound_lifecycle(col, data, report=None):
    """Repair Blender-authored custom Sound3D Sequence tracks for WoT runtime.

    Imported stock Events keep their serialized timing/parameters untouched.
    Only Events which make the prefab's custom BNK necessary are normalized.
    """
    report = report if report is not None else []
    try:
        from ..sound_io.project import load_project
        custom_names = {
            str(name) for name, rec in load_project(col).get('events', {}).items()
            if isinstance(rec, dict) and not rec.get('source') and rec.get('mode') == 'DIRECT_AUDIO'
        }
    except Exception:
        custom_names = set()
    if not custom_names:
        return 0

    from .editor import ensure_sound_track_lifecycle
    idx = index_game_objects(data['objects'])
    changed = 0
    for _owner, seq in sequence_owners(data['objects']):
        for li, layer in enumerate(seq.get('layers', []) or []):
            lname = layer_name(layer, li)
            for ti, track in enumerate(layer.get('tracks', []) or []):
                node = idx.get(track.get('object') or '')
                if node is None:
                    continue
                comp = (node.get('components') or {}).get('BW::Sound3DComponent')
                if not isinstance(comp, dict):
                    continue
                event_name = str(comp.get('Event name') or '')
                if event_name not in custom_names:
                    continue
                n = ensure_sound_track_lifecycle(node, track, update_existing=True)
                if n:
                    changed += n
                    report.append(
                        'SOUND LIFECYCLE %s/%s track %d: SelfInactive + stop/fade at track end' %
                        (lname, node.get('name') or event_name, ti)
                    )
    return changed



def _sync_resource_fields(col, data):
    data['__type__'] = str(col.get('__type__', data.get('__type__', PREFAB_RAW_TYPE)) or PREFAB_RAW_TYPE)
    try:
        data['version'] = int(col.get('version', data.get('version', 5)))
    except Exception:
        pass
    try:
        vm = idprop_to_json(col.get('versionModules', {}))
        if isinstance(vm, dict):
            data['versionModules'] = vm
    except Exception:
        pass


def _sync_nested_reference_overrides(col, data, scene, report):
    """Diff materialized nested prefab resources back into parent overrides.

    The parent remains an external prefab reference; edited nested content is
    encoded only as the GameObject's UUID-keyed ``overrides`` map. Nothing is
    flattened into the parent ``children`` tree.
    """
    changed = 0
    for node in prefab_reference_nodes(data.get('objects') or {}):
        owner_uuid = str(node.get('uuid') or '')
        child_col = nested_resource_for(col, owner_uuid)
        if child_col is None:
            report.append('PREFAB REF EXPORT KEEP %s: nested resource not materialized' % (
                node.get('name') or owner_uuid
            ))
            continue

        meta = child_col.wot_prefab_resource
        serialized_ref = str(node.get('prefab') or '')
        imported_ref = str(meta.reference_path or '')
        if imported_ref and serialized_ref != imported_ref:
            report.append(
                'PREFAB REF EXPORT KEEP %s: reference path changed; reimport required before override diff' %
                (node.get('name') or owner_uuid)
            )
            continue

        child_source = str(meta.source_path or source_path(child_col) or '')
        if not child_source or not os.path.isfile(child_source):
            parent_source = str(source_path(col) or '')
            child_source = resolve_prefab_resource(
                serialized_ref,
                os.path.dirname(parent_source) if parent_source else '',
            ) or ''
        if not child_source or not os.path.isfile(child_source):
            report.append('PREFAB REF EXPORT KEEP %s: source prefab unavailable' % (
                node.get('name') or owner_uuid
            ))
            continue

        try:
            # Recursively sync the child first so nested-prefab edits inside it
            # become that child's own ``overrides`` before we diff this level.
            child_data, child_warnings, child_report = build_export_data(child_col, scene)
            for line in child_report:
                report.append('  REF %s: %s' % (node.get('name') or owner_uuid, line))
            for line in child_warnings:
                report.append('  REF WARNING %s: %s' % (node.get('name') or owner_uuid, line))

            base_data = load_prefab_file(child_source)
            overrides, diff_warnings = build_instance_overrides(base_data, child_data)
            for line in diff_warnings:
                report.append('  REF DIFF WARNING %s: %s' % (node.get('name') or owner_uuid, line))

            old = node.get('overrides') if isinstance(node.get('overrides'), dict) else {}
            if overrides:
                node['overrides'] = overrides
            else:
                node.pop('overrides', None)
            if old != overrides:
                changed += 1
            report.append('PREFAB REF EXPORT %s: %d override object(s)' % (
                node.get('name') or owner_uuid, len(overrides)
            ))
        except Exception as exc:
            report.append('PREFAB REF EXPORT KEEP %s: %s' % (
                node.get('name') or owner_uuid, exc
            ))
    return changed


def _validate(data):
    errors = []
    warnings = []
    if not isinstance(data, dict):
        return ['Prefab root data is not an object'], warnings
    if data.get('__type__') != PREFAB_RAW_TYPE:
        warnings.append('__type__ is %r, expected %r' % (data.get('__type__'), PREFAB_RAW_TYPE))
    root = data.get('objects')
    if not isinstance(root, dict):
        errors.append('Top-level objects field is missing or is not an object')
        return errors, warnings
    seen = {}
    for node in walk_game_objects(root):
        uid = str(node.get('uuid') or '')
        if not uid:
            errors.append('GameObject %r has no uuid' % (node.get('name'),))
            continue
        if uid in seen:
            errors.append('Duplicate GameObject UUID %s (%s / %s)' % (
                uid, seen[uid], node.get('name') or '<unnamed>'
            ))
        else:
            seen[uid] = node.get('name') or '<unnamed>'
        if 'prefab' in node:
            ref = node.get('prefab')
            if not isinstance(ref, str) or not ref.strip():
                errors.append('GameObject %s has invalid prefab reference %r' % (uid, ref))
            ov = node.get('overrides')
            if ov is not None and not isinstance(ov, dict):
                errors.append('GameObject %s overrides must be an object' % uid)
    for owner, seq in sequence_owners(root):
        for li, layer in enumerate(seq.get('layers', []) or []):
            lname = layer_name(layer, li)
            for ti, track in enumerate(layer.get('tracks', []) or []):
                uid = str(track.get('object') or '')
                if uid and uid not in seen:
                    errors.append('Sequence %s track %d references missing GameObject UUID %s' % (lname, ti, uid))
    return errors, warnings


def build_export_data(col, scene):
    if not is_resource_collection(col):
        raise ValueError('Selected Collection is not a WoT prefab resource')
    root = root_object(col)
    if root is None:
        raise ValueError('Prefab Collection has no serialized objects root')

    # Pull names/custom-properties/static transforms/deletions into working JSON.
    reconcile_deleted(root)
    data = copy.deepcopy(load_raw_prefab(root))
    _sync_resource_fields(col, data)

    report = []
    _sync_nested_reference_overrides(col, data, scene, report)
    sync_transform_actions(root, data, scene, report)
    sync_custom_sound_lifecycle(col, data, report)
    ref_count = sum(1 for _ in prefab_reference_nodes(data.get('objects') or {}))
    if ref_count:
        report.append('PREFAB REFERENCES: %d external instance(s) preserved (not flattened)' % ref_count)

    # Do not canonicalize/expand cgf::TransformComponent here.
    # WoT prefab serialization is sparse: {} and partially populated
    # TransformComponents are valid and must remain sparse unless Blender edits
    # actually require a field to be written.
    errors, warnings = _validate(data)
    if errors:
        raise ValueError('\n'.join(errors))

    # Make exported Action edits immediately visible to the N-panel/working data.
    update_raw_prefab(root, data)
    return data, warnings, report


def export_prefab(col, filepath, scene, pretty=True):
    data, warnings, report = build_export_data(col, scene)
    path = os.path.abspath(filepath)
    if not path.lower().endswith('.prefab'):
        path += '.prefab'
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(path, 'w', encoding='utf-8', newline='\n') as fh:
        json.dump(
            data, fh,
            ensure_ascii=False,
            indent='\t' if pretty else None,
            allow_nan=False,
        )
        fh.write('\n')
    return path, warnings, report
