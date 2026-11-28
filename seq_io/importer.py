# -*- coding: utf-8 -*-
"""BigWorld .seq -> Blender 3.0 editor_structure importer.

This is intentionally a new importer.  It does not use the legacy SEQ scene
representation.  XML is decoded by :mod:`seq_io.codec` and mapped directly onto
the editor contract in :mod:`seq_io.editor_structure`.
"""

from __future__ import annotations

import json
import hashlib
import math
import os
import re
import struct
import traceback
from pathlib import Path
from collections import OrderedDict

import bpy
from mathutils import Matrix, Euler, Quaternion, Vector

from .codec import read_seq_document, SeqFrame, SeqTrack
from .resource_paths import logical_resource, safe_resource
from . import editor_structure as es
from ..file_finder import WoTFileFinder
from ..import_bw_primitives_textured import load_bw_primitive_textured

try:
    from ..prefab.transforms import C_BW_TO_BL
except Exception:
    C_BW_TO_BL = Matrix((
        (1.0, 0.0, 0.0, 0.0),
        (0.0, 0.0, 1.0, 0.0),
        (0.0, 1.0, 0.0, 0.0),
        (0.0, 0.0, 0.0, 1.0),
    ))


PROP_IMPORT_ORDER = "wot_seq_import_order"
PROP_RAW_XML = "wot_seq_raw_xml"
PROP_EDITOR_ACTIVATED = "wot_seq_editor_activated"
PROP_EDITOR_SOLO = "wot_seq_editor_solo"
PROP_SOURCE_FILE = "wot_seq_source_file"
PROP_SOURCE_DURATION = "wot_seq_source_duration"
PROP_NESTED_RESOURCE_REF = "wot_seq_nested_resource_ref"
PROP_NESTED_SPEED = "wot_seq_nested_speed"
PROP_SOURCE_FRAME_DURATION = "wot_seq_source_frame_duration"
PROP_RAW_ATTACH_VALUE = "wot_seq_attach_value_raw"
PROP_RAW_ATTACH_NODE = "wot_seq_attach_node_raw"
PROP_MODEL_ANIM = "wot_seq_model_animation"
PROP_RAW_TRACK = "wot_seq_raw_track"
PROP_IMPORT_FINGERPRINT = "wot_seq_import_fingerprint"
PROP_EXPORT_BASELINE = "wot_seq_export_baseline_json"
PROP_IMPORTED_OBJECT = "wot_seq_imported_object"
PROP_SWITCH_PAYLOADS = "wot_seq_switch_payloads"
PROP_CAST_SHADOW_PRESENT = "wot_seq_cast_shadow_present"



def _action_fingerprint(action):
    if action is None:
        return ""
    rows = []
    try:
        curves = tuple(action.fcurves)
    except Exception:
        curves = ()
    for fc in sorted(curves, key=lambda c: (str(c.data_path), int(c.array_index))):
        pts = []
        for kp in getattr(fc, "keyframe_points", ()):
            try:
                pts.append((
                    round(float(kp.co.x), 7), round(float(kp.co.y), 9),
                    round(float(kp.handle_left.x), 7), round(float(kp.handle_left.y), 9),
                    round(float(kp.handle_right.x), 7), round(float(kp.handle_right.y), 9),
                    str(kp.interpolation), str(kp.handle_left_type), str(kp.handle_right_type),
                ))
            except Exception:
                pass
        rows.append((str(fc.data_path), int(fc.array_index), tuple(pts)))
    return hashlib.sha1(repr(tuple(rows)).encode("utf-8", "replace")).hexdigest()


def _stamp_import_fingerprint(action):
    if action is None:
        return
    try:
        action[PROP_IMPORT_FINGERPRINT] = _action_fingerprint(action)
    except Exception:
        pass


def _snapshot_export_baseline(obj):
    if obj is None:
        return
    data = {
        "location": [float(v) for v in obj.location],
        "scale": [float(v) for v in obj.scale],
        "rotation_mode": str(getattr(obj, "rotation_mode", "XYZ")),
        "rotation_euler": [float(v) for v in obj.rotation_euler],
        "rotation_quaternion": [float(v) for v in obj.rotation_quaternion],
        "casts_shadow": bool(obj.get(es.PROP_SEQ_CAST_SHADOW, False)),
        "values": {},
    }
    keys = []
    try:
        if bool(obj.get(es.PROP_SEQ_ROOT, False)):
            keys = ["VISIBILITY"]
        else:
            kind = es.seq_member_type(obj)
            if kind == es.MEMBER_MODEL:
                keys = ["VISIBILITY"]
            elif kind == es.MEMBER_PARTICLE:
                keys = ["EMISSION"]
            elif kind == es.MEMBER_LIGHT:
                keys = ["COLOR", "CONE_ANGLE", "OUTER_RADIUS", "INNER_RADIUS", "MULTIPLIER", "CAST_SHADOW", "LOD_SHIFT"]
            elif kind == es.MEMBER_SOUND:
                keys = ["VOLUME"]
        for key in keys:
            value = es._track_default_value(obj, key)
            if isinstance(value, (list, tuple)):
                value = [float(v) for v in value]
            elif isinstance(value, bool):
                value = bool(value)
            else:
                value = float(value)
            data["values"][key] = value
    except Exception:
        pass
    try:
        obj[PROP_EXPORT_BASELINE] = json.dumps(data, separators=(",", ":"))
        obj[PROP_IMPORTED_OBJECT] = True
    except Exception:
        pass


class ImportReport:
    def __init__(self, name):
        self.name = str(name or "Sequence")
        self.success = []
        self.warnings = []
        self.failed = []

    def ok(self, text):
        self.success.append(str(text))

    def warn(self, text):
        self.warnings.append(str(text))

    def fail(self, text):
        self.failed.append(str(text))

    def write_to_blender(self):
        text_name = "Seq3Import_%s.txt" % self.name
        txt = bpy.data.texts.get(text_name) or bpy.data.texts.new(text_name)
        txt.clear()
        txt.write("=== WoT SEQ 3.0 IMPORT: %s ===\n\n" % self.name)
        txt.write("SUCCESS\n")
        for line in self.success:
            txt.write("[+] %s\n" % line)
        txt.write("\nWARNINGS\n")
        for line in self.warnings:
            txt.write("[!] %s\n" % line)
        txt.write("\nFAILED / UNRESOLVED\n")
        for line in self.failed:
            txt.write("[-] %s\n" % line)
        return txt


def _fps(scene):
    base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
    value = float(getattr(scene.render, "fps", 30.0) or 30.0) / base
    return value if value > 0.0 else 30.0


def _secs_to_frame(seconds, root_start, fps):
    return float(root_start) + float(seconds) * float(fps)


def _split_numbers(text):
    try:
        return [float(v) for v in str(text or "").replace(",", " ").split()]
    except Exception:
        return []


def _bool_value(text, default=False):
    value = str(text or "").strip().lower()
    if value in {"true", "1", "yes", "on"}:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    return bool(default)


def _safe_json(value):
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return ""


def _unique_action_name(base):
    base = str(base or "seq_Imported")
    if bpy.data.actions.get(base) is None:
        return base
    index = 1
    while bpy.data.actions.get("%s.%03d" % (base, index)) is not None:
        index += 1
    return "%s.%03d" % (base, index)


def _new_empty(name, collection, parent=None, display="PLAIN_AXES", size=0.5):
    obj = bpy.data.objects.new(str(name or "Object"), None)
    collection.objects.link(obj)
    obj.empty_display_type = display
    obj.empty_display_size = float(size)
    if parent is not None:
        obj.parent = parent
        obj.matrix_parent_inverse = Matrix.Identity(4)
        obj.location = (0.0, 0.0, 0.0)
        obj.rotation_mode = 'XYZ'
        obj.rotation_euler = (0.0, 0.0, 0.0)
        obj.scale = (1.0, 1.0, 1.0)
    return obj


def _new_model_placeholder(name, collection):
    data = bpy.data.armatures.new(str(name or "Model"))
    data.display_type = 'WIRE'
    obj = bpy.data.objects.new(str(name or "Model"), data)
    collection.objects.link(obj)
    obj["bw_model_source_path"] = ""
    obj["bw_model_resource_path"] = ""
    obj["bw_export_filename"] = str(name or "Model")
    return obj


def _mark_import_meta(idblock, raw_xml="", order=None, activated=True, solo=False):
    if idblock is None:
        return
    try:
        if order is not None:
            idblock[PROP_IMPORT_ORDER] = int(order)
        idblock[PROP_EDITOR_ACTIVATED] = bool(activated)
        idblock[PROP_EDITOR_SOLO] = bool(solo)
        if raw_xml:
            idblock[PROP_RAW_XML] = str(raw_xml)
    except Exception:
        pass


def _exact_unpacked(resource, base_dir):
    if not resource:
        return None
    raw = str(resource).strip().replace("\\", "/")
    try:
        if os.path.isabs(raw) and os.path.isfile(raw):
            return os.path.abspath(raw)
    except Exception:
        pass
    rel = raw.lstrip("/")
    if any(part == ".." for part in rel.split("/")):
        return None
    # Beside the .seq first (important for local Unified-Editor tests).
    direct = os.path.normpath(os.path.join(base_dir, *rel.split("/")))
    if os.path.isfile(direct):
        return direct
    # Then walk upward and append the complete WoT resource path.  This avoids
    # basename collisions such as many unrelated Hull.model files.
    current = os.path.abspath(base_dir)
    while True:
        candidate = os.path.normpath(os.path.join(current, *rel.split("/")))
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return None


class Seq3Importer:
    def __init__(self, context, report=None):
        self.context = context
        self.scene = context.scene
        self.collection = context.collection or context.scene.collection
        self.finder = WoTFileFinder()
        self.report = report or ImportReport("Sequence")
        self._document_cache = {}
        self._import_stack = []

    # ------------------------------------------------------------------
    # Resource resolution
    # ------------------------------------------------------------------
    def resolve_resource(self, resource, seq_dir):
        physical = str(resource or "").strip().replace("\\", "/")
        if not physical:
            return None
        # A real manually selected path may exist; VFS staging is only a cache.
        found = _exact_unpacked(physical, seq_dir)
        if found:
            return found
        resource = logical_resource(physical)
        if not resource:
            return None
        found = _exact_unpacked(resource, seq_dir)
        if found:
            return found
        # The VFS's effective overlay includes res_mods and indexed packages.
        try:
            from ..wot_vfs import _index
            idx = _index(self.context)
            if idx.lookup(resource):
                return os.path.abspath(idx.materialize(resource))
        except Exception:
            pass
        # Exact package lookup only. Never use deep basename fallback.
        try:
            found = self.finder.find(
                target_file=resource,
                base_dir=seq_dir,
                internal_path=resource,
                force_pkg=True,
                context_pkg=getattr(self.finder, "last_found_pkg", None),
            )
            if found:
                return os.path.abspath(found)
        except Exception:
            pass
        return None

    def resolve_animation_resource(self, resource, seq_dir):
        """Resolve a Unified-Editor animation reference to the compiled game asset.

        Unified Editor writes source ``.fbx`` paths into SEQ files, while the
        shipped game corpus normally contains the compiled ``.anim_processed``
        resource at the same logical stem.  Never basename-search: try exact
        resource variants only so similarly named clips cannot cross-bind.
        """
        raw_source = str(resource or "").strip().replace("\\", "/")
        raw = logical_resource(raw_source) or (raw_source if os.path.isfile(raw_source) else "")
        if not raw:
            return None, ""
        low = raw.lower()
        candidates = []
        if low.endswith(".anim_processed"):
            candidates.append(raw)
        elif low.endswith(".fbx"):
            stem = raw[:-4]
            candidates.extend((stem + ".anim_processed", stem + ".animation", raw))
        elif low.endswith(".animation"):
            stem = raw[:-10]
            candidates.extend((stem + ".anim_processed", raw))
        else:
            candidates.extend((raw + ".anim_processed", raw))
        seen = set()
        for candidate in candidates:
            key = candidate.casefold()
            if key in seen:
                continue
            seen.add(key)
            found = self.resolve_resource(candidate, seq_dir)
            if found and str(found).lower().endswith(".anim_processed"):
                return found, candidate
        return None, ""

    def _peek_animation_model_path(self, filepath):
        """Read the model resource embedded in a compiled ``.anim_processed``."""
        if not filepath:
            return ""
        try:
            with open(filepath, "rb") as handle:
                handle.seek(27)
                raw_len = handle.read(4)
                if len(raw_len) != 4:
                    return ""
                path_len = struct.unpack("<I", raw_len)[0]
                if path_len <= 0 or path_len > 1_048_576:
                    return ""
                return handle.read(path_len).decode("utf-8", "ignore").strip().replace("\\", "/")
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # Root/member creation
    # ------------------------------------------------------------------
    def _create_root(self, filepath, document, logical_resource="", parent_model=None, parent_start=None,
                     fallback_duration=None, placement_duration=None, placement_speed=1.0):
        display_name = os.path.splitext(os.path.basename(str(logical_resource or filepath)))[0] or "Sequence"
        # A .seq resource is a special model-like Root container.  It is not a
        # real .model and therefore owns no mesh directly, but it can carry the
        # same object transform/visibility-style controls and parents the four
        # legal sequenceObject kinds.
        data = bpy.data.armatures.new(display_name + "_SEQRoot")
        data.display_type = 'WIRE'
        root = bpy.data.objects.new(display_name, data)
        self.collection.objects.link(root)
        root.show_in_front = True
        root[es.PROP_SEQ_ROOT] = True
        root[es.PROP_SEQ_MEMBER] = es.MEMBER_MODEL
        root[es.PROP_MODEL_ROOT] = True
        root[es.PROP_SEQ_NAME] = display_name
        root[es.PROP_SEQ_ROOT_SYMBOLIC_NAME] = "Root"
        root[es.PROP_SEQ_RESOURCE] = ""
        root[es.PROP_SEQ_CAST_SHADOW] = False
        root[es.PROP_SEQ_SOURCE] = str(logical_resource or filepath).replace("\\", "/")
        root[PROP_SOURCE_FILE] = os.path.abspath(filepath) if filepath else ""
        duration = float(document.duration if document is not None else (fallback_duration or 0.0))
        if duration <= 0.0:
            duration = max(float(fallback_duration or 0.0), 1.0 / _fps(self.scene))
        root[PROP_SOURCE_DURATION] = duration
        root["wot_seq_start_frame"] = 0.0
        root["wot_seq_end_frame"] = duration * _fps(self.scene)
        root["wot_seq_duration"] = duration
        es._apply_transform_locks(root)
        es._store_attach_static_basis(root, root.matrix_basis.copy())
        es._snapshot(root)
        if document is not None:
            root["wot_seq_events_xml"] = str(document.events_xml or "")
            root[PROP_RAW_XML] = str(document.raw_xml or "")
        if parent_model is not None:
            dur_frames = None
            if placement_duration is not None:
                dur_frames = max(1.0e-3, float(placement_duration) * _fps(self.scene))
            es.mark_nested_seq(
                root, parent_model, self.scene, float(parent_start or 0.0),
                duration_frames=dur_frames, speed=float(placement_speed or 1.0),
            )
        return root

    def _import_model_resource(self, seq_obj, seq_dir, parent_container=None):
        resource = str(seq_obj.resource or "").strip().replace("\\", "/")
        if not resource:
            return _new_model_placeholder(seq_obj.name, self.collection)
        found = self.resolve_resource(resource, seq_dir)
        if not found:
            self.report.fail("MODEL unresolved: %s -> %s" % (seq_obj.name, resource))
            obj = _new_model_placeholder(seq_obj.name, self.collection)
            obj["bw_model_resource_path"] = resource
            return obj

        before = set(bpy.data.objects.keys())
        try:
            load_result = load_bw_primitive_textured(
                self.collection,
                Path(found),
                import_empty=True,
                finder=self.finder,
                context={"last_pkg": getattr(self.finder, "last_found_pkg", None)},
                isolate_materials=True,
            )
            if isinstance(load_result, set) and "CANCELLED" in load_result:
                raise RuntimeError("textured model importer returned CANCELLED")
        except Exception as exc:
            self.report.fail("MODEL import failed: %s -> %s" % (resource, exc))
            obj = _new_model_placeholder(seq_obj.name, self.collection)
            obj["bw_model_source_path"] = found
            obj["bw_model_resource_path"] = resource
            return obj

        created = [bpy.data.objects[name] for name in bpy.data.objects.keys() if name not in before]

        # Root-level anim_processed packages import their embedded model through
        # the normal model importer.  That importer may create several top-level
        # objects (armature, helper/mesh roots, etc.).  If we only parent the
        # returned armature, the remaining roots leak out beside the SEQ in the
        # Outliner.  Parent the entire freshly imported resource subtree under
        # the anim_processed marker before selecting the animation target.
        if parent_container is not None and created:
            for item in created:
                try:
                    item[es.PROP_SEQ_INTERNAL_ANIM_TARGET] = True
                    for key in (es.PROP_SEQ_MEMBER, es.PROP_SEQ_NAME, es.PROP_SEQ_RESOURCE):
                        if key in item:
                            del item[key]
                except Exception:
                    pass
            created_set = set(created)
            tops = [item for item in created if getattr(item, "parent", None) not in created_set]
            for item in tops:
                if item is parent_container:
                    continue
                try:
                    world = item.matrix_world.copy()
                except Exception:
                    world = None
                try:
                    item.parent = parent_container
                    if world is not None:
                        item.matrix_world = world
                except Exception:
                    pass

        armatures = [obj for obj in created if obj.type == 'ARMATURE']
        obj = armatures[0] if armatures else None
        if obj is None:
            # Keep the imported visual below a proper MODEL contract root even
            # when the source contains no skeleton.
            obj = _new_model_placeholder(seq_obj.name, self.collection)
            tops = [item for item in created if item.parent not in set(created)]
            for item in tops:
                if item is obj:
                    continue
                item.parent = obj
                try:
                    item.matrix_parent_inverse = Matrix.Identity(4)
                except Exception:
                    pass
        obj.name = seq_obj.name
        obj["bw_model_source_path"] = os.path.abspath(found)
        obj["bw_model_resource_path"] = resource
        obj["bw_export_filename"] = Path(resource).stem
        es.mark_wot_model_tree(obj)
        self.report.ok("MODEL: %s" % resource)
        return obj

    def _import_particle_resource(self, seq_obj, seq_dir):
        resource = str(seq_obj.resource or "").strip().replace("\\", "/")
        if resource:
            found = self.resolve_resource(resource, seq_dir)
            if found:
                try:
                    from ..vfx_io.import_bw_vfx import load_vfx_pipeline
                    root = load_vfx_pipeline(
                        found,
                        parent_obj=None,
                        display_name=seq_obj.name,
                        source_info={"resource_path": resource, "source_file": found},
                    )
                    if root is not None:
                        self.report.ok("PARTICLE/VFX: %s" % resource)
                        return root
                except Exception as exc:
                    self.report.warn("Particle editor import failed for %s: %s" % (resource, exc))
            else:
                self.report.fail("PARTICLE unresolved: %s -> %s" % (seq_obj.name, resource))
        obj = _new_empty(seq_obj.name, self.collection, display="SPHERE", size=0.5)
        obj["wot_vfx_root"] = True
        if resource:
            obj["wot_vfx_resource_path"] = resource
        return obj

    def _create_member(self, seq_obj, root, seq_dir, order):
        kind = str(seq_obj.type or "").lower()
        if kind == "model":
            obj = self._import_model_resource(seq_obj, seq_dir)
            es.mark_seq_member(obj, es.MEMBER_MODEL, root, symbolic_name=seq_obj.name, resource_path=seq_obj.resource)
            obj[es.PROP_SEQ_CAST_SHADOW] = bool(seq_obj.casts_shadow)
            obj[PROP_CAST_SHADOW_PRESENT] = bool(getattr(seq_obj, "casts_shadow_present", False))
        elif kind == "light":
            light_kind = 'SPOT' if str(seq_obj.light_type or "").lower() == 'spotlight' else 'POINT'
            data = bpy.data.lights.new(seq_obj.name + "_Data", type=light_kind)
            obj = bpy.data.objects.new(seq_obj.name, data)
            self.collection.objects.link(obj)
            es.mark_seq_member(obj, es.MEMBER_LIGHT, root, symbolic_name=seq_obj.name)
            try:
                obj.wot_seq_light_kind = light_kind
            except Exception:
                pass
        elif kind == "sound":
            obj = _new_empty(seq_obj.name, self.collection, display="CONE", size=0.4)
            obj["wot_seq_sound"] = True
            es.mark_seq_member(obj, es.MEMBER_SOUND, root, symbolic_name=seq_obj.name)
        elif kind == "particle":
            obj = self._import_particle_resource(seq_obj, seq_dir)
            es.mark_seq_member(obj, es.MEMBER_PARTICLE, root, symbolic_name=seq_obj.name, resource_path=seq_obj.resource)
        else:
            obj = _new_empty(seq_obj.name, self.collection, display="PLAIN_AXES", size=0.5)
            obj["wot_seq_unknown_member_type"] = kind
            obj.parent = root
            self.report.warn("Unsupported sequenceObject type preserved as Empty: %s (%s)" % (seq_obj.name, kind))

        _mark_import_meta(obj, seq_obj.raw_xml, order, seq_obj.editor_activated, seq_obj.editor_solo)
        for key, value in seq_obj.fields.items():
            if key in {"name", "type", "resource", "castsShadow", "lightType"}:
                continue
            try:
                obj["wot_seq_field_" + re.sub(r"[^A-Za-z0-9_]", "_", key)] = str(value)
            except Exception:
                pass
        return obj

    # ------------------------------------------------------------------
    # Curve import helpers
    # ------------------------------------------------------------------
    def _set_bezier_handles(self, points, in_slopes, out_slopes):
        """Convert value/frame slopes to cubic Bezier handles exactly."""
        count = len(points)
        if not count:
            return
        for i, kp in enumerate(points):
            try:
                kp.interpolation = 'BEZIER'
                kp.handle_left_type = 'FREE'
                kp.handle_right_type = 'FREE'
                x = float(kp.co.x)
                y = float(kp.co.y)
                if i > 0:
                    dx = max(1.0e-6, (x - float(points[i - 1].co.x)) / 3.0)
                elif count > 1:
                    dx = max(1.0e-6, (float(points[1].co.x) - x) / 3.0)
                else:
                    dx = 1.0 / 3.0
                slope = float(in_slopes[i] if i < len(in_slopes) else 0.0)
                kp.handle_left = (x - dx, y - slope * dx)

                if i + 1 < count:
                    dx = max(1.0e-6, (float(points[i + 1].co.x) - x) / 3.0)
                elif count > 1:
                    dx = max(1.0e-6, (x - float(points[i - 1].co.x)) / 3.0)
                else:
                    dx = 1.0 / 3.0
                slope = float(out_slopes[i] if i < len(out_slopes) else 0.0)
                kp.handle_right = (x + dx, y + slope * dx)
            except Exception:
                pass

    def _write_fcurve_channel(self, action, data_path, index, frames, values, in_tangents=None, out_tangents=None,
                              *, group="SEQ", constant=False, tangent_scale=1.0):
        fc = es._find_or_create_track_fcurve(action, data_path, int(index), group)
        try:
            for old in list(fc.keyframe_points):
                fc.keyframe_points.remove(old)
        except Exception:
            pass
        points = []
        for frame, value in zip(frames, values):
            kp = es._insert_track_point(fc, float(frame), float(value), 'CONSTANT' if constant else 'BEZIER')
            points.append(kp)
        if not constant and points:
            ins = [float(v) * float(tangent_scale) for v in (in_tangents or [0.0] * len(points))]
            outs = [float(v) * float(tangent_scale) for v in (out_tangents or [0.0] * len(points))]
            self._set_bezier_handles(points, ins, outs)
        try:
            fc.update()
        except Exception:
            pass
        return fc

    def _track_times(self, track, root):
        start = float(root.get("wot_seq_start_frame", 0.0))
        fps = _fps(self.scene)
        return [_secs_to_frame(frame.start_time, start, fps) for frame in track.frames]

    def _parse_tangent_components(self, frame, name, count, default=0.0):
        vals = _split_numbers(frame.text(name, ""))
        while len(vals) < count:
            vals.append(float(default))
        return vals[:count]

    def _import_transform_track(self, obj, root, track):
        name = str(track.name or "").strip()
        if name not in {"position", "rotationEuler", "rotation", "scale"}:
            return False
        if not track.frames:
            return True
        is_root_transform = bool(obj.get(es.PROP_SEQ_ROOT, False)) and obj is root
        action = (es._root_direct_transform_action(obj, create=True)
                  if is_root_transform else es._get_seq_transform_action(obj, create=True))
        action["wot_seq_explicit_keyed"] = True
        action["wot_seq_auto_capture"] = False
        action["wot_seq_import_raw_%s" % name] = str(track.raw_xml or "")
        frames = self._track_times(track, root)
        fps = _fps(self.scene)

        if name in {"position", "scale"}:
            values = []
            tins = []
            touts = []
            for fr in track.frames:
                v = _split_numbers(fr.value)
                default = (0.0, 0.0, 0.0) if name == "position" else (1.0, 1.0, 1.0)
                while len(v) < 3:
                    v.append(default[len(v)])
                values.append((v[0], v[2], v[1]))
                ti = self._parse_tangent_components(fr, "inTangent", 3)
                to = self._parse_tangent_components(fr, "outTangent", 3)
                tins.append((ti[0], ti[2], ti[1]))
                touts.append((to[0], to[2], to[1]))
            path = "location" if name == "position" else "scale"
            for idx in range(3):
                self._write_fcurve_channel(
                    action, path, idx, frames,
                    [v[idx] for v in values],
                    [v[idx] for v in tins], [v[idx] for v in touts],
                    group=("Root Transform" if is_root_transform else ".SEQ Transform"), tangent_scale=1.0 / fps,
                )
            if name == "position":
                obj.location = values[0]
            else:
                obj.scale = values[0]

        elif name == "rotationEuler":
            obj.rotation_mode = 'XYZ'
            values = []
            raw_tin = []
            raw_tout = []
            for fr in track.frames:
                v = _split_numbers(fr.value)
                while len(v) < 3:
                    v.append(0.0)
                bw_e = Euler(tuple(math.radians(x) for x in v[:3]), 'XYZ')
                bw_m = bw_e.to_matrix().to_4x4()
                bl_m = C_BW_TO_BL @ bw_m @ C_BW_TO_BL
                bl_e = bl_m.to_euler('XYZ')
                # Matrix->Euler conversion normalizes full turns: 360 degrees
                # becomes 0, which destroyed legitimate spinning Root tracks
                # such as hv4_Vent_03 (0 -> 360).  Keep the exact converted
                # orientation, but lift every component by 2*pi multiples to
                # the nearest signed axis-mapped source angle so winding count
                # survives import.
                hint = (
                    math.radians(-v[0]),
                    math.radians(-v[2]),
                    math.radians(-v[1]),
                )
                base = (float(bl_e.x), float(bl_e.y), float(bl_e.z))
                lifted = []
                period = 2.0 * math.pi
                for base_value, hint_value in zip(base, hint):
                    turns = round((hint_value - base_value) / period)
                    lifted.append(base_value + turns * period)
                values.append(tuple(lifted))
                ti = self._parse_tangent_components(fr, "inTangent", 3)
                to = self._parse_tangent_components(fr, "outTangent", 3)
                # The complete Euler basis conversion can couple axes.  This
                # signed axis mapping is the local derivative around identity;
                # raw source XML is retained on the Action for lossless export.
                raw_tin.append((-ti[0], -ti[2], -ti[1]))
                raw_tout.append((-to[0], -to[2], -to[1]))
            for idx in range(3):
                self._write_fcurve_channel(
                    action, "rotation_euler", idx, frames,
                    [v[idx] for v in values],
                    [math.radians(v[idx]) for v in raw_tin],
                    [math.radians(v[idx]) for v in raw_tout],
                    group=("Root Transform" if is_root_transform else ".SEQ Transform"), tangent_scale=1.0 / fps,
                )
            obj.rotation_euler = values[0]

        else:  # quaternion
            obj.rotation_mode = 'QUATERNION'
            values = []
            for fr in track.frames:
                v = _split_numbers(fr.value)
                while len(v) < 4:
                    v.append(1.0 if len(v) == 3 else 0.0)
                q = Quaternion((v[3], v[0], v[1], v[2]))
                q.normalize()
                bl_m = C_BW_TO_BL @ q.to_matrix().to_4x4() @ C_BW_TO_BL
                bq = bl_m.to_quaternion()
                bq.normalize()
                values.append((float(bq.w), float(bq.x), float(bq.y), float(bq.z)))
            # Quaternion component tangents are not safely basis-swappable.
            # Import the authored keys as Bezier with flat handles and retain
            # the exact source track XML for the exporter/round-trip layer.
            for idx in range(4):
                self._write_fcurve_channel(
                    action, "rotation_quaternion", idx, frames,
                    [v[idx] for v in values], group=("Root Transform" if is_root_transform else ".SEQ Transform"),
                )
            obj.rotation_quaternion = values[0]

        es._remove_forbidden_fcurves(action, es.seq_member_type(obj))
        if is_root_transform:
            es._tag_root_direct_transform_action(obj, action)
            try:
                obj.animation_data_create()
                obj.animation_data.action = action
                obj.animation_data.use_nla = False
            except Exception:
                pass
        else:
            es._ensure_seq_transform_playback(obj, action)
        es._snapshot(obj)
        _stamp_import_fingerprint(action)
        return True

    def _import_value_track(self, obj, root, track, track_key, instance_name=""):
        if not track.frames:
            return None
        definition = es._seq_track_def(es.seq_member_type(obj), track_key)
        if definition is None:
            return None
        # Imported data must not inherit the one default key created by the UI.
        action = es.create_seq_animation_track(obj, track_key, self.scene, instance_name)
        es._clear_action_fcurves(action)
        action[PROP_RAW_TRACK] = str(track.raw_xml or "")
        prop_name, value_type = es._ensure_seq_value_property(obj, action, track_key, definition.get("mode", "CURVE"))
        path = '["%s"]' % prop_name.replace('"', '\\"')
        frames = self._track_times(track, root)
        fps = _fps(self.scene)
        label = str(action.get(es.PROP_SEQ_TRACK_LABEL, action.name) or action.name)

        if value_type in {"COLOR", "VECTOR4"}:
            values = []
            tins = []
            touts = []
            for fr in track.frames:
                v = _split_numbers(fr.value)
                fill = 1.0 if value_type == "COLOR" else 0.0
                while len(v) < 4:
                    v.append(fill)
                values.append(v[:4])
                tins.append(self._parse_tangent_components(fr, "inTangent", 4))
                touts.append(self._parse_tangent_components(fr, "outTangent", 4))
            for idx in range(4):
                self._write_fcurve_channel(
                    action, path, idx, frames,
                    [v[idx] for v in values], [v[idx] for v in tins], [v[idx] for v in touts],
                    group=label, tangent_scale=1.0 / fps,
                )
            try:
                obj[prop_name] = values[0]
            except Exception:
                pass
        else:
            vals = []
            tins = []
            touts = []
            is_bool = value_type == "BOOL" or str(definition.get("mode", "")).upper() == "BOOL"
            for fr in track.frames:
                if is_bool:
                    vals.append(1.0 if _bool_value(fr.value, False) else 0.0)
                    tins.append(0.0); touts.append(0.0)
                else:
                    nums = _split_numbers(fr.value)
                    vals.append(nums[0] if nums else 0.0)
                    tins.append(self._parse_tangent_components(fr, "inTangent", 1)[0])
                    touts.append(self._parse_tangent_components(fr, "outTangent", 1)[0])
            self._write_fcurve_channel(
                action, path, 0, frames, vals, tins, touts,
                group=label, constant=is_bool, tangent_scale=1.0 / fps,
            )
            try:
                obj[prop_name] = bool(vals[0] >= 0.5) if is_bool else float(vals[0])
            except Exception:
                pass
        try:
            es._evaluate_seq_property_action_at_frame(obj, action, frames[0])
        except Exception:
            pass
        _stamp_import_fingerprint(action)
        return action

    def _import_switch_track(self, obj, root, track):
        if not track.frames:
            return None
        action = es.create_seq_animation_track(obj, "SWITCH", self.scene)
        es._clear_action_fcurves(action)
        action[PROP_RAW_TRACK] = str(track.raw_xml or "")
        prop_name, _value_type = es._ensure_seq_value_property(obj, action, "SWITCH", "TOGGLE")
        path = '["%s"]' % prop_name.replace('"', '\\"')
        frames = self._track_times(track, root)
        ids = [float(i + 1) for i in range(len(frames))]
        self._write_fcurve_channel(action, path, 0, frames, ids, group=str(track.name or "switch"), constant=True)
        payloads = {str(i + 1): str(fr.value or "") for i, fr in enumerate(track.frames)}
        action[PROP_SWITCH_PAYLOADS] = json.dumps(payloads, ensure_ascii=False, separators=(",", ":"))
        action["wot_seq_switch_next_id"] = int(len(frames) + 1)
        action[es.PROP_SEQ_TRACK_INSTANCE] = str(track.name or "switch")
        _stamp_import_fingerprint(action)
        return action

    # ------------------------------------------------------------------
    # Interval tracks
    # ------------------------------------------------------------------
    def _remove_default_intervals(self, obj, marker, kind):
        if kind == "ATTACH":
            es._remove_attach_intervals(obj, marker)
        elif kind == "SOUND":
            es._remove_sound_intervals(obj, marker)

    def _resolve_attach_target(self, raw_value, created):
        raw = str(raw_value or "")
        parent_symbol, sep, node_symbol = raw.partition("|")
        parent_symbol = parent_symbol.strip()
        node_symbol = node_symbol.strip() if sep else ""
        target = created.get(parent_symbol)
        if not parent_symbol:
            return "__ROOT__", "__NONE__", raw
        if target is None:
            return parent_symbol, "__NONE__", raw
        parent_name = target.name
        node_name = "__NONE__"
        if node_symbol and bool(target.get(es.PROP_SEQ_ROOT, False)):
            for marker in es._iter_root_animation_markers(target):
                model = es._root_animation_target(marker)
                if model is None or getattr(model, 'type', '') != 'ARMATURE':
                    continue
                if model.pose.bones.get(node_symbol) is not None:
                    target = model
                    parent_name = '__ROOT_ANIM__::' + marker.name
                    node_name = 'BONE::' + node_symbol
                    break
        if node_symbol and node_name == "__NONE__":
            if getattr(target, "type", "") == 'ARMATURE':
                try:
                    if target.pose.bones.get(node_symbol) is not None:
                        node_name = "BONE::" + node_symbol
                except Exception:
                    pass
            if node_name == "__NONE__":
                child = next((c for c in getattr(target, "children_recursive", ())
                              if c.name == node_symbol or str(c.get(es.PROP_SEQ_NAME, "") or "") == node_symbol), None)
                if child is not None:
                    node_name = "OBJECT::" + child.name
        return parent_name, node_name, raw

    def _import_attach_track(self, obj, root, track, created):
        if not track.frames:
            return None
        marker = es.create_seq_animation_track(obj, "ATTACH", self.scene)
        es._remove_attach_intervals(obj, marker)
        marker[PROP_RAW_TRACK] = str(track.raw_xml or "")
        for fr in track.frames:
            start = _secs_to_frame(fr.start_time, float(root.get("wot_seq_start_frame", 0.0)), _fps(self.scene))
            end = start + max(1.0e-3, float(fr.duration) * _fps(self.scene))
            try:
                strip, interval = es.add_attach_interval(obj, marker, self.scene, start_frame=start)
            except Exception:
                # Imported files are authoritative.  Create directly if the UI
                # helper rejects a malformed/overlapping legacy interval.
                lane = es._attach_nla_track(obj, marker, create=True)
                interval = bpy.data.actions.new(_unique_action_name(marker.name + ".Interval"))
                interval[es.PROP_SEQ_ACTION_OWNER] = obj.name
                interval[es.PROP_SEQ_INTERVAL_PARENT_ACTION] = marker.name
                interval[es.PROP_SEQ_INTERVAL_KIND] = "ATTACH"
                interval.use_fake_user = True
                interval.use_frame_range = True
                interval.frame_start = 0.0; interval.frame_end = 1.0
                strip = lane.strips.new("Attach", int(round(start)), interval)
            strip.frame_start = float(start)
            strip.frame_end = float(end)
            parent_name, node_name, raw = self._resolve_attach_target(fr.value, created)
            interval[es.PROP_SEQ_ATTACH_PARENT] = parent_name
            interval[es.PROP_SEQ_ATTACH_NODE] = node_name
            interval[PROP_RAW_ATTACH_VALUE] = raw
            if node_name == "__NONE__" and "|" in raw and raw.split("|", 1)[1].strip():
                interval[PROP_RAW_ATTACH_NODE] = raw.split("|", 1)[1].strip()
            interval[PROP_RAW_XML] = str(fr.raw_xml or "")
            try:
                es._clear_attach_bind(interval)
            except Exception:
                pass
        return marker

    def _import_sound_track(self, obj, root, track):
        if not track.frames:
            return None
        marker = es.create_seq_animation_track(obj, "SOUND", self.scene, str(track.name or "Sound"))
        es._remove_sound_intervals(obj, marker)
        marker[PROP_RAW_TRACK] = str(track.raw_xml or "")
        for fr in track.frames:
            start = _secs_to_frame(fr.start_time, float(root.get("wot_seq_start_frame", 0.0)), _fps(self.scene))
            end = start + max(1.0e-3, float(fr.duration) * _fps(self.scene))
            event = fr.text("sequenceSound", "")
            strip, interval = es.add_sound_interval(obj, marker, self.scene, start_frame=start, event_name=event)
            strip.frame_start = float(start)
            strip.frame_end = float(end)
            interval[es.PROP_SEQ_SOUND_EVENT] = event
            interval[es.PROP_SEQ_SOUND_FADE] = fr.number("fade", 0.0)
            play = fr.text("type", "play_till_end").strip().upper()
            interval[es.PROP_SEQ_SOUND_PLAY_TYPE] = "ONE_SHOT" if "ONE" in play else "PLAY_TILL_END"
            fade_curve = fr.text("fadeCurve", "") or fr.text("fade_curve", "")
            if fade_curve:
                interval[es.PROP_SEQ_SOUND_FADE_CURVE] = fade_curve.strip().upper()
            interval[PROP_RAW_XML] = str(fr.raw_xml or "")
            if event:
                try:
                    es._ensure_seq_sound_event(obj, event, self.context, create_new=False)
                except Exception as exc:
                    self.report.warn("Wwise Event metadata unresolved: %s (%s)" % (event, exc))
        return marker

    # ------------------------------------------------------------------
    # Material tracks: authoring remains allowlisted to 18 verified families,
    # but an imported file may legally contain another parameter.  Such tracks
    # are editable/preserved without making them appear in Shift+N Add Material.
    # ------------------------------------------------------------------
    def _model_material_by_identifier(self, obj, identifier):
        wanted = str(identifier or "").strip()
        mats = list(es._model_materials(obj))
        if not wanted:
            return mats[0] if len(mats) == 1 else None
        exact = next((m for m in mats if m.name == wanted), None)
        if exact is not None:
            return exact
        # Sequence model imports isolate materials per model so generic WG
        # identifiers (s_nd0_skinned, etc.) do not share/rebuild node trees.
        # The original identifier is therefore authoritative, not Blender's
        # duplicate-safe Material.001 display name.
        exact_id = next((m for m in mats if str(getattr(m, "wot_material_identifier", "") or m.get("bw_material_identifier", "") or "") == wanted), None)
        if exact_id is not None:
            return exact_id
        fold = wanted.casefold()
        return next((m for m in mats if (
            m.name.casefold() == fold or
            str(getattr(m, "wot_material_identifier", "") or m.get("bw_material_identifier", "") or "").casefold() == fold
        )), None)

    def _material_prop_key(self, mat, property_name, property_type):
        if mat is None:
            return ""
        canonical = es._canonical_seq_material_param_name(property_name)
        spec = es._SEQ_MATERIAL_PARAM_SPECS.get(canonical)
        if spec is not None:
            key = es._material_prop_key_for_verified_param(mat, canonical, spec)
            if key:
                return key
        names = [str(property_name or "")]
        if names[0].startswith("g_"):
            names.append(names[0][2:])
        folded = {n.casefold() for n in names if n}
        try:
            from ..wot_material_state import sync_material_schema
            sync_material_schema(mat, cleanup_orphans=False)
            wanted = 'VECTOR4' if property_type == 'VECTOR4' else 'FLOAT'
            for item in getattr(mat, 'wot_visual_properties', ()):
                if item.prop_type == wanted and str(item.property_name or '').casefold() in folded:
                    prefix = 'bw_vector4_' if wanted == 'VECTOR4' else 'bw_float_'
                    return prefix + str(item.property_name)
        except Exception:
            pass
        # Legacy fallback.
        prefixes = ("bw_vector4_", "bw_vector_") if property_type == "VECTOR4" else ("bw_float_",)
        try:
            keys = [str(k) for k in mat.keys()]
        except Exception:
            keys = []
        for key in keys:
            for prefix in prefixes:
                if key.startswith(prefix) and key[len(prefix):].casefold() in folded:
                    return key
        return ""


    def _import_material_track(self, obj, root, track):
        if not track.frames:
            return None
        lname = str(track.name or "").lower()
        ttype = str(track.type or "").lower()
        is_vec4 = "vector4" in lname or "color" in lname or ttype == "vector4"
        property_type = "VECTOR4" if is_vec4 else "FLOAT"
        value_type = "COLOR" if "color" in lname else ("VECTOR4" if is_vec4 else "FLOAT")
        mat = self._model_material_by_identifier(obj, track.identifier)
        prop_key = self._material_prop_key(mat, track.property, property_type)
        canonical = es._canonical_seq_material_param_name(track.property)
        verified = bool(canonical and canonical in es._SEQ_MATERIAL_PARAM_SPECS and mat is not None and prop_key)

        if verified:
            action = es.create_seq_material_animation_track(obj, mat.name, prop_key, self.scene)
            es._clear_action_fcurves(action)
        else:
            action = bpy.data.actions.new(_unique_action_name("seq_MaterialParam"))
            action[es.PROP_SEQ_ACTION_TYPE] = "MATERIAL_PARAM"
            action[es.PROP_SEQ_ACTION_OWNER] = obj.name
            action[es.PROP_SEQ_TRACK_KEY] = "MATERIAL_PARAM"
            action[es.PROP_SEQ_TRACK_LABEL] = "Material: %s / %s" % (track.identifier or "?", track.property or "?")
            action[es.PROP_SEQ_TRACK_MODE] = "CURVE"
            action[es.PROP_SEQ_TRACK_MEMBER] = es.MEMBER_MODEL
            action[es.PROP_SEQ_TRACK_MULTI] = True
            action[es.PROP_SEQ_MATERIAL_NAME] = mat.name if mat is not None else str(track.identifier or "")
            synthetic = prop_key or (("bw_vector4_" if property_type == "VECTOR4" else "bw_float_") + str(track.property or "parameter"))
            action[es.PROP_SEQ_MATERIAL_PROP] = synthetic
            action[es.PROP_SEQ_MATERIAL_PROP_TYPE] = property_type
            action["wot_seq_material_value_type"] = value_type
            action["wot_seq_material_track_type"] = str(track.name or "material property float")
            action["wot_seq_import_unverified_material_param"] = True
            action.use_fake_user = True
        action[PROP_RAW_TRACK] = str(track.raw_xml or "")
        action["wot_seq_material_identifier_source"] = str(track.identifier or "")
        action["wot_seq_material_property_source"] = str(track.property or "")
        prop_name, resolved_type = es._ensure_seq_value_property(obj, action, "MATERIAL_PARAM", "CURVE")
        path = '["%s"]' % prop_name.replace('"', '\\"')
        frames = self._track_times(track, root)
        fps = _fps(self.scene)
        label = str(action.get(es.PROP_SEQ_TRACK_LABEL, action.name) or action.name)
        if resolved_type in {"VECTOR4", "COLOR"}:
            values=[]; tins=[]; touts=[]
            for fr in track.frames:
                v=_split_numbers(fr.value)
                fill=1.0 if resolved_type == "COLOR" else 0.0
                while len(v)<4: v.append(fill)
                values.append(v[:4])
                tins.append(self._parse_tangent_components(fr,"inTangent",4))
                touts.append(self._parse_tangent_components(fr,"outTangent",4))
            for idx in range(4):
                self._write_fcurve_channel(action,path,idx,frames,[v[idx] for v in values],
                                           [v[idx] for v in tins],[v[idx] for v in touts],
                                           group=label,tangent_scale=1.0/fps)
            try: obj[prop_name]=values[0]
            except Exception: pass
        else:
            values=[]; tins=[]; touts=[]
            for fr in track.frames:
                nums=_split_numbers(fr.value); values.append(nums[0] if nums else 0.0)
                tins.append(self._parse_tangent_components(fr,"inTangent",1)[0])
                touts.append(self._parse_tangent_components(fr,"outTangent",1)[0])
            self._write_fcurve_channel(action,path,0,frames,values,tins,touts,group=label,tangent_scale=1.0/fps)
            try: obj[prop_name]=values[0]
            except Exception: pass
        try:
            es._evaluate_seq_property_action_at_frame(obj, action, frames[0])
        except Exception:
            pass
        if not verified:
            self.report.warn("Imported non-authorable material parameter (preserved): %s / %s" % (track.identifier, track.property))
        _stamp_import_fingerprint(action)
        return action

    def _import_root_animation_track(self, root, track):
        """Import the special resource-less SEQ Root animation hierarchy.

        Unified Editor allows the SEQ Root (a model-like transform owner with no
        own ``.model`` resource) to reference ``.anim_processed``.  In that
        package the animation itself carries the model resource path, so the
        Blender hierarchy must be inverted relative to an ordinary MODEL member:

            SEQ Root Armature
                -> anim_processed Empty
                    -> referenced MODEL Armature (+ meshes)

        The Empty represents the animation resource instance; the real model is
        loaded from the model path embedded in the compiled animation.
        """
        if root is None or not bool(root.get(es.PROP_SEQ_ROOT, False)) or not track.frames:
            return None
        root_start = float(root.get("wot_seq_start_frame", 0.0))
        fps = _fps(self.scene)
        seq_dir = os.path.dirname(str(root.get(PROP_SOURCE_FILE, "") or ""))
        imported = []
        container = es._ensure_root_animation_container(root, create=True)

        for index, fr in enumerate(track.frames):
            # Scope every special Root-animation import separately.  The model
            # and animation loaders may create helper/wrapper objects in addition
            # to the explicit target Armature.  All objects born during this
            # instance belong to this anim_processed resource and must never leak
            # beside the .seq Root in the Scene Collection.
            instance_before_names = set(bpy.data.objects.keys())
            resource = safe_resource(fr.text("resourceID", ""))
            resolved, logical_anim = self.resolve_animation_resource(resource, seq_dir)
            marker_name = os.path.splitext(os.path.basename(logical_anim or resource or ("RootAnimation_%d" % index)))[0]
            marker = _new_empty(marker_name, self.collection, parent=(container or root), display="PLAIN_AXES", size=0.35)
            marker[es.PROP_ANIM_CONTAINER] = True
            # Keep the authored .seq resourceID (commonly .fbx) separate from
            # the compiled .anim_processed file used internally by Blender.
            marker[es.PROP_ANIM_RESOURCE] = resource
            marker[es.PROP_SEQ_ROOT_ANIM_INSTANCE] = True
            marker[es.PROP_SEQ_ROOT_ANIM_RESOURCE] = resource
            marker["wot_seq_root_anim_compiled_resource"] = logical_anim or ""
            marker[es.PROP_SEQ_ROOT_ANIM_SOURCE] = resolved or ""
            marker["wot_seq_animation_instance_index"] = int(index)
            marker[PROP_RAW_XML] = str(fr.raw_xml or "")

            target = None
            action = None
            embedded_model = self._peek_animation_model_path(resolved) if resolved else ""
            if resolved and embedded_model:
                model_ref = type("_SeqRootAnimModel", (), {})()
                model_ref.name = Path(embedded_model).stem or (marker_name + "_Model")
                model_ref.resource = embedded_model
                try:
                    target = self._import_model_resource(
                        model_ref, os.path.dirname(resolved), parent_container=marker
                    )
                except Exception as exc:
                    self.report.warn("Root animation model import failed: %s -> %s" % (embedded_model, exc))
                    target = None

            if target is not None:
                # Root-level anim_processed is only valid when the embedded
                # model import produced a usable Armature. A placeholder or a
                # broken armature would make the animation loader throw a long
                # bpy.pose traceback; keep the resource unresolved instead.
                usable_armature = (
                    getattr(target, "type", "") == 'ARMATURE' and
                    getattr(target, "data", None) is not None and
                    getattr(target, "pose", None) is not None
                )
                if not usable_armature:
                    self.report.warn(
                        "ROOT ANIMATION skipped: embedded model has no usable Armature/Pose: %s" %
                        (embedded_model or resource)
                    )
                    target = None

            if target is not None:
                try:
                    target.parent = marker
                    target.matrix_parent_inverse = Matrix.Identity(4)
                    target.location = (0.0, 0.0, 0.0)
                    target.rotation_mode = 'XYZ'
                    target.rotation_euler = (0.0, 0.0, 0.0)
                    target.scale = (1.0, 1.0, 1.0)
                    target[es.PROP_SEQ_INTERNAL_ANIM_TARGET] = True
                    target["wot_seq_root_animation_owner"] = root.name
                except Exception:
                    pass
                try:
                    from ..animation_io.importer import load_bw_animation
                    action = load_bw_animation(
                        resolved,
                        logical_resource_path=logical_anim or resource,
                        target_armature=target,
                        create_resource_marker=False,
                    )
                    if not isinstance(action, bpy.types.Action):
                        action = None
                except Exception as exc:
                    self.report.warn("Root anim_processed import failed: %s -> %s" % (resource, exc))
                    action = None

            if action is None:
                action = bpy.data.actions.new(_unique_action_name("seq_RootAnimation"))
                action.use_fake_user = True
                action["wot_seq_animation_unresolved"] = True
                if not resolved:
                    self.report.fail("ROOT ANIMATION unresolved: %s" % resource)
                elif not embedded_model:
                    self.report.warn("ROOT ANIMATION has no embedded model path: %s" % resource)
            else:
                self.report.ok("ROOT ANIMATION: %s -> %s | model=%s" % (
                    resource, logical_anim or os.path.basename(resolved), embedded_model))

            action[PROP_MODEL_ANIM] = True
            action[es.PROP_SEQ_ACTION_OWNER] = target.name if target is not None else root.name
            action["wot_seq_animation_resource"] = resource
            action["wot_seq_animation_compiled_resource"] = logical_anim or ""
            action["wot_seq_animation_source_file"] = resolved or ""
            action["wot_seq_animation_instance_index"] = int(index)
            action["wot_seq_root_animation"] = True
            for field in ("clipName", "speed", "layer", "blendIn", "blendOut", "blendInTime", "blendOutTime", "clipStartTime", "clipEndTime"):
                if field in fr.fields:
                    action["wot_seq_animation_" + field] = str(fr.get(field, ""))
            action[PROP_RAW_XML] = str(fr.raw_xml or "")
            marker[es.PROP_ANIM_ACTION] = action.name
            marker[es.PROP_SEQ_ROOT_ANIM_ACTION] = action.name

            start = _secs_to_frame(fr.start_time, root_start, fps)
            duration_frames = max(1.0e-3, float(fr.duration) * fps)
            speed = float(fr.number("speed", 1.0))
            if speed <= 1.0e-8:
                speed = 1.0
            try:
                bounds = tuple(float(v) for v in action.frame_range)
            except Exception:
                bounds = (0.0, max(1.0, duration_frames))
            source_start = fr.number("clipStartTime", bounds[0] / fps) * fps
            source_end = fr.number("clipEndTime", bounds[1] / fps) * fps
            if source_end <= source_start + 1.0e-6:
                source_start, source_end = bounds
            if source_end <= source_start + 1.0e-6:
                source_end = source_start + max(1.0, duration_frames)
            marker[es.PROP_SEQ_ROOT_ANIM_START] = float(start)
            marker[es.PROP_SEQ_ROOT_ANIM_END] = float(start + duration_frames)
            marker[es.PROP_SEQ_ROOT_ANIM_SPEED] = float(speed)
            marker[es.PROP_SEQ_ROOT_ANIM_CLIP_START] = float(source_start)
            marker[es.PROP_SEQ_ROOT_ANIM_CLIP_END] = float(source_end)

            if target is not None:
                marker[es.PROP_SEQ_ROOT_ANIM_TARGET] = target.name
                target.animation_data_create()
                lane = next((t for t in target.animation_data.nla_tracks if t.name == "seq_ModelAnimation"), None)
                if lane is None:
                    lane = target.animation_data.nla_tracks.new()
                    lane.name = "seq_ModelAnimation"
                lane.mute = False
                lane.is_solo = False
                strip = lane.strips.new(marker_name, int(round(start)), action)
                strip.frame_start = float(start)
                strip.action_frame_start = float(source_start)
                strip.action_frame_end = float(source_end)
                strip.frame_end = float(start + max(1.0e-3, min(duration_frames, (source_end - source_start) / speed)))
                strip.extrapolation = 'HOLD_FORWARD'
                strip.blend_type = 'REPLACE'
                strip.influence = 1.0
                strip.mute = False
                # NlaStrip is not an ID datablock in Blender 4.3 and cannot
                # reliably carry custom properties.  Keep all SEQ metadata on
                # the Action/marker; the strip only owns editable timing.
                action["wot_seq_source_start_time"] = float(fr.start_time)
                action["wot_seq_source_duration"] = float(fr.duration)
                action["wot_seq_speed"] = float(speed)
                try:
                    target.animation_data.action = None
                    target.animation_data.use_nla = True
                except Exception:
                    pass
                imported.append((marker, target, action, strip))
            else:
                imported.append((marker, None, action, None))

            # Root anim_processed intervals are authored on their own muted NLA
            # timing lanes on the SEQ Root.  Each instance gets a separate lane,
            # therefore overlapping animation-resource windows are legal.
            try:
                es._ensure_root_animation_timing_surface(marker, self.scene)
            except Exception as exc:
                self.report.warn("Root animation timing surface failed: %s" % exc)

            # Definitive hierarchy guard.  Do not rely on model-resource custom
            # properties or object names here: those can be missing/renamed by
            # individual model import paths.  Anything newly created while this
            # Root anim_processed instance was being materialized belongs below
            # its marker.  Adopt only roots of the newly-created subtree so mesh
            # parenting inside the imported model stays untouched.
            try:
                instance_new = [
                    bpy.data.objects[name]
                    for name in (set(bpy.data.objects.keys()) - instance_before_names)
                    if bpy.data.objects.get(name) is not None
                ]
                instance_set = set(instance_new)

                def _under_seq_root(item):
                    cur = item
                    seen = set()
                    while cur is not None:
                        if cur is root:
                            return True
                        try:
                            ptr = int(cur.as_pointer())
                            if ptr in seen:
                                break
                            seen.add(ptr)
                        except Exception:
                            pass
                        cur = getattr(cur, "parent", None)
                    return False

                leaked_roots = []
                for item in instance_new:
                    if item in {root, container, marker}:
                        continue
                    parent = getattr(item, "parent", None)
                    if parent in instance_set:
                        continue
                    if _under_seq_root(item):
                        continue
                    leaked_roots.append(item)

                for item in leaked_roots:
                    try:
                        world = item.matrix_world.copy()
                    except Exception:
                        world = None
                    try:
                        item.parent = marker
                        if world is not None:
                            item.matrix_world = world
                        self.report.warn(
                            "Adopted escaped Root-animation object under %s: %s" %
                            (marker.name, item.name)
                        )
                    except Exception as exc:
                        self.report.warn(
                            "Could not adopt Root-animation object %s: %s" %
                            (getattr(item, "name", "<object>"), exc)
                        )
            except Exception as exc:
                self.report.warn("Root animation hierarchy guard failed: %s" % exc)

        try:
            es._sync_internal_seq_animation_timing(self.scene, root)
        except Exception:
            pass
        return imported

    # ------------------------------------------------------------------
    # Model skeletal animation metadata.  The 3.0 SEQ editor deliberately keeps
    # bone clips as independent animation resources, not SEQ property Actions.
    # We preserve every frame as an NLA timing/resource block.  A future codec
    # can bind .anim_processed payloads to these blocks without changing the SEQ
    # document model.  Source .fbx paths from Unified Editor are not silently
    # imported as a second armature.
    # ------------------------------------------------------------------
    def _import_model_animation_track(self, obj, root, track):
        if getattr(obj, "type", "") != 'ARMATURE' or not track.frames:
            return None
        obj.animation_data_create()
        lane = next((t for t in obj.animation_data.nla_tracks if t.name == "seq_ModelAnimation"), None)
        if lane is None:
            lane = obj.animation_data.nla_tracks.new()
            lane.name = "seq_ModelAnimation"
        # The SEQ playback compiler consumes these strips explicitly.  Keeping
        # the storage lane muted prevents Blender from evaluating the same pose
        # twice beside the generated runtime Action.
        lane.mute = True
        lane.is_solo = False

        root_start = float(root.get("wot_seq_start_frame", 0.0))
        fps = _fps(self.scene)
        seq_dir = os.path.dirname(str(root.get(PROP_SOURCE_FILE, "") or ""))
        first_pose_action = None

        for index, fr in enumerate(track.frames):
            resource = safe_resource(fr.text("resourceID", ""))
            resolved, logical_anim = self.resolve_animation_resource(resource, seq_dir)
            action = None
            if resolved:
                try:
                    from ..animation_io.importer import load_bw_animation
                    action = load_bw_animation(
                        resolved,
                        logical_resource_path=logical_anim or resource,
                        target_armature=obj,
                    )
                    if not isinstance(action, bpy.types.Action):
                        action = None
                except Exception as exc:
                    self.report.warn("anim_processed import failed: %s -> %s" % (resource, exc))
                    action = None

            if action is None:
                action = bpy.data.actions.new(_unique_action_name("seq_ModelAnimation"))
                action.use_fake_user = True
                action["wot_seq_animation_unresolved"] = True
                if resource:
                    self.report.fail("ANIMATION unresolved: %s -> expected compiled .anim_processed" % resource)
            else:
                if first_pose_action is None:
                    first_pose_action = action
                self.report.ok("ANIMATION: %s -> %s" % (resource, logical_anim or os.path.basename(resolved)))

            action[PROP_MODEL_ANIM] = True
            action[es.PROP_SEQ_ACTION_OWNER] = obj.name
            action["wot_seq_animation_resource"] = resource
            action["wot_seq_animation_compiled_resource"] = logical_anim or ""
            action["wot_seq_animation_source_file"] = resolved or ""
            action["wot_seq_animation_instance_index"] = int(index)
            for field in ("clipName", "speed", "layer", "blendIn", "blendOut", "blendInTime", "blendOutTime", "clipStartTime", "clipEndTime"):
                if field in fr.fields:
                    action["wot_seq_animation_" + field] = str(fr.get(field, ""))
            action[PROP_RAW_XML] = str(fr.raw_xml or "")
            action.use_fake_user = True

            start = _secs_to_frame(fr.start_time, root_start, fps)
            duration_frames = max(1.0e-3, fr.duration * fps)
            try:
                bounds = tuple(float(v) for v in action.frame_range)
            except Exception:
                bounds = (0.0, duration_frames)
            source_start = fr.number("clipStartTime", bounds[0] / fps) * fps
            source_end = fr.number("clipEndTime", bounds[1] / fps) * fps
            if source_end <= source_start + 1.0e-6:
                source_start, source_end = bounds
            if source_end <= source_start + 1.0e-6:
                source_end = source_start + max(1.0, duration_frames)

            strip = lane.strips.new(
                os.path.basename(resource) or ("Animation %d" % (index + 1)),
                int(round(start)),
                action,
            )
            strip.frame_start = float(start)
            strip.action_frame_start = float(source_start)
            strip.action_frame_end = float(source_end)
            strip.repeat = 1.0
            strip.scale = max(1.0e-8, float(duration_frames) / float(source_end - source_start))
            strip.frame_end = float(start + duration_frames)
            strip.extrapolation = 'HOLD_FORWARD'
            strip.blend_type = 'REPLACE'
            strip.influence = 1.0
            strip.mute = False
            action['_wot_seq_pose_valid_start'] = float(strip.frame_start)
            action['_wot_seq_pose_valid_duration'] = float(strip.frame_end-strip.frame_start)
            # Blender 4.3 NlaStrip does not support IDProperties.  Storing
            # metadata here raised TypeError after the strip/action had already
            # been created, which made the generic raw-track fallback add a
            # second animation track on export.  The Action is authoritative.
            action["wot_seq_source_start_time"] = float(fr.start_time)
            action["wot_seq_source_duration"] = float(fr.duration)
            action["wot_seq_speed"] = float(fr.number("speed", 1.0))

        if first_pose_action is not None:
            try:
                es._remember_pose_action(obj, first_pose_action)
            except Exception:
                pass
        return lane

    def _store_unknown_track(self, obj, track):
        action = bpy.data.actions.new(_unique_action_name("seq_RawTrack"))
        action[es.PROP_SEQ_ACTION_OWNER] = obj.name
        action[es.PROP_SEQ_TRACK_KEY] = "RAW_%s" % re.sub(r"[^A-Za-z0-9_]", "_", str(track.name or track.type or "TRACK")).upper()
        action[es.PROP_SEQ_TRACK_LABEL] = "Raw: %s" % str(track.name or track.type or "track")
        action[es.PROP_SEQ_TRACK_MODE] = "RAW"
        action[es.PROP_SEQ_TRACK_MEMBER] = es.seq_member_type(obj)
        action[PROP_RAW_TRACK] = str(track.raw_xml or "")
        action.use_fake_user = True
        self.report.warn("Unsupported track preserved raw: %s / %s on %s" % (track.name, track.type, obj.get(es.PROP_SEQ_NAME, obj.name)))
        return action

    # ------------------------------------------------------------------
    # Nested SEQ resource instances
    # ------------------------------------------------------------------
    def _import_sequence_track(self, obj, root, track, seq_dir):
        if not es._is_seq_sequence_owner(obj):
            self.report.warn("sequence track ignored on non Root/MODEL %s" % obj.name)
            return
        fps = _fps(self.scene)
        parent_start = float(root.get("wot_seq_start_frame", 0.0))
        for index, fr in enumerate(track.frames):
            resource = str(fr.value or "").strip().replace("\\", "/")
            start = _secs_to_frame(fr.start_time, parent_start, fps)
            fallback_duration = max(fr.duration, 1.0 / fps)
            resolved = self.resolve_resource(resource, seq_dir) if resource else None
            child_root = None
            if resolved and os.path.abspath(resolved) not in self._import_stack:
                try:
                    child_root = self.import_file(
                        resolved,
                        logical_resource=resource,
                        parent_model=obj,
                        parent_start=start,
                        parent_duration=float(fr.duration),
                        parent_speed=float(fr.number("speed", 1.0)),
                        fallback_duration=fallback_duration,
                        select_after=False,
                    )
                except Exception as exc:
                    self.report.warn("Child SEQ parse/import failed; placeholder kept: %s (%s)" % (resource, exc))
            elif resolved and os.path.abspath(resolved) in self._import_stack:
                self.report.warn("Recursive SEQ cycle blocked: %s" % resource)
            if child_root is None:
                child_root = self._create_root(
                    resolved or "",
                    None,
                    logical_resource=resource,
                    parent_model=obj,
                    parent_start=start,
                    fallback_duration=fallback_duration,
                    placement_duration=float(fr.duration),
                    placement_speed=float(fr.number("speed", 1.0)),
                )
                if not resolved:
                    self.report.fail("Child SEQ unresolved: %s" % resource)
            child_root[PROP_NESTED_RESOURCE_REF] = resource
            action = es._nested_seq_action_for_root(child_root, create=True, scene=self.scene)
            if action is not None:
                action[PROP_NESTED_RESOURCE_REF] = resource
                action[PROP_NESTED_SPEED] = fr.number("speed", 1.0)
                action[PROP_SOURCE_FRAME_DURATION] = fr.duration
                action[PROP_RAW_XML] = str(fr.raw_xml or "")
            # Parent ``duration`` is an activation/truncation window, not the
            # intrinsic child resource length.  Keep both independently.
            strip = es._nested_seq_strip(
                obj, child_root, create=False, scene=self.scene,
                duration_frames=max(1.0e-3, float(fr.duration) * fps),
                speed=float(fr.number("speed", 1.0)),
            )
            if strip is not None:
                try:
                    strip.frame_start = start
                    strip.frame_end = start + max(1.0e-3, float(fr.duration) * fps)
                    es._enforce_nested_seq_strip_length(obj, child_root, strip=strip, scene=self.scene)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Per-object track dispatch
    # ------------------------------------------------------------------
    def _import_tracks(self, seq_obj, obj, root, created, seq_dir):
        light_map = {
            "color": "COLOR",
            "coneangle": "CONE_ANGLE",
            "outerradius": "OUTER_RADIUS",
            "innerradius": "INNER_RADIUS",
            "multiplier": "MULTIPLIER",
            "castshadow": "CAST_SHADOW",
            "lodshift": "LOD_SHIFT",
        }
        generic_map = {"visibility": "VISIBILITY", "volume": "VOLUME"}

        tracks = list(seq_obj.tracks)
        if obj is root and bool(root.get(es.PROP_SEQ_ROOT, False)):
            # Root Material/Visibility may target models brought by the Root's
            # animation track.  Materialize those anim_processed instances first
            # regardless of XML child order, then preserve relative order for all
            # remaining tracks.
            tracks.sort(key=lambda tr: 0 if (str(tr.type or "").strip().lower() == "animation" or str(tr.name or "").strip().lower() == "animation") else 1)
        for track in tracks:
            name = str(track.name or "").strip()
            lname = name.lower()
            ttype = str(track.type or "").strip().lower()
            try:
                if self._import_transform_track(obj, root, track):
                    continue
                if lname == "attach" or ttype == "attach":
                    self._import_attach_track(obj, root, track, created)
                    continue
                if ttype == "sequence" or lname == "sequence":
                    self._import_sequence_track(obj, root, track, seq_dir)
                    continue
                if ttype == "animation" or lname == "animation":
                    if obj is root and bool(root.get(es.PROP_SEQ_ROOT, False)):
                        self._import_root_animation_track(root, track)
                    else:
                        self._import_model_animation_track(obj, root, track)
                    continue
                if lname.startswith("material property") or track.property:
                    self._import_material_track(obj, root, track)
                    continue
                if es.seq_member_type(obj) == es.MEMBER_SOUND and ttype == "rtpc_value":
                    self._import_value_track(obj, root, track, "RTPC", str(track.name or "Rtpc"))
                    continue
                if es.seq_member_type(obj) == es.MEMBER_SOUND and ttype == "switch":
                    self._import_switch_track(obj, root, track)
                    continue
                if es.seq_member_type(obj) == es.MEMBER_SOUND and ttype == "sound":
                    self._import_sound_track(obj, root, track)
                    continue
                key = None
                member_kind = es.seq_member_type(obj)
                if member_kind == es.MEMBER_LIGHT:
                    key = light_map.get(lname)
                elif member_kind == es.MEMBER_PARTICLE and lname == "emission":
                    key = "EMISSION"
                if key is None:
                    key = generic_map.get(lname)
                if key is not None and es._seq_track_def(es.seq_member_type(obj), key) is not None:
                    self._import_value_track(obj, root, track, key)
                    continue
                self._store_unknown_track(obj, track)
            except Exception as exc:
                self.report.warn("Track import failed/preserved raw: %s/%s on %s -> %s" % (name, ttype, seq_obj.name, exc))
                self._store_unknown_track(obj, track)

    # ------------------------------------------------------------------
    # Document import
    # ------------------------------------------------------------------
    def _repair_root_animation_hierarchy(self, root, newly_created_names):
        """Keep Root anim_processed models strictly inside the SEQ hierarchy.

        Some model-import paths can leave an additional top-level Armature even
        when the explicit animation target was parented correctly.  Only touch
        objects created by this import and only when their source model matches
        a Root-animation embedded model, so unrelated scene objects are safe.
        """
        if root is None:
            return

        def is_under(obj, ancestor):
            cur = obj
            seen = set()
            while cur is not None:
                if cur is ancestor:
                    return True
                try:
                    ptr = int(cur.as_pointer())
                    if ptr in seen:
                        break
                    seen.add(ptr)
                except Exception:
                    pass
                cur = getattr(cur, "parent", None)
            return False

        def norm_path(value):
            try:
                return os.path.normcase(os.path.abspath(os.fspath(value or "")))
            except Exception:
                return str(value or "").replace("\\", "/").casefold()

        marker_targets = []
        embedded_paths = {}
        for marker in es._iter_root_animation_markers(root):
            target = es._root_animation_target(marker)
            if target is None:
                continue
            marker_targets.append(target)
            try:
                internal_nodes = [target] + list(getattr(target, "children_recursive", ()))
                for item in internal_nodes:
                    try:
                        item[es.PROP_SEQ_INTERNAL_ANIM_TARGET] = True
                        for key in (es.PROP_SEQ_MEMBER, es.PROP_SEQ_NAME, es.PROP_SEQ_RESOURCE):
                            if key in item:
                                del item[key]
                    except Exception:
                        pass
                if target.parent is not marker:
                    target.parent = marker
                    target.matrix_parent_inverse = Matrix.Identity(4)
                    target.location = (0.0, 0.0, 0.0)
                    target.rotation_mode = 'XYZ'
                    target.rotation_euler = (0.0, 0.0, 0.0)
                    target.scale = (1.0, 1.0, 1.0)
            except Exception:
                pass
            src = norm_path(target.get("bw_model_source_path", ""))
            if src:
                embedded_paths.setdefault(src, []).append((marker, target))

        if not embedded_paths:
            return

        new_objects = []
        for name in tuple(newly_created_names or ()):
            obj = bpy.data.objects.get(name)
            if obj is not None and obj is not root:
                new_objects.append(obj)

        # First, adopt any matching target that still escaped to collection root.
        for obj in tuple(new_objects):
            if is_under(obj, root):
                continue
            src = norm_path(obj.get("bw_model_source_path", ""))
            matches = embedded_paths.get(src, ())
            if not matches:
                continue
            # If this exact object is the marker target, repair the parent.
            exact = next(((marker, target) for marker, target in matches if target is obj), None)
            if exact is not None:
                marker, _target = exact
                try:
                    obj.parent = marker
                    obj.matrix_parent_inverse = Matrix.Identity(4)
                    obj.location = (0.0, 0.0, 0.0)
                    obj.rotation_mode = 'XYZ'
                    obj.rotation_euler = (0.0, 0.0, 0.0)
                    obj.scale = (1.0, 1.0, 1.0)
                except Exception:
                    pass
                continue

            # Otherwise it is a second import of a model already represented by
            # a marker target. Remove only this newly-created duplicate subtree.
            try:
                subtree = list(obj.children_recursive)
            except Exception:
                subtree = []
            for child in reversed(subtree):
                try:
                    bpy.data.objects.remove(child, do_unlink=True)
                except Exception:
                    pass
            try:
                stray_name = str(getattr(obj, "name", "<model>"))
            except Exception:
                stray_name = "<model>"
            try:
                bpy.data.objects.remove(obj, do_unlink=True)
                self.report.warn("Removed stray duplicate Root-animation model: %s" % stray_name)
            except Exception:
                pass

    def import_file(self, filepath, *, logical_resource="", parent_model=None, parent_start=None,
                    parent_duration=None, parent_speed=1.0, fallback_duration=None, select_after=False):
        filepath = os.path.abspath(os.fspath(filepath)) if filepath else ""
        import_before_names = set(bpy.data.objects.keys())
        document = None
        if filepath and os.path.isfile(filepath):
            document = self._document_cache.get(filepath)
            if document is None:
                document = read_seq_document(filepath)
                self._document_cache[filepath] = document
        if document is None:
            root = self._create_root(
                filepath, None, logical_resource, parent_model, parent_start, fallback_duration,
                placement_duration=parent_duration, placement_speed=parent_speed,
            )
            return root

        self._import_stack.append(filepath)
        try:
            root = self._create_root(
                filepath, document, logical_resource, parent_model, parent_start, fallback_duration,
                placement_duration=parent_duration, placement_speed=parent_speed,
            )
            seq_dir = os.path.dirname(filepath)
            created = {}
            # Unified Editor serializes one special resource-less MODEL named
            # ``Root``.  It is the .seq resource itself, not a fifth child model.
            # Bind that record onto our Armature SEQ root so Root transforms move
            # every direct sequenceObject exactly as they do in-engine.
            for order, seq_obj in enumerate(document.objects):
                is_resource_root = (
                    str(seq_obj.type or "").strip().lower() == "model" and
                    str(seq_obj.name or "").strip().casefold() == "root" and
                    not str(seq_obj.resource or "").strip()
                )
                if is_resource_root:
                    obj = root
                    root[es.PROP_SEQ_ROOT_SYMBOLIC_NAME] = str(seq_obj.name or "Root")
                    root[es.PROP_SEQ_CAST_SHADOW] = bool(seq_obj.casts_shadow)
                    root[PROP_CAST_SHADOW_PRESENT] = bool(getattr(seq_obj, "casts_shadow_present", False))
                    _mark_import_meta(root, seq_obj.raw_xml, order, seq_obj.editor_activated, seq_obj.editor_solo)
                    for key, value in seq_obj.fields.items():
                        if key in {"name", "type", "resource", "castsShadow", "lightType"}:
                            continue
                        try:
                            root["wot_seq_field_" + re.sub(r"[^A-Za-z0-9_]", "_", key)] = str(value)
                        except Exception:
                            pass
                    self.report.ok("SEQ Root: %s" % str(seq_obj.name or "Root"))
                else:
                    obj = self._create_member(seq_obj, root, seq_dir, order)
                created[seq_obj.name] = obj

            # Second pass: materialize tracks after all targets exist.  The Root
            # record therefore writes its transform/animation onto the SEQ root.
            for seq_obj in document.objects:
                obj = created.get(seq_obj.name)
                if obj is None:
                    continue
                self._import_tracks(seq_obj, obj, root, created, seq_dir)

            self._repair_root_animation_hierarchy(
                root, set(bpy.data.objects.keys()) - import_before_names
            )

            # Export baselines are captured only after every imported track has
            # been materialized, so a later static edit can be distinguished
            # from an untouched engine/import default without inventing tracks.
            _snapshot_export_baseline(root)
            for obj in created.values():
                if obj is not root:
                    _snapshot_export_baseline(obj)

            es.recompute_seq_timing(root, self.scene)
            self.report.ok("SEQ: %s | %.6fs | %d objects" % (
                logical_resource or os.path.basename(filepath), document.duration, len(document.objects)))
            if select_after:
                self._select_root(root)
            return root
        finally:
            if self._import_stack and self._import_stack[-1] == filepath:
                self._import_stack.pop()
            elif filepath in self._import_stack:
                self._import_stack.remove(filepath)

    def _select_root(self, root):
        try:
            for obj in self.context.selected_objects:
                obj.select_set(False)
        except Exception:
            pass
        try:
            root.select_set(True)
            self.context.view_layer.objects.active = root
            es.sync_selected_animation_timing(self.context, force=True)
            self.scene.frame_set(int(round(float(root.get("wot_seq_start_frame", 0.0)))))
        except Exception:
            pass


def add_root_animation_processed(root, resource_path, start_frame, end_frame, speed=1.0, context=None):
    """Author/import one special anim_processed instance directly under a SEQ Root.

    This is the editor-facing bridge used by Shift+N.  It deliberately reuses
    the same resource resolution/model-from-animation-header path as .seq import
    so hand-authored and imported Root animations have identical hierarchy.
    Returns ``(marker, report)``.
    """
    context = context or bpy.context
    if root is None or not bool(root.get(es.PROP_SEQ_ROOT, False)):
        raise ValueError("Select a WoT SEQ Root")
    resource_path = logical_resource(resource_path)
    if not resource_path:
        raise ValueError("anim_processed resource path is required")
    fps = _fps(context.scene)
    root_start = float(root.get("wot_seq_start_frame", 0.0) or 0.0)
    start_frame = float(start_frame)
    end_frame = max(start_frame + 1.0e-3, float(end_frame))
    fields = OrderedDict((
        ("startTime", "%.6f" % ((start_frame - root_start) / fps)),
        ("duration", "%.6f" % ((end_frame - start_frame) / fps)),
        ("resourceID", resource_path),
        ("clipName", ""),
        ("speed", "%.6f" % float(speed or 1.0)),
        ("layer", "0"),
        ("blendIn", "constant"),
        ("blendOut", "constant"),
        ("blendInTime", "0.000000"),
        ("blendOutTime", "0.000000"),
    ))
    frame = SeqFrame(fields=fields, raw_xml="")
    track = SeqTrack(name="animation", type="animation", frames=[frame], fields=OrderedDict((("name", "animation"), ("type", "animation"))))
    report = ImportReport(str(root.get(es.PROP_SEQ_NAME, root.name) or root.name))
    importer = Seq3Importer(context, report)

    # Manual Root Animation authoring is stricter than passive file import:
    # this special slot is only meaningful for anim_processed resources that
    # embed a real model path. Reject the expected bad cases up front so Blender
    # shows one readable warning instead of an animation-loader traceback.
    seq_dir = os.path.dirname(str(root.get(PROP_SOURCE_FILE, "") or ""))
    resolved, logical_anim = importer.resolve_animation_resource(resource_path, seq_dir)
    if not resolved:
        msg = "anim_processed bulunamadı: %s" % resource_path
        report.fail(msg)
        print("[WoT SEQ] Root Animation skipped: %s" % msg)
        return None, report
    embedded_model = importer._peek_animation_model_path(resolved)
    if not embedded_model:
        msg = "Bu anim_processed bir model resource yolu içermiyor; SEQ Root Animation olarak kullanılamaz."
        report.fail(msg)
        print("[WoT SEQ] Root Animation skipped: %s" % msg)
        return None, report
    model_resolved = importer.resolve_resource(embedded_model, os.path.dirname(resolved))
    if not model_resolved:
        msg = "anim_processed içindeki model bulunamadı: %s" % embedded_model
        report.fail(msg)
        print("[WoT SEQ] Root Animation skipped: %s" % msg)
        return None, report

    result = importer._import_root_animation_track(root, track) or []
    marker = result[0][0] if result else None
    imported_action = result[0][2] if result else None
    target = es._root_animation_target(marker) if marker is not None else None
    unresolved = bool(imported_action and imported_action.get("wot_seq_animation_unresolved", False))
    if marker is not None and (target is None or unresolved):
        msg = "anim_processed modeli/kemik animasyonu kullanılabilir biçimde yüklenemedi: %s" % embedded_model
        report.fail(msg)
        print("[WoT SEQ] Root Animation skipped: %s" % msg)
        try:
            timing_action = es._root_animation_timing_action(marker, root, create=False)
            if root.animation_data is not None:
                for nla_track in list(root.animation_data.nla_tracks):
                    if any(getattr(st, "action", None) is timing_action for st in getattr(nla_track, "strips", ())):
                        root.animation_data.nla_tracks.remove(nla_track)
            if timing_action is not None and timing_action.users == 0:
                bpy.data.actions.remove(timing_action)
        except Exception:
            pass
        if imported_action is not None and bool(imported_action.get("wot_seq_animation_unresolved", False)):
            try:
                bpy.data.actions.remove(imported_action)
            except Exception:
                pass
        objects = []
        if target is not None:
            try:
                objects.extend(list(target.children_recursive))
            except Exception:
                pass
            objects.append(target)
        for obj in reversed(objects):
            try:
                bpy.data.objects.remove(obj, do_unlink=True)
            except Exception:
                pass
        try:
            bpy.data.objects.remove(marker, do_unlink=True)
        except Exception:
            pass
        marker = None
    if marker is not None:
        try:
            es._sync_internal_seq_animation_timing(context.scene, es._active_seq_root_from_context(context))
        except Exception:
            pass
    return marker, report


def load_bw_sequence(filepath):
    """Import one .seq using the 3.0 editor contract; recursively load child SEQs."""
    seq_name = os.path.splitext(os.path.basename(os.fspath(filepath)))[0]
    report = ImportReport(seq_name)
    importer = Seq3Importer(bpy.context, report)
    try:
        root = importer.import_file(filepath, select_after=True)
        if root is None:
            report.fail("No root was created")
            report.write_to_blender()
            return {'CANCELLED'}
        report.write_to_blender()
        return {'FINISHED'}
    except Exception as exc:
        report.fail("Fatal import error: %s" % exc)
        report.fail(traceback.format_exc())
        report.write_to_blender()
        traceback.print_exc()
        return {'CANCELLED'}


__all__ = ["ImportReport", "Seq3Importer", "add_root_animation_processed", "load_bw_sequence"]
