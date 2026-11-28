# -*- coding: utf-8 -*-

"""Standalone WoT ``.anim_processed`` exporter.

This module intentionally remains independent from prefab/sequence editing.
The exporter writes all four package layouts decoded by importer.py, validates
every candidate structurally and by transform round-trip, and Automatic
Packaging chooses the smallest final byte stream rather than preserving the
imported package type.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
import tempfile
import zipfile
from typing import Dict, List, Sequence, Tuple

import bpy
from mathutils import Matrix

from .metadata import (
    PROP_SOURCE_PATH,
    PROP_EDITOR_FPS,
    game_root_from_blender,
    model_path_from_armature,
    normalize_resource_path,
    packaging_info,
    recover_source_file_metadata,
    structural_template_metadata,
    update_export_metadata,
)
from .processed_format import (
    AnimFormatError,
    StructuralTemplate,
    FLAG_DENSE_FLOAT32,
    FLAG_DENSE_QUANTIZED16,
    FLAG_SPARSE_FLOAT32,
    FLAG_SPARSE_QUANTIZED16,
    max_quantization_error,
    parse_common_header,
    serialize_processed,
    template_from_bytes,
    validate_generated_bytes,
)


# Y-up BigWorld <-> Z-up Blender conversion used by importer.py.  This matrix
# is its own inverse, therefore the export path uses the same multiplication.
_C_CONV = Matrix(((1.0, 0.0, 0.0, 0.0),
                  (0.0, 0.0, 1.0, 0.0),
                  (0.0, 1.0, 0.0, 0.0),
                  (0.0, 0.0, 0.0, 1.0)))

_TEMPLATE_CACHE: Dict[Tuple[str, int], StructuralTemplate] = {}


# Blender-side separation metadata.  Keep these literal strings here so the
# standalone animation exporter does not need to import seq_io (which would
# create a circular addon dependency).
PROP_SEQ_ACTION_TYPE = "wot_seq_action_type"
PROP_SEQ_RUNTIME_COMPOSITE = "wot_seq_runtime_composite"
PROP_SEQ_SELECTED_POSE_ACTION = "wot_seq_selected_pose_action"
PROP_ANIM_OWNER_ARMATURE = "wot_anim_owner_armature"


def _action_fcurves(action):
    try:
        return tuple(action.fcurves)
    except Exception:
        return ()


def _pose_fcurves(action):
    return tuple(fc for fc in _action_fcurves(action)
                 if str(getattr(fc, "data_path", "")).startswith('pose.bones['))


def _is_seq_only_action(action):
    if action is None:
        return False
    try:
        if bool(action.get(PROP_SEQ_RUNTIME_COMPOSITE, False)):
            return True
        return bool(str(action.get(PROP_SEQ_ACTION_TYPE, "") or ""))
    except Exception:
        return False


def _pose_action_matches_armature(armature, action):
    """True only for a real skeletal Action usable by this Armature.

    Pure .SEQ object/property Actions are deliberately rejected even if they
    happen to be the Armature's currently active Action.  This is the hard
    boundary that prevents seq_Transform from ever becoming an anim_processed
    export source.
    """
    if armature is None or action is None or _is_seq_only_action(action):
        return False
    curves = _pose_fcurves(action)
    if not curves:
        return False

    # An Action can only belong to this Armature if at least one of its pose
    # paths resolves to a bone that exists on the selected Armature.  We build
    # exact Blender RNA prefixes from the pose bones instead of parsing escaped
    # bone names out of data_path strings.
    paths = tuple(str(fc.data_path) for fc in curves)
    try:
        for pbone in armature.pose.bones:
            prefix = str(pbone.path_from_id())
            if any(path.startswith(prefix) for path in paths):
                return True
    except Exception:
        pass
    return False


def _remember_animation_owner(armature, action):
    if armature is None or action is None or not _pose_fcurves(action):
        return
    try:
        action[PROP_ANIM_OWNER_ARMATURE] = armature.name
    except Exception:
        pass


def _resolve_armature_pose_action(armature):
    """Resolve the skeletal clip owned by *this* selected Armature only.

    Order is intentionally local: active pose Action -> the Action remembered
    on this Armature -> Actions actually referenced by this Armature's NLA.
    We never scan bpy.data.actions globally, so selecting Armature B cannot
    silently export Armature A's clip just because the Action names look alike.
    """
    if armature is None or getattr(armature, "type", None) != "ARMATURE":
        return None
    ad = getattr(armature, "animation_data", None)
    active = getattr(ad, "action", None) if ad else None
    if _pose_action_matches_armature(armature, active):
        _remember_animation_owner(armature, active)
        return active

    try:
        remembered_name = str(armature.get(PROP_SEQ_SELECTED_POSE_ACTION, "") or "")
    except Exception:
        remembered_name = ""
    remembered = bpy.data.actions.get(remembered_name) if remembered_name else None
    if _pose_action_matches_armature(armature, remembered):
        _remember_animation_owner(armature, remembered)
        return remembered

    if ad is not None:
        for track in getattr(ad, "nla_tracks", ()):
            for strip in getattr(track, "strips", ()):
                candidate = getattr(strip, "action", None)
                if _pose_action_matches_armature(armature, candidate):
                    _remember_animation_owner(armature, candidate)
                    return candidate
    return None


def _pose_curve_frame_range(action):
    frames = []
    for fc in _pose_fcurves(action):
        for kp in getattr(fc, "keyframe_points", ()):
            try:
                frames.append(float(kp.co.x))
            except Exception:
                pass
    if not frames:
        return None
    return min(frames), max(frames)

# Automatic Packaging serializes all four package writers, validates each final
# byte stream, and picks the smallest actual file. Order is only a tie-breaker.
AUTO_EXPORT_FLAGS = (
    FLAG_SPARSE_QUANTIZED16,
    FLAG_SPARSE_FLOAT32,
    FLAG_DENSE_QUANTIZED16,
    FLAG_DENSE_FLOAT32,
)


@dataclass
class AnimationExportSpec:
    obj: object
    action: object
    filepath: str
    packaging_auto: bool
    package_flag: object
    output_fps: float
    write_model_reference: bool
    model_path: str

    @property
    def package_name(self):
        if self.package_flag is None:
            return "Automatic"
        info = packaging_info(self.package_flag)
        return info["name"] if info else "Unknown"


@dataclass
class SampledAnimation:
    bone_names: List[str]
    fps: float
    frame_start: int
    frame_end: int
    # samples_by_bone[bone][frame] -> (pos xyz, rot xyzw, scale xyz)
    samples_by_bone: List[List[Tuple[Tuple[float, ...], Tuple[float, ...], Tuple[float, ...]]]]

    @property
    def frame_count(self):
        return 0 if self.frame_end < self.frame_start else self.frame_end - self.frame_start + 1

    @property
    def duration(self):
        return (self.frame_count - 1) / self.fps if self.frame_count > 0 and self.fps > 0 else 0.0


def resolve_animation_export_target(obj):
    """Return the selected Armature and its *skeletal* Action only.

    Object-level ``seq_Transform`` and every other SEQ property Action are
    intentionally invisible to this resolver.  Selecting an Armature therefore
    exports its remembered/current pose clip; selecting an Animation child
    exports exactly the Action referenced by that child marker.
    """
    if obj is None:
        return None, None
    if getattr(obj, "type", None) == "ARMATURE":
        return obj, _resolve_armature_pose_action(obj)

    # Blender-side resource marker created by seq_io.editor_structure:
    # Armature > Animation > <name>.anim_processed
    try:
        if bool(obj.get("wot_animation_resource", False)):
            container = getattr(obj, "parent", None)
            armature = getattr(container, "parent", None) if container is not None else None
            if armature is not None and getattr(armature, "type", None) == "ARMATURE":
                action = bpy.data.actions.get(str(obj.get("wot_animation_action_name", "") or ""))
                if _pose_action_matches_armature(armature, action):
                    _remember_animation_owner(armature, action)
                    return armature, action
    except Exception:
        pass
    return None, None


def can_export_animation_object(obj):
    armature, action = resolve_animation_export_target(obj)
    return bool(armature is not None and _pose_action_matches_armature(armature, action))


def build_export_spec(obj, filepath, *, packaging_auto=True, package_flag=None,
                      output_fps=None, write_model_reference=True, model_path=""):
    armature, action = resolve_animation_export_target(obj)
    if armature is None or action is None:
        raise ValueError(
            "Select an Armature with a real bone/pose animation, or select its "
            "Animation child resource. SEQ object transforms are not anim_processed sources."
        )
    if not _pose_action_matches_armature(armature, action):
        raise ValueError("The selected animation contains no pose-bone curves for this Armature")
    _remember_animation_owner(armature, action)
    obj = armature
    selected_flag = None if packaging_auto else int(package_flag)
    if selected_flag is not None and selected_flag not in (0, 1, 2, 3):
        raise ValueError("Invalid BigWorld animation packaging format")

    if output_fps is None:
        scene = bpy.context.scene
        base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
        selected_fps = float(scene.render.fps) / base
    else:
        selected_fps = float(output_fps)
    if not math.isfinite(selected_fps) or selected_fps <= 0.0:
        raise ValueError("Animation export FPS must be positive")

    selected_model = ""
    if write_model_reference:
        selected_model = normalize_resource_path(model_path) or model_path_from_armature(obj, action)
        if not selected_model:
            raise ValueError(
                "Model Reference is enabled but the model resource path is empty. "
                "Enter the model path or disable Model Reference."
            )

    final_path = str(filepath or "")
    if not final_path:
        raise ValueError("Animation export path is empty")
    low = final_path.lower()
    if low.endswith(".animation") and not low.endswith(".anim_processed"):
        raise ValueError(
            "This exporter writes the processed WoT container. Use a .anim_processed filename; "
            "raw .animation source files are a different container."
        )
    if not low.endswith(".anim_processed"):
        final_path += ".anim_processed"

    return AnimationExportSpec(
        obj=obj,
        action=action,
        filepath=final_path,
        packaging_auto=bool(packaging_auto),
        package_flag=selected_flag,
        output_fps=selected_fps,
        write_model_reference=bool(write_model_reference),
        model_path=selected_model,
    )


def _template_from_action_source(action, flag):
    source = str(action.get(PROP_SOURCE_PATH, "") or "") if action is not None else ""
    if source and os.path.isfile(source):
        try:
            data = open(source, "rb").read()
            template = template_from_bytes(data, source_description=source)
            if template.flag == flag:
                return template
        except Exception:
            pass

    meta = structural_template_metadata(action)
    if int(meta.get("template_flag", -1)) != int(flag):
        return None
    prologue = meta.get("prologue", b"")
    sparse_header = meta.get("sparse_header", b"")
    if len(prologue) != 27:
        return None
    if flag in (FLAG_SPARSE_FLOAT32, FLAG_SPARSE_QUANTIZED16) and len(sparse_header) != 28:
        return None
    return StructuralTemplate(
        flag=int(flag),
        prologue=bytes(prologue),
        reserved_u32=int(meta.get("reserved_u32", 0)) & 0xFFFFFFFF,
        sparse_header=bytes(sparse_header),
        sparse_source_stats=dict(meta.get("sparse_stats", {}) or {}),
        source_description="Action import metadata",
    )


def _peek_processed_stream(stream):
    """Read only the variable-length common header and return its flag."""
    def exact(size):
        data = stream.read(size)
        if len(data) != size:
            raise AnimFormatError("truncated animation template")
        return data

    exact(27)
    path_len = int.from_bytes(exact(4), "little")
    if path_len > 16 * 1024 * 1024:
        raise AnimFormatError("invalid model path length")
    exact(path_len)
    bone_count = int.from_bytes(exact(4), "little")
    if bone_count > 100000:
        raise AnimFormatError("invalid bone count")
    for _ in range(bone_count):
        length = int.from_bytes(exact(4), "little")
        if length > 1024 * 1024:
            raise AnimFormatError("invalid bone name length")
        exact(length)
    flag = int.from_bytes(exact(4), "little")
    exact(4)  # compiler/reserved field
    return flag


def _iter_loose_animation_files(top):
    if not os.path.isdir(top):
        return
    for root, dirs, files in os.walk(top):
        # Never recurse into the package directory as loose files.
        if os.path.basename(root).lower() == "packages":
            dirs[:] = []
            continue
        for name in files:
            if name.lower().endswith(".anim_processed"):
                yield os.path.join(root, name)


def _scan_game_for_template(flag):
    game_root = str(game_root_from_blender() or "").strip()
    if not game_root or not os.path.isdir(game_root):
        return None
    cache_key = (os.path.normcase(os.path.abspath(game_root)), int(flag))
    if cache_key in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[cache_key]

    # User-created res_mods overrides are small and should be checked before the
    # stock packages.  Do not walk the whole unpacked res tree until package
    # lookup fails, because that tree can contain hundreds of thousands of files.
    try:
        for path in _iter_loose_animation_files(os.path.join(game_root, "res_mods")):
            try:
                with open(path, "rb") as fh:
                    if _peek_processed_stream(fh) != flag:
                        continue
                with open(path, "rb") as fh:
                    data = fh.read()
                template = template_from_bytes(data, source_description=path)
                if template.flag == flag:
                    _TEMPLATE_CACHE[cache_key] = template
                    return template
            except Exception:
                continue
    except Exception:
        pass

    packages_dir = os.path.join(game_root, "res", "packages")
    if not os.path.isdir(packages_dir):
        return None

    for pkg_name in sorted(os.listdir(packages_dir)):
        if not pkg_name.lower().endswith(".pkg"):
            continue
        pkg_path = os.path.join(packages_dir, pkg_name)
        try:
            with zipfile.ZipFile(pkg_path, "r") as archive:
                candidates = [
                    info for info in archive.infolist()
                    if info.filename.lower().endswith(".anim_processed")
                ]
                for info in candidates:
                    try:
                        with archive.open(info, "r") as fh:
                            if _peek_processed_stream(fh) != flag:
                                continue
                        data = archive.read(info)
                        description = "%s :: %s" % (pkg_path, info.filename)
                        template = template_from_bytes(data, source_description=description)
                        if template.flag == flag:
                            _TEMPLATE_CACHE[cache_key] = template
                            return template
                    except Exception:
                        continue
        except Exception:
            continue

    # Unpacked development installs may store processed resources directly
    # under res/.  This is deliberately the last and potentially expensive path.
    try:
        for path in _iter_loose_animation_files(os.path.join(game_root, "res")):
            try:
                with open(path, "rb") as fh:
                    if _peek_processed_stream(fh) != flag:
                        continue
                with open(path, "rb") as fh:
                    data = fh.read()
                template = template_from_bytes(data, source_description=path)
                if template.flag == flag:
                    _TEMPLATE_CACHE[cache_key] = template
                    return template
            except Exception:
                continue
    except Exception:
        pass
    return None


def _resolve_structural_template_for_flag(spec, flag):
    flag = int(flag)
    template = _template_from_action_source(spec.action, flag)
    if template is not None:
        return template
    template = _scan_game_for_template(flag)
    if template is not None:
        return template
    info = packaging_info(flag)
    name = info["name"] if info else str(flag)
    raise ValueError(
        "A game-compatible structural template for '%s' was not found. "
        "Import an existing .anim_processed of this package type once, or set the WoT game path "
        "so the exporter can take the exact compiler prologue/header from res/packages."
        % name
    )


def _resolve_structural_template(spec):
    if spec.package_flag is None:
        raise ValueError("Automatic Packaging has not selected a package yet")
    return _resolve_structural_template_for_flag(spec, spec.package_flag)


def _ordered_bone_names(obj, action):
    # The original file's explicit bone table is authoritative.  This repairs
    # Actions imported by older addon builds that did not store bone order and
    # would otherwise append every helper / *_BlendBone from the Armature.
    recovered = recover_source_file_metadata(action)
    recovered_names = [str(v) for v in recovered.get("bone_names", []) if str(v)]
    meta = structural_template_metadata(action)
    stored = recovered_names or [str(v) for v in meta.get("bone_names", []) if str(v)]
    pose_names = {bone.name for bone in obj.pose.bones}
    if stored:
        missing = [name for name in stored if name not in pose_names]
        if missing:
            preview = ", ".join(missing[:8])
            if len(missing) > 8:
                preview += ", ..."
            raise ValueError(
                "The imported animation contains bones that are missing from the selected Armature: %s"
                % preview
            )
        # Imported .anim_processed files have an explicit skeleton table.
        # Preserve it EXACTLY.  Blender helper/deformation bones (Scene Root,
        # *_BlendBone, etc.) are part of the imported Armature but were never
        # channels in the source animation and must not be appended here.
        return list(stored)
    return [bone.name for bone in obj.data.bones]


def _rest_local_matrix(pbone):
    if pbone.parent:
        return pbone.parent.bone.matrix_local.inverted() @ pbone.bone.matrix_local
    return pbone.bone.matrix_local.copy()


def _action_float(action, key, default=0.0):
    try:
        value = float(action.get(key, default))
        return value if math.isfinite(value) else float(default)
    except Exception:
        return float(default)


def _action_int(action, key, default=0):
    try:
        return int(action.get(key, default))
    except Exception:
        return int(default)


def _sample_animation(obj, action, output_fps):
    scene = bpy.context.scene
    scene_fps_base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
    scene_fps = float(scene.render.fps) / scene_fps_base
    if not math.isfinite(scene_fps) or scene_fps <= 0.0:
        raise ValueError("Scene FPS must be positive")

    # Imported curves live on the Blender timeline that existed at import time.
    # Export FPS is an independent user choice.  A 30 Hz source imported into a
    # 24 FPS scene may validly be exported at 24, 30, or another requested rate.
    editor_fps = _action_float(action, PROP_EDITOR_FPS, scene_fps)
    if editor_fps <= 0.0:
        editor_fps = scene_fps
    output_fps = float(output_fps)
    if not math.isfinite(output_fps) or output_fps <= 0.0:
        raise ValueError("Animation export FPS must be positive")

    # Only skeletal pose curves define anim_processed timing.  Object-level
    # seq_Transform keys may coexist on the same Armature in Blender, but they
    # must never extend, shorten or otherwise influence the exported clip.
    pose_range = _pose_curve_frame_range(action)
    if pose_range is None:
        raise ValueError("The selected Action has no pose-bone keyframes to export")
    start_f = float(pose_range[0])
    end_f = float(pose_range[1])
    try:
        # SEQ editor mirrors the NLA placement onto Action.frame_start/end
        # for user-facing shading only. Do not bake that placement into the
        # compiled .anim_processed resource's local keyframe duration.
        if (bool(getattr(action, "use_frame_range", False)) and
                not bool(action.get("_wot_seq_action_range_is_nla_preview", False))):
            manual_start = float(getattr(action, "frame_start", start_f))
            manual_end = float(getattr(action, "frame_end", end_f))
            start_f = min(start_f, manual_start)
            end_f = max(end_f, manual_end)
    except Exception:
        pass
    if not math.isfinite(start_f) or not math.isfinite(end_f):
        raise ValueError("Action frame range is invalid")
    if end_f < start_f:
        start_f, end_f = end_f, start_f

    # Importer initializes Scene End to ceil(source_duration * editor_fps).
    # Keep the precise Action end for untouched round-trips, but if the user
    # explicitly extends the timeline End beyond that imported baseline, treat
    # the new Scene End as part of the authored animation duration even when
    # the added tail contains only a held pose or its last key is not on every
    # source bone.
    try:
        imported_precise_end = _action_float(
            action,
            "bw_anim_editor_import_end_frame",
            _action_float(action, "bw_anim_duration", 0.0) * editor_fps,
        )
        imported_scene_end = _action_int(
            action,
            "bw_anim_editor_import_scene_end",
            int(math.ceil(imported_precise_end)),
        )
        current_scene_end = int(getattr(scene, "frame_end", imported_scene_end))
        # The .seq owns its own global Scene range. Extending SEQ Start/End
        # must not silently extend the compiled anim_processed source: its
        # authored NLA strip is the independent playback lifetime.
        if (current_scene_end > imported_scene_end and
                not bool(action.get('wot_seq_model_animation', False))):
            end_f = max(end_f, float(current_scene_end))
    except Exception:
        pass

    duration_seconds = max(0.0, (end_f - start_f) / editor_fps)
    frame_count = max(1, int(round(duration_seconds * output_fps)) + 1)

    bone_names = _ordered_bone_names(obj, action)
    if not bone_names:
        raise ValueError("The Armature has no animation bones")

    samples = [[] for _ in bone_names]
    previous_quats = [None for _ in bone_names]
    original_frame = int(scene.frame_current)
    original_subframe = float(getattr(scene, "frame_subframe", 0.0) or 0.0)
    obj.animation_data_create()
    original_action = obj.animation_data.action
    nla_states = []
    try:
        for track in getattr(obj.animation_data, "nla_tracks", ()):
            nla_states.append((track, bool(getattr(track, "mute", False)), bool(getattr(track, "is_solo", False))))
    except Exception:
        nla_states = []

    try:
        # Export is a pose-only bake.  Mute every NLA track on this Armature
        # while sampling so seq_Transform, preview strips or another pose clip
        # cannot leak into the selected anim_processed resource.
        for track, _mute, _solo in nla_states:
            try:
                track.mute = True
                track.is_solo = False
            except Exception:
                pass
        # A model can expose several Armature/Animation child resources. The
        # selected marker may not be the currently active pose Action, so make
        # the requested Action active only for deterministic sampling. The
        # independent .SEQ transform remains in its NLA track.
        if original_action != action:
            obj.animation_data.action = action
            try:
                bpy.context.view_layer.update()
            except Exception:
                pass
        for sample_index in range(frame_count):
            time_value = float(sample_index) / output_fps if output_fps > 0.0 else 0.0
            editor_frame = start_f + time_value * editor_fps

            # Floating/sub-frame evaluation is essential when source_fps and
            # editor_fps differ. Blender's F-curves are evaluated at the exact
            # source time rather than being rounded to an editor frame.
            frame_floor = math.floor(editor_frame)
            subframe = float(editor_frame - frame_floor)
            scene.frame_set(int(frame_floor), subframe=subframe)
            try:
                bpy.context.view_layer.update()
            except Exception:
                pass

            for bidx, name in enumerate(bone_names):
                pbone = obj.pose.bones.get(name)
                if pbone is None:
                    raise ValueError("Source animation bone is missing from Armature: %s" % name)
                rest_local = _rest_local_matrix(pbone)
                # Exact inverse of importer.py:
                #   matrix_basis = rest_local^-1 @ (C @ file_matrix @ C)
                blender_local = rest_local @ pbone.matrix_basis
                file_matrix = _C_CONV @ blender_local @ _C_CONV
                loc, quat, scale = file_matrix.decompose()
                quat.normalize()
                q = (float(quat.x), float(quat.y), float(quat.z), float(quat.w))
                prev = previous_quats[bidx]
                if prev is not None and sum(a * b for a, b in zip(prev, q)) < 0.0:
                    q = tuple(-v for v in q)
                previous_quats[bidx] = q
                samples[bidx].append((
                    (float(loc.x), float(loc.y), float(loc.z)),
                    q,
                    (float(scale.x), float(scale.y), float(scale.z)),
                ))
    finally:
        for track, mute_state, solo_state in nla_states:
            try:
                track.mute = mute_state
                track.is_solo = solo_state
            except Exception:
                pass
        try:
            obj.animation_data.action = original_action
        except Exception:
            pass
        scene.frame_set(original_frame, subframe=original_subframe)
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass

    return SampledAnimation(
        bone_names=bone_names,
        fps=output_fps,
        frame_start=0,
        frame_end=frame_count - 1,
        samples_by_bone=samples,
    )

def _quat_slerp_xyzw(a, b, alpha):
    ax, ay, az, aw = (float(v) for v in a)
    bx, by, bz, bw = (float(v) for v in b)
    dot = ax*bx + ay*by + az*bz + aw*bw
    if dot < 0.0:
        bx, by, bz, bw = -bx, -by, -bz, -bw
        dot = -dot
    dot = max(-1.0, min(1.0, dot))
    if dot > 0.9995:
        x = ax + (bx-ax)*alpha
        y = ay + (by-ay)*alpha
        z = az + (bz-az)*alpha
        w = aw + (bw-aw)*alpha
        length = math.sqrt(x*x+y*y+z*z+w*w) or 1.0
        return (x/length, y/length, z/length, w/length)
    theta = math.acos(dot)
    sin_theta = math.sin(theta)
    if abs(sin_theta) <= 1.0e-12:
        return (ax, ay, az, aw)
    a_w = math.sin((1.0-alpha)*theta)/sin_theta
    b_w = math.sin(alpha*theta)/sin_theta
    return (ax*a_w+bx*b_w, ay*a_w+by*b_w, az*a_w+bz*b_w, aw*a_w+bw*b_w)


def _track_value_at_time(track, time_value, default, kind):
    if not track:
        return default
    if len(track) == 1:
        return track[0][1]
    if time_value <= float(track[0][0]):
        return track[0][1]
    if time_value >= float(track[-1][0]):
        return track[-1][1]
    for index in range(1, len(track)):
        t1 = float(track[index][0])
        if time_value <= t1 + 1.0e-8:
            t0 = float(track[index-1][0])
            v0 = track[index-1][1]
            v1 = track[index][1]
            if abs(time_value - t0) <= 1.0e-6:
                return v0
            if abs(time_value - t1) <= 1.0e-6:
                return v1
            if t1 <= t0 + 1.0e-12:
                return v1
            alpha = max(0.0, min(1.0, (float(time_value)-t0)/(t1-t0)))
            if kind == 'rot':
                return _quat_slerp_xyzw(v0, v1, alpha)
            return tuple(float(a)+(float(b)-float(a))*alpha for a,b in zip(v0,v1))
    return track[-1][1]

def _validate_sample_roundtrip(parsed, sampled, flag):
    quant_tol = max_quantization_error(parsed.bounds) + 2.0e-5 if parsed.bounds else 2.0e-5
    tolerance = quant_tol if flag in (FLAG_DENSE_QUANTIZED16, FLAG_SPARSE_QUANTIZED16) else 2.5e-5

    for bidx, name in enumerate(sampled.bone_names):
        tracks = parsed.tracks.get(name)
        if tracks is None:
            raise AnimFormatError("round-trip validation lost bone track: %s" % name)
        for fidx, (pos, rot, scale) in enumerate(sampled.samples_by_bone[bidx]):
            t = float(fidx) / sampled.fps
            got_pos = _track_value_at_time(tracks["pos"], t, (0.0, 0.0, 0.0), "pos")
            got_rot = _track_value_at_time(tracks["rot"], t, (0.0, 0.0, 0.0, 1.0), "rot")
            got_scale = _track_value_at_time(tracks["scale"], t, (1.0, 1.0, 1.0), "scale")
            for expected, got, label in ((pos, got_pos, "position"), (rot, got_rot, "rotation"), (scale, got_scale, "scale")):
                for component, (a, b) in enumerate(zip(expected, got)):
                    if abs(float(a) - float(b)) > tolerance:
                        raise AnimFormatError(
                            "round-trip %s mismatch bone=%s frame=%d component=%d expected=%r got=%r tol=%g"
                            % (label, name, fidx, component, a, b, tolerance)
                        )


def _atomic_write(path, data):
    directory = os.path.dirname(os.path.abspath(path)) or os.getcwd()
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".wot_anim_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except Exception:
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
        raise


def commit_export_metadata(spec):
    update_export_metadata(
        spec.action,
        filepath=spec.filepath,
        resource_path="",
        package_flag=spec.package_flag,
        model_path=spec.model_path,
        write_model_reference=spec.write_model_reference,
    )


def _serialize_validated_candidate(spec, sampled, model_ref, flag):
    """Build and fully validate one package candidate."""
    flag = int(flag)
    if flag not in (0, 1, 2, 3):
        raise ValueError("Invalid BigWorld animation package flag: %r" % (flag,))

    template = _resolve_structural_template_for_flag(spec, flag)
    data = serialize_processed(
        template,
        model_ref,
        sampled.bone_names,
        flag,
        sampled.fps,
        sampled.samples_by_bone,
    )
    parsed = validate_generated_bytes(
        data,
        expected_flag=flag,
        expected_model_path=model_ref,
        expected_bones=sampled.bone_names,
        expected_frame_count=sampled.frame_count,
        expected_fps=sampled.fps,
    )
    _validate_sample_roundtrip(parsed, sampled, flag)
    return data, template


def _choose_smallest_auto_candidate(spec, sampled, model_ref):
    """Encode all four formats and select the smallest validated final file."""
    candidates = []
    failures = []
    for priority, flag in enumerate(AUTO_EXPORT_FLAGS):
        try:
            data, template = _serialize_validated_candidate(spec, sampled, model_ref, flag)
            candidates.append((len(data), priority, flag, data, template))
        except Exception as exc:
            info = packaging_info(flag)
            name = info["name"] if info else str(flag)
            failures.append("%s: %s" % (name, exc))

    if not candidates:
        detail = "; ".join(failures) if failures else "no package candidate could be built"
        raise ValueError(
            "Automatic Packaging could not build any valid animation: %s" % detail
        )

    candidates.sort(key=lambda item: (item[0], item[1]))
    size, _priority, flag, data, template = candidates[0]

    summary = []
    for candidate_size, _p, candidate_flag, _data, _template in sorted(
        candidates, key=lambda item: item[2]
    ):
        info = packaging_info(candidate_flag)
        summary.append(
            "%s=%d" % (info["name"] if info else str(candidate_flag), candidate_size)
        )
    print(
        "[ANIMATION EXPORT AUTO] %s -> selected %s (%d bytes)"
        % (
            ", ".join(summary),
            (packaging_info(flag) or {}).get("name", str(flag)),
            size,
        )
    )
    if failures:
        print("[ANIMATION EXPORT AUTO] skipped candidates: %s" % "; ".join(failures))
    return int(flag), data, template


def export_bw_animation(obj, filepath, *, packaging_auto=True, package_flag=None,
                        output_fps=None, write_model_reference=True, model_path=""):
    spec = build_export_spec(
        obj,
        filepath,
        packaging_auto=packaging_auto,
        package_flag=package_flag,
        output_fps=output_fps,
        write_model_reference=write_model_reference,
        model_path=model_path,
    )
    sampled = _sample_animation(spec.obj, spec.action, spec.output_fps)
    model_ref = spec.model_path if spec.write_model_reference else ""

    if spec.packaging_auto:
        chosen_flag, data, template = _choose_smallest_auto_candidate(
            spec, sampled, model_ref
        )
        spec.package_flag = int(chosen_flag)
    else:
        data, template = _serialize_validated_candidate(
            spec, sampled, model_ref, int(spec.package_flag)
        )

    _atomic_write(spec.filepath, data)
    commit_export_metadata(spec)
    try:
        spec.action["bw_anim_duration"] = float(sampled.duration)
        spec.action["bw_anim_export_fps"] = float(sampled.fps)
        spec.action["bw_anim_export_frame_start"] = int(sampled.frame_start)
        spec.action["bw_anim_export_frame_end"] = int(sampled.frame_end)
        spec.action["bw_anim_export_template"] = str(
            template.source_description or "Action metadata"
        )
        spec.action["bw_anim_auto_selected_flag"] = (
            int(spec.package_flag) if spec.packaging_auto else -1
        )
        spec.action["bw_anim_auto_selected_bytes"] = (
            int(len(data)) if spec.packaging_auto else 0
        )
    except Exception:
        pass

    print(
        "[ANIMATION EXPORT] %s | package=%s | bones=%d | frames=%d | fps=%.6g | bytes=%d | template=%s"
        % (
            spec.filepath,
            spec.package_name,
            len(sampled.bone_names),
            sampled.frame_count,
            sampled.fps,
            len(data),
            template.source_description or "Action metadata",
        )
    )
    return spec.filepath
