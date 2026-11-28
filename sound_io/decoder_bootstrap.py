# -*- coding: utf-8 -*-
"""Self-contained vgmstream decoder bootstrap for Blender/WoT Sound IO.

The addon does not require a system-wide vgmstream installation. On Windows,
when a Wwise WEM codec is not directly readable as PCM/ADPCM WAVE, the first
preview can download the official vgmstream Win64 release into Blender's user
configuration directory and use it from there.

Nothing is written into the World of Tanks installation.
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

VGMSTREAM_RELEASE_TAG = 'r2117'
VGMSTREAM_URL = (
    'https://github.com/vgmstream/vgmstream/releases/download/'
    + VGMSTREAM_RELEASE_TAG + '/vgmstream-win64.zip'
)
VGMSTREAM_ZIP_SHA256 = '6c4a8a3813864fefed081bbd337dbc0ad93bf88e0b92f5db98d7ab258b22dc6c'

_INSTALL_ATTEMPTED = False
_INSTALL_ERROR = ''


def _user_tools_dir():
    if bpy is not None:
        try:
            p = bpy.utils.user_resource(
                'CONFIG', path='wot_sound_io/vgmstream_' + VGMSTREAM_RELEASE_TAG,
                create=True
            )
            if p:
                return os.path.abspath(p)
        except Exception:
            pass
    p = os.path.join(tempfile.gettempdir(), 'wot_sound_io', 'vgmstream_' + VGMSTREAM_RELEASE_TAG)
    os.makedirs(p, exist_ok=True)
    return os.path.abspath(p)


def _addon_bundled_candidates():
    base = Path(__file__).resolve().parent
    for rel in (
        ('tools', 'vgmstream-cli.exe'),
        ('tools', 'vgmstream', 'vgmstream-cli.exe'),
        ('tools', 'vgmstream-cli'),
        ('tools', 'vgmstream', 'vgmstream-cli'),
    ):
        yield str(base.joinpath(*rel))


def _cached_candidates():
    root = _user_tools_dir()
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            if fn.lower() in ('vgmstream-cli.exe', 'vgmstream-cli'):
                yield os.path.join(dirpath, fn)


def locate_decoder():
    env = os.environ.get('WOT_VGMSTREAM_CLI', '').strip()
    if env and os.path.isfile(env):
        return os.path.abspath(env)

    for p in _addon_bundled_candidates():
        if os.path.isfile(p):
            return os.path.abspath(p)

    for p in _cached_candidates():
        if os.path.isfile(p):
            return os.path.abspath(p)

    for name in ('vgmstream-cli.exe', 'vgmstream-cli'):
        p = shutil.which(name)
        if p:
            return os.path.abspath(p)
    return ''


def _safe_extract(zf, destination):
    base = os.path.abspath(destination)
    for member in zf.infolist():
        target = os.path.abspath(os.path.join(base, member.filename))
        if target != base and not target.startswith(base + os.sep):
            raise RuntimeError('Unsafe path in vgmstream archive: %s' % member.filename)
    zf.extractall(base)


def _download(url, out_path):
    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'WoT-Blender-Sound-IO/1.12'}
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=90, context=ctx) as src, open(out_path, 'wb') as dst:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            dst.write(chunk)


def install_decoder(force=False):
    """Install official Win64 vgmstream into Blender's user config dir.

    Returns absolute path to vgmstream-cli.exe. Raises RuntimeError on failure.
    """
    global _INSTALL_ATTEMPTED, _INSTALL_ERROR

    current = locate_decoder()
    if current and not force:
        return current

    if os.name != 'nt':
        raise RuntimeError(
            'Automatic decoder bootstrap is implemented for Windows. '
            'Install vgmstream-cli on PATH for this platform.'
        )

    if _INSTALL_ATTEMPTED and _INSTALL_ERROR and not force:
        raise RuntimeError(_INSTALL_ERROR)

    _INSTALL_ATTEMPTED = True
    _INSTALL_ERROR = ''
    root = _user_tools_dir()
    os.makedirs(root, exist_ok=True)
    tmp_zip = os.path.join(root, 'vgmstream-win64.download')

    try:
        print('[WoT Sound IO] downloading WEM decoder: %s' % VGMSTREAM_URL)
        _download(VGMSTREAM_URL, tmp_zip)

        digest = hashlib.sha256(Path(tmp_zip).read_bytes()).hexdigest().lower()
        if digest != VGMSTREAM_ZIP_SHA256:
            raise RuntimeError(
                'vgmstream download SHA256 mismatch: expected %s, got %s' %
                (VGMSTREAM_ZIP_SHA256, digest)
            )

        # Clear previous extracted payload but keep the download file until the
        # new archive has been verified.
        for name in os.listdir(root):
            p = os.path.join(root, name)
            if os.path.abspath(p) == os.path.abspath(tmp_zip):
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

        try:
            os.remove(tmp_zip)
        except OSError:
            pass

        exe = locate_decoder()
        if not exe:
            raise RuntimeError('vgmstream archive extracted but vgmstream-cli.exe was not found')

        print('[WoT Sound IO] WEM decoder ready: %s' % exe)
        return exe
    except Exception as exc:
        _INSTALL_ERROR = 'Automatic WEM decoder setup failed: %s' % exc
        print('[WoT Sound IO] ' + _INSTALL_ERROR)
        try:
            os.remove(tmp_zip)
        except OSError:
            pass
        raise RuntimeError(_INSTALL_ERROR)


def decoder_status():
    p = locate_decoder()
    if p:
        return {'ready': True, 'path': p, 'error': ''}
    return {'ready': False, 'path': '', 'error': _INSTALL_ERROR}
