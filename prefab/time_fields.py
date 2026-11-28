# -*- coding: utf-8 -*-
"""Shared seconds <-> Blender-frame UI helpers for the prefab editor.

The serialized WoT prefab remains authoritative in seconds.  Frame properties are
computed views over those second values and never add frame fields to the prefab.
"""
import bpy


def scene_fps(scene=None):
    try:
        sc = scene or bpy.context.scene
        fps = float(sc.render.fps) / float(sc.render.fps_base or 1.0)
        if fps > 1.0e-9:
            return fps
    except Exception:
        pass
    return 30.0


def seconds_to_frames(seconds, min_frames=0, scene=None):
    try:
        value = int(round(float(seconds) * scene_fps(scene)))
    except Exception:
        value = 0
    return max(int(min_frames), value)


def frames_to_seconds(frames, min_seconds=0.0, scene=None):
    try:
        value = float(int(frames)) / scene_fps(scene)
    except Exception:
        value = 0.0
    return max(float(min_seconds), value)


def format_seconds(value):
    """Stable compact text for raw string-backed second fields (Animator delay)."""
    try:
        return ('%.9f' % float(value)).rstrip('0').rstrip('.') or '0'
    except Exception:
        return '0'


def float_frames_getter(seconds_attr, min_frames=0):
    def _get(self):
        try:
            seconds = getattr(self, seconds_attr)
        except Exception:
            seconds = 0.0
        return seconds_to_frames(seconds, min_frames=min_frames)
    return _get


def float_frames_setter(seconds_attr, min_seconds=0.0):
    def _set(self, value):
        setattr(self, seconds_attr, frames_to_seconds(value, min_seconds=min_seconds))
    return _set


def string_frames_getter(seconds_attr, min_frames=0):
    def _get(self):
        try:
            seconds = float(getattr(self, seconds_attr))
        except Exception:
            seconds = 0.0
        return seconds_to_frames(seconds, min_frames=min_frames)
    return _get


def string_frames_setter(seconds_attr, min_seconds=0.0):
    def _set(self, value):
        setattr(self, seconds_attr, format_seconds(frames_to_seconds(value, min_seconds=min_seconds)))
    return _set


def draw_seconds_frames(layout, data, seconds_prop, frames_prop, label='Time'):
    """Draw both units side-by-side without changing the serialized representation."""
    row = layout.row(align=True)
    row.prop(data, seconds_prop, text='%s (s)' % label)
    row.prop(data, frames_prop, text='Frames')
    return row


def seconds_frames_text(seconds, precision=3, scene=None):
    try:
        sec = float(seconds)
    except Exception:
        sec = 0.0
    frames = seconds_to_frames(sec, scene=scene)
    return ('%%.%dfs / %%df' % int(precision)) % (sec, frames)
