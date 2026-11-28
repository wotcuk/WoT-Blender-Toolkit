# -*- coding: utf-8 -*-
"""Live two-way sync between segmented-track preview objects and WoT data."""

from __future__ import annotations

import math
import time

import bpy
from bpy.app.handlers import persistent

from .data import find_chassis, curve_for_track, iter_segment_objects

_SYNC_GUARD = False
_EPS = 1.0e-7
_PENDING = {}
_TIMER_RUNNING = False
# Do not bake every intermediate G/S mouse movement into the spline.  Waiting
# for a quiet interval is what makes ESC/right-click cancellation safe: Blender
# restores the object transform before we commit anything to .track data.
_TRANSFORM_COMMIT_DELAY = 0.80


def _vec3_prop(obj, key, fallback):
    try:
        raw = obj.get(key, fallback)
        return [float(raw[0]), float(raw[1]), float(raw[2])]
    except Exception:
        return [float(fallback[0]), float(fallback[1]), float(fallback[2])]


def _set_base_location(obj):
    obj['wot_preview_base_location'] = [float(v) for v in obj.location]


def _same_resource_objects(chassis, resource):
    resource = str(resource or '')
    return [o for o in iter_segment_objects(chassis) if str(o.get('wot_segment_model_resource', '') or '') == resource]


def _apply_track_preview_offset(curve_obj, lateral_dx, radial_dz):
    """Bake preview movement into base .track points after transform confirms."""
    if curve_obj is None or curve_obj.type != 'CURVE' or not curve_obj.data.splines:
        return
    spline = curve_obj.data.splines[0]
    pts = list(spline.points)
    if not pts:
        return

    lateral_dx = float(lateral_dx)
    radial_dz = float(radial_dz)
    cy = sum(float(p.co.y) for p in pts) / len(pts)
    cz = sum(float(p.co.z) for p in pts) / len(pts)
    old = [(float(p.co.x), float(p.co.y), float(p.co.z)) for p in pts]

    for i, point in enumerate(pts):
        x, y, z = old[i]
        point.co.x = x + lateral_dx
        if abs(radial_dz) <= _EPS or len(pts) < 3:
            continue
        _, py, pz = old[(i - 1) % len(old)]
        _, ny, nz = old[(i + 1) % len(old)]
        ty, tz = ny - py, nz - pz
        length = math.hypot(ty, tz)
        if length <= _EPS:
            ry, rz = y - cy, z - cz
            rlen = math.hypot(ry, rz)
            if rlen <= _EPS:
                continue
            oy, oz = ry / rlen, rz / rlen
        else:
            oy, oz = -tz / length, ty / length
            ry, rz = y - cy, z - cz
            if oy * ry + oz * rz < 0.0:
                oy, oz = -oy, -oz
        point.co.y = y + oy * radial_dz
        point.co.z = z + oz * radial_dz


def sync_segment_object_transform(obj):
    """Commit a finished Object-mode transform to exportable track state."""
    global _SYNC_GUARD
    if _SYNC_GUARD or obj is None or obj.type != 'MESH' or not obj.get('wot_segmented_track', False):
        return
    chassis = find_chassis(obj)
    if chassis is None:
        return

    try:
        _SYNC_GUARD = True
        base_loc = _vec3_prop(obj, 'wot_preview_base_location', obj.location)
        base_rot = _vec3_prop(obj, 'wot_preview_base_rotation', obj.rotation_euler)
        base_scale = _vec3_prop(obj, 'wot_preview_base_scale', obj.scale)

        # SplineTrackPairDesc has no per-segment object rotation parameter.
        obj.lock_rotation = (True, True, True)
        if any(abs(float(obj.rotation_euler[i]) - base_rot[i]) > _EPS for i in range(3)):
            obj.rotation_euler = base_rot

        pair_idx = int(obj.get('wot_track_pair_idx', 0))
        side = str(obj.get('wot_track_side', 'L'))
        slot = int(obj.get('wot_track_segment_slot', 1))
        curve = bpy.data.objects.get(str(obj.get('wot_track_curve', '') or '')) or curve_for_track(chassis, pair_idx, side)

        dx = float(obj.location.x) - base_loc[0]
        dz = float(obj.location.z) - base_loc[2]
        if abs(dx) > _EPS or abs(dz) > _EPS:
            _apply_track_preview_offset(curve, dx, dz)
            obj.location.x = base_loc[0]
            obj.location.z = base_loc[2]
            try:
                from .data import mark_track_dirty
                mark_track_dirty(curve)
            except Exception:
                pass

        if curve is not None and hasattr(curve, 'wot_segment_track'):
            st = curve.wot_segment_track
            y = float(obj.location.y)
            if slot == 1 and abs(y - float(st.segment_offset)) > _EPS:
                st.segment_offset = y
            elif slot == 2 and abs(y - float(st.segment2_offset)) > _EPS:
                st.segment2_offset = y

        # Scale is real segment resource geometry. Keep every instance that uses
        # that same .model resource coherent; exporter bakes the scale into mesh.
        current_scale = [float(v) for v in obj.scale]
        if any(abs(current_scale[i] - base_scale[i]) > _EPS for i in range(3)):
            resource = str(obj.get('wot_segment_model_resource', '') or '')
            for peer in _same_resource_objects(chassis, resource):
                peer.scale = current_scale
                peer['wot_preview_base_scale'] = list(current_scale)

        _set_base_location(obj)
    finally:
        _SYNC_GUARD = False


def _flush_pending():
    global _TIMER_RUNNING
    if not _PENDING:
        _TIMER_RUNNING = False
        return None
    now = time.monotonic()
    ready = [name for name, stamp in list(_PENDING.items()) if now - stamp >= _TRANSFORM_COMMIT_DELAY]
    for name in ready:
        _PENDING.pop(name, None)
        obj = bpy.data.objects.get(name)
        if obj is None:
            continue
        try:
            sync_segment_object_transform(obj)
        except Exception as exc:
            print('[WoT Segmented Chassis] transform sync error:', exc)
    if _PENDING:
        return 0.10
    _TIMER_RUNNING = False
    return None


def _queue_transform(obj):
    global _TIMER_RUNNING
    _PENDING[obj.name] = time.monotonic()
    if not _TIMER_RUNNING:
        _TIMER_RUNNING = True
        try:
            bpy.app.timers.register(_flush_pending, first_interval=0.10)
        except Exception:
            _TIMER_RUNNING = False


@persistent
def depsgraph_update_post(scene, depsgraph):
    if _SYNC_GUARD:
        return
    for update in getattr(depsgraph, 'updates', ()):
        obj = getattr(update, 'id', None)
        if isinstance(obj, bpy.types.Object) and obj.get('wot_segmented_track', False):
            _queue_transform(obj)


def register_handler():
    if depsgraph_update_post not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(depsgraph_update_post)


def unregister_handler():
    if depsgraph_update_post in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(depsgraph_update_post)
    _PENDING.clear()
