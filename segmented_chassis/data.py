# -*- coding: utf-8 -*-
"""Shared data model for WoT segmented/spline chassis tracks."""

from __future__ import annotations

import hashlib
import json
from typing import Dict, Iterable, List, Optional

import bpy

_PROP_SYNC_GUARD = False
MAX_SEGMENT_SLOTS = 2  # WoT SplineTrackPairDesc: primary + optional second segment
MAX_PAIR_INDEX = 9


def is_segmented_chassis(obj) -> bool:
    return bool(obj and obj.type == 'ARMATURE' and obj.get('wot_segmented_chassis', False))


def find_chassis(obj):
    cur = obj
    seen = set()
    while cur is not None and cur not in seen:
        seen.add(cur)
        if is_segmented_chassis(cur):
            return cur
        # Physical-track authoring objects keep an explicit owner as a second
        # route so the N-panel context survives helper duplication/reparenting.
        try:
            owner_name = str(cur.get('wot_owner_chassis_name', '') or '')
        except Exception:
            owner_name = ''
        if owner_name:
            owner = bpy.data.objects.get(owner_name)
            if is_segmented_chassis(owner):
                return owner
        cur = getattr(cur, 'parent', None)
    return None


def iter_track_curves(chassis) -> List[bpy.types.Object]:
    if chassis is None:
        return []
    out = []
    for obj in bpy.data.objects:
        if obj.type != 'CURVE' or not obj.get('wot_track_spline_helper', False):
            continue
        if find_chassis(obj) == chassis:
            out.append(obj)
    out.sort(key=lambda o: (
        int(getattr(getattr(o, 'wot_segment_track', None), 'pair_index', o.get('wot_track_pair_idx', 0))),
        str(getattr(getattr(o, 'wot_segment_track', None), 'side', o.get('wot_track_side', ''))),
        o.name,
    ))
    return out


def iter_segment_objects(chassis) -> List[bpy.types.Object]:
    if chassis is None:
        return []
    out = []
    for obj in bpy.data.objects:
        if obj.type == 'MESH' and obj.get('wot_segmented_track', False) and find_chassis(obj) == chassis:
            out.append(obj)
    return out




def track_identity_available(chassis, pair_index: int, side: str, ignore=None) -> bool:
    side = str(side or '').upper()
    for curve in iter_track_curves(chassis):
        if curve == ignore:
            continue
        st = curve.wot_segment_track
        if int(st.pair_index) == int(pair_index) and str(st.side).upper() == side:
            return False
    return True


def available_pair_indices(chassis, side: str, ignore=None, limit: int = MAX_PAIR_INDEX):
    return [
        i for i in range(0, int(limit) + 1)
        if track_identity_available(chassis, i, side, ignore=ignore)
    ]


def segment_slot_count(settings) -> int:
    if settings is None or not str(getattr(settings, 'segment_model', '') or ''):
        return 0
    return 2 if str(getattr(settings, 'segment2_model', '') or '') else 1


def segment_resource(settings, slot: int) -> str:
    return str(settings.segment_model if int(slot) == 1 else settings.segment2_model or '')


def segment_offset(settings, slot: int) -> float:
    return float(settings.segment_offset if int(slot) == 1 else settings.segment2_offset)


def point_metadata(curve):
    try:
        names = json.loads(str(curve.get('wot_track_point_names_json', '[]') or '[]'))
    except Exception:
        names = []
    try:
        bones = json.loads(str(curve.get('wot_track_point_bones_json', '[]') or '[]'))
    except Exception:
        bones = []
    count = 0
    if curve is not None and curve.type == 'CURVE' and curve.data.splines:
        count = len(curve.data.splines[0].points)
    names = list(names[:count]) + [''] * max(0, count - len(names))
    bones = list(bones[:count]) + [''] * max(0, count - len(bones))
    return names, bones


def set_point_metadata(curve, names, bones, rebind=True):
    curve['wot_track_point_names_json'] = json.dumps(list(names), ensure_ascii=False)
    curve['wot_track_point_bones_json'] = json.dumps(list(bones), ensure_ascii=False)
    if rebind:
        try:
            from .importer import rebind_curve_points_to_chassis_bones
            chassis = find_chassis(curve)
            rebind_curve_points_to_chassis_bones(curve, chassis, list(bones))
        except Exception as exc:
            print('[WoT Segmented Chassis] point rebind error:', exc)
    curve['wot_track_initial_hash'] = ''


def mark_track_dirty(curve):
    if curve is not None:
        curve['wot_track_initial_hash'] = ''
        curve['wot_track_last_export_hash'] = ''

def curve_for_track(chassis, pair_index: int, side: str):
    side = str(side or '').upper()
    for curve in iter_track_curves(chassis):
        st = getattr(curve, 'wot_segment_track', None)
        if st and int(st.pair_index) == int(pair_index) and str(st.side).upper() == side:
            return curve
    return None


def pair_curves(chassis, pair_index: int):
    return [
        c for c in iter_track_curves(chassis)
        if int(c.wot_segment_track.pair_index) == int(pair_index)
    ]


def segment_objects_for(chassis, pair_index: int, side: Optional[str] = None, slot: Optional[int] = None):
    result = []
    side = str(side or '').upper() if side is not None else None
    for obj in iter_segment_objects(chassis):
        if int(obj.get('wot_track_pair_idx', -1)) != int(pair_index):
            continue
        if side is not None and str(obj.get('wot_track_side', '')).upper() != side:
            continue
        if slot is not None and int(obj.get('wot_track_segment_slot', 0)) != int(slot):
            continue
        result.append(obj)
    return result


def _set_preview_base_location(obj):
    try:
        obj['wot_preview_base_location'] = [float(v) for v in obj.location]
    except Exception:
        pass


def _mark_xml_dirty(chassis):
    if chassis is not None:
        chassis['wot_segment_xml_dirty'] = True


def _sync_sibling_pair_value(owner, field_name: str, value):
    global _PROP_SYNC_GUARD
    if _PROP_SYNC_GUARD:
        return
    chassis = find_chassis(owner)
    if chassis is None:
        return
    settings = owner.wot_segment_track
    try:
        _PROP_SYNC_GUARD = True
        for sibling in pair_curves(chassis, settings.pair_index):
            if sibling == owner:
                continue
            other = sibling.wot_segment_track
            if getattr(other, field_name) != value:
                setattr(other, field_name, value)
    finally:
        _PROP_SYNC_GUARD = False


def _pair_update(self, context, field_name: str):
    global _PROP_SYNC_GUARD
    if _PROP_SYNC_GUARD:
        return
    owner = getattr(self, 'id_data', None)
    chassis = find_chassis(owner)
    if chassis is None:
        return
    value = getattr(self, field_name)
    _sync_sibling_pair_value(owner, field_name, value)

    try:
        _PROP_SYNC_GUARD = True
        if field_name == 'segment_length':
            for obj in segment_objects_for(chassis, self.pair_index):
                for mod in obj.modifiers:
                    if mod.type == 'ARRAY' and mod.name.startswith('WoT Track Segments'):
                        mod.use_relative_offset = False
                        mod.use_constant_offset = True
                        mod.constant_offset_displace[1] = float(value)
                        obj['wot_segment_length'] = float(value)
        elif field_name == 'segment_offset':
            for obj in segment_objects_for(chassis, self.pair_index, slot=1):
                obj.location.y = float(value)
                obj['wot_segment_phase_offset'] = float(value)
                _set_preview_base_location(obj)
        elif field_name == 'segment2_offset':
            for obj in segment_objects_for(chassis, self.pair_index, slot=2):
                obj.location.y = float(value)
                obj['wot_segment_phase_offset'] = float(value)
                _set_preview_base_location(obj)
    finally:
        _PROP_SYNC_GUARD = False
    _mark_xml_dirty(chassis)


def _upd_segment_length(self, context):
    _pair_update(self, context, 'segment_length')


def _upd_segment_offset(self, context):
    _pair_update(self, context, 'segment_offset')


def _upd_segment2_offset(self, context):
    _pair_update(self, context, 'segment2_offset')


def _upd_atlas_u(self, context):
    _pair_update(self, context, 'atlas_u_tiles')


def _upd_atlas_v(self, context):
    _pair_update(self, context, 'atlas_v_tiles')


def _upd_cast_shadows(self, context):
    _pair_update(self, context, 'cast_shadows')


def _side_resource_update(self, context, slot: int = 0):
    owner = getattr(self, 'id_data', None)
    chassis = find_chassis(owner)
    if chassis is None:
        return
    if slot == 0:
        # .track resource path changed. Geometry stays where it is; export will
        # write the current curve to the new resource path.
        owner['wot_track_resource'] = str(self.track_resource or '')
    else:
        path = str(self.segment_model if slot == 1 else self.segment2_model or '')
        affected = segment_objects_for(chassis, self.pair_index, self.side, slot=slot)
        for obj in affected:
            old_path = str(obj.get('wot_segment_model_resource', '') or '')
            if old_path != path and obj.data is not None and obj.data.users > 1:
                # A resource-path change means this track is forking the model.
                # Detach linked preview mesh data so future Edit Mode changes do
                # not silently modify the old resource as well.
                obj.data = obj.data.copy()
            obj['wot_segment_model_resource'] = path
    _mark_xml_dirty(chassis)


def _upd_track_resource(self, context):
    _side_resource_update(self, context, 0)


def _upd_segment_model(self, context):
    _side_resource_update(self, context, 1)


def _upd_segment2_model(self, context):
    _side_resource_update(self, context, 2)


def _upd_display_name(self, context):
    owner = getattr(self, 'id_data', None)
    if owner is not None:
        owner['wot_track_display_name'] = str(self.display_name or owner.name)


class WOTSegmentTrackSettings(bpy.types.PropertyGroup):
    pair_index: bpy.props.IntProperty(name='Track Pair', min=0, default=0)
    side: bpy.props.EnumProperty(
        name='Side',
        items=(('L', 'Left', ''), ('R', 'Right', '')),
        default='L',
    )
    display_name: bpy.props.StringProperty(name='Track Name', default='', update=_upd_display_name)
    track_resource: bpy.props.StringProperty(name='.track Resource', default='', update=_upd_track_resource)
    segment_model: bpy.props.StringProperty(name='Segment Model', default='', update=_upd_segment_model)
    segment2_model: bpy.props.StringProperty(name='Segment 2 Model', default='', update=_upd_segment2_model)

    segment_length: bpy.props.FloatProperty(
        name='Segment Length', default=0.15, min=0.000001, precision=6, update=_upd_segment_length
    )
    segment_offset: bpy.props.FloatProperty(
        name='Segment Offset', default=0.0, precision=6, update=_upd_segment_offset
    )
    segment2_offset: bpy.props.FloatProperty(
        name='Segment 2 Offset', default=0.0, precision=6, update=_upd_segment2_offset
    )
    atlas_u_tiles: bpy.props.IntProperty(name='Atlas U Tiles', default=1, min=1, update=_upd_atlas_u)
    atlas_v_tiles: bpy.props.IntProperty(name='Atlas V Tiles', default=1, min=1, update=_upd_atlas_v)
    cast_shadows: bpy.props.BoolProperty(name='Cast Shadows', default=True, update=_upd_cast_shadows)


def init_curve_settings(curve_obj, pair, side: str, models: Dict[str, str], skin: str):
    global _PROP_SYNC_GUARD
    st = curve_obj.wot_segment_track
    try:
        _PROP_SYNC_GUARD = True
        st.pair_index = int(pair.get('track_pair_idx', 0))
        st.side = str(side).upper()
        resource = str(pair.get('left_track' if side == 'L' else 'right_track', '') or '')
        st.track_resource = resource
        st.segment_model = str(models.get('segmentModelLeft' if side == 'L' else 'segmentModelRight', '') or '')
        st.segment2_model = str(models.get('segment2ModelLeft' if side == 'L' else 'segment2ModelRight', '') or '')
        st.segment_length = float(pair.get('segment_length', 0.15) or 0.15)
        st.segment_offset = float(pair.get('segment_offset', 0.0) or 0.0)
        if bool(pair.get('segment2_offset_present', False)):
            st.segment2_offset = float(pair.get('segment2_offset', 0.0) or 0.0)
        else:
            st.segment2_offset = float(st.segment_length) * 0.5
        st.atlas_u_tiles = max(1, int(pair.get('atlas_u_tiles', 1) or 1))
        st.atlas_v_tiles = max(1, int(pair.get('atlas_v_tiles', 1) or 1))
        st.cast_shadows = bool(pair.get('cast_shadows', True))
        base = resource.rsplit('/', 1)[-1].rsplit('.', 1)[0] if resource else '%s%d' % (side, st.pair_index)
        st.display_name = base
    finally:
        _PROP_SYNC_GUARD = False

    curve_obj['wot_track_resource'] = st.track_resource
    curve_obj['wot_track_pair_idx'] = st.pair_index
    curve_obj['wot_track_side'] = st.side
    curve_obj['wot_track_skin'] = str(skin or 'default')
    curve_obj['wot_export_track_enabled'] = True
    curve_obj['wot_segment_model_sets_json'] = json.dumps(pair.get('model_sets') or {}, sort_keys=True)


def current_pair_state(chassis):
    pairs = {}
    for curve in iter_track_curves(chassis):
        st = curve.wot_segment_track
        pair = pairs.setdefault(int(st.pair_index), {
            'track_pair_idx': int(st.pair_index),
            'left_track': '', 'right_track': '',
            'segmentModelLeft': '', 'segmentModelRight': '',
            'segment2ModelLeft': '', 'segment2ModelRight': '',
            'segment_length': float(st.segment_length),
            'segment_offset': float(st.segment_offset),
            'segment2_offset': float(st.segment2_offset),
            'atlas_u_tiles': int(st.atlas_u_tiles),
            'atlas_v_tiles': int(st.atlas_v_tiles),
            'cast_shadows': bool(st.cast_shadows),
            'model_sets_json': curve.get('wot_segment_model_sets_json', '{}'),
        })
        pair['segment_length'] = float(st.segment_length)
        pair['segment_offset'] = float(st.segment_offset)
        pair['segment2_offset'] = float(st.segment2_offset)
        pair['atlas_u_tiles'] = int(st.atlas_u_tiles)
        pair['atlas_v_tiles'] = int(st.atlas_v_tiles)
        pair['cast_shadows'] = bool(st.cast_shadows)
        if st.side == 'L':
            pair['left_track'] = st.track_resource
            pair['segmentModelLeft'] = st.segment_model
            pair['segment2ModelLeft'] = st.segment2_model
        else:
            pair['right_track'] = st.track_resource
            pair['segmentModelRight'] = st.segment_model
            pair['segment2ModelRight'] = st.segment2_model
    return [pairs[k] for k in sorted(pairs)]


def xml_state_json(chassis):
    # Vehicle XML now owns two independently editable track systems:
    # splineDesc (.track/SplineTrack) and physicalTracks.  Keep both in the
    # dirty-state snapshot so a PhysicalTrack path/value edit triggers the same
    # proven XML export path without changing .track file behaviour.
    payload = {'spline': current_pair_state(chassis), 'physical': []}
    try:
        from .physical import current_physical_state
        payload['physical'] = current_physical_state(chassis)
    except Exception:
        payload['physical'] = []
    return json.dumps(payload, sort_keys=True, separators=(',', ':'))


def curve_geometry_payload(curve_obj):
    points = []
    if curve_obj and curve_obj.type == 'CURVE' and curve_obj.data.splines:
        spline = curve_obj.data.splines[0]
        for p in spline.points:
            points.append((round(float(p.co.x), 8), round(float(p.co.y), 8), round(float(p.co.z), 8)))
    return {
        'resource': str(curve_obj.wot_segment_track.track_resource if curve_obj else ''),
        'names': str(curve_obj.get('wot_track_point_names_json', '[]') if curve_obj else '[]'),
        'bones': str(curve_obj.get('wot_track_point_bones_json', '[]') if curve_obj else '[]'),
        'points': points,
    }


def curve_geometry_hash(curve_obj):
    raw = json.dumps(curve_geometry_payload(curve_obj), sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def store_import_snapshot(chassis):
    if chassis is None:
        return
    chassis['wot_segment_xml_initial'] = xml_state_json(chassis)
    chassis['wot_segment_xml_dirty'] = False
    for curve in iter_track_curves(chassis):
        curve['wot_track_initial_hash'] = curve_geometry_hash(curve)


def xml_changed(chassis):
    if chassis is None:
        return False
    baseline = str(
        chassis.get('wot_segment_xml_last_export', '')
        or chassis.get('wot_segment_xml_initial', '')
        or ''
    )
    current = xml_state_json(chassis)
    return bool(chassis.get('wot_segment_xml_dirty', False) or not baseline or baseline != current)


def mark_xml_exported(chassis):
    if chassis is None:
        return
    chassis['wot_segment_xml_last_export'] = xml_state_json(chassis)
    chassis['wot_segment_xml_dirty'] = False


def track_changed(curve):
    baseline = str(
        curve.get('wot_track_last_export_hash', '')
        or curve.get('wot_track_initial_hash', '')
        or ''
    )
    current = curve_geometry_hash(curve)
    return not baseline or baseline != current


def mark_track_exported(curve):
    if curve is not None:
        curve['wot_track_last_export_hash'] = curve_geometry_hash(curve)


def ensure_export_flags(chassis):
    if chassis is None:
        return
    if 'wot_export_model_enabled' not in chassis:
        chassis['wot_export_model_enabled'] = True
    if 'wot_export_xml_enabled' not in chassis:
        chassis['wot_export_xml_enabled'] = True
    for curve in iter_track_curves(chassis):
        if 'wot_export_track_enabled' not in curve:
            curve['wot_export_track_enabled'] = True
    seen = set()
    for obj in iter_segment_objects(chassis):
        resource = str(obj.get('wot_segment_model_resource', '') or '')
        if not resource:
            continue
        if resource not in seen and 'wot_export_resource_enabled' not in obj:
            obj['wot_export_resource_enabled'] = True
        seen.add(resource)


def active_track_curve(chassis):
    if chassis is None:
        return None
    name = str(chassis.get('wot_active_track_curve', '') or '')
    obj = bpy.data.objects.get(name) if name else None
    if obj in iter_track_curves(chassis):
        return obj
    tracks = iter_track_curves(chassis)
    if tracks:
        chassis['wot_active_track_curve'] = tracks[0].name
        return tracks[0]
    return None
