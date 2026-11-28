# -*- coding: utf-8 -*-
"""Import/preview side of WoT spline segmented chassis tracks."""

from __future__ import annotations

import json
import math
import os
import re
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET

import bpy
from mathutils import Matrix, Vector

from ..common.XmlUnpacker import XmlUnpacker
from ..import_bw_primitives_textured import load_bw_primitive_textured
from .data import init_curve_settings, store_import_snapshot


def _text(node, path, default=""):
    if node is None:
        return default
    value = node.findtext(path)
    return str(value).strip() if value is not None else default


def _as_float(node, path, default=0.0):
    try:
        return float(_text(node, path, str(default)))
    except Exception:
        return float(default)


def _as_int(node, path, default=0):
    try:
        return int(_text(node, path, str(default)))
    except Exception:
        return int(default)


def _as_bool(node, path, default=True):
    raw = _text(node, path, "true" if default else "false").lower()
    return raw in ("1", "true", "yes", "on")


def _segment_model_set(node):
    return {
        "segmentModelLeft": _text(node, "segmentModelLeft"),
        "segmentModelRight": _text(node, "segmentModelRight"),
        "segment2ModelLeft": _text(node, "segment2ModelLeft"),
        "segment2ModelRight": _text(node, "segment2ModelRight"),
    }


def _parse_track_pair(node, fallback_idx=0):
    if node is None:
        return None
    defaults = _segment_model_set(node)
    model_sets = {"default": defaults}
    sets_node = node.find("modelSets")
    if sets_node is not None:
        for set_node in list(sets_node):
            model_sets[str(set_node.tag)] = _segment_model_set(set_node)
    return {
        "track_pair_idx": _as_int(node, "trackPairIdx", fallback_idx),
        "left_track": _text(node, "left"),
        "right_track": _text(node, "right"),
        "segment_length": _as_float(node, "segmentLength", 0.0),
        "segment_offset": _as_float(node, "segmentOffset", 0.0),
        "segment2_offset": _as_float(node, "segment2Offset", 0.0),
        "segment2_offset_present": node.find("segment2Offset") is not None,
        "atlas_u_tiles": _as_int(node, "atlas/UTiles", 1),
        "atlas_v_tiles": _as_int(node, "atlas/VTiles", 1),
        "cast_shadows": _as_bool(node, "castShadows", True),
        "model_sets": model_sets,
    }


def parse_chassis_spline_desc(chassis_node):
    spline = chassis_node.find("splineDesc") if chassis_node is not None else None
    if spline is None:
        return []
    pairs = []
    pair_nodes = [n for n in list(spline) if str(n.tag) == "trackPair"]
    if pair_nodes:
        for seq_idx, pair_node in enumerate(pair_nodes):
            parsed = _parse_track_pair(pair_node, seq_idx)
            if parsed is not None:
                pairs.append(parsed)
    else:
        parsed = _parse_track_pair(spline, 0)
        if parsed is not None:
            pairs.append(parsed)
    pairs.sort(key=lambda p: int(p.get("track_pair_idx", 0)))
    return pairs


def select_segment_models(pair, skin):
    sets = pair.get("model_sets") or {}
    skin = str(skin or "default")
    chosen = sets.get(skin) if skin != "default" else None
    if not isinstance(chosen, dict):
        chosen = sets.get("default") or {}
    return {
        "segmentModelLeft": str(chosen.get("segmentModelLeft") or ""),
        "segmentModelRight": str(chosen.get("segmentModelRight") or ""),
        "segment2ModelLeft": str(chosen.get("segment2ModelLeft") or ""),
        "segment2ModelRight": str(chosen.get("segment2ModelRight") or ""),
    }


def _read_xml_resource(path):
    raw = Path(path).read_bytes()
    if raw.lstrip().startswith(b"<"):
        return ET.fromstring(raw)
    return XmlUnpacker().read(BytesIO(raw))


def _float_vector(text):
    if not text:
        return []
    return [float(v) for v in str(text).strip().replace(",", " ").split()]


def _matrix4x4_transposed(text):
    values = _float_vector(text)
    if len(values) < 16:
        raise ValueError("Track matrix does not contain 16 floats")
    return Matrix((values[0:4], values[4:8], values[8:12], values[12:16])).transposed()


def _track_point_bone_name(node_name):
    name = str(node_name or "").strip()
    match = re.match(r"^(.*?)_loc\d+$", name, re.IGNORECASE)
    return str(match.group(1)).strip() if match else ""


def _track_curve_points(track_root):
    visual_scene = track_root.find("library_visual_scenes/visual_scene")
    if visual_scene is None:
        raise ValueError(".track has no library_visual_scenes/visual_scene")

    points, point_bones, point_names = [], [], []
    to_invert = False
    if track_root.find("asset") is not None:
        meter = _as_float(track_root, "asset/unit/meter", 1.0)
        root_matrix_node = visual_scene.find("node/matrix")
        root_matrix = Matrix.Identity(4) if root_matrix_node is None or not root_matrix_node.text else meter * _matrix4x4_transposed(root_matrix_node.text)
        for node in visual_scene.findall("node/node"):
            matrix_node = node.find("matrix")
            if matrix_node is None or not matrix_node.text:
                continue
            matrix4x4 = _matrix4x4_transposed(matrix_node.text) @ root_matrix
            row = matrix4x4[3]
            points.append(Vector((row.x, -row.z, row.y)))
            name = str(node.findtext("name") or "")
            point_names.append(name)
            point_bones.append(_track_point_bone_name(name))
    else:
        for node in visual_scene.findall("node/node"):
            raw = _float_vector(node.findtext("position"))
            if len(raw) < 3:
                continue
            points.append(Vector((raw[0], raw[2], raw[1])))
            name = str(node.findtext("name") or "")
            point_names.append(name)
            point_bones.append(_track_point_bone_name(name))

    if len(points) >= 2:
        delta = points[0] - points[1]
        if delta.y < 0.0 or delta.z < 0.0:
            to_invert = True
    if len(points) < 2:
        raise ValueError(".track contains fewer than two spline points")
    return points, point_bones, point_names, to_invert


def _resolve_resource(finder, internal_path, import_context):
    internal_path = str(internal_path or "").replace("\\", "/").strip()
    if not internal_path:
        return None
    found = finder.find(
        target_file=internal_path,
        base_dir="",
        internal_path=internal_path,
        context_pkg=(import_context or {}).get("last_pkg"),
    )
    if found and getattr(finder, "last_found_pkg", None):
        import_context["last_pkg"] = finder.last_found_pkg
    return found


def rebind_curve_points_to_chassis_bones(curve_obj, chassis_obj, point_bones):
    """Rebuild WoT .track point -> chassis bone hooks for one spline."""
    if curve_obj is None:
        return 0, len(point_bones or ())
    for modifier in list(curve_obj.modifiers):
        if modifier.type == 'HOOK' and modifier.name.startswith('WoT Track Bone'):
            curve_obj.modifiers.remove(modifier)

    if chassis_obj is None or chassis_obj.type != "ARMATURE":
        return 0, len(point_bones or ())
    pose_bones = getattr(getattr(chassis_obj, "pose", None), "bones", None)
    if pose_bones is None:
        return 0, len(point_bones or ())

    by_bone, unresolved = {}, 0
    for point_index, bone_name in enumerate(point_bones or ()):
        bone_name = str(bone_name or "").strip()
        if not bone_name or pose_bones.get(bone_name) is None:
            unresolved += 1
            continue
        by_bone.setdefault(bone_name, []).append(int(point_index))

    bound = 0
    for bone_name, indices in by_bone.items():
        pose_bone = pose_bones.get(bone_name)
        for chunk_no, offset in enumerate(range(0, len(indices), 64)):
            chunk = indices[offset:offset + 64]
            modifier = curve_obj.modifiers.new(
                "WoT Track Bone %s%s" % (bone_name, "" if chunk_no == 0 else " %d" % (chunk_no + 1)),
                "HOOK",
            )
            modifier.object = chassis_obj
            modifier.subtarget = bone_name
            modifier.strength = 1.0
            modifier.falloff_type = "NONE"
            modifier.vertex_indices_set(chunk)
            target_rest_world = chassis_obj.matrix_world @ pose_bone.matrix.copy()
            try:
                modifier.matrix_inverse = target_rest_world.inverted() @ curve_obj.matrix_world
            except Exception:
                pass
            bound += len(chunk)
    curve_obj["wot_track_bound_points"] = int(bound)
    curve_obj["wot_track_unbound_points"] = int(unresolved)
    return bound, unresolved


def _bind_curve_points_to_chassis_bones(curve_obj, chassis_obj, point_bones):
    # Compatibility alias used by older code.
    return rebind_curve_points_to_chassis_bones(curve_obj, chassis_obj, point_bones)

def _new_curve_object(collection, chassis_obj, pair, side, points, point_bones, point_names, models, skin):
    pair_idx = int(pair.get("track_pair_idx", 0))
    data_name = "WoT_TrackSpline_P%d_%s" % (pair_idx, side)
    curve_data = bpy.data.curves.new(data_name, "CURVE")
    curve_data.dimensions = "3D"
    curve_data.resolution_u = 1
    spline = curve_data.splines.new("NURBS")
    spline.points.add(len(points) - 1)
    flat = []
    for point in points:
        flat.extend((float(point.x), float(point.y), float(point.z), 0.01))
    spline.points.foreach_set("co", flat)
    spline.use_cyclic_u = True
    spline.order_u = 2

    curve_obj = bpy.data.objects.new(data_name, curve_data)
    collection.objects.link(curve_obj)
    curve_obj.parent = chassis_obj
    curve_obj.matrix_parent_inverse = Matrix.Identity(4)
    curve_obj.matrix_basis = Matrix.Identity(4)
    curve_obj.hide_render = True
    curve_obj["wot_track_spline_helper"] = True
    curve_obj["wot_track_pair_idx"] = pair_idx
    curve_obj["wot_track_side"] = str(side)
    curve_obj["wot_track_point_bones_json"] = json.dumps(list(point_bones))
    curve_obj["wot_track_point_names_json"] = json.dumps(list(point_names))
    init_curve_settings(curve_obj, pair, side, models, skin)

    bound, unresolved = _bind_curve_points_to_chassis_bones(curve_obj, chassis_obj, point_bones)
    curve_obj["wot_track_bound_points"] = int(bound)
    curve_obj["wot_track_unbound_points"] = int(unresolved)
    try:
        curve_obj.hide_set(True)
    except Exception:
        pass
    return curve_obj


def _copy_segment_template(collection, template_objects):
    result = []
    for src in template_objects:
        dup = src.copy()
        dup.data = src.data  # linked mesh data = one real segment resource
        # Object.copy also copies modifiers; preview modifiers are rebuilt below.
        for mod in list(dup.modifiers):
            dup.modifiers.remove(mod)
        collection.objects.link(dup)
        result.append(dup)
    return result


def _import_segment_meshes(collection, chassis_obj, finder, import_context, segment_model, curve_obj,
                           segment_length, phase_offset, pair_idx, side, segment_slot, to_invert,
                           track_resource, resource_cache):
    cache_key = str(segment_model).replace("\\", "/")
    found_model = _resolve_resource(finder, segment_model, import_context)
    if not found_model:
        raise RuntimeError("Segment model not found: %s" % segment_model)

    if cache_key in resource_cache:
        meshes = _copy_segment_template(collection, resource_cache[cache_key])
    else:
        before = set(collection.objects)
        result = load_bw_primitive_textured(
            collection, Path(found_model), import_empty=False, finder=finder,
            context=import_context, isolate_materials=True,
        )
        if "CANCELLED" in result:
            raise RuntimeError("Segment model import failed: %s" % segment_model)
        new_objects = [obj for obj in list(collection.objects) if obj not in before]
        meshes = [obj for obj in new_objects if obj.type == "MESH"]
        for obj in new_objects:
            if obj.type != "MESH":
                try:
                    bpy.data.objects.remove(obj, do_unlink=True)
                except Exception:
                    pass
        if not meshes:
            raise RuntimeError("Segment model contains no importable mesh: %s" % segment_model)
        resource_cache[cache_key] = list(meshes)

    for mesh_obj in meshes:
        for modifier in list(mesh_obj.modifiers):
            if modifier.type == "ARMATURE":
                mesh_obj.modifiers.remove(modifier)
        mesh_obj.vertex_groups.clear()
        mesh_obj.parent = chassis_obj
        mesh_obj.matrix_parent_inverse = Matrix.Identity(4)
        mesh_obj.location = (0.0, float(phase_offset), 0.0)
        mesh_obj.rotation_euler = (0.0, math.pi if to_invert else 0.0, math.pi)
        mesh_obj.scale = (1.0, 1.0, 1.0)
        mesh_obj.lock_rotation = (True, True, True)

        source_name = re.sub(r"\.\d{3}$", "", mesh_obj.name)
        mesh_obj["wot_segment_source_name"] = source_name
        mesh_obj.name = "trackSegment_P%d_%s_S%d_%s" % (int(pair_idx), side, int(segment_slot), source_name)
        mesh_obj["wot_segmented_track"] = True
        mesh_obj["wot_track_pair_idx"] = int(pair_idx)
        mesh_obj["wot_track_side"] = str(side)
        mesh_obj["wot_track_segment_slot"] = int(segment_slot)
        mesh_obj["wot_track_curve"] = curve_obj.name
        mesh_obj["wot_track_resource"] = str(track_resource)
        mesh_obj["wot_segment_model_resource"] = str(segment_model)
        mesh_obj["wot_segment_model_source_path"] = os.path.abspath(str(found_model))
        mesh_obj["wot_segment_length"] = float(segment_length)
        mesh_obj["wot_segment_phase_offset"] = float(phase_offset)
        mesh_obj["wot_preview_base_location"] = [float(v) for v in mesh_obj.location]
        mesh_obj["wot_preview_base_rotation"] = [float(v) for v in mesh_obj.rotation_euler]
        mesh_obj["wot_preview_base_scale"] = [float(v) for v in mesh_obj.scale]
        mesh_obj["wot_export_resource_enabled"] = True

        array_mod = mesh_obj.modifiers.new("WoT Track Segments", "ARRAY")
        array_mod.fit_type = "FIT_CURVE"
        array_mod.curve = curve_obj
        array_mod.use_relative_offset = False
        array_mod.use_constant_offset = True
        array_mod.constant_offset_displace = (0.0, float(segment_length), 0.0)
        curve_mod = mesh_obj.modifiers.new("WoT Track Spline", "CURVE")
        curve_mod.object = curve_obj
        curve_mod.deform_axis = "NEG_Y"
    return meshes


_OLD_TRACK_NAME_PREFIXES = (
    "track_l", "track_r", "track-l", "track-r", "trackleft", "trackright",
    "pasted__r", "polysurfaceshape", "tmp_trackshape", "pasted__track_", "lod0chassis01tracks",
)


def _looks_like_original_track_mesh(obj):
    if obj is None or obj.type != "MESH" or obj.get("wot_segmented_track", False):
        return False
    name = re.sub(r"\.\d{3}$", "", str(obj.name or "")).lower()
    if name.startswith(_OLD_TRACK_NAME_PREFIXES):
        return True
    if re.search(r"(^|[_\-.])track[_\-.]?[lr]([_\-.]|$)", name):
        return True
    if "chassis" in name and "track" in name:
        return True
    for slot in obj.material_slots:
        mat = slot.material
        if mat is None:
            continue
        try:
            fx = str(getattr(mat, "BigWorld_Shader_Path", "") or "").lower()
        except Exception:
            fx = ""
        if "pbs_tank_tracks" in fx:
            return True
    return False


def _cleanup_created(objects):
    for obj in reversed(list(objects)):
        try:
            if obj is not None and obj.name in bpy.data.objects:
                data = obj.data if obj.type == "CURVE" else None
                bpy.data.objects.remove(obj, do_unlink=True)
                if data is not None and data.users == 0:
                    bpy.data.curves.remove(data)
        except Exception:
            pass


def build_segmented_chassis_tracks(collection, chassis_obj, spline_pairs, skin, finder, import_context):
    if chassis_obj is None or chassis_obj.type != "ARMATURE":
        return False, "Chassis armature is missing"
    pairs = list(spline_pairs or [])
    if not pairs:
        return False, "This chassis has no splineDesc"

    original_meshes = [obj for obj in list(chassis_obj.children) if obj.type == "MESH"]
    created, built_sides, resource_cache = [], 0, {}
    try:
        for pair in pairs:
            pair_idx = int(pair.get("track_pair_idx", 0))
            segment_length = float(pair.get("segment_length", 0.0) or 0.0)
            if segment_length <= 0.0:
                raise RuntimeError("Invalid segmentLength for trackPair %d" % pair_idx)
            models = select_segment_models(pair, skin)
            for side, track_key, model_key, model2_key in (
                ("L", "left_track", "segmentModelLeft", "segment2ModelLeft"),
                ("R", "right_track", "segmentModelRight", "segment2ModelRight"),
            ):
                track_resource = str(pair.get(track_key) or "")
                segment_model = str(models.get(model_key) or "")
                if not track_resource or not segment_model:
                    raise RuntimeError("trackPair %d %s is missing .track or segment model" % (pair_idx, side))
                track_path = _resolve_resource(finder, track_resource, import_context)
                if not track_path:
                    raise RuntimeError("Track spline not found: %s" % track_resource)
                track_root = _read_xml_resource(track_path)
                points, point_bones, point_names, to_invert = _track_curve_points(track_root)
                curve_obj = _new_curve_object(collection, chassis_obj, pair, side, points, point_bones, point_names, models, skin)
                curve_obj["wot_track_source_path"] = os.path.abspath(str(track_path))
                curve_obj["wot_track_to_invert"] = bool(to_invert)
                created.append(curve_obj)

                first = _import_segment_meshes(
                    collection, chassis_obj, finder, import_context, segment_model, curve_obj,
                    segment_length, float(pair.get("segment_offset", 0.0) or 0.0), pair_idx,
                    side, 1, to_invert, track_resource, resource_cache,
                )
                created.extend(first)
                segment2_model = str(models.get(model2_key) or "")
                if segment2_model:
                    phase2 = float(pair.get("segment2_offset", 0.0) or 0.0) if pair.get("segment2_offset_present", False) else segment_length * 0.5
                    second = _import_segment_meshes(
                        collection, chassis_obj, finder, import_context, segment2_model, curve_obj,
                        segment_length, phase2, pair_idx, side, 2, to_invert, track_resource, resource_cache,
                    )
                    created.extend(second)
                built_sides += 1

        if built_sides < 2:
            raise RuntimeError("No complete left/right segmented track pair was built")

        # Keep the original/simple chassis track meshes as export/fallback data.
        # Only hide them in Blender while segmented preview is active.
        hidden = 0
        for obj in original_meshes:
            if not _looks_like_original_track_mesh(obj):
                continue
            obj["wot_segmented_simple_track"] = True
            obj["wot_segmented_prev_hide_render"] = bool(obj.hide_render)
            obj.hide_render = True
            try:
                obj.hide_set(True)
            except Exception:
                pass
            hidden += 1

        chassis_obj["wot_segmented_chassis"] = True
        chassis_obj["wot_segmented_track_pairs"] = len(pairs)
        chassis_obj["wot_segmented_initial_pair_indices_json"] = json.dumps(sorted({int(p.get("track_pair_idx", 0)) for p in pairs}))
        chassis_obj["wot_segmented_static_tracks_hidden"] = hidden
        chassis_obj["wot_active_track_curve"] = created[0].name if created and created[0].type == 'CURVE' else ""
        chassis_obj["wot_export_model_enabled"] = True
        chassis_obj["wot_export_xml_enabled"] = True

        # PhysicalTrack is a third, XML-driven representation.  Import it only
        # after the proven .track/SplineTrack editor is fully built, and never
        # fail the spline import if a vehicle has an unusual physicalTracks
        # section.  The two editors intentionally use separate Blender objects.
        physical_message = ''
        try:
            from .physical import build_physical_tracks_from_vehicle_xml
            _physical_count, physical_message = build_physical_tracks_from_vehicle_xml(
                collection=collection,
                chassis=chassis_obj,
                finder=finder,
                import_context=import_context,
            )
        except Exception as physical_exc:
            physical_message = 'PhysicalTrack import warning: %s' % physical_exc
            print('[WoT Physical Track] %s' % physical_message)

        store_import_snapshot(chassis_obj)
        message = "Segmented tracks: %d pair(s), %d simple track mesh(es) hidden" % (len(pairs), hidden)
        if physical_message:
            message += '; ' + physical_message
        return True, message
    except Exception as exc:
        _cleanup_created(created)
        chassis_obj["wot_segmented_chassis"] = False
        return False, str(exc)
