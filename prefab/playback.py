# -*- coding: utf-8 -*-
"""Blender preview semantics for prefab Sequence layers.

The preview handler NEVER owns manual timeline scrubbing. It only enforces
Loop/PauseOnEnd while Blender is actually playing animation.
"""
import bpy

from .constants import FRAME_ORIGIN
from .raw_storage import load_raw_prefab
from .schema import find_layer
from .resource import active_state, instance_id, root_object, all_resources

_registered = False
_preview_instance_id = ''
_last_frame = None
_stop_pending = False


def _root_by_iid(iid):
    for col in all_resources():
        try:
            if col.wot_prefab_resource.instance_id == iid:
                return root_object(col)
        except Exception:
            pass
    return None


def _preview_root():
    return _root_by_iid(_preview_instance_id) if _preview_instance_id else None


def timeline_is_playing():
    try:
        for window in bpy.context.window_manager.windows:
            screen = window.screen
            if screen and getattr(screen, 'is_animation_playing', False):
                return True
    except Exception:
        pass
    return False


def stop_timeline_playback():
    """Stop Blender playback, preserving the current frame."""
    stopped = False
    try:
        wm = bpy.context.window_manager
        for window in wm.windows:
            screen = window.screen
            if not screen or not getattr(screen, 'is_animation_playing', False):
                continue
            area = next((a for a in screen.areas if a.type in {
                'VIEW_3D', 'DOPESHEET_EDITOR', 'GRAPH_EDITOR', 'NLA_EDITOR', 'TIMELINE'
            }), None)
            if area is None and screen.areas:
                area = screen.areas[0]
            if area is not None:
                with bpy.context.temp_override(window=window, screen=screen, area=area):
                    bpy.ops.screen.animation_cancel(restore_frame=False)
                stopped = True
    except Exception:
        pass
    return stopped


def begin_state_preview(root):
    global _preview_instance_id, _last_frame, _stop_pending
    _preview_instance_id = instance_id(root)
    try:
        _last_frame = int(bpy.context.scene.frame_current)
    except Exception:
        _last_frame = int(FRAME_ORIGIN)
    _stop_pending = False


# Backward compatibility for older modules.
def mark_preview_root(root):
    begin_state_preview(root)


def force_state_start(root, sequence_uuid=None, layer_name=None):
    """Compatibility entry point: one deterministic frame-zero reset only."""
    stop_timeline_playback()
    sc = bpy.context.scene
    try:
        sc.frame_set(int(FRAME_ORIGIN), subframe=0.0)
    except TypeError:
        sc.frame_set(int(FRAME_ORIGIN))
    begin_state_preview(root)


def _cancel_animation(hold_frame):
    global _stop_pending, _last_frame
    _stop_pending = False
    stop_timeline_playback()
    try:
        bpy.context.scene.frame_set(int(hold_frame))
    except Exception:
        pass
    _last_frame = int(hold_frame)
    return None


def _request_stop(hold_frame):
    global _stop_pending
    if _stop_pending:
        return
    _stop_pending = True
    try:
        bpy.app.timers.register(lambda: _cancel_animation(hold_frame), first_interval=0.001)
    except Exception:
        _stop_pending = False


def _frame_change(scene, depsgraph=None):
    global _last_frame
    root = _preview_root()
    if root is None:
        return

    current = int(scene.frame_current)

    # Critical editor rule: manual frame changes belong to the user. Do not
    # snap, stop or wrap while the Timeline is not actually playing.
    if not timeline_is_playing():
        _last_frame = current
        return

    seq_uuid, lname = active_state(root)
    if not seq_uuid or not lname:
        _last_frame = current
        return

    try:
        layer = find_layer(load_raw_prefab(root), seq_uuid, lname)
    except Exception:
        _last_frame = current
        return
    if layer is None:
        _last_frame = current
        return

    previous = current if _last_frame is None else int(_last_frame)
    _last_frame = current

    if bool(layer.get('loop', False)):
        return

    fps = float(scene.render.fps) / float(scene.render.fps_base or 1.0)
    duration = max(0.0, float(layer.get('duration', 0.0) or 0.0))
    start_frame = int(FRAME_ORIGIN)
    end_frame = max(start_frame + 1, int(round(FRAME_ORIGIN + duration * fps)))
    hold = end_frame if bool(layer.get('pauseOnEnd', False)) else start_frame

    if current >= end_frame:
        _request_stop(hold)
        return

    # Blender can wrap from frame_end back to frame_start before the handler can
    # cancel playback. Detect that transition and restore the intended hold frame.
    if previous >= end_frame - 1 and current <= start_frame + 1:
        _request_stop(hold)


def register():
    global _registered
    if _registered:
        return
    if _frame_change not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(_frame_change)
    _registered = True


def unregister():
    global _registered, _preview_instance_id, _last_frame, _stop_pending
    try:
        if _frame_change in bpy.app.handlers.frame_change_post:
            bpy.app.handlers.frame_change_post.remove(_frame_change)
    except Exception:
        pass
    _preview_instance_id = ''
    _last_frame = None
    _stop_pending = False
    _registered = False
