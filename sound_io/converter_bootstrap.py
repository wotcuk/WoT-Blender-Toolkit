# -*- coding: utf-8 -*-
"""Addon-managed fallback FFmpeg backend for arbitrary audio imports.

Primary conversion is Blender's own ``aud`` module, so normal MP3/OGG/FLAC/AAC
and other formats supported by Blender need no extra executable. If Blender's
reader cannot open a format, this module can install a private portable FFmpeg
copy into Blender user configuration. No system install and no WoT files are
modified.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import ssl
import tempfile
import urllib.request
import zipfile
from pathlib import Path

try:
    import bpy
except Exception:
    bpy = None

FFMPEG_ASSET = 'ffmpeg-master-latest-win64-lgpl-shared.zip'
FFMPEG_BASE = 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/'
FFMPEG_URL = FFMPEG_BASE + FFMPEG_ASSET
CHECKSUMS_URL = FFMPEG_BASE + 'checksums.sha256'

_INSTALL_ATTEMPTED = False
_INSTALL_ERROR = ''


def _user_tools_dir():
    if bpy is not None:
        try:
            p = bpy.utils.user_resource(
                'CONFIG', path='wot_sound_io/ffmpeg_btbn_latest', create=True
            )
            if p:
                return os.path.abspath(p)
        except Exception:
            pass
    p = os.path.join(tempfile.gettempdir(), 'wot_sound_io', 'ffmpeg_btbn_latest')
    os.makedirs(p, exist_ok=True)
    return os.path.abspath(p)


def _addon_bundled_candidates():
    base = Path(__file__).resolve().parent
    for rel in (
        ('tools', 'ffmpeg.exe'),
        ('tools', 'ffmpeg', 'ffmpeg.exe'),
        ('tools', 'ffmpeg'),
    ):
        yield str(base.joinpath(*rel))


def _cached_candidates():
    root = _user_tools_dir()
    if not os.path.isdir(root):
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            if fn.lower() in ('ffmpeg.exe', 'ffmpeg'):
                yield os.path.join(dirpath, fn)


def locate_ffmpeg():
    env = os.environ.get('WOT_FFMPEG', '').strip()
    if env and os.path.isfile(env):
        return os.path.abspath(env)
    for p in _addon_bundled_candidates():
        if os.path.isfile(p):
            return os.path.abspath(p)
    for p in _cached_candidates() or ():
        if os.path.isfile(p):
            return os.path.abspath(p)
    for name in ('ffmpeg.exe', 'ffmpeg'):
        p = shutil.which(name)
        if p:
            return os.path.abspath(p)
    return ''


def _safe_extract(zf, destination):
    base = os.path.abspath(destination)
    for member in zf.infolist():
        target = os.path.abspath(os.path.join(base, member.filename))
        if target != base and not target.startswith(base + os.sep):
            raise RuntimeError('Unsafe path in FFmpeg archive: %s' % member.filename)
    zf.extractall(base)


def _download(url, out_path):
    req = urllib.request.Request(url, headers={'User-Agent': 'WoT-Blender-Sound-IO/1.15'})
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=180, context=ctx) as src, open(out_path, 'wb') as dst:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            dst.write(chunk)


def _expected_digest(checksum_text):
    for raw in checksum_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.replace('*', ' ').split()
        if len(parts) >= 2 and parts[-1].strip() == FFMPEG_ASSET:
            digest = parts[0].strip().lower()
            if len(digest) == 64:
                return digest
    return ''


def install_ffmpeg(force=False):
    """Install a private portable FFmpeg fallback and return ffmpeg executable."""
    global _INSTALL_ATTEMPTED, _INSTALL_ERROR

    current = locate_ffmpeg()
    if current and not force:
        return current
    if os.name != 'nt':
        raise RuntimeError(
            'Automatic FFmpeg fallback setup is implemented for Windows. '
            'Blender aud is still used first; otherwise put ffmpeg on PATH.'
        )
    if _INSTALL_ATTEMPTED and _INSTALL_ERROR and not force:
        raise RuntimeError(_INSTALL_ERROR)

    _INSTALL_ATTEMPTED = True
    _INSTALL_ERROR = ''
    root = _user_tools_dir()
    os.makedirs(root, exist_ok=True)
    tmp_zip = os.path.join(root, FFMPEG_ASSET + '.download')
    tmp_sum = os.path.join(root, 'checksums.sha256.download')

    try:
        print('[WoT Sound IO] downloading universal audio fallback: %s' % FFMPEG_URL)
        _download(CHECKSUMS_URL, tmp_sum)
        _download(FFMPEG_URL, tmp_zip)

        checks = Path(tmp_sum).read_text(encoding='utf-8', errors='replace')
        expected = _expected_digest(checks)
        if not expected:
            raise RuntimeError('FFmpeg checksum entry was not found for ' + FFMPEG_ASSET)
        actual = hashlib.sha256(Path(tmp_zip).read_bytes()).hexdigest().lower()
        if actual != expected:
            raise RuntimeError(
                'FFmpeg download SHA256 mismatch: expected %s, got %s' % (expected, actual)
            )

        for name in os.listdir(root):
            p = os.path.join(root, name)
            if os.path.abspath(p) in {os.path.abspath(tmp_zip), os.path.abspath(tmp_sum)}:
                continue
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
            except OSError:
                pass

        with zipfile.ZipFile(tmp_zip, 'r') as zf:
            _safe_extract(zf, root)
        for p in (tmp_zip, tmp_sum):
            try:
                os.remove(p)
            except OSError:
                pass

        exe = locate_ffmpeg()
        if not exe:
            raise RuntimeError('FFmpeg archive extracted but ffmpeg.exe was not found')
        print('[WoT Sound IO] universal audio fallback ready: %s' % exe)
        return exe
    except Exception as exc:
        _INSTALL_ERROR = 'Automatic universal audio converter setup failed: %s' % exc
        print('[WoT Sound IO] ' + _INSTALL_ERROR)
        for p in (tmp_zip, tmp_sum):
            try:
                os.remove(p)
            except OSError:
                pass
        raise RuntimeError(_INSTALL_ERROR)


def converter_status():
    p = locate_ffmpeg()
    if p:
        return {'ready': True, 'path': p, 'error': ''}
    return {'ready': False, 'path': '', 'error': _INSTALL_ERROR}
