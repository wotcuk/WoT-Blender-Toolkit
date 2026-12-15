# -*- coding: utf-8 -*-
"""Editable Wwise v150 HIRC graph model and direct serializers for WoT.

HIRC type 1 (legacy standalone State object) is intentionally not authorable:
WoT's current v150 banks use inline StateChunk data in node/effect objects.
Types 2..22 are exposed by the editor. New custom Events are synthesized from
this model and NEVER clone a game-bank HIRC donor.

For the five music/dialogue families whose v150 layouts are structurally large
(10..13, 15), the zero/default records below are *schema factories generated
from named fields by the project's HIRC 1..22 conformance suite*. They are not
copied from a WoT bank. Known references are patched from graph controls; an
imported object's own payload can also be preserved and scalar-patched.
"""
from __future__ import annotations

import copy
import struct

from .wwise_offline_core import HircObject, fnv1_32

GRAPH_VERSION = 1

# HIRC containers which may own CAkSound objects directly. Music hierarchy
# types use their own track/source layouts and are intentionally excluded from
# the waveform AUDIO editor until that dedicated authoring path exists.
DIRECT_AUDIO_CONTAINER_TYPES = frozenset((5, 6, 7, 9))

HIRC_TYPE_INFO = {
    1: ('State', 'Legacy State object'),
    2: ('Sound', 'Audio source / CAkSound'),
    3: ('Action', 'Play, stop, state, switch, RTPC and FX action'),
    4: ('Event', 'Event root and action list'),
    5: ('Random / Sequence', 'Random or sequential child playback'),
    6: ('Switch Container', 'Switch/State based child selection'),
    7: ('Actor Mixer', 'Hierarchical mixer/container'),
    8: ('Audio Bus', 'Output bus, ducking, FX and routing'),
    9: ('Blend / Layer', 'RTPC layer/blend container'),
    10: ('Music Segment', 'Music segment/timeline'),
    11: ('Music Track', 'Music track and media clip'),
    12: ('Music Switch', 'Music switch container'),
    13: ('Music Playlist', 'Music random/sequence playlist'),
    14: ('Attenuation', 'Distance/cone attenuation curves'),
    15: ('Dialogue Event', 'Dialogue decision tree'),
    16: ('FX ShareSet', 'Shared effect plugin instance'),
    17: ('FX Custom', 'Custom effect plugin instance'),
    18: ('Auxiliary Bus', 'Aux/reverb bus'),
    19: ('LFO', 'LFO modulator'),
    20: ('Envelope', 'Envelope modulator'),
    21: ('Audio Device', 'Audio device plugin'),
    22: ('Time Modulator', 'Time/delay modulator'),
}

# Named-field conformance factories, not game-bank donors.
_SCHEMA_FACTORY_HEX = {
    10: '0000000000000000000000000000000000000000000000010000000000000000010000003d0c8bfc0000000000407f4000000000000000000000f042040401000000000000000000406f400200000012df980200000000000000000048d6bb5b0000000000406f4000',
    11: '00010000000100010000025c834cc4bb0000000100000000000000025c834c000000000000000000000000000000000000000000000000000000000000000000406f400100000000000000000000000000000000000000000000000000000000000100000000000000000000000000',
    12: '0000000000000000000000000000000000000000000000010000000000000000010000003d15850c0000000000407f4000000000000000000000f042040401000000000100000001000000ffffffff01000000ffffffff00000000040000000000000007000000000000000100000000040000000000000000000000000000000000000001000001000000000c00000000000000003d15850c32006400',
    13: '0000000000000000000000000000000000000000000000010000000000000000010000000b33f15c0000000000407f4000000000000000000000f042040401000000000100000001000000ffffffff01000000ffffffff0000000004000000000000000700000000000000010000000004000000000000000000000000000000000000000100000200000000000000c06fca03010000000000000001000000000050c30000010001000b33f15cb859ae8e00000000ffffffff01000000000050c3000000000000',
    15: '64000000000c000000000000000059c33817640064000000',
}

AKPROP_NAME_TO_ID = {
    'Volume': 0x00, 'Pitch': 0x01, 'LPF': 0x02, 'HPF': 0x03,
    'BusVolume': 0x04, 'MakeUpGain': 0x05, 'Priority': 0x06,
    'InitialDelay': 0x22, 'Probability': 0x3B, 'PlaybackSpeed': 0x21,
    'AttenuationID': 0x55,
}

ACTION_KIND_TO_CODE = {
    'STOP': 0x0100, 'PAUSE': 0x0200, 'RESUME': 0x0300, 'PLAY': 0x0400,
    'MUTE': 0x0600, 'UNMUTE': 0x0700, 'SET_PITCH': 0x0800,
    'RESET_PITCH': 0x0900, 'SET_VOLUME': 0x0A00, 'RESET_VOLUME': 0x0B00,
    'SET_BUS_VOLUME': 0x0C00, 'RESET_BUS_VOLUME': 0x0D00,
    'SET_LPF': 0x0E00, 'RESET_LPF': 0x0F00, 'SET_STATE': 0x1200,
    'SET_RTPC': 0x1300, 'RESET_RTPC': 0x1400, 'SET_SWITCH': 0x1900,
    'BREAK': 0x1A00, 'TRIGGER': 0x1B00, 'SEEK': 0x1E00,
    'RELEASE': 0x1F00, 'SET_HPF': 0x2000, 'PLAY_EVENT': 0x2100,
    'RESET_PLAYLIST': 0x2200, 'SET_FX': 0x3100, 'RESET_FX': 0x3200,
    'BYPASS_FX': 0x3300,
}


# Target types are shared by the inspector and binary export validation.
# Game-sync actions address IDs in their own fields, not HIRC objects.
PLAYBACK_TARGET_TYPES = frozenset((2,5,6,7,9,10,11,12,13))
BUS_TARGET_TYPES = frozenset((8,18))
PLAY_ACTION_TARGET_TYPES = frozenset((2,5,6,9,10,12,13))
ACTION_HIRC_TARGETS = {
    'PLAY': PLAY_ACTION_TARGET_TYPES,
    'PLAY_EVENT': frozenset((4,)),
    **{k: PLAYBACK_TARGET_TYPES | BUS_TARGET_TYPES for k in (
        'STOP','PAUSE','RESUME','MUTE','UNMUTE','SET_VOLUME','RESET_VOLUME',
        'SET_LPF','RESET_LPF','SET_HPF','SET_FX','RESET_FX','BYPASS_FX')},
    **{k: PLAYBACK_TARGET_TYPES for k in ('SET_PITCH','RESET_PITCH')},
    'SET_BUS_VOLUME': BUS_TARGET_TYPES, 'RESET_BUS_VOLUME': BUS_TARGET_TYPES,
}
ACTION_GAME_SYNC_KINDS = frozenset(('SET_STATE','SET_SWITCH','SET_RTPC','RESET_RTPC'))

def action_target_types(kind):
    """None means unknown/opaque; empty means no HIRC target."""
    kind=str(kind or 'PLAY').upper()
    if kind in ACTION_GAME_SYNC_KINDS: return frozenset()
    return ACTION_HIRC_TARGETS.get(kind)

def action_owns_playback(obj):
    p=(obj or {}).get('params') or {}
    return str(p.get('kind','PLAY')).upper()=='PLAY' and not p.get('bank_target_ref')

def hirc_reference_edges(obj):
    """Known authored HIRC relationships, never infer IDs from raw bytes."""
    oid=int(obj.get('object_id',0) or 0)&0xffffffff
    tid=int(obj.get('type_id',0)); p=obj.get('params') or {}; n=p.get('node') or {}
    result=[]
    def add(a,b,label):
        a=int(a or 0)&0xffffffff; b=int(b or 0)&0xffffffff
        if a and b and a!=b and (a,b,label) not in result: result.append((a,b,label))
    if tid==4:
        for aid in p.get('actions') or []: add(oid,aid,'Triggers')
    elif tid==3:
        kind=str(p.get('kind','PLAY')).upper()
        if action_target_types(kind): add(oid,p.get('target_id'),kind.replace('_',' ').title())
        if kind=='SET_FX': add(oid,p.get('fx_id'),'Effect')
    else:
        for child in p.get('children') or []: add(oid,child,'Contains')
        add(n.get('parent_id',p.get('parent_id')),oid,'Contains')
        add(oid,p.get('override_bus_id') if tid in BUS_TARGET_TYPES else n.get('output_bus_id'),'Output Bus')
        add(oid,n.get('attenuation_id'),'Attenuation')
        for b in n.get('aux_bus_ids') or []: add(oid,b,'Aux Bus')
        add(oid,n.get('reflection_bus_id'),'Reflection Bus')
        for slot in list((n.get('fx') or {}).get('slots') or [])+list(p.get('fx_slots') or [])+list(p.get('effect_slots') or []):
            add(oid,slot.get('fx_id'),'Effect')
        for slot in p.get('ducks') or []: add(oid,slot.get('bus_id'),'Duck Bus')
    return result


def _u8(v): return struct.pack('<B', int(v) & 0xFF)
def _s8(v): return struct.pack('<b', int(v))
def _u16(v): return struct.pack('<H', int(v) & 0xFFFF)
def _s16(v): return struct.pack('<h', int(v))
def _u32(v): return struct.pack('<I', int(v) & 0xFFFFFFFF)
def _s32(v): return struct.pack('<i', int(v))
def _f32(v): return struct.pack('<f', float(v))
def _f64(v): return struct.pack('<d', float(v))


def _var(v):
    """Wwise bank varint matching wwise_v150_semantics.R.var()."""
    v = max(0, int(v))
    groups = [v & 0x7F]
    v >>= 7
    while v:
        groups.append(v & 0x7F); v >>= 7
    groups.reverse()
    return bytes(((g | 0x80) if i < len(groups)-1 else g) for i, g in enumerate(groups))


def _prop_value(pid, value):
    if int(pid) in (0x53,0x55):
        return _u32(value)
    return _f32(value)


def _prop_bundle(items, ranged=False, modulator=False):
    items = list(items or [])
    out = bytearray(_u8(len(items)))
    for it in items:
        out += _u8(it.get('id', 0))
    for it in items:
        pid = int(it.get('id', 0))
        encode = _u32 if modulator and pid in (0,5) else lambda v: _prop_value(pid,v)
        if ranged:
            out += encode(it.get('min', 0.0))
            out += encode(it.get('max', 0.0))
        else:
            out += encode(it.get('value', 0.0))
    return bytes(out)


def _fx_block(spec):
    spec = dict(spec or {})
    slots = list(spec.get('slots') or [])
    out = bytearray((_u8(1 if spec.get('override_parent') else 0) + _u8(len(slots))))
    if slots:
        out += _u8(1 if spec.get('bypass_all') else 0)
        for i, s in enumerate(slots):
            out += _u8(s.get('index', i)) + _u32(s.get('fx_id', 0)) + _u8(s.get('flags', 0))
    return bytes(out)


def _metadata_block(spec):
    spec = dict(spec or {})
    slots = list(spec.get('slots') or [])
    out = bytearray(_u8(1 if spec.get('override_parent') else 0) + _u8(len(slots)))
    for i, s in enumerate(slots):
        out += _u8(s.get('index', i)) + _u32(s.get('fx_id', 0)) + _u8(1 if s.get('shared') else 0)
    return bytes(out)


def _state_chunk(spec):
    spec = dict(spec or {})
    props = list(spec.get('properties') or [])
    out = bytearray(_var(len(props)))
    for p in props:
        out += _var(p.get('property_id', 0)) + _u8(p.get('accum_type', 0)) + _u8(1 if p.get('in_db') else 0)
    groups = list(spec.get('groups') or [])
    out += _var(len(groups))
    for g in groups:
        out += _u32(g.get('group_id', 0)) + _u8(g.get('sync_type', 0))
        states = list(g.get('states') or [])
        out += _var(len(states))
        for st in states:
            out += _u32(st.get('state_id', 0))
            values = list(st.get('properties') or [])
            out += _u16(len(values))
            for p in values: out += _u16(p.get('id', 0))
            for p in values: out += _f32(p.get('value', 0.0))
    return bytes(out)


def _rtpc(spec):
    curves = list((spec or {}).get('curves') or [])
    out = bytearray(_u16(len(curves)))
    for c in curves:
        out += _u32(c.get('rtpc_id', 0)) + _u8(c.get('rtpc_type', 0)) + _u8(c.get('accum', 0))
        out += _var(c.get('param_id', 0)) + _u32(c.get('curve_id', 0)) + _u8(c.get('scaling', 0))
        pts = list(c.get('points') or [])
        out += _u16(len(pts))
        for p in pts:
            out += _f32(p.get('from', 0.0)) + _f32(p.get('to', 0.0)) + _u32(p.get('interp', 4))
    return bytes(out)


def default_node(parent_id=0):
    return {
        'parent_id': int(parent_id) & 0xFFFFFFFF,
        'output_bus_id': 0,
        'volume_db': 0.0,
        'pitch_cents': 0.0,
        'lpf': 0.0,
        'hpf': 0.0,
        'priority': 0.0,
        'attenuation_id': 0,
        'positioning_3d': False,
        'spatialization_mode': 0,
        'aux_bus_ids': [],
        'reflection_bus_id': 0,
        'max_instances': 0,
        'virtual_queue': 1,
        'below_threshold': 0,
        'kill_newest': False,
        'use_virtual': False,
        'ignore_parent_max': False,
        'override_virtual': False,
        'normalize_loudness': False,
        'enable_envelope': False,
        'state': {'properties': [], 'groups': []},
        'rtpc': {'curves': []},
        'fx': {'slots': []},
        'metadata': {'slots': []},
        'extra_properties': [],
        'ranged_properties': [],
    }


def _node_props(node):
    props = []
    mapping = (
        ('volume_db', 0x00, 0.0), ('pitch_cents', 0x01, 0.0),
        ('lpf', 0x02, 0.0), ('hpf', 0x03, 0.0), ('priority', 0x06, 0.0),
    )
    for key, pid, default in mapping:
        val = float(node.get(key, default) or 0.0)
        if abs(val - default) > 1e-9:
            props.append({'id': pid, 'value': val})
    att = int(node.get('attenuation_id', 0) or 0)
    if att:
        props.append({'id': 0x55, 'value': att})
    existing = {int(x['id']) for x in props}
    for p in node.get('extra_properties') or []:
        pid = int(p.get('id', 0))
        if pid not in existing:
            props.append(dict(p)); existing.add(pid)
    return props


def _positioning(node):
    if not node.get('positioning_3d'):
        return b'\0'
    # override + listener relative, panner=0, position type=0
    bits = 0x03
    b3 = (int(node.get('spatialization_mode', 0)) & 3)
    if int(node.get('attenuation_id', 0) or 0): b3 |= (1 << 3)
    if node.get('hold_emitter'): b3 |= (1 << 4)
    if node.get('hold_listener'): b3 |= (1 << 5)
    if node.get('diffraction'): b3 |= (1 << 6)
    return _u8(bits) + _u8(b3)


def _aux(node):
    ids = [int(x) & 0xFFFFFFFF for x in (node.get('aux_bus_ids') or []) if int(x or 0)]
    ids = (ids + [0,0,0,0])[:4]
    has = any(ids)
    bits = 0
    if has: bits |= (1 << 2) | (1 << 3)
    refl = int(node.get('reflection_bus_id', 0) or 0)
    if refl: bits |= (1 << 4)
    out = bytearray(_u8(bits))
    if has:
        for x in ids: out += _u32(x)
    out += _u32(refl)
    return bytes(out)


def _advanced(node):
    b1 = (1 if node.get('kill_newest') else 0) | (2 if node.get('use_virtual') else 0) | (8 if node.get('ignore_parent_max') else 0) | (16 if node.get('override_virtual') else 0)
    b2 = (4 if node.get('normalize_loudness') else 0) | (8 if node.get('enable_envelope') else 0)
    return _u8(b1) + _u8(node.get('virtual_queue', 1)) + _u16(node.get('max_instances', 0)) + _u8(node.get('below_threshold', 0)) + _u8(b2)


def serialize_node_base(node):
    node = dict(default_node(), **dict(node or {}))
    return b''.join((
        _fx_block(node.get('fx')), _metadata_block(node.get('metadata')),
        _u32(node.get('output_bus_id', 0)), _u32(node.get('parent_id', 0)),
        _u8(node.get('priority_midi_flags', 0)),
        _prop_bundle(_node_props(node), False),
        _prop_bundle(node.get('ranged_properties') or [], True),
        _positioning(node), _aux(node), _advanced(node),
        _state_chunk(node.get('state')), _rtpc(node.get('rtpc')),
    ))


def _children(ids):
    ids = [int(x) & 0xFFFFFFFF for x in (ids or [])]
    return _u32(len(ids)) + b''.join(_u32(x) for x in ids)


def _serialize_action(p, bank_id):
    kind_name = str(p.get('kind', 'PLAY')).upper()
    kind = ACTION_KIND_TO_CODE.get(kind_name, int(p.get('kind_code', 0x0400) or 0x0400))
    scope = int(p.get('scope', 3)) & 0xFF
    out = bytearray(_u16(kind | scope) + _u32(p.get('rtpc_id',p.get('target_id',0)) if kind in (0x1300,0x1400) else p.get('target_id',0)) + _u8(1 if p.get('is_bus_target') else 0))
    out += _prop_bundle(p.get('properties') or [], False) + _prop_bundle(p.get('ranged_properties') or [], True)
    fade = int(p.get('fade_curve_bits', 4))
    if kind == 0x0400:
        out += _u8(fade) + _u32(p.get('bank_id', bank_id)) + _u32(p.get('bank_type', 0))
    elif kind in (0x0100,0x0200,0x0300):
        out += _u8(fade) + _u8(p.get('specific_flags', 0)) + _var(0)
    elif kind in (0x0600,0x0700):
        out += _u8(fade) + _var(0)
    elif kind in (0x0800,0x0900,0x0A00,0x0B00,0x0C00,0x0D00,0x0E00,0x0F00,0x2000):
        out += _u8(fade) + _u8(p.get('value_meaning', 0)) + _f32(p.get('value_base', 0.0)) + _f32(p.get('value_min', 0.0)) + _f32(p.get('value_max', 0.0)) + _var(0)
    elif kind == 0x1200:
        out += _u32(p.get('state_group_id', 0)) + _u32(p.get('state_id', 0))
    elif kind == 0x1900:
        out += _u32(p.get('switch_group_id', 0)) + _u32(p.get('switch_id', 0))
    elif kind in (0x1300,0x1400):
        out += _u8(fade)+_u8(p.get('bypass_transition',0))+_u8(p.get('value_meaning',0))+_f32(p.get('rtpc_value',p.get('value_base',0.0)))+_f32(p.get('value_min',0.0))+_f32(p.get('value_max',0.0))+_var(0)
    elif kind in (0x3100,0x3200):
        out += _u8(1 if p.get('is_audio_device') else 0) + _u8(p.get('slot', 0)) + _u32(p.get('fx_id', 0)) + _u8(1 if p.get('shared') else 0) + _var(0)
    elif kind == 0x3300:
        out += _u8(1 if p.get('bypass') else 0) + _u8(p.get('fx_slot', 0)) + _var(0)
    return bytes(out)


def _serialize_bus(p):
    override = int(p.get('override_bus_id', 0) or 0)
    out = bytearray(_u32(override))
    if not override: out += _u32(p.get('device_shareset_id', 0))
    out += _prop_bundle(p.get('properties') or [], False)
    # Bus positioning and aux use node-compatible controls.
    n = dict(default_node(), **dict(p.get('node') or {}))
    out += _positioning(n) + _aux(n)
    out += _u8(p.get('flags', 0)) + _u16(p.get('max_instances', 0)) + _u32(p.get('channel_config', 0x3102))
    out += _u8(p.get('hdr_flags', 0)) + _s32(p.get('recovery_time', 0)) + _f32(p.get('max_duck_volume', 0.0))
    ducks = list(p.get('ducks') or [])
    out += _u32(len(ducks))
    for d in ducks:
        out += _u32(d.get('bus_id', 0)) + _f32(d.get('volume', 0.0)) + _s32(d.get('fade_out_ms', 0)) + _s32(d.get('fade_in_ms', 0)) + _u8(d.get('curve', 0)) + _u8(d.get('target_prop', 0))
    # owned fx / metadata
    fx = list(p.get('fx_slots') or []); out += _u8(len(fx))
    if fx:
        out += _u8(1 if p.get('bypass_all_fx') else 0)
        for i,s in enumerate(fx): out += _u8(s.get('index',i)) + _u32(s.get('fx_id',0)) + _u8(s.get('flags',0))
    md = list(p.get('metadata_slots') or []); out += _u8(len(md))
    for i,s in enumerate(md): out += _u8(s.get('index',i)) + _u32(s.get('fx_id',0)) + _u8(1 if s.get('shared') else 0)
    out += _rtpc(p.get('rtpc')) + _state_chunk(p.get('state'))
    return bytes(out)


def _serialize_fx(p, audio_device=False):
    out = bytearray(_u32(p.get('plugin_id', 0x008B0003 if not audio_device else 0x00B50007)))
    raw = bytes.fromhex(str(p.get('plugin_param_hex','') or ''))
    out += _u32(len(raw)) + raw
    media = list(p.get('media') or [])
    out += _u8(len(media))
    for i,m in enumerate(media): out += _u8(m.get('index',i)) + _u32(m.get('source_id',0))
    out += _rtpc(p.get('rtpc')) + _state_chunk(p.get('state'))
    vals = list(p.get('property_values') or [])
    out += _u16(len(vals))
    for v in vals: out += _var(v.get('property_id',0)) + _u8(v.get('accum',0)) + _f32(v.get('value',0.0))
    if audio_device:
        fx = list(p.get('effect_slots') or []); out += _u8(len(fx))
        if fx:
            out += _u8(1 if p.get('bypass_all_fx') else 0)
            for i,s in enumerate(fx): out += _u8(s.get('index',i)) + _u32(s.get('fx_id',0)) + _u8(s.get('flags',0))
    return bytes(out)


def _serialize_modulator(p):
    return _prop_bundle(p.get('properties') or [], False, True) + _prop_bundle(p.get('ranged_properties') or [], True, True) + _rtpc(p.get('rtpc'))


def _patch_factory(type_id, p):
    raw = bytearray(bytes.fromhex(_SCHEMA_FACTORY_HEX[type_id]))
    def put32(off, value): raw[off:off+4] = _u32(value)
    if type_id == 10:
        put32(9, p.get('parent_id', 0)); children = list(p.get('children') or [])
        if children: put32(36, children[0])
    elif type_id == 11:
        mid = int(p.get('media_id', 0) or 0); parent = int(p.get('parent_id', 0) or 0)
        if mid: put32(10, mid); put32(27, mid)
        if parent: put32(83, parent)
    elif type_id == 12:
        children = list(p.get('children') or [])
        if children: put32(36, children[0]); put32(149, children[0])
    elif type_id == 13:
        put32(9, p.get('parent_id', 0)); children = list(p.get('children') or [])
        if children: put32(36, children[0]); put32(169, children[0])
    elif type_id == 15:
        # Factory is a valid empty/minimal decision tree. Exposed scalar controls
        # are intentionally conservative until a branch list is authored.
        if 'probability' in p: raw[0:4] = _u32(p.get('probability', 100))
    return bytes(raw)


def _legacy_serialize_object_spec(spec, bank_id=0):
    """Serialize one editor object. Imported scalar overrides patch own payload."""
    spec = dict(spec or {})
    tid = int(spec.get('type_id', 0))
    if tid < 1 or tid > 22:
        raise ValueError('Authorable WoT HIRC type must be 2..22, got %r' % tid)
    # Imported object preservation: field overrides patch this object's original
    # bytes. This is not a donor; it is the exact object the user imported.
    if spec.get('source_payload_hex') and not spec.get('rebuild_from_controls'):
        raw = bytearray(bytes.fromhex(str(spec.get('source_payload_hex'))))
        layout = {str(x.get('name')): x for x in (spec.get('field_layout') or [])}
        for name, value in (spec.get('field_overrides') or {}).items():
            f = layout.get(str(name))
            if not f: continue
            off = int(f.get('relative_offset', f.get('offset', 0))); typ = f.get('type')
            enc = {'u8':_u8,'s8':_s8,'u16':_u16,'s16':_s16,'u32':_u32,'s32':_s32,'f32':_f32,'f64':_f64}.get(typ)
            if enc is None: continue
            blob = enc(value); raw[off:off+len(blob)] = blob
        return bytes(raw)

    p = dict(spec.get('params') or {})
    if tid == 1:
        props=list(p.get('properties') or [])
        return _u16(len(props))+b''.join(_u16(x['id']) for x in props)+b''.join(_f32(x['value']) for x in props)
    if tid == 2:
        node = dict(default_node(), **dict(p.get('node') or {}))
        plugin=int(p.get('plugin_id',0x10001)); raw=bytes.fromhex(p.get('plugin_param_hex','') or ''); return _u32(plugin) + _u8(p.get('stream_type', 0)) + _u32(p.get('media_id', 0)) + _u32(p.get('media_size', 0)) + _u8(p.get('source_bits', 0)) + (_u32(len(raw))+raw if plugin&15==2 else b'') + serialize_node_base(node)
    if tid == 3: return _serialize_action(p, bank_id)
    if tid == 4:
        actions = list(p.get('actions') or [])
        return _var(len(actions)) + b''.join(_u32(x) for x in actions)
    if tid == 5:
        node = dict(default_node(), **dict(p.get('node') or {})); children = list(p.get('children') or [])
        flags = int(p.get('flags', 0))
        if p.get('using_weight', bool(p.get('playlist'))): flags |= 1
        if p.get('reset_each_play', True): flags |= 2
        if p.get('restart_backward'): flags |= 4
        if p.get('continuous'): flags |= 8
        if p.get('global_mode', True): flags |= 16
        pl = list(p.get('playlist') or [])
        return (serialize_node_base(node) + _u16(p.get('loop_count',1)) + _u16(p.get('loop_mod_min',0)) + _u16(p.get('loop_mod_max',0)) +
                _f32(p.get('transition_time',0.0)) + _f32(p.get('transition_mod_min',0.0)) + _f32(p.get('transition_mod_max',0.0)) +
                _u16(p.get('avoid_repeat',1)) + _u8(p.get('transition_mode',0)) + _u8(p.get('random_mode',0)) + _u8(p.get('mode',0)) + _u8(flags) +
                _children(children) + _u16(len(pl)) + b''.join(_u32(x.get('play_id',0))+_s32(x.get('weight',50000)) for x in pl))
    if tid == 6:
        node=dict(default_node(),**dict(p.get('node') or {})); packages=list(p.get('packages') or []); params=list(p.get('switch_params') or [])
        out=bytearray(serialize_node_base(node)+_u8(p.get('group_type',0))+_u32(p.get('group_id',0))+_u32(p.get('default_switch',0))+_u8(1 if p.get('continuous_validation') else 0)+_children(p.get('children') or []))
        out += _u32(len(packages))
        for pkg in packages:
            ids=list(pkg.get('node_ids') or []); out += _u32(pkg.get('switch_id',0))+_u32(len(ids))+b''.join(_u32(x) for x in ids)
        out += _u32(len(params))
        for q in params:
            f=(1 if q.get('first_only') else 0)|(2 if q.get('continue_playback') else 0)
            out += _u32(q.get('node_id',0))+_u8(f)+_u8(q.get('on_switch_mode',0)) + _s32(q.get('fade_out_ms',0))+_s32(q.get('fade_in_ms',0))
        return bytes(out)
    if tid == 7:
        return serialize_node_base(dict(default_node(),**dict(p.get('node') or {}))) + _children(p.get('children') or [])
    if tid in (8,18): return _serialize_bus(p)
    if tid == 9:
        out=bytearray(serialize_node_base(dict(default_node(),**dict(p.get('node') or {})))+_children(p.get('children') or []))
        layers=list(p.get('layers') or []); out += _u32(len(layers))
        for layer in layers:
            out += _u32(layer.get('layer_id',0)) + _rtpc(layer.get('rtpc')) + _u32(layer.get('crossfade_rtpc_id',0)) + _u8(layer.get('crossfade_rtpc_type',0))
            ass=list(layer.get('associations') or []); out += _u32(len(ass))
            for a in ass:
                pts=list(a.get('points') or []); out += _u32(a.get('child_id',0))+_u32(len(pts))
                for pt in pts: out += _f32(pt.get('from',0.0))+_f32(pt.get('to',0.0))+_u32(pt.get('interp',4))
        out += _u8(1 if p.get('continuous_validation') else 0); return bytes(out)
    if tid in (10,11,12,13,15): return _patch_factory(tid,p)
    if tid == 14:
        out=bytearray(_u8(1 if p.get('height_spread',True) else 0)+_u8(1 if p.get('cone_enabled') else 0))
        if p.get('cone_enabled'):
            c=p.get('cone') or {}; out += _f32(c.get('inside_angle',360.0))+_f32(c.get('outside_angle',360.0))+_f32(c.get('outside_volume',0.0))+_f32(c.get('lpf',c.get('lo_pass',0.0)))+_f32(c.get('hpf',c.get('hi_pass',0.0)))
        ctu=list(p.get('curve_to_use') or [0,0,0]+[-1]*16); ctu=(ctu+[-1]*19)[:19]
        for x in ctu: out += _s8(x)
        curves=list(p.get('curves') or []); out += _u8(len(curves))
        for c in curves:
            pts=list(c.get('points') or []); out += _u8(c.get('scaling',2))+_u16(len(pts))
            for pt in pts: out += _f32(pt.get('from',0.0))+_f32(pt.get('to',0.0))+_u32(pt.get('interp',4))
        out += _rtpc(p.get('rtpc')); return bytes(out)
    if tid in (16,17): return _serialize_fx(p, False)
    if tid in (19,20,22): return _serialize_modulator(p)
    if tid == 21: return _serialize_fx(p, True)
    raise ValueError('No serializer for HIRC type %d' % tid)


def serialize_object_spec(spec, bank_id=0):
    if spec.get('codec'):
        from .codec_model import serialize_spec
        return serialize_spec(spec, bank_id)
    return _legacy_serialize_object_spec(spec, bank_id)


def _stable_id(event_name, role):
    return fnv1_32('WOTTOOL:%s:%s' % (str(event_name), str(role)))


def default_object(type_id, event_name, role=None):
    type_id=int(type_id); role=str(role or ('type%d'%type_id)); oid=_stable_id(event_name,role)
    name=HIRC_TYPE_INFO[type_id][0]
    p={}
    if type_id in (2,5,6,7,9): p['node']=default_node()
    if type_id in (8,18): p={'node':default_node(),'channel_config':0x3102,'properties':[],'ducks':[],'fx_slots':[],'metadata_slots':[],'rtpc':{'curves':[]},'state':{'properties':[],'groups':[]}}
    if type_id==2: p.update({'plugin_id':0x00010001,'stream_type':0,'media_id':0,'media_size':0})
    elif type_id==3: p.update({'kind':'PLAY','scope':3,'target_id':0,'fade_curve_bits':4})
    elif type_id==4: p.update({'actions':[]})
    elif type_id==5: p.update({'children':[],'playlist':[],'loop_count':1,'avoid_repeat':0,'reset_each_play':False,'global_mode':True})
    elif type_id==6: p.update({'group_type':0,'group_id':0,'default_switch':0,'children':[],'packages':[],'switch_params':[]})
    elif type_id==7: p.update({'children':[]})
    elif type_id==9: p.update({'children':[],'layers':[]})
    elif type_id==14: p.update({'height_spread':True,'curve_to_use':[0]*3+[-1]*4+[-2]*12,'curves':[{'scaling':2,'points':[{'from':0.0,'to':0.0,'interp':4},{'from':20.0,'to':-0.2,'interp':4},{'from':120.0,'to':-1.0,'interp':4}]}],'rtpc':{'curves':[]}})
    elif type_id in (16,17): p.update({'plugin_id':0x008B0003,'plugin_param_hex':'0000000000000000','media':[],'rtpc':{'curves':[]},'state':{'properties':[],'groups':[]},'property_values':[]})
    elif type_id==19: p.update({'properties':[{'id':0,'value':1},{'id':2,'value':100.0},{'id':3,'value':0.0},{'id':4,'value':2.0},{'id':5,'value':0},{'id':7,'value':50.0}],'ranged_properties':[],'rtpc':{'curves':[]}})
    elif type_id==20: p.update({'properties':[{'id':0,'value':0.0},{'id':1,'value':0.0},{'id':10,'value':100.0},{'id':12,'value':100.0},{'id':13,'value':1.0},{'id':14,'value':500.0},{'id':15,'value':100.0},{'id':16,'value':0.0}],'ranged_properties':[],'rtpc':{'curves':[]}})
    elif type_id==21: p.update({'plugin_id':0x00B50007,'plugin_param_hex':'','media':[],'rtpc':{'curves':[]},'state':{'properties':[],'groups':[]},'property_values':[],'effect_slots':[]})
    elif type_id==22: p.update({'properties':[{'id':0,'value':0.0},{'id':17,'value':1000.0},{'id':18,'value':1.0},{'id':19,'value':1.0},{'id':20,'value':0.0}],'ranged_properties':[],'rtpc':{'curves':[]}})
    return {'type_id':type_id,'object_id':oid,'name':name,'role':role,'params':p}


def create_default_event_graph(event_name, variants):
    variants=list(variants or []); objects=[]
    sounds=[]
    for i,_v in enumerate(variants):
        s=default_object(2,event_name,'variant:%d'%i); s['name']='Sound %d'%(i+1); sounds.append(s); objects.append(s)
    target_id=sounds[0]['object_id'] if len(sounds)==1 else 0
    if len(sounds)>1:
        c=default_object(5,event_name,'variant_container'); c['name']='Random Variants'
        c['params']['children']=[x['object_id'] for x in sounds]
        c['params']['playlist']=[{'play_id':x['object_id'],'weight':max(1,int((variants[i] or {}).get('weight') or 50000))} for i,x in enumerate(sounds)]
        c['params']['using_weight']=True
        for s in sounds: s['params']['node']['parent_id']=c['object_id']
        objects.append(c); target_id=c['object_id']
    a=default_object(3,event_name,'play_action'); a['name']='Play'; a['params']['target_id']=target_id; objects.append(a)
    e=default_object(4,event_name,'event'); e['object_id']=fnv1_32(event_name); e['name']=event_name; e['params']['actions']=[a['object_id']]; objects.append(e)
    return {'version':GRAPH_VERSION,'preset':'RANDOM_VARIANTS' if len(sounds)>1 else 'ONE_SHOT','auto_topology':True,'objects':objects,'root_event_id':e['object_id'],'selected':max(0,len(objects)-1)}



# Playable Event presets. These author real v150 HIRC objects, not just a visual
# arrangement. The waveform editor presents a separate 3D ON/OFF switch for
# each profile. Existing imported graph nodes are deliberately NOT cloned.
EVENT_GRAPH_PRESETS = (
    ('RANDOM', 'Random One-Shot', 'Pick one of the imported sounds on each Event trigger.'),
    ('RANDOM_NO_REPEAT', 'Random (No Repeat)', 'Random playback; avoid the last selected sound.'),
    ('SEQUENCE', 'Ordered Sequence', 'Advance through sounds in their displayed order.'),
    ('RANDOM_CONTINUOUS', 'Continuous Random', 'Keep picking random sounds while the Event plays.'),
    ('SEQUENCE_CONTINUOUS', 'Continuous Sequence', 'Play the sounds in order as a continuous playlist.'),
    ('LAYERED', 'All Sounds Together', 'Play all sound variants simultaneously via a Blend container.'),
)


def create_preset_event_graph(event_name, variants, preset='RANDOM', spatial_3d=False,
                              old_graph=None):
    """Completely replace an Event graph with one executable Wwise v150 preset.

    Every media variant owns one CAkSound (role variant:N). On imported Events,
    keep *only* its source header fields, including its codec plug-in ID; never
    copy stale parent links, action routing, FX, or opaque HIRC payloads. New
    Sound IDs isolate this explicit conversion from shared stock Sound objects.
    """
    variants = list(variants or [])
    if not variants:
        raise ValueError('Add at least one sound in AUDIO before creating a graph preset')
    preset = str(preset or 'RANDOM').upper()
    if preset not in {item[0] for item in EVENT_GRAPH_PRESETS}:
        raise ValueError('Unknown Event graph preset: %s' % preset)
    old_graph = old_graph or {}
    old_sounds = {
        str(obj.get('role') or ''): obj for obj in old_graph.get('objects') or []
        if int(obj.get('type_id', 0)) == 2
    }
    objects = []
    sounds = []
    for i, variant in enumerate(variants):
        role = 'variant:%d' % i
        sound = default_object(2, event_name, 'preset_variant:%d' % i)
        sound['role'] = role  # Keep the AUDIO media mapping, but mint new HIRC identity.
        sound['name'] = str((variant or {}).get('name') or 'Sound %d' % (i+1))
        previous = old_sounds.get(role) or {}
        old_params = previous.get('params') or {}
        # Preserve the codec of an untouched imported WEM. A WEM cannot be
        # labeled PCM just because its replacement graph is newly authored.
        for key in ('plugin_id', 'stream_type', 'media_id', 'media_size', 'source_bits'):
            if key in old_params:
                sound['params'][key] = copy.deepcopy(old_params[key])
        sounds.append(sound)
        objects.append(sound)

    # Random/Sequence containers choose one child; Blend plays all children.
    layered = preset == 'LAYERED'
    playback = default_object(9 if layered else 5, event_name, 'preset_playback')
    playback['name'] = ('Layered Sounds' if layered else
                        'Sequence Playlist' if preset.startswith('SEQUENCE') else
                        'Random Playlist')
    playback['params']['children'] = [s['object_id'] for s in sounds]
    if not layered:
        pp = playback['params']
        pp['mode'] = 1 if preset.startswith('SEQUENCE') else 0
        pp['avoid_repeat'] = 1 if preset == 'RANDOM_NO_REPEAT' and len(sounds) > 1 else 0
        pp['loop_count'] = 0 if preset.endswith('_CONTINUOUS') else 1  # Wwise 0 = infinite
        pp['continuous'] = preset.endswith('_CONTINUOUS')
        # Each playlist entry references a real Sound HIRC ID, not the media ID.
        pp['playlist'] = [
            {'play_id': snd['object_id'],
             'weight': max(1, int((variants[i] or {}).get('weight') or 50000))}
            for i, snd in enumerate(sounds)
        ]
        pp['using_weight'] = not preset.startswith('SEQUENCE')
        pp['reset_each_play'] = False  # Retain the runtime cursor and random history across Event posts.
        pp['global_mode'] = True
        pp['random_mode'] = 0
    for snd in sounds:
        snd['params']['node']['parent_id'] = playback['object_id']

    if spatial_3d:
        # Stage 4 runtime-proven profile: listener-relative spatialization
        # mode 2 and explicit WoT output bus. Preserve this for Sound children.
        attenuation = default_object(14, event_name, 'preset_distance')
        attenuation['name'] = '3D Distance (120m)'
        attenuation['params']['height_spread'] = True
        attenuation['params']['curve_to_use'] = [0]*3 + [-1]*4 + [-2]*12
        attenuation['params']['curves'] = [{'scaling': 2, 'points': [
            {'from': 0.0, 'to': 0.0, 'interp': 4},
            {'from': 24.0, 'to': 0.0, 'interp': 4},
            {'from': 120.0, 'to': -1.0, 'interp': 4},
        ]}]
        pnode = playback['params']['node']
        pnode['positioning_3d'] = True
        pnode['spatialization_mode'] = 2
        pnode['output_bus_id'] = 1137544536
        pnode['attenuation_id'] = attenuation['object_id']
        for snd in sounds:
            snd['params']['node'].update(positioning_3d=True, spatialization_mode=2, output_bus_id=1137544536, attenuation_id=attenuation['object_id'])
        objects.append(attenuation)

    objects.append(playback)
    action = default_object(3, event_name, 'preset_play_action')
    action['name'] = 'Play'
    action['params']['target_id'] = playback['object_id']
    objects.append(action)
    event = default_object(4, event_name, 'event')
    event['object_id'] = fnv1_32(event_name)
    event['name'] = str(event_name)
    event['params']['actions'] = [action['object_id']]
    objects.append(event)
    ids = [int(obj['object_id']) for obj in objects]
    if len(set(ids)) != len(ids) or not all(ids):
        raise ValueError('A HIRC ID collision occurred in the selected graph preset')
    return {
        'version': GRAPH_VERSION, 'preset': preset, 'preset_3d': bool(spatial_3d),
        'auto_topology': False, 'replaced_by_preset': True,
        'imported_source': bool(old_graph.get('imported_source')),
        'objects': objects, 'root_event_id': event['object_id'],
        'selected': len(objects) - 1,
    }

def sync_default_event_graph(graph,event_name,variants):
    if not graph or not graph.get('auto_topology'):
        return graph
    # Rebuild deterministic topology while carrying user-facing node controls by role.
    old={str(o.get('role')):o for o in graph.get('objects') or []}
    new=create_default_event_graph(event_name,variants)
    for obj in new['objects']:
        prev=old.get(str(obj.get('role')))
        if not prev: continue
        if obj['type_id']==2:
            obj['params']['node'].update(copy.deepcopy((prev.get('params') or {}).get('node') or {}))
        elif obj['type_id']==5:
            for key in ('loop_count','avoid_repeat','transition_time','transition_mode','random_mode','mode','continuous','reset_each_play'):
                if key in (prev.get('params') or {}): obj['params'][key]=copy.deepcopy(prev['params'][key])
        elif obj['type_id']==3:
            for key in ('scope','fade_curve_bits'):
                if key in (prev.get('params') or {}): obj['params'][key]=copy.deepcopy(prev['params'][key])
    return new


def ensure_record_graph(rec,event_name,variants):
    rec=dict(rec or {}); graph=copy.deepcopy(rec.get('hirc_graph') or {})
    if not graph:
        if rec.get('source'):
            graph=imported_event_graph(rec,event_name,variants)
        else:
            graph=create_default_event_graph(event_name,variants)
    else:
        graph=sync_default_event_graph(graph,event_name,variants)
    rec['hirc_graph']=graph
    return rec, graph


def graph_object(graph,index):
    objs=(graph or {}).get('objects') or []
    try: return objs[int(index)]
    except Exception: return None


def add_graph_object(graph,event_name,type_id):
    graph=copy.deepcopy(graph or {'version':GRAPH_VERSION,'objects':[]}); objs=graph.setdefault('objects',[])
    n=sum(1 for x in objs if int(x.get('type_id',0))==int(type_id))
    role='user:%d:%d'%(int(type_id),n)
    obj=default_object(type_id,event_name,role); obj['name']='%s %d'%(HIRC_TYPE_INFO[int(type_id)][0],n+1)
    objs.append(obj); graph['selected']=len(objs)-1; graph['auto_topology']=False
    return graph,obj


def remove_graph_object(graph,index):
    graph=copy.deepcopy(graph or {}); objs=graph.get('objects') or []
    i=int(index)
    if i<0 or i>=len(objs): return graph
    victim=int(objs[i].get('object_id',0)); tid=int(objs[i].get('type_id',0))
    if tid==4 and victim==int(graph.get('root_event_id',0) or 0):
        raise ValueError('Root Event cannot be removed')
    # Do not leave obvious references dangling. Remove references from editable lists.
    objs.pop(i)
    for o in objs:
        p=o.get('params') or {}; changed=False
        for key in ('children','actions'):
            if isinstance(p.get(key),list):
                before=list(p[key]); p[key]=[x for x in p[key] if int(x)!=victim]
                changed = changed or (p[key] != before)
        if int(p.get('target_id',0) or 0)==victim:
            p['target_id']=0; changed=True
        if isinstance(p.get('playlist'),list):
            before=list(p['playlist']); p['playlist']=[x for x in p['playlist'] if int(x.get('play_id',0))!=victim]
            changed = changed or (p['playlist'] != before)
        if int(o.get('type_id',0))==6 and changed:
            for pkg in p.get('packages',[]):pkg['node_ids']=[n for n in pkg.get('node_ids',[]) if int(n)!=victim]
            p['switch_params']=[q for q in p.get('switch_params',[]) if int(q.get('node_id',0))!=victim]
        if changed and o.get('source_payload_hex'):
            o['rebuild_from_controls']=True
    graph['selected']=max(0,min(len(objs)-1,i)) if objs else -1; graph['auto_topology']=False
    return graph




def attach_variant_to_container(graph, event_name, variant_index, container_id=0):
    """Create/link the Sound HIRC for a newly imported AUDIO variant.

    ``container_id`` may be a Random/Sequence, Switch, Actor Mixer or Blend
    node. A non-zero target is strict: AUDIO must never silently attach media to
    an Event, Action, Bus or another unrelated HIRC object. A zero target is
    reserved for direct/new-Event authoring and may fall back to the Event's
    current PLAY target when possible.
    The variant remains the media source of truth; this function only authors
    the HIRC Sound + parent/child relationship.
    """
    graph = copy.deepcopy(graph or {'version': GRAPH_VERSION, 'objects': []})
    objs = graph.setdefault('objects', [])
    index = int(variant_index)
    # Existing role wins (important when an add operator is retried/reopened).
    existing = next((o for o in objs if int(o.get('type_id',0)) == 2 and str(o.get('role') or '') == 'variant:%d' % index), None)
    if existing is None:
        sound = default_object(2, event_name, 'variant:%d' % index)
        sound['name'] = 'Sound %d' % (index + 1)
        # Extremely unlikely hash collision: use a deterministic alternate role.
        used = {int(o.get('object_id',0)) & 0xffffffff for o in objs}
        attempt = 1
        while int(sound.get('object_id',0)) & 0xffffffff in used:
            sound = default_object(2, event_name, 'variant:%d:%d' % (index, attempt)); attempt += 1
            sound['role'] = 'variant:%d' % index
        objs.append(sound)
    else:
        sound = existing

    by_id = {int(o.get('object_id',0)) & 0xffffffff: o for o in objs}
    target = int(container_id or 0) & 0xffffffff
    if target not in by_id:
        root = int(graph.get('root_event_id',0) or 0) & 0xffffffff
        ev = by_id.get(root)
        for aid in ((ev or {}).get('params') or {}).get('actions') or []:
            a = by_id.get(int(aid) & 0xffffffff)
            if a and int(a.get('type_id',0)) == 3:
                candidate = int((a.get('params') or {}).get('target_id',0) or 0) & 0xffffffff
                if candidate in by_id:
                    target = candidate; break

    parent = by_id.get(target)
    explicit_target = bool(int(container_id or 0))
    if explicit_target and parent is None:
        raise ValueError('Selected AUDIO target HIRC object %u no longer exists' % target)
    if explicit_target and int(parent.get('type_id',0)) not in (set(DIRECT_AUDIO_CONTAINER_TYPES) | {3}):
        raise ValueError('%s cannot receive a newly-created Sound from AUDIO; select an Action or playback container' % HIRC_TYPE_INFO.get(int(parent.get('type_id',0)), ('This HIRC object',''))[0])

    if parent and int(parent.get('type_id',0)) == 3:
        # Actions do not own Sound objects. They reference one target. Creating a
        # Sound while an Action is the AUDIO context therefore makes the new
        # CAkSound that Action's target without inventing a containment parent.
        parent.setdefault('params',{})['target_id'] = int(sound.get('object_id',0)) & 0xffffffff
        if parent.get('source_payload_hex'):
            parent['rebuild_from_controls'] = True
    elif parent and int(parent.get('type_id',0)) in DIRECT_AUDIO_CONTAINER_TYPES:
        sp = sound.setdefault('params',{}); sn = sp.setdefault('node', default_node())
        sn['parent_id'] = target
        pp = parent.setdefault('params',{})
        children = [int(x) & 0xffffffff for x in (pp.get('children') or [])]
        sid = int(sound.get('object_id',0)) & 0xffffffff
        if sid not in children:
            children.append(sid)
            if parent.get('source_payload_hex'): parent['rebuild_from_controls']=True
        pp['children'] = children
        if int(parent.get('type_id',0)) == 5:
            playlist = [dict(x) for x in (pp.get('playlist') or []) if int(x.get('play_id',0)) != sid]
            playlist.append({'play_id': sid, 'weight': 50000})
            pp['playlist'] = playlist; pp['using_weight'] = True
    elif (not explicit_target) and parent and int(parent.get('type_id',0)) == 2:
        # A single Sound target is replaced by a new Random container so both
        # media variants can coexist without asking the user to rebuild topology.
        old_sound = parent
        container = default_object(5, event_name, 'auto_added_variants')
        container['name'] = 'Random Variants'
        cid = int(container['object_id']) & 0xffffffff
        used = {int(o.get('object_id',0)) & 0xffffffff for o in objs}
        attempt = 1
        while cid in used:
            container = default_object(5, event_name, 'auto_added_variants:%d' % attempt); attempt += 1
            cid = int(container['object_id']) & 0xffffffff
        objs.append(container)
        for child in (old_sound, sound):
            child.setdefault('params',{}).setdefault('node',default_node())['parent_id'] = cid
        sids = [int(old_sound.get('object_id',0)) & 0xffffffff, int(sound.get('object_id',0)) & 0xffffffff]
        container['params']['children'] = sids
        container['params']['playlist'] = [{'play_id': sid, 'weight': 50000} for sid in sids]
        container['params']['using_weight'] = True
        # Retarget Actions that directly played the original Sound.
        old_id = sids[0]
        for o in objs:
            if int(o.get('type_id',0)) == 3 and int((o.get('params') or {}).get('target_id',0) or 0) == old_id:
                o.setdefault('params',{})['target_id'] = cid
    else:
        # Empty newly-authored Events are valid.  AUDIO's + button must be able
        # to make them immediately playable without forcing the user to author a
        # raw Sound node or an Action first.  If no usable target exists, wire a
        # Play Action directly to the new Sound and attach it to the root Event.
        root = int(graph.get('root_event_id',0) or 0) & 0xffffffff
        ev = by_id.get(root)
        if ev is not None and int(ev.get('type_id',0)) == 4:
            action = None
            for aid in ((ev.get('params') or {}).get('actions') or []):
                candidate = by_id.get(int(aid) & 0xffffffff)
                if candidate is not None and int(candidate.get('type_id',0)) == 3:
                    action = candidate; break
            if action is None:
                action = default_object(3, event_name, 'auto_play_action')
                action['name'] = 'Play'
                used = {int(o.get('object_id',0)) & 0xffffffff for o in objs}
                attempt = 1
                while int(action.get('object_id',0)) & 0xffffffff in used:
                    action = default_object(3, event_name, 'auto_play_action:%d' % attempt); attempt += 1
                    action['name'] = 'Play'
                objs.append(action)
                ev.setdefault('params',{}).setdefault('actions',[]).append(int(action['object_id']) & 0xffffffff)
            action.setdefault('params',{})['kind'] = 'PLAY'
            action['params']['target_id'] = int(sound.get('object_id',0)) & 0xffffffff
    graph['objects'] = objs; graph['auto_topology'] = False
    return graph, sound



def _unlink_sound_from_parent(objects, sound_id, parent_id):
    """Remove one Sound from an old actor-mixer hierarchy parent."""
    sid = int(sound_id or 0) & 0xffffffff
    pid = int(parent_id or 0) & 0xffffffff
    if not sid or not pid:
        return
    parent = next((o for o in objects if (int(o.get('object_id',0)) & 0xffffffff) == pid), None)
    if parent is None:
        return
    pp = parent.setdefault('params', {})
    before = [int(x) & 0xffffffff for x in (pp.get('children') or [])]
    after = [x for x in before if x != sid]
    if after != before:
        pp['children'] = after
        if parent.get('source_payload_hex'):
            parent['rebuild_from_controls'] = True
    if int(parent.get('type_id',0)) == 6:
        for pkg in pp.get('packages',[]):pkg['node_ids']=[n for n in pkg.get('node_ids',[]) if int(n)!=sid]
        pp['switch_params']=[q for q in pp.get('switch_params',[]) if int(q.get('node_id',0))!=sid]
    if int(parent.get('type_id',0)) == 5:
        playlist = [dict(x) for x in (pp.get('playlist') or [])]
        new_playlist = [x for x in playlist if (int(x.get('play_id',0)) & 0xffffffff) != sid]
        if new_playlist != playlist:
            pp['playlist'] = new_playlist
            if parent.get('source_payload_hex'):
                parent['rebuild_from_controls'] = True


def link_existing_sound_to_target(graph, sound_id, target_id):
    """Attach/reference an already-authored CAkSound without creating media.

    The operation follows real HIRC semantics instead of treating every node as
    a Sound container:
      * Action -> target_id points at the Sound (no re-parenting)
      * Random/Switch/Mixer/Blend -> Sound moves into that hierarchy parent
      * Bus/Aux/Attenuation/FX -> Sound keeps its parent; routing/reference only

    Returns ``(graph, sound, relation)``.
    """
    graph = copy.deepcopy(graph or {'version': GRAPH_VERSION, 'objects': []})
    objs = graph.setdefault('objects', [])
    sid = int(sound_id or 0) & 0xffffffff
    tid = int(target_id or 0) & 0xffffffff
    by_id = {int(o.get('object_id',0)) & 0xffffffff: o for o in objs}
    sound = by_id.get(sid)
    target = by_id.get(tid)
    if sound is None or int(sound.get('type_id',0)) != 2:
        raise ValueError('Existing Sound %u is not present in this graph' % sid)
    if target is None:
        raise ValueError('AUDIO target %u is not present in this graph' % tid)
    target_type = int(target.get('type_id',0))
    sp = sound.setdefault('params', {})
    sn = sp.setdefault('node', default_node())

    if target_type == 3:
        target.setdefault('params', {})['target_id'] = sid
        if target.get('source_payload_hex'):
            target['rebuild_from_controls'] = True
        relation = 'Action target'
    elif target_type in DIRECT_AUDIO_CONTAINER_TYPES:
        old_parent = int(sn.get('parent_id',0) or 0) & 0xffffffff
        if old_parent and old_parent != tid:
            _unlink_sound_from_parent(objs, sid, old_parent)
        sn['parent_id'] = tid
        pp = target.setdefault('params', {})
        children = [int(x) & 0xffffffff for x in (pp.get('children') or [])]
        if sid not in children:
            children.append(sid)
            pp['children'] = children
            if target.get('source_payload_hex'):
                target['rebuild_from_controls'] = True
        if target_type == 5:
            playlist = [dict(x) for x in (pp.get('playlist') or [])]
            if not any((int(x.get('play_id',0)) & 0xffffffff) == sid for x in playlist):
                playlist.append({'play_id': sid, 'weight': 50000})
                pp['playlist'] = playlist
                pp['using_weight'] = True
                if target.get('source_payload_hex'):
                    target['rebuild_from_controls'] = True
        relation = 'playback parent'
    elif target_type == 14:
        sn['attenuation_id'] = tid
        relation = 'Attenuation'
    elif target_type in (8, 18):
        sn['output_bus_id'] = tid
        relation = 'Output Bus'
    elif target_type in (16, 17):
        fx = sn.setdefault('fx', {})
        slots = [dict(x) for x in (fx.get('slots') or [])]
        if not any((int(x.get('fx_id',0)) & 0xffffffff) == tid for x in slots):
            used = {int(x.get('index', i) or 0) for i, x in enumerate(slots)}
            free = next((i for i in range(4) if i not in used), None)
            if free is None:
                raise ValueError('This Sound already uses all 4 FX slots')
            slots.append({'index': free, 'fx_id': tid, 'flags': 0})
            slots.sort(key=lambda x: int(x.get('index',0) or 0))
            fx['slots'] = slots
            fx['override_parent'] = True
        relation = 'FX'
    else:
        raise ValueError('%s cannot bind a CAkSound in AUDIO' % HIRC_TYPE_INFO.get(target_type, ('This HIRC object',''))[0])

    if target_type != 3 and sound.get('source_payload_hex'):
        sound['rebuild_from_controls'] = True
    graph['objects'] = objs
    graph['auto_topology'] = False
    return graph, sound, relation

def remove_variant_sound(graph, variant_index, sound_id=0):
    """Remove one AUDIO variant's Sound node and compact ``variant:N`` roles."""
    graph = copy.deepcopy(graph or {})
    objs = graph.get('objects') or []
    index = int(variant_index)
    victim = int(sound_id or 0) & 0xffffffff
    if not victim:
        hit = next((o for o in objs if int(o.get('type_id',0)) == 2 and str(o.get('role') or '') == 'variant:%d' % index), None)
        victim = int((hit or {}).get('object_id',0) or 0) & 0xffffffff
    if victim:
        pos = next((i for i,o in enumerate(objs) if int(o.get('object_id',0)) & 0xffffffff == victim), -1)
        if pos >= 0:
            # Root guard applies only to Event objects, so the generic remover is safe.
            graph = remove_graph_object(graph, pos); objs = graph.get('objects') or []
    for o in objs:
        if int(o.get('type_id',0)) != 2: continue
        role = str(o.get('role') or '')
        if not role.startswith('variant:'): continue
        try: old = int(role.split(':',1)[1])
        except Exception: continue
        if old > index: o['role'] = 'variant:%d' % (old - 1)
    graph['objects'] = objs; graph['auto_topology'] = False
    return graph


def graph_to_hirc_objects(graph,bank_id,media_by_variant=None):
    """Return HircObject list from editor controls.

    ``media_by_variant`` accepts ``{index: (media_id, size[, plugin_id])}``.
    Imported Sound payloads belong to the Event being edited (never to a donor),
    so when a custom/self-contained bank remaps media we patch only that Sound's
    source tuple while preserving every unrelated authored byte.
    """
    media_by_variant=dict(media_by_variant or {}); out=[]
    for ordinal,s0 in enumerate((graph or {}).get('objects') or []):
        s=copy.deepcopy(s0); tid=int(s.get('type_id',0)); p=s.setdefault('params',{})
        role=str(s.get('role') or ''); media_patch=None
        if tid==2 and role.startswith('variant:'):
            try: idx=int(role.split(':',1)[1])
            except Exception: idx=-1
            if idx in media_by_variant:
                entry=tuple(media_by_variant[idx]); mid=int(entry[0]); msize=int(entry[1]); plugin=(int(entry[2]) if len(entry)>2 and entry[2] is not None else None)
                p['media_id']=mid; p['media_size']=msize
                if plugin is not None: p['plugin_id']=plugin
                media_patch=(mid,msize,plugin)
        payload=serialize_object_spec(s,bank_id=bank_id)
        if media_patch is not None and not s.get('codec') and s.get('source_payload_hex') and not s.get('rebuild_from_controls'):
            if len(payload)<13: raise ValueError('Imported Sound payload is too short for media remap')
            mid,msize,plugin=media_patch; raw=bytearray(payload)
            if plugin is not None: raw[0:4]=_u32(plugin)
            raw[5:9]=_u32(mid); raw[9:13]=_u32(msize); payload=bytes(raw)
        # Play/Load-bank style imported Actions carry their source bank id. When
        # bundling the user's own graph into a different bank, retarget that
        # field to the output bank. Source-bank override keeps the same id.
        if tid==3 and not s.get('codec') and s.get('source_payload_hex') and not s.get('rebuild_from_controls') and len(payload)>=14 and str(p.get('kind','')).upper()=='PLAY':
            original_bank=int(p.get('bank_id',0) or 0)&0xffffffff
            if original_bank and original_bank!=int(bank_id)&0xffffffff:
                raw=bytearray(payload); raw[10:14]=_u32(bank_id); payload=bytes(raw)
        out.append(HircObject(tid,int(s.get('object_id',0))&0xFFFFFFFF,payload,ordinal))
    return out


def _decoded_prop_items(bundle, ranged=False):
    out=[]
    for it in (bundle or {}).get('items') or []:
        pid=int(it.get('id',0))
        if ranged:
            a=(it.get('min') or {}).get('value',0.0); b=(it.get('max') or {}).get('value',0.0)
            out.append({'id':pid,'min':a,'max':b})
        else:
            out.append({'id':pid,'value':(it.get('decoded') or {}).get('value',0.0)})
    return out


def _node_from_semantic(nb):
    n=default_node(int((nb or {}).get('parent_id',0) or 0)); nb=nb or {}
    n['output_bus_id']=int(nb.get('override_bus_id',0) or 0)
    props=_decoded_prop_items(nb.get('properties'),False); extras=[]
    for p in props:
        pid=int(p['id']); val=p['value']
        if pid==0:n['volume_db']=float(val)
        elif pid==1:n['pitch_cents']=float(val)
        elif pid==2:n['lpf']=float(val)
        elif pid==3:n['hpf']=float(val)
        elif pid==6:n['priority']=float(val)
        elif pid==0x55:n['attenuation_id']=int(val)&0xffffffff
        else:extras.append(p)
    n['extra_properties']=extras; n['ranged_properties']=_decoded_prop_items(nb.get('ranged_properties'),True)
    pos=nb.get('positioning') or {}; n['positioning_3d']=bool(pos.get('override_parent') and pos.get('listener_relative')); n['spatialization_mode']=int(pos.get('spatialization_mode',0) or 0); n['hold_emitter']=bool(pos.get('hold_emitter')); n['hold_listener']=bool(pos.get('hold_listener')); n['diffraction']=bool(pos.get('diffraction'))
    aux=nb.get('aux') or {}; n['aux_bus_ids']=list(aux.get('aux_ids') or []); n['reflection_bus_id']=int(aux.get('reflection_aux_bus',0) or 0)
    adv=nb.get('advanced') or {}; n['virtual_queue']=int(adv.get('virtual_queue',1) or 0); n['max_instances']=int(adv.get('max_instances',0) or 0); n['below_threshold']=int(adv.get('below_threshold',0) or 0); n['kill_newest']=bool(adv.get('kill_newest')); n['use_virtual']=bool(adv.get('use_virtual')); n['ignore_parent_max']=bool(adv.get('ignore_parent_max')); n['override_virtual']=bool(adv.get('override_virtual')); n['normalize_loudness']=bool(adv.get('normalize_loudness')); n['enable_envelope']=bool(adv.get('enable_envelope'))
    n['state']={'properties':list((nb.get('state') or {}).get('properties') or []),'groups':list((nb.get('state') or {}).get('groups') or [])}; n['rtpc']={'curves':list((nb.get('rtpc') or {}).get('curves') or [])}
    fx=nb.get('fx') or {}; n['fx']={'override_parent':bool(fx.get('override_parent')),'bypass_all':bool(fx.get('bypass_all')),'slots':list(fx.get('slots') or [])}
    md=nb.get('metadata') or {}; n['metadata']={'override_parent':bool(md.get('override_parent')),'slots':[{'index':x.get('index',0),'fx_id':x.get('fx_id',0),'shared':bool(x.get('is_share_set'))} for x in (md.get('slots') or [])]}
    return n


def _params_from_semantic(tid,d):
    d=d or {}; p={}
    if tid==1:
        p={'properties':copy.deepcopy(d.get('properties') or [])}
    elif tid==2:
        p={'plugin_id':d.get('plugin_id',0x10001),'stream_type':d.get('stream_type',0),'media_id':d.get('source_id',0),'media_size':d.get('in_memory_size',0),'source_bits':d.get('source_bits',0),'node':_node_from_semantic(d.get('node_base'))}
    elif tid==3:
        p={'kind_code':d.get('kind_code',0x400),'scope':d.get('scope',3),'target_id':d.get('target_id',0),'is_bus_target':d.get('is_bus_target',False),'properties':_decoded_prop_items(d.get('properties'),False),'ranged_properties':_decoded_prop_items(d.get('ranged'),True),'fade_curve_bits':d.get('fade_curve_bits',4),'bank_id':d.get('bank_id',0),'bank_type':d.get('bank_type',0)}
        # Normalize known action kind to editor enum.
        k=str(d.get('kind','Play')).upper().replace(' ','_')
        p['kind']=next((name for name,code in ACTION_KIND_TO_CODE.items() if code==int(d.get('kind_code',0))),k)
        for key in ('specific_flags','value_meaning','value_base','value_min','value_max','state_group_id','state_id','switch_group_id','switch_id','rtpc_id','rtpc_value','is_audio_device','slot','fx_id','shared','bypass','fx_slot'):
            if key in d:p[key]=copy.deepcopy(d[key])
    elif tid==4:p={'actions':list(d.get('actions') or [])}
    elif tid==5:
        p={'node':_node_from_semantic(d.get('node_base')),'loop_count':d.get('loop_count',1),'loop_mod_min':d.get('loop_mod_min',0),'loop_mod_max':d.get('loop_mod_max',0),'transition_time':d.get('transition_time',0.0),'transition_mod_min':d.get('transition_mod_min',0.0),'transition_mod_max':d.get('transition_mod_max',0.0),'avoid_repeat':d.get('avoid_repeat',1),'transition_mode':d.get('transition_mode',0),'random_mode':d.get('random_mode',0),'mode':d.get('mode',0),'children':list((d.get('children') or {}).get('ids') or []),'playlist':list(d.get('playlist') or [])}; p.update({'using_weight':bool((d.get('flags') or {}).get('using_weight')),'reset_each_play':bool((d.get('flags') or {}).get('reset_each_play')),'restart_backward':bool((d.get('flags') or {}).get('restart_backward')),'continuous':bool((d.get('flags') or {}).get('continuous')),'global_mode':bool((d.get('flags') or {}).get('global'))})
    elif tid==6:
        p={'node':_node_from_semantic(d.get('node_base')),'group_type':d.get('group_type',0),'group_id':d.get('group_id',0),'default_switch':d.get('default_switch',0),'continuous_validation':d.get('continuous_validation',False),'children':list((d.get('children') or {}).get('ids') or []),'packages':list(d.get('packages') or []),'switch_params':list(d.get('params') or [])}
    elif tid==7:p={'node':_node_from_semantic(d.get('node_base')),'children':list((d.get('children') or {}).get('ids') or [])}
    elif tid in (8,18):
        p={'override_bus_id':d.get('override_bus_id',0),'device_shareset_id':d.get('device_shareset_id',0),'properties':_decoded_prop_items(d.get('properties'),False),'node':default_node(),'flags':d.get('flags',0),'max_instances':d.get('max_instances',0),'channel_config':(d.get('channel_config') or {}).get('raw',0x3102),'hdr_flags':d.get('hdr_flags',0),'recovery_time':d.get('recovery_time',0),'max_duck_volume':d.get('max_duck_volume',0.0),'ducks':list(d.get('ducks') or []),'fx_slots':list((d.get('fx_owned') or {}).get('slots') or []),'bypass_all_fx':bool((d.get('fx_owned') or {}).get('bypass_all')),'metadata_slots':list((d.get('metadata_owned') or {}).get('slots') or []),'rtpc':{'curves':list((d.get('rtpc') or {}).get('curves') or [])},'state':{'properties':list((d.get('state') or {}).get('properties') or []),'groups':list((d.get('state') or {}).get('groups') or [])}}
        pos=d.get('positioning') or {}; aux=d.get('aux') or {}; p['node']['positioning_3d']=bool(pos.get('override_parent') and pos.get('listener_relative')); p['node']['spatialization_mode']=int(pos.get('spatialization_mode',0) or 0); p['node']['aux_bus_ids']=list(aux.get('aux_ids') or []); p['node']['reflection_bus_id']=int(aux.get('reflection_aux_bus',0) or 0)
    elif tid==9:p={'node':_node_from_semantic(d.get('node_base')),'children':list((d.get('children') or {}).get('ids') or []),'layers':list(d.get('layers') or []),'continuous_validation':d.get('continuous_validation',False)}
    elif tid==14:p={'height_spread':d.get('height_spread',True),'cone_enabled':d.get('cone_enabled',False),'cone':copy.deepcopy(d.get('cone') or {}),'curve_to_use':list(d.get('curve_to_use') or []),'curves':list(d.get('curves') or []),'rtpc':{'curves':list((d.get('rtpc') or {}).get('curves') or [])}}
    elif tid in (16,17):p={'plugin_id':d.get('plugin_id',0),'plugin_param_hex':d.get('plugin_param_hex',''),'media':list(d.get('media') or []),'rtpc':{'curves':list((d.get('rtpc') or {}).get('curves') or [])},'state':{'properties':list((d.get('state') or {}).get('properties') or []),'groups':list((d.get('state') or {}).get('groups') or [])},'property_values':list(d.get('property_values') or [])}
    elif tid in (19,20,22):p={'properties':_decoded_prop_items(d.get('properties'),False),'ranged_properties':_decoded_prop_items(d.get('ranged_properties'),True),'rtpc':{'curves':list((d.get('rtpc') or {}).get('curves') or [])}}
    elif tid==21:p={'plugin_id':d.get('plugin_id',0),'plugin_param_hex':d.get('plugin_param_hex',''),'media':list(d.get('media') or []),'rtpc':{'curves':list((d.get('rtpc') or {}).get('curves') or [])},'state':{'properties':list((d.get('state') or {}).get('properties') or []),'groups':list((d.get('state') or {}).get('groups') or [])},'property_values':list(d.get('property_values') or []),'effect_slots':list((d.get('effect_slots') or {}).get('slots') or [])}
    return p


def imported_event_graph(rec,event_name,variants):
    """Decode an imported Event closure into the editable graph without loss."""
    from .bank_scanner import bank_from_locator
    from .wwise_offline_core import graph_closure, object_references
    from .wwise_v150_semantics import semantic_decode
    bank=bank_from_locator((rec or {}).get('source'))
    eid=int((rec or {}).get('source_event_id') or (rec or {}).get('event_id') or fnv1_32(event_name))&0xffffffff
    closure=graph_closure(bank,[eid]); selected=set(closure.get('hirc_ids') or []); objects=[]
    sound_index={int(v.get('sound_id') or 0):i for i,v in enumerate(variants or []) if int(v.get('sound_id') or 0)}
    for obj in bank.hirc_objects():
        if obj.object_id not in selected:continue
        d=semantic_decode(bank,obj); role='imported:%u'%obj.object_id
        if obj.type_id==4 and obj.object_id==eid: role='event'
        elif obj.type_id==2 and obj.object_id in sound_index: role='variant:%d'%sound_index[obj.object_id]
        elif obj.type_id==3: role='action:%u'%obj.object_id
        spec={'type_id':obj.type_id,'object_id':obj.object_id,'name':('%s %u'%(HIRC_TYPE_INFO.get(obj.type_id,(obj.type_name,))[0],obj.object_id)),'role':role,'source_payload_hex':obj.payload.hex(),'field_layout':copy.deepcopy(d.get('fields') or []),'params':_params_from_semantic(obj.type_id,d)}
        if obj.type_id in (10,11,12,13):
            refs=object_references(bank,obj); hrefs=[x for x in refs if x.get('kind')=='hirc']
            spec['params']['parent_id']=0; spec['params']['children']=[]
            # Use known v150 factory reference positions where available.
            for rr in hrefs:
                off=int(rr.get('offset',-1)); val=int(rr.get('value',0))
                if off==9: spec['params']['parent_id']=val
                elif off in (36,83,149,169) and val not in spec['params']['children']: spec['params']['children'].append(val)
        objects.append(spec)
    return {'version':GRAPH_VERSION,'preset':'IMPORTED_GRAPH','auto_topology':False,'imported_source':True,'objects':objects,'root_event_id':eid,'selected':next((i for i,o in enumerate(objects) if o['type_id']==4 and o['object_id']==eid),0)}
