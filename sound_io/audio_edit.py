# -*- coding: utf-8 -*-
"""Non-destructive per-variant waveform editing for WoT Sound IO.

v1.25 timing model:
- target_duration (GREEN) renders the full source first and is the only time-scale control
- trim_in/trim_out (YELLOW) are a final-timeline gate applied after GREEN
- YELLOW never resamples, shifts, stretches, or compresses samples
- GREEN may compress or stretch the complete source to any positive duration
- enlarging GREEN stretches/slows the complete source instead of appending silence
- YELLOW outside the rendered waveform is naturally silence
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import wave
from pathlib import Path

try:
    import bpy
except Exception:
    bpy = None
try:
    import numpy as np
except Exception:
    np = None

from .project import record_variants

DEFAULT_EDIT = {
    'trim_in': 0.0,
    'trim_out': 0.0,
    'target_duration': 0.0,
    'speed': 1.0,
    'gain_db': 0.0,
    'fade_in': 0.0,
    'fade_out': 0.0,
    'reverse': False,
    'normalize': False,
    'normalize_peak_db': -1.0,
}


def edit_settings(rec):
    out = dict(DEFAULT_EDIT)
    raw = (rec or {}).get('audio_edit') or {}
    if isinstance(raw, dict):
        out.update(raw)
    return out


def variant_edit_settings(variant):
    return edit_settings(variant)


def _trim_bounds(info, e):
    """Return source-timeline trim bounds without clamping to file end.

    Time after the physical source duration is valid and represents silence.
    This is intentional: yellow trim handles may live beyond the end of the
    waveform while the output container remains completely independent.
    """
    duration = float(info['duration'])
    start = max(0.0, float(e.get('trim_in', 0.0) or 0.0))
    raw_end = float(e.get('trim_out', 0.0) or 0.0)
    end = raw_end if raw_end > 0.0 else duration
    end = max(start, end)
    return start, end


def variant_has_edits(variant):
    e = variant_edit_settings(variant)
    return (
        float(e['trim_in']) > 1e-9 or float(e['trim_out']) > 1e-9 or
        float(e.get('target_duration', 0.0) or 0.0) > 1e-9 or
        abs(float(e.get('speed', 1.0) or 1.0) - 1.0) > 1e-9 or
        abs(float(e['gain_db'])) > 1e-9 or float(e['fade_in']) > 1e-9 or
        float(e['fade_out']) > 1e-9 or bool(e['reverse']) or bool(e['normalize'])
    )


def has_edits(rec):
    vars_ = record_variants(rec)
    return any(variant_has_edits(v) for v in vars_)


def _cache_dir(name):
    if bpy is not None:
        try:
            p = bpy.utils.user_resource('CONFIG', path='wot_sound_io/' + name, create=True)
            if p:
                return os.path.abspath(p)
        except Exception:
            pass
    p = os.path.join(tempfile.gettempdir(), 'wot_sound_io', name)
    os.makedirs(p, exist_ok=True)
    return os.path.abspath(p)


def _imported_wem_pcm_path(event_rec, variant):
    from .bank_scanner import bank_from_locator
    from .audio_convert import decode_wem_blob
    source = event_rec.get('source')
    mid = int(variant.get('media_id') or 0)
    cached=str(variant.get('audio_path') or '')
    if os.path.basename(os.path.dirname(cached))=='lazy_wem_v1' and os.path.isfile(cached):
        blob=Path(cached).read_bytes()
        if hashlib.sha1(blob).hexdigest()+'.wem'!=os.path.basename(cached):
            raise RuntimeError('Cached WEM checksum mismatch')
        bank_id=int((event_rec or {}).get('source_bank_id') or 0)
    else:
        if not source or not mid:
            raise RuntimeError('Imported variant has no source bank/media ID')
        bank = bank_from_locator(source)
        blob = bank.media().get(mid)
        bank_id=int(bank.header.bank_id)
    if blob is None:
        raise RuntimeError('Imported WEM %u is not embedded in source bank' % mid)
    h = hashlib.sha1(blob).hexdigest()[:20]
    out = os.path.join(_cache_dir('imported_wem_pcm_v1'), '%u_%u_%s.wav' % (bank_id, mid, h))
    if not os.path.isfile(out):
        decode_wem_blob(blob, out, auto_install=True)
    return out


def variant_source_pcm_path(event_rec, variant):
    if (variant or {}).get('kind') == 'IMPORTED_WEM':
        return _imported_wem_pcm_path(event_rec, variant)
    path = str((variant or {}).get('audio_path') or '')
    if not path:
        # old single-audio event fallback
        path = str((event_rec or {}).get('audio_path') or '')
    if not path:
        raise RuntimeError('Variant has no audio source')
    from .audio_convert import preview_wav_for_file
    return preview_wav_for_file(path, cache_name='wot_wwise_edit_source_v2')


def _riff_pcm16_payload(path):
    """Read PCM16 from ordinary WAVE or WAVE_FORMAT_EXTENSIBLE.

    Python 3.11's :mod:`wave` rejects WoT-tool PCM-WEM preview files whose
    ``wFormatTag`` is 0xFFFE even when the sub-format is plain PCM.  Parse the
    tiny RIFF subset ourselves as a fallback so exported custom banks can be
    reopened and edited without requiring ffmpeg to rewrite the preview WAV.
    """
    import struct
    blob = Path(path).read_bytes()
    if len(blob) < 12 or blob[:4] not in (b'RIFF', b'RF64') or blob[8:12] != b'WAVE':
        raise RuntimeError('Audio edit expects a RIFF/WAVE file')
    fmt = None; data = None
    pos = 12
    while pos + 8 <= len(blob):
        tag = blob[pos:pos+4]
        size = struct.unpack_from('<I', blob, pos + 4)[0]
        start = pos + 8; end = min(len(blob), start + size)
        payload = blob[start:end]
        if tag == b'fmt ': fmt = payload
        elif tag == b'data': data = payload
        pos = start + size + (size & 1)
    if fmt is None or len(fmt) < 16 or data is None:
        raise RuntimeError('WAVE file is missing fmt/data chunks')
    wtag, channels, rate, _avg, block_align, bits = struct.unpack_from('<HHIIHH', fmt, 0)
    if wtag == 0xFFFE:
        if len(fmt) < 40:
            raise RuntimeError('Invalid WAVE_FORMAT_EXTENSIBLE fmt chunk')
        sub = fmt[24:40]
        pcm_guid = b'\x01\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71'
        if sub != pcm_guid:
            raise RuntimeError('WAVE_FORMAT_EXTENSIBLE sub-format is not PCM')
    elif wtag != 1:
        raise RuntimeError('Audio edit expects PCM WAV, format=%d' % int(wtag))
    if int(bits) != 16 or int(channels) <= 0:
        raise RuntimeError('Audio edit expects uncompressed 16-bit PCM WAV')
    if int(block_align) <= 0:
        block_align = int(channels) * 2
    frames = len(data) // int(block_align)
    data = data[:frames * int(block_align)]
    return data, int(rate), int(channels), frames


def wav_info(path):
    try:
        with wave.open(path, 'rb') as w:
            frames = int(w.getnframes()); rate = int(w.getframerate())
            channels = int(w.getnchannels()); width = int(w.getsampwidth())
    except wave.Error:
        _raw, rate, channels, frames = _riff_pcm16_payload(path)
        width = 2
    return {
        'frames': frames, 'sample_rate': rate, 'channels': channels,
        'sample_width': width, 'duration': (float(frames) / float(rate)) if rate else 0.0,
    }


def variant_source_info(event_rec, variant):
    return wav_info(variant_source_pcm_path(event_rec, variant))


def read_pcm16(path):
    try:
        with wave.open(path, 'rb') as w:
            channels = int(w.getnchannels()); rate = int(w.getframerate())
            width = int(w.getsampwidth()); frames = int(w.getnframes()); comp = w.getcomptype()
            if width != 2 or comp != 'NONE':
                raise RuntimeError('Audio edit expects uncompressed 16-bit PCM WAV')
            raw = w.readframes(frames)
    except wave.Error:
        raw, rate, channels, frames = _riff_pcm16_payload(path)
    if np is None:
        raise RuntimeError('NumPy is unavailable in this Blender Python build')
    data = np.frombuffer(raw, dtype='<i2').astype(np.float32)
    data = data.reshape((-1, channels if channels > 1 else 1))
    return data, rate, channels


def _read_pcm16(path):
    return read_pcm16(path)


def variant_waveform_envelope(event_rec, variant, bins=1200):
    path = variant_source_pcm_path(event_rec, variant)
    data, rate, channels = _read_pcm16(path)
    if len(data) == 0:
        return {'duration': 0.0, 'mins': [0.0], 'maxs': [0.0], 'sample_rate': rate}
    mono = np.mean(data, axis=1) / 32768.0
    bins = max(64, min(int(bins), max(64, len(mono))))
    edges = np.linspace(0, len(mono), bins + 1, dtype=np.int64)
    mins = np.zeros(bins, dtype=np.float32); maxs = np.zeros(bins, dtype=np.float32)
    for i in range(bins):
        a = int(edges[i]); b = int(edges[i + 1])
        if b <= a: b = min(len(mono), a + 1)
        chunk = mono[a:b]
        if len(chunk):
            mins[i] = float(np.min(chunk)); maxs[i] = float(np.max(chunk))
    return {'duration': float(len(data)) / float(rate or 1), 'mins': mins.tolist(), 'maxs': maxs.tolist(), 'sample_rate': rate}


def _resample_to_length(data, out_len):
    out_len = max(1, int(out_len))
    if len(data) < 2 or out_len == len(data):
        return data
    src_x = np.arange(len(data), dtype=np.float64)
    dst_x = np.linspace(0.0, float(len(data) - 1), out_len, dtype=np.float64)
    out = np.empty((out_len, data.shape[1]), dtype=np.float32)
    for ch in range(data.shape[1]):
        out[:, ch] = np.interp(dst_x, src_x, data[:, ch]).astype(np.float32)
    return out


def _apply_fade(data, rate, seconds, fade_in=True):
    count = min(len(data), max(0, int(round(float(seconds) * rate))))
    if count <= 0: return
    if fade_in:
        ramp = np.linspace(0.0, 1.0, count, endpoint=True, dtype=np.float32); data[:count] *= ramp[:, None]
    else:
        ramp = np.linspace(1.0, 0.0, count, endpoint=True, dtype=np.float32); data[-count:] *= ramp[:, None]


def _write_pcm16(path, data, rate, channels):
    data = np.clip(np.rint(data), -32768, 32767).astype('<i2')
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    with wave.open(path, 'wb') as w:
        w.setnchannels(int(channels)); w.setsampwidth(2); w.setframerate(int(rate)); w.writeframes(data.tobytes(order='C'))


def bake_variant_audio(event_rec, variant, force=False, settings_override=None):
    """Bake one variant with GREEN-first, YELLOW-second timeline semantics.

    v1.25 invariant:
      1) GREEN Output Size transforms the FULL source and is the ONLY speed/time-scale control.
      2) GREEN has no source-duration ceiling: it may compress or stretch the source.
      3) YELLOW IN/OUT never participates in resampling.
      4) YELLOW remains a gate/mask on the already-built final output timeline.
      5) Everything outside the yellow gate is real zero PCM (silence).

    GREEN behavior:
      target < source_duration  -> compress the complete source to target.
      target = source_duration  -> natural speed.
      target > source_duration  -> stretch/slow the complete source to target.

    YELLOW behavior:
      Keeps samples whose FINAL timeline time is inside [trim_in, trim_out].
      It may extend beyond the real waveform; that area is simply silence.
      Moving yellow handles therefore cannot alter playback speed or waveform geometry.
    """
    source = variant_source_pcm_path(event_rec, variant)
    e = dict(variant_edit_settings(variant))
    if settings_override:
        e.update(settings_override)

    h = hashlib.sha1()
    with open(source, 'rb') as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    h.update(b'WOT_SOUND_EDIT_V1_25_UNBOUNDED_GREEN_STRETCH')
    h.update(json.dumps(e, sort_keys=True, separators=(',', ':')).encode('utf-8'))
    out = os.path.join(_cache_dir('edited_cache_v6_unbounded_green'), h.hexdigest() + '_edited.wav')
    if os.path.isfile(out) and not force:
        return out

    src, rate, channels = _read_pcm16(source)
    source_duration = float(len(src)) / float(rate or 1)

    # GREEN: build the complete final container first. Nothing yellow-related is
    # allowed to participate in this calculation.
    target = float(e.get('target_duration', 0.0) or 0.0)
    if target <= 0.0:
        target = source_duration
    target = max(1.0 / float(rate or 1), target)
    out_len = max(1, int(round(target * rate)))
    data = np.zeros((out_len, channels), dtype=np.float32)

    if len(src):
        # GREEN always maps the FULL source to the requested final duration.
        # This works in both directions and is independent from yellow trim.
        if out_len == len(src):
            data[:] = src[:out_len]
        else:
            rendered = _resample_to_length(src.copy(), out_len)
            data[:len(rendered)] = rendered[:out_len]

    if bool(e.get('reverse')) and len(data):
        # Reverse is a media operation from legacy/edit settings. Keep silence
        # semantics deterministic by reversing only the rendered container.
        data = data[::-1].copy()

    # YELLOW: gate the ALREADY rendered final timeline. No resampling, no shifting.
    trim_in = max(0.0, float(e.get('trim_in', 0.0) or 0.0))
    raw_out = float(e.get('trim_out', 0.0) or 0.0)
    trim_out = raw_out if raw_out > 0.0 else target
    trim_out = max(trim_in, trim_out)

    # A yellow range covering the whole physical source means "no trim".
    # This is important when GREEN stretches the sound beyond its natural
    # duration: moving GREEN alone must keep the entire sound audible.
    full_yellow = (trim_in <= (1.0 / float(rate or 1))) and (trim_out >= source_duration - (1.0 / float(rate or 1)))
    if not full_yellow:
        gate_a = max(0, min(out_len, int(round(trim_in * rate))))
        gate_b = max(gate_a, min(out_len, int(round(trim_out * rate))))
        if gate_a > 0:
            data[:gate_a] = 0.0
        if gate_b < out_len:
            data[gate_b:] = 0.0

    if bool(e.get('normalize')):
        peak = float(np.max(np.abs(data))) if len(data) else 0.0
        if peak > 1e-9:
            target_peak = 32767.0 * (10.0 ** (float(e.get('normalize_peak_db', -1.0)) / 20.0))
            data *= target_peak / peak
    data *= 10.0 ** (float(e.get('gain_db', 0.0)) / 20.0)
    _apply_fade(data, rate, e.get('fade_in', 0.0), True)
    _apply_fade(data, rate, e.get('fade_out', 0.0), False)
    _write_pcm16(out, data, rate, channels)
    return out

def variant_effective_audio_path(event_rec, variant):
    if variant_has_edits(variant):
        return bake_variant_audio(event_rec, variant)
    if (variant or {}).get('kind') == 'IMPORTED_WEM':
        return variant_source_pcm_path(event_rec, variant)
    path=str((variant or {}).get('audio_path') or (event_rec or {}).get('audio_path') or '')
    return variant_source_pcm_path(event_rec,variant) if path.lower().endswith('.wem') else path


def variant_edited_duration(event_rec, variant, settings=None):
    info = variant_source_info(event_rec, variant)
    e = dict(variant_edit_settings(variant)); e.update(settings or {})
    target = float(e.get('target_duration', 0.0) or 0.0)
    return target if target > 0.0 else float(info['duration'])

# Legacy single-variant wrappers used by older code/UI.
def _first_variant(rec):
    vs = record_variants(rec)
    if not vs: raise RuntimeError('Event has no audio variants')
    return vs[0]

def source_info(rec): return variant_source_info(rec, _first_variant(rec))
def waveform_envelope(rec, bins=1200): return variant_waveform_envelope(rec, _first_variant(rec), bins)
def bake_edited_audio(rec, force=False, settings_override=None): return bake_variant_audio(rec, _first_variant(rec), force, settings_override)
def effective_audio_path(rec): return variant_effective_audio_path(rec, _first_variant(rec))
def edited_duration(rec, settings=None): return variant_edited_duration(rec, _first_variant(rec), settings)
def natural_trim_duration(rec, settings=None):
    v=_first_variant(rec); info=variant_source_info(rec,v); e=dict(variant_edit_settings(v)); e.update(settings or {}); a,b=_trim_bounds(info,e); return max(0.0,b-a)

def summary(rec):
    vs = record_variants(rec)
    if not vs: return ''
    return '%d variant%s | Event preview chooses authored/random variant' % (len(vs), '' if len(vs)==1 else 's')
