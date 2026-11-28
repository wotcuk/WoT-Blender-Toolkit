# -*- coding: utf-8 -*-
"""Shared preview helpers for persisted HIRC Sound authoring state.

This module is intentionally Blender-independent.  The waveform editor and the
Prefab/Sequence preview runtime both use it so a saved CAkSound control has one
audible interpretation everywhere in Blender.  BNK export still serializes the
HIRC values; the DSP below is preview-only and is never baked into exported WEM
media.
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import wave


def _clamp(v, lo, hi):
    return max(float(lo), min(float(hi), float(v)))


def _variant_media_id(variant):
    v = variant or {}
    return int(v.get('original_media_id') or v.get('media_id') or v.get('source_media_id') or 0) & 0xFFFFFFFF


def _variant_sound_id(variant):
    v = variant or {}
    return int(v.get('sound_id') or v.get('source_sound_id') or 0) & 0xFFFFFFFF


def sound_object_for_variant(rec, variant, variant_index=None):
    graph = (rec or {}).get('hirc_graph') or {}
    objects = list(graph.get('objects') or [])
    sid = _variant_sound_id(variant)
    if sid:
        for obj in objects:
            if int(obj.get('type_id', 0) or 0) == 2 and (int(obj.get('object_id', 0) or 0) & 0xFFFFFFFF) == sid:
                return obj
    # Direct/custom graphs use deterministic variant:N roles even before the
    # media IDs are assigned by the BNK builder.
    if variant_index is not None:
        role = 'variant:%d' % int(variant_index)
        for obj in objects:
            if int(obj.get('type_id', 0) or 0) == 2 and str(obj.get('role') or '') == role:
                return obj
    mid = _variant_media_id(variant)
    if mid:
        for obj in objects:
            if int(obj.get('type_id', 0) or 0) != 2:
                continue
            if (int((obj.get('params') or {}).get('media_id', 0) or 0) & 0xFFFFFFFF) == mid:
                return obj
    return None


def preview_params_for_variant(rec, variant, variant_index=None):
    sound = sound_object_for_variant(rec, variant, variant_index)
    node = (((sound or {}).get('params') or {}).get('node') or {})
    return {
        'volume_db': float(node.get('volume_db', 0.0) or 0.0),
        'pitch_cents': float(node.get('pitch_cents', 0.0) or 0.0),
        'lpf': float(node.get('lpf', 0.0) or 0.0),
        'hpf': float(node.get('hpf', 0.0) or 0.0),
        'positioning_3d': bool(node.get('positioning_3d', False)),
        'spatialization_mode': int(node.get('spatialization_mode', 0) or 0),
        'output_bus_id': int(node.get('output_bus_id', 0) or 0) & 0xFFFFFFFF,
        'attenuation_id': int(node.get('attenuation_id', 0) or 0) & 0xFFFFFFFF,
        'max_instances': int(node.get('max_instances', 0) or 0),
    }


def preview_spatial_for_variant(rec, variant, variant_index=None):
    """Return Blender-aud distance hints for the authored Sound node.

    This mirrors only the practical 3D distance envelope in Blender preview;
    routing/bus/FX identities remain BNK/HIRC authoring state and are not
    emulated by aud.Device.
    """
    params = preview_params_for_variant(rec, variant, variant_index)
    if not params.get('positioning_3d'):
        return None
    aid = int(params.get('attenuation_id', 0) or 0) & 0xFFFFFFFF
    result = {'positioning_3d': True, 'spatialization_mode': params.get('spatialization_mode', 0)}
    if not aid:
        return result
    graph = (rec or {}).get('hirc_graph') or {}
    att = next((o for o in graph.get('objects') or []
                if int(o.get('type_id', 0) or 0) == 14 and
                (int(o.get('object_id', 0) or 0) & 0xFFFFFFFF) == aid), None)
    curves = list(((att or {}).get('params') or {}).get('curves') or [])
    points = list((curves[0] or {}).get('points') or []) if curves else []
    if points:
        distances = [max(0.0, float(pt.get('from', 0.0) or 0.0)) for pt in points]
        positive = [x for x in distances if x > 0.0]
        if positive:
            result['distance_reference'] = min(positive)
            result['distance_maximum'] = max(positive)
    return result


def render_preview_wav(base_path, params):
    """Apply CAkSound Volume/Pitch/LPF/HPF to a temporary preview WAV.

    Returns ``(path, fallback_gain)``.  When NumPy is unavailable only Volume
    can still be represented, via ``fallback_gain`` on aud.Handle.
    """
    base_path = os.path.abspath(os.fspath(base_path))
    params = dict(params or {})
    volume = float(params.get('volume_db', 0.0) or 0.0)
    pitch = float(params.get('pitch_cents', 0.0) or 0.0)
    lpf = _clamp(params.get('lpf', 0.0) or 0.0, 0.0, 100.0)
    hpf = _clamp(params.get('hpf', 0.0) or 0.0, 0.0, 100.0)
    if abs(volume) < 1e-6 and abs(pitch) < 1e-6 and lpf < 1e-6 and hpf < 1e-6:
        return base_path, 1.0
    try:
        import numpy as np
    except Exception:
        return base_path, 10.0 ** (volume / 20.0)

    try:
        st = os.stat(base_path)
        mtime_ns = int(getattr(st, 'st_mtime_ns', int(st.st_mtime * 1000000000.0)))
        key = '%s|%d|%d|%.5f|%.5f|%.5f|%.5f' % (
            base_path, mtime_ns, int(st.st_size), volume, pitch, lpf, hpf)
        digest = hashlib.sha1(key.encode('utf-8')).hexdigest()
        cache = os.path.join(tempfile.gettempdir(), 'wot_sound_io', 'hirc_live_preview_v2')
        os.makedirs(cache, exist_ok=True)
        out = os.path.join(cache, digest + '.wav')
        if os.path.isfile(out):
            return out, 1.0

        # Use the same reader as the waveform editor.  It accepts both normal
        # PCM WAV and the WAVE_FORMAT_EXTENSIBLE PCM generated for WoT custom
        # banks, which Python 3.11's wave module otherwise rejects (65534).
        from .audio_edit import read_pcm16
        data, rate, channels = read_pcm16(base_path)

        if len(data) > 1 and abs(pitch) > 0.01:
            factor = 2.0 ** (pitch / 1200.0)
            out_len = max(1, int(round(len(data) / max(0.125, min(8.0, factor)))))
            src_x = np.arange(len(data), dtype=np.float64)
            dst_x = np.linspace(0.0, float(len(data) - 1), out_len, dtype=np.float64)
            pitched = np.empty((out_len, data.shape[1]), dtype=np.float32)
            for ch in range(data.shape[1]):
                pitched[:, ch] = np.interp(dst_x, src_x, data[:, ch]).astype(np.float32)
            data = pitched

        def moving_average(arr, window):
            window = max(1, int(window))
            if window <= 1 or len(arr) < 2:
                return arr.copy()
            pad = window // 2
            padded = np.pad(arr, ((pad, pad), (0, 0)), mode='edge')
            cs = np.vstack((np.zeros((1, arr.shape[1]), dtype=np.float64),
                            np.cumsum(padded, axis=0, dtype=np.float64)))
            sm = (cs[window:] - cs[:-window]) / float(window)
            if len(sm) > len(arr):
                sm = sm[:len(arr)]
            elif len(sm) < len(arr):
                sm = np.pad(sm, ((0, len(arr) - len(sm)), (0, 0)), mode='edge')
            return sm.astype(np.float32)

        if lpf > 0.01:
            data = moving_average(data, 1 + int((lpf / 100.0) ** 2 * 255.0))
        if hpf > 0.01:
            low = moving_average(data, 2 + int((hpf / 100.0) ** 2 * 127.0))
            data = data - low
        if abs(volume) > 1e-6:
            data *= 10.0 ** (volume / 20.0)

        pcm = np.clip(np.rint(data), -32768, 32767).astype('<i2')
        with wave.open(out, 'wb') as w:
            w.setnchannels(channels)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm.tobytes(order='C'))
        return out, 1.0
    except Exception:
        # Never break ordinary audio preview because one DSP preview path could
        # not be materialized. Volume is still representable on aud.Handle.
        return base_path, 10.0 ** (volume / 20.0)
