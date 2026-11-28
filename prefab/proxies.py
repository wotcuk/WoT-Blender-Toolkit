# -*- coding: utf-8 -*-
"""Hidden Blender datablocks backing the prefab N-panel live editor.

These Objects are deliberately NOT linked to a Collection.  They provide normal
RNA properties/update callbacks without adding editor junk to the viewport or
Outliner.
"""
import bpy

from . import playback
from .constants import (
    PROP_INSTANCE_ID, PROP_PROXY, PROP_PROXY_KIND,
    PROP_PROXY_SEQUENCE, PROP_PROXY_LAYER, PROP_PROXY_TRACK_INDEX,
    PROP_PROXY_OBJECT_UUID, PROP_PROXY_LOCK, ACTION_MARKER, ACTION_INSTANCE_ID,
    ACTION_SEQUENCE_UUID, ACTION_LAYER, ACTION_DURATION, ACTION_TARGET_UUID, NLA_PREFIX, FRAME_ORIGIN,
)
from .raw_storage import load_raw_prefab, update_raw_prefab
from .resource import (
    instance_id, all_roots, active_state, set_active_state,
)
from .schema import (
    find_sequence, find_layer, index_game_objects, layer_name,
    sequence_owners, layer_contents, rename_named_state_references,
)
from .time_fields import float_frames_getter, float_frames_setter

_registered = False


def _root_for_instance(instance_id_value):
    for o in all_roots():
        if instance_id(o) == instance_id_value:
            return o
    return None


def _root_for_proxy(obj):
    return _root_for_instance(obj.get(PROP_INSTANCE_ID, ''))


def _with_raw(obj, callback):
    if obj.get(PROP_PROXY_LOCK):
        return
    root = _root_for_proxy(obj)
    if root is None:
        return
    try:
        data = load_raw_prefab(root)
        callback(root, data)
        update_raw_prefab(root, data)
    except Exception as exc:
        print('[WoT Prefab Proxy] update failed:', exc)


def _update_state_name(obj, context):
    def run(root, data):
        seq_uuid = obj.get(PROP_PROXY_SEQUENCE, '')
        old = obj.get(PROP_PROXY_LAYER, '')
        new = (obj.wot_prefab_state_name or '').strip() or old
        owner, seq = find_sequence(data, seq_uuid)
        if seq is None:
            return
        layer = find_layer(data, seq_uuid, old)
        if layer is None:
            return
        layers = seq.get('layers', []) or []
        # The first unnamed layer is the Sequence base layer. It has no serialized
        # state name and therefore must never be renamed into a named state.
        if layers and layer is layers[0] and not str(layer.get('name') or '').strip():
            obj[PROP_PROXY_LOCK] = True
            obj.wot_prefab_state_name = old
            obj[PROP_PROXY_LOCK] = False
            return
        for i, other in enumerate(layers):
            lname = layer_name(other, i)
            if other is not layer and lname == new:
                obj[PROP_PROXY_LOCK] = True
                obj.wot_prefab_state_name = old
                obj[PROP_PROXY_LOCK] = False
                return
        if new == 'default' and layer is (seq.get('layers') or [None])[0]:
            layer.pop('name', None)
        else:
            layer['name'] = new
            rename_named_state_references(data, old, new)

        obj[PROP_PROXY_LAYER] = new
        iid = instance_id(root)

        # Binding is metadata-based; Action.name is intentionally NOT authoritative.
        for a in bpy.data.actions:
            if (a.get(ACTION_MARKER) and a.get(ACTION_INSTANCE_ID) == iid and
                    a.get(ACTION_SEQUENCE_UUID) == seq_uuid and a.get(ACTION_LAYER) == old):
                a[ACTION_LAYER] = new

        for o in bpy.data.objects:
            if o.get(PROP_INSTANCE_ID) != iid or not o.animation_data:
                continue
            for tr in o.animation_data.nla_tracks:
                if tr.name == NLA_PREFIX + old:
                    tr.name = NLA_PREFIX + new
                for strip in tr.strips:
                    if strip.name == old:
                        strip.name = new

        for p in bpy.data.objects:
            if (p.get(PROP_PROXY) and p.get(PROP_INSTANCE_ID) == iid and
                    p.get(PROP_PROXY_SEQUENCE) == seq_uuid and p.get(PROP_PROXY_LAYER) == old):
                p[PROP_PROXY_LAYER] = new

        active_seq, active_layer = active_state(root)
        if active_seq == seq_uuid and active_layer == old:
            set_active_state(root, seq_uuid, new)
    _with_raw(obj, run)



def _parent_map(root_node):
    out = {}
    def rec(node, parent=None):
        out[node.get('uuid')] = parent
        for child in node.get('children', []) or []:
            rec(child, node)
    rec(root_node)
    return out


def _nearest_dynamic_uuid(data, node):
    parents = _parent_map(data['objects'])
    cur = node
    while cur is not None:
        if isinstance((cur.get('components') or {}).get('BW::DynamicModel'), dict):
            return cur.get('uuid') or ''
        cur = parents.get(cur.get('uuid'))
    return ''


def _shift_track_keys(action, data_path_prefix, track, old_start, new_start, fps):
    """Shift only keyframes authored by one Sequence track.

    Sequence startTime/endTime are explicit window fields. Parameter key.time is
    relative to startTime, so changing Start shifts keys; changing End does not
    rescale them. This also keeps multiple disjoint tracks on one target safe.
    """
    if action is None or track is None:
        return
    delta = (float(new_start) - float(old_start)) * fps
    if abs(delta) <= 1.0e-9:
        return
    old_frames = set()
    for par in track.get('parameters', []) or []:
        if par.get('component') != 'cgf::TransformComponent':
            continue
        for key in par.get('keys', []) or []:
            old_frames.add(
                float(FRAME_ORIGIN) +
                (float(old_start) + float(key.get('time', 0.0) or 0.0)) * fps
            )
    if not old_frames:
        return
    for fc in action.fcurves:
        if data_path_prefix and not fc.data_path.startswith(data_path_prefix):
            continue
        for kp in fc.keyframe_points:
            x = float(kp.co.x)
            if not any(abs(x - f) <= 0.0005 for f in old_frames):
                continue
            kp.co.x += delta
            kp.handle_left.x += delta
            kp.handle_right.x += delta
        try:
            fc.update()
        except Exception:
            pass


def _sync_animation_track_range_to_blender(root, data, node, track, seq_uuid, lname, old_start, new_start):
    if node is None:
        return
    iid = instance_id(root)
    comps = node.get('components') or {}
    nl = comps.get('BW::NodeLeaderComponent')
    target_uuid = node.get('uuid') or ''
    prefix = ''
    if isinstance(nl, dict):
        target_uuid = _nearest_dynamic_uuid(data, node)
        bone = nl.get('nodeName') or ''
        escaped = bone.replace('\\', '\\\\').replace('"', '\\"')
        prefix = 'pose.bones["%s"]' % escaped

    action = None
    for a in bpy.data.actions:
        if (a.get(ACTION_MARKER) and a.get(ACTION_INSTANCE_ID) == iid and
                a.get(ACTION_SEQUENCE_UUID) == seq_uuid and a.get(ACTION_LAYER) == lname and
                a.get(ACTION_TARGET_UUID) == target_uuid):
            action = a
            break
    if action is None:
        return
    sc = bpy.context.scene
    fps = float(sc.render.fps) / float(sc.render.fps_base or 1.0)
    _shift_track_keys(action, prefix, track, old_start, new_start, fps)

def _update_state_values(obj, context):
    def run(root, data):
        seq_uuid = obj.get(PROP_PROXY_SEQUENCE, '')
        lname = obj.get(PROP_PROXY_LAYER, '')
        layer = find_layer(data, seq_uuid, lname)
        if layer is None:
            return
        layer['duration'] = max(0.001, float(obj.wot_prefab_state_duration))
        layer['loop'] = bool(obj.wot_prefab_state_loop)
        layer['pauseOnEnd'] = bool(obj.wot_prefab_state_pause_on_end)
        layer['alwaysEnabled'] = bool(obj.wot_prefab_state_always_enabled)
        iid = instance_id(root)
        for a in bpy.data.actions:
            if (a.get(ACTION_MARKER) and a.get(ACTION_INSTANCE_ID) == iid and
                    a.get(ACTION_SEQUENCE_UUID) == seq_uuid and a.get(ACTION_LAYER) == lname):
                a[ACTION_DURATION] = float(layer['duration'])
        # If this is the active preview state, keep Blender Timeline semantics in sync.
        active_seq, active_layer = active_state(root)
        if active_seq == seq_uuid and active_layer == lname:
            sc = bpy.context.scene
            fps = float(sc.render.fps) / float(sc.render.fps_base or 1.0)
            sc.frame_start = int(FRAME_ORIGIN)
            sc.frame_end = max(sc.frame_start + 1, int(round(FRAME_ORIGIN + float(layer['duration']) * fps)))
    _with_raw(obj, run)


def _track_and_node(data, obj):
    seq_uuid = obj.get(PROP_PROXY_SEQUENCE, '')
    lname = obj.get(PROP_PROXY_LAYER, '')
    layer = find_layer(data, seq_uuid, lname)
    if layer is None:
        return None, None, None
    ti = int(obj.get(PROP_PROXY_TRACK_INDEX, -1))
    tracks = layer.get('tracks', []) or []
    if ti < 0 or ti >= len(tracks):
        return layer, None, None
    tr = tracks[ti]
    node = index_game_objects(data['objects']).get(tr.get('object')) or {}
    return layer, tr, node


def _update_track_values(obj, context):
    def run(root, data):
        layer, tr, node = _track_and_node(data, obj)
        if tr is None:
            return
        old_start = float(tr.get('startTime', 0.0) or 0.0)
        old_end = float(tr.get('endTime', old_start) or old_start)
        new_start = max(0.0, float(obj.wot_prefab_track_start))
        new_end = max(new_start, float(obj.wot_prefab_track_end))
        tr['startTime'] = new_start
        tr['endTime'] = new_end
        if node:
            node['name'] = obj.wot_prefab_item_name

        comps = node.get('components') or {}
        kind = obj.get(PROP_PROXY_KIND, '')
        if kind == 'ANIMATION' and abs(old_start-new_start) > 1.0e-9:
            _sync_animation_track_range_to_blender(
                root, data, node, tr, obj.get(PROP_PROXY_SEQUENCE, ''),
                obj.get(PROP_PROXY_LAYER, ''), old_start, new_start
            )
        if kind == 'SOUND':
            c = comps.get('BW::Sound3DComponent')
            if isinstance(c, dict):
                old_event = str(c.get('Event name') or '')
                new_event = str(obj.wot_prefab_resource or '')
                if old_event != new_event:
                    try:
                        from .resource import resource_from_object
                        from ..sound_io.project import rename_editable_event
                        rename_editable_event(resource_from_object(root), old_event, new_event)
                    except Exception:
                        pass
                c['Event name'] = new_event
                c['Object name'] = obj.wot_prefab_sound_object_name
                c['AutoStart'] = bool(obj.wot_prefab_sound_auto_start)
                c['Fade time'] = float(obj.wot_prefab_sound_fade_time)
                c['Fade type'] = int(obj.wot_prefab_sound_fade_type)
                c['Volume'] = float(obj.wot_prefab_sound_volume)
        elif kind == 'VFX':
            c = comps.get('BW::Particle')
            if isinstance(c, dict):
                c['effect'] = obj.wot_prefab_resource
                c['autoStart'] = bool(obj.wot_prefab_vfx_auto_start)
    _with_raw(obj, run)


def _new_proxy(name, root, kind, seq_uuid, layer, track_index=-1, object_uuid=''):
    o = bpy.data.objects.new(name, None)
    o[PROP_PROXY] = True
    o[PROP_PROXY_KIND] = kind
    o[PROP_INSTANCE_ID] = instance_id(root)
    o[PROP_PROXY_SEQUENCE] = seq_uuid
    o[PROP_PROXY_LAYER] = layer
    o[PROP_PROXY_TRACK_INDEX] = int(track_index)
    o[PROP_PROXY_OBJECT_UUID] = object_uuid or ''
    return o


def build_proxies(root, data):
    iid = instance_id(root)
    for o in list(bpy.data.objects):
        if o.get(PROP_PROXY) and o.get(PROP_INSTANCE_ID) == iid:
            bpy.data.objects.remove(o, do_unlink=True)

    idx = index_game_objects(data['objects'])
    for owner, seq in sequence_owners(data['objects']):
        seq_uuid = owner.get('uuid', '')
        for li, layer in enumerate(seq.get('layers', []) or []):
            lname = layer_name(layer, li)
            p = _new_proxy('__WOT_STATE__%s__%s' % (iid[:8], lname), root, 'STATE', seq_uuid, lname)
            p[PROP_PROXY_LOCK] = True
            p.wot_prefab_state_name = lname
            p.wot_prefab_state_duration = float(layer.get('duration', 0.0) or 0.0)
            p.wot_prefab_state_loop = bool(layer.get('loop', False))
            p.wot_prefab_state_pause_on_end = bool(layer.get('pauseOnEnd', False))
            p.wot_prefab_state_always_enabled = bool(layer.get('alwaysEnabled', False))
            p[PROP_PROXY_LOCK] = False

            content_by_index = {x['track_index']: x for x in layer_contents(data, seq_uuid, lname)}
            for ti, tr in enumerate(layer.get('tracks', []) or []):
                node = idx.get(tr.get('object')) or {}
                comps = node.get('components') or {}
                info = content_by_index.get(ti) or {}
                kind = info.get('category', 'OTHER')
                resource = ''
                if kind == 'SOUND':
                    resource = (comps.get('BW::Sound3DComponent') or {}).get('Event name') or ''
                elif kind == 'VFX':
                    resource = (comps.get('BW::Particle') or {}).get('effect') or ''

                q = _new_proxy(
                    '__WOT_TRACK__%s__%s__%d' % (iid[:8], lname, ti),
                    root, kind, seq_uuid, lname, ti, tr.get('object') or ''
                )
                q[PROP_PROXY_LOCK] = True
                q.wot_prefab_item_name = node.get('name') or info.get('label') or ''
                q.wot_prefab_resource = resource
                q.wot_prefab_track_start = float(tr.get('startTime', 0.0) or 0.0)
                q.wot_prefab_track_end = float(tr.get('endTime', layer.get('duration', 0.0)) or 0.0)

                if kind == 'SOUND':
                    c = comps.get('BW::Sound3DComponent') or {}
                    q.wot_prefab_sound_object_name = c.get('Object name') or ''
                    q.wot_prefab_sound_auto_start = bool(c.get('AutoStart', False))
                    q.wot_prefab_sound_fade_time = float(c.get('Fade time', 0.0) or 0.0)
                    q.wot_prefab_sound_fade_type = int(c.get('Fade type', 0) or 0)
                    q.wot_prefab_sound_volume = float(c.get('Volume', 1.0) or 1.0)
                elif kind == 'VFX':
                    c = comps.get('BW::Particle') or {}
                    q.wot_prefab_vfx_auto_start = bool(c.get('autoStart', False))
                q[PROP_PROXY_LOCK] = False


def state_proxy(root, seq_uuid, lname):
    iid = instance_id(root)
    for o in bpy.data.objects:
        if (o.get(PROP_PROXY) and o.get(PROP_INSTANCE_ID) == iid and
                o.get(PROP_PROXY_KIND) == 'STATE' and
                o.get(PROP_PROXY_SEQUENCE) == seq_uuid and o.get(PROP_PROXY_LAYER) == lname):
            return o
    return None


def track_proxy(root, seq_uuid, lname, track_index):
    iid = instance_id(root)
    for o in bpy.data.objects:
        if (o.get(PROP_PROXY) and o.get(PROP_INSTANCE_ID) == iid and
                o.get(PROP_PROXY_SEQUENCE) == seq_uuid and
                o.get(PROP_PROXY_LAYER) == lname and
                int(o.get(PROP_PROXY_TRACK_INDEX, -1)) == int(track_index)):
            return o
    return None


def register():
    global _registered
    if _registered:
        return

    bpy.types.Object.wot_prefab_state_name = bpy.props.StringProperty(name='State Name', update=_update_state_name)
    bpy.types.Object.wot_prefab_state_duration = bpy.props.FloatProperty(name='Duration', min=0.001, default=1.0, update=_update_state_values)
    bpy.types.Object.wot_prefab_state_duration_frames = bpy.props.IntProperty(
        name='Duration Frames', min=1,
        get=float_frames_getter('wot_prefab_state_duration', min_frames=1),
        set=float_frames_setter('wot_prefab_state_duration', min_seconds=0.001),
    )
    bpy.types.Object.wot_prefab_state_loop = bpy.props.BoolProperty(name='Loop', default=False, update=_update_state_values)
    bpy.types.Object.wot_prefab_state_pause_on_end = bpy.props.BoolProperty(name='Pause on End', default=True, update=_update_state_values)
    bpy.types.Object.wot_prefab_state_always_enabled = bpy.props.BoolProperty(name='Always Enabled', default=False, update=_update_state_values)

    bpy.types.Object.wot_prefab_item_name = bpy.props.StringProperty(name='Serialized GO Name', default='', update=_update_track_values)
    bpy.types.Object.wot_prefab_resource = bpy.props.StringProperty(name='Resource / Event', default='', update=_update_track_values)
    bpy.types.Object.wot_prefab_track_start = bpy.props.FloatProperty(name='Start', min=0.0, default=0.0, update=_update_track_values)
    bpy.types.Object.wot_prefab_track_end = bpy.props.FloatProperty(name='End', min=0.0, default=1.0, update=_update_track_values)
    bpy.types.Object.wot_prefab_track_start_frames = bpy.props.IntProperty(
        name='Start Frames', min=0,
        get=float_frames_getter('wot_prefab_track_start'),
        set=float_frames_setter('wot_prefab_track_start'),
    )
    bpy.types.Object.wot_prefab_track_end_frames = bpy.props.IntProperty(
        name='End Frames', min=0,
        get=float_frames_getter('wot_prefab_track_end'),
        set=float_frames_setter('wot_prefab_track_end'),
    )

    bpy.types.Object.wot_prefab_sound_object_name = bpy.props.StringProperty(name='Sound Object Name', default='', update=_update_track_values)
    bpy.types.Object.wot_prefab_sound_auto_start = bpy.props.BoolProperty(name='Auto Start', default=False, update=_update_track_values)
    bpy.types.Object.wot_prefab_sound_fade_time = bpy.props.FloatProperty(name='Fade Time', min=0.0, default=0.0, update=_update_track_values)
    bpy.types.Object.wot_prefab_sound_fade_time_frames = bpy.props.IntProperty(
        name='Fade Frames', min=0,
        get=float_frames_getter('wot_prefab_sound_fade_time'),
        set=float_frames_setter('wot_prefab_sound_fade_time'),
    )
    bpy.types.Object.wot_prefab_sound_fade_type = bpy.props.IntProperty(name='Fade Type', default=0, update=_update_track_values)
    bpy.types.Object.wot_prefab_sound_volume = bpy.props.FloatProperty(name='Volume', min=0.0, default=1.0, update=_update_track_values)

    bpy.types.Object.wot_prefab_vfx_auto_start = bpy.props.BoolProperty(name='Auto Start', default=False, update=_update_track_values)

    playback.register()
    _registered = True


def unregister():
    global _registered
    playback.unregister()
    for n in (
        'wot_prefab_state_name', 'wot_prefab_state_duration', 'wot_prefab_state_duration_frames', 'wot_prefab_state_loop',
        'wot_prefab_state_pause_on_end', 'wot_prefab_state_always_enabled',
        'wot_prefab_item_name', 'wot_prefab_resource',
        'wot_prefab_track_start', 'wot_prefab_track_start_frames', 'wot_prefab_track_end', 'wot_prefab_track_end_frames',
        'wot_prefab_sound_object_name', 'wot_prefab_sound_auto_start',
        'wot_prefab_sound_fade_time', 'wot_prefab_sound_fade_time_frames', 'wot_prefab_sound_fade_type',
        'wot_prefab_sound_volume', 'wot_prefab_vfx_auto_start',
    ):
        try:
            delattr(bpy.types.Object, n)
        except Exception:
            pass
    _registered = False
