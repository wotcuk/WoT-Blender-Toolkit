# -*- coding: utf-8 -*-
"""Blender 3.0 SEQ editor -> BigWorld ``.seq`` exporter.

This exporter is deliberately built on the new ``editor_structure`` contract;
it does not call or depend on the legacy sequence layer.  Imported raw XML is
used only as lossless passthrough for fields/tracks the current editor does not
understand, and for unchanged authored curves where preserving the exact WG
source tangent representation is preferable to re-deriving it.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import traceback
import xml.etree.ElementTree as ET
from pathlib import Path

import bpy
from mathutils import Matrix, Euler, Quaternion

from . import editor_structure as es
from .codec import read_xml_root, write_xml_root
from .resource_paths import logical_resource, safe_resource

try:
    from ..prefab.transforms import C_BW_TO_BL
except Exception:
    C_BW_TO_BL = Matrix(((1.0, 0.0, 0.0, 0.0),
                         (0.0, 0.0, 1.0, 0.0),
                         (0.0, 1.0, 0.0, 0.0),
                         (0.0, 0.0, 0.0, 1.0)))


PROP_RAW_XML = "wot_seq_raw_xml"
PROP_RAW_TRACK = "wot_seq_raw_track"
PROP_IMPORT_ORDER = "wot_seq_import_order"
PROP_IMPORTED = "wot_seq_imported_object"
PROP_BASELINE = "wot_seq_export_baseline_json"
PROP_IMPORT_FINGERPRINT = "wot_seq_import_fingerprint"
PROP_SOURCE_FILE = "wot_seq_source_file"
PROP_NESTED_RESOURCE_REF = "wot_seq_nested_resource_ref"
PROP_NESTED_SPEED = "wot_seq_nested_speed"
PROP_SWITCH_PAYLOADS = "wot_seq_switch_payloads"
PROP_CAST_SHADOW_PRESENT = "wot_seq_cast_shadow_present"


def _fps(scene):
    base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
    fps = float(getattr(scene.render, "fps", 30.0) or 30.0) / base
    return fps if fps > 0.0 else 30.0


def _safe_name(value, fallback="resource"):
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "").strip())
    text = text.strip("._")
    return text or fallback


def _fmt_float(value):
    value = 0.0 if abs(float(value)) < 0.0000005 else float(value)
    return "%.6f" % value


def _set_text(parent, tag, value):
    node = ET.SubElement(parent, tag)
    node.text = str(value)
    return node


def _editor_only(parent, activated=True, solo=False):
    node = ET.SubElement(parent, "editorOnly")
    _set_text(node, "activated", "true" if activated else "false")
    _set_text(node, "solo", "true" if solo else "false")
    return node


def _parse_xml_fragment(text, expected=None):
    text = str(text or "").strip()
    if not text:
        return None
    try:
        node = ET.fromstring(text)
        if expected and str(node.tag) != expected:
            return None
        return node
    except Exception:
        return None


def _raw_animation_frame(action):
    if action is None:
        return None
    return _parse_xml_fragment(action.get(PROP_RAW_XML, ""), "frame")


def _raw_number_text_if_close(raw_frame, tag, current, tol=2.1e-6):
    """Preserve imported WG decimal text when the Blender value is unchanged.

    Blender frame/seconds conversion can turn e.g. 14.300000 into 14.300001.
    That tiny drift is not an edit, so an untouched import should keep the
    source decimal exactly.  Real timeline edits are much larger than this
    tolerance and are serialized from the current Blender value instead.
    """
    if raw_frame is not None:
        node = raw_frame.find(tag)
        if node is not None:
            text = str(node.text or "").strip()
            try:
                if abs(float(text) - float(current)) <= tol:
                    return text
            except Exception:
                pass
    return _fmt_float(current)


def _clone(node):
    return ET.fromstring(ET.tostring(node, encoding="utf-8")) if node is not None else None


def _action_fcurves(action):
    try:
        return tuple(action.fcurves)
    except Exception:
        return ()


def action_fingerprint(action):
    """Stable edit fingerprint used by importer/exporter lossless passthrough."""
    if action is None:
        return ""
    rows = []
    for fc in sorted(_action_fcurves(action), key=lambda c: (str(c.data_path), int(c.array_index))):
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
    raw = repr(tuple(rows)).encode("utf-8", "replace")
    return hashlib.sha1(raw).hexdigest()


def _action_unchanged(action):
    try:
        old = str(action.get(PROP_IMPORT_FINGERPRINT, "") or "")
    except Exception:
        old = ""
    return bool(old and old == action_fingerprint(action))


def _root_for(context=None, root=None):
    if root is not None and bool(root.get(es.PROP_SEQ_ROOT, False)):
        return root
    context = context or bpy.context
    obj = getattr(context, "active_object", None)
    if obj is None:
        return None
    if bool(obj.get(es.PROP_SEQ_ROOT, False)):
        return obj
    return es.find_seq_root(obj)


def _root_start(root):
    try:
        return float(root.get("wot_seq_start_frame", 0.0) or 0.0)
    except Exception:
        return 0.0


def _root_end(root, scene):
    try:
        return float(root.get("wot_seq_end_frame", scene.frame_end) or scene.frame_end)
    except Exception:
        return float(scene.frame_end)


def _local_seconds(frame, root, fps):
    return (float(frame) - _root_start(root)) / float(fps)


def _member_order(obj):
    try:
        return (0, int(obj.get(PROP_IMPORT_ORDER)))
    except Exception:
        return (1, str(getattr(obj, "name", "")))


def _is_root_animation_internal_object(obj, root):
    if obj is None or root is None:
        return False
    try:
        if bool(obj.get(es.PROP_SEQ_INTERNAL_ANIM_TARGET, False)):
            return True
        if str(obj.get("wot_seq_root_animation_owner", "") or "") == str(root.name):
            return True
    except Exception:
        pass
    cur = getattr(obj, "parent", None)
    seen = set()
    while cur is not None and cur is not root:
        try:
            ptr = int(cur.as_pointer())
            if ptr in seen:
                break
            seen.add(ptr)
        except Exception:
            pass
        try:
            if bool(cur.get(es.PROP_SEQ_ROOT_ANIM_INSTANCE, False)) or bool(cur.get(es.PROP_ANIM_CONTAINER, False)):
                return True
        except Exception:
            pass
        cur = getattr(cur, "parent", None)
    return False


def _direct_members(root):
    result = []
    for obj in bpy.data.objects:
        if obj is root:
            continue
        try:
            if bool(obj.get(es.PROP_SEQ_ROOT, False)):
                continue
            if _is_root_animation_internal_object(obj, root):
                continue
            if not obj.get(es.PROP_SEQ_MEMBER):
                continue
            if es.find_seq_root(obj) is not root:
                continue
        except Exception:
            continue
        result.append(obj)
    result.sort(key=_member_order)
    return result


def _bool_prop(obj, key, default=False):
    try:
        return bool(obj.get(key, default))
    except Exception:
        return bool(default)


def _raw_object_extras(obj):
    """Clone unknown object-level fields from imported XML, excluding tracks."""
    raw = _parse_xml_fragment(obj.get(PROP_RAW_XML, "") if obj is not None else "", "sequenceObject")
    if raw is None:
        return []
    known = {"name", "type", "editorOnly", "resource", "castsShadow", "lightType", "track"}
    return [_clone(ch) for ch in list(raw) if str(ch.tag) not in known]


def _track_node(name, type_name, identifier="", property_name=""):
    node = ET.Element("track")
    _set_text(node, "name", name)
    _set_text(node, "type", type_name)
    if identifier:
        _set_text(node, "identifier", identifier)
    if property_name:
        _set_text(node, "property", property_name)
    return node


def _frame_node(start_time, value=None, duration=None):
    fr = ET.Element("frame")
    _set_text(fr, "startTime", _fmt_float(start_time))
    if duration is not None:
        _set_text(fr, "duration", _fmt_float(duration))
    if value is not None:
        _set_text(fr, "value", value)
    return fr


def _fc_find(action, data_path, index=0):
    try:
        fc = action.fcurves.find(data_path, index=int(index))
        if fc is not None:
            return fc
    except Exception:
        pass
    for fc in _action_fcurves(action):
        try:
            if str(fc.data_path) == str(data_path) and int(fc.array_index) == int(index):
                return fc
        except Exception:
            pass
    return None


def _point_slope(kp, side="out"):
    try:
        x = float(kp.co.x); y = float(kp.co.y)
        h = kp.handle_right if side == "out" else kp.handle_left
        hx = float(h.x); hy = float(h.y)
        dx = hx - x
        if abs(dx) < 1.0e-8:
            return 0.0
        return (hy - y) / dx
    except Exception:
        return 0.0


def _key_frames_from_curves(curves):
    frames = set()
    for fc in curves:
        if fc is None:
            continue
        for kp in getattr(fc, "keyframe_points", ()):
            try:
                frames.add(round(float(kp.co.x), 7))
            except Exception:
                pass
    return sorted(frames)


def _keypoint_at(fc, frame):
    if fc is None:
        return None
    for kp in getattr(fc, "keyframe_points", ()):
        try:
            if abs(float(kp.co.x) - float(frame)) <= 1.0e-5:
                return kp
        except Exception:
            pass
    return None


def _eval(fc, frame, default=0.0):
    if fc is None:
        return float(default)
    try:
        return float(fc.evaluate(float(frame)))
    except Exception:
        return float(default)


def _slope_at(fc, frame, side="out"):
    kp = _keypoint_at(fc, frame)
    if kp is not None:
        return _point_slope(kp, side)
    # Rare unsynchronised vector channel: derive a local numerical slope.
    if fc is None:
        return 0.0
    eps = 1.0e-3
    try:
        return (float(fc.evaluate(frame + eps)) - float(fc.evaluate(frame - eps))) / (2.0 * eps)
    except Exception:
        return 0.0


def _append_tangents(frame_node, in_vals, out_vals, mode=0):
    _set_text(frame_node, "inTangent", " ".join(_fmt_float(v) for v in in_vals))
    _set_text(frame_node, "outTangent", " ".join(_fmt_float(v) for v in out_vals))
    _set_text(frame_node, "tangentMode", str(int(mode)))


def _raw_track_from_action(action, key=None):
    if action is None or not _action_unchanged(action):
        return None
    if key:
        raw = str(action.get("wot_seq_import_raw_%s" % key, "") or "")
    else:
        raw = str(action.get(PROP_RAW_TRACK, "") or "")
    return _parse_xml_fragment(raw, "track")


def _transform_track_from_action(action, root, scene, name):
    raw = _raw_track_from_action(action, name)
    if raw is not None:
        return raw
    fps = _fps(scene)
    if name == "position":
        curves = [_fc_find(action, "location", i) for i in range(3)]
    elif name == "scale":
        curves = [_fc_find(action, "scale", i) for i in range(3)]
    elif name == "rotationEuler":
        curves = [_fc_find(action, "rotation_euler", i) for i in range(3)]
    elif name == "rotation":
        curves = [_fc_find(action, "rotation_quaternion", i) for i in range(4)]
    else:
        return None
    if not any(curves):
        return None
    frames = _key_frames_from_curves(curves)
    if not frames:
        return None
    track = _track_node(name, "vector4" if name == "rotation" else "vector3")
    for frame in frames:
        if name in {"position", "scale"}:
            vals_bl = [_eval(curves[i], frame, 0.0 if name == "position" else 1.0) for i in range(3)]
            vals = (vals_bl[0], vals_bl[2], vals_bl[1])
            sin_bl = [_slope_at(curves[i], frame, "in") * fps for i in range(3)]
            sout_bl = [_slope_at(curves[i], frame, "out") * fps for i in range(3)]
            ins = (sin_bl[0], sin_bl[2], sin_bl[1])
            outs = (sout_bl[0], sout_bl[2], sout_bl[1])
        elif name == "rotationEuler":
            vals_bl = [_eval(curves[i], frame, 0.0) for i in range(3)]
            # Exact inverse of the signed/winding-preserving mapping used by the
            # importer: Blender (x,y,z) ~= BigWorld (-x,-z,-y).
            vals = tuple(math.degrees(v) for v in (-vals_bl[0], -vals_bl[2], -vals_bl[1]))
            sin_bl = [_slope_at(curves[i], frame, "in") * fps for i in range(3)]
            sout_bl = [_slope_at(curves[i], frame, "out") * fps for i in range(3)]
            ins = tuple(math.degrees(v) for v in (-sin_bl[0], -sin_bl[2], -sin_bl[1]))
            outs = tuple(math.degrees(v) for v in (-sout_bl[0], -sout_bl[2], -sout_bl[1]))
        else:
            wxyz = [_eval(curves[i], frame, 1.0 if i == 0 else 0.0) for i in range(4)]
            q = Quaternion(tuple(wxyz)); q.normalize()
            bw = (C_BW_TO_BL @ q.to_matrix().to_4x4() @ C_BW_TO_BL).to_quaternion(); bw.normalize()
            vals = (bw.x, bw.y, bw.z, bw.w)
            # Component derivatives do not transform linearly through a basis
            # change. Newly-authored quaternion keys are still valid with zero
            # tangents; imported untouched quaternion tracks take the raw path.
            ins = outs = (0.0, 0.0, 0.0, 0.0)
        fr = _frame_node(_local_seconds(frame, root, fps), " ".join(_fmt_float(v) for v in vals))
        _append_tangents(fr, ins, outs, 0)
        track.append(fr)
    return track


def _static_transform_track(obj, root, scene, name):
    fps = _fps(scene)
    t = 0.0
    if name == "position":
        v = tuple(float(x) for x in obj.location)
        vals = (v[0], v[2], v[1])
    elif name == "scale":
        v = tuple(float(x) for x in obj.scale)
        vals = (v[0], v[2], v[1])
    elif name == "rotationEuler":
        if getattr(obj, "rotation_mode", "XYZ") == 'QUATERNION':
            return None
        v = tuple(float(x) for x in obj.rotation_euler)
        vals = tuple(math.degrees(x) for x in (-v[0], -v[2], -v[1]))
    else:
        if getattr(obj, "rotation_mode", "XYZ") != 'QUATERNION':
            return None
        q = obj.rotation_quaternion.copy(); q.normalize()
        bw = (C_BW_TO_BL @ q.to_matrix().to_4x4() @ C_BW_TO_BL).to_quaternion(); bw.normalize()
        vals = (bw.x, bw.y, bw.z, bw.w)
    track = _track_node(name, "vector4" if name == "rotation" else "vector3")
    fr = _frame_node(t, " ".join(_fmt_float(v) for v in vals))
    _append_tangents(fr, [0.0] * len(vals), [0.0] * len(vals), 0)
    track.append(fr)
    return track


def _baseline(obj):
    try:
        raw = str(obj.get(PROP_BASELINE, "") or "")
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _vec_changed(a, b, eps=1.0e-6):
    if a is None or b is None or len(a) != len(b):
        return True
    return any(abs(float(x)-float(y)) > eps for x, y in zip(a, b))


def _should_emit_static_transform(obj, name):
    base = _baseline(obj)
    imported = _bool_prop(obj, PROP_IMPORTED, False)
    if name == "position":
        cur = list(obj.location); default = [0.0, 0.0, 0.0]
        old = (base or {}).get("location")
    elif name == "scale":
        cur = list(obj.scale); default = [1.0, 1.0, 1.0]
        old = (base or {}).get("scale")
    elif name == "rotationEuler":
        if getattr(obj, "rotation_mode", "XYZ") == 'QUATERNION': return False
        cur = list(obj.rotation_euler); default = [0.0, 0.0, 0.0]
        old = (base or {}).get("rotation_euler")
    else:
        if getattr(obj, "rotation_mode", "XYZ") != 'QUATERNION': return False
        cur = list(obj.rotation_quaternion); default = [1.0, 0.0, 0.0, 0.0]
        old = (base or {}).get("rotation_quaternion")
    if imported:
        return bool(old is not None and _vec_changed(cur, old))
    return _vec_changed(cur, default)


def _transform_tracks(obj, root, scene):
    if obj is root:
        action = es._root_direct_transform_action(root, create=False)
        allowed = ("position", "rotationEuler", "rotation", "scale")
    else:
        action = es._get_seq_transform_action(obj, create=False)
        kind = es.seq_member_type(obj)
        allowed = {
            es.MEMBER_MODEL: ("position", "rotationEuler", "rotation", "scale"),
            es.MEMBER_PARTICLE: ("position", "rotationEuler", "rotation"),
            es.MEMBER_LIGHT: ("position", "rotationEuler", "rotation"),
            es.MEMBER_SOUND: ("position",),
        }.get(kind, ())
    out = []
    for name in allowed:
        tr = _transform_track_from_action(action, root, scene, name) if action is not None else None
        if tr is None and _should_emit_static_transform(obj, name):
            tr = _static_transform_track(obj, root, scene, name)
        if tr is not None:
            out.append(tr)
    return out


_VALUE_TRACK_XML = {
    "VISIBILITY": ("visibility", "bool"),
    "COLOR": ("color", "vector4"),
    "CONE_ANGLE": ("coneAngle", "float"),
    "OUTER_RADIUS": ("outerRadius", "float"),
    "INNER_RADIUS": ("innerRadius", "float"),
    "MULTIPLIER": ("multiplier", "float"),
    "CAST_SHADOW": ("castShadow", "bool"),
    "LOD_SHIFT": ("lodShift", "float"),
    "EMISSION": ("emission", "float"),
    "VOLUME": ("volume", "float"),
}


def _action_value_track(obj, root, scene, action, name, type_name):
    raw = _raw_track_from_action(action)
    if raw is not None:
        return raw
    key = str(action.get(es.PROP_SEQ_TRACK_KEY, "") or "").upper()
    mode = str(action.get(es.PROP_SEQ_TRACK_MODE, "CURVE") or "CURVE").upper()
    prop = str(action.get(es.PROP_SEQ_VALUE_PROP, "") or "")
    if not prop:
        try:
            prop, _ = es._ensure_seq_value_property(obj, action, key, mode)
        except Exception:
            return None
    path = '["%s"]' % prop.replace('"', '\\"')
    value_type = str(action.get(es.PROP_SEQ_VALUE_TYPE, "") or "")
    channels = 4 if value_type in {"COLOR", "VECTOR4"} or type_name == "vector4" else 1
    curves = [_fc_find(action, path, i) for i in range(channels)]
    frames = _key_frames_from_curves(curves)
    if not frames:
        return None
    fps = _fps(scene)
    track = _track_node(name, type_name)
    for frame in frames:
        vals = [_eval(curves[i], frame, 0.0) for i in range(channels)]
        if type_name == "bool":
            fr = _frame_node(_local_seconds(frame, root, fps), "true" if vals[0] >= 0.5 else "false")
        else:
            text = _fmt_float(vals[0]) if channels == 1 else " ".join(_fmt_float(v) for v in vals)
            fr = _frame_node(_local_seconds(frame, root, fps), text)
            ins = [_slope_at(curves[i], frame, "in") * fps for i in range(channels)]
            outs = [_slope_at(curves[i], frame, "out") * fps for i in range(channels)]
            _append_tangents(fr, ins, outs, 0)
        track.append(fr)
    return track


def _static_value(obj, key):
    try:
        return es._track_default_value(obj, key)
    except Exception:
        return 0.0


def _static_value_changed(obj, key):
    base = _baseline(obj)
    imported = _bool_prop(obj, PROP_IMPORTED, False)
    cur = _static_value(obj, key)
    if imported:
        old = (base or {}).get("values", {}).get(key)
        if old is None:
            return False
        if isinstance(cur, (list, tuple)):
            return _vec_changed(list(cur), list(old))
        try:
            return abs(float(cur) - float(old)) > 1.0e-6
        except Exception:
            return bool(cur) != bool(old)
    # For newly-authored lights write their static authored state explicitly so
    # the game does not depend on undocumented engine defaults.
    if es.seq_member_type(obj) == es.MEMBER_LIGHT:
        return key in {"COLOR", "CONE_ANGLE", "OUTER_RADIUS", "INNER_RADIUS", "MULTIPLIER", "CAST_SHADOW", "LOD_SHIFT"}
    defaults = {"VISIBILITY": True, "EMISSION": 1.0, "VOLUME": 1.0}
    d = defaults.get(key, 0.0)
    if isinstance(cur, (list, tuple)):
        return _vec_changed(cur, d if isinstance(d, (list, tuple)) else [d] * len(cur))
    try:
        return abs(float(cur) - float(d)) > 1.0e-6
    except Exception:
        return bool(cur) != bool(d)


def _static_value_track(obj, key, name, type_name):
    v = _static_value(obj, key)
    tr = _track_node(name, type_name)
    if type_name == "bool":
        fr = _frame_node(0.0, "true" if bool(v) else "false")
    else:
        if isinstance(v, (list, tuple)):
            text = " ".join(_fmt_float(x) for x in v)
            count = len(v)
        else:
            text = _fmt_float(v); count = 1
        fr = _frame_node(0.0, text)
        _append_tangents(fr, [0.0] * count, [0.0] * count, 0)
    tr.append(fr)
    return tr


def _value_tracks(obj, root, scene):
    out = []
    existing_keys = set()
    for action in es._iter_seq_track_actions(obj) or ():
        key = str(action.get(es.PROP_SEQ_TRACK_KEY, "") or "").upper()
        if key in _VALUE_TRACK_XML:
            name, typ = _VALUE_TRACK_XML[key]
            tr = _action_value_track(obj, root, scene, action, name, typ)
            if tr is not None:
                out.append(tr); existing_keys.add(key)
    kind = es.seq_member_type(obj)
    allowed = {
        es.MEMBER_MODEL: {"VISIBILITY"},
        es.MEMBER_PARTICLE: {"EMISSION"},
        es.MEMBER_LIGHT: {"COLOR", "CONE_ANGLE", "OUTER_RADIUS", "INNER_RADIUS", "MULTIPLIER", "CAST_SHADOW", "LOD_SHIFT"},
        es.MEMBER_SOUND: {"VOLUME"},
    }.get(kind, set())
    if obj is root:
        allowed = {"VISIBILITY"}
    for key in sorted(allowed):
        if key in existing_keys or not _static_value_changed(obj, key):
            continue
        name, typ = _VALUE_TRACK_XML[key]
        out.append(_static_value_track(obj, key, name, typ))
    return out


def _switch_payloads(action):
    try:
        raw = str(action.get(PROP_SWITCH_PAYLOADS, "") or "")
        data = json.loads(raw) if raw else {}
        return {str(k): str(v) for k, v in dict(data).items()}
    except Exception:
        return {}


def _sound_rtpc_switch_tracks(obj, root, scene):
    out = []
    fps = _fps(scene)
    for action in es._iter_seq_track_actions(obj) or ():
        key = str(action.get(es.PROP_SEQ_TRACK_KEY, "") or "").upper()
        if key == "RTPC":
            raw = _raw_track_from_action(action)
            if raw is not None:
                out.append(raw); continue
            instance = str(action.get(es.PROP_SEQ_TRACK_INSTANCE, "") or "Rtpc")
            tr = _action_value_track(obj, root, scene, action, instance or "Rtpc", "float")
            if tr is not None:
                type_node = tr.find("type")
                if type_node is not None: type_node.text = "rtpc_value"
                out.append(tr)
        elif key == "SWITCH":
            raw = _raw_track_from_action(action)
            if raw is not None:
                out.append(raw); continue
            prop = str(action.get(es.PROP_SEQ_VALUE_PROP, "") or "")
            path = '["%s"]' % prop.replace('"', '\\"') if prop else ""
            fc = _fc_find(action, path, 0) if path else None
            if fc is None:
                continue
            payloads = _switch_payloads(action)
            tr = _track_node(str(action.get(es.PROP_SEQ_TRACK_INSTANCE, "") or "switch") or "switch", "switch")
            for kp in getattr(fc, "keyframe_points", ()):
                try:
                    pid = str(int(round(float(kp.co.y))))
                    value = payloads.get(pid, "")
                    tr.append(_frame_node(_local_seconds(float(kp.co.x), root, fps), value))
                except Exception:
                    continue
            if len(tr.findall("frame")):
                out.append(tr)
    return out


def _attach_tracks(obj, root, scene):
    out = []
    fps = _fps(scene)
    for marker in es._iter_seq_track_actions(obj, "ATTACH") or ():
        tr = _track_node("attach", "attach")
        lane = es._attach_nla_track(obj, marker, create=False)
        if lane is None:
            continue
        for strip in sorted(lane.strips, key=lambda s: float(s.frame_start)):
            interval = getattr(strip, "action", None)
            if interval is None:
                continue
            if str(interval.get(es.PROP_SEQ_INTERVAL_PARENT_ACTION, "") or "") != marker.name:
                continue
            parent = str(interval.get(es.PROP_SEQ_ATTACH_PARENT, "__ROOT__") or "__ROOT__")
            node = str(interval.get(es.PROP_SEQ_ATTACH_NODE, "__NONE__") or "__NONE__")
            # Always rebuild the attach payload from the current editor state.
            # Keeping the imported raw string here would make a changed attach
            # node (for example Bone A -> Bone B on the same parent) silently
            # export the old node name.  Symbolic object names and BONE::/OBJECT::
            # targets preserve the original ``Parent|Node`` wire format.
            if parent.startswith('__ROOT_ANIM__::'):
                marker = bpy.data.objects.get(parent.split('::', 1)[1])
                p_name = (str(marker.get('wot_seq_export_model_name', '') or marker.name)
                          if marker is not None else 'Root')
            else:
                p_obj = bpy.data.objects.get(parent) if parent not in {"", "__ROOT__"} else root
                p_name = str(p_obj.get(es.PROP_SEQ_NAME, p_obj.name) if p_obj is not None else "Root")
            n_name = "" if node in {"", "__NONE__"} else (node.split("::", 1)[1] if "::" in node else node)
            raw = p_name + "|" + n_name
            fr = _frame_node(_local_seconds(strip.frame_start, root, fps), raw,
                             max(0.0, (float(strip.frame_end)-float(strip.frame_start))/fps))
            tr.append(fr)
        if tr.findall("frame"):
            out.append(tr)
    return out


def _sound_interval_tracks(obj, root, scene):
    out = []
    fps = _fps(scene)
    for marker in es._iter_seq_track_actions(obj, "SOUND") or ():
        name = str(marker.get(es.PROP_SEQ_TRACK_INSTANCE, "") or marker.get(es.PROP_SEQ_TRACK_LABEL, "Sound") or "Sound")
        if name.lower().startswith("sound: "):
            name = name.split(":", 1)[1].strip()
        tr = _track_node(name or "Sound", "sound")
        _editor_only(tr, True, False)
        lane = es._sound_nla_track(obj, marker, create=False)
        if lane is None:
            continue
        for strip in sorted(lane.strips, key=lambda s: float(s.frame_start)):
            interval = getattr(strip, "action", None)
            if interval is None or str(interval.get(es.PROP_SEQ_INTERVAL_PARENT_ACTION, "") or "") != marker.name:
                continue
            fr = _frame_node(_local_seconds(strip.frame_start, root, fps), None,
                             max(0.0, (float(strip.frame_end)-float(strip.frame_start))/fps))
            _set_text(fr, "sequenceSound", str(interval.get(es.PROP_SEQ_SOUND_EVENT, "") or ""))
            play = str(interval.get(es.PROP_SEQ_SOUND_PLAY_TYPE, "PLAY_TILL_END") or "PLAY_TILL_END").upper()
            _set_text(fr, "type", "one_shot" if play == "ONE_SHOT" else "play_till_end")
            _set_text(fr, "fade", _fmt_float(float(interval.get(es.PROP_SEQ_SOUND_FADE, 0.0) or 0.0)))
            fade_curve = str(interval.get(es.PROP_SEQ_SOUND_FADE_CURVE, "") or "")
            if fade_curve:
                _set_text(fr, "fadeCurve", fade_curve.lower())
            tr.append(fr)
        if tr.findall("frame"):
            out.append(tr)
    return out


def _material_tracks(obj, root, scene):
    out = []
    fps = _fps(scene)
    for action in es._iter_seq_track_actions(obj, "MATERIAL_PARAM") or ():
        raw = _raw_track_from_action(action)
        if raw is not None:
            out.append(raw); continue
        mat = es._seq_material_for_action(obj, action)
        mat_name = str(action.get(es.PROP_SEQ_MATERIAL_NAME, "") or "")
        identifier = str(getattr(mat, "wot_material_identifier", "") or mat.get("bw_material_identifier", "") or mat_name) if mat is not None else mat_name
        prop_key = str(action.get(es.PROP_SEQ_MATERIAL_PROP, "") or "")
        prop_name = es._material_prop_name_from_key(prop_key)
        track_name = str(action.get("wot_seq_material_track_type", "material property float") or "material property float")
        prop_type = str(action.get(es.PROP_SEQ_MATERIAL_PROP_TYPE, "FLOAT") or "FLOAT").upper()
        typ = "vector4" if prop_type == "VECTOR4" else "float"
        tr = _track_node(track_name, typ, identifier, prop_name)
        prop = str(action.get(es.PROP_SEQ_VALUE_PROP, "") or "")
        if not prop:
            continue
        path = '["%s"]' % prop.replace('"', '\\"')
        channels = 4 if typ == "vector4" else 1
        curves = [_fc_find(action, path, i) for i in range(channels)]
        frames = _key_frames_from_curves(curves)
        for frame in frames:
            vals = [_eval(curves[i], frame, 0.0) for i in range(channels)]
            text = _fmt_float(vals[0]) if channels == 1 else " ".join(_fmt_float(v) for v in vals)
            fr = _frame_node(_local_seconds(frame, root, fps), text)
            ins = [_slope_at(curves[i], frame, "in") * fps for i in range(channels)]
            outs = [_slope_at(curves[i], frame, "out") * fps for i in range(channels)]
            _append_tangents(fr, ins, outs, 0)
            tr.append(fr)
        if tr.findall("frame"):
            out.append(tr)
    return out


def _nla_strip_meta(strip, key, default=None):
    """Read optional NLA-strip metadata without assuming IDProperty support.

    Blender 4.3 NlaStrip does not expose the same IDProperty API as ID
    datablocks on every build.  SEQ animation metadata is therefore stored
    authoritatively on the Action and strip properties are only a legacy
    optional source.
    """
    try:
        return strip[key]
    except Exception:
        return default


def _model_animation_track(obj, root, scene):
    ad = getattr(obj, "animation_data", None)
    if ad is None:
        return None
    lane = next((t for t in ad.nla_tracks if t.name == "seq_ModelAnimation"), None)
    if lane is None:
        return None
    fps = _fps(scene)
    tr = _track_node("animation", "animation")
    ordered = sorted(lane.strips, key=lambda s: float(s.frame_start))
    previous_end = None
    for strip in ordered:
        action = getattr(strip, "action", None)
        if (action is None or not bool(action.get("wot_seq_model_animation", False))
                or not es._has_pose_curves(action)):
            continue  # deleting every key removes this source from export
        start = float(strip.frame_start)
        end = float(strip.frame_end)
        if end <= start + 1.0e-6:
            raise ValueError('Model animation %s has an empty or inverted NLA window' % action.name)
        if previous_end is not None and start < previous_end - 1.0e-6:
            raise ValueError('Model anim_processed windows overlap: %s; move/resize the NLA strips before export' % action.name)
        previous_end = end
        start_sec = _local_seconds(strip.frame_start, root, fps)
        duration_sec = max(0.0, (float(strip.frame_end)-float(strip.frame_start))/fps)
        clip_start_sec = float(strip.action_frame_start) / fps
        clip_end_sec = float(strip.action_frame_end) / fps
        raw_frame = _raw_animation_frame(action)
        fr = ET.Element("frame")
        _set_text(fr, "startTime", _raw_number_text_if_close(raw_frame, "startTime", start_sec))
        _set_text(fr, "duration", _raw_number_text_if_close(raw_frame, "duration", duration_sec))
        resource = safe_resource(action.get("wot_seq_animation_resource", ""),
                                 action.get("wot_seq_animation_compiled_resource", ""))
        _set_text(fr, "resourceID", resource)
        _set_text(fr, "clipName", str(action.get("wot_seq_animation_clipName", "") or ""))
        _set_text(fr, "speed", _fmt_float(float(action.get("wot_seq_speed", action.get("wot_seq_animation_speed", 1.0)) or 1.0)))
        _set_text(fr, "layer", str(action.get("wot_seq_animation_layer", "0") or "0"))
        _set_text(fr, "blendIn", str(action.get("wot_seq_animation_blendIn", "constant") or "constant"))
        _set_text(fr, "blendOut", str(action.get("wot_seq_animation_blendOut", "constant") or "constant"))
        _set_text(fr, "blendInTime", _fmt_float(float(action.get("wot_seq_animation_blendInTime", 0.0) or 0.0)))
        _set_text(fr, "blendOutTime", _fmt_float(float(action.get("wot_seq_animation_blendOutTime", 0.0) or 0.0)))
        _set_text(fr, "clipStartTime", _raw_number_text_if_close(raw_frame, "clipStartTime", clip_start_sec))
        _set_text(fr, "clipEndTime", _raw_number_text_if_close(raw_frame, "clipEndTime", clip_end_sec))
        tr.append(fr)
    return tr if tr.findall("frame") else None


def _root_animation_track(root, scene):
    fps = _fps(scene)
    tr = _track_node("animation", "animation")
    for marker in es._iter_root_animation_markers(root):
        start = float(marker.get(es.PROP_SEQ_ROOT_ANIM_START, _root_start(root)) or _root_start(root))
        end = float(marker.get(es.PROP_SEQ_ROOT_ANIM_END, start + 1.0) or (start + 1.0))
        action = es._root_animation_action(marker)
        start_sec = _local_seconds(start, root, fps)
        duration_sec = max(0.0, (end-start)/fps)
        clip_start_sec = float(marker.get(es.PROP_SEQ_ROOT_ANIM_CLIP_START, 0.0) or 0.0) / fps
        clip_end_sec = float(marker.get(es.PROP_SEQ_ROOT_ANIM_CLIP_END, max(1.0, end-start)) or max(1.0, end-start)) / fps
        raw_frame = _raw_animation_frame(action)
        fr = ET.Element("frame")
        _set_text(fr, "startTime", _raw_number_text_if_close(raw_frame, "startTime", start_sec))
        _set_text(fr, "duration", _raw_number_text_if_close(raw_frame, "duration", duration_sec))
        # After Automatic/Manual dependency export the action/marker resource is
        # intentionally allowed to become .anim_processed.  If export was not
        # possible, the original authored resource (often .fbx) remains.
        resource = safe_resource((action.get("wot_seq_animation_resource", "") if action else ""),
                                 marker.get(es.PROP_SEQ_ROOT_ANIM_RESOURCE, ""))
        if not resource and action is not None:
            resource = logical_resource(action.get("wot_seq_animation_compiled_resource", ""))
        _set_text(fr, "resourceID", resource)
        _set_text(fr, "clipName", str(action.get("wot_seq_animation_clipName", "") if action else ""))
        _set_text(fr, "speed", _fmt_float(float(marker.get(es.PROP_SEQ_ROOT_ANIM_SPEED, 1.0) or 1.0)))
        _set_text(fr, "layer", str(action.get("wot_seq_animation_layer", "0") if action else "0"))
        _set_text(fr, "blendIn", str(action.get("wot_seq_animation_blendIn", "constant") if action else "constant"))
        _set_text(fr, "blendOut", str(action.get("wot_seq_animation_blendOut", "constant") if action else "constant"))
        _set_text(fr, "blendInTime", _fmt_float(float(action.get("wot_seq_animation_blendInTime", 0.0) if action else 0.0)))
        _set_text(fr, "blendOutTime", _fmt_float(float(action.get("wot_seq_animation_blendOutTime", 0.0) if action else 0.0)))
        _set_text(fr, "clipStartTime", _raw_number_text_if_close(raw_frame, "clipStartTime", clip_start_sec))
        _set_text(fr, "clipEndTime", _raw_number_text_if_close(raw_frame, "clipEndTime", clip_end_sec))
        tr.append(fr)
    return tr if tr.findall("frame") else None


def _sequence_track(owner, root, scene):
    fps = _fps(scene)
    children = es._nested_seq_roots_for_model(owner)
    if not children:
        return None
    tr = _track_node("sequence", "sequence")
    for child in children:
        strip = es._nested_seq_strip(owner, child, create=False, scene=scene)
        if strip is None:
            continue
        resource = str(child.get(PROP_NESTED_RESOURCE_REF, "") or child.get(es.PROP_SEQ_SOURCE, "") or "")
        action = es._nested_seq_action_for_root(child, create=False, scene=scene)
        speed = float((action.get(PROP_NESTED_SPEED, 1.0) if action else 1.0) or 1.0)
        fr = _frame_node(_local_seconds(strip.frame_start, root, fps), resource,
                         max(0.0, (float(strip.frame_end)-float(strip.frame_start))/fps))
        _set_text(fr, "speed", _fmt_float(speed))
        tr.append(fr)
    return tr if tr.findall("frame") else None


def _raw_unknown_tracks(obj):
    result = []
    for action in es._iter_seq_track_actions(obj) or ():
        if str(action.get(es.PROP_SEQ_TRACK_MODE, "") or "").upper() != "RAW":
            continue
        node = _parse_xml_fragment(action.get(PROP_RAW_TRACK, ""), "track")
        if node is not None:
            result.append(node)
    return result


def _track_signature(node):
    if node is None:
        return ("", "", "", "")
    return (
        str(node.findtext("name") or "").strip().casefold(),
        str(node.findtext("type") or "").strip().casefold(),
        str(node.findtext("identifier") or "").strip().casefold(),
        str(node.findtext("property") or "").strip().casefold(),
    )


def _order_tracks_like_import(obj, tracks):
    """Preserve Unified Editor track ordering without copying track values.

    The raw imported sequenceObject is used only as an ordering template.  Every
    known track is still rebuilt from current Blender data (or its per-track raw
    lossless source when unchanged), so edited/new structures remain exportable.
    """
    try:
        raw_text = str(obj.get(PROP_RAW_XML, "") or "")
    except Exception:
        raw_text = ""
    raw_obj = _parse_xml_fragment(raw_text, "sequenceObject")
    if raw_obj is None:
        return list(tracks)
    order_queues = {}
    for index, tr in enumerate(raw_obj.findall("track")):
        order_queues.setdefault(_track_signature(tr), []).append(int(index))
    if not order_queues:
        return list(tracks)

    queues = {key: list(values) for key, values in order_queues.items()}
    decorated = []
    tail_base = len(raw_obj.findall("track")) + 1000
    for local_index, tr in enumerate(tracks):
        sig = _track_signature(tr)
        q = queues.get(sig)
        if q:
            rank = q.pop(0)
            imported_rank = 0
        else:
            rank = tail_base + local_index
            imported_rank = 1
        decorated.append(((imported_rank, rank, local_index), tr))
    decorated.sort(key=lambda item: item[0])
    return [tr for _key, tr in decorated]


def _object_node(obj, root, scene):
    is_root = obj is root
    kind = es.MEMBER_MODEL if is_root else es.seq_member_type(obj)
    node = ET.Element("sequenceObject")
    symbolic = str(root.get(es.PROP_SEQ_ROOT_SYMBOLIC_NAME, "Root") or "Root") if is_root else str(obj.get(es.PROP_SEQ_NAME, obj.name) or obj.name)
    _set_text(node, "name", symbolic)
    _set_text(node, "type", kind.lower())
    _editor_only(node, _bool_prop(obj, "wot_seq_editor_activated", True), _bool_prop(obj, "wot_seq_editor_solo", False))

    if kind == es.MEMBER_MODEL:
        _set_text(node, "resource", "" if is_root else safe_resource(
            obj.get(es.PROP_SEQ_RESOURCE, ""), obj.get("bw_model_resource_path", "")))
        if not is_root:
            imported = _bool_prop(obj, PROP_IMPORTED, False)
            present = _bool_prop(obj, PROP_CAST_SHADOW_PRESENT, False)
            current_cast = _bool_prop(obj, es.PROP_SEQ_CAST_SHADOW, False)
            baseline = _baseline(obj) or {}
            old_cast = bool(baseline.get("casts_shadow", current_cast))
            # Preserve omission for untouched imported MODEL records.  Newly
            # authored models still serialize this property, and an imported
            # model that changes the value gains an explicit castsShadow tag.
            if (not imported) or present or (current_cast != old_cast):
                _set_text(node, "castsShadow", "true" if current_cast else "false")
    elif kind == es.MEMBER_LIGHT:
        ltype = "spotlight" if getattr(getattr(obj, "data", None), "type", "POINT") == 'SPOT' else "omnilight"
        _set_text(node, "lightType", ltype)
    elif kind == es.MEMBER_PARTICLE:
        _set_text(node, "resource", safe_resource(
            obj.get(es.PROP_SEQ_RESOURCE, ""), obj.get("wot_vfx_resource_path", "")))

    for extra in _raw_object_extras(obj):
        node.append(extra)

    tracks = []
    # Root anim_processed is a special animation track; ordinary models use the
    # model animation NLA lane.
    if is_root:
        tr = _root_animation_track(root, scene)
    elif kind == es.MEMBER_MODEL:
        tr = _model_animation_track(obj, root, scene)
    else:
        tr = None
    if tr is not None:
        tracks.append(tr)
    tracks.extend(_attach_tracks(obj, root, scene))
    seq_tr = _sequence_track(obj, root, scene) if (is_root or kind == es.MEMBER_MODEL) else None
    if seq_tr is not None:
        tracks.append(seq_tr)
    tracks.extend(_transform_tracks(obj, root, scene))
    tracks.extend(_value_tracks(obj, root, scene))
    if kind == es.MEMBER_SOUND:
        tracks.extend(_sound_interval_tracks(obj, root, scene))
        tracks.extend(_sound_rtpc_switch_tracks(obj, root, scene))
    tracks.extend(_material_tracks(obj, root, scene))
    raw_unknown = _raw_unknown_tracks(obj)
    # Older test builds could create the real model-animation strip and then
    # throw while assigning IDProperties to NlaStrip; the dispatch fallback
    # preserved the same animation track as RAW, causing duplicate export.
    # De-duplicate only the well-known animation/animation signature so truly
    # unknown repeated tracks remain lossless.
    has_animation = any(
        (str(t.findtext("name") or "").strip().lower() == "animation" and
         str(t.findtext("type") or "").strip().lower() == "animation")
        for t in tracks
    )
    for raw_tr in raw_unknown:
        sig_is_anim = (
            str(raw_tr.findtext("name") or "").strip().lower() == "animation" and
            str(raw_tr.findtext("type") or "").strip().lower() == "animation"
        )
        if has_animation and sig_is_anim:
            continue
        tracks.append(raw_tr)
    tracks = _order_tracks_like_import(obj, tracks)
    for tr in tracks:
        node.append(tr)
    return node


def _write_root_animation_models(root, root_node, scene):
    """Promote embedded-model Root clips to explicit MODEL+animation objects.

    Root is still the SEQ world transform. An animation with a model reference
    should belong to that explicit MODEL object, rather than silently relying
    on a ModelWrapperContainer supplied by the caller.
    """
    out = []
    root_track = next((tr for tr in root_node.findall('track')
                       if (tr.findtext('name') or '').lower() == 'animation'
                       and (tr.findtext('type') or '').lower() == 'animation'), None)
    if root_track is None:
        return out
    frames = list(root_track.findall('frame'))
    markers = list(es._iter_root_animation_markers(root))
    reserved = {str(obj.get(es.PROP_SEQ_NAME, obj.name) or obj.name)
                for obj in _direct_members(root)}
    reserved.add(str(root.get(es.PROP_SEQ_ROOT_SYMBOLIC_NAME, 'Root') or 'Root'))
    for index, (marker, frame) in enumerate(zip(markers, frames)):
        target = es._root_animation_target(marker)
        action = es._root_animation_action(marker)
        model_resource = ''
        if target is not None:
            model_resource = logical_resource(target.get('bw_model_resource_path', ''))
        if not model_resource and action is not None:
            model_resource = logical_resource(action.get('bw_anim_model_path', ''))
            if not model_resource:
                try:
                    from ..animation_io.metadata import source_model_path_from_action
                    model_resource = logical_resource(source_model_path_from_action(action))
                except Exception:
                    pass
        if not model_resource:
            continue  # keep the original Root animation form when unresolved
        proposed = str(marker.get('wot_seq_export_model_name', '') or '')
        if not proposed or proposed in reserved:
            proposed = 'RootAnimModel_%02d' % (index + 1)
            while proposed in reserved:
                proposed += '_'
        reserved.add(proposed)
        marker['wot_seq_export_model_name'] = proposed
        model_node = ET.Element('sequenceObject')
        _set_text(model_node, 'name', proposed)
        _set_text(model_node, 'type', 'model')
        _set_text(model_node, 'resource', model_resource)
        track = _track_node('animation', 'animation')
        track.append(_clone(frame))
        model_node.append(track)
        out.append(model_node)
        root_track.remove(frame)
    if not list(root_track.findall('frame')):
        root_node.remove(root_track)
    return out


def build_seq_xml(root, scene=None):
    scene = scene or bpy.context.scene
    if root is None or not bool(root.get(es.PROP_SEQ_ROOT, False)):
        raise ValueError("A WoT SEQ Root must be selected")
    fps = _fps(scene)
    start = _root_start(root); end = max(start, _root_end(root, scene))
    xml = ET.Element("root")
    _set_text(xml, "duration", _fmt_float((end-start)/fps))
    root_node = _object_node(root, root, scene)
    xml.append(root_node)
    # Each root anim_processed with embedded model emits its own explicit
    # MODEL resource and animation track (no double-play on Root).
    for model_node in _write_root_animation_models(root, root_node, scene):
        xml.append(model_node)
    for obj in _direct_members(root):
        xml.append(_object_node(obj, root, scene))
    events = _parse_xml_fragment(root.get("wot_seq_events_xml", ""), "events")
    xml.append(events if events is not None else ET.Element("events"))
    return xml


# ---------------------------------------------------------------------------
# Dependency routing / export
# ---------------------------------------------------------------------------

def _original_resmods_target(source, resource="", create=False):
    """Resolve saved WoT virtual source paths only when a write is requested.

    Saved imported paths are e.g. vehicles/.../Hull.model, never the importer
    temp directory. Export always writes under current res_mods version.
    """
    path = str(source or "").strip()
    if path and os.path.isabs(path):
        full = os.path.abspath(path).replace("\\", "/")
        if "/res_mods/" in full.lower():
            if create: os.makedirs(os.path.dirname(full), exist_ok=True)
            return full
        return ""
    logical = str(resource or path).strip().replace("\\", "/")
    if not logical or ":" in logical or logical.startswith("/") or ".." in logical.split("/"):
        return ""
    try:
        from ..wot_vfs import _index
        from ..wot_vfs.index import normal_path
        dest = _index(bpy.context).target_in_res_mods(normal_path(logical))
        if create: os.makedirs(os.path.dirname(dest), exist_ok=True)
        return dest
    except Exception:
        return ""


def _inside_res_mods(path):
    return bool(_original_resmods_target(path, create=False))


def _resource_from_physical(path, seq_dir):
    path = os.path.abspath(os.fspath(path)).replace("\\", "/")
    low = path.lower()
    token = "/res_mods/"
    if token in low:
        tail = path[low.index(token)+len(token):]
        parts = tail.split("/")
        if len(parts) >= 2:
            return "/".join(parts[1:])
    token = "/res/"
    if token in low:
        return path[low.index(token)+len(token):]
    try:
        return os.path.relpath(path, seq_dir).replace("\\", "/")
    except Exception:
        return os.path.basename(path)


def _model_objects(root):
    out = [o for o in _direct_members(root) if es.seq_member_type(o) == es.MEMBER_MODEL]
    for marker in es._iter_root_animation_markers(root):
        target = es._root_animation_target(marker)
        if target is not None:
            out.append(target)
    # unique object pointers
    seen = set(); result=[]
    for obj in out:
        try: key=int(obj.as_pointer())
        except Exception: key=id(obj)
        if key not in seen:
            seen.add(key); result.append(obj)
    return result


def _animation_pairs(root):
    pairs = []
    for marker in es._iter_root_animation_markers(root):
        target = es._root_animation_target(marker); action = es._root_animation_action(marker)
        if target is not None and action is not None:
            pairs.append((target, action, marker))
    for obj in _direct_members(root):
        if es.seq_member_type(obj) != es.MEMBER_MODEL:
            continue
        ad = getattr(obj, "animation_data", None)
        lane = next((t for t in getattr(ad, "nla_tracks", ()) if t.name == "seq_ModelAnimation"), None) if ad else None
        if lane is None: continue
        for strip in lane.strips:
            if (getattr(strip, "action", None) is not None and
                    bool(strip.action.get("wot_seq_model_animation", False)) and
                    es._has_pose_curves(strip.action)):
                pairs.append((obj, strip.action, strip))
    return pairs


def dependency_original_available(root, kind):
    kind = str(kind or "").upper()
    if kind == "MODEL":
        items = _model_objects(root)
        return bool(items) and all(_inside_res_mods(obj.get("bw_model_source_path", "")) for obj in items)
    if kind == "ANIM":
        pairs = _animation_pairs(root)
        if not pairs:
            return False
        for target, action, marker in pairs:
            path = str(action.get("wot_seq_animation_source_file", "") or "")
            if not path and hasattr(marker, "get"):
                path = str(marker.get(es.PROP_SEQ_ROOT_ANIM_SOURCE, "") or "")
            if not _inside_res_mods(path):
                return False
        return True
    if kind == "BNK":
        col = es._seq_sound_project_collection(root, create=False)
        try:
            return bool(col and _inside_res_mods(col.wot_bnk_source_path))
        except Exception:
            return False
    return False


class ExportReport:
    def __init__(self, root):
        self.root = root
        self.lines = []
        self.warnings = []
    def ok(self, text): self.lines.append("[+] " + str(text))
    def warn(self, text): self.warnings.append("[!] " + str(text))
    def write(self):
        name = "Seq3Export_%s.txt" % _safe_name(self.root.name)
        txt = bpy.data.texts.get(name) or bpy.data.texts.new(name)
        txt.clear(); txt.write("=== WoT SEQ 3.0 EXPORT ===\n")
        for x in self.lines: txt.write(x+"\n")
        if self.warnings:
            txt.write("\nWARNINGS\n")
            for x in self.warnings: txt.write(x+"\n")
        return txt


def _export_one_model(obj, physical_path, *, resource_dir="", texture_output_dir="", texture_resource_dir=""):
    from ..export_bw_primitives import BigWorldModelExporter
    # Import this lazily: package __init__ imports seq_io before defining this
    # helper, so importing it at module load time would create a circular import.
    from .. import get_nodes_by_empty
    info = {"nodes": {}}
    info.update({
        "export_models": True,
        "export_textures": True,
        "root_matrix": obj.matrix_world.copy(),
        "original_filename": str(obj.get("bw_export_filename", "") or ""),
        "export_vcolors": True,
        "use_manual_shader": False,
        "use_manual_vf": False,
        "use_manual_space": False,
        "use_manual_tawso": False,
        "wot_game_rel_dir_override": str(resource_dir or "").replace("\\", "/").strip("/"),
        "wot_texture_output_dir": str(texture_output_dir or ""),
        "wot_texture_resource_dir": str(texture_resource_dir or "").replace("\\", "/").strip("/"),
    })
    meshes = get_nodes_by_empty(obj, info["nodes"])
    if not meshes:
        raise RuntimeError("No direct Mesh children found for model %s" % obj.name)
    BigWorldModelExporter().export(meshes, physical_path, info)
    return os.path.splitext(physical_path)[0] + ".model"


def _export_exact_animation(target, action, physical_path):
    from ..animation_io.exporter import export_bw_animation
    if getattr(target, "type", "") != 'ARMATURE':
        raise RuntimeError("Animation target is not an Armature: %s" % getattr(target, "name", "?"))
    old_ad = getattr(target, "animation_data", None)
    target.animation_data_create(); ad = target.animation_data
    old_action = getattr(ad, "action", None)
    old_remembered = str(target.get(es.PROP_SEQ_SELECTED_POSE_ACTION, "") or "")
    try:
        ad.action = action
        target[es.PROP_SEQ_SELECTED_POSE_ACTION] = action.name
        model_ref = str(target.get("bw_model_resource_path", target.get(es.PROP_SEQ_RESOURCE, "")) or "")
        return export_bw_animation(target, physical_path, packaging_auto=True,
                                   output_fps=_fps(bpy.context.scene),
                                   write_model_reference=bool(model_ref), model_path=model_ref)
    finally:
        try: ad.action = old_action
        except Exception: pass
        try:
            if old_remembered: target[es.PROP_SEQ_SELECTED_POSE_ACTION] = old_remembered
            elif es.PROP_SEQ_SELECTED_POSE_ACTION in target: del target[es.PROP_SEQ_SELECTED_POSE_ACTION]
        except Exception: pass


def _dependency_dir(filepath, route, manual_dir, suffix):
    if route == "MANUAL":
        if not str(manual_dir or '').strip():
            raise ValueError("Manual %s export directory is empty" % suffix)
        raw = str(manual_dir).strip()
        if not os.path.isabs(raw) and not raw.startswith('//'):
            # Native WoT picker returns logical paths. They must never be
            # interpreted relative to the .blend project directory.
            from ..wot_vfs import _index
            from ..wot_vfs.index import normal_path
            base = _index(bpy.context).target_in_res_mods(normal_path(raw))
        else:
            base = bpy.path.abspath(raw)
        os.makedirs(base, exist_ok=True)
        return os.path.abspath(base)
    base = os.path.dirname(os.path.abspath(filepath))
    seqname = _safe_name(Path(filepath).stem)
    out = os.path.join(base, seqname + suffix)
    os.makedirs(out, exist_ok=True)
    return out


def _export_models(root, filepath, route, manual_dir, report):
    seq_dir = os.path.dirname(os.path.abspath(filepath))
    auto_dir = None if route == "ORIGINAL" else _dependency_dir(filepath, route, manual_dir, "_model")
    for obj in _model_objects(root):
        source = str(obj.get("bw_model_source_path", "") or "")
        if route == "ORIGINAL":
            target = _original_resmods_target(source, obj.get("bw_model_resource_path", ""), create=True)
            if not target:
                report.warn("MODEL has no writable Original path: %s" % obj.name); continue
        else:
            stem = _safe_name(Path(str(obj.get("bw_model_resource_path", obj.name) or obj.name)).stem, obj.name)
            target = os.path.join(auto_dir, stem + ".model")
        try:
            intended_resource = _resource_from_physical(target, seq_dir)
            resource_dir = os.path.dirname(intended_resource).replace("\\", "/")
            texture_output_dir = ""
            texture_resource_dir = ""
            if route == "AUTO":
                texture_output_dir = os.path.join(os.path.dirname(target), "textures")
                texture_resource_dir = (resource_dir.rstrip("/") + "/textures").strip("/")
            actual = _export_one_model(
                obj, target,
                resource_dir=resource_dir,
                texture_output_dir=texture_output_dir,
                texture_resource_dir=texture_resource_dir,
            )
            resource = _resource_from_physical(actual, seq_dir)
            obj["bw_model_source_path"] = resource if _original_resmods_target(actual) else actual
            obj["bw_model_resource_path"] = resource
            if obj.get(es.PROP_SEQ_MEMBER) == es.MEMBER_MODEL and not obj.get(es.PROP_SEQ_INTERNAL_ANIM_TARGET):
                obj[es.PROP_SEQ_RESOURCE] = resource
            report.ok("MODEL %s -> %s" % (obj.name, actual))
        except Exception as exc:
            report.warn("MODEL export skipped %s: %s" % (obj.name, exc))


def _export_animations(root, filepath, route, manual_dir, report):
    seq_dir = os.path.dirname(os.path.abspath(filepath))
    auto_dir = None if route == "ORIGINAL" else _dependency_dir(filepath, route, manual_dir, "_anim")
    seen = set()
    for target, action, holder in _animation_pairs(root):
        key = (id(target), id(action))
        if key in seen: continue
        seen.add(key)
        source = str(action.get("wot_seq_animation_source_file", "") or "")
        if not source and hasattr(holder, "get"):
            source = str(holder.get(es.PROP_SEQ_ROOT_ANIM_SOURCE, "") or "")
        if route == "ORIGINAL":
            target_file = _original_resmods_target(source, action.get("wot_seq_animation_resource", ""), create=True)
            if not target_file:
                report.warn("ANIM has no writable Original path: %s" % action.name); continue
        else:
            resource = safe_resource(action.get("wot_seq_animation_resource", ""), action.name)
            stem = _safe_name(Path(resource).stem, action.name)
            target_file = os.path.join(auto_dir, stem + ".anim_processed")
        try:
            actual = _export_exact_animation(target, action, target_file)
            resource = _resource_from_physical(actual, seq_dir)
            action["wot_seq_animation_source_file"] = resource if _original_resmods_target(actual) else actual
            action["wot_seq_animation_resource"] = resource
            action["wot_seq_animation_compiled_resource"] = resource
            if hasattr(holder, "get") and bool(holder.get(es.PROP_SEQ_ROOT_ANIM_INSTANCE, False)):
                holder[es.PROP_SEQ_ROOT_ANIM_SOURCE] = resource if _original_resmods_target(actual) else actual
                holder[es.PROP_SEQ_ROOT_ANIM_RESOURCE] = resource
            report.ok("ANIM %s -> %s" % (action.name, actual))
        except Exception as exc:
            report.warn("ANIM export skipped %s: %s" % (action.name, exc))


def _seq_bnk_owner_key(root, filepath):
    """Stable audio_mods.xml owner key for one SEQ resource."""
    seed = ""
    try:
        seed = str(root.get(es.PROP_SEQ_SOURCE, "") or root.get(es.PROP_SEQ_RESOURCE, "") or "")
    except Exception:
        seed = ""
    if not seed:
        seed = os.path.abspath(str(filepath or ""))
    seed = seed.replace("\\", "/").strip().casefold()
    digest = hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return "seq:%s:%s" % (_safe_name(getattr(root, "name", "sequence"), "sequence"), digest)


def _auto_audioww_dir():
    """Return current ``res_mods/<version>/audioww`` or raise a useful error."""
    try:
        from ..vfx_io.resource_resolver import get_game_path, current_game_version
        game = str(get_game_path(bpy.context) or "").strip()
        version = str(current_game_version(game) or "").strip() if game else ""
    except Exception:
        game = ""; version = ""
    if not game or not os.path.isdir(game):
        raise RuntimeError("WoT game path is not configured in addon preferences")
    if not version:
        raise RuntimeError("Current WoT version could not be read from version.xml")
    out = os.path.join(game, "res_mods", version, "audioww")
    os.makedirs(out, exist_ok=True)
    return os.path.abspath(out)


def _auto_bnk_target(root, col, filepath, audio_dir):
    """Pick a stable custom BNK path without overwriting an unrelated bank."""
    from ..sound_io.audio_mods_manifest import owner_audio_mod_banks

    owner_key = _seq_bnk_owner_key(root, filepath)
    xml_path = os.path.join(audio_dir, "audio_mods.xml")

    # First reuse this Blender project's previous automatic target.  This makes
    # repeated exports update the same bank instead of creating numbered copies.
    try:
        saved_owner = str(col.get("wot_seq_auto_bnk_owner_key", "") or "")
    except Exception:
        saved_owner = ""
    saved_path = str(getattr(col, "wot_sound_bank_output", "") or "")
    if saved_owner == owner_key and saved_path:
        saved_path = os.path.abspath(os.path.expanduser(saved_path))
        if os.path.dirname(saved_path).casefold() == audio_dir.casefold() and saved_path.lower().endswith(".bnk"):
            return saved_path, owner_key, xml_path

    # If the scene was re-opened/re-imported, reuse the bank name recorded in
    # our audio_mods.xml ownership comment.  No file is deleted or renamed.
    for name in owner_audio_mod_banks(xml_path, owner_key):
        candidate = os.path.abspath(os.path.join(audio_dir, os.path.basename(name)))
        if os.path.dirname(candidate).casefold() == audio_dir.casefold():
            return candidate, owner_key, xml_path

    # Otherwise choose a human-readable name, but never overwrite a bank that
    # is not known to belong to this SEQ.  Numbering is deterministic within
    # the destination directory and leaves every pre-existing bank untouched.
    stem = _safe_name(Path(filepath).stem, "sequence")
    candidate = os.path.join(audio_dir, stem + ".bnk")
    if not os.path.exists(candidate):
        return candidate, owner_key, xml_path
    index = 1
    while True:
        candidate = os.path.join(audio_dir, "%s_%03d.bnk" % (stem, index))
        if not os.path.exists(candidate):
            return candidate, owner_key, xml_path
        index += 1


def _export_bnk(root, filepath, route, manual_dir, report):
    col = es._seq_sound_project_collection(root, create=False)
    if col is None:
        report.warn("No SEQ Wwise project exists; BNK export skipped")
        return
    try:
        from ..sound_io.bank_editor import _all_event_records
        from ..sound_io.bank_builder import build_bank
        source = str(getattr(col, "wot_bnk_source_path", "") or "")
        owner_key = ""
        xml_path = ""
        if route == "ORIGINAL":
            if not _inside_res_mods(source):
                report.warn("BNK has no writable Original path"); return
            # Source-owned overrides keep the stock bank identity.  They must
            # not also be registered as a new audio_mods bank.
            target = source
        elif route == "AUTO":
            audio_dir = _auto_audioww_dir()
            target, owner_key, xml_path = _auto_bnk_target(root, col, filepath, audio_dir)
            # Refuse to touch an invalid pre-existing manifest.  This check is
            # intentionally before BNK creation so a broken user XML cannot
            # leave behind a newly built but unloadable bank.
            if os.path.isfile(xml_path):
                try:
                    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
                    manifest_root = ET.parse(xml_path, parser=parser).getroot()
                    if manifest_root.tag != "audio_mods.xml":
                        raise ValueError("unexpected root <%s>" % manifest_root.tag)
                except Exception as exc:
                    raise RuntimeError("Existing audio_mods.xml is invalid; AUTO BNK export aborted: %s" % exc)
        else:
            out_dir = _dependency_dir(filepath, route, manual_dir, "_bnk")
            target = os.path.join(out_dir, _safe_name(Path(filepath).stem) + ".bnk")

        result = build_bank(target, _all_event_records(col))
        actual = os.path.abspath(result["path"])
        try:
            col.wot_sound_bank_output = actual
        except Exception:
            pass

        if route == "AUTO":
            # Arbitrary custom banks under res_mods/audioww are not loaded by
            # WoT unless audio_mods.xml registers them.  The manifest updater
            # is owner-aware: it merges safely with manual/other-mod entries,
            # never deletes BNK files, and only retires XML entries it created.
            from ..sound_io.audio_mods_manifest import update_audio_mods_xml
            manifest = update_audio_mods_xml(xml_path, owner_key, [os.path.basename(actual)])
            try:
                col["wot_seq_auto_bnk_owner_key"] = owner_key
                col["wot_seq_auto_bnk_manifest"] = manifest.get("path", xml_path)
            except Exception:
                pass
            report.ok("BNK -> %s" % actual)
            report.ok("AUDIO_MODS -> %s [%s]" % (manifest.get("path", xml_path), os.path.basename(actual)))
        else:
            report.ok("BNK -> %s" % actual)
    except Exception as exc:
        report.warn("BNK export failed: %s" % exc)


def _nested_roots_recursive(root):
    out = []
    for owner in (root,) + tuple(_direct_members(root)):
        if owner is not root and es.seq_member_type(owner) != es.MEMBER_MODEL:
            continue
        for child in es._nested_seq_roots_for_model(owner):
            out.append(child)
    return out


def _ensure_nested_paths(root, filepath, packed, report, visited, dep_opts=None):
    """Export every authored child SEQ into an organized sibling folder.

    A nested SEQ is editable Blender state, not a passive pointer.  Therefore a
    parent export must never silently keep referencing the old imported child
    file after the user changed the child in Blender.  Child resources are
    materialized recursively under ``<parent>_seq`` and the parent reference is
    updated to that generated resource path.
    """
    children = _nested_roots_recursive(root)
    if not children:
        return
    seq_dir = os.path.dirname(os.path.abspath(filepath))
    out_dir = os.path.join(seq_dir, _safe_name(Path(filepath).stem) + "_seq")
    os.makedirs(out_dir, exist_ok=True)
    for child in children:
        logical = str(child.get(PROP_NESTED_RESOURCE_REF, "") or child.get(es.PROP_SEQ_SOURCE, "") or "")
        target = os.path.join(out_dir, _safe_name(Path(logical or child.name).stem, child.name) + ".seq")
        try:
            opts = dict(dep_opts or {})
            export_bw_sequence(target, root=child, packed=packed,
                               _visited=visited, **opts)
            resource = _resource_from_physical(target, seq_dir)
            child[PROP_SOURCE_FILE] = target
            child[PROP_NESTED_RESOURCE_REF] = resource
            child[es.PROP_SEQ_SOURCE] = resource
            action = es._nested_seq_action_for_root(child, create=False, scene=bpy.context.scene)
            if action is not None:
                action[PROP_NESTED_RESOURCE_REF] = resource
            report.ok("Nested SEQ -> %s" % target)
        except Exception as exc:
            report.warn("Nested SEQ export failed %s: %s" % (child.name, exc))


def _semantic_signature(root):
    def norm(node):
        txt = (node.text or "").strip()
        # Normalize numeric formatting only, not strings/resource paths.
        parts = txt.split()
        if parts:
            try:
                vals = tuple(round(float(x), 5) for x in parts)
                txtv = ("#NUM", vals)
            except Exception:
                txtv = txt
        else:
            txtv = ""
        return (str(node.tag), txtv, tuple(norm(ch) for ch in list(node)))
    return norm(root)


def export_bw_sequence(filepath, *, root=None, context=None, packed=False,
                       export_anim=False, anim_route="AUTO", anim_manual_dir="",
                       export_model=False, model_route="AUTO", model_manual_dir="",
                       export_bnk=False, bnk_route="AUTO", bnk_manual_dir="",
                       _visited=None):
    context = context or bpy.context
    root = _root_for(context, root)
    if root is None:
        raise ValueError("Select a WoT SEQ Root or one of its direct members")
    filepath = os.path.abspath(os.fspath(filepath))
    if not filepath.lower().endswith(".seq"):
        filepath += ".seq"
    visited = _visited if _visited is not None else set()
    key = int(root.as_pointer()) if hasattr(root, "as_pointer") else id(root)
    if key in visited:
        return filepath
    visited.add(key)

    report = ExportReport(root)
    if export_model:
        _export_models(root, filepath, str(model_route).upper(), model_manual_dir, report)
    if export_anim:
        _export_animations(root, filepath, str(anim_route).upper(), anim_manual_dir, report)
    if export_bnk:
        _export_bnk(root, filepath, str(bnk_route).upper(), bnk_manual_dir, report)

    _ensure_nested_paths(root, filepath, packed, report, visited, dep_opts={
        "export_anim": export_anim, "anim_route": anim_route, "anim_manual_dir": anim_manual_dir,
        "export_model": export_model, "model_route": model_route, "model_manual_dir": model_manual_dir,
        "export_bnk": export_bnk, "bnk_route": bnk_route, "bnk_manual_dir": bnk_manual_dir,
    })
    xml = build_seq_xml(root, context.scene)
    write_xml_root(xml, filepath, packed=bool(packed), pretty=True)
    root[PROP_SOURCE_FILE] = filepath
    root[es.PROP_SEQ_SOURCE] = _resource_from_physical(filepath, os.path.dirname(filepath))
    report.ok("SEQ (%s) -> %s" % ("Packed" if packed else "Unpacked", filepath))

    # Re-open our own output through the same codec. This catches corrupt packed
    # descriptor streams and malformed normal XML before the operator reports
    # success to the user.
    try:
        check = read_xml_root(filepath)
        if _semantic_signature(xml) != _semantic_signature(check):
            report.warn("Round-trip verification differs after re-reading exported file")
        else:
            report.ok("Round-trip verification: OK")
    except Exception as exc:
        report.warn("Round-trip verification failed: %s" % exc)
    report.write()
    return filepath


__all__ = [
    "export_bw_sequence", "build_seq_xml", "dependency_original_available",
    "action_fingerprint",
]
