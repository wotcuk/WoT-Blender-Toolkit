"""V28: persist reflected values or authoring inputs in Blender Text datablocks.
No source path or original DATA/ITEM blob is required by these APIs.
The reflected model is a snapshot; it is NOT a live mapping of the old editor.
"""
import json
import hashlib
import uuid
import zlib
import base64
import os
import tempfile
from pathlib import Path
from . import WoT_Havok_Serializer_V1 as ser

NATIVE_KEY = 'hk_v28_reflection_text'
ASSET_KEY = 'hk_v28_authoring_text'
HEADER = 'WOT_HAVOK_V28'


def pack_payload(kind, value):
    raw = json.dumps(value, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return '\n'.join((HEADER, kind, hashlib.sha256(raw).hexdigest(), base64.b64encode(zlib.compress(raw, 3)).decode('ascii')))


def unpack_payload(text, kind):
    lines = text.split('\n', 3)
    if len(lines) != 4 or lines[:2] != [HEADER, kind]:
        raise ValueError('Wrong V28 payload type or version')
    raw = zlib.decompress(base64.b64decode(lines[3], validate=True))
    if hashlib.sha256(raw).hexdigest() != lines[2]:
        raise ValueError('V28 payload checksum mismatch')
    return json.loads(raw)


def decode_values(raw):
    # Canonical source only. A noncanonical file could contain unowned nonzero
    # bytes: do not silently drop these just to claim a lossless snapshot.
    model = ser.decode(raw)
    if ser.audit(model)[2] or ser.encode(model) != raw:
        raise ValueError('Native reflection not lossless; original import remains available')
    return model


def pack_reflection(model):
    return pack_payload('reflection', model)


def unpack_reflection(text):
    m = unpack_payload(text, 'reflection')
    m['records'] = {int(k): v for k,v in m['records'].items()}
    m['layouts'] = {int(k): v for k,v in m['layouts'].items()}
    # Do not accept contradictory record/order/layout sets from malformed texts.
    if set(m['records']) != set(m['order']) or len(m['order']) != len(m['records']):
        raise ValueError('Invalid reflected order')
    for tid, fields in m['layouts'].items():
        if fields != [list(x) for x in ser.layout(m['types'], tid)]:
            raise ValueError('Reflected layout differs from TYPE schema')
    for r in m['records'].values():
        if len(m['layouts'][r['type']]) != len(r['columns']):
            raise ValueError('Invalid reflected field count')
        for f, c in zip(m['layouts'][r['type']], r['columns']):
            if f[2] == 'unreflected':
                if c is not None: raise ValueError('Nonzero padding')
            elif not isinstance(c,list) or len(c) != r['count']:
                raise ValueError('Invalid reflected column')
    return m


def _texts(texts):
    if texts is not None: return texts
    import bpy
    return bpy.data.texts


def store(root, key, text, *, texts=None):
    # Unique datablock per root/capture; no shared source-hash mutable record.
    texts = _texts(texts)
    previous = root.get(key)
    t = texts.new('WOT_HK_V28_' + uuid.uuid4().hex)
    try:
        t.from_string(text)
        t.use_fake_user = True
        # Actual datablock pointer survives renames and is saved with .blend.
        root[key] = t
    except Exception:
        texts.remove(t)
        raise
    # Do not remove any datablock still referenced by another root or scene.
    # Real Blender counts fake user as a user; after replacement the old one
    # may have only that user left. Mock backends need not expose users.
    if (previous is not None and hasattr(previous, 'as_string')
            and previous.name.startswith('WOT_HK_V28_')
            and getattr(previous, 'use_fake_user', False)
            and getattr(previous, 'users', None) == 1):
        try: texts.remove(previous)
        except Exception: pass
    return t


def read(root, key):
    t = root.get(key)
    if t is None or not hasattr(t,'as_string'):
        raise ValueError('Missing V28 Text datablock: '+key)
    return t.as_string()


def capture_native(root, raw, *, texts=None):
    payload = pack_reflection(decode_values(raw))
    t = store(root, NATIVE_KEY, payload, texts=texts)
    return t


def load_native(root):
    return unpack_reflection(read(root, NATIVE_KEY))


def record_fields(model, item, element=0):
    """Reflected field lookup, with exact float-bit values and explicit refs.
    Read-only view for future UI bindings; no arbitrary byte-offset edits.
    """
    r = model['records'][item]
    if not 0 <= element < r['count']: raise IndexError(element)
    return {p: {'kind': k, 'value': c[element], 'width': w, 'type': model['types'][sub]['name']}
            for (_,w,k,p,sub),c in zip(model['layouts'][r['type']],r['columns']) if k != 'unreflected'}


def snapshot_bytes(root):
    """Serialize the stored reflection ONLY. Does NOT apply Blender scene edits.
    Deliberately not used by the standard Export operator.
    """
    m = load_native(root)
    if ser.audit(m)[2]: raise ValueError('Dangling native references')
    raw = ser.encode(m)
    if ser.encode(ser.decode(raw)) != raw: raise ValueError('Native serialization regression')
    return raw


def write_atomic(path, raw):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix='.'+path.name+'.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f: f.write(raw)
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    return str(path)
