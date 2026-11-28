# -*- coding: utf-8 -*-
"""WoT PhysicalTrack editor/runtime for Blender 4.x.

This is a clean replacement of the older PhysicalTrack preview code.  It is
intentionally isolated from the proven Visual and .track/SplineTrack modes.
Only representation visibility/context switching is shared.

Design goals:
- generic per-vehicle XML data; no Black Rock constants or wheel names
- editable wheel proxy meshes in the chassis Y/Z plane
- XML parameters and scene helpers use one authoritative config
- live closed-chain spring simulation (RK4, dt=0.003) with wheel constraints
- clean XML round-trip for physicalTracks without touching splineDesc
"""

from __future__ import annotations

import json
import math
import os
import time
import uuid
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET

import bpy
from bpy.app.handlers import persistent
from mathutils import Matrix, Vector

from ..common.XmlUnpacker import XmlUnpacker
from ..import_bw_primitives_textured import load_bw_primitive_textured

REP_VISUAL = 'VISUAL'
REP_SPLINE = 'SPLINE'
REP_PHYSICAL = 'PHYSICAL'
REPRESENTATION_ITEMS = (
    (REP_VISUAL, 'Visual', 'Chassis/simple visual track'),
    (REP_SPLINE, '.track', 'SplineTrack (.track) representation'),
    (REP_PHYSICAL, 'Physical', 'PhysicalTrack representation'),
)

# Native solver constants recovered from WoT 2.4.0 x64.
NATIVE_DT = 0.003
NATIVE_SPRING_K = 1_000_000.0
NATIVE_NEIGHBOR_DAMP = 250.0
NATIVE_VELOCITY_DAMP = 30.0
NATIVE_INV_MASS = 0.1
NATIVE_MASS = 1.0 / NATIVE_INV_MASS
NATIVE_GRAVITY = -9.8

_PROP_GUARD = False
_RUNTIME_GUARD = False
_RUNTIME_TIMER_RUNNING = False
_RUNTIME = {}
_ACTIVE_PHYSICAL_UID = ''  # exactly one explicitly-selected PhysicalTrack may simulate scene-wide
_RUNTIME_IDLE_DT = 1.0 / 30.0
_EPS = 1.0e-8


def _data():
    from . import data as track_data
    return track_data


def _ensure_object_uid(obj, key):
    if obj is None:
        return ''
    value = str(obj.get(key, '') or '')
    if not value:
        value = uuid.uuid4().hex
        obj[key] = value
    return value


def _chassis_uid(chassis):
    return _ensure_object_uid(chassis, 'wot_physical_owner_uid')


def _curve_uid(curve):
    return _ensure_object_uid(curve, 'wot_physical_curve_uid')


def _stamp_owner(obj, chassis):
    if obj is None or chassis is None:
        return
    obj['wot_owner_chassis_name'] = chassis.name
    obj['wot_physical_owner_uid'] = _chassis_uid(chassis)


def _stamp_source(obj, curve):
    if obj is None or curve is None:
        return
    obj['wot_physical_source_curve'] = curve.name
    obj['wot_physical_source_uid'] = _curve_uid(curve)


def _object_belongs_to_chassis(obj, chassis):
    if obj is None or chassis is None:
        return False
    wanted = _chassis_uid(chassis)
    actual = str(obj.get('wot_physical_owner_uid', '') or '')
    if actual:
        return actual == wanted
    # Backward-compatible migration for helpers created by FIX5 and earlier.
    owner = _data().find_chassis(obj)
    if owner == chassis:
        _stamp_owner(obj, chassis)
        return True
    return False


def _source_curve_from_obj(obj):
    if obj is None:
        return None
    uid = str(obj.get('wot_physical_source_uid', '') or '')
    if uid:
        for candidate in bpy.data.objects:
            if candidate.get('wot_physical_track_curve', False) and str(candidate.get('wot_physical_curve_uid', '') or '') == uid:
                return candidate
    name = str(obj.get('wot_physical_source_curve', '') or '')
    candidate = bpy.data.objects.get(name) if name else None
    if candidate is not None and candidate.get('wot_physical_track_curve', False):
        _stamp_source(obj, candidate)
        return candidate
    return None


def _source_matches(obj, curve):
    if obj is None or curve is None:
        return False
    uid = str(obj.get('wot_physical_source_uid', '') or '')
    cuid = _curve_uid(curve)
    if uid:
        return uid == cuid
    src = _source_curve_from_obj(obj)
    return src == curve


# ---------------------------------------------------------------------------
# Generic XML utilities
# ---------------------------------------------------------------------------

def _text(node, path, default=''):
    if node is None:
        return default
    if path == '.':
        value = node.text
    else:
        value = node.findtext(path)
    return str(value).strip() if value is not None else default


def _float(node, path, default=0.0):
    try:
        return float(_text(node, path, str(default)))
    except Exception:
        return float(default)


def _int(node, path, default=0):
    try:
        return int(float(_text(node, path, str(default))))
    except Exception:
        return int(default)


def _bool(node, path, default=False):
    return _text(node, path, 'true' if default else 'false').lower() in {'1', 'true', 'yes', 'on'}


def _vec(raw, count=2, default=None):
    if default is None:
        default = [0.0] * count
    try:
        vals = [float(v) for v in str(raw or '').replace(',', ' ').split()]
    except Exception:
        vals = []
    vals = vals[:count] + list(default)[len(vals):count]
    return vals


def _fmt(value):
    return '%.9g' % float(value)


def _fmt_vec(values):
    return ' '.join(_fmt(v) for v in values)


def _read_xml_resource(path):
    raw = Path(path).read_bytes()
    if raw.lstrip().startswith(b'<'):
        return ET.fromstring(raw)
    return XmlUnpacker().read(BytesIO(raw))


def _ensure_child(parent, tag):
    child = parent.find(tag)
    if child is None:
        child = ET.SubElement(parent, tag)
    return child


def _set_child_text(parent, tag, value):
    child = _ensure_child(parent, tag)
    child.text = str(value)
    return child


def _replace_children(parent, tag, values):
    for old in list(parent.findall(tag)):
        parent.remove(old)
    for value in values:
        child = ET.SubElement(parent, tag)
        child.text = str(value)


def _mark_xml_dirty(owner):
    chassis = _data().find_chassis(owner)
    if chassis is not None:
        chassis['wot_segment_xml_dirty'] = True


# ---------------------------------------------------------------------------
# Property groups
# ---------------------------------------------------------------------------

def _owner_from_prop(prop):
    return getattr(prop, 'id_data', None)


def _mark_live(owner, reset=False):
    if owner is None:
        return
    _mark_xml_dirty(owner)
    try:
        request_solver_update(owner, reset=reset)
    except Exception as exc:
        print('[WoT Physical] live update:', exc)


def _upd_live(self, context):
    if _PROP_GUARD:
        return
    _mark_live(_owner_from_prop(self), reset=False)


def _upd_structural(self, context):
    if _PROP_GUARD:
        return
    _mark_live(_owner_from_prop(self), reset=True)


def _upd_snap_geometry(self, context):
    """Snap base/shift changes move native pinned geometry.

    Reinitialize the RK state instead of trying to drag an already highly
    tensioned chain to a new anchor.  The XML signs are preserved exactly;
    native Black Rock capture confirms topFront = basePos + shiftVec.
    """
    if _PROP_GUARD:
        return
    _mark_live(_owner_from_prop(self), reset=True)


def _upd_plane(self, context):
    if _PROP_GUARD:
        return
    owner = _owner_from_prop(self)
    if owner is None:
        return
    chassis = _data().find_chassis(owner)
    if chassis is None:
        return
    new_plane = float(self.segments_plane_offset)
    for obj in physical_collision_helpers_for(
        chassis, self.pair_index, self.side, self.physical_index, role='WHEEL'):
        try:
            obj.location.x = new_plane
        except Exception:
            pass
    solver = physical_solver_curve(owner)
    if solver is not None:
        _write_runtime_curve(owner)
    _mark_live(owner, reset=False)


def _upd_dynamic(self, context):
    owner = _owner_from_prop(self)
    if owner is None:
        return
    request_solver_update(owner, reset=False)


class WOTPhysicalNameItem(bpy.types.PropertyGroup):
    value: bpy.props.StringProperty(name='Wheel', default='', update=_upd_structural)


class WOTPhysicalSnapItem(bpy.types.PropertyGroup):
    key: bpy.props.EnumProperty(
        name='Role',
        items=(
            ('topFront', 'Top Front', ''),
            ('topBack', 'Top Back', ''),
            ('bottomBack', 'Bottom Back', ''),
            ('bottomFront', 'Bottom Front', ''),
        ),
        default='topFront',
    )
    wheel_name: bpy.props.StringProperty(name='Wheel', default='', update=_upd_structural)
    base_x: bpy.props.FloatProperty(name='Base X', default=0.0, precision=6, update=_upd_snap_geometry)
    base_y: bpy.props.FloatProperty(name='Base Y', default=0.0, precision=6, update=_upd_snap_geometry)
    shift_x: bpy.props.FloatProperty(name='Shift X', default=0.0, precision=6, update=_upd_snap_geometry)
    shift_y: bpy.props.FloatProperty(name='Shift Y', default=0.0, precision=6, update=_upd_snap_geometry)
    joint_idx: bpy.props.IntProperty(name='Joint', default=0, min=0, update=_upd_structural)


class WOTPhysicalRadiusOverrideItem(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(name='Wheel', default='', update=_upd_structural)
    radius: bpy.props.FloatProperty(name='Radius', default=0.1, min=1.0e-6, precision=6, update=_upd_live)
    imported: bpy.props.BoolProperty(default=False, options={'HIDDEN'})


class WOTPhysicalTeethSyncItem(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(name='Wheel', default='', update=_upd_live)
    start_angle: bpy.props.FloatProperty(name='Start Angle', default=0.0, precision=6, update=_upd_live)
    teeth_count: bpy.props.IntProperty(name='Teeth', default=0, min=0, update=_upd_live)


class WOTPhysicalHullPartItem(bpy.types.PropertyGroup):
    section: bpy.props.EnumProperty(name='Section', items=(('top', 'Top', ''), ('bottom', 'Bottom', '')), default='top')
    x_start: bpy.props.FloatProperty(name='X Start', default=0.0, precision=6, update=_upd_live)
    x_step: bpy.props.FloatProperty(name='X Step', default=0.01, precision=6, update=_upd_live)
    y_samples: bpy.props.StringProperty(name='Y Samples', default='', update=_upd_live)


property_classes = (
    WOTPhysicalNameItem,
    WOTPhysicalSnapItem,
    WOTPhysicalRadiusOverrideItem,
    WOTPhysicalTeethSyncItem,
    WOTPhysicalHullPartItem,
)


class WOTPhysicalTrackSettings(bpy.types.PropertyGroup):
    pair_index: bpy.props.IntProperty(name='Track Pair', min=0, default=0, update=_upd_structural)
    side: bpy.props.EnumProperty(name='Side', items=(('L', 'Left', ''), ('R', 'Right', '')), default='L')
    physical_index: bpy.props.IntProperty(name='Physical Index', min=0, default=0)

    segments_count: bpy.props.IntProperty(name='Segments Count', min=2, default=2, update=_upd_structural)
    segments_outer_thickness: bpy.props.FloatProperty(name='Outer Thickness', default=0.0, precision=6, update=_upd_live)
    segments_inner_thickness: bpy.props.FloatProperty(name='Inner Thickness', default=0.0, precision=6, update=_upd_live)
    segments_plane_offset: bpy.props.FloatProperty(name='Plane Offset', default=0.0, precision=6, update=_upd_plane)

    main_segment_model: bpy.props.StringProperty(name='Main Segment Model', default='', update=_upd_structural)
    main_segment_length: bpy.props.FloatProperty(name='Main Segment Length', default=0.1, min=1.0e-6, precision=6, update=_upd_live)
    sec_segment_model: bpy.props.StringProperty(name='Second Segment Model', default='', update=_upd_structural)
    sec_segment_length: bpy.props.FloatProperty(name='Second Segment Length', default=0.1, min=1.0e-6, precision=6, update=_upd_live)

    backward_back: bpy.props.FloatProperty(name='Back', default=0.0, precision=6, update=_upd_live)
    backward_top: bpy.props.FloatProperty(name='Top', default=0.0, precision=6, update=_upd_live)
    backward_front: bpy.props.FloatProperty(name='Front', default=0.0, precision=6, update=_upd_live)
    backward_bottom: bpy.props.FloatProperty(name='Bottom', default=0.0, precision=6, update=_upd_live)
    forward_back: bpy.props.FloatProperty(name='Back', default=0.0, precision=6, update=_upd_live)
    forward_top: bpy.props.FloatProperty(name='Top', default=0.0, precision=6, update=_upd_live)
    forward_front: bpy.props.FloatProperty(name='Front', default=0.0, precision=6, update=_upd_live)
    forward_bottom: bpy.props.FloatProperty(name='Bottom', default=0.0, precision=6, update=_upd_live)

    sync_with_main_model: bpy.props.BoolProperty(name='Sync With Main Model', default=False, update=_upd_live)
    segment_sync_pivot_offset: bpy.props.FloatProperty(name='Segment Sync Pivot', default=0.0, precision=6, update=_upd_live)

    bottom_wheels: bpy.props.CollectionProperty(type=WOTPhysicalNameItem)
    snap_wheels: bpy.props.CollectionProperty(type=WOTPhysicalSnapItem)
    radius_overrides: bpy.props.CollectionProperty(type=WOTPhysicalRadiusOverrideItem)
    teeth_syncs: bpy.props.CollectionProperty(type=WOTPhysicalTeethSyncItem)
    hull_parts: bpy.props.CollectionProperty(type=WOTPhysicalHullPartItem)

    live_update: bpy.props.BoolProperty(name='Live Simulation', default=True, update=_upd_dynamic)
    preview_playing: bpy.props.BoolProperty(name='Play', default=False, update=_upd_dynamic)
    preview_speed: bpy.props.FloatProperty(name='Speed', default=0.0, precision=3, update=_upd_dynamic)
    preview_acceleration: bpy.props.FloatProperty(name='Acceleration', default=0.0, precision=3, update=_upd_dynamic)
    preview_accel_strength: bpy.props.FloatProperty(name='Accel Step', default=3.0, min=0.1, precision=2)
    preview_time_scale: bpy.props.FloatProperty(name='Time Scale', default=1.0, min=0.05, max=5.0, precision=2)


# ---------------------------------------------------------------------------
# Object lookup / mode context
# ---------------------------------------------------------------------------

def iter_physical_curves(chassis):
    if chassis is None:
        return []
    out = []
    for obj in bpy.data.objects:
        if obj.type == 'CURVE' and obj.get('wot_physical_track_curve', False) and _object_belongs_to_chassis(obj, chassis):
            out.append(obj)
    out.sort(key=lambda o: (
        int(o.wot_physical_track.pair_index), str(o.wot_physical_track.side),
        int(o.wot_physical_track.physical_index), o.name))
    return out


def iter_physical_preview_objects(chassis):
    if chassis is None:
        return []
    return [o for o in bpy.data.objects if o.type == 'MESH' and o.get('wot_physical_track_preview', False)
            and _object_belongs_to_chassis(o, chassis)]


def iter_physical_collision_helpers(chassis):
    if chassis is None:
        return []
    out = [o for o in bpy.data.objects if o.get('wot_physical_collision_helper', False)
           and _object_belongs_to_chassis(o, chassis)]
    out.sort(key=lambda o: (
        int(o.get('wot_physical_pair_idx', 0)), str(o.get('wot_physical_side', 'L')),
        int(o.get('wot_physical_index', 0)), str(o.get('wot_physical_wheel_name', '')), o.name))
    return out


def physical_collision_helpers_for(chassis, pair_index, side, physical_index=None, role=None):
    out = []
    for obj in iter_physical_collision_helpers(chassis):
        if int(obj.get('wot_physical_pair_idx', -1)) != int(pair_index):
            continue
        if str(obj.get('wot_physical_side', '')).upper() != str(side).upper():
            continue
        if physical_index is not None and int(obj.get('wot_physical_index', -1)) != int(physical_index):
            continue
        if role is not None and str(obj.get('wot_physical_helper_role', '')).upper() != str(role).upper():
            continue
        out.append(obj)
    return out


def physical_objects_for(chassis, pair_index, side, physical_index=None, slot=None):
    out = []
    for obj in iter_physical_preview_objects(chassis):
        if int(obj.get('wot_physical_pair_idx', -1)) != int(pair_index):
            continue
        if str(obj.get('wot_physical_side', '')).upper() != str(side).upper():
            continue
        if physical_index is not None and int(obj.get('wot_physical_index', -1)) != int(physical_index):
            continue
        if slot is not None and int(obj.get('wot_physical_segment_slot', 0)) != int(slot):
            continue
        out.append(obj)
    return out


def physical_solver_curve(source_curve):
    if source_curve is None:
        return None
    name = str(source_curve.get('wot_physical_solver_curve_name', '') or '')
    obj = bpy.data.objects.get(name) if name else None
    if obj is not None and obj.get('wot_physical_solver_curve', False) and _source_matches(obj, source_curve):
        return obj
    uid = _curve_uid(source_curve)
    for candidate in bpy.data.objects:
        if candidate.get('wot_physical_solver_curve', False) and str(candidate.get('wot_physical_source_uid', '') or '') == uid:
            source_curve['wot_physical_solver_curve_name'] = candidate.name
            return candidate
    return None


def _context_physical_curve(chassis):
    active = getattr(bpy.context, 'active_object', None)
    if active is None:
        return None
    if _data().find_chassis(active) != chassis:
        return None
    if active.get('wot_physical_track_curve', False):
        return active
    source_name = str(active.get('wot_physical_source_curve', '') or '')
    source = bpy.data.objects.get(source_name) if source_name else None
    if source is not None and source.get('wot_physical_track_curve', False):
        return source
    return None


def selected_physical_curve(chassis):
    """PhysicalTrack explicitly selected from the N-panel.

    Merely entering Physical mode or selecting a helper object must not spend
    RK4 time.  This explicit selection is the solver activation switch.
    """
    if chassis is None:
        return None
    tracks = iter_physical_curves(chassis)
    name = str(chassis.get('wot_active_physical_track_curve', '') or '')
    obj = bpy.data.objects.get(name) if name else None
    return obj if obj in tracks else None


def active_physical_curve(chassis):
    """Curve shown by the UI. Helper selection can redirect context only."""
    if chassis is None:
        return None
    tracks = iter_physical_curves(chassis)
    ctx = _context_physical_curve(chassis)
    if ctx in tracks:
        return ctx
    return selected_physical_curve(chassis)


def _solver_enabled(curve):
    if curve is None or not curve.get('wot_physical_track_curve', False):
        return False
    chassis = _data().find_chassis(curve)
    if chassis is None:
        return False
    if str(getattr(chassis, 'wot_track_representation', REP_SPLINE) or REP_SPLINE) != REP_PHYSICAL:
        return False
    if selected_physical_curve(chassis) != curve:
        return False
    return str(_ACTIVE_PHYSICAL_UID or '') == _curve_uid(curve)


def _deactivate_other_physical_tracks(keep_curve=None):
    """One scene-wide PhysicalTrack authoring context at a time.

    Multiple imported tanks may reuse pair/side/wheel names.  Their data is
    isolated by owner/source UIDs, and only the explicitly selected curve is
    allowed to expose helpers or consume RK4 time.
    """
    keep_chassis = _data().find_chassis(keep_curve) if keep_curve is not None else None
    for obj in bpy.data.objects:
        if not _data().is_segmented_chassis(obj):
            continue
        if obj == keep_chassis:
            continue
        try:
            obj['wot_active_physical_track_curve'] = ''
            _pause_chassis_runtime(obj)
            apply_representation_visibility(obj, getattr(obj, 'wot_track_representation', REP_SPLINE))
        except Exception:
            pass


def _pause_chassis_runtime(chassis):
    if chassis is None:
        return
    global _PROP_GUARD
    try:
        _PROP_GUARD = True
        for curve in iter_physical_curves(chassis):
            curve.wot_physical_track.preview_playing = False
            state = _RUNTIME.get(curve.name)
            if state is not None:
                state.settle_steps = 0
    finally:
        _PROP_GUARD = False


def _set_hidden(obj, hidden, render_too=True):
    if obj is None:
        return
    try:
        obj.hide_set(bool(hidden))
    except Exception:
        pass
    if render_too:
        try:
            obj.hide_render = bool(hidden)
        except Exception:
            pass


def _activate_chassis(chassis):
    if chassis is None:
        return
    try:
        vl = bpy.context.view_layer
        if vl is None:
            return
        for obj in list(bpy.context.selected_objects):
            try:
                obj.select_set(False)
            except Exception:
                pass
        _set_hidden(chassis, False, render_too=False)
        chassis.select_set(True)
        vl.objects.active = chassis
    except Exception:
        pass


def apply_representation_visibility(chassis, mode=None):
    """Only switch visibility among the three track representations.

    No geometry/data from Visual or Spline mode is altered.  If the current
    active object would be hidden by the switch, the chassis armature becomes
    active so the N-panel context is not lost.
    """
    if chassis is None:
        return
    mode = str(mode or getattr(chassis, 'wot_track_representation', REP_SPLINE) or REP_SPLINE)
    if mode not in {REP_VISUAL, REP_SPLINE, REP_PHYSICAL}:
        mode = REP_SPLINE

    active = getattr(bpy.context, 'active_object', None)
    active_belongs = _data().find_chassis(active) == chassis if active is not None else False
    active_will_hide = False
    if active_belongs:
        active_will_hide = (
            (active.get('wot_segmented_simple_track', False) and mode != REP_VISUAL) or
            (active.get('wot_segmented_track', False) and mode != REP_SPLINE) or
            (active.get('wot_track_spline_helper', False) and mode != REP_SPLINE) or
            ((active.get('wot_physical_track_preview', False) or
              active.get('wot_physical_collision_helper', False) or
              active.get('wot_physical_solver_curve', False) or
              active.get('wot_physical_track_curve', False)) and mode != REP_PHYSICAL)
        )
        if active_will_hide and getattr(active, 'mode', 'OBJECT') != 'OBJECT':
            try:
                bpy.ops.object.mode_set(mode='OBJECT')
            except Exception:
                pass

    for obj in bpy.data.objects:
        if _data().find_chassis(obj) != chassis:
            continue
        if obj.get('wot_segmented_simple_track', False):
            if mode == REP_VISUAL:
                _set_hidden(obj, False, render_too=False)
                try:
                    obj.hide_render = bool(obj.get('wot_segmented_prev_hide_render', False))
                except Exception:
                    pass
            else:
                _set_hidden(obj, True)
        elif obj.get('wot_segmented_track', False):
            _set_hidden(obj, mode != REP_SPLINE)
        elif obj.get('wot_track_spline_helper', False):
            _set_hidden(obj, True)
        elif obj.get('wot_physical_track_preview', False):
            selected = selected_physical_curve(chassis)
            show = (mode == REP_PHYSICAL and selected is not None and _source_matches(obj, selected))
            _set_hidden(obj, not show)
        elif obj.get('wot_physical_collision_helper', False):
            selected = selected_physical_curve(chassis)
            show = (mode == REP_PHYSICAL and selected is not None and _source_matches(obj, selected))
            _set_hidden(obj, not show)
        elif obj.get('wot_physical_solver_curve', False):
            source_name = str(obj.get('wot_physical_source_curve', '') or '')
            selected = selected_physical_curve(chassis)
            show = (mode == REP_PHYSICAL and selected is not None and _source_matches(obj, selected))
            _set_hidden(obj, not show)
        elif obj.get('wot_physical_track_curve', False):
            # sourceCollisionHullPoints are an authoring object; keep hidden
            # until the explicit Edit Collision Source operator is used.
            _set_hidden(obj, True)

    if active_will_hide:
        _activate_chassis(chassis)


def representation_update(self, context):
    global _ACTIVE_PHYSICAL_UID
    try:
        chassis = self if _data().is_segmented_chassis(self) else _data().find_chassis(self)
        if chassis is not None:
            mode = getattr(chassis, 'wot_track_representation', REP_SPLINE)
            if str(mode) != REP_PHYSICAL:
                selected = selected_physical_curve(chassis)
                if selected is not None and str(_ACTIVE_PHYSICAL_UID or '') == _curve_uid(selected):
                    _ACTIVE_PHYSICAL_UID = ''
                _pause_chassis_runtime(chassis)
            apply_representation_visibility(chassis, mode)
    except Exception as exc:
        print('[WoT Physical] representation switch:', exc)


# ---------------------------------------------------------------------------
# XML parser
# ---------------------------------------------------------------------------

def _parse_snap_wheels(node):
    out = []
    root = node.find('snapWheels') if node is not None else None
    if root is None:
        return out
    for key in ('topFront', 'topBack', 'bottomBack', 'bottomFront'):
        item = root.find(key)
        if item is None:
            continue
        base = _vec(_text(item, 'basePos'), 2)
        shift = _vec(_text(item, 'shiftVec'), 2)
        out.append({
            'key': key,
            'wheel_name': _text(item, 'wheelName'),
            'base_x': float(base[0]), 'base_y': float(base[1]),
            'shift_x': float(shift[0]), 'shift_y': float(shift[1]),
            'joint_idx': _int(item, 'jointIdx', 0),
        })
    return out


def _parse_source_points(node):
    out = []
    root = node.find('sourceCollisionHullPoints') if node is not None else None
    if root is None:
        return out
    for section in ('top', 'bottom'):
        sec = root.find(section)
        if sec is None:
            continue
        for r_idx, range_node in enumerate(sec.findall('range')):
            for p_idx, point in enumerate(range_node.findall('point')):
                raw = _vec(point.text, 3)
                out.append({
                    'section': section, 'range_index': int(r_idx), 'point_index': int(p_idx),
                    'raw': [float(raw[0]), float(raw[1]), float(raw[2])],
                })
    return out


def _parse_collision_hull(node):
    out = []
    root = node.find('collisionHull') if node is not None else None
    if root is None:
        return out
    for section in ('top', 'bottom'):
        sec = root.find(section)
        if sec is None:
            continue
        for part in sec.findall('part'):
            out.append({
                'section': section,
                'x_start': _float(part, 'xStart', 0.0),
                'x_step': _float(part, 'xStep', 0.01),
                'y_samples': _text(part, 'ySamples', ''),
            })
    return out


def _parse_wheel_radii(chassis_node):
    """Best-effort generic wheel radius extraction from chassis/wheels."""
    out = {}
    wheels = chassis_node.find('wheels') if chassis_node is not None else None
    if wheels is None:
        return out
    for child in list(wheels):
        tag = str(child.tag)
        if tag == 'wheel':
            name = _text(child, 'name')
            radius = _float(child, 'radius', _float(child, 'geometry/radius', 0.0))
            if name and radius > 0.0:
                out[name] = radius
        elif tag == 'group':
            template = _text(child, 'template')
            start = _int(child, 'startIndex', 0)
            count = _int(child, 'count', 0)
            radius = _float(child, 'radius', _float(child, 'geometry/radius', 0.0))
            if template and count > 0 and radius > 0.0:
                for idx in range(start, start + count):
                    out['%s%d' % (template, idx)] = radius
    return out


def _parse_side(node, side, physical_index, wheel_radii):
    main = node.find('mainSegment')
    sec = node.find('secSegment')
    backward = node.find('springsLength/backwardMovement')
    forward = node.find('springsLength/forwardMovement')
    radius_overrides = []
    for wheel in node.findall('radiusOverrides/wheel'):
        radius_overrides.append({'name': _text(wheel, 'name'), 'radius': _float(wheel, 'radius', 0.0)})
    teeth = node.find('teethSyncs')
    teeth_items = []
    if teeth is not None:
        for sync in teeth.findall('sync'):
            teeth_items.append({
                'name': _text(sync, 'name'),
                'start_angle': _float(sync, 'startAngle', 0.0),
                'teeth_count': _int(sync, 'teethCount', 0),
            })
    return {
        'side': side,
        'physical_index': int(physical_index),
        'track_pair_idx': _int(node, 'trackPairIdx', 0),
        'segments_count': max(2, _int(node, 'segmentsCount', 2)),
        'segments_outer_thickness': _float(node, 'segmentsOuterThickness', 0.0),
        'segments_inner_thickness': _float(node, 'segmentsInnerThickness', 0.0),
        'segments_plane_offset': _float(node, 'segmentsPlaneOffset', 0.0),
        'main_model': _text(main, 'model') if main is not None else '',
        'main_length': _float(main, 'length', 0.1) if main is not None else 0.1,
        'sec_model': _text(sec, 'model') if sec is not None else '',
        'sec_length': _float(sec, 'length', 0.1) if sec is not None else 0.1,
        'springs': {
            'backward': {k: _float(backward, k, 0.0) for k in ('back', 'top', 'front', 'bottom')},
            'forward': {k: _float(forward, k, 0.0) for k in ('back', 'top', 'front', 'bottom')},
        },
        'bottom_wheels': [str(w.text or '').strip() for w in node.findall('bottomWheels/wheel') if str(w.text or '').strip()],
        'snap_wheels': _parse_snap_wheels(node),
        'radius_overrides': radius_overrides,
        'teeth_sync_with_main': _bool(teeth, 'syncWithMainModel', False),
        'teeth_pivot': _float(teeth, 'segmentSyncPivotOffset', 0.0),
        'teeth_syncs': teeth_items,
        'collision_hull': _parse_collision_hull(node),
        'source_points': _parse_source_points(node),
        'wheel_radii': dict(wheel_radii),
    }


def parse_chassis_physical_tracks(chassis_node):
    root = chassis_node.find('physicalTracks') if chassis_node is not None else None
    if root is None:
        return []
    radii = _parse_wheel_radii(chassis_node)
    counts = {'left': 0, 'right': 0}
    out = []
    for child in list(root):
        tag = str(child.tag).lower()
        if tag not in counts:
            continue
        idx = counts[tag]
        counts[tag] += 1
        out.append(_parse_side(child, 'L' if tag == 'left' else 'R', idx, radii))
    out.sort(key=lambda d: (int(d['track_pair_idx']), d['side'], int(d['physical_index'])))
    return out


# ---------------------------------------------------------------------------
# Scene authoring objects
# ---------------------------------------------------------------------------

def _helper_material(name, color):
    mat = bpy.data.materials.get(name)
    if mat is None:
        mat = bpy.data.materials.new(name)
    try:
        mat.diffuse_color = color
    except Exception:
        pass
    return mat


def _new_curve_obj(collection, chassis, physical):
    pair = int(physical['track_pair_idx'])
    side = str(physical['side'])
    pidx = int(physical['physical_index'])
    name = 'WoT_PhysicalSource_P%d_%s_%d' % (pair, side, pidx)
    data = bpy.data.curves.new(name, 'CURVE')
    data.dimensions = '3D'
    data.resolution_u = 1
    source = list(physical.get('source_points') or [])
    groups = []
    for section in ('top', 'bottom'):
        sec = [r for r in source if r['section'] == section]
        by_range = {}
        for rec in sec:
            by_range.setdefault(int(rec['range_index']), []).append(rec)
        for r_idx in sorted(by_range):
            group = sorted(by_range[r_idx], key=lambda r: int(r['point_index']))
            if group:
                groups.append(group)
    # Vehicles without sourceCollisionHullPoints still need an owner object.
    if not groups:
        pseudo = []
        for snap in physical.get('snap_wheels') or []:
            pseudo.append({
                'section': 'snap', 'range_index': 0, 'point_index': len(pseudo),
                'snap_key': snap['key'],
                'raw': [float(physical['segments_plane_offset']), float(snap['base_y']), float(snap['base_x'])],
            })
        if pseudo:
            groups = [pseudo]

    meta, initial = [], []
    for group in groups:
        spline = data.splines.new('POLY')
        spline.points.add(len(group) - 1)
        flat = []
        for rec in group:
            raw = rec['raw']
            flat.extend((float(raw[0]), -float(raw[2]), float(raw[1]), 1.0))
            meta.append(dict(rec))
            initial.append([float(raw[0]), -float(raw[2]), float(raw[1])])
        spline.points.foreach_set('co', flat)
        spline.use_cyclic_u = False

    obj = bpy.data.objects.new(name, data)
    collection.objects.link(obj)
    obj.parent = chassis
    obj.matrix_parent_inverse = Matrix.Identity(4)
    obj.matrix_basis = Matrix.Identity(4)
    obj.hide_render = True
    obj.show_in_front = True
    obj['wot_physical_track_curve'] = True
    obj['wot_physical_helper_role'] = 'SOURCE'
    obj['wot_physical_point_meta_json'] = json.dumps(meta, separators=(',', ':'))
    obj['wot_physical_initial_points_json'] = json.dumps(initial, separators=(',', ':'))
    obj['wot_physical_raw_json'] = json.dumps(physical, separators=(',', ':'), sort_keys=True)
    _curve_uid(obj)
    _stamp_owner(obj, chassis)
    try:
        obj.color = (0.05, 0.25, 1.0, 1.0)
        data.bevel_depth = 0.006
        data.bevel_resolution = 0
        data.materials.append(_helper_material('WoT Physical Source', (0.04, 0.18, 1.0, 1.0)))
    except Exception:
        pass
    _set_hidden(obj, True)
    return obj


def _fill_settings(curve, physical):
    global _PROP_GUARD
    st = curve.wot_physical_track
    try:
        _PROP_GUARD = True
        st.pair_index = int(physical['track_pair_idx'])
        st.side = str(physical['side'])
        st.physical_index = int(physical['physical_index'])
        st.segments_count = int(physical['segments_count'])
        st.segments_outer_thickness = float(physical['segments_outer_thickness'])
        st.segments_inner_thickness = float(physical['segments_inner_thickness'])
        st.segments_plane_offset = float(physical['segments_plane_offset'])
        st.main_segment_model = str(physical['main_model'] or '')
        st.main_segment_length = max(1.0e-6, float(physical['main_length'] or 0.1))
        st.sec_segment_model = str(physical['sec_model'] or '')
        st.sec_segment_length = max(1.0e-6, float(physical['sec_length'] or st.main_segment_length))
        for prefix in ('backward', 'forward'):
            vals = physical['springs'][prefix]
            for key in ('back', 'top', 'front', 'bottom'):
                setattr(st, '%s_%s' % (prefix, key), float(vals.get(key, 0.0)))
        st.sync_with_main_model = bool(physical.get('teeth_sync_with_main', False))
        st.segment_sync_pivot_offset = float(physical.get('teeth_pivot', 0.0))

        st.bottom_wheels.clear()
        for name in physical.get('bottom_wheels') or []:
            st.bottom_wheels.add().value = str(name)
        st.snap_wheels.clear()
        for src in physical.get('snap_wheels') or []:
            item = st.snap_wheels.add()
            item.key = str(src['key'])
            item.wheel_name = str(src['wheel_name'])
            item.base_x = float(src['base_x'])
            item.base_y = float(src['base_y'])
            item.shift_x = float(src['shift_x'])
            item.shift_y = float(src['shift_y'])
            item.joint_idx = int(src['joint_idx'])
        st.radius_overrides.clear()
        for src in physical.get('radius_overrides') or []:
            item = st.radius_overrides.add()
            item.name = str(src['name'])
            item.radius = max(1.0e-6, float(src['radius']))
            item.imported = True
        st.teeth_syncs.clear()
        for src in physical.get('teeth_syncs') or []:
            item = st.teeth_syncs.add()
            item.name = str(src['name'])
            item.start_angle = float(src['start_angle'])
            item.teeth_count = int(src['teeth_count'])
        st.hull_parts.clear()
        for src in physical.get('collision_hull') or []:
            item = st.hull_parts.add()
            item.section = str(src['section'])
            item.x_start = float(src['x_start'])
            item.x_step = float(src['x_step'])
            item.y_samples = str(src['y_samples'])
    finally:
        _PROP_GUARD = False


def _bone_local_position(chassis, name):
    if chassis is None or not name:
        return None
    try:
        bone = chassis.data.bones.get(str(name)) if chassis.type == 'ARMATURE' else None
        if bone is not None:
            return bone.matrix_local.translation.copy()
    except Exception:
        pass
    for obj in bpy.data.objects:
        if obj.name == str(name) and _data().find_chassis(obj) == chassis:
            try:
                return obj.matrix_local.translation.copy()
            except Exception:
                return obj.location.copy()
    return None



# ---------------------------------------------------------------------------
# PhysicalTrack 2-D <-> Blender chassis-plane coordinate mapping
# ---------------------------------------------------------------------------
# BigWorld vehicle assets normally map PhysicalTrack (longitudinal,height) to
# Blender local (Y,Z) as (-longitudinal,+height).  Some chassis assets are
# imported with a mirrored/rotated local frame.  Do not hardcode one sign for
# every vehicle: fit one of the eight orthogonal axis/sign mappings against the
# named snap-wheel bones and keep the best mapping per PhysicalTrack side.
_PHYS_MAPS = (
    (-1.0, 0.0,  0.0, 1.0, 'Y=-X Z=+Y'),
    ( 1.0, 0.0,  0.0, 1.0, 'Y=+X Z=+Y'),
    (-1.0, 0.0,  0.0,-1.0, 'Y=-X Z=-Y'),
    ( 1.0, 0.0,  0.0,-1.0, 'Y=+X Z=-Y'),
    ( 0.0,-1.0,  1.0, 0.0, 'Y=-Y Z=+X'),
    ( 0.0, 1.0,  1.0, 0.0, 'Y=+Y Z=+X'),
    ( 0.0,-1.0, -1.0, 0.0, 'Y=-Y Z=-X'),
    ( 0.0, 1.0, -1.0, 0.0, 'Y=+Y Z=-X'),
)


def _map_apply(code, px, py):
    code = int(code) if 0 <= int(code) < len(_PHYS_MAPS) else 0
    a, b, c, d, _label = _PHYS_MAPS[code]
    return a * float(px) + b * float(py), c * float(px) + d * float(py)


def _map_inverse(code, by, bz):
    code = int(code) if 0 <= int(code) < len(_PHYS_MAPS) else 0
    a, b, c, d, _label = _PHYS_MAPS[code]
    det = a * d - b * c
    if abs(det) <= 1.0e-9:
        return -float(by), float(bz)
    # inverse of the 2x2 signed permutation matrix
    px = ( d * float(by) - b * float(bz)) / det
    py = (-c * float(by) + a * float(bz)) / det
    return px, py


def _calibrate_physical_frame(chassis, curve):
    """Fit the track's 2-D XML frame to the imported armature frame.

    basePos is a PhysicalTrack-space wheel centre.  The same named snap wheel
    bone gives us its Blender-space centre.  Fitting signs/axis order here
    avoids vehicle-specific front/back mirroring (e.g. Ares 90 C) while still
    leaving the actual XML values untouched for export.
    """
    if curve is None:
        return
    st = curve.wot_physical_track
    pairs = []
    for snap in st.snap_wheels:
        bone = _bone_local_position(chassis, str(snap.wheel_name))
        if bone is None:
            continue
        pairs.append((float(snap.base_x), float(snap.base_y), float(bone.y), float(bone.z)))

    # Default BigWorld->Blender mapping when there is not enough geometry to
    # infer a frame reliably.
    best_code, best_ty, best_tz, best_rmse = 0, 0.0, 0.0, 1.0e30
    if len(pairs) >= 2:
        for code in range(len(_PHYS_MAPS)):
            mapped = [_map_apply(code, px, py) for px, py, _by, _bz in pairs]
            ty = sum(pairs[i][2] - mapped[i][0] for i in range(len(pairs))) / len(pairs)
            tz = sum(pairs[i][3] - mapped[i][1] for i in range(len(pairs))) / len(pairs)
            err = 0.0
            for i, (_px, _py, by, bz) in enumerate(pairs):
                my, mz = mapped[i]
                dy = by - (my + ty)
                dz = bz - (mz + tz)
                err += dy * dy + dz * dz
            rmse = math.sqrt(err / len(pairs))
            if rmse < best_rmse:
                best_code, best_ty, best_tz, best_rmse = code, ty, tz, rmse
    elif len(pairs) == 1:
        px, py, by, bz = pairs[0]
        my, mz = _map_apply(0, px, py)
        best_ty, best_tz = by - my, bz - mz
        best_rmse = 0.0

    curve['wot_physical_map_code'] = int(best_code)
    curve['wot_physical_map_ty'] = float(best_ty)
    curve['wot_physical_map_tz'] = float(best_tz)
    curve['wot_physical_map_rmse'] = float(best_rmse if best_rmse < 1.0e29 else -1.0)
    curve['wot_physical_map_label'] = _PHYS_MAPS[int(best_code)][4]


def _phys_to_blender_planar(curve, px, py):
    code = int(curve.get('wot_physical_map_code', 0) or 0) if curve is not None else 0
    by, bz = _map_apply(code, px, py)
    if curve is not None:
        by += float(curve.get('wot_physical_map_ty', 0.0) or 0.0)
        bz += float(curve.get('wot_physical_map_tz', 0.0) or 0.0)
    return by, bz


def _blender_to_phys_planar(curve, by, bz):
    code = int(curve.get('wot_physical_map_code', 0) or 0) if curve is not None else 0
    if curve is not None:
        by -= float(curve.get('wot_physical_map_ty', 0.0) or 0.0)
        bz -= float(curve.get('wot_physical_map_tz', 0.0) or 0.0)
    return _map_inverse(code, by, bz)


def _remap_source_curve_geometry(curve):
    """Rebuild authoring/source points after frame calibration."""
    if curve is None or curve.type != 'CURVE':
        return
    try:
        meta = json.loads(str(curve.get('wot_physical_point_meta_json', '[]') or '[]'))
    except Exception:
        return
    flat_index = 0
    for spline in curve.data.splines:
        for point in spline.points:
            if flat_index >= len(meta):
                return
            rec = meta[flat_index]
            raw = rec.get('raw') or []
            if len(raw) >= 3:
                # sourceCollisionHullPoints are BigWorld XYZ.  Track 2-D uses
                # longitudinal=raw.z and height=raw.y; raw.x is the plane.
                by, bz = _phys_to_blender_planar(curve, float(raw[2]), float(raw[1]))
                point.co = (float(raw[0]), float(by), float(bz), 1.0)
            flat_index += 1

def _name_side(name):
    up = str(name or '').upper()
    if '_L' in up or 'LEFT' in up:
        return 'L'
    if '_R' in up or 'RIGHT' in up:
        return 'R'
    return ''


def _snap_by_name(st):
    return {str(s.wheel_name): s for s in st.snap_wheels if str(s.wheel_name)}


def _snap_radius(item):
    if item is None:
        return 0.0
    return math.hypot(float(item.shift_x), float(item.shift_y))


def _radius_override(st, name):
    for item in st.radius_overrides:
        if str(item.name) == str(name):
            return float(item.radius), True
    return None, False


def _raw_physical(curve):
    try:
        return json.loads(str(curve.get('wot_physical_raw_json', '{}') or '{}'))
    except Exception:
        return {}


def _wheel_plane_reference(chassis, curve):
    """Return the lateral bone-X plane for this PhysicalTrack.

    Multi-belt chassis can expose several L/R wheel rows with the same side
    suffix.  ``segmentsPlaneOffset`` identifies one belt, but imported skeleton
    origins are not guaranteed to be numerically identical to the XML plane.
    Use the explicitly referenced bottom/snap wheels as the authoritative row
    and estimate its Blender local X from their bones.
    """
    st = curve.wot_physical_track
    xs = []
    explicit = []
    explicit.extend(str(item.value or '').strip() for item in st.bottom_wheels)
    explicit.extend(str(item.wheel_name or '').strip() for item in st.snap_wheels)
    seen = set()
    for name in explicit:
        if not name or name in seen:
            continue
        seen.add(name)
        bone = _bone_local_position(chassis, name)
        if bone is not None:
            xs.append(float(bone.x))
    if xs:
        xs.sort()
        mid = len(xs) // 2
        ref = xs[mid] if len(xs) % 2 else 0.5 * (xs[mid - 1] + xs[mid])
        spread = max(abs(x - ref) for x in xs) if xs else 0.0
        # Enough room for tiny skeleton inconsistencies, but not enough to pull
        # a neighbouring inner/outer belt into this solver.
        tol = max(0.055, min(0.18, spread + 0.055))
        return float(ref), float(tol)
    return float(st.segments_plane_offset), max(0.07, min(0.18, abs(float(st.segments_outer_thickness)) * 1.5 + 0.05))


def _explicit_wheel_names(curve):
    """Names explicitly owned by one PhysicalTrack in XML.

    These are safe to associate with this belt even on vehicles that have two
    physical belts in almost the same lateral plane (Ares-style inner/outer
    tracks).
    """
    st = curve.wot_physical_track
    names = set()
    for item in st.bottom_wheels:
        name = str(item.value or '').strip()
        if name:
            names.add(name)
    for item in st.snap_wheels:
        name = str(item.wheel_name or '').strip()
        if name:
            names.add(name)
    return names


def _sibling_explicit_wheel_names(chassis, curve):
    """Explicit wheel names reserved by other PhysicalTracks on this chassis."""
    out = set()
    if chassis is None:
        return out
    for other in iter_physical_curves(chassis):
        if other == curve:
            continue
        try:
            if str(other.wot_physical_track.side) != str(curve.wot_physical_track.side):
                continue
        except Exception:
            continue
        out.update(_explicit_wheel_names(other))
    return out


def _median(values, default=0.0):
    values = sorted(float(v) for v in values if v is not None)
    if not values:
        return float(default)
    n = len(values)
    return values[n // 2] if n & 1 else 0.5 * (values[n // 2 - 1] + values[n // 2])


def _support_candidate_ok(chassis, curve, name, raw):
    """Conservative generic return-roller inference.

    ``bottomWheels`` and ``snapWheels`` are belt-specific XML data, while the
    chassis wheel table is shared by every PhysicalTrack.  On multi-belt tanks
    the old code treated every same-plane wheel as a return roller, which made
    an inner belt wrap around the outer belt's wheels.  A non-explicit wheel is
    accepted only when it looks like a real upper support roller: it must lie
    above the explicit road-wheel row, inside its longitudinal span and be
    noticeably smaller than the road wheels.  Explicit wheels are never
    filtered by this heuristic.
    """
    bone = _bone_local_position(chassis, name)
    if bone is None:
        return False

    st = curve.wot_physical_track
    bottom_names = [str(i.value or '').strip() for i in st.bottom_wheels if str(i.value or '').strip()]
    bottom_bones = [_bone_local_position(chassis, n) for n in bottom_names]
    bottom_bones = [b for b in bottom_bones if b is not None]
    if len(bottom_bones) < 2:
        return True

    zs = [float(b.z) for b in bottom_bones]
    ys = [float(b.y) for b in bottom_bones]
    baseline_z = _median(zs)
    y_lo, y_hi = min(ys), max(ys)

    radii = raw.get('wheel_radii') or {}
    road_radii = []
    for n in bottom_names:
        r, _override = _radius_override(st, n)
        if r is None or r <= 1.0e-6:
            r = float(radii.get(n, 0.0) or 0.0)
        if r > 1.0e-6:
            road_radii.append(float(r))
    median_r = _median(road_radii, 0.0)
    cand_r = float(radii.get(str(name), 0.0) or 0.0)

    # Keep only upper rollers inside the authored running-gear span.
    span_pad = max(0.10, median_r * 0.75 if median_r > 0.0 else 0.20)
    if float(bone.y) < y_lo - span_pad or float(bone.y) > y_hi + span_pad:
        return False
    vertical_margin = max(0.035, median_r * 0.16 if median_r > 0.0 else 0.06)
    if float(bone.z) <= baseline_z + vertical_margin:
        return False

    # Return rollers are normally substantially smaller than road wheels.  This
    # gate is intentionally loose so ordinary tanks keep their support rollers,
    # while a second full-size Ares wheel row is not mistaken for one.
    if median_r > 1.0e-6 and cand_r > 1.0e-6 and cand_r > median_r * 0.82:
        return False
    return True


def _all_helper_wheel_names(chassis, curve):
    st = curve.wot_physical_track
    raw = _raw_physical(curve)
    names = []

    def add(name):
        name = str(name or '').strip()
        if name and name not in names:
            names.append(name)

    # XML-explicit members always belong to this exact PhysicalTrack.
    explicit = _explicit_wheel_names(curve)
    for item in st.bottom_wheels:
        add(item.value)
    for item in st.snap_wheels:
        add(item.wheel_name)

    # Return/support rollers are not listed in bottomWheels.  The chassis wheel
    # table is shared, so first exclude wheels explicitly owned by another belt,
    # then apply same-plane + upper-support geometry filtering.
    reserved = _sibling_explicit_wheel_names(chassis, curve)
    plane_x, plane_tol = _wheel_plane_reference(chassis, curve)
    for name in (raw.get('wheel_radii') or {}).keys():
        name = str(name or '').strip()
        if not name or name in explicit or name in reserved:
            continue
        if _name_side(name) != st.side:
            continue
        bone = _bone_local_position(chassis, name)
        if bone is None:
            continue
        if abs(float(bone.x) - plane_x) > plane_tol:
            continue
        if not _support_candidate_ok(chassis, curve, name, raw):
            continue
        add(name)
    return names

def _unit_cylinder_mesh(name, segments=24):
    verts, faces = [], []
    n = max(8, int(segments))
    for x in (-0.5, 0.5):
        for i in range(n):
            a = 2.0 * math.pi * i / n
            verts.append((x, math.cos(a), math.sin(a)))
    for i in range(n):
        j = (i + 1) % n
        faces.append((i, j, n + j, n + i))
    faces.append(tuple(range(n - 1, -1, -1)))
    faces.append(tuple(range(n, 2 * n)))
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    return mesh


def _wheel_base_radius(curve, name):
    st = curve.wot_physical_track
    # shiftVec is NOT the wheel radius.  A game-side stress test with a huge
    # shiftVec moves the snap/control point while the wheel keeps its original
    # size.  Radius comes from radiusOverrides / the chassis wheel table.
    value, override = _radius_override(st, name)
    if value is not None:
        return max(1.0e-6, value), override
    raw = _raw_physical(curve)
    value = float((raw.get('wheel_radii') or {}).get(str(name), 0.0) or 0.0)
    if value > 1.0e-6:
        return value, False
    # Last-resort import fallback only.  Freeze the authored magnitude at
    # helper creation; later shiftVec edits never resize the wheel proxy.
    snap = _snap_by_name(st).get(str(name))
    if snap is not None:
        value = _snap_radius(snap)
        if value > 1.0e-6:
            return value, False
    return 1.0e-6, False


def _wheel_center(chassis, curve, name):
    st = curve.wot_physical_track
    # The helper represents the actual imported wheel, so prefer the named bone
    # centre.  This fixes chassis whose local forward axis is mirrored relative
    # to the Black-Rock convention.  XML basePos remains authoritative data and
    # is converted through the calibrated 2-D frame when no bone exists.
    bone = _bone_local_position(chassis, name)
    if bone is not None:
        return Vector((float(st.segments_plane_offset), float(bone.y), float(bone.z))), True
    snap = _snap_by_name(st).get(str(name))
    if snap is not None:
        by, bz = _phys_to_blender_planar(curve, float(snap.base_x), float(snap.base_y))
        return Vector((float(st.segments_plane_offset), float(by), float(bz))), False
    return None, False


def _create_wheel_helper(collection, chassis, curve, name):
    st = curve.wot_physical_track
    width = max(0.04, abs(float(st.segments_outer_thickness)) + abs(float(st.segments_inner_thickness)))
    center, from_bone = _wheel_center(chassis, curve, name)
    if center is None:
        return None
    radius, had_override = _wheel_base_radius(curve, name)
    if radius <= 1.0e-5:
        return None
    mesh = _unit_cylinder_mesh('WoT_PT_WheelMesh_%s' % name)
    obj = bpy.data.objects.new('PT_Wheel_%s_P%d_%s' % (name, int(st.pair_index), st.side), mesh)
    collection.objects.link(obj)
    obj.parent = chassis
    obj.matrix_parent_inverse = Matrix.Identity(4)
    obj.location = center
    obj.scale = (width, radius, radius)
    obj.lock_location = (True, False, False)
    obj.lock_rotation = (True, True, True)
    obj.lock_scale = (True, False, False)
    obj.hide_render = True
    obj.show_in_front = True
    obj.display_type = 'SOLID'
    try:
        obj.color = (0.03, 0.20, 1.0, 0.55)
        obj.data.materials.append(_helper_material('WoT Physical Wheel', (0.03, 0.20, 1.0, 1.0)))
    except Exception:
        pass
    obj['wot_physical_collision_helper'] = True
    obj['wot_physical_helper_role'] = 'WHEEL'
    obj['wot_physical_pair_idx'] = int(st.pair_index)
    obj['wot_physical_side'] = str(st.side)
    obj['wot_physical_index'] = int(st.physical_index)
    _stamp_source(obj, curve)
    obj['wot_physical_wheel_name'] = str(name)
    _stamp_owner(obj, chassis)
    obj['wot_physical_base_radius'] = float(radius)
    obj['wot_physical_base_width'] = float(width)
    obj['wot_physical_had_radius_override'] = bool(had_override)
    obj['wot_physical_center_from_bone'] = bool(from_bone)
    obj['wot_physical_initial_location'] = [float(center.x), float(center.y), float(center.z)]
    obj['wot_physical_initial_radius'] = float(radius)
    obj['wot_physical_last_y'] = float(center.y)
    obj['wot_physical_last_z'] = float(center.z)
    obj['wot_physical_last_radius'] = float(radius)
    snap = _snap_by_name(st).get(str(name))
    if snap is not None:
        obj['wot_physical_snap_key'] = str(snap.key)
    _set_hidden(obj, True)
    return obj


def _build_wheel_helpers(collection, chassis, curve):
    out = []
    for name in _all_helper_wheel_names(chassis, curve):
        obj = _create_wheel_helper(collection, chassis, curve, name)
        if obj is not None:
            out.append(obj)
    return out


def _reconcile_wheel_helpers(curve):
    if curve is None or not curve.get('wot_physical_track_curve', False):
        return
    chassis = _data().find_chassis(curve)
    if chassis is None:
        return
    st = curve.wot_physical_track
    expected = set(_all_helper_wheel_names(chassis, curve))
    existing = physical_collision_helpers_for(chassis, st.pair_index, st.side, st.physical_index, role='WHEEL')
    by_name = {str(o.get('wot_physical_wheel_name', '') or ''): o for o in existing}
    for name, obj in list(by_name.items()):
        if name not in expected:
            try:
                mesh = obj.data if obj.type == 'MESH' else None
                bpy.data.objects.remove(obj, do_unlink=True)
                if mesh is not None and mesh.users == 0:
                    bpy.data.meshes.remove(mesh)
            except Exception:
                pass
    collection = curve.users_collection[0] if curve.users_collection else bpy.context.collection
    for name in sorted(expected):
        if name not in by_name:
            obj = _create_wheel_helper(collection, chassis, curve, name)
            if obj is not None and getattr(chassis, 'wot_track_representation', REP_SPLINE) == REP_PHYSICAL:
                _set_hidden(obj, False)


# ---------------------------------------------------------------------------
# Pure 2D chain solver
# ---------------------------------------------------------------------------

def _cross(o, a, b):
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _convex_hull(points):
    pts = sorted(set((round(float(x), 9), round(float(y), 9)) for x, y in points))
    if len(pts) <= 2:
        return list(pts)
    lower = []
    for p in pts:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], p) <= 0.0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], p) <= 0.0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _cyclic_length(points):
    if len(points) < 2:
        return 0.0
    return sum(math.hypot(points[(i + 1) % len(points)][0] - points[i][0],
                          points[(i + 1) % len(points)][1] - points[i][1]) for i in range(len(points)))


def _resample_cyclic(points, count):
    count = max(2, int(count))
    if len(points) < 2:
        return [(0.0, 0.0)] * count
    seg = []
    total = 0.0
    for i in range(len(points)):
        a, b = points[i], points[(i + 1) % len(points)]
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        seg.append(length)
        total += length
    if total <= _EPS:
        return [tuple(points[0])] * count
    out = []
    step = total / count
    edge = 0
    edge_start = 0.0
    for k in range(count):
        target = k * step
        while edge < len(seg) - 1 and edge_start + seg[edge] < target:
            edge_start += seg[edge]
            edge += 1
        a, b = points[edge], points[(edge + 1) % len(points)]
        length = max(_EPS, seg[edge])
        u = max(0.0, min(1.0, (target - edge_start) / length))
        out.append((a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u))
    return out


def _helper_circle(obj):
    # Convert through the per-track calibrated frame instead of assuming every
    # chassis uses Blender Y=-PhysicalX.
    source = _source_curve_from_obj(obj)
    x, y = _blender_to_phys_planar(source, float(obj.location.y), float(obj.location.z))
    radius = 0.5 * (abs(float(obj.scale.y)) + abs(float(obj.scale.z)))
    return (float(x), float(y), max(1.0e-6, radius))


def _wheel_role_sets(curve):
    """Classify wheel helpers by how the native path uses them.

    bottomWheels is explicit XML data.  Wheels present on the same lateral row
    but absent from bottomWheels are return/support rollers.  Snap wheels are
    end/control wheels and are handled separately from generic supports.
    """
    st = curve.wot_physical_track
    bottom = {str(item.value or '').strip() for item in st.bottom_wheels if str(item.value or '').strip()}
    snap = {str(item.wheel_name or '').strip(): str(item.key) for item in st.snap_wheels if str(item.wheel_name or '').strip()}
    top_snap = {name for name, key in snap.items() if key in {'topFront', 'topBack'}}
    bottom_snap = {name for name, key in snap.items() if key in {'bottomFront', 'bottomBack'}}
    chassis = _data().find_chassis(curve)
    all_names = {str(o.get('wot_physical_wheel_name', '') or '') for o in physical_collision_helpers_for(
        chassis, st.pair_index, st.side, st.physical_index, role='WHEEL')}
    support = {name for name in all_names if name and name not in bottom and name not in snap}
    road = set(bottom) - set(top_snap)
    return {
        'bottom': bottom, 'road': road, 'support': support,
        'top_snap': top_snap, 'bottom_snap': bottom_snap, 'snap': set(snap),
    }


def _circle_map(curve):
    chassis = _data().find_chassis(curve)
    st = curve.wot_physical_track
    out = {}
    for obj in physical_collision_helpers_for(chassis, st.pair_index, st.side, st.physical_index, role='WHEEL'):
        name = str(obj.get('wot_physical_wheel_name', '') or '')
        if name:
            out[name] = _helper_circle(obj)
    return out


def _lower_external_tangent(c1, c2):
    """Return lower external tangent contact points for two circles.

    Result is (p1,p2), or None when one circle geometrically contains the other.
    This is used only for the XML bottomWheels chain, where the game keeps the
    lower run supported instead of allowing a free hanging cable between every
    road wheel.
    """
    x1, y1, r1 = c1
    x2, y2, r2 = c2
    dx, dy = x2 - x1, y2 - y1
    L = math.hypot(dx, dy)
    if L <= 1.0e-8:
        return None
    a = (r1 - r2) / L
    if abs(a) >= 1.0:
        return None
    ux, uy = dx / L, dy / L
    px, py = -uy, ux
    h = math.sqrt(max(0.0, 1.0 - a * a))
    candidates = []
    for sign in (-1.0, 1.0):
        nx = a * ux + sign * h * px
        ny = a * uy + sign * h * py
        p1 = (x1 + r1 * nx, y1 + r1 * ny)
        p2 = (x2 + r2 * nx, y2 + r2 * ny)
        candidates.append((0.5 * (p1[1] + p2[1]), p1, p2))
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1], candidates[0][2]


def _line_y_at_x(p1, p2, x):
    dx = p2[0] - p1[0]
    if abs(dx) <= 1.0e-8:
        return None
    u = (float(x) - p1[0]) / dx
    if u < -1.0e-5 or u > 1.00001:
        return None
    u = max(0.0, min(1.0, u))
    return p1[1] + (p2[1] - p1[1]) * u


def _bottom_guide_y(curve, x, circles=None, roles=None):
    circles = circles or _circle_map(curve)
    roles = roles or _wheel_role_sets(curve)
    road = [(name, circles[name]) for name in roles['road'] if name in circles]
    road.sort(key=lambda item: item[1][0])
    if len(road) < 2:
        return None
    best = None
    for (_n1, c1), (_n2, c2) in zip(road[:-1], road[1:]):
        tangent = _lower_external_tangent(c1, c2)
        if tangent is None:
            continue
        y = _line_y_at_x(tangent[0], tangent[1], x)
        if y is not None:
            best = y if best is None else min(best, y)
    return best


def _top_guide_y(curve, x, circles=None, roles=None):
    """Lower support envelope for the upper run.

    End snap wheels are part of the support chain as well as return rollers.
    FIX8 omitted them from this guide, leaving both end spans as free cable and
    making a stationary belt look much looser than the game.  Road wheels are
    *not* used to build the sag parabola; they are handled as hard circle
    obstacles separately, which is important for Ares-style inner belts whose
    top run can physically touch the tops of large owned wheels.
    """
    circles = circles or _circle_map(curve)
    roles = roles or _wheel_role_sets(curve)
    names = set(roles['support']) | set(roles['top_snap'])
    supports = [circles[name] for name in names if name in circles]
    supports.sort(key=lambda c: c[0])
    if len(supports) < 2:
        return None
    for c1, c2 in zip(supports[:-1], supports[1:]):
        x1, y1, r1 = c1
        x2, y2, r2 = c2
        lo, hi = sorted((x1, x2))
        if float(x) < lo - 1.0e-6 or float(x) > hi + 1.0e-6:
            continue
        span = abs(x2 - x1)
        if span <= 1.0e-8:
            continue
        u = (float(x) - x1) / (x2 - x1)
        u = max(0.0, min(1.0, u))
        a = y1 + r1
        b = y2 + r2
        baseline = a + (b - a) * u
        # This is only a penetration floor.  Native spring tension is allowed
        # to hold the belt higher.  The direct XML spring lengths used below
        # provide that tension; do not normalize them to the current loop.
        sag = min(0.14, max(0.0, 0.045 * span))
        return baseline - sag * (4.0 * u * (1.0 - u))
    return None


def _side_outer_boundary_x(circles, names, y, front=True):
    """Outside X boundary of the front/back end-wheel set at one height.

    A simple radial exclusion is insufficient for nested belts: a spring chain
    can remain outside both circle interiors while still cutting through the
    space that the end wrap must occupy.  The side run must stay on the vehicle
    exterior side of every owned end wheel.  This is the X-axis analogue of the
    native upper-circle projection used for return rollers.
    """
    hits = []
    yy = float(y)
    for name in names:
        circle = circles.get(name)
        if circle is None:
            continue
        cx, cy, r = circle
        dy = yy - cy
        if abs(dy) > r:
            continue
        dx = math.sqrt(max(0.0, r * r - dy * dy))
        hits.append(cx + dx if front else cx - dx)
    if not hits:
        return None
    return max(hits) if front else min(hits)


def _snap_anchors(curve):
    st = curve.wot_physical_track
    out = {}
    for item in st.snap_wheels:
        out[str(item.key)] = (
            float(item.base_x) + float(item.shift_x),
            float(item.base_y) + float(item.shift_y),
        )
    return out


def _initial_envelope(curve):
    chassis = _data().find_chassis(curve)
    st = curve.wot_physical_track
    circles = [_helper_circle(o) for o in physical_collision_helpers_for(
        chassis, st.pair_index, st.side, st.physical_index, role='WHEEL')]
    samples = []
    for cx, cy, r in circles:
        for i in range(32):
            a = 2.0 * math.pi * i / 32.0
            samples.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    if len(samples) >= 3:
        hull = _convex_hull(samples)
        return _resample_cyclic(hull, st.segments_count)

    # Last-resort source curve fallback.
    pts = []
    for spline in curve.data.splines:
        for p in spline.points:
            pts.append((-float(p.co.y), float(p.co.z)))
    if len(pts) >= 2:
        return _resample_cyclic(pts, st.segments_count)
    return [(0.0, 0.0)] * max(2, int(st.segments_count))



def _envelope_hull(curve):
    chassis = _data().find_chassis(curve)
    st = curve.wot_physical_track
    samples = []
    for obj in physical_collision_helpers_for(chassis, st.pair_index, st.side, st.physical_index, role='WHEEL'):
        cx, cy, r = _helper_circle(obj)
        for i in range(48):
            a = 2.0 * math.pi * i / 48.0
            samples.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return _convex_hull(samples) if len(samples) >= 3 else []


def _polyline_metrics(points):
    if len(points) < 2:
        return [], [0.0], 0.0
    lengths, cumulative = [], [0.0]
    total = 0.0
    for i in range(len(points)):
        a, b = points[i], points[(i + 1) % len(points)]
        d = math.hypot(b[0] - a[0], b[1] - a[1])
        lengths.append(d)
        total += d
        cumulative.append(total)
    return lengths, cumulative, total


def _nearest_poly_s(points, lengths, cumulative, target):
    best_d2, best_s = None, 0.0
    tx, ty = float(target[0]), float(target[1])
    for i in range(len(points)):
        ax, ay = points[i]
        bx, by = points[(i + 1) % len(points)]
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        t = 0.0 if l2 <= _EPS else max(0.0, min(1.0, ((tx - ax) * dx + (ty - ay) * dy) / l2))
        px, py = ax + dx * t, ay + dy * t
        d2 = (tx - px) ** 2 + (ty - py) ** 2
        if best_d2 is None or d2 < best_d2:
            best_d2 = d2
            best_s = cumulative[i] + lengths[i] * t
    return best_s


def _sample_poly_s(points, lengths, cumulative, total, s):
    if not points:
        return (0.0, 0.0)
    if total <= _EPS:
        return tuple(points[0])
    s = float(s) % total
    for i, length in enumerate(lengths):
        if s <= cumulative[i + 1] or i == len(lengths) - 1:
            if length <= _EPS:
                return tuple(points[i])
            t = (s - cumulative[i]) / length
            a, b = points[i], points[(i + 1) % len(points)]
            return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
    return tuple(points[-1])


def _sectionwise_initial_envelope(curve):
    """Seed node indices using the native absolute jointIdx section layout.

    This matters when segmentsCount changes: front/top/back keep their authored
    index boundaries and any extra nodes land in the bottom cyclic section,
    matching the in-game behaviour observed with edited item-def XML.
    """
    st = curve.wot_physical_track
    n = max(2, int(st.segments_count))
    if _joint_layout_error(st, n):
        return None
    hull = _envelope_hull(curve)
    if len(hull) < 3:
        return None
    lengths, cumulative, total = _polyline_metrics(hull)
    if total <= _EPS:
        return None
    anchors = _snap_anchors(curve)
    joints = _snap_joint_map(st, n)
    order = ('bottomFront', 'topFront', 'topBack', 'bottomBack')
    if not all(k in anchors and k in joints for k in order):
        return None
    s_anchor = {k: _nearest_poly_s(hull, lengths, cumulative, anchors[k]) for k in order}

    def forward_dist(a, b):
        return (b - a) % total
    plus = sum(forward_dist(s_anchor[order[i]], s_anchor[order[(i + 1) % 4]]) for i in range(4))
    minus = sum(forward_dist(s_anchor[order[(i + 1) % 4]], s_anchor[order[i]]) for i in range(4))
    direction = 1.0 if plus <= minus else -1.0

    out = [None] * n
    for i, start_key in enumerate(order):
        end_key = order[(i + 1) % 4]
        start_idx = int(joints[start_key])
        end_idx = int(joints[end_key])
        edges = (end_idx - start_idx) % n
        if edges <= 0:
            return None
        s0, s1 = s_anchor[start_key], s_anchor[end_key]
        arc = forward_dist(s0, s1) if direction > 0.0 else forward_dist(s1, s0)
        for k in range(edges):
            idx = (start_idx + k) % n
            if k == 0:
                out[idx] = [float(anchors[start_key][0]), float(anchors[start_key][1])]
            else:
                u = float(k) / float(edges)
                sample_s = s0 + direction * arc * u
                p = _sample_poly_s(hull, lengths, cumulative, total, sample_s)
                out[idx] = [float(p[0]), float(p[1])]
    if any(p is None for p in out):
        return None
    return out

def _spring_values(st, blend=0.5):
    """Return the four native section spring-length scalars.

    WoT stores one value for backwardMovement and one for forwardMovement.
    At rest the native section records observed in game are exactly the 0.5
    interpolation of those values.  Dynamic preview biases that blend smoothly
    with signed preview speed; XML is never changed by the preview.
    """
    t = max(0.0, min(1.0, float(blend)))
    out = {}
    for key in ('back', 'top', 'front', 'bottom'):
        b = float(getattr(st, 'backward_%s' % key))
        f = float(getattr(st, 'forward_%s' % key))
        if b <= 1.0e-6 and f <= 1.0e-6:
            out[key] = 0.0
        elif b <= 1.0e-6:
            out[key] = f
        elif f <= 1.0e-6:
            out[key] = b
        else:
            out[key] = b + (f - b) * t
    return out


def _movement_blend(st):
    # Use the authored backwardMovement/forwardMovement states over most of the
    # preview range instead of keeping them near the 0.5 neutral blend.  A short
    # acceleration look-ahead makes Brake/Reverse visible immediately (the game
    # shifts slack strongly toward the front while reversing) while remaining
    # smooth through zero speed.
    speed = float(st.preview_speed)
    accel = float(st.preview_acceleration)
    drive = speed + accel * 0.28
    if abs(drive) < 1.0e-5:
        return 0.5
    return 0.5 + 0.5 * math.tanh(drive / 0.55)


def _snap_joint_map(st, count):
    # IMPORTANT: jointIdx is an absolute PhysicalTrack/backend index.  Do not
    # modulo-wrap it when segmentsCount changes. Black Rock's native sections
    # are 0..11 / 12..84 / 85..99 / 100..(count-2); increasing count therefore
    # grows the bottom run while the other section boundaries stay fixed.
    out = {}
    for item in st.snap_wheels:
        key = str(item.key)
        if key in {'topFront', 'topBack', 'bottomBack', 'bottomFront'}:
            out[key] = int(item.joint_idx)
    return out


def _joint_layout_error(st, count):
    count = int(count)
    joints = _snap_joint_map(st, count)
    required = ('bottomFront', 'topFront', 'topBack', 'bottomBack')
    missing = [k for k in required if k not in joints]
    if missing:
        return 'Missing snap jointIdx: ' + ', '.join(missing)
    vals = [joints[k] for k in required]
    if any(v < 0 or v >= count for v in vals):
        return 'segmentsCount=%d is too small for snap jointIdx values %s' % (count, vals)
    if len(set(vals)) != len(vals):
        return 'Duplicate snap jointIdx values: %s' % vals
    # Native section 3 ends at count-2, so leave at least one sample after the
    # highest boundary before loop closure.  The game itself can crash on an
    # invalid low count; Blender reports it instead of wrapping indices.
    if count < max(vals) + 2:
        return 'segmentsCount=%d needs at least %d for this joint layout' % (count, max(vals) + 2)
    return ''


def _align_path_to_snap_indices(curve, points):
    """Rotate/reverse the envelope so XML jointIdx maps to solver node index.

    This is important: native section ranges are bounded by the four snap
    jointIdx values.  A convex-hull resample has the right geometry but an
    arbitrary cyclic start.  Aligning here lets every vehicle use its own XML
    indices instead of Black-Rock-specific ranges.
    """
    n = len(points)
    if n < 2:
        return [list(p) for p in points]
    st = curve.wot_physical_track
    joints = _snap_joint_map(st, n)
    anchors = _snap_anchors(curve)
    usable = [(key, joints[key], anchors[key]) for key in joints if key in anchors and 0 <= int(joints[key]) < n]
    if not usable:
        return [list(p) for p in points]

    src = [tuple(p) for p in points]
    best = None
    # Try both cyclic directions and all rotations. N is normally ~100-200,
    # so this tiny O(2*N*4) authoring-time search is insignificant.
    for reverse in (False, True):
        seq = src if not reverse else [src[0]] + list(reversed(src[1:]))
        for shift in range(n):
            err = 0.0
            for _key, idx, anchor in usable:
                p = seq[(idx + shift) % n]
                dx = p[0] - anchor[0]
                dy = p[1] - anchor[1]
                err += dx * dx + dy * dy
            if best is None or err < best[0]:
                best = (err, reverse, shift)

    reverse, shift = best[1], best[2]
    seq = src if not reverse else [src[0]] + list(reversed(src[1:]))
    aligned = [list(seq[(i + shift) % n]) for i in range(n)]
    for key, idx, anchor in usable:
        aligned[idx][0] = float(anchor[0])
        aligned[idx][1] = float(anchor[1])
    return aligned


def _cyclic_interval(index, start, end, count):
    """True for an edge index in [start,end) on a cyclic index domain."""
    index %= count; start %= count; end %= count
    if start == end:
        return False
    if start < end:
        return start <= index < end
    return index >= start or index < end


def _section_name_for_index(st, index, count):
    joints = _snap_joint_map(st, count)
    required = ('bottomFront', 'topFront', 'topBack', 'bottomBack')
    if not all(key in joints for key in required):
        return None
    bf, tf, tb, bb = (joints[k] for k in required)
    if _cyclic_interval(index, bf, tf, count):
        return 'front'
    if _cyclic_interval(index, tf, tb, count):
        return 'top'
    if _cyclic_interval(index, tb, bb, count):
        return 'back'
    return 'bottom'



def _section_regions(st, count):
    count = max(0, int(count))
    if count <= 0:
        return []
    joints = _snap_joint_map(st, count)
    required = ('bottomFront', 'topFront', 'topBack', 'bottomBack')
    if not all(key in joints for key in required):
        return [None] * count
    bf, tf, tb, bb = (int(joints[k]) for k in required)
    if any(v < 0 or v >= count for v in (bf, tf, tb, bb)):
        return [None] * count
    regions = []
    for i in range(count):
        if _cyclic_interval(i, bf, tf, count):
            regions.append('front')
        elif _cyclic_interval(i, tf, tb, count):
            regions.append('top')
        elif _cyclic_interval(i, tb, bb, count):
            regions.append('back')
        else:
            regions.append('bottom')
    return regions


def _raw_rest_lengths(curve, positions):
    """Build native section rest values from the tank's four snap jointIdx.

    Native ranges observed in WoT follow:
      bottomFront -> topFront : front
      topFront    -> topBack  : top
      topBack     -> bottomBack: back
      bottomBack  -> bottomFront (wrap): bottom
    No vehicle-specific indices are hardcoded.
    """
    st = curve.wot_physical_track
    n = len(positions)
    if n < 2:
        return []
    fallback = _cyclic_length(positions) / n if n else max(1.0e-6, float(st.main_segment_length))
    vals = _spring_values(st, _movement_blend(st))
    regions = _section_regions(st, n)
    if not regions or regions[0] is None:
        return [fallback] * n

    out = []
    for i in range(n):
        region = regions[i]
        rest = float(vals.get(region, 0.0) or 0.0) if region else fallback
        out.append(rest if rest > 1.0e-6 else fallback)
    return out


def _rest_lengths(curve, positions, scale=1.0):
    """Native per-edge spring rest lengths from XML.

    ``springsLength`` is not merely a set of relative weights.  The recovered
    SagSection runtime records contain these values directly.  FIX7/FIX8
    normalized their sum to the current geometric loop length, which removed
    the native preload and made a stationary track visibly too slack.

    Keep the authored front/top/back/bottom values as the actual edge rest
    lengths.  If segmentsCount is increased, the extra bottom edges therefore
    add compressed spring capacity while the hard wheel/guide constraints keep
    the geometric loop closed -- matching the in-game behaviour where extra
    visual segments squeeze into the lower run instead of making a longer rope.
    """
    n = len(positions)
    if n <= 0:
        return []
    raw = _raw_rest_lengths(curve, positions)
    if len(raw) == n and all(math.isfinite(float(v)) and float(v) > 1.0e-8 for v in raw):
        factor = max(1.0e-6, float(scale))
        return [float(v) * factor for v in raw]

    # Generic fallback for malformed/legacy data only.
    length = _cyclic_length(positions)
    if length <= 1.0e-8:
        length = max(1.0e-6, float(curve.wot_physical_track.main_segment_length)) * n
    pitch = length / float(n)
    return [float(pitch)] * n


@dataclass
class _RuntimeState:
    curve_name: str
    positions: list = field(default_factory=list)
    velocities: list = field(default_factory=list)
    rest_lengths: list = field(default_factory=list)
    initialized: bool = False
    settle_steps: int = 0
    last_signature: tuple = field(default_factory=tuple)
    anchor_indices: dict = field(default_factory=dict)
    rest_scale: float = 1.0

    def curve(self):
        return bpy.data.objects.get(self.curve_name)


def _state_for(curve):
    state = _RUNTIME.get(curve.name)
    if state is None:
        state = _RuntimeState(curve.name)
        _RUNTIME[curve.name] = state
    return state


def _wheel_signature(curve):
    chassis = _data().find_chassis(curve)
    st = curve.wot_physical_track
    vals = [int(st.segments_count), round(float(st.segments_plane_offset), 7)]
    for obj in physical_collision_helpers_for(chassis, st.pair_index, st.side, st.physical_index, role='WHEEL'):
        vals.extend((obj.name, round(float(obj.location.y), 6), round(float(obj.location.z), 6),
                     round(float(obj.scale.y), 6), round(float(obj.scale.z), 6)))
    return tuple(vals)


def _initialize_state(curve, state):
    st = curve.wot_physical_track
    error = _joint_layout_error(st, int(st.segments_count))
    curve['wot_physical_config_error'] = str(error or '')
    positions = _sectionwise_initial_envelope(curve) if not error else None
    if positions is None:
        positions = _initial_envelope(curve)
        positions = _align_path_to_snap_indices(curve, positions)
    state.positions = [[float(x), float(y)] for x, y in positions]
    state.velocities = [[0.0, 0.0] for _ in positions]

    # Use the XML SagSection spring lengths directly.  Their sum is normally
    # shorter than the geometric loop, intentionally preloading/tensioning the
    # belt at rest.  Do not normalize that preload away.
    state.rest_scale = 1.0
    state.rest_lengths = _rest_lengths(curve, positions, 1.0)

    state.anchor_indices = {}
    st = curve.wot_physical_track
    joints = _snap_joint_map(st, len(state.positions))
    anchors = _snap_anchors(curve)
    for key, anchor in anchors.items():
        if not state.positions:
            continue
        idx = joints.get(key)
        if idx is None:
            idx = min(range(len(state.positions)), key=lambda i: (state.positions[i][0] - anchor[0]) ** 2 + (state.positions[i][1] - anchor[1]) ** 2)
        idx = int(idx)
        if idx < 0 or idx >= len(state.positions):
            continue
        state.anchor_indices[key] = idx
        # Authored basePos+shiftVec seeds the native boundary node. It is NOT a
        # permanent pin; runtime snap constraints may move it afterward.
        state.positions[idx][0] = float(anchor[0])
        state.positions[idx][1] = float(anchor[1])
    state.initialized = True
    state.settle_steps = 300
    state.last_signature = _wheel_signature(curve)


def _forces(curve, positions, velocities, rest):
    st = curve.wot_physical_track
    n = len(positions)
    fx = [-NATIVE_VELOCITY_DAMP * velocities[i][0] for i in range(n)]
    regions = _section_regions(st, n)
    fy = []
    for i in range(n):
        # Native SagSection f78 is 1.0 for front/top/back and 0.5 for the
        # bottom run in the recovered solver.  It scales the gravity input
        # before force->acceleration conversion.
        region = regions[i] if i < len(regions) else None
        gravity_weight = 0.5 if region == 'bottom' else 1.0
        fy.append(NATIVE_MASS * NATIVE_GRAVITY * gravity_weight
                  - NATIVE_VELOCITY_DAMP * velocities[i][1])

    # Chassis-frame inertial preview. This is deliberately preview-only and is
    # not exported to XML.
    inertial_x = -float(st.preview_acceleration)
    for i in range(n):
        fx[i] += NATIVE_MASS * inertial_x

    for i in range(n):
        j = (i + 1) % n
        dx = positions[j][0] - positions[i][0]
        dy = positions[j][1] - positions[i][1]
        dist = math.hypot(dx, dy)
        if dist <= 1.0e-9:
            continue
        inv = 1.0 / dist
        ux, uy = dx * inv, dy * inv
        stretch = dist - rest[i]
        sx = ux * (stretch * NATIVE_SPRING_K)
        sy = uy * (stretch * NATIVE_SPRING_K)
        # Native force kernel contains neighbor relative-velocity damping.
        sx += (velocities[j][0] - velocities[i][0]) * NATIVE_NEIGHBOR_DAMP
        sy += (velocities[j][1] - velocities[i][1]) * NATIVE_NEIGHBOR_DAMP
        fx[i] += sx; fy[i] += sy
        fx[j] -= sx; fy[j] -= sy

    return [[fx[i] * NATIVE_INV_MASS, fy[i] * NATIVE_INV_MASS] for i in range(n)]


def _add_state(base, deriv, scale):
    return [[base[i][0] + deriv[i][0] * scale, base[i][1] + deriv[i][1] * scale] for i in range(len(base))]


def _rk4_step(curve, state, dt):
    p, v, rest = state.positions, state.velocities, state.rest_lengths
    if len(p) < 2:
        return
    k1p = [[vv[0], vv[1]] for vv in v]
    k1v = _forces(curve, p, v, rest)

    p2 = _add_state(p, k1p, 0.5 * dt)
    v2 = _add_state(v, k1v, 0.5 * dt)
    k2p = [[vv[0], vv[1]] for vv in v2]
    k2v = _forces(curve, p2, v2, rest)

    p3 = _add_state(p, k2p, 0.5 * dt)
    v3 = _add_state(v, k2v, 0.5 * dt)
    k3p = [[vv[0], vv[1]] for vv in v3]
    k3v = _forces(curve, p3, v3, rest)

    p4 = _add_state(p, k3p, dt)
    v4 = _add_state(v, k3v, dt)
    k4p = [[vv[0], vv[1]] for vv in v4]
    k4v = _forces(curve, p4, v4, rest)

    w = dt / 6.0
    for i in range(len(p)):
        p[i][0] += w * (k1p[i][0] + 2.0 * k2p[i][0] + 2.0 * k3p[i][0] + k4p[i][0])
        p[i][1] += w * (k1p[i][1] + 2.0 * k2p[i][1] + 2.0 * k3p[i][1] + k4p[i][1])
        v[i][0] += w * (k1v[i][0] + 2.0 * k2v[i][0] + 2.0 * k3v[i][0] + k4v[i][0])
        v[i][1] += w * (k1v[i][1] + 2.0 * k2v[i][1] + 2.0 * k3v[i][1] + k4v[i][1])

    _project_wheel_constraints(curve, state)


def _project_wheel_constraints(curve, state):
    """Apply section-aware wheel/support constraints.

    The previous implementation treated every visible wheel as an exclusion
    circle for every track node.  That produces the saw-tooth upper run and, on
    multi-row/inside-track vehicles, forces one belt around wheels belonging to
    another contact role.  WoT keeps bottomWheels, return rollers and the four
    snap sections distinct, so project each section only against the geometry
    that can physically support it.
    """
    st = curve.wot_physical_track
    n = len(state.positions)
    if n <= 0:
        return
    circles = _circle_map(curve)
    roles = _wheel_role_sets(curve)
    snap_items = {str(item.key): item for item in st.snap_wheels}

    # First keep the four authored control nodes at basePos+shiftVec.  A huge
    # shiftVec therefore makes a long pointed extension without changing wheel
    # radius, matching the in-game stress test.
    for item in st.snap_wheels:
        idx = int(item.joint_idx)
        if 0 <= idx < n:
            state.positions[idx][0] = float(item.base_x) + float(item.shift_x)
            state.positions[idx][1] = float(item.base_y) + float(item.shift_y)
            state.velocities[idx][0] = 0.0
            state.velocities[idx][1] = 0.0

    front_names = set()
    back_names = set()
    for key in ('bottomFront', 'topFront'):
        item = snap_items.get(key)
        if item is not None and str(item.wheel_name):
            front_names.add(str(item.wheel_name))
    for key in ('bottomBack', 'topBack'):
        item = snap_items.get(key)
        if item is not None and str(item.wheel_name):
            back_names.add(str(item.wheel_name))

    # Every wheel helper belongs to this exact PhysicalTrack after the FIX8
    # ownership split.  Any owned wheel is a hard obstacle for the upper run;
    # only support/top-snap wheels participate in the sag guide itself.
    top_circle_names = set(circles.keys())

    for idx, point in enumerate(state.positions):
        region = _section_name_for_index(st, idx, n)
        vx, vy = state.velocities[idx]

        if region == 'top':
            # A31420-style upper projection: return rollers support the upper
            # run from below.  Preserve x and lift only points that penetrate a
            # support circle.  End snap wheels are included so the top section
            # naturally climbs over the idler/sprocket before entering the sag.
            for name in top_circle_names:
                circle = circles.get(name)
                if circle is None:
                    continue
                cx, cy, r = circle
                dx = point[0] - cx
                if abs(dx) >= r:
                    continue
                upper = cy + math.sqrt(max(0.0, r * r - dx * dx))
                if point[1] < upper:
                    point[1] = upper
                    if vy < 0.0:
                        vy = 0.0

            # Bound free-cable sag between return rollers.  This is a support
            # envelope, not a pin: the RK spring solution may remain above it.
            guide = _top_guide_y(curve, point[0], circles, roles)
            if guide is not None and point[1] < guide:
                point[1] = guide
                if vy < 0.0:
                    vy = 0.0

        elif region == 'bottom':
            # The lower run follows the lower external tangents of the explicit
            # bottomWheels chain.  Holding it to this guide prevents the entire
            # rope from hanging below the suspension and makes added segment
            # nodes compress along the lower run instead of lengthening the loop.
            guide = _bottom_guide_y(curve, point[0], circles, roles)
            if guide is not None:
                point[1] = guide
                vy = 0.0
            else:
                # Fallback lower-circle projection near isolated bottom wheels.
                for name in roles['road']:
                    circle = circles.get(name)
                    if circle is None:
                        continue
                    cx, cy, r = circle
                    dx = point[0] - cx
                    if abs(dx) >= r:
                        continue
                    lower = cy - math.sqrt(max(0.0, r * r - dx * dx))
                    if point[1] > lower:
                        point[1] = lower
                        if vy > 0.0:
                            vy = 0.0

        elif region in {'front', 'back'}:
            # End wraps only see their own XML snap-wheel pair.  Besides radial
            # circle exclusion, keep the chain on the *outer* side of that pair
            # at the current height.  This prevents an Ares inner belt from
            # cutting between/through its end wheels while still ignoring the
            # neighbouring PhysicalTrack's wheels.
            names = front_names if region == 'front' else back_names
            front_side = (region == 'front')
            boundary = _side_outer_boundary_x(circles, names, point[1], front=front_side)
            if boundary is not None:
                if front_side and point[0] < boundary:
                    point[0] = boundary
                    if vx < 0.0:
                        vx = 0.0
                elif (not front_side) and point[0] > boundary:
                    point[0] = boundary
                    if vx > 0.0:
                        vx = 0.0
            for name in names:
                circle = circles.get(name)
                if circle is None:
                    continue
                cx, cy, r = circle
                dx, dy = point[0] - cx, point[1] - cy
                d2 = dx * dx + dy * dy
                if d2 >= r * r:
                    continue
                if d2 <= 1.0e-14:
                    dx, dy, d2 = 0.0, 1.0, 1.0
                d = math.sqrt(d2)
                nx, ny = dx / d, dy / d
                point[0] = cx + nx * r
                point[1] = cy + ny * r
                vn = vx * nx + vy * ny
                if vn < 0.0:
                    vx -= vn * nx
                    vy -= vn * ny

        state.velocities[idx][0] = vx
        state.velocities[idx][1] = vy

    # Re-apply authored control nodes after support projection.
    for item in st.snap_wheels:
        idx = int(item.joint_idx)
        if 0 <= idx < n:
            state.positions[idx][0] = float(item.base_x) + float(item.shift_x)
            state.positions[idx][1] = float(item.base_y) + float(item.shift_y)
            state.velocities[idx][0] = 0.0
            state.velocities[idx][1] = 0.0


def _ensure_solver_curve(curve):
    solver = physical_solver_curve(curve)
    if solver is not None:
        return solver
    chassis = _data().find_chassis(curve)
    collection = curve.users_collection[0] if curve.users_collection else bpy.context.collection
    st = curve.wot_physical_track
    name = 'WoT_PhysicalSolved_P%d_%s_%d' % (int(st.pair_index), st.side, int(st.physical_index))
    data = bpy.data.curves.new(name, 'CURVE')
    data.dimensions = '3D'
    data.resolution_u = 1
    solver = bpy.data.objects.new(name, data)
    collection.objects.link(solver)
    solver.parent = chassis
    solver.matrix_parent_inverse = Matrix.Identity(4)
    solver.hide_render = True
    solver.show_in_front = True
    solver['wot_physical_solver_curve'] = True
    _stamp_source(solver, curve)
    solver['wot_physical_pair_idx'] = int(st.pair_index)
    solver['wot_physical_side'] = str(st.side)
    solver['wot_physical_index'] = int(st.physical_index)
    if chassis is not None:
        _stamp_owner(solver, chassis)
    curve['wot_physical_solver_curve_name'] = solver.name
    try:
        solver.color = (1.0, 0.22, 0.02, 1.0)
        data.bevel_depth = 0.005
        data.bevel_resolution = 0
        data.materials.append(_helper_material('WoT Physical Solved', (1.0, 0.20, 0.02, 1.0)))
    except Exception:
        pass
    return solver


def _write_runtime_curve(curve):
    state = _RUNTIME.get(curve.name)
    if state is None or not state.initialized:
        return
    solver = _ensure_solver_curve(curve)
    while solver.data.splines:
        solver.data.splines.remove(solver.data.splines[0])
    spline = solver.data.splines.new('POLY')
    spline.points.add(len(state.positions) - 1)
    plane = float(curve.wot_physical_track.segments_plane_offset)
    flat = []
    for x, y in state.positions:
        by, bz = _phys_to_blender_planar(curve, float(x), float(y))
        flat.extend((plane, float(by), float(bz), 1.0))
    spline.points.foreach_set('co', flat)
    spline.use_cyclic_u = True
    target = sum(state.rest_lengths) if state.rest_lengths else 0.0
    actual = _cyclic_length(state.positions)
    curve['wot_physical_target_length'] = float(target)
    curve['wot_physical_solver_length'] = float(actual)
    curve['wot_physical_solver_delta'] = float(actual - target)
    chassis = _data().find_chassis(curve)
    if chassis is not None:
        for obj in physical_objects_for(chassis, curve.wot_physical_track.pair_index,
                                        curve.wot_physical_track.side,
                                        curve.wot_physical_track.physical_index):
            for mod in obj.modifiers:
                if mod.type == 'CURVE' and mod.name.startswith('WoT Physical Path'):
                    mod.object = solver
        _update_preview_arrays(curve)


def request_solver_update(owner, reset=False):
    curve = owner
    if curve is None:
        return
    if not curve.get('wot_physical_track_curve', False):
        source = bpy.data.objects.get(str(curve.get('wot_physical_source_curve', '') or ''))
        curve = source
    if curve is None or not curve.get('wot_physical_track_curve', False):
        return
    curve['wot_physical_solver_dirty'] = True
    if not _solver_enabled(curve):
        return
    state = _state_for(curve)
    if reset:
        try:
            _reconcile_wheel_helpers(curve)
        except Exception as exc:
            print('[WoT Physical] wheel helper reconcile:', exc)
        state.initialized = False
    state.settle_steps = max(state.settle_steps, 90)
    _ensure_runtime_timer()


def rebuild_physical_solver_for_curve(curve, settle=True, force=False):
    if curve is None or not curve.get('wot_physical_track_curve', False):
        return None
    if not force and not _solver_enabled(curve):
        curve['wot_physical_solver_dirty'] = True
        return physical_solver_curve(curve)
    state = _state_for(curve)
    _initialize_state(curve, state)
    if str(curve.get('wot_physical_config_error', '') or ''):
        _write_runtime_curve(curve)
        curve['wot_physical_solver_dirty'] = False
        return physical_solver_curve(curve)
    steps = 240 if settle else 1
    for _ in range(steps):
        _rk4_step(curve, state, NATIVE_DT)
    _write_runtime_curve(curve)
    curve['wot_physical_solver_dirty'] = False
    return physical_solver_curve(curve)


def _runtime_tick_curve(curve):
    if not _solver_enabled(curve):
        return False
    state = _state_for(curve)
    st = curve.wot_physical_track
    signature = _wheel_signature(curve)
    if not state.initialized or len(state.positions) != int(st.segments_count):
        _initialize_state(curve, state)
    if str(curve.get('wot_physical_config_error', '') or ''):
        _write_runtime_curve(curve)
        curve['wot_physical_solver_dirty'] = False
        return False
    if signature != state.last_signature:
        # Keep chain momentum while dragging a wheel, but update obstacles and
        # resettle. Structural count changes already reinitialize above.
        state.last_signature = signature
        state.settle_steps = max(state.settle_steps, 120)

    state.rest_lengths = _rest_lengths(curve, state.positions, 1.0)
    active = bool(st.preview_playing) or state.settle_steps > 0 or bool(curve.get('wot_physical_solver_dirty', False))
    if not active:
        return False

    steps = max(1, int(round(8 * float(st.preview_time_scale))))
    for _ in range(steps):
        _rk4_step(curve, state, NATIVE_DT)
    if st.preview_playing:
        global _PROP_GUARD
        try:
            _PROP_GUARD = True
            st.preview_speed = float(st.preview_speed) + float(st.preview_acceleration) * NATIVE_DT * steps
        finally:
            _PROP_GUARD = False
    elif state.settle_steps > 0:
        state.settle_steps = max(0, state.settle_steps - steps)
    curve['wot_physical_solver_dirty'] = False
    _write_runtime_curve(curve)
    return bool(st.preview_playing) or state.settle_steps > 0


def _runtime_timer():
    global _RUNTIME_TIMER_RUNNING
    if _RUNTIME_GUARD:
        return _RUNTIME_IDLE_DT
    any_active = False
    dead = []
    for name, state in list(_RUNTIME.items()):
        curve = bpy.data.objects.get(name)
        if curve is None:
            dead.append(name)
            continue
        try:
            if _runtime_tick_curve(curve):
                any_active = True
        except Exception as exc:
            print('[WoT Physical] solver tick %s: %s' % (name, exc))
    for name in dead:
        _RUNTIME.pop(name, None)
    if any_active:
        return _RUNTIME_IDLE_DT
    # No selected/playing PhysicalTrack: stop polling completely.
    _RUNTIME_TIMER_RUNNING = False
    return None


def _ensure_runtime_timer():
    global _RUNTIME_TIMER_RUNNING
    if _RUNTIME_TIMER_RUNNING:
        return
    _RUNTIME_TIMER_RUNNING = True
    try:
        bpy.app.timers.register(_runtime_timer, first_interval=0.02)
    except Exception:
        _RUNTIME_TIMER_RUNNING = False


def _sync_helper_transform(obj):
    global _RUNTIME_GUARD, _PROP_GUARD
    if obj is None or not obj.get('wot_physical_collision_helper', False):
        return
    source = _source_curve_from_obj(obj)
    if source is None:
        return
    st = source.wot_physical_track
    if _RUNTIME_GUARD:
        return
    try:
        _RUNTIME_GUARD = True
        # Plane coordinate is XML-owned, never scene-owned.
        obj.location.x = float(st.segments_plane_offset)
        width = float(obj.get('wot_physical_base_width', obj.scale.x))
        obj.scale.x = width
        radius = max(1.0e-6, 0.5 * (abs(float(obj.scale.y)) + abs(float(obj.scale.z))))
        obj.scale.y = radius
        obj.scale.z = radius
        obj.rotation_euler = (0.0, 0.0, 0.0)

        last_y = float(obj.get('wot_physical_last_y', obj.location.y))
        last_z = float(obj.get('wot_physical_last_z', obj.location.z))
        last_r = float(obj.get('wot_physical_last_radius', radius))
        changed = (abs(float(obj.location.y) - last_y) > 1.0e-7 or
                   abs(float(obj.location.z) - last_z) > 1.0e-7 or
                   abs(float(radius) - last_r) > 1.0e-7)
        if not changed:
            return

        name = str(obj.get('wot_physical_wheel_name', '') or '')
        snap = next((s for s in st.snap_wheels if str(s.wheel_name) == name), None)
        try:
            _PROP_GUARD = True
            if snap is not None:
                # Moving a helper edits basePos through the calibrated vehicle
                # frame. Scaling a wheel edits radius only; shiftVec is an
                # independent authored control vector and must never be rewritten.
                px, py = _blender_to_phys_planar(source, float(obj.location.y), float(obj.location.z))
                snap.base_x = float(px)
                snap.base_y = float(py)
            override = next((r for r in st.radius_overrides if str(r.name) == name), None)
            base_radius = float(obj.get('wot_physical_initial_radius', radius))
            had_override = bool(obj.get('wot_physical_had_radius_override', False))
            if override is not None:
                override.radius = radius
            elif had_override or abs(radius - base_radius) > 1.0e-6:
                override = st.radius_overrides.add()
                override.name = name
                override.radius = radius
                override.imported = False
        finally:
            _PROP_GUARD = False
        obj['wot_physical_last_y'] = float(obj.location.y)
        obj['wot_physical_last_z'] = float(obj.location.z)
        obj['wot_physical_last_radius'] = float(radius)
        _mark_xml_dirty(source)
        request_solver_update(source, reset=False)
    finally:
        _RUNTIME_GUARD = False


@persistent
def physical_depsgraph_update_post(scene, depsgraph):
    # PhysicalTrack is explicitly opt-in.  When no PhysicalTrack is selected,
    # do not even walk depsgraph updates; this handler should be effectively free.
    if _RUNTIME_GUARD or not str(_ACTIVE_PHYSICAL_UID or ''):
        return
    for update in getattr(depsgraph, 'updates', ()):
        obj = getattr(update, 'id', None)
        if isinstance(obj, bpy.types.Object) and obj.get('wot_physical_collision_helper', False):
            try:
                _sync_helper_transform(obj)
            except Exception as exc:
                print('[WoT Physical] helper sync:', exc)


def register_runtime():
    if physical_depsgraph_update_post not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(physical_depsgraph_update_post)
    # Demand-driven: do not start a PhysicalTrack timer on addon register.


def unregister_runtime():
    global _RUNTIME_TIMER_RUNNING
    if physical_depsgraph_update_post in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(physical_depsgraph_update_post)
    _RUNTIME.clear()
    _RUNTIME_TIMER_RUNNING = False


# ---------------------------------------------------------------------------
# Segment preview objects
# ---------------------------------------------------------------------------

def _resolve_resource(finder, internal_path, import_context):
    internal_path = str(internal_path or '').replace('\\', '/').strip()
    if not internal_path:
        return None
    found = finder.find(target_file=internal_path, base_dir='', internal_path=internal_path,
                        context_pkg=(import_context or {}).get('last_pkg'))
    if found and getattr(finder, 'last_found_pkg', None):
        import_context['last_pkg'] = finder.last_found_pkg
    return found


def _find_existing_segment_source(chassis, resource):
    resource = str(resource or '').replace('\\', '/').strip()
    if not resource:
        return []
    return [o for o in _data().iter_segment_objects(chassis)
            if str(o.get('wot_segment_model_resource', '') or '').replace('\\', '/') == resource]


def _load_segment_source(collection, chassis, resource, finder, import_context, cache):
    key = str(resource or '').replace('\\', '/')
    if not key:
        return []
    existing = _find_existing_segment_source(chassis, key)
    if existing:
        # One representation instance is sufficient as a linked-data template.
        return [existing[0]]
    if key in cache:
        return cache[key]
    found = _resolve_resource(finder, key, import_context)
    if not found:
        return []
    before = set(collection.objects)
    result = load_bw_primitive_textured(collection, Path(found), import_empty=False,
                                        finder=finder, context=import_context, isolate_materials=True)
    if 'CANCELLED' in result:
        return []
    created = [o for o in collection.objects if o not in before]
    meshes = [o for o in created if o.type == 'MESH']
    for obj in created:
        if obj.type != 'MESH':
            try:
                bpy.data.objects.remove(obj, do_unlink=True)
            except Exception:
                pass
    for obj in meshes:
        obj['wot_physical_track_template'] = True
        _stamp_owner(obj, chassis)
        obj.hide_render = True
        _set_hidden(obj, True)
    cache[key] = meshes
    return meshes


def _duplicate_preview(collection, src):
    dup = src.copy()
    # Physical preview segments need independent geometry because WoT scales
    # segment length along the travel axis to close the loop.  Never mutate the
    # imported/template mesh or the Visual/.track representations.
    dup.data = src.data.copy() if getattr(src, 'data', None) is not None else src.data
    for key in list(dup.keys()):
        if str(key).startswith(('wot_track_', 'wot_segment', 'wot_physical_', 'wot_export_resource')):
            try:
                del dup[key]
            except Exception:
                pass
    for mod in list(dup.modifiers):
        dup.modifiers.remove(mod)
    collection.objects.link(dup)
    return dup


def _physical_preview_invert(curve):
    """Match Physical segment orientation to the already-imported .track pair.

    The .track importer derives this bit from that vehicle's spline point order.
    Reusing the metadata fixes vehicles whose segment teeth were flipped because
    Physical preview objects inherited arbitrary model-object rotations.
    """
    if curve is None:
        return False
    chassis = _data().find_chassis(curve)
    if chassis is not None:
        try:
            track_curve = _data().curve_for_track(
                chassis, int(curve.wot_physical_track.pair_index), str(curve.wot_physical_track.side)
            )
            if track_curve is not None:
                return bool(track_curve.get('wot_track_to_invert', False))
        except Exception:
            pass

    # Fallback: use current solved-path order with the same test used by the
    # .track importer.  This is only used when there is no matching .track.
    solver = physical_solver_curve(curve)
    try:
        if solver is not None and solver.data.splines and len(solver.data.splines[0].points) >= 2:
            p0 = solver.data.splines[0].points[0].co
            p1 = solver.data.splines[0].points[1].co
            dy = float(p0.y - p1.y)
            dz = float(p0.z - p1.z)
            return dy < 0.0 or dz < 0.0
    except Exception:
        pass
    return False


def _apply_physical_segment_orientation(obj, curve):
    inv = _physical_preview_invert(curve)
    obj.rotation_euler = (0.0, math.pi if inv else 0.0, math.pi)
    obj['wot_physical_preview_invert'] = bool(inv)
    return inv


def _build_segment_preview(collection, chassis, curve, slot, resource, finder, import_context, cache):
    sources = _load_segment_source(collection, chassis, resource, finder, import_context, cache)
    if not sources:
        return []
    st = curve.wot_physical_track
    has_sec = bool(str(st.sec_segment_model or '').strip())
    main_len = max(1.0e-6, float(st.main_segment_length))
    sec_len = max(1.0e-6, float(st.sec_segment_length))
    cycle = main_len + sec_len if has_sec else main_len
    phase = main_len if has_sec and int(slot) == 2 else 0.0
    count = (int(st.segments_count) // 2 if int(slot) == 2 else (int(st.segments_count) + 1) // 2) if has_sec else int(st.segments_count)
    out = []
    for src in sources:
        obj = _duplicate_preview(collection, src)
        obj.parent = chassis
        obj.matrix_parent_inverse = Matrix.Identity(4)
        obj.location = (0.0, float(phase), 0.0)
        _apply_physical_segment_orientation(obj, curve)
        obj.lock_rotation = (True, True, True)
        obj['wot_physical_track_preview'] = True
        obj['wot_physical_pair_idx'] = int(st.pair_index)
        obj['wot_physical_side'] = str(st.side)
        obj['wot_physical_index'] = int(st.physical_index)
        obj['wot_physical_segment_slot'] = int(slot)
        _stamp_source(obj, curve)
        _stamp_owner(obj, chassis)
        obj['wot_physical_segment_model_resource'] = str(resource)
        obj['wot_physical_mesh_fit_scale'] = 1.0
        obj.name = 'PT_Seg_P%d_%s_I%d_S%d_%s' % (int(st.pair_index), st.side, int(st.physical_index), int(slot), src.name)
        arr = obj.modifiers.new('WoT Physical Segments', 'ARRAY')
        arr.fit_type = 'FIXED_COUNT'; arr.count = max(1, count)
        arr.use_relative_offset = False; arr.use_constant_offset = True
        arr.constant_offset_displace = (0.0, float(cycle if has_sec else main_len), 0.0)
        cur = obj.modifiers.new('WoT Physical Path', 'CURVE')
        cur.object = physical_solver_curve(curve)
        cur.deform_axis = 'NEG_Y'
        _set_hidden(obj, True)
        out.append(obj)
    return out



def _preview_loop_length(curve):
    state = _RUNTIME.get(curve.name)
    if state is not None and state.initialized and len(state.positions) >= 2:
        return _cyclic_length(state.positions)
    try:
        pts = _sectionwise_initial_envelope(curve)
        if pts and len(pts) >= 2:
            return _cyclic_length(pts)
    except Exception:
        pass
    try:
        pts = _initial_envelope(curve)
        if pts and len(pts) >= 2:
            return _cyclic_length(pts)
    except Exception:
        pass
    return 0.0


def _preview_fit_scale(curve):
    st = curve.wot_physical_track
    count = max(1, int(st.segments_count))
    main_len = max(1.0e-6, float(st.main_segment_length))
    has_sec = bool(str(st.sec_segment_model or '').strip())
    if has_sec:
        sec_len = max(1.0e-6, float(st.sec_segment_length))
        n_main = (count + 1) // 2
        n_sec = count // 2
        nominal = n_main * main_len + n_sec * sec_len
    else:
        nominal = count * main_len
    actual = _preview_loop_length(curve)
    if nominal <= 1.0e-8 or actual <= 1.0e-8:
        return 1.0
    return max(0.01, min(100.0, actual / nominal))


def _scale_preview_mesh_y(obj, new_scale):
    old_scale = float(obj.get('wot_physical_mesh_fit_scale', 1.0) or 1.0)
    new_scale = max(1.0e-6, float(new_scale))
    ratio = new_scale / max(1.0e-8, old_scale)
    if abs(ratio - 1.0) <= 1.0e-7:
        return
    mesh = getattr(obj, 'data', None)
    if mesh is not None and hasattr(mesh, 'vertices'):
        for vert in mesh.vertices:
            vert.co.y *= ratio
        try:
            mesh.update()
        except Exception:
            pass
    obj['wot_physical_mesh_fit_scale'] = float(new_scale)

def _update_preview_arrays(curve):
    chassis = _data().find_chassis(curve)
    if chassis is None:
        return
    st = curve.wot_physical_track
    has_sec = bool(str(st.sec_segment_model or '').strip())
    main_len = max(1.0e-6, float(st.main_segment_length))
    sec_len = max(1.0e-6, float(st.sec_segment_length))
    cycle = main_len + sec_len if has_sec else main_len
    fit_scale = _preview_fit_scale(curve)
    for obj in physical_objects_for(chassis, st.pair_index, st.side, st.physical_index):
        slot = int(obj.get('wot_physical_segment_slot', 1))
        count = (int(st.segments_count) // 2 if slot == 2 else (int(st.segments_count) + 1) // 2) if has_sec else int(st.segments_count)
        phase = main_len if has_sec and slot == 2 else 0.0
        _apply_physical_segment_orientation(obj, curve)
        _scale_preview_mesh_y(obj, fit_scale)
        # Mesh length and array pitch are scaled together before Curve deform,
        # so arbitrary segmentsCount / large shiftVec still produce one closed
        # loop instead of extending the rope or stacking full-size segments.
        obj.location.y = phase * fit_scale
        for mod in obj.modifiers:
            if mod.type == 'ARRAY' and mod.name.startswith('WoT Physical Segments'):
                mod.count = max(1, count)
                mod.constant_offset_displace = (0.0, float((cycle if has_sec else main_len) * fit_scale), 0.0)
            elif mod.type == 'CURVE' and mod.name.startswith('WoT Physical Path'):
                mod.object = physical_solver_curve(curve)


# ---------------------------------------------------------------------------
# Import / export
# ---------------------------------------------------------------------------

def _find_chassis_node_from_source(chassis):
    source = str(chassis.get('wot_vehicle_xml_source_path', '') or '')
    name = str(chassis.get('wot_chassis_name', '') or '')
    if not source or not os.path.exists(source) or not name:
        return None
    root = _read_xml_resource(source)
    chassis_root = root.find('chassis')
    return chassis_root.find(name) if chassis_root is not None else None


def build_physical_tracks_from_vehicle_xml(collection, chassis, finder, import_context):
    node = _find_chassis_node_from_source(chassis)
    if node is None:
        return 0, 'Vehicle XML/chassis section unavailable'
    physicals = parse_chassis_physical_tracks(node)
    if not physicals:
        return 0, 'No physicalTracks section'

    _chassis_uid(chassis)
    cache, failures = {}, []
    created = []

    # Pass 1: create every PhysicalTrack owner/config first.  Support-wheel
    # inference can then see sibling belts and cannot accidentally steal wheels
    # from a later Ares-style inner/outer PhysicalTrack.
    for physical in physicals:
        try:
            curve = _new_curve_obj(collection, chassis, physical)
            _fill_settings(curve, physical)
            _calibrate_physical_frame(chassis, curve)
            _remap_source_curve_geometry(curve)
            created.append(curve)
        except Exception as exc:
            failures.append('P%d %s: %s' % (int(physical['track_pair_idx']), physical['side'], exc))

    # Pass 2: helpers and segment previews, now with complete sibling ownership.
    for curve in created:
        st = curve.wot_physical_track
        try:
            _build_wheel_helpers(collection, chassis, curve)
            if str(st.main_segment_model or ''):
                _build_segment_preview(collection, chassis, curve, 1, st.main_segment_model,
                                       finder, import_context, cache)
            if str(st.sec_segment_model or ''):
                _build_segment_preview(collection, chassis, curve, 2, st.sec_segment_model,
                                       finder, import_context, cache)
            _update_preview_arrays(curve)
        except Exception as exc:
            failures.append('P%d %s preview: %s' % (int(st.pair_index), st.side, exc))

    curves = iter_physical_curves(chassis)
    chassis['wot_active_physical_track_curve'] = ''
    chassis['wot_physical_track_count'] = len(curves)
    try:
        chassis.wot_track_representation = REP_SPLINE
    except Exception:
        pass
    apply_representation_visibility(chassis, REP_SPLINE)
    msg = 'PhysicalTrack V3: %d side(s) imported' % len(curves)
    if failures:
        msg += '; warnings: ' + ' | '.join(failures)
    return len(curves), msg


def current_physical_state(chassis):
    out = []
    for curve in iter_physical_curves(chassis):
        st = curve.wot_physical_track
        out.append({
            'pair': int(st.pair_index), 'side': str(st.side), 'index': int(st.physical_index),
            'count': int(st.segments_count), 'plane': round(float(st.segments_plane_offset), 7),
            'springs': [round(float(getattr(st, '%s_%s' % (p, k))), 7)
                        for p in ('backward', 'forward') for k in ('back', 'top', 'front', 'bottom')],
            'wheels': [(o.name, round(float(o.location.y), 6), round(float(o.location.z), 6), round(float(o.scale.y), 6))
                       for o in physical_collision_helpers_for(chassis, st.pair_index, st.side, st.physical_index, 'WHEEL')],
        })
    return out


def _find_physical_xml_node(root, side, physical_index, pair_index):
    tag = 'left' if str(side).upper() == 'L' else 'right'
    candidates = root.findall(tag)
    exact = [n for n in candidates if _int(n, 'trackPairIdx', 0) == int(pair_index)]
    pool = exact if exact else candidates
    if not pool:
        return None
    return pool[min(max(0, int(physical_index)), len(pool) - 1)]


def _sync_source_points_to_xml(curve, node):
    try:
        meta = json.loads(str(curve.get('wot_physical_point_meta_json', '[]') or '[]'))
    except Exception:
        meta = []
    points = []
    for spline in curve.data.splines:
        points.extend(list(spline.points))
    root = node.find('sourceCollisionHullPoints')
    if root is None:
        return
    for idx, p in enumerate(points):
        if idx >= len(meta):
            break
        m = meta[idx]
        section = str(m.get('section', ''))
        if section not in ('top', 'bottom'):
            continue
        sec = root.find(section)
        if sec is None:
            continue
        ranges = sec.findall('range')
        r_idx, p_idx = int(m.get('range_index', -1)), int(m.get('point_index', -1))
        if r_idx < 0 or r_idx >= len(ranges):
            continue
        elems = ranges[r_idx].findall('point')
        if p_idx < 0 or p_idx >= len(elems):
            continue
        elems[p_idx].text = _fmt_vec((float(p.co.x), float(p.co.z), -float(p.co.y)))


def _sync_helpers_to_settings(curve):
    chassis = _data().find_chassis(curve)
    st = curve.wot_physical_track
    for obj in physical_collision_helpers_for(chassis, st.pair_index, st.side, st.physical_index, role='WHEEL'):
        _sync_helper_transform(obj)


def write_physical_tracks_to_xml(chassis, chassis_node):
    curves = iter_physical_curves(chassis)
    root = chassis_node.find('physicalTracks') if chassis_node is not None else None
    if not curves or root is None:
        return 0
    updated = 0
    global _PROP_GUARD
    for curve in curves:
        _sync_helpers_to_settings(curve)
        st = curve.wot_physical_track
        node = _find_physical_xml_node(root, st.side, st.physical_index, st.pair_index)
        if node is None:
            continue
        _set_child_text(node, 'trackPairIdx', int(st.pair_index))
        _set_child_text(node, 'segmentsCount', int(st.segments_count))
        _set_child_text(node, 'segmentsOuterThickness', _fmt(st.segments_outer_thickness))
        _set_child_text(node, 'segmentsInnerThickness', _fmt(st.segments_inner_thickness))
        _set_child_text(node, 'segmentsPlaneOffset', _fmt(st.segments_plane_offset))
        main = _ensure_child(node, 'mainSegment')
        _set_child_text(main, 'model', st.main_segment_model)
        _set_child_text(main, 'length', _fmt(st.main_segment_length))
        if str(st.sec_segment_model or '').strip():
            sec = _ensure_child(node, 'secSegment')
            _set_child_text(sec, 'model', st.sec_segment_model)
            _set_child_text(sec, 'length', _fmt(st.sec_segment_length))
        springs = _ensure_child(node, 'springsLength')
        for prefix, tag in (('backward', 'backwardMovement'), ('forward', 'forwardMovement')):
            group = _ensure_child(springs, tag)
            for key in ('back', 'top', 'front', 'bottom'):
                _set_child_text(group, key, _fmt(getattr(st, '%s_%s' % (prefix, key))))

        bottom = _ensure_child(node, 'bottomWheels')
        _replace_children(bottom, 'wheel', [i.value for i in st.bottom_wheels if str(i.value).strip()])

        snap_root = _ensure_child(node, 'snapWheels')
        for item in st.snap_wheels:
            snap = _ensure_child(snap_root, item.key)
            _set_child_text(snap, 'wheelName', item.wheel_name)
            _set_child_text(snap, 'basePos', _fmt_vec((item.base_x, item.base_y)))
            _set_child_text(snap, 'shiftVec', _fmt_vec((item.shift_x, item.shift_y)))
            _set_child_text(snap, 'jointIdx', int(item.joint_idx))

        radius_root = _ensure_child(node, 'radiusOverrides')
        for old in list(radius_root.findall('wheel')):
            radius_root.remove(old)
        for item in st.radius_overrides:
            wheel = ET.SubElement(radius_root, 'wheel')
            _set_child_text(wheel, 'name', item.name)
            _set_child_text(wheel, 'radius', _fmt(item.radius))

        teeth = _ensure_child(node, 'teethSyncs')
        _set_child_text(teeth, 'syncWithMainModel', 'true' if st.sync_with_main_model else 'false')
        _set_child_text(teeth, 'segmentSyncPivotOffset', _fmt(st.segment_sync_pivot_offset))
        for old in list(teeth.findall('sync')):
            teeth.remove(old)
        for item in st.teeth_syncs:
            sync = ET.SubElement(teeth, 'sync')
            _set_child_text(sync, 'name', item.name)
            _set_child_text(sync, 'startAngle', _fmt(item.start_angle))
            _set_child_text(sync, 'teethCount', int(item.teeth_count))

        hull = _ensure_child(node, 'collisionHull')
        for sec_name in ('top', 'bottom'):
            sec = _ensure_child(hull, sec_name)
            for old in list(sec.findall('part')):
                sec.remove(old)
            for item in [h for h in st.hull_parts if h.section == sec_name]:
                part = ET.SubElement(sec, 'part')
                _set_child_text(part, 'xStart', _fmt(item.x_start))
                _set_child_text(part, 'xStep', _fmt(item.x_step))
                _set_child_text(part, 'ySamples', str(item.y_samples).strip())

        _sync_source_points_to_xml(curve, node)
        updated += 1
    return updated


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

def _active_curve_from_context(context):
    chassis = _data().find_chassis(context.active_object)
    return active_physical_curve(chassis) if chassis is not None else None


class WOT_SEG_OT_select_physical_track(bpy.types.Operator):
    bl_idname = 'wot_segment.select_physical_track'
    bl_label = 'Select Physical Track'
    bl_options = {'INTERNAL'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        global _ACTIVE_PHYSICAL_UID
        curve = bpy.data.objects.get(self.curve_name)
        chassis = _data().find_chassis(curve)
        if curve is None or chassis is None:
            return {'CANCELLED'}
        _curve_uid(curve)
        _deactivate_other_physical_tracks(curve)
        _ACTIVE_PHYSICAL_UID = _curve_uid(curve)
        previous = selected_physical_curve(chassis)
        if previous is not None and previous != curve:
            prev_state = _RUNTIME.get(previous.name)
            if prev_state is not None:
                prev_state.settle_steps = 0
            try:
                global _PROP_GUARD
                _PROP_GUARD = True
                previous.wot_physical_track.preview_playing = False
            finally:
                _PROP_GUARD = False
        chassis['wot_active_physical_track_curve'] = curve.name
        rebuild_physical_solver_for_curve(curve, settle=False)
        state = _state_for(curve)
        state.settle_steps = max(state.settle_steps, 180)
        curve['wot_physical_solver_dirty'] = True
        _ensure_runtime_timer()
        apply_representation_visibility(chassis, REP_PHYSICAL)
        return {'FINISHED'}


class WOT_SEG_OT_select_physical_edit(bpy.types.Operator):
    bl_idname = 'wot_segment.select_physical_edit'
    bl_label = 'Edit Physical Collision Source'
    bl_options = {'REGISTER', 'UNDO'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        chassis = _data().find_chassis(curve)
        if curve is None or chassis is None:
            return {'CANCELLED'}
        chassis['wot_active_physical_track_curve'] = curve.name
        chassis.wot_track_representation = REP_PHYSICAL
        try:
            if context.active_object and context.active_object.mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
        except Exception:
            pass
        for obj in list(context.selected_objects):
            try: obj.select_set(False)
            except Exception: pass
        _set_hidden(curve, False)
        curve.select_set(True)
        context.view_layer.objects.active = curve
        try:
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.curve.select_all(action='SELECT')
        except Exception:
            pass
        return {'FINISHED'}


class WOT_SEG_OT_rebuild_physical_preview(bpy.types.Operator):
    bl_idname = 'wot_segment.rebuild_physical_preview'
    bl_label = 'Reset / Rebuild Physical Track'
    bl_options = {'REGISTER', 'UNDO'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        if curve is None:
            return {'CANCELLED'}
        rebuild_physical_solver_for_curve(curve, settle=True)
        _update_preview_arrays(curve)
        chassis = _data().find_chassis(curve)
        if chassis is not None:
            apply_representation_visibility(chassis, REP_PHYSICAL)
        return {'FINISHED'}


class WOT_SEG_OT_physical_settle(bpy.types.Operator):
    bl_idname = 'wot_segment.physical_settle'
    bl_label = 'Settle Physical Track'
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name) or _active_curve_from_context(context)
        if curve is None:
            return {'CANCELLED'}
        st = curve.wot_physical_track
        st.preview_acceleration = 0.0
        state = _state_for(curve)
        state.settle_steps = max(state.settle_steps, 360)
        _ensure_runtime_timer()
        return {'FINISHED'}


class WOT_SEG_OT_physical_reset(bpy.types.Operator):
    bl_idname = 'wot_segment.physical_reset'
    bl_label = 'Reset Physical Simulation'
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name) or _active_curve_from_context(context)
        if curve is None:
            return {'CANCELLED'}
        st = curve.wot_physical_track
        global _PROP_GUARD
        try:
            _PROP_GUARD = True
            st.preview_speed = 0.0
            st.preview_acceleration = 0.0
            st.preview_playing = False
        finally:
            _PROP_GUARD = False
        rebuild_physical_solver_for_curve(curve, settle=True)
        return {'FINISHED'}


class WOT_SEG_OT_physical_motion(bpy.types.Operator):
    bl_idname = 'wot_segment.physical_motion'
    bl_label = 'Physical Motion Preview'
    action: bpy.props.EnumProperty(items=(
        ('ACCEL', 'Accelerate', ''), ('BRAKE', 'Brake', ''), ('REVERSE', 'Reverse', ''), ('COAST', 'Coast', ''),
    ))
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name) or _active_curve_from_context(context)
        if curve is None:
            return {'CANCELLED'}
        st = curve.wot_physical_track
        strength = float(st.preview_accel_strength)
        if self.action == 'ACCEL':
            st.preview_acceleration = strength
            st.preview_playing = True
        elif self.action == 'BRAKE':
            # Brake against current motion.
            st.preview_acceleration = -strength if st.preview_speed >= 0.0 else strength
            st.preview_playing = True
        elif self.action == 'REVERSE':
            st.preview_acceleration = -strength
            st.preview_playing = True
        else:
            st.preview_acceleration = 0.0
            st.preview_playing = True
        request_solver_update(curve, reset=False)
        return {'FINISHED'}


class WOT_SEG_OT_physical_collection_add(bpy.types.Operator):
    bl_idname = 'wot_segment.physical_collection_add'
    bl_label = 'Add Physical XML Item'
    collection_id: bpy.props.EnumProperty(items=(
        ('BOTTOM', 'Bottom Wheel', ''), ('RADIUS', 'Radius Override', ''), ('TEETH', 'Teeth Sync', ''), ('HULL_TOP', 'Hull Top Part', ''), ('HULL_BOTTOM', 'Hull Bottom Part', ''),
    ))
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name) or _active_curve_from_context(context)
        if curve is None:
            return {'CANCELLED'}
        st = curve.wot_physical_track
        if self.collection_id == 'BOTTOM':
            st.bottom_wheels.add()
        elif self.collection_id == 'RADIUS':
            item = st.radius_overrides.add(); item.radius = 0.1
        elif self.collection_id == 'TEETH':
            st.teeth_syncs.add()
        else:
            item = st.hull_parts.add(); item.section = 'top' if self.collection_id == 'HULL_TOP' else 'bottom'
        _mark_live(curve, reset=self.collection_id == 'BOTTOM')
        return {'FINISHED'}


class WOT_SEG_OT_physical_collection_remove(bpy.types.Operator):
    bl_idname = 'wot_segment.physical_collection_remove'
    bl_label = 'Remove Physical XML Item'
    collection_id: bpy.props.EnumProperty(items=(
        ('BOTTOM', 'Bottom Wheel', ''), ('RADIUS', 'Radius Override', ''), ('TEETH', 'Teeth Sync', ''), ('HULL', 'Hull Part', ''),
    ))
    index: bpy.props.IntProperty(default=-1)
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name) or _active_curve_from_context(context)
        if curve is None:
            return {'CANCELLED'}
        st = curve.wot_physical_track
        coll = {'BOTTOM': st.bottom_wheels, 'RADIUS': st.radius_overrides, 'TEETH': st.teeth_syncs, 'HULL': st.hull_parts}[self.collection_id]
        if 0 <= self.index < len(coll):
            coll.remove(self.index)
            _mark_live(curve, reset=self.collection_id == 'BOTTOM')
        return {'FINISHED'}


operator_classes = (
    WOT_SEG_OT_select_physical_track,
    WOT_SEG_OT_select_physical_edit,
    WOT_SEG_OT_rebuild_physical_preview,
    WOT_SEG_OT_physical_settle,
    WOT_SEG_OT_physical_reset,
    WOT_SEG_OT_physical_motion,
    WOT_SEG_OT_physical_collection_add,
    WOT_SEG_OT_physical_collection_remove,
)
