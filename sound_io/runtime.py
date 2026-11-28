# -*- coding: utf-8 -*-
"""Blender-side preview runtime for serialized WoT Sound3D GameObjects.

Runtime path:
    prefab track -> serialized Sound3D GameObject -> Event -> Action ->
    Random/Sequence -> Sound/WEM -> aud.Device

No preview-only Blender objects are created. The real prefab GameObject is the
emitter and supplies Event, transform, volume and fade settings.
"""
import hashlib
import os
import random
import tempfile
from pathlib import Path

import bpy
try:
    import aud
except Exception:
    aud = None

from .project import event_record, variants_from_record
from .bank_scanner import bank_from_locator
from .audio_convert import decode_wem_blob, is_riff_wave, wave_format_tag, preview_wav_for_file
from .audio_edit import variant_effective_audio_path
from .hirc_preview import preview_params_for_variant, preview_spatial_for_variant, render_preview_wav
from .wwise_v150_semantics import semantic_decode, attenuation_to_blender

_DEVICE = None
_HANDLES = []
_TRACK_HANDLES = {}
_SEQ_CURSOR = {}
_LAST_FRAME = {}
_ROOT_LAYER = {}
_ROOT_RUNTIME_CACHE = {}
_PREVIEW_CACHE_NAME = 'wot_wwise_preview_v3_universal'


def _device():
    global _DEVICE
    if aud is not None and _DEVICE is None:
        try:
            _DEVICE = aud.Device()
        except Exception:
            _DEVICE = False
    return _DEVICE if _DEVICE is not False else None


def _stop_handle(handle):
    try:
        handle.stop()
    except Exception:
        pass


def stop_all():
    global _HANDLES, _TRACK_HANDLES
    for handle in _HANDLES:
        _stop_handle(handle)
    _HANDLES = []
    _TRACK_HANDLES = {}


def play_audio_file(path, volume=1.0):
    """Play an already-decoded audio file for editor preview."""
    dev = _device()
    if dev is None:
        raise RuntimeError('Blender aud module/device is unavailable')
    stop_all()
    snd = aud.Sound(str(path))
    handle = dev.play(snd)
    try:
        handle.volume = max(0.0, float(volume))
        handle.relative = True
    except Exception:
        pass
    _HANDLES.append(handle)
    return handle


def _stop_root_tracks(root_key):
    global _TRACK_HANDLES
    dead = []
    for key, state in _TRACK_HANDLES.items():
        if key[0] == root_key:
            _stop_handle(state.get('handle'))
            dead.append(key)
    for key in dead:
        _TRACK_HANDLES.pop(key, None)


def _choose_from_bank(bank, event_id):
    om = bank.object_map()
    seen = set()

    def walk(oid):
        if not oid or oid in seen or oid not in om:
            return None
        seen.add(oid)
        obj = om[oid]
        sem = semantic_decode(bank, obj)
        if obj.type_id == 4:  # Event
            for action_id in sem.get('actions', []):
                result = walk(action_id)
                if result:
                    return result
        elif obj.type_id == 3:  # Action
            if sem.get('kind') == 'Play':
                return walk(int(sem.get('target_id') or 0))
        elif obj.type_id == 2:  # Sound
            return (int(sem.get('source_id') or 0), oid)
        elif obj.type_id == 5:  # Random/Sequence
            playlist = sem.get('playlist') or []
            if playlist:
                mode = int(sem.get('mode') or 0)
                if mode == 0:
                    weights = [max(0, int(item.get('weight') or 0)) for item in playlist]
                    item = random.choices(
                        playlist,
                        weights=weights if any(weights) else None,
                        k=1,
                    )[0]
                else:
                    key = (bank.header.bank_id, oid)
                    i = _SEQ_CURSOR.get(key, 0) % len(playlist)
                    _SEQ_CURSOR[key] = i + 1
                    item = playlist[i]
                return walk(int(item.get('play_id') or 0))
            kids = (sem.get('children') or {}).get('ids') or []
            if kids:
                return walk(int(random.choice(kids)))
        elif obj.type_id in (6, 7, 9):
            kids = (sem.get('children') or {}).get('ids') or []
            if kids:
                return walk(int(kids[0]))
        return None

    return walk(event_id)


def _effective_spatial(bank, sound_oid):
    om = bank.object_map()
    seen = set()
    oid = sound_oid
    while oid and oid in om and oid not in seen:
        seen.add(oid)
        sem = semantic_decode(bank, om[oid])
        node_base = sem.get('node_base') or {}
        for prop in ((node_base.get('properties') or {}).get('items') or []):
            if prop.get('name') == 'AttenuationID':
                aid = int((prop.get('decoded') or {}).get('value') or 0)
                if aid in om and om[aid].type_id == 14:
                    return attenuation_to_blender(semantic_decode(bank, om[aid]))
        oid = int(node_base.get('parent_id') or 0)
    return None


def _preview_cache(bank_id, media_id):
    directory = os.path.join(
        bpy.app.tempdir or tempfile.gettempdir(), _PREVIEW_CACHE_NAME
    )
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, '%u_%u.wav' % (int(bank_id), int(media_id)))


def _direct_preview_path(path):
    # Direct Audio may be any format Blender/our fallback decoder understands.
    # Normalize it before aud.Device playback; WEM keeps its own vgmstream path.
    return preview_wav_for_file(path, cache_name=_PREVIEW_CACHE_NAME)


def _choose_record_variant_with_index(rec):
    variants = variants_from_record(rec)
    if not variants:
        return -1, None
    weights = [max(0, int(v.get('weight', 50000) or 0)) for v in variants]
    index = random.choices(list(range(len(variants))), weights=weights if any(weights) else None, k=1)[0]
    return int(index), variants[int(index)]


def _choose_record_variant(rec):
    return _choose_record_variant_with_index(rec)[1]


def preview_path_for_record(rec):
    if not rec:
        return ''
    if rec.get('mode') in {'DIRECT_AUDIO', 'EDITABLE_COPY', 'EDITABLE_VARIANTS'}:
        variant = _choose_record_variant(rec)
        return variant_effective_audio_path(rec, variant) if variant else ''
    bank = bank_from_locator(rec['source'])
    picked = _choose_from_bank(bank, int(rec.get('event_id') or 0))
    if not picked:
        return ''
    mid = int(picked[0]); blob = bank.media().get(mid)
    if blob is None:
        return ''
    out = _preview_cache(bank.header.bank_id, mid)
    if not os.path.isfile(out):
        decode_wem_blob(blob, out, auto_install=True)
    return out

def _configure_listener_from_scene(dev):
    """Best-effort listener mapping. No camera -> keep preview effectively 2D."""
    scene = bpy.context.scene
    cam = getattr(scene, 'camera', None)
    if cam is None:
        return False
    try:
        loc = cam.matrix_world.translation
        dev.listener_location = tuple(loc)
        # aud expects a quaternion orientation when the property is available.
        try:
            dev.listener_orientation = tuple(cam.matrix_world.to_quaternion())
        except Exception:
            pass
        return True
    except Exception:
        return False


def play_event(collection, event_name, world_location=None, volume=1.0):
    rec = event_record(collection, event_name)
    if not rec:
        raise RuntimeError('Event is not imported into Blender: %s' % event_name)

    spatial = None
    hirc_gain = 1.0
    if rec.get('mode') in {'DIRECT_AUDIO', 'EDITABLE_COPY', 'EDITABLE_VARIANTS'}:
        variant_index, variant = _choose_record_variant_with_index(rec)
        if not variant:
            raise RuntimeError('Event has no audio variants: %s' % event_name)
        path = variant_effective_audio_path(rec, variant)
        # Persisted CAkSound controls must sound the same when the Event is
        # triggered from Prefab/Sequence preview as they do inside AUDIO.
        params = preview_params_for_variant(rec, variant, variant_index)
        path, hirc_gain = render_preview_wav(path, params)
        spatial = preview_spatial_for_variant(rec, variant, variant_index)
    else:
        bank = bank_from_locator(rec['source'])
        picked = _choose_from_bank(bank, int(rec['event_id']))
        if not picked:
            raise RuntimeError('Event did not resolve to an embedded Sound')
        media_id, sound_oid = picked
        blob = bank.media().get(media_id)
        if blob is None:
            raise RuntimeError('WEM %u is not embedded' % media_id)
        path = _preview_cache(bank.header.bank_id, media_id)
        if not os.path.isfile(path):
            decode_wem_blob(blob, path, auto_install=True)
        spatial = _effective_spatial(bank, sound_oid)

    dev = _device()
    if dev is None:
        raise RuntimeError('Blender aud module/device is unavailable')

    snd = aud.Sound(path)
    handle = dev.play(snd)
    _HANDLES.append(handle)

    try:
        handle.volume = max(0.0, float(volume) * float(hirc_gain))
    except Exception:
        pass

    has_listener = _configure_listener_from_scene(dev)
    if world_location is not None and has_listener:
        try:
            handle.relative = False
            handle.location = tuple(world_location)
        except Exception:
            pass
    else:
        # Reliable audible preview when no scene Camera exists. The serialized
        # emitter transform is still used as soon as a listener camera exists.
        try:
            handle.relative = True
        except Exception:
            pass

    if spatial:
        try:
            if spatial.get('distance_reference') is not None:
                handle.distance_reference = float(spatial['distance_reference'])
            if spatial.get('distance_maximum') is not None:
                handle.distance_maximum = float(spatial['distance_maximum'])
        except Exception:
            pass

    return handle


def _property_name(parameter):
    value = parameter.get('property')
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get('__cvalue__') or ''))
            elif item is not None:
                parts.append(str(item))
        return '.'.join([p for p in parts if p])
    if isinstance(value, dict):
        return str(value.get('__cvalue__') or '')
    return ''


def _unwrap(value):
    if isinstance(value, dict) and '__cvalue__' in value:
        return value.get('__cvalue__')
    return value


def _track_fade_key_frames(track, fps):
    frames = []
    for parameter in track.get('parameters', []) or []:
        if parameter.get('component') != 'BW::Sound3DComponent':
            continue
        if _property_name(parameter).lower() != 'fade activated':
            continue
        for key in parameter.get('keys', []) or []:
            if bool(_unwrap(key.get('value'))):
                frame = 1 + int(round(float(key.get('time', 0.0) or 0.0) * fps))
                frames.append(frame)
    return frames


def _start_track(root_key, layer_name, track_index, collection, node, track, obj):
    comp = (node.get('components') or {}).get('BW::Sound3DComponent') or {}
    event_name = str(comp.get('Event name') or '').strip()
    if not event_name:
        return
    location = None
    if obj is not None:
        try:
            location = obj.matrix_world.translation.copy()
        except Exception:
            location = None
    volume = float(comp.get('Volume', 1.0) or 1.0)
    handle = play_event(collection, event_name, location, volume=volume)
    key = (root_key, layer_name, int(track_index))
    old = _TRACK_HANDLES.get(key)
    if old:
        _stop_handle(old.get('handle'))
    _TRACK_HANDLES[key] = {
        'handle': handle,
        'base_volume': volume,
        'fade_start': None,
        'fade_end': None,
    }
    print(
        '[WoT Sound IO] play %s from serialized emitter %s' %
        (event_name, node.get('name') or node.get('uuid'))
    )


def _begin_fade(track_key, current_frame, fade_seconds, fps):
    state = _TRACK_HANDLES.get(track_key)
    if not state:
        return
    duration_frames = max(1, int(round(max(0.0, fade_seconds) * fps)))
    state['fade_start'] = int(current_frame)
    state['fade_end'] = int(current_frame) + duration_frames


def _update_fades(current_frame):
    dead = []
    for key, state in _TRACK_HANDLES.items():
        start = state.get('fade_start')
        end = state.get('fade_end')
        if start is None or end is None:
            continue
        handle = state.get('handle')
        if current_frame >= end:
            _stop_handle(handle)
            dead.append(key)
            continue
        t = (float(current_frame) - float(start)) / max(1.0, float(end - start))
        try:
            handle.volume = max(0.0, state.get('base_volume', 1.0) * (1.0 - t))
        except Exception:
            pass
    for key in dead:
        _TRACK_HANDLES.pop(key, None)


def _frame_handler(scene, depsgraph=None):
    scene_key = scene.as_pointer()
    current = int(scene.frame_current)
    previous = _LAST_FRAME.get(scene_key, current)
    _LAST_FRAME[scene_key] = current

    if current <= previous:
        # Scrub/restart/loop: discard old voices so crossing the start frame again
        # produces exactly one fresh Event post.
        stop_all()
        return

    try:
        from ..prefab.resource import all_roots, resource_from_object, active_state, object_uuid
        from ..prefab.raw_storage import load_raw_prefab
        from ..prefab.schema import find_layer, index_game_objects
    except Exception:
        return

    fps = float(scene.render.fps) / float(scene.render.fps_base or 1.0)

    for root in all_roots():
        root_key = root.as_pointer()
        sequence_uuid, layer_name = active_state(root)
        if not sequence_uuid or not layer_name:
            continue

        layer_identity = (sequence_uuid, layer_name)
        if _ROOT_LAYER.get(root_key) != layer_identity:
            _stop_root_tracks(root_key)
            _ROOT_LAYER[root_key] = layer_identity
            _ROOT_RUNTIME_CACHE.pop(root_key, None)

        # Parsing the complete prefab JSON and rebuilding its UUID index every
        # animation frame is expensive on large resources. Cache it until the
        # raw prefab revision or active layer changes.
        try:
            revision = int(root.get('wot_prefab_raw_revision', 0) or 0)
        except Exception:
            revision = 0
        cache_key = (revision, str(sequence_uuid), str(layer_name))
        cached = _ROOT_RUNTIME_CACHE.get(root_key)
        if not cached or cached.get('key') != cache_key:
            try:
                data = load_raw_prefab(root)
                layer = find_layer(data, sequence_uuid, layer_name)
                collection = resource_from_object(root)
                index = index_game_objects(data['objects'])
                live_by_uuid = {}
                if collection is not None:
                    for obj in collection.all_objects:
                        try:
                            uid = object_uuid(obj)
                            if uid:
                                live_by_uuid[uid] = obj
                        except Exception:
                            pass
                cached = {'key': cache_key, 'layer': layer, 'collection': collection,
                          'index': index, 'live_by_uuid': live_by_uuid}
                _ROOT_RUNTIME_CACHE[root_key] = cached
            except Exception:
                continue
        layer = cached.get('layer')
        collection = cached.get('collection')
        index = cached.get('index') or {}
        live_by_uuid = cached.get('live_by_uuid') or {}

        for track_index, track in enumerate((layer or {}).get('tracks', []) or []):
            node = index.get(track.get('object')) or {}
            component = (node.get('components') or {}).get('BW::Sound3DComponent')
            if not isinstance(component, dict):
                continue

            start_frame = 1 + int(round(float(track.get('startTime', 0.0) or 0.0) * fps))
            track_key = (root_key, layer_name, int(track_index))

            if previous < start_frame <= current:
                try:
                    _start_track(
                        root_key, layer_name, track_index, collection,
                        node, track, live_by_uuid.get(track.get('object')),
                    )
                except Exception as exc:
                    print(
                        '[WoT Sound IO] preview %s: %s' %
                        (str(component.get('Event name') or ''), exc)
                    )

            for fade_frame in _track_fade_key_frames(track, fps):
                if previous < fade_frame <= current:
                    _begin_fade(
                        track_key, fade_frame,
                        float(component.get('Fade time', 0.0) or 0.0),
                        fps,
                    )

    _update_fades(current)


def register():
    if _frame_handler not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(_frame_handler)


def unregister():
    stop_all()
    _LAST_FRAME.clear()
    _ROOT_LAYER.clear()
    _ROOT_RUNTIME_CACHE.clear()
    try:
        bpy.app.handlers.frame_change_post.remove(_frame_handler)
    except Exception:
        pass
