# -*- coding: utf-8 -*-
"""Graphical multi-variant waveform editor for prefab Wwise Events.

v1.27 reliable button action dispatch:
- one Event may contain N random audio variants
- up to four variant rows are visible; mouse wheel scrolls larger lists
- selected variant has a yellow border and owns the trim handles
- + imports a new audio variant, - removes the selected variant
- Output Size is independent from trim IN/OUT
- yellow trim handles use a fixed SOURCE timeline and never move when Output Size changes
- yellow trim may extend past the real source end into a SILENCE tail
- green Output Size may be shorter OR longer than the source; longer values stretch the audio
- green has a finite physical stop slightly before the right edge (no asymptotic value explosion)
- mouse and keyboard buttons show a visible pressed state
- queued button actions reliably execute after the press animation
- trim never changes playback rate
"""
from __future__ import annotations
import re
import math

import os
import json
import time
import traceback
import copy
import hashlib
import tempfile
import wave


import bpy
import blf
import gpu
from gpu_extras.batch import batch_for_shader

from .audio_edit import edit_settings, variant_waveform_envelope, bake_variant_audio
from .hirc_preview import render_preview_wav
from .project import (load_project, save_project, variants_from_record, selected_variant_index, ensure_hirc_graph, propagate_hirc_graph, bank_graph_from_project, apply_bank_graph)
from .hirc_graph import HIRC_TYPE_INFO, DIRECT_AUDIO_CONTAINER_TYPES, create_default_event_graph, create_preset_event_graph, EVENT_GRAPH_PRESETS, remove_graph_object, add_graph_object, default_object, default_node, remove_variant_sound, link_existing_sound_to_target
from .hirc_graph import action_target_types, action_owns_playback, hirc_reference_edges, BUS_TARGET_TYPES
from .wwise_offline_core import fnv1_32
from .prefab_bridge import ensure_editable_variants

_ACTIVE_EDITOR = None
# Transient handoff for Blender's file browser; never commit before APPLY.
_REPLACE_SESSIONS = {}


def shutdown_editor():
    """Release UI resources; the modal callback exits on its next event."""
    editor = _ACTIVE_EDITOR
    if editor is not None:
        editor._cleanup(bpy.context)


_FONT = 0
_UI_FONT_SCALE = 1.0
_SHADER = None
_VISIBLE_ROWS = 4
_GREEN_MAX_RATIO = 0.970
_GREEN_MAX_MULTIPLIER = 20.0
_BUTTON_PRESS_SECONDS = 0.14
_GRAPH_NODE_GAP = 8.0
_GRAPH_ACTION_KINDS = ('PLAY','STOP','PAUSE','RESUME','MUTE','UNMUTE','SET_VOLUME','RESET_VOLUME','SET_PITCH','RESET_PITCH','SET_LPF','RESET_LPF','SET_HPF','SET_STATE','SET_SWITCH','SET_RTPC','PLAY_EVENT','SET_FX','BYPASS_FX')
# HIRC objects in the right-hand Shared / Output / FX column do not own media.
# AUDIO can still be useful for them as a reverse-link manager: + selects an
# already existing Sound and points that Sound at the selected shared resource.
_SHARED_SOUND_LINK_TYPES = frozenset((8, 14, 16, 17, 18))


def _shader():
    global _SHADER
    if _SHADER is None:
        _SHADER = gpu.shader.from_builtin('UNIFORM_COLOR')
    return _SHADER


def _fps(context):
    try:
        return float(context.scene.render.fps) / float(context.scene.render.fps_base or 1.0)
    except Exception:
        return 24.0


def _text(x, y, text, size=13, color=(0.88, 0.88, 0.88, 1.0)):
    size=max(6.0,float(size)*_UI_FONT_SCALE)
    try:
        blf.size(_FONT, float(size))
    except TypeError:
        blf.size(_FONT, int(size), 72)
    blf.color(_FONT, *color)
    blf.position(_FONT, float(x), float(y), 0.0)
    blf.draw(_FONT, str(text))


def _dims(text, size=13):
    size=max(6.0,float(size)*_UI_FONT_SCALE)
    try:
        blf.size(_FONT, float(size))
    except TypeError:
        blf.size(_FONT, int(size), 72)
    return blf.dimensions(_FONT, str(text))


def _fit_text(text, max_width, size=13):
    """Ellipsize *text* to a pixel width instead of a guessed character count."""
    text = str(text or '')
    max_width = max(0.0, float(max_width or 0.0))
    if max_width <= 2.0:
        return ''
    if _dims(text, size)[0] <= max_width:
        return text
    ell = '…'
    if _dims(ell, size)[0] > max_width:
        return ''
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _dims(text[:mid] + ell, size)[0] <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ell


def _fit_font_and_text(text, max_width, preferred=11, minimum=8):
    """Return (text, font_size) that fits a compact button/control."""
    for size in range(int(preferred), int(minimum) - 1, -1):
        if _dims(text, size)[0] <= max_width:
            return str(text), size
    return _fit_text(text, max_width, minimum), int(minimum)


def _text_centered(x0, y0, x1, y1, text, size=13, color=(0.88, 0.88, 0.88, 1.0)):
    text,size=_fit_font_and_text(text,max(0,x1-x0-6),size,min(8,size))
    tw, th = _dims(text, size)
    _text(x0 + ((x1 - x0) - tw) * 0.5, y0 + ((y1 - y0) - th) * 0.5 + 2.0, text, size, color)


def _rect(x0, y0, x1, y1, color):
    sh = _shader()
    batch = batch_for_shader(
        sh, 'TRIS',
        {'pos': ((x0, y0), (x1, y0), (x1, y1), (x0, y1))},
        indices=((0, 1, 2), (0, 2, 3)),
    )
    sh.bind(); sh.uniform_float('color', color); batch.draw(sh)


def _lines(coords, color, width=1.0):
    if not coords:
        return
    sh = _shader(); batch = batch_for_shader(sh, 'LINES', {'pos': coords})
    sh.bind(); sh.uniform_float('color', color)
    try: gpu.state.line_width_set(float(width))
    except Exception: pass
    batch.draw(sh)


def _line(x0, y0, x1, y1, color, width=1.0):
    _lines(((x0, y0), (x1, y1)), color, width)


def _inside(mx, my, rect):
    x0, y0, x1, y1 = rect
    return x0 <= mx <= x1 and y0 <= my <= y1


def _rect_intersection(a, b):
    x0=max(float(a[0]),float(b[0])); y0=max(float(a[1]),float(b[1]))
    x1=min(float(a[2]),float(b[2])); y1=min(float(a[3]),float(b[3]))
    if x1 <= x0 or y1 <= y0:
        return None
    return (x0,y0,x1,y1)


def _clamp(v, a, b):
    return max(a, min(b, v))


def _root_col(context):
    try:
        from ..prefab.resource import root_from_object, resource_from_object
        root = root_from_object(context.active_object)
        return root, resource_from_object(root) if root else None
    except Exception:
        return None, None


def _max_green_target_for_duration(duration):
    """Generous but finite maximum output duration.

    The UI stop is slightly before the right edge. Twenty times source length is
    intentionally large for SFX editing while preventing the old asymptotic
    millions-of-seconds explosion. Very short clips still get at least 10 s.
    """
    d = max(1e-6, float(duration or 0.0))
    return max(d * _GREEN_MAX_MULTIPLIER, d + 10.0, 10.0)


def _state_from_variant(variant, bins=1100, source=None, env=None):
    v = dict(variant or {})
    pending = env is None
    if pending: env = {'duration': 0.0, 'mins': [], 'maxs': []}
    duration = max(0.0, float(env.get('duration') or 0.0))
    e = edit_settings(v)
    trim_in = max(0.0, float(e.get('trim_in', 0.0) or 0.0))
    raw_out = float(e.get('trim_out', 0.0) or 0.0)
    trim_out = raw_out if raw_out > 0.0 else duration
    trim_out = max(trim_in, trim_out)
    target = float(e.get('target_duration', 0.0) or 0.0)
    if target <= 0.0:
        # Migrate old tape-style speed into green size, otherwise keep source size.
        legacy_speed = max(0.05, float(e.get('speed', 1.0) or 1.0))
        target = duration / legacy_speed if abs(legacy_speed - 1.0) > 1e-9 else duration
    if target <= 0.0:
        target = duration
    # Recover gracefully from v1.25 projects where the asymptotic green mapping
    # could save absurd values at the last pixel.
    target = min(target, _max_green_target_for_duration(duration))
    # Fixed SOURCE edit/display horizon. Yellow remains independent from green.
    silence_tail = max(1.0, duration * 0.35)
    axis_max = max(duration + silence_tail, trim_out * 1.05, 1.0)
    return {
        'variant': v,
        'source': source,
        'wave_pending': pending,
        'env': env,
        'duration': duration,
        'trim_in': trim_in,
        'trim_out': trim_out,
        'target_duration': max(0.0, target),
        'axis_max': axis_max,
        'initial_timing': (trim_in, trim_out, max(0.0, target)),
    }


def _settings_for_state(state):
    e = dict(edit_settings(state['variant']))
    if state.get('wave_pending') or state.get('wave_error'):
        return e
    timing = tuple(float(state[k]) for k in ('trim_in','trim_out','target_duration'))
    if timing == state.get('initial_timing'):
        return e
    e['trim_in'] = max(0.0, float(state['trim_in']))
    e['trim_out'] = max(e['trim_in'], float(state['trim_out']))
    # Always persist the green size explicitly. It is independent from trim and
    # must never be recomputed from the selected yellow interval.
    e['target_duration'] = max(0.0, float(state['target_duration']))
    e['speed'] = 1.0
    return e


class WOT_SOUND_OT_edit_audio(bpy.types.Operator):
    bl_idname = 'wot_sound.edit_audio'
    bl_label = 'Wwise Audio Waveform Editor'
    bl_description = 'Edit the Sound audio owned by the selected Wwise playback node'
    bl_options = {'REGISTER', 'UNDO', 'BLOCKING'}

    event_name: bpy.props.StringProperty(options={'HIDDEN'})
    collection_name: bpy.props.StringProperty(options={'HIDDEN'})
    editor_scope: bpy.props.EnumProperty(items=(('EVENT','Event',''),('BANK','Bank / Pro','')),default='EVENT',options={'HIDDEN'})
    initial_audio_target_hirc_id: bpy.props.IntProperty(default=0,options={'HIDDEN'})
    root_object_name: bpy.props.StringProperty(default='',options={'HIDDEN'})
    emitter_uuid: bpy.props.StringProperty(default='',options={'HIDDEN'})
    resume_token: bpy.props.StringProperty(default='',options={'HIDDEN'})
    start_tab: bpy.props.EnumProperty(items=(('AUDIO','Audio',''),('HIRC','HIRC Graph','')),default='HIRC',options={'HIDDEN'})

    _handler = None
    _lifetime_timer = None
    _owner_wm = None
    _owner_window = None
    _owner_screen = None
    _closed = True
    _preview_handle = None
    _area = None
    _window_region = None
    _space = None
    _prev_show_region_ui = None
    _collection = None
    _states = None
    _selected = -1
    _scroll = 0
    _panel_pos = None
    _panel_size_override = None
    _resize_anchor = (0.0, 0.0)
    _resize_origin = (0.0, 0.0)
    _resize_origin_pos = (0.0, 0.0)
    _resize_mode = ''
    _drag = None
    _drag_anchor = (0.0, 0.0)
    _drag_origin = (0.0, 0.0)
    _row_rects = None
    _pressed_button = None
    _press_timer = None
    _pending_action = None
    _press_until = 0.0
    _tab = 'AUDIO'
    _graph = None
    _graph_selected = -1
    _graph_scroll = 0
    _graph_row_rects = None
    _graph_dirty = False
    _graph_view = 'CANVAS'
    _graph_edit_backup = None
    _graph_edit_index = -1
    _graph_dirty_before_edit = False
    _graph_controls = None
    _graph_node_rects = None
    _graph_node_columns = None
    _graph_node_raw_rects = None
    _graph_body_clip = None
    _graph_palette_rects = None
    _graph_inspector_scroll = 0
    _graph_drag_control = None
    _graph_text_control = None
    _graph_text_buffer = ''
    _graph_rebuild_confirm = False
    _graph_preset_selected = 'RANDOM'
    _graph_preset_3d = None
    _graph_preset_rects = None
    _graph_scroll_max = 0.0
    _graph_show_full = False
    _audio_filter_media_ids = None
    _audio_filter_sound_ids = None
    _audio_filter_indices = None
    _audio_filter_label = ''
    _audio_sound_controls = None
    _audio_sound_drag_control = None
    _audio_props_scroll = 0.0
    _audio_props_scroll_max = 0.0
    _audio_target_container_id = 0
    _audio_target_resource_id = 0
    _audio_link_target_id = 0
    _audio_sound_name_rect = None
    _audio_link_picker = False
    _audio_link_query = ''
    _audio_link_rects = None
    _audio_link_scroll = 0
    _audio_link_scroll_max = 0
    _bank_old_event_names = None

    def _selected_state(self):
        if not self._states or self._selected < 0 or self._selected >= len(self._states):
            return None
        return self._states[self._selected]

    def _is_bank_mode(self):
        return str(getattr(self, 'editor_scope', 'EVENT') or 'EVENT').upper() == 'BANK'

    def _graph_event_name_for_object(self, obj=None):
        obj = obj or self._selected_graph_object()
        if obj is None:
            return ''
        oid = int(obj.get('object_id',0) or 0) & 0xffffffff
        if int(obj.get('type_id',0)) == 4:
            # Bank/Pro graphs keep the real project Event name in event_names.
            # Imported HIRC itself has no string name and otherwise falls back to
            # a technical label (`Event <id>`), which cannot be used to open the
            # Event editor or resolve the Prefab Sound3D Event.
            real = ((self._graph or {}).get('event_names') or {}).get(str(oid))
            return str(real or obj.get('name') or '')
        owners = ((self._graph or {}).get('object_owners') or {}).get(str(oid), [])
        if owners:
            return str(owners[0])
        if self._is_bank_mode():
            objs=self._graph_objects(); by_id=self._by_id()
            def reaches(root_id):
                seen=set(); stack=[int(root_id)&0xffffffff]
                while stack:
                    cur_id=stack.pop()
                    if not cur_id or cur_id in seen: continue
                    seen.add(cur_id)
                    if cur_id==oid: return True
                    cur=by_id.get(cur_id)
                    if cur is None: continue
                    tid=int(cur.get('type_id',0)); p=cur.get('params') or {}
                    if tid==4: stack.extend(int(x)&0xffffffff for x in (p.get('actions') or []))
                    elif tid==3:
                        target=int(p.get('target_id',0) or 0)&0xffffffff
                        if target: stack.append(target)
                    else:
                        stack.extend(int(x)&0xffffffff for x in (p.get('children') or []))
                        stack.extend(int(x.get('object_id',0))&0xffffffff for x in objs if self._graph_parent_id(x)==cur_id)
                return False
            for ev in objs:
                if int(ev.get('type_id',0))==4 and reaches(ev.get('object_id',0)):
                    return str(ev.get('name') or '')
        return str(self.event_name or '')

    def _prefab_root(self):
        if not self.root_object_name:
            return None
        return bpy.data.objects.get(self.root_object_name)

    def _prefab_emitter_volume(self):
        root=self._prefab_root()
        if root is None or self._is_bank_mode(): return None
        try:
            from .prefab_bridge import prefab_emitter_volume
            return prefab_emitter_volume(root,self.event_name,self.emitter_uuid)
        except Exception:
            return None

    def _set_prefab_emitter_volume(self, value):
        root=self._prefab_root()
        if root is None or self._is_bank_mode(): return
        try:
            from .prefab_bridge import set_prefab_emitter_volume
            set_prefab_emitter_volume(root,self.event_name,self.emitter_uuid,float(value))
        except Exception:
            traceback.print_exc()

    def _min_time(self, context):
        return 1.0 / max(1.0, _fps(context))

    def _refresh_window_region(self):
        try:
            r = next((r for r in self._area.regions if r.type == 'WINDOW'), None)
            if r is not None: self._window_region = r
        except Exception: pass
        return self._window_region

    def _window_xy(self, event):
        r = self._refresh_window_region()
        return float(event.mouse_x - r.x), float(event.mouse_y - r.y)

    def _panel_size(self):
        r = self._refresh_window_region()
        rw = max(320.0, float(getattr(r, 'width', 320.0)))
        rh = max(260.0, float(getattr(r, 'height', 260.0)))
        max_w = max(300.0, rw - 16.0)
        max_h = max(240.0, rh - 16.0)

        # Default to the available viewport rather than a hard desktop-sized
        # minimum.  This is important on 1366x768 displays and on split Blender
        # workspaces where the VIEW_3D area can be much smaller than the monitor.
        auto_w = min(1180.0, max_w)
        auto_h = min(760.0, max_h)
        if self._panel_size_override is None:
            return auto_w, auto_h

        try:
            ow, oh = self._panel_size_override
        except Exception:
            return auto_w, auto_h
        # The content now reflows and scrolls, so the floating editor may be
        # made substantially smaller than the old desktop-oriented minimum.
        min_w = min(430.0, max_w)
        min_h = min(380.0, max_h)
        return _clamp(float(ow), min_w, max_w), _clamp(float(oh), min_h, max_h)

    def _ensure_panel_pos(self):
        r = self._refresh_window_region(); w, h = self._panel_size()
        rw, rh = float(r.width), float(r.height)
        if self._panel_pos is None:
            self._panel_pos = ((rw - w) * 0.5, (rh - h) * 0.5)
        x, y = self._panel_pos
        self._panel_pos = (_clamp(x, 8.0, max(8.0, rw - w - 8.0)), _clamp(y, 8.0, max(8.0, rh - h - 8.0)))

    def _geometry(self):
        self._ensure_panel_pos(); pw, ph = self._panel_size(); px0, py0 = self._panel_pos
        px1, py1 = px0 + pw, py0 + ph
        compact_w = pw < 900.0
        narrow_w = pw < 720.0
        compact_h = ph < 620.0
        margin = 14.0 if narrow_w else (28.0 if compact_w else 44.0)
        header_h = 40.0 if compact_h else 48.0
        header = (px0, py1 - header_h, px1, py1)
        tab_y1 = py1 - header_h - 5.0
        tab_y0 = tab_y1 - (23.0 if compact_h else 28.0)
        tab_audio=(px0+margin,tab_y0,px0+margin+(108.0 if compact_w else 130.0),tab_y1)
        tab_hirc=(tab_audio[2]+7.0,tab_y0,tab_audio[2]+7.0+(132.0 if compact_w else 168.0),tab_y1)

        content_x0, content_x1 = px0 + margin, px1 - margin
        content_w = max(220.0, content_x1 - content_x0)

        # AUDIO toolbar lives on its own row.  The SOUNDS caption is below the
        # toolbar, never under it (the previous layout caused the overlap seen
        # on 1366x768 / manually narrowed panels).
        button_y1 = tab_y0 - 4.0
        button_y0 = button_y1 - (25.0 if compact_h else 29.0)
        del_w = 26.0
        bgap = 5.0
        list_toolbar_w = content_w if narrow_w else max(180.0, content_w * 0.62)
        pair_w = max(110.0, list_toolbar_w - del_w - bgap * 2.0)
        new_w = max(66.0, pair_w * 0.44)
        existing_w = max(74.0, pair_w - new_w)
        bx = content_x0 + list_toolbar_w
        del_btn=(bx-del_w,button_y0,bx,button_y1); bx=del_btn[0]-bgap
        add_existing_btn=(bx-existing_w,button_y0,bx,button_y1); bx=add_existing_btn[0]-bgap
        add_new_btn=(max(content_x0,bx-new_w),button_y0,bx,button_y1)
        audio_header_y = button_y0 - (16.0 if compact_h else 18.0)

        # Bottom transport/output controls reserve their own area.
        buttons_y0,buttons_y1=py0+20.0,py0+(49.0 if compact_h else 58.0)
        size=(content_x0,py0+(65.0 if compact_h else 76.0),content_x1,py0+(87.0 if compact_h else 101.0))
        body_bottom = size[3] + (23.0 if compact_h else 31.0)
        body_top = audio_header_y - 8.0

        if narrow_w:
            # On narrow windows stack waveform list and Sound Settings.  This
            # gives both panes the full width and prevents label/value overlap.
            total_body=max(110.0,body_top-body_bottom)
            gap_stack=8.0
            list_h=max(70.0,total_body*0.50)
            props_h=max(64.0,total_body-list_h-gap_stack)
            if list_h+props_h+gap_stack>total_body:
                over=list_h+props_h+gap_stack-total_body
                props_h=max(54.0,props_h-over)
            list_x0,list_x1=content_x0,content_x1
            list_y1=body_top
            list_y0=max(body_bottom+props_h+gap_stack,list_y1-list_h)
            audio_props=(content_x0,body_bottom,content_x1,max(body_bottom+54.0,list_y0-gap_stack))
        else:
            split_gap = 10.0 if compact_w else 16.0
            min_list_w = 250.0 if compact_w else 320.0
            wanted_props = _clamp(pw * 0.31, 220.0 if compact_w else 300.0, 360.0 if compact_w else 390.0)
            props_w = min(wanted_props, max(190.0, content_w - min_list_w - split_gap))
            list_x0, list_x1 = content_x0, content_x1 - props_w - split_gap
            props_x0, props_x1 = list_x1 + split_gap, content_x1
            list_y0=body_bottom
            list_y1=body_top
            audio_props=(props_x0,list_y0,props_x1,list_y1)

        if list_y1 < list_y0 + 44.0:
            list_y1 = list_y0 + 44.0
        gap = 5.0 if compact_h else 8.0
        row_min = 44.0 if compact_h else 62.0
        available_rows_h = max(row_min, list_y1 - list_y0)
        state_count = len(self._states or []) if self._states else 1
        capacity = max(1, int((available_rows_h + gap) / (row_min + gap)))
        visible = max(1, min(_VISIBLE_ROWS, state_count, capacity))
        row_h = min(104.0, max(40.0, (available_rows_h - gap * (visible - 1)) / float(visible)))
        rows = []; y = list_y1
        for i in range(visible):
            rows.append((list_x0, y - row_h, list_x1, y)); y -= row_h + gap

        # Existing-Sound picker uses the whole authoring body so it can remain
        # usable even when either the list or properties pane is tiny.
        picker_rect=(content_x0,body_bottom,content_x1,body_top)
        audio_clear_filter=(0.0,0.0,0.0,0.0)

        inner_w=max(220.0,px1-px0-2.0*margin)
        nominal=[108.0,148.0,106.0,106.0]
        gaps=7.0*3.0
        scale=min(1.0,max(0.54,(inner_w-gaps)/sum(nominal)))
        play_w,natural_w,cancel_w,apply_w=[x*scale for x in nominal]
        apply=(px1-margin-apply_w,buttons_y0,px1-margin,buttons_y1)
        cancel=(apply[0]-7.0-cancel_w,buttons_y0,apply[0]-7.0,buttons_y1)
        natural=(cancel[0]-7.0-natural_w,buttons_y0,cancel[0]-7.0,buttons_y1)
        play=(px0+margin,buttons_y0,px0+margin+play_w,buttons_y1)

        # SOUND GRAPH controls also contract with the floating window.
        if self._graph_view=='REBUILD_CONFIRM':
            # Give the preset picker the whole graph area, especially when the
            # floating editor is resized small. Its OK/BACK row stays below.
            graph_canvas=(px0+margin*0.65,py0+(104.0 if compact_h else 128.0),px1-margin*0.65,tab_y0-12.0)
        elif self._graph_view=='INSPECTOR':
            graph_canvas=(px0+margin*0.45,py0+(101.0 if compact_h else 126.0),px1-margin*0.45,tab_y0-8.0)
        else:
            graph_canvas=(px0+margin*0.65,py0+(118.0 if compact_h else 150.0),px1-margin*0.65,tab_y0-42.0)
        bx=px0+margin; by0=py0+(64.0 if compact_h else 84.0); by1=by0+(27.0 if compact_h else 34.0)
        graph_inner=max(220.0,px1-px0-2.0*margin)
        gw=[105.0,126.0,88.0,166.0]; gg=7.0*3.0
        gs=min(1.0,max(0.50,(graph_inner-gg)/sum(gw)))
        graph_add=(bx,by0,bx+gw[0]*gs,by1); bx=graph_add[2]+7.0
        graph_edit=(bx,by0,bx+gw[1]*gs,by1); bx=graph_edit[2]+7.0
        graph_del=(bx,by0,bx+gw[2]*gs,by1); bx=graph_del[2]+7.0
        graph_audio=(bx,by0,min(px1-margin,bx+gw[3]*gs),by1)
        graph_reset=(px0+margin,py0+20.0,min(px0+margin+220.0*gs,px1-margin-190.0),py0+(49.0 if compact_h else 58.0))
        graph_full=(graph_canvas[2]-126.0,graph_canvas[3]-35.0,graph_canvas[2]-7.0,graph_canvas[3]-19.0)
        graph_back=(px0+margin,by0,px0+margin+92.0*gs,by1)
        graph_discard=(px1-margin-238.0*gs,by0,px1-margin-126.0*gs,by1)
        graph_save=(px1-margin-118.0*gs,by0,px1-margin,by1)
        graph_confirm_cancel=(px1-margin-246.0*gs,by0,px1-margin-126.0*gs,by1)
        graph_confirm_ok=(px1-margin-118.0*gs,by0,px1-margin,by1)

        # Both bottom corners resize like normal floating-window corners.
        resize_grip_br=(px1-22.0,py0,px1,py0+22.0)
        resize_grip_bl=(px0,py0,px0+22.0,py0+22.0)
        return {
            'panel':(px0,py0,px1,py1),'header':header,'tab_audio':tab_audio,'tab_hirc':tab_hirc,
            'list':(list_x0,list_y0,list_x1,list_y1),'rows':rows,'add_new':add_new_btn,'add_existing':add_existing_btn,'del':del_btn,'size':size,
            'audio_props':audio_props,'audio_picker':picker_rect,'audio_header_y':audio_header_y,'audio_clear_filter':audio_clear_filter,
            'play':play,'natural':natural,'cancel':cancel,'apply':apply,
            'graph_canvas':graph_canvas,'graph_add':graph_add,'graph_edit':graph_edit,'graph_del':graph_del,
            'graph_audio':graph_audio,'graph_reset':graph_reset,'graph_full':graph_full,
            'graph_back':graph_back,'graph_discard':graph_discard,'graph_save':graph_save,
            'graph_confirm_cancel':graph_confirm_cancel,'graph_confirm_ok':graph_confirm_ok,
            'resize_grip':resize_grip_br,'resize_grip_br':resize_grip_br,'resize_grip_bl':resize_grip_bl,
            'compact_w':compact_w,'narrow_w':narrow_w,'compact_h':compact_h,
        }

    def _graph_objects(self):
        return (self._graph or {}).get('objects') or []

    def _draw_index(self):
        # One index per frame. Never keep stale indices across graph edits.
        self._frame_index={}; self._frame_parents={}; self._frame_memo={'by_id':{}}
        for i,o in enumerate(self._graph_objects()):
            oid=int(o.get('object_id',0))&0xffffffff
            self._frame_index.setdefault(oid,(i,o));self._frame_memo['by_id'][oid]=o
            self._frame_parents.setdefault(self._graph_parent_id(o),[]).append(oid)

    def _by_id(self):
        if getattr(self,'_frame_index',None) is not None:
            if 'by_id' not in self._frame_memo:self._frame_memo['by_id']={k:v[1] for k,v in self._frame_index.items()}
            return self._frame_memo['by_id']
        return {int(o.get('object_id',0))&0xffffffff:o for o in self._graph_objects()}

    def _child_ids(self,oid):
        if getattr(self,'_frame_parents',None) is not None:return self._frame_parents.get(oid,[])
        return [int(o.get('object_id',0))&0xffffffff for o in self._graph_objects() if self._graph_parent_id(o)==oid]

    def _graph_object_by_id(self, object_id):
        oid=int(object_id or 0) & 0xffffffff
        if getattr(self,'_frame_index',None) is not None:return self._frame_index.get(oid,(-1,None))
        for i,o in enumerate(self._graph_objects()):
            if (int(o.get('object_id',0)) & 0xffffffff)==oid:
                return i,o
        return -1,None

    def _graph_object_label(self, obj, with_type=True):
        if not obj:
            return 'None'
        tid=int(obj.get('type_id',0)); name=str(obj.get('name') or HIRC_TYPE_INFO.get(tid,('Object',''))[0])
        if with_type:
            return '%s  ·  %s' % (name,HIRC_TYPE_INFO.get(tid,('HIRC',''))[0])
        return name

    def _graph_object_options(self, types=None, include_none=True, exclude_id=0):
        types=set(types or []) if types else None
        out=[(0,'None')] if include_none else []
        for o in self._graph_objects():
            tid=int(o.get('type_id',0)); oid=int(o.get('object_id',0)) & 0xffffffff
            if oid==int(exclude_id or 0):
                continue
            if types is not None and tid not in types:
                continue
            out.append((oid,self._graph_object_label(o,False)))
        return out

    def _bank_action_catalog(self):
        # Read-only bank context. Never insert a foreign Sound into this Event:
        # the existing target ID, not a duplicate object or WEM, is the link.
        bank=getattr(self,'_action_bank_context',{}) or {}
        by_id={int(o.get('object_id',0))&0xffffffff:o for o in bank.get('objects',[])}
        if not self._is_bank_mode():
            root=int((self._graph or {}).get('root_event_id',0) or 0)&0xffffffff
            # Drop stale local Action/Event data from the snapshot after edits.
            for oid in getattr(self,'_action_initial_ids',set()):
                if oid==root or len((bank.get('object_owners') or {}).get(str(oid),[]))<=1:
                    by_id.pop(oid,None)
        else:
            by_id.clear()
        by_id.update({int(o.get('object_id',0))&0xffffffff:o for o in self._graph_objects()})
        return by_id

    def _bank_playback_owners(self, by_id):
        # Ownership labels follow PLAY paths only, not Pause/Stop references.
        owners={}; children={}
        for oid,o in by_id.items():
            pid=self._graph_parent_id(o)
            if pid: children.setdefault(pid,[]).append(oid)
        for eid,ev in by_id.items():
            if int(ev.get('type_id',0))!=4: continue
            name=((getattr(self,'_action_bank_context',{}) or {}).get('event_names') or {}).get(str(eid)) or ev.get('name') or str(eid)
            if self._is_bank_mode(): name=ev.get('name') or name
            stack=[eid]; seen=set()
            while stack:
                oid=int(stack.pop() or 0)&0xffffffff
                if not oid or oid in seen or oid not in by_id: continue
                seen.add(oid); o=by_id[oid]; tid=int(o.get('type_id',0)); p=o.get('params') or {}
                if tid==4: stack.extend(p.get('actions') or [])
                elif tid==3:
                    if action_owns_playback(o): stack.append(p.get('target_id',0))
                else:
                    owners.setdefault(oid,[]).append(str(name))
                    stack.extend(p.get('children') or []); stack.extend(children.get(oid,[]))
        return owners

    def _bank_reference_signature(self):
        memo=getattr(self,'_frame_memo',None)
        if memo is not None and 'reference_signature' in memo:return memo['reference_signature']
        result=self._bank_reference_signature_impl()
        if memo is not None:memo['reference_signature']=result
        return result

    def _bank_reference_signature_impl(self):
        # Only link topology and display metadata affect this cache. Do not
        # stringify PCM/plugin blobs or rebuild bank-wide lists on every draw.
        return (id(getattr(self,'_action_bank_context',None)),self._is_bank_mode(),tuple(
            (int(o.get('object_id',0)),int(o.get('type_id',0)),str(o.get('name') or ''),
             str(o.get('role') or ''),tuple(hirc_reference_edges(o)),
             action_owns_playback(o) if int(o.get('type_id',0))==3 else False)
            for o in self._graph_objects()))

    def _bank_reference_context(self):
        signature=self._bank_reference_signature()
        if getattr(self,'_bank_ref_signature',None)!=signature:
            catalog=self._bank_action_catalog(); owners=self._bank_playback_owners(catalog)
            self._bank_ref_signature=signature; self._bank_ref_context=(catalog,owners)
            self._bank_ref_options_cache={}
        return self._bank_ref_context

    def _bank_reference_options(self, types, current=0, exclude_id=0):
        catalog,owners=self._bank_reference_context()
        cache_key=(frozenset(types or []),int(current or 0)&0xffffffff,int(exclude_id or 0)&0xffffffff)
        cached=self._bank_ref_options_cache.get(cache_key)
        if cached is not None: return cached
        local={int(o.get('object_id',0))&0xffffffff for o in self._graph_objects()}
        event_names=(getattr(self,'_action_bank_context',{}) or {}).get('event_names') or {}
        object_owners=(getattr(self,'_action_bank_context',{}) or {}).get('object_owners') or {}
        out=[(0,'None')]; types=set(types or [])
        for oid,o in catalog.items():
            if oid==int(exclude_id or 0) or int(o.get('type_id',0)) not in types: continue
            names=owners.get(oid,[]) or object_owners.get(str(oid),[])
            if int(o.get('type_id',0))==4:
                label=str((o.get('name') if self._is_bank_mode() else event_names.get(str(oid))) or o.get('name') or oid)
            else:
                label=self._graph_object_label(o,False)
                if oid not in local and names: label=' / '.join(names)+' > '+label
                elif oid not in local: label='Bank > '+label
            out.append((oid,'%s [%u]'%(label,oid)))
        out[1:]=sorted(out[1:],key=lambda v:(v[0] not in local,v[1].casefold(),v[0]))
        cur=int(current or 0)&0xffffffff
        if cur and not any(v==cur for v,_ in out): out.append((cur,'Existing / unavailable [%u]'%cur))
        self._bank_ref_options_cache[cache_key]=out
        return out

    def _action_target_options(self, obj):
        p=obj.get('params') or {}; kind=str(p.get('kind','PLAY')).upper()
        types=action_target_types(kind)
        # Unknown imported actions keep their raw target, without inventing types.
        exclude=self._action_owner_event(obj.get('object_id',0)) if kind=='PLAY_EVENT' else obj.get('object_id',0)
        return self._bank_reference_options(types,p.get('target_id',0),exclude)

    def _external_control_links(self):
        if self._is_bank_mode(): return {}
        signature=(self._bank_reference_signature(),bool(self._graph_show_full))
        if getattr(self,'_action_link_signature',None)==signature: return getattr(self,'_action_link_cache',{})
        catalog,owners=self._bank_reference_context()
        local={int(o.get('object_id',0))&0xffffffff:o for o in self._graph_objects()}
        root=int((self._graph or {}).get('root_event_id',0) or 0)&0xffffffff
        event_names=(getattr(self,'_action_bank_context',{}) or {}).get('event_names') or {}
        object_owners=(getattr(self,'_action_bank_context',{}) or {}).get('object_owners') or {}
        action_owners={}
        for eid,ev in catalog.items():
            if int(ev.get('type_id',0))==4:
                for aid in (ev.get('params') or {}).get('actions',[]):
                    action_owners.setdefault(int(aid)&0xffffffff,[]).append((eid,str(event_names.get(str(eid)) or ev.get('name') or eid)))
        links={}; active_ids=self._graph_visible_object_ids()
        def add(oid,direction,text):
            row=(direction,text)
            if row not in links.setdefault(oid,[]): links[oid].append(row)
            if int((local.get(oid) or {}).get('type_id',0))==2:
                # The sound is shown as a chip in graph mode. Route its marker
                # to its visible container or direct PLAY action as well.
                pid=self._graph_parent_id(local[oid]); anchor=pid if pid in active_ids else 0
                if not anchor:
                    anchor=next((aid for aid,a in local.items() if aid in active_ids and int(a.get('type_id',0))==3 and int((a.get('params') or {}).get('target_id',0))==oid),root)
                if anchor and anchor!=oid and row not in links.setdefault(anchor,[]): links[anchor].append(row)
        def names_for(oid):
            obj=catalog.get(oid) or {}; tid=int(obj.get('type_id',0))
            if tid==4: return [str(event_names.get(str(oid)) or obj.get('name') or oid)]
            if tid==3: return [name for _,name in action_owners.get(oid,[])]
            return owners.get(oid,[]) or object_owners.get(str(oid),[])
        def label_for(oid):
            names=names_for(oid); label=self._graph_object_label(catalog.get(oid),False) if oid in catalog else 'Missing target'
            return '%s > %s [%u]'%(' / '.join(names) or 'Bank',label,oid)
        edges=set()
        for o in catalog.values(): edges.update(hirc_reference_edges(o))
        for src,dst,kind in sorted(edges):
            src_active=src in active_ids; dst_active=dst in active_ids
            if src_active and not dst_active:
                add(src,'OUT','%s: %s'%(kind,label_for(dst)))
            if dst_active and not src_active:
                add(dst,'IN','%s: %s'%(kind,label_for(src)))
            # Imported closures can contain foreign control Actions. Still
            # expose their true originating Event when not part of this root.
            if dst_active and src_active and int((catalog.get(src) or {}).get('type_id',0))==3:
                foreign=[name for eid,name in action_owners.get(src,[]) if eid!=root]
                if foreign: add(dst,'IN','%s: %s [%u]'%(kind,' / '.join(foreign),src))
        self._action_link_signature=signature; self._action_link_cache=links
        return links

    def _graph_category(self, tid):
        tid=int(tid)
        if tid==2:
            return None  # Sound lives in AUDIO; containers show compact child chips.
        if tid==4: return 0
        if tid==3: return 1
        if tid in {5,6,7,9,10,11,12,13,15}: return 2
        return 3

    def _graph_parent_id(self, obj):
        p=(obj or {}).get('params') or {}; n=p.get('node') or {}
        return int(n.get('parent_id',p.get('parent_id',0)) or 0) & 0xffffffff

    def _graph_logic_depth(self, obj):
        logic_types={5,6,7,9,10,11,12,13,15}; by_id=self._by_id()
        depth=0; cur=obj; seen=set()
        while cur is not None and depth<4:
            oid=int(cur.get('object_id',0))&0xffffffff
            if oid in seen: break
            seen.add(oid)
            pid=self._graph_parent_id(cur); parent=by_id.get(pid)
            if not parent or int(parent.get('type_id',0)) not in logic_types: break
            depth+=1; cur=parent
        return depth

    def _graph_event_path_ids(self):
        objs=self._graph_objects(); by_id=self._by_id(); root=int((self._graph or {}).get('root_event_id',0) or 0)&0xffffffff
        if not root:
            root=next((int(o.get('object_id',0))&0xffffffff for o in objs if int(o.get('type_id',0))==4),0)
        active=set(); stack=[root] if root else []
        while stack:
            oid=int(stack.pop() or 0)&0xffffffff
            if not oid or oid in active: continue
            obj=by_id.get(oid)
            if obj is None: continue
            active.add(oid); tid=int(obj.get('type_id',0)); p=obj.get('params') or {}
            if tid==4:
                stack.extend(int(x)&0xffffffff for x in p.get('actions') or [])
            elif tid==3:
                target=int(p.get('target_id',0) or 0)&0xffffffff
                if target and action_owns_playback(obj): stack.append(target)
            else:
                stack.extend(int(x)&0xffffffff for x in p.get('children') or [])
                # Some decoded node families express children only by parent_id.
                stack.extend(self._child_ids(oid))
        # Keep parent mixers for inheritance context, but DO NOT expand their
        # sibling children.  This is what removes the misleading giant branch.
        seed=list(active)
        for oid in seed:
            cur=by_id.get(oid); guard=set()
            while cur is not None:
                pid=self._graph_parent_id(cur)
                if not pid or pid in guard: break
                guard.add(pid); parent=by_id.get(pid)
                if parent is None: break
                pt=int(parent.get('type_id',0))
                if pt in {5,6,7,9,10,11,12,13}: active.add(pid); cur=parent
                else: break
        # Shared resources referenced by the active path.
        for oid in list(active):
            obj=by_id.get(oid)
            if obj is None: continue
            p=obj.get('params') or {}; n=p.get('node') or {}
            for rid in (n.get('output_bus_id',0),n.get('attenuation_id',0),p.get('override_bus_id',0),p.get('fx_id',0)):
                rid=int(rid or 0)&0xffffffff
                if rid in by_id: active.add(rid)
            slots=((n.get('fx') or {}).get('slots') or [])
            for slot in slots:
                rid=int(slot.get('fx_id',0) or 0)&0xffffffff
                if rid in by_id: active.add(rid)
        # Newly authored disconnected objects must remain visible so the user can
        # attach/configure them after ADD NODE.
        for o in objs:
            if str(o.get('role') or '').startswith('user:'):
                # Normal Event mode never turns into a second Event editor. Bank /
                # Pro mode is the place where Event roots are created/deleted.
                if int(o.get('type_id',0)) == 4:
                    continue
                active.add(int(o.get('object_id',0))&0xffffffff)
        return active

    def _graph_visible_object_ids(self):
        memo=getattr(self,'_frame_memo',None)
        if memo is not None and 'visible' in memo:return memo['visible']
        result=set(self._by_id()) if self._is_bank_mode() or self._graph_show_full else self._graph_event_path_ids()
        if memo is not None:memo['visible']=result
        return result

    def _graph_related_sound_objects(self, obj):
        memo=getattr(self,'_frame_memo',None); key=('related',id(obj))
        if memo is not None and key in memo:return memo[key]
        result=self._graph_related_sound_objects_impl(obj)
        if memo is not None:memo[key]=result
        return result

    def _graph_related_sound_objects_impl(self, obj):
        if not obj: return []
        objs=self._graph_objects(); by_id=self._by_id(); tid=int(obj.get('type_id',0)); oid=int(obj.get('object_id',0))&0xffffffff
        if tid==2: return [obj]
        # Shared resources are reverse references, not topology parents. They can
        # be attached directly to a Sound *or* to one of its playback containers.
        # In the latter case every descendant Sound is affected, so the AUDIO view
        # must show those descendants without pretending that they are children of
        # the Bus/Attenuation/FX object.
        if tid in _SHARED_SOUND_LINK_TYPES:
            refs=[]
            for candidate in objs:
                ctid=int(candidate.get('type_id',0) or 0)
                if ctid not in ({2} | set(DIRECT_AUDIO_CONTAINER_TYPES)):
                    continue
                n=((candidate.get('params') or {}).get('node') or {})
                matched=False
                if tid==14:
                    matched=(int(n.get('attenuation_id',0) or 0)&0xffffffff)==oid
                elif tid in (8,18):
                    matched=(int(n.get('output_bus_id',0) or 0)&0xffffffff)==oid
                elif tid in (16,17):
                    slots=((n.get('fx') or {}).get('slots') or [])
                    matched=any((int(x.get('fx_id',0) or 0)&0xffffffff)==oid for x in slots)
                if matched:
                    refs.append(candidate)
            found=[]; used=set()
            for ref in refs:
                affected=[ref] if int(ref.get('type_id',0) or 0)==2 else self._graph_related_sound_objects(ref)
                for sound in affected:
                    sid=int(sound.get('object_id',0) or 0)&0xffffffff
                    if sid and sid not in used:
                        used.add(sid); found.append(sound)
            return found
        # Event -> Actions -> targets, Action -> target, containers -> descendants.
        starts=[]
        if tid==4:
            for aid in (obj.get('params') or {}).get('actions') or []:
                a=by_id.get(int(aid)&0xffffffff)
                if a: starts.append(a)
        elif tid==3:
            t=by_id.get(int((obj.get('params') or {}).get('target_id',0))&0xffffffff)
            if t: starts.append(t)
        else:
            starts=[obj]
        out=[]; seen=set(); stack=list(starts)
        while stack:
            cur=stack.pop(); cid=int(cur.get('object_id',0))&0xffffffff
            if not cid or cid in seen: continue
            seen.add(cid); ctid=int(cur.get('type_id',0)); cp=cur.get('params') or {}
            if ctid==2:
                out.append(cur); continue
            child_ids=[]
            if ctid==4:
                child_ids.extend(int(x)&0xffffffff for x in cp.get('actions') or [])
            elif ctid==3:
                target=int(cp.get('target_id',0) or 0)&0xffffffff
                if target: child_ids.append(target)
            else:
                child_ids.extend(int(x)&0xffffffff for x in (cp.get('children') or []))
                # Parent references are authoritative for many imported node families.
                child_ids += self._child_ids(cid)
            for child_id in reversed(child_ids):
                ch=by_id.get(child_id)
                if ch is not None: stack.append(ch)
        # deterministic, unique order
        uniq=[]; used=set()
        for o in out:
            sid=int(o.get('object_id',0))&0xffffffff
            if sid not in used: used.add(sid); uniq.append(o)
        return uniq

    def _graph_context_sound_objects(self, obj):
        related=self._graph_related_sound_objects(obj)
        if self._graph_show_full: return related
        root=int((self._graph or {}).get('root_event_id',0) or 0)&0xffffffff; _,event=self._graph_object_by_id(root)
        if event is None: return related
        active={int(o.get('object_id',0))&0xffffffff for o in self._graph_related_sound_objects(event)}
        return [o for o in related if (int(o.get('object_id',0))&0xffffffff) in active]

    def _graph_sound_media_ids(self, obj):
        out=[]
        for s in self._graph_context_sound_objects(obj):
            mid=int((s.get('params') or {}).get('media_id',0) or 0)&0xffffffff
            if mid and mid not in out: out.append(mid)
        return out

    def _graph_resource_usage_count(self, obj):
        return len(self._graph_context_sound_objects(obj))

    def _graph_selection_explainer(self, obj):
        if not obj: return 'Select a node. Blue = Event trigger/play path; gray = contains; green = output/FX.'
        tid=int(obj.get('type_id',0)); p=obj.get('params') or {}; name=self._graph_object_label(obj,False)
        if tid==4:
            return 'Event = the callable root for this whole sound event; it triggers %d Action(s).' % len(p.get('actions') or [])
        if tid==3:
            target=self._graph_object_by_id(p.get('target_id',0))[1]
            return 'Action = Event command/reference. AUDIO follows the Action target and shows the CAkSound objects that command reaches. %s → %s.' % (str(p.get('kind','PLAY')).replace('_',' ').title(),self._graph_object_label(target,False) if target else 'no target')
        if tid in DIRECT_AUDIO_CONTAINER_TYPES:
            return '%s = actor-mixer playback hierarchy node; AUDIO shows all %d descendant CAkSound(s) affected by this node. NEW SOUND adds a direct child; EXISTING SOUND binds an already-authored Sound.' % (HIRC_TYPE_INFO.get(tid,('Object',''))[0],len(self._graph_context_sound_objects(obj)))
        if tid==2:
            return 'Sound = one audio source. AUDIO opens only this Sound.'
        if tid in {10,11,12,13,15}:
            return '%s = music/dialogue hierarchy; this waveform AUDIO editor does not author its media directly.' % HIRC_TYPE_INFO.get(tid,('Object',''))[0]
        if tid==14:
            return 'Distance Profile = shared 3D attenuation affecting %d sound(s). AUDIO shows affected sounds; + links an existing Sound without moving it.' % self._graph_resource_usage_count(obj)
        if tid in (8,18):
            return 'Output Bus = shared routing destination affecting %d sound(s). AUDIO shows affected sounds; + links an existing Sound without re-parenting it.' % self._graph_resource_usage_count(obj)
        if tid in (16,17):
            return 'FX = shared effect plugin affecting %d sound(s). AUDIO shows affected sounds; + links an existing Sound into an FX slot.' % self._graph_resource_usage_count(obj)
        return '%s = shared/advanced HIRC object.' % name

    def _variant_media_id(self, state):
        v=(state or {}).get('variant') or {}
        return int(v.get('original_media_id') or v.get('media_id') or v.get('source_media_id') or 0) & 0xffffffff

    def _variant_sound_id(self, state):
        v=(state or {}).get('variant') or {}
        # Imported records use sound_id; some old project revisions called the
        # same identity source_sound_id.  Accept both so graph filtering is exact.
        return int(v.get('sound_id') or v.get('source_sound_id') or 0) & 0xffffffff

    def _graph_audio_scope_sound_objects(self, obj):
        """Resolve the CAkSound objects actually affected/reached by ``obj``.

        A Sound is a real HIRC object of its own. Containers own it in the
        actor-mixer hierarchy, Actions reference targets, and shared routing/FX
        resources are referenced by audio nodes. AUDIO therefore follows those
        relationships instead of pretending every node is a Sound container.
        Event roots are deliberately excluded: an Event only triggers Actions
        and has no direct Sound property/effect of its own.
        """
        if not obj:
            return []
        tid=int(obj.get('type_id',0) or 0)
        if tid==4:
            return []
        if tid==2:
            return [obj]
        # Action target, playback hierarchy, and shared reverse references are
        # all already resolved correctly by _graph_context_sound_objects().
        return self._graph_context_sound_objects(obj)

    def _graph_audio_can_create_new(self, obj):
        """Whether NEW SOUND may create media and bind it to this node."""
        if not obj:
            return False
        tid=int(obj.get('type_id',0) or 0)
        # Playback containers own Sounds. Actions do not own them but may target
        # one directly, so NEW SOUND replaces/sets the Action target.
        return tid in DIRECT_AUDIO_CONTAINER_TYPES or tid==3

    def _graph_audio_can_add(self, obj):
        # Compatibility alias used by older draw/click code.
        return self._graph_audio_can_create_new(obj)

    def _graph_audio_can_link_existing(self, obj):
        """Whether EXISTING SOUND may bind an already-authored CAkSound."""
        if not obj:
            return False
        tid=int(obj.get('type_id',0) or 0)
        return tid==3 or tid in DIRECT_AUDIO_CONTAINER_TYPES or tid in _SHARED_SOUND_LINK_TYPES

    def _graph_audio_available(self, obj):
        if not obj or int(obj.get('type_id',0) or 0)==4:
            return False
        # Empty Action/container scopes are still valid because the two +
        # operations can create/assign their first Sound.
        return bool(self._graph_audio_scope_sound_objects(obj) or
                    self._graph_audio_can_create_new(obj) or
                    self._graph_audio_can_link_existing(obj))

    def _graph_matching_audio_indices(self, obj):
        sounds=self._graph_audio_scope_sound_objects(obj)
        sound_ids={int(o.get('object_id',0))&0xffffffff for o in sounds if int(o.get('object_id',0) or 0)}
        media_ids={int((o.get('params') or {}).get('media_id',0) or 0)&0xffffffff for o in sounds if int((o.get('params') or {}).get('media_id',0) or 0)}
        out=[]
        for i,st in enumerate(self._states or []):
            sid=self._variant_sound_id(st); mid=self._variant_media_id(st)
            # Sound object identity is authoritative. Media is a compatibility
            # fallback because the same media can legally be used by >1 Sound.
            if (sid and sid in sound_ids) or ((not sid) and mid and mid in media_ids):
                out.append(i)
        return out

    def _audio_visible_indices(self):
        if self._audio_filter_indices is not None:
            valid=[]; seen=set()
            for i in self._audio_filter_indices:
                try: ii=int(i)
                except Exception: continue
                if 0 <= ii < len(self._states or []) and ii not in seen: valid.append(ii);seen.add(ii)
            return valid
        if not self._audio_filter_media_ids and not self._audio_filter_sound_ids:
            return list(range(len(self._states or [])))
        wanted_mid=set(int(x)&0xffffffff for x in (self._audio_filter_media_ids or []))
        wanted_sid=set(int(x)&0xffffffff for x in (self._audio_filter_sound_ids or []))
        out=[]
        for i,st in enumerate(self._states or []):
            sid=self._variant_sound_id(st); mid=self._variant_media_id(st)
            if (sid and sid in wanted_sid) or ((not sid) and mid in wanted_mid): out.append(i)
        return out

    def _sound_object_for_state(self, state):
        if not state: return None
        sid=self._variant_sound_id(state); mid=self._variant_media_id(state)
        if sid:
            _,o=self._graph_object_by_id(sid)
            if o is not None and int(o.get('type_id',0))==2: return o
            return None
        for o in self._graph_objects():
            if int(o.get('type_id',0))==2 and (int((o.get('params') or {}).get('media_id',0) or 0)&0xffffffff)==mid:
                return o
        return None

    def _open_graph_selection_in_audio(self):
        obj=self._selected_graph_object()
        if obj is None or not self._graph_audio_available(obj):
            return False
        indices=self._graph_matching_audio_indices(obj)
        sounds=self._graph_audio_scope_sound_objects(obj)
        self._audio_filter_indices=list(indices)
        self._audio_filter_sound_ids=[int(o.get('object_id',0))&0xffffffff for o in sounds]
        self._audio_filter_media_ids=[int((o.get('params') or {}).get('media_id',0) or 0)&0xffffffff for o in sounds]
        tid=int(obj.get('type_id',0)); oid=int(obj.get('object_id',0))&0xffffffff
        if tid==2:
            scope_kind='Sound'
        elif tid==3:
            scope_kind='Action target Sound'
        elif tid in DIRECT_AUDIO_CONTAINER_TYPES:
            scope_kind='affected descendant Sound'
        elif tid in _SHARED_SOUND_LINK_TYPES:
            scope_kind='affected Sound'
        else:
            scope_kind='reachable Sound'
        self._audio_filter_label='%s • %d %s%s' % (self._graph_object_label(obj,False),len(indices),scope_kind,'' if len(indices)==1 else 's')
        # NEW SOUND is legal only for Actions and actor-mixer playback containers.
        self._audio_target_container_id=oid if self._graph_audio_can_create_new(obj) else 0
        # EXISTING SOUND has broader semantics: Action target, hierarchy parent,
        # or shared routing/FX reference depending on the selected HIRC type.
        self._audio_link_target_id=oid if self._graph_audio_can_link_existing(obj) else 0
        self._audio_target_resource_id=oid if tid in _SHARED_SOUND_LINK_TYPES else 0
        self._audio_link_picker=False; self._audio_link_query=''; self._audio_link_rects=[]; self._audio_link_scroll=0; self._audio_link_scroll_max=0
        if indices:
            self._selected=indices[0]
        else:
            self._selected=-1
        self._scroll=0
        self._audio_props_scroll=0.0; self._tab='AUDIO'; self._graph_view='CANVAS'
        return True

    def _sound_display_name(self, sound_obj):
        """Stable CAkSound object label, never the media Variant label."""
        if sound_obj is None:
            return ''
        sid=int(sound_obj.get('object_id',0) or 0)&0xffffffff
        name=str(sound_obj.get('name') or '').strip()
        # Old project revisions sometimes copied the waveform row label into the
        # Sound name. Do not expose "Variant 1/2" as the object identifier.
        if name and not name.casefold().startswith('variant '):
            return name
        for state in self._states or []:
            if self._variant_sound_id(state)==sid:
                explicit=str((state.get('variant') or {}).get('sound_name') or '').strip()
                if explicit and not explicit.casefold().startswith('variant '):
                    return explicit
        return 'Sound %u' % sid

    def _global_sound_catalog(self):
        """All CAkSound objects in the loaded Blender Wwise bank/project."""
        merged={}
        # Current Event copies win because they carry the exact in-modal edits.
        for o in self._graph_objects():
            if int(o.get('type_id',0) or 0)==2:
                merged[int(o.get('object_id',0))&0xffffffff]=o
        try:
            bank_graph=bank_graph_from_project(self._collection)
            for o in bank_graph.get('objects') or []:
                if int(o.get('type_id',0) or 0)!=2:
                    continue
                sid=int(o.get('object_id',0) or 0)&0xffffffff
                if sid and sid not in merged:
                    merged[sid]=o
        except Exception:
            traceback.print_exc()
        return list(merged.values())

    def _ensure_local_sound_object(self, source_sound):
        """Bring a referenced bank Sound into this Event graph as shared context."""
        sid=int((source_sound or {}).get('object_id',0) or 0)&0xffffffff
        if not sid:
            return None
        _i,local=self._graph_object_by_id(sid)
        if local is not None:
            return local
        local=copy.deepcopy(source_sound)
        local['role']='linked_sound:%u'%sid
        self._graph.setdefault('objects',[]).append(local)
        return local

    def _ensure_audio_state_for_sound(self, sound):
        """Materialize one referenced CAkSound's media row without new HIRC."""
        sid=int((sound or {}).get('object_id',0) or 0)&0xffffffff
        if not sid:
            return -1
        for i,state in enumerate(self._states or []):
            if self._variant_sound_id(state)==sid:
                return i
        project=load_project(self._collection)
        all_names=list((project.get('events') or {}).keys())
        owners=[]
        # Prefer Bank Graph ownership metadata so a large bank never materializes
        # hundreds of unrelated Events just to resolve one selected Sound.
        try:
            bg=bank_graph_from_project(self._collection)
            owners=list((bg.get('object_owners') or {}).get(str(sid),[]) or [])
        except Exception:
            owners=[]
        chosen=None
        # First search already-materialized variant records for free.
        for owner in (owners + [x for x in all_names if x not in owners]):
            rec=(project.get('events') or {}).get(owner) or {}
            hit=next((v for v in variants_from_record(rec) if int(v.get('sound_id') or v.get('source_sound_id') or 0)&0xffffffff==sid),None)
            if hit is not None:
                chosen=copy.deepcopy(hit); break
        # Only ownership candidates may trigger WEM extraction/materialization.
        if chosen is None:
            for owner in owners:
                rec=(project.get('events') or {}).get(owner) or {}
                if not rec.get('source'):
                    continue
                try:
                    rec=ensure_editable_variants(self._collection,owner)
                    hit=next((v for v in variants_from_record(rec) if int(v.get('sound_id') or v.get('source_sound_id') or 0)&0xffffffff==sid),None)
                except Exception:
                    hit=None
                if hit is not None:
                    chosen=copy.deepcopy(hit); break
        if chosen is None:
            return -1
        chosen['sound_id']=sid
        chosen['sound_name']=self._sound_display_name(sound)
        try:
            bins=max(700,min(1400,int(self._window_region.width*1.2))) if self._window_region is not None else 1000
            self._states.append(_state_from_variant(chosen,bins=bins,source=rec.get('source')))
            return len(self._states)-1
        except Exception:
            traceback.print_exc()
            return -1

    def _audio_link_candidates(self):
        """Search existing CAkSound objects across the whole loaded BNK."""
        _,target=self._graph_object_by_id(self._audio_link_target_id)
        if target is None:
            return []
        target_type=int(target.get('type_id',0) or 0)
        already={int(o.get('object_id',0) or 0)&0xffffffff for o in self._graph_audio_scope_sound_objects(target)}
        query=str(self._audio_link_query or '').strip().casefold()
        local_ids={int(o.get('object_id',0) or 0)&0xffffffff for o in self._graph_objects()}
        rows=[]
        for sound in self._global_sound_catalog():
            sid=int(sound.get('object_id',0) or 0)&0xffffffff
            if not sid or sid in already:
                continue
            # A CAkSound has one actor-mixer hierarchy parent. Linking it to a
            # second playback container is therefore a re-parent operation, not
            # an arbitrary multi-parent reference. Do not silently move a Sound
            # whose old parent is outside this Event graph.
            if target_type in DIRECT_AUDIO_CONTAINER_TYPES:
                old_parent=int((((sound.get('params') or {}).get('node') or {}).get('parent_id',0) or 0)) & 0xffffffff
                if old_parent and old_parent!=int(target.get('object_id',0))&0xffffffff and old_parent not in local_ids:
                    continue
            name=self._sound_display_name(sound)
            graph_name=str(sound.get('name') or '')
            hay=(' '.join((name,graph_name,str(sid)))).casefold()
            if query and query not in hay:
                continue
            rows.append((name.casefold(),sid,name,sound))
        rows.sort(key=lambda x:(x[0],x[1]))
        return [(name,sound) for _k,_sid,name,sound in rows]

    def _link_existing_sound_to_current_target(self, source_sound):
        _,target=self._graph_object_by_id(self._audio_link_target_id)
        if source_sound is None or target is None:
            raise ValueError('Select an AUDIO target and existing Sound')
        local=self._ensure_local_sound_object(source_sound)
        self._graph,local,relation=link_existing_sound_to_target(
            self._graph,
            int(local.get('object_id',0) or 0),
            int(target.get('object_id',0) or 0),
        )
        self._graph_dirty=True
        idx=self._ensure_audio_state_for_sound(local)
        # Re-fetch target after graph deepcopy and refresh affected/reachable set.
        _ti,target=self._graph_object_by_id(self._audio_link_target_id)
        sounds=self._graph_audio_scope_sound_objects(target)
        self._audio_filter_indices=self._graph_matching_audio_indices(target)
        self._audio_filter_sound_ids=[int(o.get('object_id',0))&0xffffffff for o in sounds]
        self._audio_filter_media_ids=[int((o.get('params') or {}).get('media_id',0) or 0)&0xffffffff for o in sounds]
        self._audio_filter_label='%s • %d affected Sound%s' % (self._graph_object_label(target,False),len(self._audio_filter_indices),'' if len(self._audio_filter_indices)==1 else 's')
        if idx>=0:
            self._selected=idx
        return relation

    def _begin_audio_link_picker(self):
        if not self._audio_link_target_id:
            return False
        self._audio_link_picker=True
        self._audio_link_query=''
        self._audio_link_rects=[]
        self._audio_link_scroll=0
        self._audio_link_scroll_max=0
        return True

    def _accept_audio_link_sound(self, sound):
        try:
            relation=self._link_existing_sound_to_current_target(sound)
            _,target=self._graph_object_by_id(self._audio_link_target_id)
            self.report({'INFO'},'%s -> %s (%s)' % (self._sound_display_name(sound),self._graph_object_label(target,False),relation))
            self._audio_link_picker=False; self._audio_link_query=''; self._audio_link_rects=[]
            return True
        except Exception as exc:
            traceback.print_exc(); self.report({'WARNING'},str(exc))
            return False

    def _draw_audio_link_picker(self, g):
        if not self._audio_link_picker:
            self._audio_link_rects=[]; self._audio_link_scroll=0; self._audio_link_scroll_max=0
            return
        x0,y0,x1,y1=g.get('audio_picker',g['list'])
        pad=10.0 if g.get('compact_h') else 12.0
        x0+=pad; y0+=pad; x1-=pad; y1-=pad
        _rect(x0,y0,x1,y1,(0.018,0.023,0.030,0.995))
        inner_x0=x0+14.0; inner_x1=x1-14.0; inner_w=max(40.0,inner_x1-inner_x0)
        title_y=y1-28.0
        _text(inner_x0,title_y,_fit_text('LINK EXISTING CAkSound',inner_w,14),14,(0.94,0.97,1.0,1.0))
        _ti,target=self._graph_object_by_id(self._audio_link_target_id)
        ttype=int((target or {}).get('type_id',0) or 0)
        if ttype==3:
            note='Action: selected Sound becomes the Action target; its hierarchy parent is unchanged.'
        elif ttype in DIRECT_AUDIO_CONTAINER_TYPES:
            note='Playback container: selected Sound becomes a child here (one actor-mixer parent per Sound).'
        elif ttype in _SHARED_SOUND_LINK_TYPES:
            note='Shared/output resource: routing/FX reference is added; Sound hierarchy parent is unchanged.'
        else:
            note='No new media/HIRC Sound is created; only the valid reference for this node is changed.'
        _text(inner_x0,title_y-20.0,_fit_text(note,inner_w,8),8,(0.60,0.69,0.77,1.0))
        qr=(inner_x0,title_y-56.0,inner_x1,title_y-31.0)
        _rect(*qr,(0.08,0.10,0.13,1.0)); _rect(qr[0]-1,qr[1]-1,qr[2]+1,qr[3]+1,(0.22,0.55,0.82,1.0))
        q=self._audio_link_query or ''
        qtxt=q if q else 'Type Sound name…  (Ctrl+V supported)'
        _text(qr[0]+8,qr[1]+7,_fit_text(qtxt,max(20.0,qr[2]-qr[0]-16.0),10),10,(0.93,0.95,0.98,1.0) if q else (0.50,0.58,0.65,1.0))
        hint_y=qr[1]-18.0
        _text(inner_x0,hint_y,_fit_text('Enter = first match   •   Esc = close   •   mouse wheel = scroll',inner_w,8),8,(0.50,0.58,0.65,1.0))

        candidates=self._audio_link_candidates()
        self._audio_link_rects=[]
        row_h=32.0 if g.get('compact_h') else 35.0
        list_top=hint_y-10.0; list_bottom=y0+10.0
        capacity=max(1,int(max(1.0,list_top-list_bottom)/row_h))
        self._audio_link_scroll_max=max(0,len(candidates)-capacity)
        self._audio_link_scroll=max(0,min(self._audio_link_scroll_max,int(self._audio_link_scroll or 0)))
        visible=candidates[self._audio_link_scroll:self._audio_link_scroll+capacity]
        yy=list_top
        if not visible:
            _text(inner_x0,yy-18,'No unlinked Sound matches this name.',10,(0.72,0.61,0.48,1.0))
            return
        for name,sound in visible:
            rr=(inner_x0,yy-row_h+3.0,inner_x1,yy)
            _rect(*rr,(0.055,0.067,0.083,1.0))
            sid=int(sound.get('object_id',0) or 0)&0xffffffff
            idtxt='HIRC %u'%sid; idw,_=_dims(idtxt,8)
            max_name=max(20.0,(rr[2]-rr[0])-idw-28.0)
            _text(rr[0]+8,rr[1]+9,_fit_text(name,max_name,10),10,(0.88,0.92,0.96,1.0))
            _text(rr[2]-idw-8,rr[1]+9,idtxt,8,(0.48,0.57,0.65,1.0))
            self._audio_link_rects.append((sound,rr)); yy-=row_h
        if self._audio_link_scroll_max>0:
            sx=x1-5.0; track_h=max(1.0,list_top-list_bottom); _rect(sx,list_bottom,sx+3.0,list_top,(0.08,0.09,0.11,1.0))
            frac=_clamp(capacity/float(max(1,len(candidates))),0.12,1.0); hh=track_h*frac
            pos=(self._audio_link_scroll/float(self._audio_link_scroll_max or 1))*(track_h-hh)
            _rect(sx,list_top-hh-pos,sx+3.0,list_top-pos,(0.46,0.51,0.57,1.0))

    def _handle_audio_link_text_event(self, context, event):
        if not self._audio_link_picker or event.value!='PRESS':
            return False
        if event.type=='ESC':
            self._audio_link_picker=False; self._audio_link_query=''; self._audio_link_rects=[]; return True
        if event.type in {'RET','NUMPAD_ENTER'}:
            rows=self._audio_link_candidates()
            if rows: self._accept_audio_link_sound(rows[0][1])
            return True
        if event.type=='BACK_SPACE':
            self._audio_link_query=self._audio_link_query[:-1]; self._audio_link_scroll=0; return True
        if event.type=='DEL':
            self._audio_link_query=''; self._audio_link_scroll=0; return True
        if event.type=='V' and getattr(event,'ctrl',False):
            try:
                clip=str(context.window_manager.clipboard or '').replace('\r',' ').replace('\n',' ').strip()
                if clip: self._audio_link_query=(self._audio_link_query+clip)[:256]; self._audio_link_scroll=0
            except Exception:
                pass
            return True
        ch=getattr(event,'ascii','') or ''
        if ch and ch.isprintable() and not getattr(event,'ctrl',False) and len(self._audio_link_query)<256:
            self._audio_link_query+=ch; self._audio_link_scroll=0; return True
        return True

    def _add_bank_event_node(self):
        if not self._is_bank_mode():
            return None
        objs=(self._graph or {}).setdefault('objects',[])
        existing={str(o.get('name') or '') for o in objs if int(o.get('type_id',0))==4}
        n=1
        while True:
            name='new_event_%d'%n
            if name not in existing: break
            n+=1
        obj=default_object(4,name,'bank_event:%s'%name)
        obj['name']=name; obj['object_id']=fnv1_32(name); obj['params']={'actions':[]}
        objs.append(obj); self._graph['selected']=len(objs)-1; self._graph_selected=len(objs)-1; self._graph_dirty=True
        self._graph.setdefault('event_names',{})[str(int(obj['object_id'])&0xffffffff)]=name
        self._graph.setdefault('object_owners',{})[str(int(obj['object_id'])&0xffffffff)]=[name]
        return obj

    def _rename_bank_event(self, obj, new_name):
        if not self._is_bank_mode() or obj is None or int(obj.get('type_id',0)) != 4:
            obj['name'] = str(new_name or '') if obj is not None else ''
            return
        new_name = str(new_name or '').strip()
        if not new_name:
            raise ValueError('Event name cannot be empty')
        for other in self._graph_objects():
            if other is obj or int(other.get('type_id',0)) != 4:
                continue
            if str(other.get('name') or '').strip() == new_name:
                raise ValueError('Event already exists: %s' % new_name)
        old_id = int(obj.get('object_id',0) or 0) & 0xffffffff
        new_id = int(fnv1_32(new_name)) & 0xffffffff
        for other in self._graph_objects():
            if other is obj: continue
            if int(other.get('object_id',0) or 0) & 0xffffffff == new_id:
                raise ValueError('Event name hashes to an existing HIRC ID')
        old_name = str(obj.get('name') or '')
        obj['name'] = new_name
        if new_id != old_id:
            # Event-to-Event calls are the normal HIRC reference that can point
            # at an Event root. Preserve PLAY_EVENT targets when the hash changes.
            for other in self._graph_objects():
                if int(other.get('type_id',0)) == 3:
                    p = other.get('params') or {}
                    if int(p.get('target_id',0) or 0) & 0xffffffff == old_id:
                        p['target_id'] = new_id
            obj['object_id'] = new_id
            ren = self._graph.setdefault('event_renames',{})
            # Collapse chained renames back to the original project ID.
            original = int(ren.pop(str(old_id), old_id)) & 0xffffffff
            ren[str(new_id)] = original
            names = self._graph.setdefault('event_names',{})
            names.pop(str(old_id),None); names[str(new_id)] = new_name
            owners = self._graph.setdefault('object_owners',{})
            own = owners.pop(str(old_id), [old_name] if old_name else [])
            owners[str(new_id)] = [new_name if x == old_name else x for x in own] or [new_name]
            for key, values in list(owners.items()):
                owners[key] = [new_name if x == old_name else x for x in (values or [])]
        self._mark_graph_object_edited(obj)

    def _graph_edges(self):
        objs=self._graph_objects(); by_id=self._by_id(); valid=set(by_id); edges=[]; seen=set()
        def add(a,b,kind):
            a=int(a or 0)&0xffffffff; b=int(b or 0)&0xffffffff
            if not a or not b or a not in valid or b not in valid or a==b: return
            # Sound objects are intentionally collapsed inside their containers.
            if int(by_id[a].get('type_id',0))==2 or int(by_id[b].get('type_id',0))==2: return
            key=(a,b,kind)
            if key not in seen: seen.add(key); edges.append(key)
        for o in objs:
            tid=int(o.get('type_id',0)); oid=int(o.get('object_id',0))&0xffffffff; p=o.get('params') or {}; n=p.get('node') or {}
            if tid==4:
                for x in p.get('actions') or []: add(oid,x,'triggers')
            if tid==3:
                add(oid,p.get('target_id',0),'plays' if str(p.get('kind','PLAY')).upper() in {'PLAY','PLAY_EVENT'} else 'targets')
                add(oid,p.get('fx_id',0),'fx')
            for x in p.get('children') or []: add(oid,x,'contains')
            parent=int(n.get('parent_id',p.get('parent_id',0)) or 0)
            if parent: add(parent,oid,'contains')
            bus=int(n.get('output_bus_id',p.get('override_bus_id',0)) or 0)
            if bus: add(oid,bus,'outputs')
            for src,dst,label in hirc_reference_edges(o):
                if label in {'Attenuation','Effect','Aux Bus','Reflection Bus','Duck Bus'}: add(src,dst,'fx' if label=='Effect' else 'outputs')
        return edges

    def _graph_layout_nodes(self, canvas):
        x0,y0,x1,y1=canvas; objs=self._graph_objects(); cols=[[] for _ in range(4)]; visible_ids=self._graph_visible_object_ids()
        for i,o in enumerate(objs):
            if (int(o.get('object_id',0))&0xffffffff) not in visible_ids: continue
            cat=self._graph_category(o.get('type_id',0))
            if cat is not None: cols[cat].append((i,o))
        # Parents before children in logic column: prevents a mixer appearing
        # below its children and looking like a chain of unrelated sequences.
        cols[2].sort(key=lambda it:(self._graph_logic_depth(it[1]), it[0]))
        headers=('EVENT','EVENT ACTIONS','PLAYBACK LOGIC / MIX','SHARED / OUTPUT / FX')

        # Reserve real connector lanes between columns.  Earlier revisions made
        # every column touch the next one, so TRIGGERS/PLAYS labels ended up
        # underneath node cards.  The lane width scales with the available area
        # but never becomes too narrow to read.
        inner_x0=x0+12.0; inner_x1=x1-14.0
        usable_w=max(260.0,inner_x1-inner_x0)
        if usable_w < 760.0:
            lane_gap=_clamp(usable_w*0.050,26.0,42.0)
            col_w=max(105.0,(usable_w-lane_gap*3.0)/4.0)
            node_h=80.0; gap=18.0
        else:
            lane_gap=_clamp(usable_w*0.055,54.0,76.0)
            col_w=max(170.0,(usable_w-lane_gap*3.0)/4.0)
            node_h=88.0; gap=24.0
        top=y1-76.0; bottom=y0+22.0
        step=node_h+gap
        totals=[max(0.0,len(items)*step-gap) for items in cols]; available=max(1.0,top-bottom)
        self._graph_scroll_max=max(0.0,max(totals or [0.0])-available)
        self._graph_scroll=_clamp(float(self._graph_scroll or 0.0),0.0,self._graph_scroll_max)
        out={}; node_cols={}
        for ci,items in enumerate(cols):
            cx0=inner_x0+ci*(col_w+lane_gap); cx1=cx0+col_w
            hsize=9 if col_w<140.0 else 11
            _text(cx0+4,y1-27,_fit_text(headers[ci],max(20.0,col_w-8.0),hsize),hsize,(0.54,0.62,0.70,1.0))
            for row,(idx,o) in enumerate(items):
                depth=self._graph_logic_depth(o) if ci==2 else 0
                # Keep hierarchy indentation modest: the left gutter is now used
                # for a dedicated CONTAINS trunk and should remain visible.
                indent=min(22.0,depth*9.0)
                yy=top-row*step+self._graph_scroll
                out[idx]=(cx0+indent,yy-node_h,cx1,yy)
                node_cols[idx]=ci
        self._graph_node_columns=node_cols
        self._graph_node_raw_rects=dict(out)
        return out

    def _graph_direct_sound_objects(self, obj):
        if not obj: return []
        oid=int(obj.get('object_id',0) or 0)&0xffffffff; p=obj.get('params') or {}
        direct_ids={int(x)&0xffffffff for x in (p.get('children') or [])}|set(self._child_ids(oid))
        out=[]; seen=set()
        for candidate in (self._by_id().get(cid) for cid in direct_ids):
            if candidate is None:continue
            if int(candidate.get('type_id',0))!=2: continue
            sid=int(candidate.get('object_id',0) or 0)&0xffffffff
            if sid in direct_ids or self._graph_parent_id(candidate)==oid:
                if sid and sid not in seen: seen.add(sid); out.append(candidate)
        return out

    def _draw_graph_node(self, idx, obj, rect):
        x0,y0,x1,y1=rect; tid=int(obj.get('type_id',0)); oid=int(obj.get('object_id',0))&0xffffffff; selected=(idx==self._graph_selected)
        base=(0.055,0.064,0.078,0.98) if not selected else (0.075,0.115,0.165,0.99)
        _rect(x0,y0,x1,y1,base)
        if selected: _rect(x0-2,y0-2,x0+3,y1+2,(0.20,0.62,0.95,1.0))
        name=str(obj.get('name') or HIRC_TYPE_INFO.get(tid,('Object',''))[0]); tname=HIRC_TYPE_INFO.get(tid,('Unknown',''))[0]
        node_w=max(20.0,x1-x0-20.0); nsize=10 if (x1-x0)<145.0 else 12
        _text(x0+10,y1-22,_fit_text(name,node_w,nsize),nsize,(0.94,0.97,1.0,1.0) if selected else (0.82,0.86,0.90,1.0))
        subtitle=tname
        if tid==4: subtitle='%d action(s) • whole Event' % len((obj.get('params') or {}).get('actions') or [])
        elif tid==3: subtitle='Event-level %s' % str((obj.get('params') or {}).get('kind','PLAY')).replace('_',' ').title()
        elif tid in {5,6,7,9,10,11,12,13,15}:
            descendant_count=len(self._graph_context_sound_objects(obj)); direct_count=len(self._graph_direct_sound_objects(obj)); audio_count=len(self._graph_matching_audio_indices(obj))
            if direct_count:
                subtitle='%s • %d direct sound%s' % (tname,direct_count,'' if direct_count==1 else 's')
                if descendant_count!=direct_count: subtitle += ' • %d descendant' % descendant_count
            else:
                subtitle='%s • %d descendant sound%s' % (tname,descendant_count,'' if descendant_count==1 else 's')
            if audio_count and audio_count!=descendant_count: subtitle += ' • %d in AUDIO' % audio_count
        elif tid==14: subtitle='3D distance profile • %d AUDIO sound(s)' % len(self._graph_matching_audio_indices(obj))
        elif tid in (8,18): subtitle='Output bus • %d AUDIO sound(s)' % len(self._graph_matching_audio_indices(obj))
        elif tid in (16,17): subtitle='Effect plugin • %d AUDIO sound(s)' % len(self._graph_matching_audio_indices(obj))
        _text(x0+10,y1-43,_fit_text(subtitle,node_w,9 if (x1-x0)<145.0 else 10),9 if (x1-x0)<145.0 else 10,(0.58,0.69,0.78,1.0))
        # Logic containers show representative sound chips instead of one huge
        # Sound column.  The count remains exact; chips are only a visual summary.
        links=(getattr(self,'_action_draw_links',{}) or {}).get(oid,[])
        if links:
            direction=' / '.join(sorted({d for d,_ in links}))
            label=direction+' • '+links[0][1]
            suffix=' +%d'%(len(links)-1) if len(links)>1 else ''
            color=(1.0,0.69,0.29,1.0); yy=y0+28
            _text(x0+10,y0+24,_fit_text(label,max(10.0,node_w-_dims(suffix,9)[0]),9)+suffix,9,color)
            if any(d=='OUT' for d,_ in links):
                _line(x1,yy,x1+12,yy,color,1.5); _line(x1+8,yy+4,x1+12,yy,color,1.5); _line(x1+8,yy-4,x1+12,yy,color,1.5)
            if any(d=='IN' for d,_ in links):
                _line(x0-12,yy,x0,yy,color,1.5); _line(x0-4,yy+4,x0,yy,color,1.5); _line(x0-4,yy-4,x0,yy,color,1.5)
        if tid in {5,6,7,9,10,11,12,13,15}:
            count=len(self._graph_direct_sound_objects(obj)); chip_y=y0+12; chip_x=x0+10
            for n in range(min(7,count)):
                _rect(chip_x+n*15,chip_y,chip_x+10+n*15,chip_y+8,(0.27,0.53,0.70,0.90))
            if count>7: _text(chip_x+108,chip_y-1,'+%d'%(count-7),9,(0.62,0.72,0.80,1.0))
        else:
            if obj.get('source_payload_hex') and not obj.get('codec') and not obj.get('rebuild_from_controls'): _text(x0+10,y0+10,'Imported',9,(0.56,0.63,0.70,1.0))
            elif obj.get('source_payload_hex') and not obj.get('codec'): _text(x0+10,y0+10,'Edited',9,(0.93,0.70,0.26,1.0))
        tag='HIRC %02d' % tid; tw,_=_dims(tag,8); _text(x1-tw-9,y0+10,tag,8,(0.43,0.50,0.58,1.0))

    def _draw_graph_canvas(self, context, g):
        canvas=g['graph_canvas']; x0,y0,x1,y1=canvas
        _rect(x0,y0,x1,y1,(0.018,0.022,0.028,0.98))

        # Header/legend lives outside the scrolling clip.  Nodes and connector
        # lines are clipped to body_clip so scrolling can never paint over the
        # column titles, legend, bottom status text, or buttons.
        legend='Blue: TRIGGERS / PLAYS      Gray: CONTAINS hierarchy      Green: OUTPUT / FX'
        _text(x0+12,y1-47,_fit_text(legend,max(30.0,x1-x0-24.0),9 if (x1-x0)<700.0 else 10),9 if (x1-x0)<700.0 else 10,(0.62,0.69,0.76,1.0))
        if self._is_bank_mode():
            self._button(g['graph_full'],'PRO / FULL BANK',True,False)
        else:
            _text(g['graph_full'][0],g['graph_full'][1]+4,'Single Event View',9,(0.55,0.63,0.71,1.0))
        body_clip=(x0+6.0,y0+24.0,x1-12.0,y1-62.0)
        self._graph_body_clip=body_clip

        all_rects=self._graph_layout_nodes(canvas); objs=self._graph_objects(); visible={}
        # Store *clipped* hit boxes.  A card can be partially visible while
        # scrolling, but only its visible pixels are clickable.
        for idx,r in all_rects.items():
            cr=_rect_intersection(r,body_clip)
            if cr is not None: visible[idx]=cr
        self._graph_node_rects=visible

        # Raw card geometry is needed for connector anchors, but an edge is only
        # drawn when both endpoint cards have at least one visible pixel.
        id_to_raw={int(objs[idx].get('object_id',0))&0xffffffff:all_rects[idx] for idx in visible if idx<len(objs)}
        id_to_idx={int(o.get('object_id',0))&0xffffffff:i for i,o in enumerate(objs)}
        selected_obj=self._selected_graph_object(); selected_id=int((selected_obj or {}).get('object_id',0))&0xffffffff

        scissor_enabled=False
        try:
            sx,sy,sx1,sy1=body_clip
            gpu.state.scissor_set(int(sx),int(sy),max(1,int(sx1-sx)),max(1,int(sy1-sy)))
            gpu.state.scissor_test_set(True)
            scissor_enabled=True
        except Exception:
            scissor_enabled=False

        def edge_label(cx,cy,text,color):
            # A proper label plate instead of tiny text floating over cards.
            label=str(text).upper(); lw,lh=_dims(label,10)
            px=7.0; py=4.0
            _rect(cx-lw*0.5-px,cy-lh*0.5-py,cx+lw*0.5+px,cy+lh*0.5+py,(0.020,0.026,0.034,0.98))
            _text(cx-lw*0.5,cy-lh*0.5+1.0,label,10,color)

        for a,b,kind in self._graph_edges():
            ra=id_to_raw.get(a); rb=id_to_raw.get(b)
            if not ra or not rb: continue
            ia=id_to_idx.get(a,-1); ib=id_to_idx.get(b,-1)
            ca=(self._graph_node_columns or {}).get(ia,-1); cb=(self._graph_node_columns or {}).get(ib,-1)
            hot=(a==selected_id or b==selected_id)
            if kind in {'triggers','plays','targets'}:
                color=(0.31,0.62,0.92,0.98 if hot else 0.78); label_color=(0.72,0.86,1.0,1.0)
            elif kind in {'outputs','fx'}:
                color=(0.42,0.72,0.48,0.94 if hot else 0.64); label_color=(0.70,0.91,0.73,1.0)
            else:
                color=(0.54,0.59,0.64,0.88 if hot else 0.56); label_color=(0.78,0.82,0.86,1.0)

            if ca==cb and kind=='contains':
                # Parent/child hierarchy in one playback column uses the RIGHT
                # gutter.  PLAY/TRIGGER relationships enter from the left, so
                # keeping CONTAINS on the opposite side makes the two semantics
                # visually unambiguous.  The shared/output column is normally
                # separate from this hierarchy and therefore provides the clean
                # side for the local parent -> child trunk.
                lane_x=max(ra[2],rb[2])+12.0
                start_x=ra[2]-18.0; start_y=ra[1]
                end_x=rb[2]-18.0; end_y=rb[3]
                _lines(((start_x,start_y),(lane_x,start_y),(lane_x,start_y),(lane_x,end_y),(lane_x,end_y),(end_x,end_y)),color,2.1 if hot else 1.45)
                # Keep the label between the cards and the right hierarchy trunk,
                # away from the blue PLAY lane on the left.
                label_y=min(start_y-11.0,end_y+12.0) if start_y>=end_y else max(start_y+11.0,end_y-12.0)
                label_y=(start_y+end_y)*0.5 if abs(start_y-end_y)<52.0 else end_y+12.0
                if (not self._graph_show_full) or hot:
                    edge_label(lane_x-39.0,label_y,'contains',label_color)
            else:
                # Cross-column relationships travel only through the reserved
                # connector lane.  Selection changes emphasis, never geometry.
                left_to_right=(rb[0]>=ra[2])
                if left_to_right:
                    ax,ay=ra[2],(ra[1]+ra[3])*0.5; bx,by=rb[0],(rb[1]+rb[3])*0.5
                else:
                    ax,ay=ra[0],(ra[1]+ra[3])*0.5; bx,by=rb[2],(rb[1]+rb[3])*0.5
                mid=(ax+bx)*0.5
                _lines(((ax,ay),(mid,ay),(mid,ay),(mid,by),(mid,by),(bx,by)),color,2.2 if hot else 1.5)
                label={'triggers':'triggers','plays':'plays','targets':'targets','outputs':'output','fx':'fx'}.get(kind,kind)
                if (not self._graph_show_full) or hot:
                    edge_label(mid,(ay+by)*0.5,label,label_color)

        self._action_draw_links=self._external_control_links()
        # Draw cards after edges so connector lines terminate cleanly behind them.
        for idx in visible:
            if idx<len(objs): self._draw_graph_node(idx,objs[idx],all_rects[idx])

        if scissor_enabled:
            try:
                gpu.state.scissor_test_set(False)
            except Exception:
                pass

        if not objs: _text_centered(body_clip[0],body_clip[1],body_clip[2],body_clip[3],'No graph objects — use ADD NODE',12,(0.68,0.72,0.76,1.0))
        if not self._is_bank_mode():
            hidden=sum(1 for o in objs if int(o.get('type_id',0))!=2 and (int(o.get('object_id',0))&0xffffffff) not in self._graph_visible_object_ids())
            if hidden: _text(x0+12,y0+7,'%d bank/shared sibling object(s) hidden • use N-panel → Bank Graph / Pro Mode for the complete hierarchy.'%hidden,7,(0.50,0.57,0.64,1.0))
        if self._graph_scroll_max>0.5:
            sx=x1-6.0; track0=body_clip[1]; track1=body_clip[3]; _rect(sx,track0,sx+4,track1,(0.08,0.09,0.11,1.0)); available=track1-track0; frac=_clamp(available/(available+self._graph_scroll_max),0.12,1.0); hh=available*frac; pos=(self._graph_scroll/max(1.0,self._graph_scroll_max))*(available-hh); _rect(sx,track1-hh-pos,sx+4,track1-pos,(0.44,0.50,0.57,1.0))

        selected=objs[self._graph_selected] if 0<=self._graph_selected<len(objs) else None
        self._button(g['graph_add'],'ADD HIRC / EVENT' if self._is_bank_mode() else 'ADD LOGIC',False,self._button_is_pressed('GRAPH_ADD'))
        self._button(g['graph_edit'],'EDIT PROPERTIES',True,self._button_is_pressed('GRAPH_EDIT'))
        is_root_event=bool(selected and int(selected.get('type_id',0))==4 and int(selected.get('object_id',0) or 0)==int((self._graph or {}).get('root_event_id',0) or 0))
        remove_ok=self._is_bank_mode() or not is_root_event
        self._button(g['graph_del'],'REMOVE' if remove_ok else 'ROOT EVENT',False,self._button_is_pressed('GRAPH_DEL'))
        audio_count=len(self._graph_matching_audio_indices(selected)) if (selected and not self._is_bank_mode()) else 0
        if self._is_bank_mode():
            owner=self._graph_event_name_for_object(selected); label=('OPEN EVENT EDITOR' if owner else 'SELECT EVENT PATH')
            self._button(g['graph_audio'],label,bool(owner),self._button_is_pressed('GRAPH_AUDIO'))
        else:
            tid=int((selected or {}).get('type_id',0) or 0)
            can_add=self._graph_audio_can_add(selected)
            can_link=self._graph_audio_can_link_existing(selected)
            available=self._graph_audio_available(selected)
            if tid==2:
                label='OPEN THIS SOUND IN AUDIO'
            elif can_link:
                label=('MANAGE %d AFFECTED SOUND%s' % (audio_count,'' if audio_count==1 else 'S')) if audio_count else 'LINK EXISTING SOUND'
            elif audio_count:
                label='OPEN %d DIRECT SOUND%s IN AUDIO' % (audio_count,'' if audio_count==1 else 'S')
            elif can_add:
                label='OPEN / ADD AUDIO HERE'
            else:
                label='AUDIO NOT AVAILABLE FOR THIS NODE'
            self._button(g['graph_audio'],label,available,self._button_is_pressed('GRAPH_AUDIO'))
        if not self._is_bank_mode():
            self._button(g['graph_reset'],'AUTO GRAPH / PRESETS',False,self._button_is_pressed('GRAPH_RESET'))
        _text(x0,y0-22,self._graph_selection_explainer(selected)[:170],10,(0.66,0.73,0.80,1.0))

    def _path_get(self, root, path, default=None):
        cur=root
        try:
            for key in path:
                cur=cur[key] if isinstance(key,int) else cur.get(key)
                if cur is None: return default
            return cur
        except Exception:
            return default

    def _path_set(self, root, path, value):
        cur=root
        for i,key in enumerate(path[:-1]):
            nxt=path[i+1]
            if isinstance(key,int):
                while len(cur)<=key:
                    cur.append([] if isinstance(nxt,int) else {})
                cur=cur[key]
            else:
                if key not in cur or cur[key] is None:
                    cur[key]=[] if isinstance(nxt,int) else {}
                cur=cur[key]
        last=path[-1]
        if isinstance(last,int):
            while len(cur)<=last: cur.append(0)
            cur[last]=value
        else: cur[last]=value

    def _selected_graph_object(self):
        objs=self._graph_objects()
        if 0<=self._graph_selected<len(objs): return objs[self._graph_selected]
        return None

    def _begin_graph_inspector(self):
        obj=self._selected_graph_object()
        if obj is None: return False
        self._graph_edit_index=self._graph_selected
        # Editing one Action can alter its owning Event and editing Parent can
        # alter container child lists. Snapshot the WHOLE graph so Back really
        # means discard, not merely restore the visible object.
        self._graph_edit_backup=copy.deepcopy(self._graph)
        self._graph_dirty_before_edit=bool(self._graph_dirty)
        self._logic_bank_id=int(getattr(self,'_entry_bank_id',0))
        if obj.get('codec') is not None and obj.get('params')!=obj.get('control_baseline'):
            try:self._refresh_logic_codec(obj)
            except Exception as exc:self.report({'WARNING'},'Schema sync: %s'%exc)
        from .editor_tools.curves.ui import reset
        reset(self)
        self._logic_page=None; self._logic_point=0; self._logic_selection=set(); self._curve_transform=None; self._logic_row=0; self._logic_array=0; self._advanced_expanded=False; self._graph_view='INSPECTOR'; self._graph_inspector_scroll=0; self._graph_text_control=None; self._graph_drag_control=None
        return True

    def _discard_graph_inspector(self):
        selected=self._graph_edit_index
        if self._graph_edit_backup is not None:
            self._graph=copy.deepcopy(self._graph_edit_backup)
            self._graph_selected=max(-1,min(len((self._graph or {}).get('objects') or [])-1,selected))
            if self._graph is not None: self._graph['selected']=self._graph_selected
            self._graph_dirty=bool(self._graph_dirty_before_edit)
        self._graph_edit_backup=None; self._graph_edit_index=-1; self._graph_text_control=None; self._graph_text_buffer=''; self._graph_drag_control=None; self._graph_view='CANVAS'

    def _save_graph_inspector(self):
        if self._graph_text_control is not None:
            if not self._commit_graph_text_field(): return False
        self._graph_edit_backup=None; self._graph_edit_index=-1; self._graph_text_control=None; self._graph_text_buffer=''; self._graph_drag_control=None; self._graph_view='CANVAS'
        return True

    def _mark_graph_object_edited(self, obj, rebuild_links=False):
        if obj is not None and obj.get('source_payload_hex'):
            obj['rebuild_from_controls']=True
        if self._graph is not None:
            self._graph['auto_topology']=False
        self._graph_dirty=True
        if rebuild_links: self._rebuild_graph_parent_links()

    def _rebuild_graph_parent_links(self):
        objs=(self._graph or {}).get('objects') or []; parent_map={}
        visible_ids={int(x.get('object_id',0) or 0)&0xffffffff for x in objs if int(x.get('object_id',0) or 0)}
        for x in objs:
            xp=x.get('params') or {}; xn=xp.get('node') or {}; parent=int(xn.get('parent_id',xp.get('parent_id',0)) or 0)&0xffffffff
            if parent: parent_map.setdefault(parent,[]).append(int(x.get('object_id',0))&0xffffffff)
        for x in objs:
            tid=int(x.get('type_id',0))
            if tid in (5,6,7,9):
                xp=x.setdefault('params',{}); oid=int(x.get('object_id',0) or 0)&0xffffffff
                old_children=[int(v)&0xffffffff for v in (xp.get('children') or [])]
                # Event Mode is a closure, not the whole source bank. Preserve
                # authored children that live outside the visible closure while
                # rebuilding only the visible parent links. Otherwise touching a
                # Volume/Pitch/etc. control on a shared mixer silently deletes its
                # sibling branches and later produces conflicting shared payloads.
                external=[cid for cid in old_children if cid and cid not in visible_ids]
                visible=[]
                for cid in parent_map.get(oid,[]):
                    if cid and cid not in visible: visible.append(cid)
                children=[cid for cid in old_children if cid in external or cid in visible]+[cid for cid in visible if cid not in old_children]
                if children != old_children:
                    xp['children']=children
                    if x.get('source_payload_hex'): x['rebuild_from_controls']=True
                else:
                    xp['children']=old_children
                if tid==6 and children!=old_children:
                    removed=set(old_children)-set(children)
                    for pkg in xp.get('packages',[]):pkg['node_ids']=[n for n in pkg.get('node_ids',[]) if n not in removed]
                    xp['switch_params']=[q for q in xp.get('switch_params',[]) if q.get('node_id') not in removed]
                if tid==5 and children != old_children:
                    old_playlist=[dict(q) for q in (xp.get('playlist') or [])]
                    oldw={int(q.get('play_id',0))&0xffffffff:int(q.get('weight',50000)) for q in old_playlist}
                    external_rows=[q for q in old_playlist if (int(q.get('play_id',0))&0xffffffff) in external]
                    playlist=[q for q in old_playlist if int(q.get('play_id',0)) in children]+[{'play_id':cid,'weight':oldw.get(cid,50000)} for cid in children if cid not in oldw]
                    if playlist != old_playlist:
                        xp['playlist']=playlist
                        if x.get('source_payload_hex'): x['rebuild_from_controls']=True
                    else:
                        xp['playlist']=old_playlist
                    if playlist != old_playlist: xp['avoid_repeat']=min(int(xp.get('avoid_repeat',0)),max(0,len(children)-1))

    def _action_owner_event(self, action_id):
        aid=int(action_id or 0)&0xffffffff
        for ev in self._graph_objects():
            if int(ev.get('type_id',0))==4 and aid in [int(x) for x in ((ev.get('params') or {}).get('actions') or [])]:
                return int(ev.get('object_id',0))&0xffffffff
        return 0

    def _set_action_owner_event(self, action_id, owner_id):
        aid=int(action_id or 0)&0xffffffff; owner=int(owner_id or 0)&0xffffffff
        for ev in self._graph_objects():
            if int(ev.get('type_id',0))!=4: continue
            old=[int(x)&0xffffffff for x in ((ev.get('params') or {}).get('actions') or [])]
            acts=[x for x in old if x!=aid]
            if (int(ev.get('object_id',0))&0xffffffff)==owner and aid not in acts: acts.append(aid)
            if acts != old:
                ev.setdefault('params',{})['actions']=acts
                if ev.get('source_payload_hex'): ev['rebuild_from_controls']=True

    def _attenuation_get(self, obj, key):
        p=obj.setdefault('params',{}); curves=p.get('curves') or []; pts=(curves[0].get('points') if curves else []) or []
        c=p.get('cone') or {}
        defaults={'atten_mid':20.0,'atten_max':120.0,'atten_mid_gain':-0.2,'atten_end_gain':-1.0,'cone_inside':360.0,'cone_outside':360.0,'cone_volume':0.0}
        if key=='atten_mid' and len(pts)>1: return float(pts[1].get('from',20.0))
        if key=='atten_max' and pts: return float(pts[-1].get('from',120.0))
        if key=='atten_mid_gain' and len(pts)>1: return float(pts[1].get('to',-0.2))
        if key=='atten_end_gain' and pts: return float(pts[-1].get('to',-1.0))
        if key=='cone_inside': return float(c.get('inside_angle',360.0))
        if key=='cone_outside': return float(c.get('outside_angle',360.0))
        if key=='cone_volume': return float(c.get('outside_volume',0.0))
        return defaults.get(key,0.0)

    def _attenuation_set(self, obj, key, value):
        p=obj.setdefault('params',{})
        vals={k:self._attenuation_get(obj,k) for k in ('atten_mid','atten_max','atten_mid_gain','atten_end_gain','cone_inside','cone_outside','cone_volume')}
        vals[key]=float(value); vals['atten_mid']=max(0.0,min(vals['atten_mid'],vals['atten_max'])); vals['atten_max']=max(vals['atten_mid'],vals['atten_max'])
        if key.startswith('atten_'):
            curves=p.setdefault('curves',[])
            if not curves:curves.append({'scaling':2,'points':[{'from':0.,'to':0.,'interp':4},{'from':120.,'to':-1.,'interp':4}]})
            pts=curves[0].setdefault('points',[])
            if not pts:pts.extend([{'from':0.,'to':0.,'interp':4},{'from':120.,'to':-1.,'interp':4}])
            index=min(1,len(pts)-1) if key in ('atten_mid','atten_mid_gain') else len(pts)-1
            axis='from' if key in ('atten_mid','atten_max') else 'to'
            val=vals[key]
            if axis=='from':
                if index:val=max(val,pts[index-1]['from'])
                if index+1<len(pts):val=min(val,pts[index+1]['from'])
            pts[index][axis]=val
        else:
            c=p.setdefault('cone',{});mapping={'cone_inside':'inside_angle','cone_outside':'outside_angle','cone_volume':'outside_volume'};c[mapping[key]]=vals[key]

    def _field_value(self, obj, field):
        special=field.get('special')
        if special in {'playlist_child','switch_group_name','switch_new_name','switch_alias','switch_default'}:
            from .editor_tools.switch_mapping import ui as sw
            if special=='playlist_child':return getattr(self,'_playlist_add_id',0)
            if special=='switch_new_name':return getattr(self,'_switch_new_name','')
            v=obj['codec']['values'];sid=getattr(self,'_switch_selected',None)
            if special=='switch_group_name':return (obj.get('editor_names') or {}).get('group:'+str(v['switch.group_id']),str(v['switch.group_id']) if v['switch.group_id'] else '')
            if special=='switch_alias':return sw.alias(obj,sid,next((i for i,(k,_) in enumerate(sw.packages(v)) if k==sid),0))
            return sid==v['switch.default']
        if special=='owner_event': return self._action_owner_event(obj.get('object_id',0))
        if special=='prefab_emitter_volume': return self._prefab_emitter_volume()
        if special and special.startswith('atten_') or special in {'cone_inside','cone_outside','cone_volume'}:
            return self._attenuation_get(obj,special)
        value=self._path_get(obj,field.get('path',()),field.get('default'))
        if field.get('bitmask'):return bool(int(value or 0)&field['bitmask'])
        if field.get('raw_mask') is not None:return int(value or 0)&field['raw_mask']
        return value

    def _set_field_value(self, obj, field, value):
        special=field.get('special')
        path=tuple(field.get('path',()))
        if field.get('bitmask'):
            mask=int(field['bitmask']);old=int(self._path_get(obj,path,0));value=(old&~mask)|(mask if value else 0)
        elif field.get('raw_mask') is not None:
            mask=int(field['raw_mask']);old=int(self._path_get(obj,path,0));value=(old&~mask)|(int(value)&mask)
        elif field.get('integer_bool'):value=int(bool(value))
        if field.get('nonnegative') and int(value)<0:raise ValueError('Value must be nonnegative')
        if special in {'playlist_child','switch_group_name','switch_new_name','switch_alias','switch_default'}:
            from .editor_tools.switch_mapping import ui as sw
            if special=='playlist_child':self._playlist_add_id=int(value);return
            if special=='switch_new_name':self._switch_new_name=str(value);return
            v=copy.deepcopy(obj['codec']['values']);sid=getattr(self,'_switch_selected',None)
            if special=='switch_alias':
                if sid is not None:obj.setdefault('editor_names',{})['switch:'+str(sid)]=str(value);self._graph_dirty=True
                return
            if special=='switch_group_name':
                gid=sw.sid_for_name(str(value)) if str(value).strip() else 0;v['switch.group_id']=gid;sw.commit(self,obj,v);obj.setdefault('editor_names',{})['group:'+str(gid)]=str(value);return
            v['switch.default']=int(sid) if value and sid is not None else 0;sw.commit(self,obj,v);return
        if path and path[0]=='codec':
            if getattr(self,'_logic_page',None) and self._logic_page[0]=='table' and len(path)>2 and path[-2]=='values' and str(path[-1]).startswith('state.'):
                from .editor_tools.tables.model import state_id_edit
                updated=state_id_edit(self._path_get(obj,path[:-1],{}),path[-1],value)
                if updated is not None:return self._set_field_value(obj,{'path':path[:-1]},updated)
            if getattr(self,'_logic_page',None) and self._logic_page[0]=='timeline':
                from .editor_tools.timeline.ui import edit_numeric
                if edit_numeric(self,obj,path,value):return
            from .codec_model import serialize_spec, spec_from_object
            from .wwise_offline_core import HircObject
            from .v150_full import decode_hirc
            from .codec_model import compact
            candidate=copy.deepcopy(obj)
            tid=int(obj['type_id']); oid=int(obj['object_id'])
            bid=int(getattr(self,'_logic_bank_id',0))
            candidate['codec']=compact(decode_hirc(tid,serialize_spec(candidate,bid),oid))
            candidate['control_baseline']=copy.deepcopy(candidate.get('params',{}))
            self._path_set(candidate,path,value)
            if len(path)>2 and str(path[-1]).endswith(('.from','.to','.interp','.interpolation')):
                from .editor_tools import curves as cv
                vals=self._path_get(candidate,path[:-1],{})
                for c in cv.discover(vals,path[:-1]):
                    if str(path[-1]).startswith(c['prefix']+'.'):
                        cv.replace_points(vals,c,cv.points(vals,c))
            if len(path)>2 and path[-2]=='values':
                self._path_get(candidate,path[:-1],{}).pop(str(path[-1])+'.encoding',None)
            if path==('codec',):
                if not isinstance(value,dict):raise ValueError('Expected schema object')
                if int(value.get('type_id',-1))!=tid:raise ValueError('Schema HIRC type must match the selected object')
                if not isinstance(value.get('values'),dict):raise ValueError('Invalid schema values')
            candidate['codec']['type_id']=tid; candidate['codec']['object_id']=oid
            raw=serialize_spec(candidate,bid)
            refreshed=spec_from_object(None,HircObject(tid,oid,raw,int(obj.get('source_ordinal',0))))
            if path==('codec',):
                from .editor_tools.schema import check
                check(candidate['codec'],refreshed['codec'])
                # Graph links are edited by Tree/IN/OUT, not by an inconsistent one-node paste.
                old_params=obj.get('params',{});new_params=refreshed['params']
                for key in ('children','actions'):
                    if old_params.get(key)!=new_params.get(key):raise ValueError('Change %s through Tree links before pasting schema'%key)
                for key in (('node','parent_id'),('parent_id',)):
                    if self._path_get(old_params,key)!=self._path_get(new_params,key):raise ValueError('Change parent through Tree before pasting schema')
            for k in ('codec','params','control_baseline'): obj[k]=refreshed[k]
            obj['rebuild_from_controls']=True; self._graph_dirty=True
            if getattr(self,'_graph',None) is not None:self._graph['auto_topology']=False
            return
        before=copy.deepcopy(obj)
        if self._is_bank_mode() and int((obj or {}).get('type_id',0)) == 4 and tuple(field.get('path',())) == ('name',):
            self._rename_bank_event(obj,value)
            return
        if special=='owner_event':
            self._set_action_owner_event(obj.get('object_id',0),value)
        elif special=='prefab_emitter_volume':
            self._set_prefab_emitter_volume(value); return
        elif special and (special.startswith('atten_') or special in {'cone_inside','cone_outside','cone_volume'}):
            self._attenuation_set(obj,special,value)
        else:
            self._path_set(obj,field.get('path',()),value)
            if int(obj.get('type_id',0))==3:
                p=obj.setdefault('params',{}); kind=str(p.get('kind','PLAY')).upper()
                path=tuple(field.get('path',()))
                if path==('params','kind'):
                    if kind in {'STOP','PAUSE','RESUME'}: p['scope']=3
                    allowed=action_target_types(kind)
                    target=self._bank_action_catalog().get(int(p.get('target_id',0) or 0)&0xffffffff)
                    if allowed is not None and (not target or int(target.get('type_id',0)) not in allowed): p['target_id']=0
                if path in {('params','target_id'),('params','kind')}:
                    target_id=int(p.get('target_id',0) or 0)&0xffffffff
                    target=self._bank_action_catalog().get(target_id)
                    p['is_bus_target']=bool(target and int(target.get('type_id',0)) in BUS_TARGET_TYPES)
                    p['bank_target_ref']=bool(target_id and (kind!='PLAY' or self._graph_object_by_id(target_id)[1] is None))
                if path==('params','fx_id') and kind=='SET_FX':
                    fx=self._bank_action_catalog().get(int(p.get('fx_id',0) or 0)&0xffffffff)
                    p['shared']=bool(fx and int(fx.get('type_id',0))==16)
        path=tuple(field.get('path',()))
        if path in {('params','node','output_bus_id'),('params','node','attenuation_id'),('params','override_bus_id'),('params','fx_id')}:
            refs=obj.setdefault('bank_reference_fields',{})
            key='.'.join(path)
            rid=int(value or 0)&0xffffffff
            if rid and self._bank_action_catalog().get(rid): refs[key]=rid
            else: refs.pop(key,None)
        if path and path[0]=='codec':
            if len(path)>2 and path[1]=='values': obj['codec']['values'].pop(str(path[-1])+'.encoding',None)
            obj['rebuild_from_controls']=True; self._graph_dirty=True
            return
        # Materialize the effective encoded fields immediately; JSON is not an independent override.
        # Do not force a legacy rebuild for opaque/unsupported records.
        if obj.get('codec') is not None or not obj.get('source_payload_hex'):
            try:
                raw=self._refresh_logic_codec(obj)
                # For real binary parameters, require the requested UI value to survive serialization.
                if path and path[0]=='params':
                    from .codec_model import spec_from_object
                    from .wwise_offline_core import HircObject
                    proj=spec_from_object(None,HircObject(int(obj['type_id']),int(obj['object_id']),raw,0))
                    sentinel=object();actual=self._path_get(proj,path,sentinel)
                    if actual is sentinel or (actual!=value and not (isinstance(actual,(int,float)) and isinstance(value,(int,float)) and math.isclose(actual,value,rel_tol=1e-6,abs_tol=1e-7))):raise ValueError('Parameter is not representable in the current HIRC configuration')
            except Exception as exc:
                obj.clear();obj.update(before);self.report({'WARNING'},'Edit rejected: %s'%exc);return False
        self._mark_graph_object_edited(obj, rebuild_links=path in {('params','node','parent_id'),('params','parent_id')})

    def _graph_inspector_fields(self, obj):
        if obj is None: return []
        tid=int(obj.get('type_id',0)); p=obj.setdefault('params',{}); oid=int(obj.get('object_id',0))&0xffffffff
        fields=[
            ({'kind':'text','label':'Name','path':('name',),'parse':'string'} if (tid != 4 or self._is_bank_mode()) else {'kind':'info','label':'Event','text':str(obj.get('name') or self.event_name)}),
            {'kind':'info','label':'Object','text':'%s   ·   HIRC %02d   ·   ID %u' % (HIRC_TYPE_INFO.get(tid,('Unknown',''))[0],tid,oid)},
        ]
        if tid in (5,6,7,9):
            n=p.setdefault('node',default_node())
            fields += [
                {'kind':'section','label':'Playback & Mixing'},
                {'kind':'slider','label':'Volume','path':('params','node','volume_db'),'min':-96.0,'max':24.0,'format':'%.1f dB'},
                {'kind':'slider','label':'Pitch','path':('params','node','pitch_cents'),'min':-2400.0,'max':2400.0,'format':'%.0f cents'},
                {'kind':'slider','label':'Low-pass Filter','path':('params','node','lpf'),'min':0.0,'max':100.0,'format':'%.1f'},
                {'kind':'slider','label':'High-pass Filter','path':('params','node','hpf'),'min':0.0,'max':100.0,'format':'%.1f'},
                {'kind':'slider','label':'Max Instances','path':('params','node','max_instances'),'min':0,'max':128,'integer':True,'format':'%d'},
                {'kind':'section','label':'3D / Routing'},
                {'kind':'toggle','label':'3D Positioning','path':('params','node','positioning_3d')},
                {'kind':'cycle','label':'Spatialization','path':('params','node','spatialization_mode'),'options':[(0,'None'),(1,'Position'),(2,'Position + Orientation'),(3,'Mode 3 (raw)')]},
                {'kind':'cycle','label':'Parent','path':('params','node','parent_id'),'options':self._graph_object_options(types={5,6,7,9},include_none=True,exclude_id=oid)},
                {'kind':'cycle','label':'Output Bus','path':('params','node','output_bus_id'),'options':self._bank_reference_options({8,18},(p.get('node') or {}).get('output_bus_id',0))},
                {'kind':'cycle','label':'Attenuation','path':('params','node','attenuation_id'),'options':self._bank_reference_options({14},(p.get('node') or {}).get('attenuation_id',0))},
            ]
        if tid in (2,5,6,7,9) and p.get('node',{}).get('positioning_3d'):
            fields += [{'kind':'section','label':'Position / voice behavior'}, {'kind':'toggle','label':'Hold emitter','path':('params','node','hold_emitter')},{'kind':'toggle','label':'Hold listener','path':('params','node','hold_listener')},{'kind':'toggle','label':'Diffraction','path':('params','node','diffraction')}]
        if tid==2:
            fields += [
                {'kind':'section','label':'Audio Source'},
                {'kind':'info','label':'Media ID','text':str(int(p.get('media_id',0) or 0))},
                {'kind':'info','label':'Editing','text':'Volume, pitch, filters, 3D and output routing are edited in AUDIO for the selected variant.'},
            ]
        elif tid==3:
            kind=str(p.get('kind','PLAY')).upper()
            fields += [
                {'kind':'section','label':'Event Action'},
                {'kind':'cycle','label':'Triggered by Event','special':'owner_event','options':self._graph_object_options(types={4},include_none=True)},
                {'kind':'cycle','label':'Action','path':('params','kind'),'options':[(x,x.replace('_',' ').title()) for x in _GRAPH_ACTION_KINDS]},
                {'kind':'cycle','label':'Target','path':('params','target_id'),'options':self._action_target_options(obj)},
                ({'kind':'cycle','label':'Scope','path':('params','scope'),'options':[(3,'Game Object'),(2,'Global')]+([(int(p.get('scope',3)), 'Existing scope %d'%int(p.get('scope',3)))] if int(p.get('scope',3)) not in (2,3) else [])} if kind in {'STOP','PAUSE','RESUME'} else {'kind':'slider','label':'Scope','path':('params','scope'),'min':0,'max':255,'integer':True,'format':'%d'}),
                {'kind':'slider','label':'Fade Curve','path':('params','fade_curve_bits'),'min':0,'max':15,'integer':True,'format':'%d'},
            ]
            if kind in {'PAUSE','RESUME'}:
                for mask,label in ((1,'Include pending Resume' if kind=='PAUSE' else 'Master Resume'),(2,'Apply to State transitions'),(4,'Apply to Dynamic Sequence')):
                    fields.append({'kind':'toggle','label':label,'path':('params','specific_flags'),'bitmask':mask})
                if int(p.get('specific_flags',0)) & ~7:fields.append({'kind':'text','label':'Action flags (unmapped bits)','path':('params','specific_flags'),'parse':'int_auto','display':'hex','raw_mask':248})
            elif kind=='STOP':fields.append({'kind':'text','label':'Stop flags','path':('params','specific_flags'),'parse':'int_auto','display':'hex'})
            if kind in {'SET_VOLUME','SET_PITCH','SET_LPF','SET_HPF'}:
                fields.append({'kind':'slider','label':'Value','path':('params','value_base'),'min':-100.0,'max':100.0,'format':'%.2f'})
            elif kind=='SET_STATE':
                fields += [{'kind':'text','label':'State Group','path':('params','state_group_id'),'parse':'named_id'},{'kind':'text','label':'State','path':('params','state_id'),'parse':'named_id'}]
            elif kind=='SET_SWITCH':
                fields += [{'kind':'text','label':'Switch Group','path':('params','switch_group_id'),'parse':'named_id'},{'kind':'text','label':'Switch','path':('params','switch_id'),'parse':'named_id'}]
            elif kind=='SET_RTPC':
                fields += [{'kind':'text','label':'Game Parameter / RTPC','path':('params','rtpc_id'),'parse':'named_id'},{'kind':'slider','label':'RTPC Value','path':('params','rtpc_value'),'min':-1000.0,'max':1000.0,'format':'%.2f'}]
            elif kind=='SET_FX':
                fields += [{'kind':'cycle','label':'Effect','path':('params','fx_id'),'options':self._bank_reference_options({16,17},p.get('fx_id',0))},{'kind':'slider','label':'FX Slot','path':('params','slot'),'min':0,'max':15,'integer':True,'format':'%d'}]
            elif kind=='BYPASS_FX':
                fields += [{'kind':'slider','label':'FX Slot','path':('params','fx_slot'),'min':0,'max':15,'integer':True,'format':'%d'},{'kind':'toggle','label':'Bypass','path':('params','bypass')}]
        elif tid==4:
            actions=[int(x) for x in p.get('actions') or []]
            fields += [{'kind':'section','label':'Event Root'},{'kind':'info','label':'Actions','text':'%d linked action(s) — edit Action nodes to change this list.'%len(actions)}]
        elif tid==5:
            fields += [
                {'kind':'section','label':'Random / Sequence Playback'},
                {'kind':'slider','label':'Loop Count','path':('params','loop_count'),'min':0,'max':64,'integer':True,'format':'%d'},
                {'kind':'slider','label':'Avoid Repeat','path':('params','avoid_repeat'),'min':0,'max':16,'integer':True,'format':'%d'},
                {'kind':'slider','label':'Transition','path':('params','transition_time'),'min':0.0,'max':5000.0,'format':'%.0f ms'},
                {'kind':'toggle','label':'Continuous','path':('params','continuous')},
                {'kind':'info','label':'Children','text':'%d child node(s) linked by Parent.'%len(p.get('children') or [])},
            ]
        elif tid==6:
            fields += [
                {'kind':'section','label':'Switch Routing'},
                {'kind':'info','label':'Children','text':'%d child node(s) linked by Parent.'%len(p.get('children') or [])},
            ]
        elif tid in (8,18):
            fields += [
                {'kind':'section','label':'Bus Routing'},
                {'kind':'cycle','label':'Parent / Override Bus','path':('params','override_bus_id'),'options':self._bank_reference_options({8,18},p.get('override_bus_id',0),exclude_id=oid)},
                {'kind':'text','label':'Channel Config','path':('params','channel_config'),'parse':'int_auto','display':'hex'},
                {'kind':'slider','label':'Max Instances','path':('params','max_instances'),'min':0,'max':128,'integer':True,'format':'%d'},
                {'kind':'slider','label':'Recovery Time','path':('params','recovery_time'),'min':-10000,'max':10000,'integer':True,'format':'%d ms'},
                {'kind':'slider','label':'Max Duck Volume','path':('params','max_duck_volume'),'min':-96.0,'max':24.0,'format':'%.1f dB'},
            ]
        elif tid==9:
            fields += [{'kind':'section','label':'Blend / Layer'},{'kind':'info','label':'Children','text':'%d child node(s). RTPC layer data remains in this graph object.'%len(p.get('children') or [])}]
        elif tid in (10,11,12,13):
            fields += [
                {'kind':'section','label':'Music Structure'},
                {'kind':'cycle','label':'Parent','path':('params','parent_id'),'options':self._graph_object_options(types={10,12,13},include_none=True,exclude_id=oid)},
                {'kind':'cycle','label':'Primary Child','path':('params','children',0),'options':self._graph_object_options(include_none=True,exclude_id=oid),'ensure_child_list':True},
            ]
            if tid==11: fields.append({'kind':'info','label':'Media / clips','text':'Edit in Music Timeline'})
            fields.append({'kind':'info','label':'Schema','text':'Serialized with the solved WoT v150 music schema.'})
        elif tid==14:
            p.setdefault('cone_enabled',False)
            fields += [
                {'kind':'section','label':'Distance Attenuation'},
                {'kind':'info','label':'Distance curves','text':'Edit Graph under Logic'} ,
                {'kind':'section','label':'Cone'},
                {'kind':'toggle','label':'Enable Cone','path':('params','cone_enabled')},
            ]
            if bool(p.get('cone_enabled')):
                fields += [
                    {'kind':'slider','label':'Inside Angle','special':'cone_inside','min':0.0,'max':360.0,'format':'%.0f°'},
                    {'kind':'slider','label':'Outside Angle','special':'cone_outside','min':0.0,'max':360.0,'format':'%.0f°'},
                    {'kind':'slider','label':'Outside Volume','special':'cone_volume','min':-96.0,'max':12.0,'format':'%.1f dB'},
                ]
        elif tid==15:
            fields += [{'kind':'section','label':'Dialogue Decision'},{'kind':'slider','label':'Probability / Weight','path':('params','probability'),'min':0,'max':1000000,'integer':True,'format':'%d'},{'kind':'info','label':'Schema','text':'Uses the solved WoT v150 dialogue decision-tree object.'}]
        elif tid in (16,17,21):
            fields += [
                {'kind':'section','label':'Plugin'},
                {'kind':'text','label':'Plugin ID','path':('params','plugin_id'),'parse':'int_auto','display':'hex'},
                ({'kind':'info','label':'Plugin Parameters','text':'Edit in Logic / Plugin parameters'} if any(p.get('decoded',{}).get('complete') for p in (obj.get('codec') or {}).get('plugins',{}).values()) else {'kind':'text','label':'Plugin Parameters','path':('params','plugin_param_hex'),'parse':'hexbytes'}),
                {'kind':'info','label':'Advanced','text':'Media, RTPC, State and FX slot bundles remain attached to this graph object.'},
            ]
        elif tid in (19,20,22):
            vals=p.setdefault('properties',[])
            fields += [{'kind':'section','label':'Modulator Parameters'}]
            from .wwise_v150_semantics import AKMODPROP_150
            for i,v in enumerate(vals):
                pid=int(v.get('id',i)); value=v.get('value',0.0)
                fields.append({'kind':'text','label':AKMODPROP_150.get(pid,'Parameter %d'%pid).replace('_',' '),'path':('params','properties',i,'value'),'parse':'integer_value' if pid in (0,5) or isinstance(value,int) else 'float_value'})
            if not vals: fields.append({'kind':'info','label':'Parameters','text':'No scalar parameters in this imported/new object.'})
            fields.append({'kind':'info','label':'Advanced','text':'RTPC and ranged bundles remain attached to the modulator.'})
        links=self._external_control_links().get(oid,[])
        if links:
            fields.append({'kind':'section','label':'Cross-Event connections'})
            fields.extend({'kind':'info','label':direction+' / Bank','text':label} for direction,label in links)
        from .editor_tools import inspector as tools
        # The regular UI remains the primary editor. Materialize a schema only
        # for new objects, never reset an imported record on redraw.
        if obj.get('codec') is None and not obj.get('source_payload_hex'):
            try:
                from .codec_model import compact, serialize_spec
                from .v150_full import decode_hirc
                obj['codec']=compact(decode_hirc(tid,serialize_spec(obj),oid))
                obj['control_baseline']=copy.deepcopy(p)
            except Exception as exc:
                fields.append({'kind':'info','label':'Schema unavailable','text':str(exc)})
        if obj.get('codec'):
            groups,residual,curves=tools.catalog(obj)
            page=getattr(self,'_logic_page',None)
            if page is not None:
                return self._logic_fields(obj,page,groups,curves)
            bools=tools.boolean_controls(obj)
            if tid==5:bools=[f for f in bools if f.get('label')!='Use playlist weights']
            if tid==6:bools=[f for f in bools if tuple(f.get('path',()))!=('codec','values','switch.continuous_validation')]
            if bools:fields.extend([{'kind':'section','label':'Additional behavior'}]+bools)
            fields.append({'kind':'section','label':'Logic / specialized editors'})
            if tid==5:fields.append({'kind':'tool','label':'Playlist / weights','text':'EDIT PLAYLIST','command':('open',('playlist',None))})
            if tid==6:fields.append({'kind':'tool','label':'Switch mapping','text':'EDIT MAPPING','command':('open',('switch',None))})
            if tid==9:
                fields.append({'kind':'tool','label':'Blend layers / crossfade','text':'EDIT GRAPH','command':('open',('blend',None))})
            if tid in (10,11):
                fields.append({'kind':'tool','label':'Music Timeline / Automation','text':'EDIT GRAPH','command':('open',('timeline',None))})
            for group,items in groups.items():
                if (tid==5 and group=='Playlist / weights') or (tid==6 and group=='Switch mapping'):continue
                if (group=='Blend layers' and tid==9) or (group=='Music timeline' and tid in (10,11)):continue
                if items and (any(f.get('kind')!='info' for f in items) or group in ('State groups','Switch mapping','Playlist / weights','Action exceptions','FX / metadata / routing')):
                    fields.append({'kind':'tool','label':group,'text':'EDIT TABLE','command':('open',('table',group))})
            # One graph per compatible group; do not mix different RTPC output units.
            remaining=[c for c in curves if not (tid==9 and c['prefix'].startswith('layer[')) and not (tid in (10,11) and c['prefix'].startswith('automation['))]
            if tid==14:
                attenuation=[c for c in remaining if c['prefix'].startswith('atten.curve[')]
                if attenuation:fields.append({'kind':'tool','label':'Attenuation curves','text':'EDIT GRAPH','command':('open',('curve',attenuation))})
                remaining=[c for c in remaining if c not in attenuation]
            for curve in remaining:
                fields.append({'kind':'tool','label':curve['label'],'text':'EDIT GRAPH','command':('open',('curve',curve))})
            for path,values in tools.sources(obj['codec']):
                for key in values:
                    if key.endswith('.curve_count') and 'rtpc' in key and not (tid==9 and key.startswith('layer[')):
                        fields.append({'kind':'tool','label':key[:-12]+' connections','text':'ADD RTPC CURVE','command':('add_rtpc',path,key)})
            fields.append({'kind':'tool','label':'Advanced v150 Fields (%d)'%len(residual),'text':'HIDE' if getattr(self,'_advanced_expanded',False) else 'SHOW','command':('advanced',)})
            if getattr(self,'_advanced_expanded',False):
                fields.extend(residual)
                fields.append({'kind':'schema','label':'Full schema JSON','path':('codec',),'parse':'json_schema'})
        return fields


    def _refresh_logic_codec(self,obj):
        from .codec_model import compact, serialize_spec
        from .v150_full import decode_hirc
        bid=int(getattr(self,'_logic_bank_id',0))
        raw=serialize_spec(obj,bid)
        obj['codec']=compact(decode_hirc(int(obj['type_id']),raw,int(obj['object_id'])))
        obj['control_baseline']=copy.deepcopy(obj.get('params',{}))
        return raw

    def _logic_fields(self,obj,page,groups,curves):
        from .editor_tools import inspector
        from .editor_tools.curves import ui as cu
        from .editor_tools.tables.ui import build_fields as table_fields
        kind,arg=page
        fields=[] if kind in ('curve','blend','timeline','playlist','switch','table') else [{'kind':'tool','label':'Logic editor','text':'BACK TO PROPERTIES','command':('back',)}]
        if kind=='playlist':
            from .editor_tools.playlist.ui import fields as playlist_fields
            fields.extend(playlist_fields(self,obj))
        elif kind=='switch':
            from .editor_tools.switch_mapping.ui import fields as switch_fields
            fields.extend(switch_fields(self,obj))
        elif kind=='table':fields.extend(table_fields(self,obj,arg,groups))
        elif kind=='curve':fields.extend(cu.build_fields(self,obj,arg))
        elif kind=='blend':
            # Crossfade and layer-specific RTPC curves use the common workspace.
            series=[dict(c,label=('Layer '+str(int(c['prefix'].split('[',1)[1].split(']',1)[0])+1)+' · '+c['prefix'].split('].',1)[-1])) for c in curves if c['prefix'].startswith('layer[')]
            if series:fields.extend(cu.build_fields(self,obj,series))
            fields.append({'kind':'section','label':'Layer setup / links'})
            # Keep layer creation and mapping controls here, not in a second editor.
            setup=table_fields(self,obj,'Blend layers',groups)
            def graph_owned(f):
                p=f.get('path',());k=str(p[-1]) if p else ''
                return any(tuple(p[:-1])==tuple(c['path']) and k.startswith(c['prefix']+'.') and not k.endswith('.child') for c in series)
            fields.extend(f for f in setup if not graph_owned(f))
            for path,values in inspector.sources(obj['codec']):
                for key in values:
                    if key.startswith('layer[') and key.endswith('.rtpc.curve_count'):
                        fields.append({'kind':'tool','label':key[:-12]+' connections','text':'ADD RTPC CURVE','command':('add_rtpc',path,key)})
        elif kind=='timeline':
            from .editor_tools.timeline.ui import build_fields
            fields.extend(build_fields(self,obj,curves))
            fields.append({'kind':'section','label':'Track / segment settings'})
            fields.extend(f for f in groups.get('Music timeline',[]) if not str((f.get('path') or ('',))[-1]).startswith(('clip[','clip.','marker[','marker.','segment.duration')))
        return fields

    def _logic_command(self,obj,command):
        from .editor_tools import curves as cv,tables
        try:
            op=command[0]
            if op=='back':
                from .editor_tools.curves.ui import reset
                reset(self);self._logic_page=None;self._graph_inspector_scroll=0;return
            if op=='advanced':
                self._refresh_logic_codec(obj);self._advanced_expanded=not getattr(self,'_advanced_expanded',False);return
            if op=='open':
                from .editor_tools.curves.ui import reset
                reset(self);from .editor_tools.tables.ui import reset as reset_table;reset_table(self);self._refresh_logic_codec(obj);self._logic_page=command[1];self._logic_point=0;self._logic_selection=set();self._curve_transform=None;self._logic_row=0;self._logic_array=0;self._graph_inspector_scroll=0;return
            if op=='playlist_add':
                from .editor_tools.playlist import ui as pl
                r=pl.rows(obj);pl.commit(self,obj,r+[(self._playlist_add_id,50000)]);self._playlist_row=len(r);return
            if op in ('switch_add','switch_remove','switch_param'):
                from .editor_tools.switch_mapping import ui as sw
                v=obj['codec']['values']
                if op=='switch_add':sw.add_value(self,obj,getattr(self,'_switch_new_name',''));self._switch_new_name='';return
                if op=='switch_remove':
                    sid=getattr(self,'_switch_selected',None);new=sw.replace(v,[(i,l) for i,l in sw.packages(v) if i!=sid]);
                    if new['switch.default']==sid:new['switch.default']=0
                    sw.commit(self,obj,new);self._switch_selected=None;return
                n=command[1];ps=sw.params(v)
                if not any(q[0]==n for q in ps):sw.commit(self,obj,sw.replace(v,sw.packages(v),ps+[(n,0,0,0,0)]))
                return
            if op=='row':self._logic_row+=command[1];return
            if op=='array':self._logic_array=getattr(self,'_logic_array',0)+command[1];self._logic_row=0;return
            if op=='point_next':
                c=command[1];n=len(cv.points(self._path_get(obj,c['path'],{}),c));self._logic_point=(self._logic_point+1)%max(1,n);return
            if op in ('point_add','point_remove'):
                c=command[1];values=self._path_get(obj,c['path'],{});rows=cv.points(values,c);i=self._logic_point
                if op=='point_add':rows,i=cv.add_point(rows,i)
                elif len(rows)>1:del rows[i];i=max(0,i-1)
                else:raise ValueError('A curve must retain at least one point')
                new=cv.replace_points(values,c,rows);self._set_field_value(obj,{'path':c['path']},new);self._logic_point=i;return
            if op=='row_edit':
                _,path,count,prefix,defaults,operation=command;values=self._path_get(obj,path,{})
                initial={}
                if prefix=='ranseq.playlist[{i}]' and operation=='add':
                    children=obj.get('params',{}).get('children',[])
                    if not children:raise ValueError('Connect a child in Tree first')
                    initial={'id':children[0]}
                if operation=='add' and (prefix.endswith('.node[{i}]') or prefix=='switch.param[{i}]' or '.assoc[{i}]' in prefix):
                    children=obj.get('params',{}).get('children',[])
                    if not children:raise ValueError('Connect a child in Tree first')
                    initial={('' if prefix.endswith('.node[{i}]') else 'node' if prefix=='switch.param[{i}]' else 'child'):children[0]}
                new=tables.edit_rows(values,count,prefix,defaults,operation,self._logic_row,initial)
                self._set_field_value(obj,{'path':path},new)
                if getattr(self,'_logic_page',None) and self._logic_page[0]=='blend':
                    from .editor_tools.curves.ui import reset
                    reset(self)
                return
            if op=='curve_remove':
                c=command[1];base,idx=c['prefix'].rsplit('[',1);idx=int(idx[:-1]);path=c['path'];values=self._path_get(obj,path,{});new=tables.edit_rows(values,base+'.curve_count',base+'[{i}]',{},'remove',idx);self._set_field_value(obj,{'path':path},new);from .editor_tools.curves.ui import reset;reset(self);self._logic_page=('blend',None) if getattr(self,'_logic_page',None) and self._logic_page[0]=='blend' else None;self._graph_inspector_scroll=0;return
            if op=='add_rtpc':
                _,path,key=command;self._refresh_logic_codec(obj);values=copy.deepcopy(self._path_get(obj,path,{}));idx=values[key];base=key[:-12]+'[%d]'%idx
                values[key]=idx+1;values.pop(key+'.encoding',None)
                from .wwise_offline_core import fnv1_32
                values.update({base+'.id':0,base+'.type':0,base+'.accum':1,base+'.param_id':0,base+'.curve_id':fnv1_32(str(obj['object_id'])+base),base+'.scaling':0,base+'.point_count':2,base+'.p0.from':0.,base+'.p0.to':0.,base+'.p0.interp':4,base+'.p1.from':1.,base+'.p1.to':1.,base+'.p1.interp':4})
                self._set_field_value(obj,{'path':path},values)
                c=next(c for c in cv.discover(values,path) if c['prefix']==base);from .editor_tools.curves.ui import reset;reset(self);self._logic_page=('blend',None) if getattr(self,'_logic_page',None) and self._logic_page[0]=='blend' else ('curve',c);self._logic_point=0;self._logic_selection=set();self._curve_transform=None;self._graph_inspector_scroll=0;return
        except Exception as exc:self.report({'WARNING'},str(exc))

    def _logic_drag(self,obj,control,mx,my):
        from .editor_tools.curves.ui import drag
        return drag(self,obj,control,mx,my,_clamp)

    def _format_field_value(self, field, value):
        if field.get('parse')=='zstring':
            try:return bytes.fromhex(value).rstrip(b'\0').decode('utf-8',errors='replace')
            except Exception:return str(value)
        if field.get('display')=='hex':
            try: return '0x%X'%int(value or 0)
            except Exception: return str(value or 0)
        fmt=field.get('format')
        if fmt:
            try: return fmt % (int(round(value)) if field.get('integer') else float(value))
            except Exception: pass
        if isinstance(value,bool): return 'On' if value else 'Off'
        return str(value if value is not None else '')

    def _draw_graph_control(self, obj, field, rect):
        x0,y0,x1,y1=rect; kind=field.get('kind'); label=str(field.get('label','')); width=max(1.0,x1-x0)
        if kind=='section':
            _text(x0,y0+9,_fit_text(label.upper(),width,11),11,(0.58,0.72,0.84,1.0)); _line(x0,y0+3,x1,y0+3,(0.15,0.19,0.24,1.0),1.0); return
        if kind=='info':
            label_w=min(max(72.0,width*0.28),130.0); text_x=x0+label_w
            _text(x0,y1-19,_fit_text(label,max(20.0,label_w-6.0),10),10,(0.64,0.69,0.74,1.0))
            _text(text_x,y1-15,_fit_text(field.get('text',''),max(20.0,x1-text_x),9),9,(0.78,0.82,0.86,1.0)); return
        if kind=='tool':
            rr=(x0,y0+3,x1,y1-3);_rect(*rr,(0.08,0.14,0.20,1));_text(x0+8,y1-20,_fit_text(label,max(40,width*.57),10),10,(.85,.91,.96,1));_text(x0+width*.60,y1-20,_fit_text(field['text'],width*.39,10),10,(.40,.77,1,1));self._graph_controls.append(dict(field,rect=rr));return
        if kind=='table_plot':
            from .editor_tools.tables.ui import draw
            return draw(self,field,rect,_rect,_line,_text,_fit_text)
        if kind in ('playlist_plot','switch_plot'):
            if kind=='playlist_plot':from .editor_tools.playlist.ui import draw
            else:from .editor_tools.switch_mapping.ui import draw
            return draw(self,field,rect,_rect,_line,_text,_fit_text)
        if kind in ('curve_plot','timeline_plot'):
            if kind=='timeline_plot':from .editor_tools.timeline.ui import draw
            else:from .editor_tools.curves.ui import draw
            return draw(self,field,rect,_rect,_line,_text,_fit_text)
        if kind=='schema':
            bw=min(76.0,width*.23); paste=(x1-bw,y0+3,x1,y1-3); cp=(paste[0]-bw-4,y0+3,paste[0]-4,y1-3); edit=(x0,y0+3,cp[0]-4,y1-3)
            active=self._graph_text_control is not None and self._graph_text_control.get('parse')=='json_schema'
            label=self._graph_text_buffer if active else 'Full schema JSON'
            for rr,txt,act in ((edit,label,'schema_edit'),(cp,'COPY','schema_copy'),(paste,'PASTE','schema_paste')):
                self._button(rr,txt,False,False);self._graph_controls.append(dict(field,rect=rr,kind=act))
            return
        value=self._field_value(obj,field)
        wanted=float(field.get('label_w',180.0)); label_w=min(wanted,width*.44,max(0,width-56)); vx0=x0+label_w
        label_size=10 if width<300.0 else 11
        _text(x0,y1-19,_fit_text(label,max(20.0,vx0-x0-6.0),label_size),label_size,(0.79,0.82,0.86,1.0))
        if kind=='slider':
            _rect(vx0,y0+6,x1,y1-6,(0.065,0.074,0.088,1.0)); mn=float(field.get('min',0)); mx=float(field.get('max',1)); val=float(value or 0); ratio=_clamp((val-mn)/max(1e-12,mx-mn),0.0,1.0); hx=vx0+ratio*(x1-vx0)
            _rect(vx0,y0+6,hx,y1-6,(0.19,0.43,0.68,1.0)); _line(hx,y0+3,hx,y1-3,(0.95,0.97,1.0,1.0),3.0)
            txt=self._format_field_value(field,val); fit=_fit_text(txt,max(28.0,x1-vx0-10.0),9); _text(x1-_dims(fit,9)[0]-6,y1-18,fit,9,(0.96,0.97,0.98,1.0)); self._graph_controls.append(dict(field,rect=(vx0,y0,x1,y1)))
        elif kind=='toggle':
            rr=(vx0,y0+3,min(x1,vx0+116),y1-3); active=bool(value); _rect(*rr,(0.18,0.46,0.72,1.0) if active else (0.10,0.11,0.13,1.0)); _text_centered(*rr,'ON' if active else 'OFF',10,(1,1,1,1)); self._graph_controls.append(dict(field,rect=rr))
        elif kind=='cycle':
            rr=(vx0,y0+3,x1,y1-3); _rect(*rr,(0.075,0.083,0.097,1.0)); options=field.get('options') or []; cur=value; text=next((lab for val,lab in options if val==cur),str(cur)); _text(vx0+26,y1-18,_fit_text(text,max(20.0,x1-vx0-50.0),9),9,(0.92,0.94,0.96,1.0)); _text(vx0+7,y1-19,'‹',14,(0.62,0.72,0.82,1.0)); _text(x1-18,y1-19,'›',14,(0.62,0.72,0.82,1.0)); self._graph_controls.append(dict(field,rect=rr,left=(vx0,y0+3,vx0+22,y1-3),right=(x1-22,y0+3,x1,y1-3)))
        elif kind=='text':
            rr=(vx0,y0+3,x1,y1-3); active=(self._graph_text_control is not None and self._graph_text_control.get('_field_id')==field.get('_field_id')); _rect(*rr,(0.10,0.12,0.15,1.0) if active else (0.065,0.073,0.085,1.0)); txt=self._graph_text_buffer if active else self._format_field_value(field,value); _text(vx0+7,y1-18,_fit_text(txt,max(20.0,x1-vx0-14.0),9),9,(0.96,0.97,0.98,1.0)); self._graph_controls.append(dict(field,rect=rr))

    def _draw_graph_inspector(self, context, g):
        obj=self._selected_graph_object(); canvas=g['graph_canvas']; x0,y0,x1,y1=canvas; self._graph_controls=[]
        if obj is None:
            self._graph_view='CANVAS'; return self._draw_graph_canvas(context,g)
        tid=int(obj.get('type_id',0)); _rect(x0,y0,x1,y1,(0.020,0.024,0.030,0.99))
        width=x1-x0; height=y1-y0; compact=height<440 or width<650
        page=getattr(self,'_logic_page',None); curve_page=bool(page and page[0] in ('curve','blend','timeline','playlist','switch'))
        _text(x0+10,y1-15,_fit_text('EDIT TABLE' if page and page[0]=='table' else 'EDIT GRAPH' if curve_page else 'EDIT PROPERTIES',width-20,9),9,(0.55,0.65,0.74,1.0))
        _text(x0+10,y1-34,_fit_text(self._graph_object_label(obj,False),width-20,13 if compact else 16),13 if compact else 16,(0.96,0.97,0.99,1.0))
        fields=self._graph_inspector_fields(obj)
        for i,f in enumerate(fields):f['_field_id']=repr((tid,f.get('path'),f.get('special'),f.get('label'),i))
        row_h=29.0 if compact else 36.0; section_h=24.0 if compact else 30.0; info_h=24.0 if compact else 30.0
        content_top=y1-43.0; content_bottom=y0+8.0; inset=10.0 if compact else 18.0
        plot=next((f for f in fields if f['kind'] in ('curve_plot','timeline_plot','playlist_plot','switch_plot','table_plot')),None)
        if plot:
            avail=max(0,content_top-content_bottom)
            plot_h=avail if plot['kind']=='table_plot' else min(max(100.0,avail*.80),avail) if plot['kind']=='timeline_plot' else min(max(90.0,avail*.60 if plot['kind'] in ('playlist_plot','switch_plot') else avail*.73),avail)
            self._draw_graph_control(obj,plot,(x0+inset,content_top-plot_h,x1-inset,content_top));content_top-=plot_h+4
            fields=[f for f in fields if f is not plot]
        def h(f):return section_h if f['kind']=='section' else info_h if f['kind']=='info' else row_h
        total=sum(h(f) for f in fields); available=max(0,content_top-content_bottom)
        max_scroll=max(0,total-available); self._graph_inspector_scroll=_clamp(self._graph_inspector_scroll,0,max_scroll)
        yy=content_top+self._graph_inspector_scroll
        clip=(x0+inset,content_bottom,x1-inset,content_top);self._logic_scroll_rect=clip
        if available>0:
            scissor=False
            try:
                gpu.state.scissor_set(int(clip[0]),int(clip[1]),max(1,int(clip[2]-clip[0])),max(1,int(clip[3]-clip[1])));gpu.state.scissor_test_set(True);scissor=True
            except Exception:pass
            try:
                for f in fields:
                    rr=(clip[0],yy-h(f),clip[2],yy); yy-=h(f);visible=_rect_intersection(rr,clip)
                    if visible is None or (not scissor and visible!=rr):continue
                    start=len(self._graph_controls);self._draw_graph_control(obj,f,rr)
                    for c in self._graph_controls[start:]:c['rect']=_rect_intersection(c['rect'],clip) or (-1,-1,-1,-1)
            finally:
                if scissor:gpu.state.scissor_test_set(False)
            if max_scroll>0:
                sx=x1-7;_rect(sx,content_bottom,sx+3,content_top,(.09,.10,.12,1));hh=available*available/max(total,1);pos=self._graph_inspector_scroll/max_scroll*(available-hh);_rect(sx,content_top-hh-pos,sx+3,content_top-pos,(.45,.51,.58,1))
        self._button(g['graph_back'],'← BACK',False,self._button_is_pressed('GRAPH_BACK'))
        self._button(g['graph_discard'],'DISCARD NODE CHANGES',False,self._button_is_pressed('GRAPH_DISCARD'))
        self._button(g['graph_save'],'KEEP CHANGES',True,self._button_is_pressed('GRAPH_SAVE'))
        # Footer occupies a dedicated row below the buttons.
        _text(x0,g['graph_back'][1]-13,_fit_text('Esc / Back: return or discard node · KEEP CHANGES: return · APPLY: save project',max(20,x1-x0),9),9,(0.59,0.65,0.71,1.0))

    def _draw_graph_palette(self, context, g):
        canvas=g['graph_canvas']; x0,y0,x1,y1=canvas; _rect(x0,y0,x1,y1,(0.020,0.024,0.030,0.99)); _text(x0+14,y1-28,'ADD WWISE OBJECT',15,(0.96,0.97,0.99,1.0)); _text(x0+14,y1-47,('Pro Mode: all authorable HIRC 02–22, including Event and Sound.' if self._is_bank_mode() else 'Event Mode: Event roots and raw Sound nodes are managed elsewhere; add playback/action/shared logic here.'),9,(0.62,0.69,0.76,1.0))
        self._graph_palette_rects=[]
        tids=sorted(HIRC_TYPE_INFO) if self._is_bank_mode() else [tid for tid in sorted(HIRC_TYPE_INFO) if tid not in {2,4}]
        cols=3; gap=8.0; top=y1-68.0; bottom=y0+12.0; rows=max(1,(len(tids)+cols-1)//cols); cell_h=min(50.0,(top-bottom-gap*(rows-1))/float(rows)); cell_w=(x1-x0-28.0-gap*(cols-1))/cols
        for n,tid in enumerate(tids):
            col=n%cols; row=n//cols; rx0=x0+14+col*(cell_w+gap); ry1=top-row*(cell_h+gap); rr=(rx0,ry1-cell_h,rx0+cell_w,ry1); _rect(*rr,(0.055,0.064,0.078,1.0)); name,desc=HIRC_TYPE_INFO[tid]; _text(rx0+9,ry1-17,name,10,(0.90,0.94,0.98,1.0)); tag='HIRC %02d'%tid; tw,_=_dims(tag,8); _text(rr[2]-tw-8,ry1-17,tag,8,(0.49,0.58,0.67,1.0)); _text(rx0+9,rr[1]+7,desc[:43],8,(0.56,0.63,0.70,1.0)); self._graph_palette_rects.append((tid,rr))
        self._button(g['graph_back'],'← BACK',False,self._button_is_pressed('GRAPH_BACK'))
        _text(x0,y0-18,'HIRC 01 is intentionally absent because current WoT banks do not use it as a standalone object.',9,(0.59,0.65,0.71,1.0))

    def _draw_graph_rebuild_confirm(self, context, g):
        x0,y0,x1,y1=g['graph_canvas']
        _rect(x0,y0,x1,y1,(0.020,0.024,0.030,0.99))
        width=x1-x0; height=y1-y0
        compact=height<330.0
        _text(x0+14,y1-23,'REPLACE AUDIO GRAPH  /  SELECT PLAYBACK PRESET',12 if compact else 15,(0.95,0.97,1.0,1.0))
        _text(x0+14,y1-40,_fit_text('Current nodes and their links will be deleted; all audio variants are kept.',width-28,9),9,(0.91,0.66,0.36,1.0))
        n=len(EVENT_GRAPH_PRESETS)
        top=y1-49.0; bottom=y0+(27.0 if compact else 43.0)
        gap=3.0 if compact else 6.0
        row_h=min(56.0, max(16.0,(top-bottom-gap*(n-1))/max(1,n)))
        selector_width=78.0 if width<590.0 else 104.0
        self._graph_preset_rects=[]
        for i,(key,name,desc) in enumerate(EVENT_GRAPH_PRESETS):
            ry1=top-i*(row_h+gap); ry0=ry1-row_h
            if ry0<y0+12.0: break
            rr=(x0+14,ry0,x1-14,ry1)
            toggle=(rr[2]-selector_width-7,ry0+3,rr[2]-7,ry1-3)
            selected=self._graph_preset_selected==key
            _rect(*rr,(0.08,0.145,0.21,1.0) if selected else (0.053,0.061,0.074,1.0))
            if selected: _rect(rr[0],ry0,rr[0]+4,ry1,(0.25,0.65,0.96,1.0))
            _text(rr[0]+13,ry1-(16.0 if compact else 21.0),_fit_text(name, max(30.0,toggle[0]-rr[0]-20.0),9 if compact else 12),(9 if compact else 12),(0.95,0.97,1.0,1.0))
            if row_h>=39.0:
                _text(rr[0]+13,ry0+8,_fit_text(desc,max(30.0,toggle[0]-rr[0]-20.0),9),9,(0.61,0.70,0.78,1.0))
            enabled=bool((self._graph_preset_3d or {}).get(key,False))
            _rect(*toggle,(0.18,0.44,0.63,1.0) if enabled else (0.105,0.115,0.13,1.0))
            _text_centered(*toggle,'3D  ON' if enabled else '3D  OFF',9 if compact else 10,(0.98,0.99,1.0,1.0))
            self._graph_preset_rects.append((key,rr,toggle))
        bottom_text=('3D ON: Emitter positioning + editable 120 m distance attenuation.'
                     if (self._graph_preset_3d or {}).get(self._graph_preset_selected,False)
                     else '3D OFF: ordinary non-positional playback.')
        _text(x0+14,y0+12,_fit_text(bottom_text,width-28,9),9,(0.64,0.74,0.82,1.0))
        self._button(g['graph_confirm_cancel'],'BACK',False,self._button_is_pressed('GRAPH_CONFIRM_CANCEL'))
        self._button(g['graph_confirm_ok'],'REPLACE GRAPH',True,self._button_is_pressed('GRAPH_CONFIRM_OK'))

    def _graph_cycle_control(self, obj, control, direction):
        opts=control.get('options') or []
        if not opts: return
        cur=self._field_value(obj,control); idx=next((i for i,(v,_l) in enumerate(opts) if v==cur),0); idx=(idx+direction)%len(opts); self._set_field_value(obj,control,opts[idx][0])

    def _graph_slider_from_mouse(self, obj, control, mx):
        x0,_y0,x1,_y1=control['rect']; ratio=_clamp((mx-x0)/max(1.0,x1-x0),0.0,1.0); mn=float(control.get('min',0)); mxv=float(control.get('max',1)); value=mn+ratio*(mxv-mn)
        if control.get('integer'): value=int(round(value))
        self._set_field_value(obj,control,value)

    def _begin_graph_text_field(self, obj, control):
        self._commit_graph_text_field()
        value=self._field_value(obj,control)
        if control.get('display')=='hex':
            try: text='0x%X'%int(value or 0)
            except Exception: text=str(value or '')
        elif control.get('parse')=='zstring':text=bytes.fromhex(value).rstrip(b'\0').decode('utf-8',errors='replace')
        elif control.get('parse')=='json_schema':
            from .editor_tools.schema import dumps
            self._refresh_logic_codec(obj);text=dumps(obj['codec'])
        else: text=str(value if value is not None else '')
        self._graph_text_control=dict(control); self._graph_text_buffer=text

    def _commit_graph_text_field(self):
        control=self._graph_text_control
        if control is None: return True
        obj=self._selected_graph_object(); text=str(self._graph_text_buffer or '').strip(); parse=control.get('parse','string')
        try:
            if parse=='string': value=text
            elif parse=='int_auto': value=int(text or '0',0) & 0xffffffff
            elif parse=='integer_value': value=int(text or '0',0)
            elif parse=='float_value': value=float(text or '0')
            elif parse=='named_id':
                try: value=int(text or '0',0)&0xffffffff
                except Exception: value=fnv1_32(text) if text else 0
            elif parse=='json_schema':
                from .editor_tools.schema import loads
                value=loads(text)
            elif parse=='zstring':
                value=(text.encode('utf-8')+b'\0').hex()
            elif parse=='hexbytes':
                compact=''.join(text.split()); bytes.fromhex(compact); value=compact
            else: value=text
            if obj is not None and self._set_field_value(obj,control,value) is False:return False
        except Exception as exc:
            self.report({'WARNING'},'Invalid value for %s: %s'%(control.get('label','field'),exc)); return False
        self._graph_text_control=None; self._graph_text_buffer=''; return True

    def _handle_graph_text_event(self, event):
        if self._graph_text_control is None: return False
        if event.value!='PRESS': return True
        if event.type in {'RET','NUMPAD_ENTER'}:
            self._commit_graph_text_field(); return True
        if event.type=='ESC':
            self._graph_text_control=None; self._graph_text_buffer=''; return True
        if getattr(event,'ctrl',False) and event.type=='C':
            self._owner_wm.clipboard=self._graph_text_buffer; return True
        if getattr(event,'ctrl',False) and event.type=='V':
            self._graph_text_buffer=str(self._owner_wm.clipboard or ''); return True
        if event.type=='BACK_SPACE':
            self._graph_text_buffer=self._graph_text_buffer[:-1]; return True
        if event.type=='DEL':
            self._graph_text_buffer=''; return True
        ch=getattr(event,'ascii','') or ''
        if ch and ch.isprintable() and len(self._graph_text_buffer)<2000000:
            self._graph_text_buffer+=ch; return True
        return True


    def _sound_parent_chain(self, sound_obj):
        """Actor-mixer hierarchy from nearest parent to farthest parent."""
        out=[]; cur=sound_obj; seen=set()
        while cur is not None and len(out)<16:
            pid=self._graph_parent_id(cur)
            if not pid or pid in seen:
                break
            seen.add(pid); _,parent=self._graph_object_by_id(pid)
            if parent is None:
                break
            if int(parent.get('type_id',0) or 0) in DIRECT_AUDIO_CONTAINER_TYPES:
                out.append(parent)
            cur=parent
        return out

    def _effective_node_reference(self, sound_obj, key):
        """Nearest authored non-zero routing/3D reference in the parent chain."""
        for obj in ([sound_obj] + self._sound_parent_chain(sound_obj)) if sound_obj is not None else []:
            n=(((obj or {}).get('params') or {}).get('node') or {})
            try: value=int(n.get(key,0) or 0)&0xffffffff
            except Exception: value=0
            if value:
                return value,obj
        return 0,None

    def _audio_sound_fields(self, sound_obj):
        if sound_obj is None: return []
        p=sound_obj.setdefault('params',{}); n=p.setdefault('node',default_node())
        fields=[
            {'kind':'section','label':'CAkSound (local object)'},
            {'kind':'slider','label':'Volume','path':('params','node','volume_db'),'min':-96.0,'max':24.0,'format':'%.1f dB','label_w':108.0},
            {'kind':'slider','label':'Pitch','path':('params','node','pitch_cents'),'min':-2400.0,'max':2400.0,'format':'%.0f ct','label_w':108.0},
            {'kind':'slider','label':'Low-pass','path':('params','node','lpf'),'min':0.0,'max':100.0,'format':'%.1f','label_w':108.0},
            {'kind':'slider','label':'High-pass','path':('params','node','hpf'),'min':0.0,'max':100.0,'format':'%.1f','label_w':108.0},
            {'kind':'slider','label':'Instances','path':('params','node','max_instances'),'min':0,'max':128,'integer':True,'format':'%d','label_w':108.0},
            {'kind':'section','label':'CAkSound 3D / Output'},
            {'kind':'toggle','label':'3D Position','path':('params','node','positioning_3d'),'label_w':108.0},
            {'kind':'cycle','label':'Spatialize','path':('params','node','spatialization_mode'),'options':[(0,'None'),(1,'Position'),(2,'Position + Orientation'),(3,'Mode 3 (raw)')],'label_w':108.0},
            {'kind':'cycle','label':'Output Bus','path':('params','node','output_bus_id'),'options':self._bank_reference_options({8,18},n.get('output_bus_id',0)),'label_w':108.0},
            {'kind':'cycle','label':'Distance','path':('params','node','attenuation_id'),'options':self._bank_reference_options({14},n.get('attenuation_id',0)),'label_w':108.0},
        ]
        # The Sound remains a separate CAkSound object, but it also sits in one
        # actor-mixer hierarchy. Parent Random/Switch/Mixer/Blend NodeBase values
        # affect its effective playback. These controls edit the exact parent
        # HIRC objects, so Graph <-> AUDIO always stays synchronized.
        for parent in self._sound_parent_chain(sound_obj):
            pid=int(parent.get('object_id',0) or 0)&0xffffffff
            label=self._graph_object_label(parent,False)
            pn=(parent.get('params') or {}).get('node') or {}
            fields += [
                {'kind':'section','label':'Inherited / parent: %s' % label,'_target_id':pid},
                {'kind':'slider','label':'Parent Volume','path':('params','node','volume_db'),'min':-96.0,'max':24.0,'format':'%.1f dB','label_w':108.0,'_target_id':pid},
                {'kind':'slider','label':'Parent Pitch','path':('params','node','pitch_cents'),'min':-2400.0,'max':2400.0,'format':'%.0f ct','label_w':108.0,'_target_id':pid},
                {'kind':'slider','label':'Parent LPF','path':('params','node','lpf'),'min':0.0,'max':100.0,'format':'%.1f','label_w':108.0,'_target_id':pid},
                {'kind':'slider','label':'Parent HPF','path':('params','node','hpf'),'min':0.0,'max':100.0,'format':'%.1f','label_w':108.0,'_target_id':pid},
                {'kind':'toggle','label':'Parent 3D','path':('params','node','positioning_3d'),'label_w':108.0,'_target_id':pid},
                {'kind':'cycle','label':'Parent Spatial','path':('params','node','spatialization_mode'),'options':[(0,'None'),(1,'Position'),(2,'Position + Orientation'),(3,'Mode 3 (raw)')],'label_w':108.0,'_target_id':pid},
                {'kind':'cycle','label':'Parent Bus','path':('params','node','output_bus_id'),'options':self._bank_reference_options({8,18},pn.get('output_bus_id',0)),'label_w':108.0,'_target_id':pid},
                {'kind':'cycle','label':'Parent Distance','path':('params','node','attenuation_id'),'options':self._bank_reference_options({14},pn.get('attenuation_id',0)),'label_w':108.0,'_target_id':pid},
            ]
        aid,att_owner=self._effective_node_reference(sound_obj,'attenuation_id'); _,att=self._graph_object_by_id(aid)
        if att is not None and int(att.get('type_id',0))==14:
            owner_label=self._graph_object_label(att_owner,False) if att_owner is not None else 'Sound chain'
            fields += [
                {'kind':'section','label':'Effective 3D Distance Profile • %s' % owner_label,'_target_id':aid},
                {'kind':'slider','label':'Mid Dist.','special':'atten_mid','min':0.0,'max':500.0,'format':'%.1f m','label_w':108.0,'_target_id':aid},
                {'kind':'slider','label':'Max Dist.','special':'atten_max','min':0.1,'max':1000.0,'format':'%.1f m','label_w':108.0,'_target_id':aid},
                {'kind':'slider','label':'End Gain','special':'atten_end_gain','min':-96.0,'max':12.0,'format':'%.1f dB','label_w':108.0,'_target_id':aid},
            ]
        emitter_volume=self._prefab_emitter_volume()
        if emitter_volume is not None:
            fields += [
                {'kind':'section','label':'Prefab Sound3D (N-panel)'},
                {'kind':'slider','label':'Emitter Volume','special':'prefab_emitter_volume','min':0.0,'max':4.0,'format':'%.2f','label_w':108.0},
                {'kind':'info','label':'Linked','text':'Same BW::Sound3DComponent Volume shown in the Prefab N-panel.'},
            ]
        return fields

    def _audio_control_target(self, control, fallback=None):
        tid=int(control.get('_target_id',0) or 0)&0xffffffff
        if tid:
            _,obj=self._graph_object_by_id(tid); return obj
        return fallback

    def _draw_audio_sound_panel(self, context, g):
        x0,y0,x1,y1=g['audio_props']; _rect(x0,y0,x1,y1,(0.026,0.031,0.039,0.98)); self._audio_sound_controls=[]; self._audio_sound_name_rect=None
        st=self._selected_state(); sound=self._sound_object_for_state(st)
        title_size=11 if (x1-x0)<300.0 else 12
        _text(x0+14,y1-23,_fit_text('SELECTED SOUND SETTINGS',max(20.0,x1-x0-28.0),title_size),title_size,(0.72,0.80,0.87,1.0))
        if st is None:
            _text(x0+12,y1-45,'Select an audio variant.',9,(0.62,0.68,0.74,1.0)); self._audio_props_scroll_max=0.0; return
        mid=self._variant_media_id(st); sname=self._sound_display_name(sound) if sound else 'No HIRC Sound match'
        self._audio_sound_name_rect=(x0+12,y1-58,x1-12,y1-34)
        self._button(self._audio_sound_name_rect,sname,True,False)
        media_name=str((st.get('variant') or {}).get('name') or '').strip()
        meta=('Media %u'%mid) + ((' • '+media_name) if media_name and media_name!=sname else '')
        _text(x0+14,y1-73,_fit_text(meta+'   • click CAkSound name to copy',max(20.0,x1-x0-28.0),8),8,(0.54,0.64,0.72,1.0))
        if sound is None:
            _text(x0+12,y1-78,'Waveform editing still works; no editable Sound node was matched.',8,(0.74,0.66,0.48,1.0)); self._audio_props_scroll_max=0.0; return
        fields=self._audio_sound_fields(sound); top=y1-88.0; bottom=y0+8.0
        compact_panel=(x1-x0)<330.0 or (y1-y0)<220.0
        row_h=34.0 if compact_panel else 38.0; sec_h=25.0 if compact_panel else 29.0
        total=sum(sec_h if f.get('kind') in {'section','info'} else row_h for f in fields)
        available=max(1.0,top-bottom); self._audio_props_scroll_max=max(0.0,total-available); self._audio_props_scroll=_clamp(self._audio_props_scroll,0.0,self._audio_props_scroll_max)
        yy=top+self._audio_props_scroll
        saved=self._graph_controls; self._graph_controls=[]
        try:
            for f in fields:
                h=sec_h if f.get('kind') in {'section','info'} else row_h; r=(x0+10,yy-h,x1-10,yy); yy-=h
                if r[1]<bottom or r[3]>top: continue
                target=self._audio_control_target(f,sound)
                before=len(self._graph_controls); self._draw_graph_control(target,f,r)
                for c in self._graph_controls[before:]:
                    c['_target_id']=int((target or {}).get('object_id',0))&0xffffffff
            self._audio_sound_controls=list(self._graph_controls)
        finally:
            self._graph_controls=saved
        if self._audio_props_scroll_max>0.5:
            sx=x1-5.0; _rect(sx,bottom,sx+3,top,(0.08,0.09,0.11,1.0)); frac=_clamp(available/(available+self._audio_props_scroll_max),0.16,1.0); hh=available*frac; pos=(self._audio_props_scroll/max(1.0,self._audio_props_scroll_max))*(available-hh); _rect(sx,top-hh-pos,sx+3,top-pos,(0.46,0.51,0.57,1.0))

    def _axis_max(self, state):
        return max(1e-9, float(state.get('axis_max') or state.get('duration') or 1.0))

    def _time_to_x(self, state, seconds, rect):
        """Fixed timeline mapping shared by yellow handles and green output.

        Critically, axis_max is created when the variant is opened and is NEVER
        changed by green Output Size movement. Therefore green cannot move yellow.
        """
        x0, _, x1, _ = rect
        return x0 + _clamp(float(seconds) / self._axis_max(state), 0.0, 1.0) * (x1 - x0)

    def _x_to_time(self, state, x, rect):
        x0, _, x1, _ = rect
        return _clamp((float(x) - x0) / max(1.0, x1 - x0), 0.0, 1.0) * self._axis_max(state)

    def _size_natural_ratio(self, state):
        # Natural duration keeps the same comfortable starting position used by
        # the previous editor. The far-right stop is reserved for stretch.
        duration=max(1e-9,float(state.get('duration') or 0.0))
        return _clamp(duration / self._axis_max(state), 0.10, 0.90)

    def _max_green_target(self, state):
        return _max_green_target_for_duration(state.get('duration') or 0.0)

    def _target_to_size_ratio(self, state, target):
        duration=max(1e-9,float(state.get('duration') or 0.0))
        target=_clamp(float(target), 0.0, self._max_green_target(state))
        r0=self._size_natural_ratio(state)
        if target <= duration:
            return r0 * (target / duration)
        max_target=self._max_green_target(state)
        if max_target <= duration + 1e-12:
            return r0
        t=(target-duration)/(max_target-duration)
        return r0 + (_GREEN_MAX_RATIO-r0)*_clamp(t,0.0,1.0)

    def _size_ratio_to_target(self, state, ratio):
        duration=max(1e-9,float(state.get('duration') or 0.0))
        r0=self._size_natural_ratio(state)
        r=_clamp(float(ratio),0.0,_GREEN_MAX_RATIO)
        if r <= r0:
            return duration * (r / max(1e-12,r0))
        max_target=self._max_green_target(state)
        t=(r-r0)/max(1e-12,_GREEN_MAX_RATIO-r0)
        return duration + (max_target-duration)*_clamp(t,0.0,1.0)

    def _size_x(self, state, rect):
        x0,_,x1,_=rect
        r=self._target_to_size_ratio(state,state['target_duration'])
        return x0 + _clamp(r,0.0,_GREEN_MAX_RATIO)*(x1-x0)

    def _source_time_to_wave_x(self, state, seconds, rect):
        # Yellow SOURCE coordinates are completely independent from green size.
        return self._time_to_x(state, seconds, rect)

    def _wave_x_to_source_time(self, state, x, rect):
        return self._x_to_time(state, x, rect)

    def _load_wave(self,state):
        if not state or not state.get('wave_pending'):return bool(state and not state.get('wave_error'))
        try:
            variant=state['variant']; source=state.get('source')
            if variant.get('kind')=='IMPORTED_WEM':
                # Cache the packed bank once per editor session; never unpack it for every row.
                from .bank_scanner import bank_from_locator
                from .audio_edit import _cache_dir
                from pathlib import Path
                key=json.dumps(source,sort_keys=True)
                if self._wave_bank_key!=key:
                    self._wave_bank=bank_from_locator(source);self._wave_bank_key=key
                    self._wave_media_index={e.media_id:e for e in self._wave_bank.didx_entries()}
                mid=self._variant_media_id(state);entry=self._wave_media_index.get(mid);data=self._wave_bank.chunk('DATA')
                if entry is None or data is None or entry.offset+entry.size>len(data.payload):raise RuntimeError('Embedded WEM %u is unavailable'%mid)
                blob=data.payload[entry.offset:entry.offset+entry.size]
                path=os.path.join(_cache_dir('lazy_wem_v1'),hashlib.sha1(blob).hexdigest()+'.wem')
                if not os.path.isfile(path):Path(path).write_bytes(blob)
                variant['audio_path']=path;variant['audio_backend']='IMPORTED_WEM';variant['audio_source_ext']='.wem'
            env=variant_waveform_envelope({'source':source},variant,bins=min(1000,max(256,int(self._window_region.width))))
            state.update(_state_from_variant(variant,source=source,env=env))
            return True
        except Exception as exc:
            state['wave_pending']=False;state['wave_error']=str(exc)
            print('[WoT Sound IO] waveform: %s'%exc)
            return False

    def _load_visible_wave(self):
        if self._closed or self._tab!='AUDIO' or self._drag or self._audio_link_picker:return
        now=time.monotonic()
        if now<getattr(self,'_next_wave_time',0.):return
        indices=self._audio_visible_indices(); rows=self._geometry()['rows']
        visible=indices[self._scroll:self._scroll+len(rows)]
        if self._selected in visible:visible=[self._selected]+[i for i in visible if i!=self._selected]
        for i in visible:
            state=self._states[i]
            if state.get('wave_pending'):
                self._load_wave(state);self._next_wave_time=time.monotonic()+.20;self._area.tag_redraw();break

    def _draw_output_wave(self, state, rect, selected=False):
        x0, y0, x1, y1 = rect
        _rect(x0, y0, x1, y1, (0.025,0.031,0.040,1.0))
        mid=(y0+y1)*0.5; amp=(y1-y0)*0.34
        _line(x0,mid,x1,mid,(0.25,0.29,0.34,1.0),1.0)

        if state.get('wave_pending') or state.get('wave_error'):
            _text_centered(x0,y0,x1,y1,'Loading waveform…' if state.get('wave_pending') else 'Preview unavailable',9,(.60,.67,.74,1))
            return
        duration=max(1e-12,float(state['duration']))
        target=max(0.0,float(state['target_duration']))
        if target <= 1e-12:
            target = duration
        trim_in=max(0.0,float(state['trim_in']))
        trim_out=max(trim_in,float(state['trim_out']))

        # GREEN FIRST: the whole source is mapped to target_duration. This is
        # the ONLY time-scale operation. target may be smaller OR larger than
        # the source. Yellow never participates in this scale calculation.
        green_scale = target / duration
        output_end_x=self._size_x(state,rect)
        rendered_end_x=output_end_x
        _line(output_end_x,y0,output_end_x,y1,(0.32,0.60,0.40,0.65),1.0)

        if rendered_end_x < x1:
            _rect(rendered_end_x,y0,x1,y1,(0.018,0.022,0.029,1.0))
            _line(rendered_end_x,y0,rendered_end_x,y1,(0.17,0.19,0.22,1.0),1.0)
            if selected and (x1-rendered_end_x)>48:
                _text(rendered_end_x+7,y0+5,'SILENCE',8,(0.38,0.42,0.47,1.0))

        env=state['env']; mins=env.get('mins') or []; maxs=env.get('maxs') or []; n=min(len(mins),len(maxs))
        if n and target>1e-9:
            peak=max([max(abs(float(mins[i])),abs(float(maxs[i]))) for i in range(n)] + [0.025])
            gain=min(32.0,(1.0/peak)*0.92)
            coords=[]; top=[]; bottom=[]
            for i in range(n):
                src_t=(float(i)/max(1.0,float(n-1)))*duration
                # Only GREEN determines waveform horizontal geometry. Draw the
                # complete source into the visual width represented by its green
                # handle; yellow coordinates remain on their fixed source axis.
                frac=src_t/duration
                x=x0 + frac*(output_end_x-x0)
                lo=_clamp(float(mins[i])*gain,-1.0,1.0); hi=_clamp(float(maxs[i])*gain,-1.0,1.0)
                yy0=mid+lo*amp; yy1=mid+hi*amp
                coords.extend(((x,yy0),(x,yy1))); top.append((x,yy1)); bottom.append((x,yy0))
            _lines(coords,(0.76,0.88,1.0,1.0) if selected else (0.56,0.70,0.85,0.88),1.2)
            try:
                sh=_shader()
                for cc,col in ((top,(0.92,0.97,1.0,0.95)),(bottom,(0.60,0.80,1.0,0.88))):
                    if len(cc)>1:
                        batch=batch_for_shader(sh,'LINE_STRIP',{'pos':cc}); sh.bind(); sh.uniform_float('color',col); batch.draw(sh)
            except Exception:
                pass

        # YELLOW SECOND: pure final-timeline gate. It never changes the waveform
        # positions above. Shade muted areas, then draw independent handles.
        if selected:
            lx=self._source_time_to_wave_x(state,trim_in,rect)
            rx=self._source_time_to_wave_x(state,trim_out,rect)
            full_yellow=(trim_in <= 1e-9 and trim_out >= duration-1e-9)
            if not full_yellow:
                if lx > x0:
                    _rect(x0,y0,min(lx,x1),y1,(0.0,0.0,0.0,0.46))
                if rx < x1:
                    _rect(max(rx,x0),y0,x1,y1,(0.0,0.0,0.0,0.46))
            _line(lx,y0-3,lx,y1+3,(1.0,0.79,0.20,1.0),3.0)
            _line(rx,y0-3,rx,y1+3,(1.0,0.79,0.20,1.0),3.0)
            _rect(lx-5,y1-8,lx+5,y1+3,(1.0,0.79,0.20,1.0))
            _rect(rx-5,y1-8,rx+5,y1+3,(1.0,0.79,0.20,1.0))
    def _button(self, rect, text, active=False, pressed=False):
        x0,y0,x1,y1=rect
        label,font_size=_fit_font_and_text(text,max(8.0,x1-x0-12.0),11,8)
        if pressed:
            base=(0.29,0.56,0.82,1.0) if active else (0.30,0.34,0.40,1.0)
            _rect(x0+2,y0+2,x1-2,y1-2,base)
            _line(x0+3,y1-3,x1-3,y1-3,(0.78,0.88,1.0,0.92),2.0)
            _text_centered(x0+2,y0+1,x1-2,y1-3,label,font_size,(1.0,1.0,1.0,1.0))
        else:
            _rect(x0,y0,x1,y1,(0.18,0.39,0.60,1.0) if active else (0.13,0.14,0.16,1.0))
            _text_centered(x0,y0,x1,y1,label,font_size,(0.96,0.96,0.97,1.0))

    def _button_is_pressed(self, name):
        return self._pressed_button == name and time.monotonic() < self._press_until

    def _clear_press_timer(self, context):
        if self._press_timer is not None:
            try:
                (self._owner_wm or context.window_manager).event_timer_remove(self._press_timer)
            except Exception:
                pass
        self._press_timer=None

    def _schedule_button_action(self, context, name, action):
        # One deliberate press at a time avoids double-firing when users click
        # and hit a shortcut nearly simultaneously.
        self._clear_press_timer(context)
        self._pressed_button=name
        self._pending_action=action
        self._press_until=time.monotonic()+_BUTTON_PRESS_SECONDS
        try:
            self._press_timer=context.window_manager.event_timer_add(_BUTTON_PRESS_SECONDS,window=context.window)
        except Exception:
            self._press_timer=None
        try:
            self._area.tag_redraw()
        except Exception:
            pass
        if self._press_timer is None:
            # Rare fallback: do not leave controls dead if Blender refuses to
            # create a WM timer.  The pressed frame is still requested above.
            self._press_until=time.monotonic()

    def _consume_pending_button_action(self, context, force=False):
        """Run a queued button action once the visual press delay has elapsed.

        Blender does not guarantee that Event.timer compares by identity with the
        Timer object returned by event_timer_add on every build.  Do not depend on
        that.  The pending action + monotonic deadline are the source of truth.
        """
        if not self._pending_action:
            return None
        if not force and time.monotonic() < self._press_until:
            return None
        action=self._pending_action
        self._clear_press_timer(context)
        self._pressed_button=None
        self._pending_action=None
        self._press_until=0.0
        return self._run_button_action(context,action)

    def _run_button_action(self, context, action):
        st=self._selected_state()
        if action=='PLAY':
            self._preview(context); return {'RUNNING_MODAL'}
        if action=='NATURAL':
            if st and self._load_wave(st): st['target_duration']=max(self._min_time(context),st['duration'])
            return {'RUNNING_MODAL'}
        if action=='CANCEL':
            self._cleanup(context); return {'CANCELLED'}
        if action=='APPLY':
            ok=self._apply(context); self._cleanup(context); return {'FINISHED'} if ok else {'CANCELLED'}
        if action=='REPLACE_AUDIO':
            try:
                import uuid
                if not st or not self._variant_sound_id(st):return {'RUNNING_MODAL'}
                rec=dict(load_project(self._collection).get('events',{}).get(self.event_name,{}) or {})
                rec['variants']=[dict(state['variant'],audio_edit=_settings_for_state(state)) for state in self._states]
                rec['selected_variant']=self._selected;rec['hirc_graph']=self._graph
                if self._graph_dirty:rec['hirc_graph_dirty']=True
                token=uuid.uuid4().hex;sid=self._variant_sound_id(st)
                target=int((self._selected_graph_object() or {}).get('object_id',0))&0xffffffff
                if not self._graph_audio_available(self._selected_graph_object()):target=sid
                _REPLACE_SESSIONS[token]={'record':rec,'sid':sid,'target':target,'dirty':self._graph_dirty,'event':self.event_name,'collection':self.collection_name}
                self._cleanup(context)
                bpy.ops.wot_sound.replace_audio('INVOKE_DEFAULT',resume_token=token)
                return {'FINISHED'}
            except Exception as exc:
                self.report({'ERROR'},str(exc));return {'CANCELLED'} if self._closed else {'RUNNING_MODAL'}
        if action=='ADD_NEW':
            # File selection is an external Blender operator, so carry the whole
            # in-modal Event state into it instead of APPLYing early. If the user
            # cancels the file browser, the Wwise project remains untouched.
            try:
                project=load_project(self._collection); rec=dict(project.setdefault('events',{}).get(self.event_name,{}) or {})
                variants=[]
                for state in self._states:
                    v=dict(state['variant']); v['audio_edit']=_settings_for_state(state); variants.append(v)
                rec['variants']=variants; rec['selected_variant']=self._selected; rec['mode']='EDITABLE_VARIANTS' if rec.get('source') else 'DIRECT_AUDIO'
                rec['hirc_graph']=copy.deepcopy(self._graph or {})
                if self._graph_dirty: rec['hirc_graph_dirty']=True
                staged=json.dumps(rec,ensure_ascii=False,separators=(',',':'))
            except Exception as exc:
                traceback.print_exc(); self.report({'ERROR'},str(exc)); return {'RUNNING_MODAL'}
            cname=self.collection_name; ename=self.event_name; target=int(self._audio_target_container_id or 0)&0xFFFFFFFF; self._cleanup(context)
            target_prop=target if target<=0x7FFFFFFF else target-0x100000000
            try: bpy.ops.wot_sound.add_variant('INVOKE_DEFAULT',event_name=ename,collection_name=cname,reopen_editor=True,target_hirc_id=target_prop,staged_record_json=staged)
            except Exception as exc: self.report({'ERROR'},str(exc))
            return {'FINISHED'}
        if action=='GRAPH_ADD':
            self._graph_view='ADD'; self._graph_text_control=None; return {'RUNNING_MODAL'}
        if action=='GRAPH_EDIT':
            if self._graph_selected<0: return {'RUNNING_MODAL'}
            self._begin_graph_inspector(); return {'RUNNING_MODAL'}
        if action=='GRAPH_AUDIO':
            if self._is_bank_mode():
                owner=self._graph_event_name_for_object(self._selected_graph_object())
                if not owner:
                    self.report({'WARNING'},'Select an Event or an object owned by an Event'); return {'RUNNING_MODAL'}
                cname=self.collection_name; self._cleanup(context)
                try: bpy.ops.wot_sound.edit_audio('INVOKE_DEFAULT',event_name=owner,collection_name=cname,editor_scope='EVENT',start_tab='HIRC')
                except Exception as exc: self.report({'ERROR'},str(exc))
                return {'FINISHED'}
            if not self._open_graph_selection_in_audio():
                self.report({'WARNING'},'This HIRC node has no Sound AUDIO scope')
            return {'RUNNING_MODAL'}
        if action=='GRAPH_BACK' or action=='GRAPH_DISCARD':
            if self._graph_view=='INSPECTOR': self._discard_graph_inspector()
            else: self._graph_view='CANVAS'
            return {'RUNNING_MODAL'}
        if action=='GRAPH_SAVE':
            self._save_graph_inspector(); return {'RUNNING_MODAL'}
        if action=='GRAPH_DEL':
            if self._graph_selected<0: return {'RUNNING_MODAL'}
            selected=self._selected_graph_object()
            if (not self._is_bank_mode() and selected is not None and int(selected.get('type_id',0))==4 and int(selected.get('object_id',0) or 0)==int((self._graph or {}).get('root_event_id',0) or 0)):
                self.report({'WARNING'},'The selected Event root belongs to this Event editor. Delete the Prefab Sound row or use Bank Graph / Pro Mode.'); return {'RUNNING_MODAL'}
            try:
                self._graph=remove_graph_object(self._graph,self._graph_selected); self._graph_selected=int(self._graph.get('selected',-1)); self._graph_dirty=True; self._rebuild_graph_parent_links()
            except Exception as exc: self.report({'WARNING'},str(exc))
            return {'RUNNING_MODAL'}
        if action=='GRAPH_RESET':
            if not self._states:
                self.report({'WARNING'},'Add at least one sound in AUDIO before choosing a preset')
                return {'RUNNING_MODAL'}
            known={item[0] for item in EVENT_GRAPH_PRESETS}
            current=str((self._graph or {}).get('preset') or 'RANDOM')
            self._graph_preset_selected=current if current in known else 'RANDOM'
            self._graph_preset_3d={key:False for key,_,_ in EVENT_GRAPH_PRESETS}
            self._graph_preset_3d[self._graph_preset_selected]=bool((self._graph or {}).get('preset_3d',False))
            self._graph_view='REBUILD_CONFIRM'; return {'RUNNING_MODAL'}
        if action=='GRAPH_CONFIRM_CANCEL':
            self._graph_view='CANVAS'; return {'RUNNING_MODAL'}
        if action=='GRAPH_CONFIRM_OK':
            variants=[dict(st['variant']) for st in self._states]
            try:
                replacement=create_preset_event_graph(
                    self.event_name,variants,self._graph_preset_selected,
                    bool((self._graph_preset_3d or {}).get(self._graph_preset_selected,False)),
                    old_graph=self._graph)
                # Keep AUDIO variant <-> CAkSound IDs in sync. The old imported
                # Sound identity is recorded separately for provenance. Never
                # keep referring to a deleted HIRC Sound when inspecting AUDIO.
                for idx,state in enumerate(self._states):
                    old_sid=int(state['variant'].get('sound_id') or 0)
                    new_sid=next(int(o['object_id']) for o in replacement['objects']
                                 if o.get('role')=='variant:%d'%idx)
                    if old_sid and old_sid!=new_sid and not state['variant'].get('source_sound_id'):
                        state['variant']['source_sound_id']=old_sid
                    state['variant']['sound_id']=new_sid
                self._graph=replacement
                self._graph_selected=int(replacement.get('selected',-1))
                self._graph_scroll=0; self._graph_dirty=True; self._graph_view='CANVAS'
                self._audio_filter_indices=None; self._audio_filter_sound_ids=None
                self._audio_filter_media_ids=None; self._audio_target_container_id=0
                self._audio_target_resource_id=0
            except Exception as exc:
                traceback.print_exc(); self.report({'ERROR'},'Unable to create graph preset: %s'%exc)
            return {'RUNNING_MODAL'}
        if action=='DEL':
            if self._selected>=0 and self._selected < len(self._states or []):
                victim_index=int(self._selected); victim=self._states[victim_index]
                try:
                    self._graph=remove_variant_sound(self._graph,victim_index,self._variant_sound_id(victim))
                    self._graph_dirty=True; self._rebuild_graph_parent_links()
                except Exception:
                    traceback.print_exc()
                self._states.pop(victim_index)
                if self._states:
                    self._selected=max(0,min(len(self._states)-1,victim_index))
                else:
                    self._selected=-1
                # Recompute the active graph filter after Sound removal.
                if self._audio_target_container_id:
                    _,target_obj=self._graph_object_by_id(self._audio_target_container_id)
                    if target_obj is not None:
                        self._audio_filter_indices=self._graph_matching_audio_indices(target_obj)
                self._scroll=max(0,min(max(0,len(self._states)-_VISIBLE_ROWS),self._scroll))
            return {'RUNNING_MODAL'}
        return {'RUNNING_MODAL'}

    def _draw_audio_body(self, context, g):
        px0,py0,px1,py1=g['panel']; indices=self._audio_visible_indices(); total=len(self._states or [])
        header='SOUNDS  %d' % len(indices)
        if self._audio_filter_indices is not None: header += ' / %d   • %s' % (total,self._audio_filter_label)
        header_size=10 if g.get('narrow_w') else 12
        _text(g['list'][0],g.get('audio_header_y',g['list'][3]+9),_fit_text(header,max(20.0,g['list'][2]-g['list'][0]),header_size),header_size,(0.80,0.84,0.88,1.0))
        can_new=False; can_existing=False
        if self._audio_target_container_id:
            _ti,_to=self._graph_object_by_id(self._audio_target_container_id)
            can_new=self._graph_audio_can_create_new(_to)
        if self._audio_link_target_id:
            _li,_lo=self._graph_object_by_id(self._audio_link_target_id)
            can_existing=self._graph_audio_can_link_existing(_lo)
        self._button(g['add_new'],'+ NEW SOUND',can_new,self._button_is_pressed('ADD_NEW'))
        self._button(g['add_existing'],'+ EXISTING',can_existing,self._button_is_pressed('ADD_EXISTING'))
        self._button(g['del'],'−',False,self._button_is_pressed('DEL'))
        self._row_rects=[]; self._replace_rects=[]; visible_rows=len(g['rows'])
        if not indices:
            r=g['rows'][0]; _rect(*r,(0.025,0.031,0.040,1.0))
            if can_new and can_existing:
                msg='No affected Sound yet — create a new Sound from audio or bind an existing bank Sound'
            elif can_existing:
                msg='No affected Sound yet — bind an existing Sound from this BNK'
            elif can_new:
                msg='No affected Sound yet — create a new Sound from an audio file'
            else:
                msg='This node currently resolves to no editable CAkSound'
            _text_centered(*r,msg,10,(0.68,0.72,0.76,1.0))
        else:
            max_scroll=max(0,len(indices)-visible_rows); self._scroll=max(0,min(max_scroll,self._scroll))
            for slot,r in enumerate(g['rows']):
                pos=self._scroll+slot
                if pos>=len(indices): break
                idx=indices[pos]; state=self._states[idx]; selected=(idx==self._selected)
                replace_rect=(r[2]-24,r[1],r[2],r[3]);r=(r[0],r[1],r[2]-28,r[3])
                if selected: _rect(r[0]-3,r[1]-3,r[2]+3,r[3]+3,(1.0,0.75,0.14,1.0))
                self._draw_output_wave(state,r,selected)
                sound=self._sound_object_for_state(state)
                sname=self._sound_display_name(sound) if sound else ('Sound %u'%self._variant_sound_id(state) if self._variant_sound_id(state) else 'Unmatched Sound')
                media_name=str((state.get('variant') or {}).get('name') or '').strip()
                _text(r[0]+8,r[3]-17,_fit_text(sname,max(10,(r[2]-r[0])*.58-12),11),11,(1.0,0.86,0.34,1.0) if selected else (0.80,0.83,0.86,1.0))
                if media_name and media_name!=sname:
                    _text(r[0]+8,r[1]+8,_fit_text('media: '+media_name,max(10,r[2]-r[0]-16),8),8,(0.56,0.63,0.70,1.0))
                fps=_fps(context); meta='…' if state.get('wave_pending') or state.get('wave_error') else '%.3fs / %df' % (state['target_duration'],int(round(state['target_duration']*fps))); mw,_=_dims(meta,10); _text(r[2]-mw-9,r[3]-18,meta,10,(0.66,0.70,0.74,1.0)); self._row_rects.append((idx,r))
                sound_id=self._variant_sound_id(state)
                if sound_id and sound is not None and int((sound.get('params') or {}).get('plugin_id',0x10001))&15==1:
                    _rect(*replace_rect,(.13,.20,.27,1))
                    cx=(replace_rect[0]+replace_rect[2])*.5;cy=(replace_rect[1]+replace_rect[3])*.5;col=(.80,.91,1,1)
                    _lines(((cx-6,cy+3),(cx+6,cy+3),(cx+3,cy+6),(cx+6,cy+3),(cx+3,cy),(cx+6,cy+3),(cx+6,cy-3),(cx-6,cy-3),(cx-3,cy),(cx-6,cy-3),(cx-3,cy-6),(cx-6,cy-3)),col,1.4)
                    self._replace_rects.append((idx,replace_rect))
            if len(indices)>visible_rows:
                lx=g['list'][2]+5; ly0=g['list'][1]; ly1=g['list'][3]; _rect(lx,ly0,lx+4,ly1,(0.10,0.11,0.13,1.0)); frac=visible_rows/float(len(indices)); hh=(ly1-ly0)*frac; pos=(self._scroll/float(max_scroll or 1))*((ly1-ly0)-hh); _rect(lx,ly1-hh-pos,lx+4,ly1-pos,(0.46,0.50,0.56,1.0))
        self._draw_audio_sound_panel(context,g)
        st=self._selected_state(); sx0,sy0,sx1,sy1=g['size']; _text(sx0,sy1+15,'OUTPUT SIZE',11,(0.84,0.87,0.91,1.0))
        if st and not st.get('wave_pending') and not st.get('wave_error'):
            fps=_fps(context); txt='%.3fs / %df' % (st['target_duration'],int(round(st['target_duration']*fps))); tw,_=_dims(txt,10); _text(sx1-tw,sy1+15,txt,10,(0.78,0.82,0.86,1.0)); hx=self._size_x(st,g['size']); _rect(sx0,sy0,sx1,sy1,(0.065,0.073,0.085,1.0)); _rect(sx0,sy0,hx,sy1,(0.19,0.49,0.31,1.0)); _line(hx,sy0-5,hx,sy1+5,(0.98,0.98,0.98,1.0),4.0); natural=max(0.0,st['trim_out']-st['trim_in']); _text(sx0,sy0-17,'trim %.3fs..%.3fs   selected %.3fs' % (st['trim_in'],st['trim_out'],natural),9,(0.61,0.65,0.69,1.0))
        else: _rect(sx0,sy0,sx1,sy1,(0.065,0.073,0.085,1.0))
        self._button(g['play'],'PLAY [Space]',False,self._button_is_pressed('PLAY')); self._button(g['natural'],'NATURAL SIZE [R]',False,self._button_is_pressed('NATURAL'))
        footer='Right-side arrows: Replace Audio (keeps Sound ID and links) • + Add Sound • − Remove Sound'
        _text(px0+14,py0+7,_fit_text(footer,max(20.0,px1-px0-28.0),8),8,(0.59,0.63,0.68,1.0))
        self._draw_audio_link_picker(g)

    def _draw_graph_body(self, context, g):
        x0,y0,x1,y1=g['graph_canvas']
        if self._graph_view=='CANVAS':
            body_title=('BANK GRAPH / PRO  •  all Events + HIRC 02–22' if self._is_bank_mode() else 'EVENT GRAPH  •  Event → Event Action → Playback Logic → Shared Output / FX')
            body_size=10 if (x1-x0)<700.0 else 12
            _text(x0,y1+12,_fit_text(body_title,max(30.0,x1-x0),body_size),body_size,(0.80,0.84,0.88,1.0))
        if self._graph_view=='INSPECTOR': self._draw_graph_inspector(context,g)
        elif self._graph_view=='ADD': self._draw_graph_palette(context,g)
        elif self._graph_view=='REBUILD_CONFIRM': self._draw_graph_rebuild_confirm(context,g)
        else:
            self._graph_view='CANVAS'; self._draw_graph_canvas(context,g)

    def _draw(self):
        global _UI_FONT_SCALE
        if self._closed: return
        context=bpy.context
        try:
            if context.area is None or self._area is None or context.area.as_pointer()!=self._area.as_pointer() or context.region is None or context.region.type!='WINDOW': return
            self._draw_index()
            g=self._geometry(); px0,py0,px1,py1=g['panel']; hx0,hy0,hx1,hy1=g['header']; wr=self._refresh_window_region(); _UI_FONT_SCALE=_clamp(min((px1-px0)/1000.0,(py1-py0)/650.0),.72,1.15); gpu.state.blend_set('ALPHA')
            _rect(0,0,float(wr.width),float(wr.height),(0,0,0,0.12)); _rect(px0,py0,px1,py1,(0.022,0.025,0.030,0.94)); _rect(hx0,hy0,hx1,hy1,(0.006,0.007,0.009,1.0))
            # Bottom-right drag grip: users can resize the custom editor just
            # like a floating window. Double-clicking it returns to auto-size.
            gx0,gy0,gx1,gy1=g['resize_grip_br']
            _line(gx0+6,gy0+3,gx1-3,gy1-6,(0.42,0.46,0.52,0.95),1.2)
            _line(gx0+11,gy0+3,gx1-3,gy1-11,(0.42,0.46,0.52,0.95),1.2)
            lx0,ly0,lx1,ly1=g['resize_grip_bl']
            _line(lx0+3,ly1-6,lx1-6,ly0+3,(0.42,0.46,0.52,0.95),1.2)
            _line(lx0+3,ly1-11,lx1-11,ly0+3,(0.42,0.46,0.52,0.95),1.2)
            title='Wwise Bank Graph — PRO' if self._is_bank_mode() else 'Wwise Sound Bank Editor'
            subtitle='Complete bank hierarchy / Event + HIRC 02–22 authoring' if self._is_bank_mode() else 'Audio + visual HIRC 02–22 authoring'
            compact=bool(g.get('compact_w'))
            title_size=14 if compact else 17
            _text(px0+18 if compact else px0+22,py1-29 if compact else py1-31,_fit_text(title,(px1-px0)*.56,title_size),title_size,(0.98,0.98,0.98,1.0))
            if not compact:
                _text(px0+22,py1-45,subtitle,9,(0.67,0.69,0.73,1.0))
            right='ALL EVENTS' if self._is_bank_mode() else self.event_name
            if compact:
                right=(right[:24]+'…') if len(right)>25 else right
                tw,_=_dims(right,9)
                if tw < max(80.0,(px1-px0)*0.38): _text(px1-tw-18,py1-27,right,9,(0.75,0.80,0.84,1.0))
            else:
                right=_fit_text(right,(px1-px0)*.38,11);tw,_=_dims(right,11); _text(px1-tw-20,py1-29,right,11,(0.75,0.80,0.84,1.0))
            if not self._is_bank_mode():
                audio_available=self._graph_audio_available(self._selected_graph_object()) or bool(self._audio_filter_indices is not None)
                self._button(g['tab_audio'],'AUDIO' if audio_available else 'AUDIO — SELECT SOUND CONTEXT',self._tab=='AUDIO' and audio_available,False)
            self._button(g['tab_hirc'],'BANK GRAPH' if self._is_bank_mode() else 'SOUND GRAPH',self._tab=='HIRC',False)
            if self._tab=='HIRC': self._draw_graph_body(context,g)
            else: self._draw_audio_body(context,g)
            if self._tab!='HIRC' or self._graph_view=='CANVAS':
                self._button(g['cancel'],'CANCEL [Esc]',False,self._button_is_pressed('CANCEL')); self._button(g['apply'],'APPLY [Enter]',True,self._button_is_pressed('APPLY'))
        except Exception: traceback.print_exc()
        finally:
            self._frame_index=None;self._frame_parents=None;self._frame_memo=None
            _UI_FONT_SCALE=1.0
            try: gpu.state.blend_set('NONE')
            except Exception: pass

    def _owner_valid(self):
        try:
            return (not self._closed and self._owner_window is not None
                    and any(w.as_pointer() == self._owner_window.as_pointer() for w in self._owner_wm.windows)
                    and self._owner_window.screen.as_pointer() == self._owner_screen
                    and self._area is not None and self._area.type == 'VIEW_3D'
                    and any(a.as_pointer() == self._area.as_pointer() for a in self._owner_window.screen.areas)
                    and self._area.spaces.active.as_pointer() == self._space.as_pointer())
        except (ReferenceError, RuntimeError, AttributeError, TypeError):
            return False

    def cancel(self, context):
        self._cleanup(context)

    def _cleanup(self, context):
        global _ACTIVE_EDITOR
        if self._closed: return
        self._closed=True
        self._wave_bank=None;self._wave_bank_key=None;self._wave_media_index={}
        if _ACTIVE_EDITOR is self: _ACTIVE_EDITOR=None
        self._clear_press_timer(context)
        if self._lifetime_timer is not None:
            try: self._owner_wm.event_timer_remove(self._lifetime_timer)
            except (ReferenceError, RuntimeError, AttributeError): pass
            self._lifetime_timer=None
        if self._preview_handle is not None:
            try: self._preview_handle.stop()
            except Exception: pass
            self._preview_handle=None
        self._pressed_button=None
        self._pending_action=None
        try:
            if self._space is not None and self._prev_show_region_ui is not None: self._space.show_region_ui=bool(self._prev_show_region_ui)
        except Exception: pass
        if self._handler is not None:
            try: bpy.types.SpaceView3D.draw_handler_remove(self._handler,'WINDOW')
            except Exception: pass
            self._handler=None
        try:
            if self._area is not None: self._area.tag_redraw()
        except Exception: pass

    def _save(self):
        if self._is_bank_mode():
            result=apply_bank_graph(self._collection,self._graph or {})
            # Keep the serialized Prefab synchronized with Event existence. New
            # Pro-mode Events become Sequence-less Sound3D emitters; removed
            # Events remove their prefab references/tracks.
            try:
                from .bank_editor import is_bank_collection, sync_event_objects
                if is_bank_collection(self._collection):
                    sync_event_objects(self._collection)
                    self._bank_old_event_names=list(result.get('events',{}).keys())
                    return
                root,_col=_root_col(bpy.context)
                if root is not None:
                    from .prefab_bridge import sync_project_events_to_prefab
                    sync_project_events_to_prefab(root,self._bank_old_event_names or [],result.get('renamed_names') or {})
            except Exception:
                traceback.print_exc()
            self._bank_old_event_names=list(result.get('events',{}).keys())
            return

        project=load_project(self._collection); rec=dict(project.setdefault('events',{}).get(self.event_name,{}) or {})
        if not rec: raise RuntimeError('Event not found')
        variants=[]
        for state in self._states:
            v=dict(state['variant']); v['audio_edit']=_settings_for_state(state); variants.append(v)
        rec['variants']=variants; rec['selected_variant']=self._selected; rec['mode']='EDITABLE_VARIANTS' if rec.get('source') else 'DIRECT_AUDIO'
        if self._graph is not None:
            rec['hirc_graph']=self._graph
            if self._graph_dirty: rec['hirc_graph_dirty']=True
        for k in ('audio_path','source_audio_path','audio_backend','audio_source_ext','audio_edit'): rec.pop(k,None)
        project['events'][self.event_name]=rec
        from .media_replace import propagate_replacements
        propagate_replacements(project,self.event_name,variants)
        save_project(self._collection,project)
        # Equal HIRC IDs are shared authoring state across Event closures. A
        # change in AUDIO or graph inspector must immediately become the same
        # value anywhere that shared object is shown.
        if self._graph is not None and self._graph_dirty:
            propagate_hirc_graph(self._collection,self.event_name,self._graph,dirty=True)

    def _selected_sound_preview_params(self):
        sound=self._sound_object_for_state(self._selected_state())
        chain=[sound] + self._sound_parent_chain(sound) if sound is not None else []
        volume=0.0; pitch=0.0; lpf=0.0; hpf=0.0
        for obj in chain:
            n=(((obj or {}).get('params') or {}).get('node') or {})
            volume += float(n.get('volume_db',0.0) or 0.0)
            pitch += float(n.get('pitch_cents',0.0) or 0.0)
            # Blender preview approximates Wwise filter inheritance with the
            # strongest active filter. Export keeps every NodeBase value on its
            # real Sound/container object; nothing is baked into the WEM.
            lpf=max(lpf,float(n.get('lpf',0.0) or 0.0))
            hpf=max(hpf,float(n.get('hpf',0.0) or 0.0))
        return {
            'volume_db': volume,
            'pitch_cents': pitch,
            'lpf': _clamp(lpf,0.0,100.0),
            'hpf': _clamp(hpf,0.0,100.0),
        }

    def _hirc_preview_wav(self, base_path, params):
        # Shared with Prefab/Sequence preview so persisted CAkSound values are
        # audibly identical everywhere in Blender.
        path, _gain = render_preview_wav(base_path, params)
        return path

    def _preview(self, context):
        st=self._selected_state()
        if not st: return
        try:
            from . import runtime
            if not self._load_wave(st):raise RuntimeError(st.get('wave_error','Audio preview unavailable'))
            base=bake_variant_audio({'source':st.get('source')},st['variant'],force=False,settings_override=_settings_for_state(st))
            params=self._selected_sound_preview_params()
            path=self._hirc_preview_wav(base,params)
            # If NumPy was unavailable and DSP stayed on the base file, at least
            # make the volume control immediately audible through aud.Handle.
            vol=1.0 if path!=base else 10.0**(float(params.get('volume_db',0.0))/20.0)
            emitter_volume=self._prefab_emitter_volume()
            if emitter_volume is not None: vol*=max(0.0,float(emitter_volume))
            self._preview_handle=runtime.play_audio_file(path,volume=vol)
        except Exception as exc: traceback.print_exc(); self.report({'ERROR'},str(exc))

    def _apply(self, context):
        try:
            self._save()
            if self._is_bank_mode():
                self.report({'INFO'},'Bank Graph / Pro changes saved'); return True
            # APPLY persists authoring values only. Decode/bake on preview or export.
            self.report({'INFO'},'Saved %d sound variant(s): %s' % (len(self._states),self.event_name)); return True
        except Exception as exc: traceback.print_exc(); self.report({'ERROR'},str(exc)); return False

    def invoke(self, context, event):
        global _ACTIVE_EDITOR
        if _ACTIVE_EDITOR is not None and not _ACTIVE_EDITOR._closed:
            self.report({'WARNING'}, 'Close the existing Wwise editor first')
            return {'CANCELLED'}
        self._closed=False
        self._owner_wm=context.window_manager
        self._owner_window=context.window
        self._owner_screen=context.window.screen.as_pointer() if context.window else None
        self._preview_handle=None
        try:
            result=self._invoke_editor(context,event)
            if 'RUNNING_MODAL' in result:
                _ACTIVE_EDITOR=self
            else:
                self._cleanup(context)
            return result
        except Exception as exc:
            self._cleanup(context)
            traceback.print_exc()
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}

    def _invoke_editor(self, context, event):
        if context.area is None or context.area.type!='VIEW_3D': self.report({'ERROR'},'Open the waveform editor from a 3D View'); return {'CANCELLED'}
        self._area=context.area; self._space=context.space_data
        try: self._prev_show_region_ui=bool(self._space.show_region_ui); self._space.show_region_ui=False
        except Exception: self._prev_show_region_ui=None
        self._window_region=next((r for r in context.area.regions if r.type=='WINDOW'),None)
        root,_ctx_collection=_root_col(context)
        if root is not None and not self.root_object_name: self.root_object_name=root.name
        if self.collection_name: self._collection=bpy.data.collections.get(self.collection_name)
        if self._collection is None:
            _,self._collection=_root_col(context)
        if self._collection is None: self._cleanup(context); self.report({'ERROR'},'Prefab resource collection not found'); return {'CANCELLED'}
        self.collection_name=self._collection.name
        self._wave_bank=None;self._wave_bank_key=None;self._wave_media_index={};self._next_wave_time=0.;self._drag=None;self._frame_index=None;self._frame_parents=None;self._frame_memo=None;self._replace_rects=[]
        entry_project=load_project(self._collection);self._entry_bank_id=int(entry_project.get('bank_document_meta',{}).get('bank_id',0))
        resumed=_REPLACE_SESSIONS.pop(self.resume_token,None) if self.resume_token else None
        self.resume_token=''
        if self._is_bank_mode():
            self._states=[]; self._selected=-1; self._scroll=0
            try:
                self._bank_old_event_names=list(entry_project.get('events',{}).keys())
                self._graph=bank_graph_from_project(self._collection,entry_project)
            except Exception as exc:
                traceback.print_exc(); self._cleanup(context); self.report({'ERROR'},'Bank graph: %s'%exc); return {'CANCELLED'}
        else:
            try:
                rec=resumed['record'] if resumed else entry_project.get('events',{}).get(self.event_name)
                if not rec or not rec.get('hirc_graph'):rec=ensure_editable_variants(self._collection,self.event_name)
            except Exception as exc: self._cleanup(context); traceback.print_exc(); self.report({'ERROR'},str(exc)); return {'CANCELLED'}
            variants=variants_from_record(rec); self._states=[]
            bins=max(700,min(1400,int(self._window_region.width*1.2)))
            for v in variants:
                try: self._states.append(_state_from_variant(v,bins=bins,source=rec.get('source')))
                except Exception as exc:
                    traceback.print_exc(); self._cleanup(context); self.report({'ERROR'},'Audio variant could not be opened (nothing removed): %s' % exc); return {'CANCELLED'}
            self._selected=selected_variant_index(rec) if self._states else -1
            if self._selected>=0: self._selected=min(self._selected,len(self._states)-1)
            self._scroll=max(0,self._selected-_VISIBLE_ROWS+1) if self._selected>=_VISIBLE_ROWS else 0
            try:
                self._graph=rec.get('hirc_graph') or ensure_hirc_graph(self._collection,self.event_name)
                if self._graph.get('auto_topology') and not resumed:
                    from .hirc_graph import sync_default_event_graph
                    self._graph=sync_default_event_graph(self._graph,self.event_name,variants)
                # Legacy direct-audio variants use role-based identity. Resolve once.
                roles={o.get('role'):int(o.get('object_id',0)) for o in self._graph.get('objects',[]) if int(o.get('type_id',0))==2}
                for i,state in enumerate(self._states):
                    if not self._variant_sound_id(state) and roles.get('variant:%d'%i):state['variant']['sound_id']=roles['variant:%d'%i]
            except Exception as exc:
                traceback.print_exc(); self._cleanup(context); self.report({'ERROR'},'HIRC graph: %s'%exc); return {'CANCELLED'}
        self._action_link_signature=None; self._action_link_cache={}
        self._action_initial_ids={int(o.get('object_id',0))&0xffffffff for o in self._graph_objects()}
        try:
            self._action_bank_context={} if self._is_bank_mode() else bank_graph_from_project(self._collection,entry_project)
        except Exception:
            traceback.print_exc(); self._action_bank_context={}
        self._logic_bank_id=int(getattr(self,'_entry_bank_id',0));self._curve_transform=None;self._logic_selection=set()
        self._graph_selected=int((self._graph or {}).get('selected',-1)); self._graph_scroll=0; self._graph_scroll_max=0.0; self._graph_show_full=self._is_bank_mode(); self._graph_dirty=False; self._tab='HIRC' if self._is_bank_mode() else str(self.start_tab or 'HIRC'); self._graph_view='CANVAS'; self._graph_edit_backup=None; self._graph_edit_index=-1; self._graph_dirty_before_edit=False; self._graph_controls=[]; self._graph_node_rects={}; self._graph_node_columns={}; self._graph_node_raw_rects={}; self._graph_body_clip=None; self._graph_palette_rects=[]; self._graph_inspector_scroll=0; self._graph_drag_control=None; self._graph_text_control=None; self._graph_text_buffer=''; self._audio_filter_media_ids=None; self._audio_filter_sound_ids=None; self._audio_filter_indices=None; self._audio_filter_label=''; self._audio_sound_controls=[]; self._audio_sound_drag_control=None; self._audio_props_scroll=0.0; self._audio_props_scroll_max=0.0; self._audio_target_container_id=(int(self.initial_audio_target_hirc_id or 0)&0xFFFFFFFF) if not self._is_bank_mode() else 0; self._audio_target_resource_id=0; self._audio_link_target_id=0; self._audio_sound_name_rect=None; self._audio_link_picker=False; self._audio_link_query=''; self._audio_link_rects=[]
        if self._audio_target_container_id and not self._is_bank_mode():
            _i,_o=self._graph_object_by_id(self._audio_target_container_id)
            if _o is not None:
                self._graph_selected=_i; self._graph['selected']=_i; self._open_graph_selection_in_audio()
        if resumed:
            self._graph_dirty=bool(resumed.get('dirty'));self._selected=next((i for i,v in enumerate(self._states) if self._variant_sound_id(v)==resumed['sid']),self._selected)
            self._scroll=max(0,self._selected-_VISIBLE_ROWS+1);self._tab='AUDIO'
            if self._audio_filter_indices is not None and self._selected in self._audio_filter_indices:self._scroll=max(0,self._audio_filter_indices.index(self._selected)-_VISIBLE_ROWS+1)
        self._panel_pos=None; self._panel_size_override=None
        self._handler=bpy.types.SpaceView3D.draw_handler_add(self._draw,(), 'WINDOW','POST_PIXEL')
        self._lifetime_timer=self._owner_wm.event_timer_add(0.25,window=self._owner_window)
        self._area.tag_redraw()
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if not self._owner_valid():
            self._cleanup(context)
            return {'CANCELLED', 'PASS_THROUGH'}
        try:
            result=self._modal_editor(context,event)
            if 'FINISHED' in result or 'CANCELLED' in result:
                self._cleanup(context)
            return result
        except Exception as exc:
            traceback.print_exc()
            self._cleanup(context)
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}

    def _modal_editor(self, context, event):
        if event.type!='TIMER' or self._pending_action:
            try: self._area.tag_redraw()
            except Exception: pass
        if self._pending_action:
            result=self._consume_pending_button_action(context,force=False)
            if result is not None: return result
        if event.type=='TIMER':
            self._load_visible_wave()
            return {'PASS_THROUGH'}

        # Shared/output + opens an in-modal existing-Sound search. It accepts
        # normal typing and Ctrl+V so copied AUDIO names can be pasted verbatim.
        if self._tab=='AUDIO' and self._audio_link_picker:
            if event.type not in {'LEFTMOUSE','WHEELUPMOUSE','WHEELDOWNMOUSE','MOUSEMOVE'}:
                if self._handle_audio_link_text_event(context,event): return {'RUNNING_MODAL'}

        # Text entry is owned by the visual inspector.  It never opens a Blender
        # property popup and therefore cannot accidentally close the Wwise editor.
        if self._tab=='HIRC' and self._graph_view=='INSPECTOR' and self._graph_text_control is not None:
            if getattr(self,'_logic_page',None) and self._logic_page[0]=='table' and event.type=='LEFTMOUSE' and event.value=='PRESS':
                if not self._commit_graph_text_field():return {'RUNNING_MODAL'}
            if event.type not in {'LEFTMOUSE','WHEELUPMOUSE','WHEELDOWNMOUSE','MOUSEMOVE'}:
                if self._handle_graph_text_event(event): return {'RUNNING_MODAL'}

        if self._tab=='HIRC' and self._graph_view=='INSPECTOR' and self._graph_text_control is None:
            from .editor_tools.curves import ui as curve_ui
            from .editor_tools.timeline import ui as timeline_ui
            from .editor_tools import viewport
            try:
                mx,my=self._window_xy(event);obj=self._selected_graph_object()
                if getattr(self,'_curve_transform',None):
                    if curve_ui.modal(self,obj,event,mx,my):return {'RUNNING_MODAL'}
                if getattr(self,'_timeline_transform',None):
                    if timeline_ui.modal(self,obj,event,mx,my):return {'RUNNING_MODAL'}
                from .editor_tools.playlist import ui as playlist_ui
                from .editor_tools.switch_mapping import ui as switch_ui
                from .editor_tools.tables import ui as table_ui
                if table_ui.modal(self,obj,event,mx,my) or playlist_ui.modal(self,obj,event,mx,my) or switch_ui.modal(self,obj,event,mx,my):return {'RUNNING_MODAL'}
                if viewport.nav(self,event,mx,my):return {'RUNNING_MODAL'}
                if timeline_ui.modal(self,obj,event,mx,my) or curve_ui.modal(self,obj,event,mx,my):return {'RUNNING_MODAL'}
            except Exception as exc:
                self._curve_transform=None;self._timeline_transform=None;self._editor_pan=None;self._playlist_drag=None;self._switch_wire=None;self._table_picker=None;self.report({'WARNING'},str(exc));return {'RUNNING_MODAL'}

        if event.type=='ESC' and event.value=='PRESS':
            if self._tab=='HIRC' and self._graph_view!='CANVAS':
                if self._graph_view=='INSPECTOR':
                    if getattr(self,'_logic_page',None) is not None:curve_ui.reset(self);self._logic_page=None;self._graph_inspector_scroll=0
                    else:self._schedule_button_action(context,'GRAPH_BACK','GRAPH_BACK')
                else: self._graph_view='CANVAS'
                return {'RUNNING_MODAL'}
            self._schedule_button_action(context,'CANCEL','CANCEL'); return {'RUNNING_MODAL'}
        if event.type in {'RET','NUMPAD_ENTER'} and event.value=='PRESS':
            if self._tab=='HIRC' and self._graph_view=='INSPECTOR':
                self._schedule_button_action(context,'GRAPH_SAVE','GRAPH_SAVE'); return {'RUNNING_MODAL'}
            if self._tab=='HIRC' and self._graph_view!='CANVAS': return {'RUNNING_MODAL'}
            self._schedule_button_action(context,'APPLY','APPLY'); return {'RUNNING_MODAL'}
        if event.type=='SPACE' and event.value=='PRESS' and self._tab=='AUDIO':
            self._schedule_button_action(context,'PLAY','PLAY'); return {'RUNNING_MODAL'}
        if event.type=='R' and event.value=='PRESS' and self._tab=='AUDIO':
            self._schedule_button_action(context,'NATURAL','NATURAL'); return {'RUNNING_MODAL'}

        mx,my=self._window_xy(event); g=self._geometry(); st=self._selected_state()

        if event.type in {'WHEELUPMOUSE','WHEELDOWNMOUSE'}:
            delta=-1 if event.type=='WHEELUPMOUSE' else 1
            if self._tab=='AUDIO' and self._audio_link_picker and _inside(mx,my,g.get('audio_picker',g['list'])):
                self._audio_link_scroll=max(0,min(int(self._audio_link_scroll_max or 0),int(self._audio_link_scroll or 0)+delta)); return {'RUNNING_MODAL'}
            if self._tab=='HIRC' and self._graph_view=='INSPECTOR' and _inside(mx,my,g['graph_canvas']):
                self._graph_inspector_scroll=max(0.0,self._graph_inspector_scroll+delta*44.0); return {'RUNNING_MODAL'}
            if self._tab=='HIRC' and self._graph_view=='CANVAS' and _inside(mx,my,g['graph_canvas']):
                self._graph_scroll=_clamp(self._graph_scroll+delta*58.0,0.0,self._graph_scroll_max); return {'RUNNING_MODAL'}
            if self._tab=='AUDIO' and _inside(mx,my,g['audio_props']):
                self._audio_props_scroll=_clamp(self._audio_props_scroll+delta*44.0,0.0,self._audio_props_scroll_max); return {'RUNNING_MODAL'}
            if self._tab=='AUDIO' and _inside(mx,my,g['list']):
                inds=self._audio_visible_indices(); max_scroll=max(0,len(inds)-len(g['rows'])); self._scroll=max(0,min(max_scroll,self._scroll+delta)); return {'RUNNING_MODAL'}

        if event.type=='LEFTMOUSE' and event.value in {'PRESS','DOUBLE_CLICK'}:
            grip_mode=''
            if _inside(mx,my,g.get('resize_grip_bl',(0,0,0,0))): grip_mode='BL'
            elif _inside(mx,my,g.get('resize_grip_br',(0,0,0,0))): grip_mode='BR'
            if grip_mode:
                if event.value=='DOUBLE_CLICK':
                    self._panel_size_override=None; self._panel_pos=None; self._ensure_panel_pos(); return {'RUNNING_MODAL'}
                self._drag='PANEL_RESIZE'; self._resize_mode=grip_mode; self._resize_anchor=(mx,my); self._resize_origin=self._panel_size(); self._resize_origin_pos=tuple(self._panel_pos or (0.0,0.0)); return {'RUNNING_MODAL'}
            # Tabs remain available only at the top-level graph.  While editing a
            # node, Back/Discard is explicit so no half-edited state leaks away.
            if self._tab!='HIRC' or self._graph_view=='CANVAS':
                if (not self._is_bank_mode()) and _inside(mx,my,g['tab_audio']):
                    if not self._open_graph_selection_in_audio():
                        self.report({'WARNING'},'Select a Sound, playback container, or Shared / Output / FX resource before opening AUDIO')
                    return {'RUNNING_MODAL'}
                if _inside(mx,my,g['tab_hirc']): self._tab='HIRC'; self._graph_view='CANVAS'; return {'RUNNING_MODAL'}

            if self._tab=='HIRC':
                if self._graph_view=='CANVAS':
                    if _inside(mx,my,g['graph_full']):
                        return {'RUNNING_MODAL'}
                    if _inside(mx,my,g['graph_add']): self._schedule_button_action(context,'GRAPH_ADD','GRAPH_ADD'); return {'RUNNING_MODAL'}
                    if _inside(mx,my,g['graph_edit']): self._schedule_button_action(context,'GRAPH_EDIT','GRAPH_EDIT'); return {'RUNNING_MODAL'}
                    if _inside(mx,my,g['graph_audio']): self._schedule_button_action(context,'GRAPH_AUDIO','GRAPH_AUDIO'); return {'RUNNING_MODAL'}
                    if _inside(mx,my,g['graph_del']): self._schedule_button_action(context,'GRAPH_DEL','GRAPH_DEL'); return {'RUNNING_MODAL'}
                    if _inside(mx,my,g['graph_reset']): self._schedule_button_action(context,'GRAPH_RESET','GRAPH_RESET'); return {'RUNNING_MODAL'}
                    if _inside(mx,my,g['cancel']): self._schedule_button_action(context,'CANCEL','CANCEL'); return {'RUNNING_MODAL'}
                    if _inside(mx,my,g['apply']): self._schedule_button_action(context,'APPLY','APPLY'); return {'RUNNING_MODAL'}
                    for idx,r in (self._graph_node_rects or {}).items():
                        if self._graph_body_clip is not None and not _inside(mx,my,self._graph_body_clip):
                            break
                        if _inside(mx,my,r):
                            self._graph_selected=idx; self._graph['selected']=idx
                            if event.value=='DOUBLE_CLICK': self._begin_graph_inspector()
                            return {'RUNNING_MODAL'}
                elif self._graph_view=='ADD':
                    if _inside(mx,my,g['graph_back']): self._schedule_button_action(context,'GRAPH_BACK','GRAPH_BACK'); return {'RUNNING_MODAL'}
                    for tid,r in self._graph_palette_rects or []:
                        if _inside(mx,my,r):
                            try:
                                if self._is_bank_mode() and int(tid)==4:
                                    obj=self._add_bank_event_node()
                                else:
                                    namespace=self.event_name if not self._is_bank_mode() else 'BANK_PROJECT'
                                    self._graph,obj=add_graph_object(self._graph,namespace,tid)
                                    self._graph_selected=int(self._graph.get('selected',-1)); self._graph_dirty=True
                                    if int(tid)==3 and not self._is_bank_mode():
                                        root=int(self._graph.get('root_event_id',0) or 0)
                                        self._set_action_owner_event(obj.get('object_id',0),root)
                                self._graph_view='CANVAS'
                            except Exception as exc: self.report({'WARNING'},str(exc))
                            return {'RUNNING_MODAL'}
                elif self._graph_view=='REBUILD_CONFIRM':
                    if _inside(mx,my,g['graph_confirm_cancel']): self._schedule_button_action(context,'GRAPH_CONFIRM_CANCEL','GRAPH_CONFIRM_CANCEL'); return {'RUNNING_MODAL'}
                    if _inside(mx,my,g['graph_confirm_ok']): self._schedule_button_action(context,'GRAPH_CONFIRM_OK','GRAPH_CONFIRM_OK'); return {'RUNNING_MODAL'}
                    for key,rr,toggle in self._graph_preset_rects or []:
                        if _inside(mx,my,toggle):
                            self._graph_preset_3d[key]=not bool(self._graph_preset_3d.get(key,False))
                            self._graph_preset_selected=key
                            return {'RUNNING_MODAL'}
                        if _inside(mx,my,rr):
                            self._graph_preset_selected=key; return {'RUNNING_MODAL'}
                elif self._graph_view=='INSPECTOR':
                    if _inside(mx,my,g['graph_back']) and getattr(self,'_logic_page',None) is not None:
                        if self._graph_text_control is None or self._commit_graph_text_field():
                            from .editor_tools.curves.ui import reset
                            reset(self);self._logic_page=None;self._graph_inspector_scroll=0
                        return {'RUNNING_MODAL'}
                    if _inside(mx,my,g['graph_back']) or _inside(mx,my,g['graph_discard']): self._schedule_button_action(context,'GRAPH_DISCARD','GRAPH_DISCARD'); return {'RUNNING_MODAL'}
                    if _inside(mx,my,g['graph_save']): self._schedule_button_action(context,'GRAPH_SAVE','GRAPH_SAVE'); return {'RUNNING_MODAL'}
                    obj=self._selected_graph_object()
                    for control in self._graph_controls or []:
                        if not _inside(mx,my,control.get('rect',(0,0,0,0))): continue
                        if self._graph_text_control is not None and control.get('kind')!='text':
                            if not self._commit_graph_text_field(): return {'RUNNING_MODAL'}
                        kind=control.get('kind')
                        if kind=='tool':self._logic_command(obj,control['command'])
                        elif kind in {'curve_plot','curve_add','curve_legend','curve_legend_step','timeline_lanes','timeline_display'}:
                            from .editor_tools.curves import ui as curve_ui
                            from .editor_tools.timeline import ui as timeline_ui
                            try:
                                if kind=='curve_add':curve_ui.add(self,obj,control);self._timeline_focus='curves'
                                elif kind in ('timeline_lanes','timeline_display'):timeline_ui.click(self,control,mx,my,event.shift)
                                else:curve_ui.click(self,control,mx,my,event.shift)
                            except Exception as exc:self.report({'WARNING'},str(exc))
                        elif kind in {'schema_copy','schema_paste','schema_edit'}:
                            try:
                                if kind=='schema_copy':
                                    from .editor_tools.schema import dumps
                                    self._refresh_logic_codec(obj);self._owner_wm.clipboard=dumps(obj['codec'],pretty=True);self.report({'INFO'},'Schema copied')
                                elif kind=='schema_paste':
                                    from .editor_tools.schema import loads
                                    value=loads(self._owner_wm.clipboard);self._set_field_value(obj,{'path':('codec',)},value);self.report({'INFO'},'Schema applied')
                                else:self._begin_graph_text_field(obj,control)
                            except Exception as exc:self.report({'WARNING'},'Schema: %s'%exc)
                        elif kind=='slider':
                            self._graph_drag_control=control; self._graph_slider_from_mouse(obj,control,mx)
                        elif kind=='toggle':
                            self._set_field_value(obj,control,not bool(self._field_value(obj,control)))
                        elif kind=='cycle':
                            direction=-1 if _inside(mx,my,control.get('left',(0,0,0,0))) else 1
                            self._graph_cycle_control(obj,control,direction)
                        elif kind=='text':
                            self._begin_graph_text_field(obj,control)
                        return {'RUNNING_MODAL'}
                if _inside(mx,my,g['header']): self._drag='PANEL'; self._drag_anchor=(mx,my); self._drag_origin=tuple(self._panel_pos or (0,0)); return {'RUNNING_MODAL'}
                return {'RUNNING_MODAL'}

            # AUDIO shared-resource picker owns clicks while open. Selecting a
            # candidate only changes routing/reference fields; it never reparents
            # the Sound or creates a new media object.
            if self._audio_link_picker:
                for candidate,rr in self._audio_link_rects or []:
                    if _inside(mx,my,rr):
                        self._accept_audio_link_sound(candidate); return {'RUNNING_MODAL'}
                return {'RUNNING_MODAL'}

            # The visible audio name is deliberately a copy button. This is handy
            # when a shared Bus/Attenuation/FX picker contains many Sounds.
            if self._audio_sound_name_rect and _inside(mx,my,self._audio_sound_name_rect):
                st=self._selected_state()
                if st is not None:
                    sound=self._sound_object_for_state(st)
                    name=self._sound_display_name(sound) if sound is not None else ''
                    if name:
                        try: context.window_manager.clipboard=name
                        except Exception: pass
                        self.report({'INFO'},'Copied CAkSound name: %s'%name)
                return {'RUNNING_MODAL'}

            # AUDIO keeps waveform editing and now also owns per-Sound HIRC controls.
            sound=self._sound_object_for_state(self._selected_state())
            for control in self._audio_sound_controls or []:
                if not _inside(mx,my,control.get('rect',(0,0,0,0))): continue
                target=self._audio_control_target(control,sound); kind=control.get('kind')
                if target is None: return {'RUNNING_MODAL'}
                if kind=='slider': self._audio_sound_drag_control=control; self._graph_slider_from_mouse(target,control,mx)
                elif kind=='toggle': self._set_field_value(target,control,not bool(self._field_value(target,control)))
                elif kind=='cycle':
                    direction=-1 if _inside(mx,my,control.get('left',(0,0,0,0))) else 1; self._graph_cycle_control(target,control,direction)
                return {'RUNNING_MODAL'}
            if _inside(mx,my,g['play']): self._schedule_button_action(context,'PLAY','PLAY'); return {'RUNNING_MODAL'}
            if _inside(mx,my,g['natural']): self._schedule_button_action(context,'NATURAL','NATURAL'); return {'RUNNING_MODAL'}
            if _inside(mx,my,g['cancel']): self._schedule_button_action(context,'CANCEL','CANCEL'); return {'RUNNING_MODAL'}
            if _inside(mx,my,g['apply']): self._schedule_button_action(context,'APPLY','APPLY'); return {'RUNNING_MODAL'}
            if _inside(mx,my,g['add_new']):
                if self._audio_target_container_id:
                    _ti,_to=self._graph_object_by_id(self._audio_target_container_id)
                    if self._graph_audio_can_create_new(_to):
                        self._schedule_button_action(context,'ADD_NEW','ADD_NEW'); return {'RUNNING_MODAL'}
                self.report({'WARNING'},'This node cannot create/bind a new CAkSound from media')
                return {'RUNNING_MODAL'}
            if _inside(mx,my,g['add_existing']):
                if self._audio_link_target_id:
                    _li,_lo=self._graph_object_by_id(self._audio_link_target_id)
                    if self._graph_audio_can_link_existing(_lo):
                        self._begin_audio_link_picker(); return {'RUNNING_MODAL'}
                self.report({'WARNING'},'This node cannot bind an existing CAkSound')
                return {'RUNNING_MODAL'}
            if _inside(mx,my,g['del']): self._schedule_button_action(context,'DEL','DEL'); return {'RUNNING_MODAL'}
            if _inside(mx,my,g['header']): self._drag='PANEL'; self._drag_anchor=(mx,my); self._drag_origin=tuple(self._panel_pos or (0,0)); return {'RUNNING_MODAL'}
            for idx,r in self._replace_rects or []:
                if _inside(mx,my,r):
                    self._selected=idx;self._schedule_button_action(context,'REPLACE_AUDIO','REPLACE_AUDIO');return {'RUNNING_MODAL'}
            for idx,r in self._row_rects or []:
                if _inside(mx,my,r):
                    if idx!=self._selected: self._selected=idx; st=self._selected_state()
                    if st and not st.get('wave_pending') and not st.get('wave_error'):
                        lx=self._source_time_to_wave_x(st,st['trim_in'],r); rx=self._source_time_to_wave_x(st,st['trim_out'],r); dl,dr=abs(mx-lx),abs(mx-rx)
                        if min(dl,dr)<=15.0: self._drag='TRIM_IN' if dl<=dr else 'TRIM_OUT'
                    return {'RUNNING_MODAL'}
            if st and not st.get('wave_pending') and not st.get('wave_error') and g['size'][1]-12<=my<=g['size'][3]+12 and abs(mx-self._size_x(st,g['size']))<=18.0: self._drag='SIZE'; return {'RUNNING_MODAL'}

        if event.type=='LEFTMOUSE' and event.value=='RELEASE':
            self._drag=None; self._resize_mode=''; self._graph_drag_control=None; self._audio_sound_drag_control=None; return {'RUNNING_MODAL'}
        if event.type=='MOUSEMOVE':
            if self._tab=='HIRC' and self._graph_view=='INSPECTOR' and self._graph_drag_control is not None:
                obj=self._selected_graph_object(); control=self._graph_drag_control
                if control.get('kind')=='curve_plot':self._logic_drag(obj,control,mx,my)
                else:self._graph_slider_from_mouse(obj,control,mx)
                return {'RUNNING_MODAL'}
            if self._tab=='AUDIO' and self._audio_sound_drag_control is not None:
                sound=self._sound_object_for_state(self._selected_state()); target=self._audio_control_target(self._audio_sound_drag_control,sound)
                if target is not None: self._graph_slider_from_mouse(target,self._audio_sound_drag_control,mx)
                return {'RUNNING_MODAL'}
            if self._drag:
                st=self._selected_state(); min_t=self._min_time(context)
                if self._drag=='PANEL': self._panel_pos=(self._drag_origin[0]+mx-self._drag_anchor[0],self._drag_origin[1]+my-self._drag_anchor[1]); self._ensure_panel_pos()
                elif self._drag=='PANEL_RESIZE':
                    # Standard bottom-corner resize semantics: the TOP edge stays
                    # fixed. Dragging a bottom grip upward shrinks the window;
                    # dragging it downward grows it. Left/right grips move only
                    # their corresponding horizontal edge.
                    dx=mx-self._resize_anchor[0]; dy=my-self._resize_anchor[1]
                    ow,oh=self._resize_origin; ox,oy=self._resize_origin_pos
                    top=oy+oh; right=ox+ow
                    if self._resize_mode=='BL':
                        desired_w=ow-dx
                    else:
                        desired_w=ow+dx
                    desired_h=oh-dy
                    self._panel_size_override=(desired_w,desired_h)
                    nw,nh=self._panel_size()
                    nx=(right-nw) if self._resize_mode=='BL' else ox
                    ny=top-nh
                    self._panel_pos=(nx,ny)
                    self._ensure_panel_pos()
                elif st and self._drag in {'TRIM_IN','TRIM_OUT'}:
                    row=next((r for idx,r in self._row_rects or [] if idx==self._selected),None)
                    if row:
                        t=self._wave_x_to_source_time(st,mx,row)
                        if self._drag=='TRIM_IN': st['trim_in']=max(0.0,min(t,st['trim_out']-min_t))
                        else: st['trim_out']=min(self._axis_max(st),max(t,st['trim_in']+min_t))
                elif st and self._drag=='SIZE':
                    x0,_,x1,_=g['size']; ratio=_clamp((mx-x0)/max(1.0,x1-x0),0.0,_GREEN_MAX_RATIO); raw=max(min_t,self._size_ratio_to_target(st,ratio)); fps=_fps(context); st['target_duration']=min(self._max_green_target(st),max(1,int(round(raw*fps)))/max(1e-9,fps))
                return {'RUNNING_MODAL'}
        return {'RUNNING_MODAL'}
