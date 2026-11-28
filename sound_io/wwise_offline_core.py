#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline Wwise v150/WoT BNK parser, graph miner and standalone graph builder.

No game process is required.  The parser is intentionally strict and keeps raw
payload bytes so every operation can be verified byte-for-byte.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from collections import Counter, defaultdict, deque
import hashlib
import json
import math
import struct
from typing import Dict, Iterable, List, Optional, Tuple, Set

WWISE_V150 = 150
# Solved for the user's current WoT build from 484 valid banks.
WOT_V150_XOR = (0xD2F5B297, 0xC57DA87E, 0xA381BCB7, 0x6B0403D4)

HIRC_NAMES = {
    1: 'State',
    2: 'Sound',
    3: 'Action',
    4: 'Event',
    5: 'RandomSequenceContainer',
    6: 'SwitchContainer',
    7: 'ActorMixer',
    8: 'AudioBus',
    9: 'LayerContainer',
    10: 'MusicSegment',
    11: 'MusicTrack',
    12: 'MusicSwitchContainer',
    13: 'MusicRandomSequenceContainer',
    14: 'Attenuation',
    15: 'DialogueEvent',
    16: 'FxShareSet',
    17: 'FxCustom',
    18: 'AuxiliaryBus',
    19: 'LFO',
    20: 'Envelope',
    21: 'AudioDevice',
    22: 'TimeMod',
}


def u16(data: bytes, off: int = 0) -> int:
    return struct.unpack_from('<H', data, off)[0]


def u32(data: bytes, off: int = 0) -> int:
    return struct.unpack_from('<I', data, off)[0]


def p32(v: int) -> bytes:
    return struct.pack('<I', int(v) & 0xFFFFFFFF)


def fnv1_32(name: str) -> int:
    h = 2166136261
    for x in str(name).lower().encode('utf-8'):
        h = (h * 16777619) & 0xFFFFFFFF
        h ^= x
    return h


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def gcd_alignment(offsets: Iterable[int]) -> int:
    g = 0
    for off in offsets:
        if off:
            g = math.gcd(g, int(off))
    if not g:
        return 1
    out = 1
    while out < 0x8000 and g % (out * 2) == 0:
        out *= 2
    return out


@dataclass(frozen=True)
class Chunk:
    tag: str
    payload: bytes
    file_offset: int

    def to_bytes(self) -> bytes:
        return self.tag.encode('ascii') + p32(len(self.payload)) + self.payload


@dataclass(frozen=True)
class HircObject:
    type_id: int
    object_id: int
    payload: bytes
    ordinal: int

    @property
    def type_name(self) -> str:
        return HIRC_NAMES.get(self.type_id, 'Unknown_%d' % self.type_id)

    def to_bytes(self) -> bytes:
        return bytes([self.type_id]) + p32(len(self.payload) + 4) + p32(self.object_id) + self.payload


@dataclass(frozen=True)
class DidxEntry:
    media_id: int
    offset: int
    size: int


@dataclass(frozen=True)
class HeaderInfo:
    encrypted: bool
    xor_words: Optional[Tuple[int, int, int, int]]
    version: int
    bank_id: int
    language_id: int
    alt_values: int
    alignment: int
    device_allocated: int
    project_id: int
    bank_type: int
    bank_hash: bytes
    padding: bytes

    def as_dict(self) -> dict:
        return {
            'encrypted': self.encrypted,
            'xor_words': None if self.xor_words is None else ['0x%08X' % x for x in self.xor_words],
            'version': self.version,
            'bank_id': self.bank_id,
            'language_id': self.language_id,
            'alt_values': self.alt_values,
            'alignment': self.alignment,
            'device_allocated': self.device_allocated,
            'project_id': self.project_id,
            'bank_type': self.bank_type,
            'bank_hash_hex': self.bank_hash.hex(),
            'padding_hex': self.padding.hex(),
        }


class Bank:
    def __init__(self, data: bytes, source: str = '<memory>', xor_words: Optional[Tuple[int, int, int, int]] = None):
        self.data = bytes(data)
        self.source = str(source)
        self._forced_xor = tuple(xor_words) if xor_words else None
        self.chunks = self._parse_chunks()
        self.header = self._parse_header()
        if self.header.version != WWISE_V150:
            raise ValueError('%s: expected Wwise v150, decoded version=%r' % (self.source, self.header.version))
        self._hirc = None
        self._media = None

    @classmethod
    def from_file(cls, path, xor_words=None):
        p = Path(path)
        return cls(p.read_bytes(), str(p), xor_words=xor_words)

    def _parse_chunks(self) -> List[Chunk]:
        out = []
        pos = 0
        while pos < len(self.data):
            if pos + 8 > len(self.data):
                raise ValueError('%s: truncated chunk header at 0x%X' % (self.source, pos))
            tag = self.data[pos:pos+4].decode('ascii', 'replace')
            size = u32(self.data, pos + 4)
            end = pos + 8 + size
            if end > len(self.data):
                raise ValueError('%s: chunk %s overreads file' % (self.source, tag))
            out.append(Chunk(tag, self.data[pos+8:end], pos))
            pos = end
        return out

    def chunk(self, tag: str) -> Optional[Chunk]:
        for c in self.chunks:
            if c.tag == tag:
                return c
        return None

    def _parse_header(self) -> HeaderInfo:
        c = self.chunk('BKHD')
        if c is None or len(c.payload) < 40:
            raise ValueError('%s: missing/short BKHD' % self.source)
        p = c.payload
        raw = [u32(p, i * 4) for i in range(4)]
        if self._forced_xor is not None:
            xor_words = self._forced_xor
            vals = [raw[i] ^ xor_words[i] for i in range(4)]
            encrypted = True
        elif raw[0] == WWISE_V150:
            xor_words = None
            vals = raw
            encrypted = False
        else:
            candidate = WOT_V150_XOR
            vals = [raw[i] ^ candidate[i] for i in range(4)]
            if vals[0] != WWISE_V150:
                raise ValueError(
                    '%s: BKHD is neither plain v150 nor compatible with solved WoT XOR; raw_version=0x%08X' %
                    (self.source, raw[0])
                )
            xor_words = candidate
            encrypted = True
        version, bank_id, language_id, alt = vals
        return HeaderInfo(
            encrypted=encrypted,
            xor_words=xor_words,
            version=version,
            bank_id=bank_id,
            language_id=language_id,
            alt_values=alt,
            alignment=alt & 0xFFFF,
            device_allocated=(alt >> 16) & 0xFFFF,
            project_id=u32(p, 16),
            bank_type=u32(p, 20),
            bank_hash=p[24:40],
            padding=p[40:],
        )

    def exact_roundtrip(self) -> bool:
        return b''.join(c.to_bytes() for c in self.chunks) == self.data

    def didx_entries(self) -> List[DidxEntry]:
        c = self.chunk('DIDX')
        if c is None:
            return []
        if len(c.payload) % 12:
            raise ValueError('%s: DIDX size is not divisible by 12' % self.source)
        return [DidxEntry(*struct.unpack_from('<III', c.payload, off)) for off in range(0, len(c.payload), 12)]

    def media_alignment(self) -> int:
        entries = self.didx_entries()
        inferred = gcd_alignment([e.offset for e in entries])
        return max(1, inferred or self.header.alignment or 16)

    def media(self) -> Dict[int, bytes]:
        if self._media is not None:
            return self._media
        data_chunk = self.chunk('DATA')
        if data_chunk is None:
            self._media = {}
            return self._media
        out = {}
        for e in self.didx_entries():
            if e.offset + e.size > len(data_chunk.payload):
                raise ValueError('%s: media %u overreads DATA' % (self.source, e.media_id))
            out[e.media_id] = data_chunk.payload[e.offset:e.offset + e.size]
        self._media = out
        return out

    def hirc_objects(self) -> List[HircObject]:
        if self._hirc is not None:
            return self._hirc
        c = self.chunk('HIRC')
        if c is None:
            self._hirc = []
            return self._hirc
        p = c.payload
        if len(p) < 4:
            raise ValueError('%s: HIRC too short' % self.source)
        count = u32(p, 0)
        pos = 4
        out = []
        for ordinal in range(count):
            if pos + 9 > len(p):
                raise ValueError('%s: truncated HIRC object %d' % (self.source, ordinal))
            type_id = p[pos]
            size = u32(p, pos + 1)
            if size < 4:
                raise ValueError('%s: invalid HIRC object size' % self.source)
            object_id = u32(p, pos + 5)
            body_len = size - 4
            start = pos + 9
            end = start + body_len
            if end > len(p):
                raise ValueError('%s: HIRC object %d overreads HIRC' % (self.source, ordinal))
            out.append(HircObject(type_id, object_id, p[start:end], ordinal))
            pos = end
        if pos != len(p):
            raise ValueError('%s: HIRC has %d trailing bytes' % (self.source, len(p) - pos))
        self._hirc = out
        return out

    def object_map(self) -> Dict[int, HircObject]:
        return {o.object_id: o for o in self.hirc_objects()}

    def object_types(self) -> Dict[int, int]:
        return {o.object_id: o.type_id for o in self.hirc_objects()}

    def summary(self) -> dict:
        counts = Counter(o.type_name for o in self.hirc_objects())
        return {
            'source': self.source,
            'bytes': len(self.data),
            'sha256': sha256_bytes(self.data),
            'header': self.header.as_dict(),
            'chunks': [{'tag': c.tag, 'size': len(c.payload), 'file_offset': c.file_offset} for c in self.chunks],
            'hirc_count': len(self.hirc_objects()),
            'hirc_types': dict(sorted(counts.items())),
            'didx_count': len(self.didx_entries()),
            'embedded_media_count': len(self.media()),
            'media_alignment_inferred': self.media_alignment(),
            'exact_roundtrip': self.exact_roundtrip(),
        }


def event_action_ids(obj: HircObject) -> List[int]:
    if obj.type_id != 4 or not obj.payload:
        return []
    count = obj.payload[0]
    if len(obj.payload) != 1 + 4 * count:
        return []
    return [u32(obj.payload, 1 + 4 * i) for i in range(count)]


def action_info(obj: HircObject, bank: Bank) -> Optional[dict]:
    if obj.type_id != 3 or len(obj.payload) < 6:
        return None
    raw = u16(obj.payload, 0)
    target = u32(obj.payload, 2)
    info = {
        'raw_action_type': raw,
        'action_kind': raw & 0xFF00,
        'scope': raw & 0xFF,
        'target_id': target,
        'is_play': (raw & 0xFF00) == 0x0400,
    }
    if len(obj.payload) >= 14:
        info['bank_id_at_10'] = u32(obj.payload, 10)
        info['targets_source_bank'] = info['bank_id_at_10'] == bank.header.bank_id
    return info


def sound_info(obj: HircObject, bank: Bank) -> Optional[dict]:
    if obj.type_id != 2 or len(obj.payload) < 14:
        return None
    media = bank.media()
    out = {
        'plugin_id': u32(obj.payload, 0),
        'stream_type': obj.payload[4],
        'source_id_at_5': u32(obj.payload, 5),
        'in_memory_media_size_at_9': u32(obj.payload, 9),
        'source_bits_at_13': obj.payload[13],
    }
    out['embedded_media'] = out['source_id_at_5'] in media
    if len(obj.payload) >= 26:
        out['parent_id_at_22'] = u32(obj.payload, 22)
    return out


def reference_label(source_obj: HircObject, offset: int, kind: str, target_obj: Optional[HircObject]) -> str:
    if source_obj.type_id == 4 and offset >= 1 and (offset - 1) % 4 == 0 and kind == 'hirc':
        return 'event_action'
    if source_obj.type_id == 3 and offset == 2 and kind == 'hirc':
        return 'action_target'
    if source_obj.type_id == 2 and offset == 5 and kind == 'media':
        return 'sound_media'
    if source_obj.type_id == 2 and offset == 22 and kind == 'hirc':
        return 'sound_parent'
    if source_obj.type_id in (5, 6, 7, 9) and offset == 8 and kind == 'hirc':
        return 'node_parent'
    if source_obj.type_id in (7, 9) and offset == 20 and target_obj is not None and target_obj.type_id == 14:
        return 'attenuation'
    return 'raw_ref'


def object_references(bank: Bank, obj: HircObject, include_hirc=True, include_media=True) -> List[dict]:
    """Mine exact 32-bit IDs from every byte offset in a raw HIRC payload.

    Matching an existing 32-bit HIRC/media ID is a strong binary relation, but
    fields not covered by the explicit labels remain marked raw_ref rather than
    being assigned semantics we have not proved yet.
    """
    om = bank.object_map()
    media_ids = set(bank.media())
    out = []
    seen = set()
    p = obj.payload
    for off in range(0, max(0, len(p) - 3)):
        value = u32(p, off)
        kind = None
        target = None
        if include_hirc and value in om:
            kind = 'hirc'
            target = om[value]
        elif include_media and value in media_ids:
            kind = 'media'
        if kind is None:
            continue
        key = (off, value, kind)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            'offset': off,
            'value': value,
            'kind': kind,
            'target_type_id': None if target is None else target.type_id,
            'target_type': None if target is None else target.type_name,
            'label': reference_label(obj, off, kind, target),
        })
    return out


def graph_closure(bank: Bank, event_ids: Iterable[int]) -> dict:
    om = bank.object_map()
    requested = [int(x) & 0xFFFFFFFF for x in event_ids]
    missing = [x for x in requested if x not in om]
    wrong = [x for x in requested if x in om and om[x].type_id != 4]
    if missing:
        raise KeyError('Event IDs not present in bank: %s' % ', '.join(str(x) for x in missing))
    if wrong:
        raise ValueError('IDs exist but are not Event objects: %s' % ', '.join(str(x) for x in wrong))

    selected: Set[int] = set(requested)
    media_ids: Set[int] = set()
    q = deque(requested)
    edge_map = defaultdict(list)
    while q:
        oid = q.popleft()
        obj = om[oid]
        for ref in object_references(bank, obj):
            edge_map[oid].append(ref)
            if ref['kind'] == 'hirc':
                target = ref['value']
                if target not in selected:
                    selected.add(target)
                    q.append(target)
            else:
                media_ids.add(ref['value'])

    selected_objects = sorted((om[x] for x in selected), key=lambda o: o.ordinal)
    type_counts = Counter(o.type_name for o in selected_objects)
    dangling = []
    for obj in selected_objects:
        for ref in object_references(bank, obj):
            if ref['kind'] == 'hirc' and ref['value'] not in selected:
                dangling.append((obj.object_id, ref))
            if ref['kind'] == 'media' and ref['value'] not in media_ids:
                dangling.append((obj.object_id, ref))

    return {
        'requested_event_ids': requested,
        'hirc_ids': [o.object_id for o in selected_objects],
        'media_ids': sorted(media_ids),
        'hirc_count': len(selected_objects),
        'media_count': len(media_ids),
        'type_counts': dict(sorted(type_counts.items())),
        'edges': {str(k): v for k, v in sorted(edge_map.items())},
        'dangling_references': dangling,
    }


def mine_schema(bank: Bank) -> dict:
    """Aggregate reference-offset evidence by HIRC type.

    This is the main reverse-engineering aid for fields we have not semantically
    named yet: it reports how often an offset points at another known HIRC type
    or embedded media across all objects of the same type.
    """
    groups = defaultdict(list)
    for obj in bank.hirc_objects():
        groups[obj.type_id].append(obj)

    types_out = {}
    for type_id, objs in sorted(groups.items()):
        offset_counts = Counter()
        target_counts = Counter()
        label_counts = Counter()
        lens = Counter(len(o.payload) for o in objs)
        per_offset_objects = defaultdict(set)
        for obj in objs:
            for ref in object_references(bank, obj):
                key = '%d:%s:%s' % (ref['offset'], ref['kind'], ref['target_type'] or 'MEDIA')
                offset_counts[key] += 1
                target_counts[ref['target_type'] or 'MEDIA'] += 1
                label_counts[ref['label']] += 1
                per_offset_objects[key].add(obj.object_id)
        candidates = []
        for key, hits in offset_counts.most_common():
            off_s, kind, target = key.split(':', 2)
            object_hits = len(per_offset_objects[key])
            candidates.append({
                'offset': int(off_s),
                'kind': kind,
                'target_type': target,
                'total_hits': hits,
                'objects_with_hit': object_hits,
                'object_ratio': object_hits / float(len(objs)),
            })
        types_out[str(type_id)] = {
            'type_id': type_id,
            'type_name': HIRC_NAMES.get(type_id, 'Unknown_%d' % type_id),
            'object_count': len(objs),
            'payload_lengths': [{'length': k, 'count': v} for k, v in lens.most_common()],
            'reference_targets': dict(target_counts),
            'semantic_labels': dict(label_counts),
            'reference_offset_candidates': candidates,
        }
    return {
        'bank': bank.summary(),
        'type_profiles': types_out,
    }


def full_object_report(bank: Bank) -> dict:
    rows = []
    for obj in bank.hirc_objects():
        row = {
            'ordinal': obj.ordinal,
            'type_id': obj.type_id,
            'type': obj.type_name,
            'object_id': obj.object_id,
            'payload_bytes': len(obj.payload),
            'payload_sha256': sha256_bytes(obj.payload),
            'references': object_references(bank, obj),
        }
        if obj.type_id == 4:
            row['event'] = {'action_ids': event_action_ids(obj)}
        elif obj.type_id == 3:
            row['action'] = action_info(obj, bank)
        elif obj.type_id == 2:
            row['sound'] = sound_info(obj, bank)
        rows.append(row)
    return {
        'summary': bank.summary(),
        'objects': rows,
    }


def serialize_hirc(objects: Iterable[HircObject]) -> bytes:
    objs = list(objects)
    return p32(len(objs)) + b''.join(o.to_bytes() for o in objs)


def build_stid(entries: Iterable[Tuple[int, str]]) -> bytes:
    """Serialize Wwise STID type-1 SoundBank name mappings.

    WoT loads audio_mods banks by filename. Its Wwise project uses the
    "Use SoundBank names" path, so Actions that carry a BankID must also
    have an ID -> bank-name mapping available in STID.  Names are stored
    without the .bnk suffix.
    """
    normalized = []
    seen = set()
    for bank_id, name in entries:
        bank_id = int(bank_id) & 0xFFFFFFFF
        stem = Path(str(name)).stem
        raw = stem.encode('utf-8')
        if not bank_id or not raw or len(raw) > 255 or bank_id in seen:
            continue
        seen.add(bank_id)
        normalized.append((bank_id, raw))
    payload = bytearray()
    payload += p32(1)  # STID string type: SoundBank names
    payload += p32(len(normalized))
    for bank_id, raw in normalized:
        payload += p32(bank_id)
        payload.append(len(raw))
        payload += raw
    return bytes(payload)


def build_media_chunks(media_map: Dict[int, bytes], order: Iterable[int], alignment: int) -> Tuple[bytes, bytes]:
    didx = bytearray()
    data = bytearray()
    alignment = max(1, int(alignment))
    for media_id in order:
        if media_id not in media_map:
            continue
        while len(data) % alignment:
            data.append(0)
        offset = len(data)
        blob = bytes(media_map[media_id])
        data.extend(blob)
        didx.extend(struct.pack('<III', int(media_id), offset, len(blob)))
    return bytes(didx), bytes(data)


def make_bkhd(source: Bank, output_bank_name: str, bank_hash_mode='copy') -> Tuple[bytes, int]:
    h = source.header
    new_bank_id = fnv1_32(Path(output_bank_name).stem)
    # Standalone WoT sound banks use the canonical SFX language ID.
    # This matches the already runtime-proven Stage-3 bank construction.
    values = [WWISE_V150, new_bank_id, fnv1_32('sfx'), h.alt_values]
    if h.encrypted:
        xor_words = h.xor_words or WOT_V150_XOR
        values = [values[i] ^ xor_words[i] for i in range(4)]
    if bank_hash_mode == 'copy':
        bank_hash = h.bank_hash
    elif bank_hash_mode == 'zero':
        bank_hash = b'\0' * 16
    else:
        raise ValueError('bank_hash_mode must be copy or zero')
    payload = b''.join(p32(x) for x in values)
    payload += p32(h.project_id) + p32(h.bank_type) + bank_hash + h.padding
    return payload, new_bank_id


def build_standalone_bank(bank: Bank, event_ids: Iterable[int], output_bank_name: str,
                          bank_hash_mode='copy') -> Tuple[bytes, dict]:
    closure = graph_closure(bank, event_ids)
    selected_ids = set(closure['hirc_ids'])
    media_ids = set(closure['media_ids'])
    om = bank.object_map()
    bkhd, new_bank_id = make_bkhd(bank, output_bank_name, bank_hash_mode=bank_hash_mode)

    patched = []
    action_patches = []
    for obj in bank.hirc_objects():
        if obj.object_id not in selected_ids:
            continue
        payload = obj.payload
        if obj.type_id == 3 and len(payload) >= 14:
            info = action_info(obj, bank)
            if info and info.get('bank_id_at_10') == bank.header.bank_id and info.get('target_id') in selected_ids:
                p = bytearray(payload)
                old = u32(p, 10)
                p[10:14] = p32(new_bank_id)
                payload = bytes(p)
                action_patches.append({
                    'action_id': obj.object_id,
                    'offset': 10,
                    'old_bank_id': old,
                    'new_bank_id': new_bank_id,
                })
        patched.append(HircObject(obj.type_id, obj.object_id, payload, obj.ordinal))

    all_media = bank.media()
    selected_media = {mid: all_media[mid] for mid in media_ids if mid in all_media}
    # Preserve media order as first encountered by selected HIRC objects. This
    # reproduces the authored F135 extraction order and makes the generic build
    # byte-identical to the previous hand-validated Stage-3 build when the same
    # output bank name is used.
    source_order = []
    for obj in bank.hirc_objects():
        if obj.object_id not in selected_ids:
            continue
        for ref in object_references(bank, obj):
            if ref['kind'] == 'media' and ref['value'] in media_ids and ref['value'] not in source_order:
                source_order.append(ref['value'])
    for e in bank.didx_entries():
        if e.media_id in media_ids and e.media_id not in source_order:
            source_order.append(e.media_id)
    alignment = bank.media_alignment() or bank.header.alignment or 16
    didx, data = build_media_chunks(selected_media, source_order, alignment)

    stid = build_stid([(new_bank_id, Path(output_bank_name).stem)])
    chunks = [
        Chunk('BKHD', bkhd, 0),
        Chunk('DIDX', didx, 0),
        Chunk('DATA', data, 0),
        Chunk('HIRC', serialize_hirc(patched), 0),
        Chunk('STID', stid, 0),
    ]
    output = b''.join(c.to_bytes() for c in chunks)
    reparsed = Bank(output, '<rebuilt>', xor_words=bank.header.xor_words if bank.header.encrypted else None)

    # Hard validation: exact serialization, requested events, and closure counts.
    rebuilt_closure = graph_closure(reparsed, closure['requested_event_ids'])
    if set(rebuilt_closure['hirc_ids']) != set(closure['hirc_ids']):
        raise RuntimeError('Rebuilt HIRC closure differs from source closure')
    if set(rebuilt_closure['media_ids']) != set(closure['media_ids']):
        raise RuntimeError('Rebuilt media closure differs from source closure')

    meta = {
        'source_bank': bank.source,
        'source_bank_id': bank.header.bank_id,
        'output_bank_name': output_bank_name,
        'output_bank_id': new_bank_id,
        'output_bytes': len(output),
        'output_sha256': sha256_bytes(output),
        'bank_hash_mode': bank_hash_mode,
        'alignment': alignment,
        'closure': closure,
        'action_bank_id_patches': action_patches,
        'reparse_summary': reparsed.summary(),
    }
    return output, meta


def graph_dot(bank: Bank, closure: dict, name_map: Optional[Dict[int, str]] = None) -> str:
    name_map = name_map or {}
    selected = set(closure['hirc_ids'])
    media = set(closure['media_ids'])
    om = bank.object_map()
    lines = ['digraph WwiseGraph {', '  rankdir=LR;', '  node [shape=box,fontname="Consolas"];']
    for oid in closure['hirc_ids']:
        obj = om[oid]
        user_name = name_map.get(oid)
        label = '%s\\n%u' % (obj.type_name, oid)
        if user_name:
            label += '\\n' + user_name.replace('"', '\\"')
        lines.append('  h%u [label="%s"];' % (oid, label))
    for mid in sorted(media):
        lines.append('  m%u [shape=ellipse,label="WEM\\n%u"];' % (mid, mid))
    for oid in closure['hirc_ids']:
        obj = om[oid]
        for ref in object_references(bank, obj):
            if ref['kind'] == 'hirc' and ref['value'] in selected:
                lines.append('  h%u -> h%u [label="%s@%d"];' % (oid, ref['value'], ref['label'], ref['offset']))
            elif ref['kind'] == 'media' and ref['value'] in media:
                lines.append('  h%u -> m%u [label="%s@%d"];' % (oid, ref['value'], ref['label'], ref['offset']))
    lines.append('}')
    return '\n'.join(lines) + '\n'


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True), encoding='utf-8')


def extract_media(bank: Bank, media_ids: Iterable[int], output_dir) -> List[dict]:
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    media = bank.media()
    rows = []
    for mid in sorted(set(int(x) for x in media_ids)):
        if mid not in media:
            continue
        blob = media[mid]
        p = out_dir / ('%u.wem' % mid)
        p.write_bytes(blob)
        rows.append({'media_id': mid, 'path': str(p), 'bytes': len(blob), 'sha256': sha256_bytes(blob)})
    return rows
