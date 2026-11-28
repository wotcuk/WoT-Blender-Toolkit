# -*- coding: utf-8 -*-
"""Universal audio import/normalization for Blender WoT Sound IO.

Pipeline
--------
* WEM: preserve original Wwise media for BNK export; vgmstream is used only for
  Blender preview decoding.
* Any other file: normalize to 48 kHz signed-16 PCM WAV. Blender's own ``aud``
  decoder/writer is tried first. This covers the formats Blender/FFmpeg already
  understands without an extra install.
* If Blender cannot decode the source, an addon-managed portable FFmpeg backend
  is used automatically. The file picker deliberately accepts every extension;
  actual support is content/decoder based, not an extension whitelist.

Direct imports are copied/converted into a managed cache so preview/export does
not continue to depend on the original source path.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

try:
    import bpy
except Exception:
    bpy = None
try:
    import aud
except Exception:
    aud = None

from .decoder_bootstrap import locate_decoder, install_decoder
from .converter_bootstrap import locate_ffmpeg, install_ffmpeg


def vgmstream_cli(allow_install=False):
    p = locate_decoder()
    if p:
        return p
    if allow_install:
        return install_decoder()
    return ''


def ffmpeg_cli(allow_install=False):
    p = locate_ffmpeg()
    if p:
        return p
    if allow_install:
        return install_ffmpeg()
    return ''


def is_riff_wave(blob):
    return len(blob) >= 12 and blob[:4] in (b'RIFF', b'RIFX') and blob[8:12] == b'WAVE'


def wave_format_tag(blob):
    if not is_riff_wave(blob):
        return None
    pos = 12
    endian = '>' if blob[:4] == b'RIFX' else '<'
    while pos + 8 <= len(blob):
        tag = blob[pos:pos + 4]
        size = struct.unpack_from(endian + 'I', blob, pos + 4)[0]
        if tag == b'fmt ' and size >= 2 and pos + 8 + size <= len(blob):
            return struct.unpack_from(endian + 'H', blob, pos + 8)[0]
        pos += 8 + size + (size & 1)
    return None


def _riff_chunks(blob):
    """Return RIFF/WAVE chunks as ``[(tag, payload), ...]``.

    This is intentionally small and strict because it is also used by the BNK
    exporter to build the exact PCM-WEM container format accepted by WoT's
    Wwise 2023.1/v150 runtime.
    """
    if not is_riff_wave(blob) or blob[:4] != b'RIFF':
        raise RuntimeError('Expected little-endian RIFF/WAVE PCM audio')
    out = []
    pos = 12
    while pos + 8 <= len(blob):
        tag = blob[pos:pos + 4]
        size = struct.unpack_from('<I', blob, pos + 4)[0]
        end = pos + 8 + size
        if end > len(blob):
            raise RuntimeError('Truncated RIFF/WAVE chunk')
        out.append((tag, blob[pos + 8:end]))
        pos = end + (size & 1)
    return out


def _riff_chunk(tag, payload):
    payload = bytes(payload)
    return bytes(tag) + struct.pack('<I', len(payload)) + payload + (b'\0' if len(payload) & 1 else b'')


def pcm_wav_to_wwise_wem(blob):
    """Wrap PCM WAV data in WoT/Wwise's runtime-proven PCM-WEM container.

    Runtime tests against WoT 2.3.1.3 / Wwise bank v150 established that raw
    ``WAVE_FORMAT_PCM`` (tag 1) media can register in the bank but fails when
    Wwise creates the voice. The accepted form is ``WAVE_FORMAT_EXTENSIBLE``
    (tag 0xFFFE, 40-byte fmt) with the standard PCM subtype GUID. A Wwise hash
    chunk is not required, so the deterministic exporter emits only fmt+data.
    """
    chunks = _riff_chunks(blob)
    fmt = next((p for t, p in chunks if t == b'fmt '), None)
    pcm = next((p for t, p in chunks if t == b'data'), None)
    if fmt is None or pcm is None or len(fmt) < 16:
        raise RuntimeError('PCM WAV must contain fmt and data chunks')

    tag, channels, rate, _avg, _align, bits = struct.unpack_from('<HHIIHH', fmt, 0)
    if tag == 0xFFFE and len(fmt) >= 40:
        # Rebuild rather than pass through so LIST/JUNK/metadata chunks never
        # leak into the embedded WEM. This matches the successful no-hash test.
        pass
    elif tag != 1:
        raise RuntimeError('Expected PCM WAV (format tag 1/0xFFFE), got 0x%04X' % tag)
    if bits != 16:
        raise RuntimeError('WoT PCM-WEM export currently requires 16-bit PCM')
    if channels < 1 or channels > 8:
        raise RuntimeError('Unsupported PCM channel count: %d' % channels)

    bytes_per_sample = bits // 8
    block_align = channels * bytes_per_sample
    avg = rate * block_align
    # Standard Microsoft speaker masks for the common mono/stereo cases. Keep
    # zero for unusual layouts rather than inventing channel semantics.
    channel_mask = 0x4 if channels == 1 else (0x3 if channels == 2 else 0)
    pcm_guid = bytes.fromhex('0100000000001000800000aa00389b71')
    fmt_ext = struct.pack(
        '<HHIIHHH', 0xFFFE, channels, rate, avg, block_align, bits, 22
    )
    fmt_ext += struct.pack('<HI', bits, channel_mask)
    fmt_ext += pcm_guid
    body = b'WAVE' + _riff_chunk(b'fmt ', fmt_ext) + _riff_chunk(b'data', pcm)
    return b'RIFF' + struct.pack('<I', len(body)) + body


def _managed_media_dir():
    if bpy is not None:
        try:
            p = bpy.utils.user_resource('CONFIG', path='wot_sound_io/media_cache_v1', create=True)
            if p:
                return os.path.abspath(p)
        except Exception:
            pass
    p = os.path.join(tempfile.gettempdir(), 'wot_sound_io', 'media_cache_v1')
    os.makedirs(p, exist_ok=True)
    return os.path.abspath(p)


def _sha1_file(path):
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _run_hidden(cmd, cwd=None):
    kw = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd)
    if os.name == 'nt' and hasattr(subprocess, 'CREATE_NO_WINDOW'):
        kw['creationflags'] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(cmd, **kw)


def _aud_channels(sound):
    try:
        specs = sound.specs
        if isinstance(specs, (tuple, list)) and len(specs) >= 2:
            return max(1, min(8, int(specs[1])))
        ch = getattr(specs, 'channels', None)
        if ch is not None:
            return max(1, min(8, int(ch)))
    except Exception:
        pass
    return 2


def _convert_with_blender_aud(source, out_wav):
    if aud is None:
        raise RuntimeError('Blender aud module unavailable')
    fmt = getattr(aud, 'FORMAT_S16', None)
    container = getattr(aud, 'CONTAINER_WAV', None)
    codec = getattr(aud, 'CODEC_PCM', None)
    if fmt is None or container is None or codec is None:
        raise RuntimeError('Blender aud writer constants unavailable')
    snd = aud.Sound(source)
    channels = _aud_channels(snd)
    # aud.Sound.write is Blender's own decoder/writer path. Use a finite cached
    # source when possible so encoded seek quirks cannot leak into the output.
    try:
        cached = snd.cache()
        if cached is not None:
            snd = cached
    except Exception:
        pass
    snd.write(out_wav, 48000, channels, fmt, container, codec, 0, 4096)
    if not os.path.isfile(out_wav) or os.path.getsize(out_wav) < 44:
        raise RuntimeError('Blender aud produced no valid WAV output')
    return 'BLENDER_AUD'


def _convert_with_ffmpeg(source, out_wav, allow_install=True):
    ff = ffmpeg_cli(allow_install=allow_install)
    if not ff:
        raise RuntimeError('FFmpeg fallback is unavailable')
    cmd = [
        ff, '-hide_banner', '-loglevel', 'error', '-y',
        '-i', source, '-map', '0:a:0', '-vn', '-map_metadata', '-1',
        '-c:a', 'pcm_s16le', '-ar', '48000', out_wav,
    ]
    r = _run_hidden(cmd, cwd=os.path.dirname(ff) or None)
    if r.returncode != 0 or not os.path.isfile(out_wav):
        detail = r.stderr.decode('utf-8', 'replace')[-2000:]
        raise RuntimeError('FFmpeg could not decode this audio: %s' % detail)
    return 'FFMPEG'


def normalize_to_pcm_wav(source, out_wav, allow_install=True):
    """Decode an arbitrary non-WEM audio file into 48 kHz S16 PCM WAV."""
    source = os.path.abspath(os.path.expanduser(source or ''))
    out_wav = os.path.abspath(out_wav)
    if not os.path.isfile(source):
        raise RuntimeError('Audio file does not exist: %s' % source)
    os.makedirs(os.path.dirname(out_wav) or '.', exist_ok=True)

    aud_error = ''
    try:
        return _convert_with_blender_aud(source, out_wav)
    except Exception as exc:
        aud_error = str(exc)
        try:
            os.remove(out_wav)
        except OSError:
            pass

    try:
        return _convert_with_ffmpeg(source, out_wav, allow_install=allow_install)
    except Exception as exc:
        raise RuntimeError(
            'Audio format could not be converted. Blender aud: %s | fallback: %s' %
            (aud_error or 'unavailable', exc)
        )


def prepare_audio_source(path, allow_install=True):
    """Copy/convert a selected file into addon-managed media cache.

    Returns metadata containing ``managed_path``. WEM is preserved. Every other
    format becomes PCM WAV, so the same bytes are used by Blender preview and by
    the BNK builder.
    """
    source = os.path.abspath(os.path.expanduser(path or ''))
    if not os.path.isfile(source):
        raise RuntimeError('Audio file does not exist: %s' % source)
    digest = _sha1_file(source)
    ext = Path(source).suffix.lower()
    root = _managed_media_dir()
    os.makedirs(root, exist_ok=True)

    # Do not recursively re-normalize a file that is already our managed copy.
    try:
        inside_cache = os.path.commonpath([source, root]) == os.path.abspath(root)
    except Exception:
        inside_cache = False
    if inside_cache and ext in {'.wem', '.wav', '.wave'}:
        blob = Path(source).read_bytes()
        if ext == '.wem' and is_riff_wave(blob):
            return {
                'source_path': source, 'managed_path': source,
                'backend': 'CACHE_MANAGED_WEM', 'source_ext': ext,
            }
        if ext in {'.wav', '.wave'} and is_riff_wave(blob) and wave_format_tag(blob) in (1, 0xFFFE):
            return {
                'source_path': source, 'managed_path': source,
                'backend': 'CACHE_MANAGED_PCM', 'source_ext': ext,
            }

    if ext == '.wem':
        blob = Path(source).read_bytes()
        if not is_riff_wave(blob):
            raise RuntimeError('Selected .wem is not a RIFF/WAVE Wwise media file')
        target = os.path.join(root, digest + '.wem')
        if not os.path.isfile(target):
            shutil.copy2(source, target)
        return {
            'source_path': source, 'managed_path': target,
            'backend': 'WEM_PASSTHROUGH', 'source_ext': ext,
        }

    target = os.path.join(root, digest + '_48k_s16.wav')
    backend = 'CACHE'
    if not os.path.isfile(target):
        backend = normalize_to_pcm_wav(source, target, allow_install=allow_install)
    blob = Path(target).read_bytes()
    if not is_riff_wave(blob) or wave_format_tag(blob) not in (1, 0xFFFE):
        raise RuntimeError('Internal converter did not produce PCM WAV')
    return {
        'source_path': source, 'managed_path': target,
        'backend': backend, 'source_ext': ext,
    }


def audio_file_to_wem_blob(path):
    """Return embedded media bytes for a custom Wwise Event.

    Existing WEM stays byte-identical. Arbitrary source audio is normalized to
    PCM WAV first; Wwise embedded media is RIFF/WAVE based, so this is used as
    the new Event's self-contained media payload.
    """
    info = prepare_audio_source(path, allow_install=True)
    blob = Path(info['managed_path']).read_bytes()
    tag = wave_format_tag(blob)
    if tag in (1, 0xFFFE):
        return pcm_wav_to_wwise_wem(blob)
    # Existing authored WEM stays byte-identical. Editable/imported WEM paths
    # are decoded/baked to PCM before this function is called by bank_builder.
    return blob


def decode_wem_blob(blob, out_wav, auto_install=True):
    out_wav = os.path.abspath(out_wav)
    os.makedirs(os.path.dirname(out_wav), exist_ok=True)

    tag = wave_format_tag(blob)
    if tag in (1, 2, 3, 0x11, 0xFFFE):
        Path(out_wav).write_bytes(blob)
        return out_wav

    vg = vgmstream_cli(allow_install=auto_install)
    if not vg:
        raise RuntimeError('vgmstream-cli is unavailable')

    fd, tmp = tempfile.mkstemp(suffix='.wem')
    os.close(fd)
    try:
        Path(tmp).write_bytes(blob)
        r = _run_hidden([vg, '-i', '-o', out_wav, tmp], cwd=os.path.dirname(vg) or None)
        if r.returncode != 0 or not os.path.isfile(out_wav):
            detail = r.stderr.decode('utf-8', 'replace')[-1600:]
            raise RuntimeError('vgmstream decode failed: %s' % detail)
        return out_wav
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def preview_wav_for_file(path, cache_name='wot_wwise_preview_v3_universal'):
    """Return a Blender-playable path for arbitrary direct audio."""
    info = prepare_audio_source(path, allow_install=True)
    managed = info['managed_path']
    if managed.lower().endswith('.wav'):
        return managed
    # WEM needs a preview decode while export keeps original media bytes.
    blob = Path(managed).read_bytes()
    directory = os.path.join(
        (bpy.app.tempdir if bpy is not None else '') or tempfile.gettempdir(), cache_name
    )
    os.makedirs(directory, exist_ok=True)
    out = os.path.join(directory, 'direct_%s.wav' % hashlib.sha1(blob).hexdigest()[:16])
    if not os.path.isfile(out):
        decode_wem_blob(blob, out, auto_install=True)
    return out
