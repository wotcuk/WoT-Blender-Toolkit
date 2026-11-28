# -*- coding: utf-8 -*-
import bpy
import os
import struct
import math
import traceback
from pathlib import Path
from mathutils import Vector, Quaternion, Matrix
try:
    from ..import_bw_primitives_textured import load_bw_primitive_textured
    from ..file_finder import WoTFileFinder
except ImportError:
    load_bw_primitive_textured = None
    WoTFileFinder = None

from .metadata import (
    mark_armature_model_source,
    packaging_info,
    store_import_metadata,
)
from .processed_format import parse_common_header, template_from_bytes
def auto_import_model(model_internal_path, anim_base_dir, finder):
    """
    Using Finder, it can only find the .model file.
    It leaves the task of finding subfiles (visual/primitives) to the textured importer.
    """
    if not model_internal_path or not load_bw_primitive_textured or not finder:
        return None
    found_model_path = finder.find(
        target_file=model_internal_path, 
        base_dir=anim_base_dir, 
        internal_path=model_internal_path
    )

    if not found_model_path:
        try:
            from ..wot_vfs import _index
            from ..seq_io.resource_paths import logical_resource
            logical_model = logical_resource(model_internal_path)
            idx = _index(bpy.context)
            if logical_model and idx.lookup(logical_model):
                found_model_path = idx.materialize(logical_model)
        except Exception:
            pass
    if not found_model_path:
        print(f"[LOADER] Model path reference found but file not located: {model_internal_path}")
        return None
    print(f"[LOADER] Importing referenced model: {found_model_path}")
    col = bpy.context.view_layer.active_layer_collection.collection
    pre_import_objs = set(bpy.data.objects.keys())
    context = {'last_pkg': finder.last_found_pkg}
    load_bw_primitive_textured(col, Path(found_model_path), import_empty=True, finder=finder, context=context)
    post_import_objs = [bpy.data.objects[n] for n in bpy.data.objects.keys() if n not in pre_import_objs]
    for obj in post_import_objs:
        if obj.type == 'ARMATURE':
            bpy.context.view_layer.objects.active = obj
            obj.select_set(True)
            mark_armature_model_source(
                obj,
                source_path=found_model_path,
                resource_path=model_internal_path,
            )
            return obj
            
    return None
def _scene_fps():
    scene = bpy.context.scene
    base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
    fps = float(scene.render.fps) / base
    return fps if fps > 0.0 else 30.0


def _track_sample(track, time_value, default, kind):
    """Evaluate one decoded WoT track at an arbitrary time.

    Sparse position/scale channels are linearly interpolated. Rotation channels
    use quaternion SLERP, matching the source animation semantics much better
    than the old previous-key/STEP lookup. Dense tracks naturally hit exact
    samples when time_value lands on a stored frame.
    """
    if not track:
        return tuple(default)
    ordered = track
    if len(ordered) == 1:
        return tuple(ordered[0][1])
    if time_value <= float(ordered[0][0]):
        return tuple(ordered[0][1])
    if time_value >= float(ordered[-1][0]):
        return tuple(ordered[-1][1])

    for index in range(1, len(ordered)):
        t1 = float(ordered[index][0])
        if time_value <= t1 + 1.0e-9:
            t0 = float(ordered[index - 1][0])
            v0 = tuple(float(v) for v in ordered[index - 1][1])
            v1 = tuple(float(v) for v in ordered[index][1])
            if t1 <= t0 + 1.0e-12:
                return v1
            alpha = max(0.0, min(1.0, (float(time_value) - t0) / (t1 - t0)))
            if kind == 'rot':
                q0 = Quaternion((v0[3], v0[0], v0[1], v0[2]))
                q1 = Quaternion((v1[3], v1[0], v1[1], v1[2]))
                q0.normalize(); q1.normalize()
                if q0.dot(q1) < 0.0:
                    q1 = Quaternion((-q1.w, -q1.x, -q1.y, -q1.z))
                q = q0.slerp(q1, alpha)
                q.normalize()
                return (float(q.x), float(q.y), float(q.z), float(q.w))
            return tuple(a + (b - a) * alpha for a, b in zip(v0, v1))
    return tuple(ordered[-1][1])


def _editor_sample_frames(duration, fps, data):
    """Internal sampling grid used only while reconstructing editable curves.

    Every display frame is sampled so quaternion SLERP/non-linear motion can be
    approximated safely, but those samples are NOT blindly inserted as Blender
    keys. Exact source key times are also included, including fractional frames.
    """
    end_frame = max(0.0, float(duration) * float(fps))
    frames = {0.0, end_frame}
    whole_end = int(math.ceil(end_frame - 1.0e-9))
    for frame in range(0, whole_end + 1):
        if frame <= end_frame + 1.0e-7:
            frames.add(float(frame))
    for key in ('pos', 'rot', 'scale'):
        for t, _value in data.get(key, ()): 
            frame = float(t) * float(fps)
            if frame >= -1.0e-7 and frame <= end_frame + 1.0e-5:
                frames.add(max(0.0, min(end_frame, frame)))
    return sorted(frames)


def _max_vector_error(a, b):
    return max((abs(float(x) - float(y)) for x, y in zip(a, b)), default=0.0)


def _rdp_indices(frames, values, tolerance, start, end, out):
    stack = [(int(start), int(end))]
    while stack:
        seg_start, seg_end = stack.pop()
        if seg_end <= seg_start + 1:
            continue
        x0 = float(frames[seg_start]); x1 = float(frames[seg_end])
        if x1 <= x0 + 1.0e-12:
            continue
        v0 = values[seg_start]; v1 = values[seg_end]
        worst = -1.0
        split = -1
        for i in range(seg_start + 1, seg_end):
            alpha = (float(frames[i]) - x0) / (x1 - x0)
            predicted = tuple(a + (b - a) * alpha for a, b in zip(v0, v1))
            err = _max_vector_error(values[i], predicted)
            if err > worst:
                worst = err
                split = i
        if split >= 0 and worst > tolerance:
            out.add(split)
            stack.append((seg_start, split))
            stack.append((split, seg_end))

def _simplify_editor_group(frames, values, tolerance):
    """Return compact shared key indices + outgoing Blender interpolation.

    True holds become CONSTANT spans. Remaining samples are reduced only when a
    LINEAR Blender segment reproduces every removed sample within tolerance.
    Non-linear motion therefore keeps as many adaptive keys as needed instead of
    being incorrectly converted to a guessed Bezier curve.
    """
    count = len(values)
    if count <= 1:
        return ([0] if count else []), {}

    constant_tol = max(1.0e-9, float(tolerance) * 0.20)
    if all(_max_vector_error(values[0], value) <= constant_tol for value in values[1:]):
        return [0], {0: 'CONSTANT'}

    protected = {0, count - 1}
    constant_runs = {}
    i = 0
    while i < count - 1:
        j = i
        while j + 1 < count and _max_vector_error(values[j + 1], values[i]) <= constant_tol:
            j += 1
        if j > i:
            protected.add(i); protected.add(j)
            constant_runs[i] = j
        i = j if j > i else i + 1

    anchors = sorted(protected)
    kept = set(anchors)
    for a, b in zip(anchors, anchors[1:]):
        _rdp_indices(frames, values, float(tolerance), a, b, kept)

    kept = sorted(kept)
    # A constant tail needs only its first key; Action manual frame range keeps
    # the animation duration even when there is no visible key at the last frame.
    for run_start, run_end in list(constant_runs.items()):
        if run_end == count - 1 and run_end in kept and run_start in kept:
            kept.remove(run_end)

    modes = {}
    for idx in kept:
        run_end = constant_runs.get(idx)
        if run_end is not None:
            next_keys = [k for k in kept if k > idx]
            if not next_keys or next_keys[0] <= run_end:
                modes[idx] = 'CONSTANT'
                continue
        modes[idx] = 'LINEAR'
    return kept, modes


def _curve_tolerances(package_flag, quant_bounds=None):
    pos_tol, rot_tol, scale_tol = 1.0e-5, 2.0e-6, 2.0e-6
    if quant_bounds and len(quant_bounds) >= 20:
        def step(pair_offsets):
            result = 0.0
            for lo_i, hi_i in pair_offsets:
                result = max(result, abs(float(quant_bounds[hi_i]) - float(quant_bounds[lo_i])) / 65535.0)
            return result
        pos_tol = max(pos_tol, step(((0,1),(2,3),(4,5))) * 1.25)
        scale_tol = max(scale_tol, step(((6,7),(8,9),(10,11))) * 1.25)
        rot_tol = max(rot_tol, step(((12,13),(14,15),(16,17),(18,19))) * 1.25)
    return {'location': pos_tol, 'rotation_quaternion': rot_tol, 'scale': scale_tol}


def _set_interpolation_for_property(action, pbone, data_path, frame_modes):
    try:
        full_path = pbone.path_from_id(data_path)
    except Exception:
        full_path = 'pose.bones["%s"].%s' % (pbone.name.replace('"', '\\"'), data_path)
    for fcurve in action.fcurves:
        if fcurve.data_path != full_path:
            continue
        for kp in fcurve.keyframe_points:
            frame = float(kp.co.x)
            mode = None
            for expected_frame, expected_mode in frame_modes.items():
                if abs(frame - float(expected_frame)) <= 1.0e-4:
                    mode = expected_mode
                    break
            if mode:
                kp.interpolation = mode


def _insert_compact_property(action, pbone, data_path, frames, values, tolerance):
    indices, modes_by_index = _simplify_editor_group(frames, values, tolerance)
    for idx in indices:
        setattr(pbone, data_path, values[idx])
        pbone.keyframe_insert(data_path=data_path, frame=float(frames[idx]), group=pbone.name)
    frame_modes = {float(frames[idx]): modes_by_index.get(idx, 'LINEAR') for idx in indices}
    _set_interpolation_for_property(action, pbone, data_path, frame_modes)
    return len(indices)


def _values_are_default(values, default, tolerance):
    if not values:
        return True
    tol = max(1.0e-8, float(tolerance))
    for value in values:
        if len(value) != len(default):
            return False
        if any(abs(float(a) - float(b)) > tol for a, b in zip(value, default)):
            return False
    return True


def _rotations_are_identity(values, tolerance):
    if not values:
        return True
    tol = max(1.0e-8, float(tolerance))
    for value in values:
        if len(value) != 4:
            return False
        w, x, y, z = (float(v) for v in value)
        length = math.sqrt(w*w + x*x + y*y + z*z)
        if length <= 1.0e-20:
            return False
        w /= length; x /= length; y /= length; z /= length
        # q and -q are the same orientation.
        if max(abs(x), abs(y), abs(z), abs(abs(w) - 1.0)) > tol:
            return False
    return True


def _remove_non_source_pose_curves(action, source_bones):
    """Hard guarantee that helper/deformation bones never enter this Action.

    The Action is normally new and therefore contains only curves inserted
    below, but this cleanup makes the invariant explicit and protects future
    importer changes/handlers from adding *_BlendBone helper channels.
    """
    allowed = set(str(name) for name in source_bones)
    removed = 0
    for fcurve in list(action.fcurves):
        if not str(getattr(fcurve, 'data_path', '')).startswith('pose.bones['):
            continue
        group = getattr(fcurve, 'group', None)
        bone_name = str(getattr(group, 'name', '') or '') if group is not None else ''
        if bone_name and bone_name not in allowed:
            action.fcurves.remove(fcurve)
            removed += 1
    return removed


def apply_animation_to_armature(anim_name, duration, tracks, model_path, anim_base_dir, finder, *, package_flag, source_path, logical_resource_path='', prologue=b'', reserved_u32=0, sparse_header=b'', bone_names=(), sparse_stats=None, quant_bounds=None, source_fps=0.0, source_frame_count=0, target_armature=None, create_resource_marker=True):
    obj = target_armature if (target_armature is not None and getattr(target_armature, "type", "") == "ARMATURE") else None
    if obj is not None:
        print(f"[LOADER] Using explicit target armature: {obj.name}")
    if obj is None and model_path:
        obj = auto_import_model(model_path, anim_base_dir, finder)
        if obj:
            print(f"[LOADER] Successfully imported and targeted: {obj.name}")
    if not obj:
        active_obj = bpy.context.active_object
        if active_obj and active_obj.type == 'ARMATURE':
            obj = active_obj
            print(f"[LOADER] Using CURRENTLY SELECTED armature: {obj.name}")
    if not obj and model_path:
        model_filename = os.path.basename(model_path).split('.')[0]
        for o in bpy.data.objects:
            if o.type == 'ARMATURE' and model_filename.lower() in o.name.lower():
                obj = o
                bpy.context.view_layer.objects.active = obj
                obj.select_set(True)
                print(f"[LOADER] Found matching armature in scene: {obj.name}")
                break
    if not obj:
        for o in bpy.data.objects:
            if o.type == 'ARMATURE':
                obj = o
                print(f"[LOADER] Fallback: Using the first armature in scene: {obj.name}")
                break

    if not obj:
        print("[WoT Animation] Warning: animation model/armature could not be resolved; animation was not added.")
        return False
    if (getattr(obj, "type", "") != 'ARMATURE' or getattr(obj, "data", None) is None or
            getattr(obj, "pose", None) is None or getattr(obj.pose, "bones", None) is None):
        print("[WoT Animation] Warning: target '%s' has no usable Armature/Pose data; animation was not added." % getattr(obj, "name", "<unknown>"))
        return False
    if tracks and len(obj.pose.bones) == 0:
        print("[WoT Animation] Warning: target '%s' has no bones for this anim_processed; animation was not added." % obj.name)
        return False
    if not obj.animation_data:
        obj.animation_data_create()
    action = bpy.data.actions.new(name=anim_name)
    obj.animation_data.action = action

    # Start source bones from their rest pose.  Bones that the animation does
    # not actually modify will intentionally receive no F-Curves at all.
    for source_bone_name in tracks.keys():
        source_pbone = obj.pose.bones.get(source_bone_name)
        if source_pbone is not None:
            try:
                source_pbone.matrix_basis.identity()
            except Exception:
                source_pbone.matrix_basis = Matrix.Identity(4)

    fps = _scene_fps()
    C_CONV = Matrix([[1, 0, 0, 0], [0, 0, 1, 0], [0, 1, 0, 0], [0, 0, 0, 1]])
    tolerances = _curve_tolerances(package_flag, quant_bounds)
    total_internal_samples = 0
    total_visible_keys = 0

    for bone_name, data in tracks.items():
        if bone_name not in obj.pose.bones:
            continue
        pbone = obj.pose.bones[bone_name]
        pbone.rotation_mode = 'QUATERNION'
        if pbone.parent:
            rest_local = pbone.parent.bone.matrix_local.inverted() @ pbone.bone.matrix_local
        else:
            rest_local = pbone.bone.matrix_local
        rest_local_inv = rest_local.inverted()

        sample_frames = _editor_sample_frames(duration, fps, data)
        locations = []
        rotations = []
        scales = []
        previous_q = None
        for frame in sample_frames:
            time_val = float(frame) / fps
            pos_val = _track_sample(data.get('pos', ()), time_val, (0,0,0), 'pos')
            rot_val = _track_sample(data.get('rot', ()), time_val, (0,0,0,1), 'rot')
            scl_val = _track_sample(data.get('scale', ()), time_val, (1,1,1), 'scale')

            quat = Quaternion((rot_val[3], rot_val[0], rot_val[1], rot_val[2]))
            quat.normalize()
            mat_file = Matrix.Translation(pos_val) @ quat.to_matrix().to_4x4()
            mat_file = mat_file @ Matrix.Diagonal((scl_val[0], scl_val[1], scl_val[2], 1.0))
            mat_blender_local = C_CONV @ mat_file @ C_CONV
            basis = rest_local_inv @ mat_blender_local
            loc, q, scl = basis.decompose()
            q.normalize()
            q_tuple = (float(q.w), float(q.x), float(q.y), float(q.z))
            if previous_q is not None:
                if sum(a*b for a,b in zip(previous_q, q_tuple)) < 0.0:
                    q_tuple = tuple(-v for v in q_tuple)
            previous_q = q_tuple
            locations.append((float(loc.x), float(loc.y), float(loc.z)))
            rotations.append(q_tuple)
            scales.append((float(scl.x), float(scl.y), float(scl.z)))

        total_internal_samples += len(sample_frames) * 3

        # An absent Blender curve means "use the armature rest transform".
        # That is exactly what we want for source channels whose decoded basis
        # is identity for the entire animation.  Do NOT insert a decorative
        # frame-0 key for those channels: helper/blend bones and truly inactive
        # source bones must remain untouched in Blender.
        if not _values_are_default(locations, (0.0, 0.0, 0.0), tolerances['location']):
            total_visible_keys += _insert_compact_property(
                action, pbone, 'location', sample_frames, locations, tolerances['location']
            )
        if not _rotations_are_identity(rotations, tolerances['rotation_quaternion']):
            total_visible_keys += _insert_compact_property(
                action, pbone, 'rotation_quaternion', sample_frames, rotations, tolerances['rotation_quaternion']
            )
        if not _values_are_default(scales, (1.0, 1.0, 1.0), tolerances['scale']):
            total_visible_keys += _insert_compact_property(
                action, pbone, 'scale', sample_frames, scales, tolerances['scale']
            )

    removed_helper_curves = _remove_non_source_pose_curves(action, bone_names or tracks.keys())

    end_frame = max(0.0, float(duration) * fps)
    bpy.context.scene.frame_start = 0
    bpy.context.scene.frame_end = int(math.ceil(end_frame))
    try:
        action.use_frame_range = True
        action.frame_start = 0.0
        action.frame_end = end_frame
    except Exception:
        pass
    try:
        action['bw_anim_source_fps'] = float(source_fps or 0.0)
        action['bw_anim_source_frame_count'] = int(source_frame_count or 0)
        action['bw_anim_editor_fps'] = float(fps)
        action['bw_anim_editor_import_end_frame'] = float(end_frame)
        action['bw_anim_editor_import_scene_end'] = int(math.ceil(end_frame))
        action['bw_anim_editor_internal_samples'] = int(total_internal_samples)
        action['bw_anim_editor_visible_keys'] = int(total_visible_keys)
        action['bw_anim_editor_removed_helper_curves'] = int(removed_helper_curves)
        action['bw_anim_editor_curve_policy'] = 'REST-OMIT+CONSTANT+LINEAR_ADAPTIVE'
    except Exception:
        pass

    store_import_metadata(
        action,
        package_flag=package_flag,
        model_path=model_path,
        source_path=source_path,
        logical_resource_path=logical_resource_path,
        duration=duration,
        prologue=prologue,
        reserved_u32=reserved_u32,
        sparse_header=sparse_header,
        bone_names=bone_names,
        sparse_stats=sparse_stats,
        source_fps=source_fps,
        source_frame_count=source_frame_count,
        editor_fps=fps,
    )
    # Blender-side model resource representation: expose each skeletal Action
    # as Armature > Animation > <name>.anim_processed without mixing it with
    # the independent .seq object-transform Action.
    if create_resource_marker:
        try:
            from ..seq_io.editor_structure import ensure_animation_resource_marker
            ensure_animation_resource_marker(obj, action)
        except Exception as _seq_marker_exc:
            print(f"[LOADER] Animation resource marker warning: {_seq_marker_exc}")

    try:
        bpy.context.scene.frame_set(0)
        bpy.context.view_layer.update()
    except Exception:
        pass
    print(
        f"[SUCCESS] Animation applied to {obj.name} | editor samples={total_internal_samples} "
        f"visible keys={total_visible_keys} helper_curves_removed={removed_helper_curves} "
        f"| REST-OMIT + CONSTANT/LINEAR adaptive curves"
    )
    return action

def parse_processed_animation(filepath, logical_resource_path='', target_armature=None, create_resource_marker=True):
    # Capture the compiler-owned fixed structural bytes without changing the
    # proven animation decoding path below.  Export reuses these bytes exactly.
    with open(filepath, "rb") as _meta_file:
        _raw_file = _meta_file.read()
    _common = parse_common_header(_raw_file)
    _template = template_from_bytes(_raw_file, source_description=filepath)
    _sparse_header = _template.sparse_header

    finder = WoTFileFinder()
    anim_base_dir = os.path.dirname(filepath)
    with open(filepath, "rb") as f:
        f.seek(27)
        path_len = struct.unpack('<I', f.read(4))[0]
        model_path = f.read(path_len).decode('utf-8', errors='ignore') if path_len > 0 else ""
        bone_count = struct.unpack('<I', f.read(4))[0]
        bone_names = []
        for _ in range(bone_count):
            n_len = struct.unpack('<I', f.read(4))[0]
            bone_names.append(f.read(n_len).decode('utf-8', errors='ignore'))
        flag = struct.unpack('<I', f.read(4))[0]
        info = packaging_info(flag)
        print(f"[LOADER] Animation package: {info['name'] if info else 'Unknown'} (flag {flag})")
        f.read(4) 
        tracks = {n: {'pos': [], 'rot': [], 'scale': []} for n in bone_names}
        max_duration = 0.0
        source_fps = 0.0
        source_frame_count = 0
        quant_bounds = None
        def deq(v, mi, ma): return mi + (v / 65535.0) * (ma - mi)
        # --- FLAG 00 / 02 / 01 / 03 
        if flag == 0:
            frame_count, bone_count_check, anim_fps = struct.unpack('<IIf', f.read(12))
            source_fps = float(anim_fps or 0.0)
            source_frame_count = int(frame_count)
            max_duration = (frame_count - 1) / anim_fps if anim_fps > 0 else 0.0
            for f_idx in range(frame_count):
                time_val = f_idx / anim_fps if anim_fps > 0 else 0.0
                for b_idx in range(bone_count_check):
                    raw = struct.unpack('<10f', f.read(40))
                    if b_idx < bone_count:
                        bn = bone_names[b_idx]
                        tracks[bn]['pos'].append((time_val, (raw[0], raw[1], raw[2])))
                        tracks[bn]['rot'].append((time_val, (raw[3], raw[4], raw[5], raw[6])))
                        tracks[bn]['scale'].append((time_val, (raw[7], raw[8], raw[9])))
        elif flag == 2:
            frame_count, bone_count_check, anim_fps = struct.unpack('<IIf', f.read(12))
            source_fps = float(anim_fps or 0.0)
            source_frame_count = int(frame_count)
            bounds = struct.unpack('<20f', f.read(80))
            quant_bounds = tuple(bounds)
            max_duration = (frame_count - 1) / anim_fps if anim_fps > 0 else 0.0
            for f_idx in range(frame_count):
                time_val = f_idx / anim_fps if anim_fps > 0 else 0.0
                for b_idx in range(bone_count_check):
                    r = struct.unpack('<10H', f.read(20))
                    if b_idx < bone_count:
                        bn = bone_names[b_idx]
                        pos = (deq(r[0], bounds[0], bounds[1]), deq(r[1], bounds[2], bounds[3]), deq(r[2], bounds[4], bounds[5]))
                        rot = (deq(r[3], bounds[12], bounds[13]), deq(r[4], bounds[14], bounds[15]), deq(r[5], bounds[16], bounds[17]), deq(r[6], bounds[18], bounds[19]))
                        scl = (deq(r[7], bounds[6], bounds[7]), deq(r[8], bounds[8], bounds[9]), deq(r[9], bounds[10], bounds[11]))
                        tracks[bn]['pos'].append((time_val, pos))
                        tracks[bn]['rot'].append((time_val, rot))
                        tracks[bn]['scale'].append((time_val, scl))
        elif flag in [1, 3]:
            start = f.tell()
            f.seek(start + 16); off1 = struct.unpack('<I', f.read(4))[0]
            f.seek(start + 24); off2 = struct.unpack('<I', f.read(4))[0]
            f.seek(start + 28); b = struct.unpack('<20f', f.read(80)) if flag == 3 else [0.0]*20
            if flag == 3:
                quant_bounds = tuple(b)
            try:
                source_fps = float(_template.sparse_source_stats.get('fps_estimate', 0.0) or 0.0)
            except Exception:
                source_fps = 0.0
            f.seek(start + 28 + (80 if flag == 3 else 0))
            t1c, t1o = struct.unpack('<I', f.read(4))[0], []
            t1o = [struct.unpack('<I', f.read(4))[0] for _ in range(t1c)]
            t2c, t2o = struct.unpack('<I', f.read(4))[0], []
            t2o = [struct.unpack('<I', f.read(4))[0] for _ in range(t2c)]
            for o in [start+off1+x for x in t1o]:
                f.seek(o); tid, bidx, k = struct.unpack('<BII', f.read(9))
                if bidx >= bone_count: continue
                ts = struct.unpack(f'<{k}f', f.read(k*4))
                nc = 4 if tid==1 else 3
                raw = struct.unpack(f'<{k*nc}{"f" if flag==1 else "H"}', f.read(k*nc*(4 if flag==1 else 2)))
                for i in range(k):
                    if ts[i] > max_duration: max_duration = ts[i]
                    c = raw[i*nc : (i+1)*nc]
                    if flag == 3:
                        if tid == 0: val = (deq(c[0],b[0],b[1]), deq(c[1],b[2],b[3]), deq(c[2],b[4],b[5]))
                        elif tid == 1: val = (deq(c[0],b[12],b[13]), deq(c[1],b[14],b[15]), deq(c[2],b[16],b[17]), deq(c[3],b[18],b[19]))
                        else: val = (deq(c[0],b[6],b[7]), deq(c[1],b[8],b[9]), deq(c[2],b[10],b[11]))
                    else: val = c
                    tracks[bone_names[bidx]][['pos','rot','scale'][tid]].append((ts[i], val))
            for o in [start+off2+x for x in t2o]:
                f.seek(o); tid, bidx = struct.unpack('<BI', f.read(5))
                if bidx >= bone_count: continue
                nc = 4 if tid==1 else 3
                c = struct.unpack(f'<{nc}{"f" if flag==1 else "H"}', f.read(nc*(4 if flag==1 else 2)))
                if flag == 3:
                    if tid == 0: val = (deq(c[0],b[0],b[1]), deq(c[1],b[2],b[3]), deq(c[2],b[4],b[5]))
                    elif tid == 1: val = (deq(c[0],b[12],b[13]), deq(c[1],b[14],b[15]), deq(c[2],b[16],b[17]), deq(c[3],b[18],b[19]))
                    else: val = (deq(c[0],b[6],b[7]), deq(c[1],b[8],b[9]), deq(c[2],b[10],b[11]))
                else: val = c
                tracks[bone_names[bidx]][['pos','rot','scale'][tid]].append((0.0, val))
        return apply_animation_to_armature(
            os.path.basename(filepath),
            max_duration,
            tracks,
            model_path,
            anim_base_dir,
            finder,
            package_flag=flag,
            source_path=filepath,
            logical_resource_path=logical_resource_path,
            prologue=_common.prologue,
            reserved_u32=_common.reserved_u32,
            sparse_header=_sparse_header,
            bone_names=bone_names,
            sparse_stats=_template.sparse_source_stats,
            quant_bounds=quant_bounds,
            source_fps=source_fps,
            source_frame_count=source_frame_count,
            target_armature=target_armature,
            create_resource_marker=create_resource_marker,
        )
def load_bw_animation(filepath, logical_resource_path='', target_armature=None, create_resource_marker=True):
    try:
        if filepath.lower().endswith('.anim_processed'):
            return parse_processed_animation(
                filepath,
                logical_resource_path=logical_resource_path,
                target_armature=target_armature,
                create_resource_marker=create_resource_marker,
            )
        return None
    except Exception as e:
        if target_armature is not None:
            print(f"[WoT Animation] Warning: animation could not be applied to '{getattr(target_armature, 'name', '<unknown>')}': {e}")
        else:
            print(f"[LOADER] Critical Error: {e}")
            traceback.print_exc()
        return None
