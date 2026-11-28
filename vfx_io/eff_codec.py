# -*- coding: utf-8 -*-
from __future__ import annotations
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

ROOT_TYPE = 0x3EF
INFLUX_TYPE = 0x3EE
ROOT_SIZE = 100
CHILD_SIZE = 344
CHILD_BODY_SIZE = 328
FORWARD_OFFSET = 22
DEFERRED_OFFSET = 150
SLOT_SIZE = 128
MAX_COMPILER_PATH_BYTES = 126

@dataclass(frozen=True)
class InfluxLink:
    forward: str
    deferred: str

def _read_slot(data: bytes, offset: int) -> str:
    raw = data[offset:offset + SLOT_SIZE].split(b'\x00', 1)[0]
    return raw.decode('utf-8', errors='strict') if raw else ''

def _encode_path(value: str) -> bytes:
    raw = (value or '').encode('utf-8')
    if raw and len(raw) > MAX_COMPILER_PATH_BYTES:
        raise ValueError('VFX path is %d UTF-8 bytes; modern EFF limit is %d: %s' % (
            len(raw), MAX_COMPILER_PATH_BYTES, value))
    return raw

def unpack_effbin(data: bytes, strict: bool = True):
    if len(data) < ROOT_SIZE:
        raise ValueError('EFFBIN is smaller than the 100-byte root header')
    root_type, total, zero0, count, root_payload, root_inner = struct.unpack_from('<6I', data, 0)
    if strict:
        expected = ROOT_SIZE + count * CHILD_SIZE
        if root_type != ROOT_TYPE: raise ValueError('Unexpected EFFBIN root type: 0x%X' % root_type)
        if total != len(data): raise ValueError('EFFBIN declared size %d != actual %d' % (total, len(data)))
        if len(data) != expected: raise ValueError('EFFBIN size/count formula mismatch')
        if zero0 != 0 or root_payload != 80 or root_inner != ROOT_TYPE:
            raise ValueError('Unsupported EFFBIN root header variant')
    links = []
    off = ROOT_SIZE
    for i in range(count):
        typ, size, zero1, body, inner = struct.unpack_from('<5I', data, off)
        if strict and (typ, size, zero1, body, inner) != (INFLUX_TYPE, CHILD_SIZE, 0, CHILD_BODY_SIZE, INFLUX_TYPE):
            raise ValueError('Unsupported EFFBIN influx header at index %d' % i)
        links.append(InfluxLink(
            _read_slot(data, off + FORWARD_OFFSET),
            _read_slot(data, off + DEFERRED_OFFSET),
        ))
        off += CHILD_SIZE
    return links

def pack_effbin(links):
    links = list(links)
    total = ROOT_SIZE + len(links) * CHILD_SIZE
    out = bytearray(total)
    struct.pack_into('<6I', out, 0, ROOT_TYPE, total, 0, len(links), 80, ROOT_TYPE)
    off = ROOT_SIZE
    for link in links:
        struct.pack_into('<5I', out, off, INFLUX_TYPE, CHILD_SIZE, 0, CHILD_BODY_SIZE, INFLUX_TYPE)
        fwd = _encode_path(link.forward)
        dfr = _encode_path(link.deferred)
        out[off + FORWARD_OFFSET:off + FORWARD_OFFSET + len(fwd)] = fwd
        out[off + DEFERRED_OFFSET:off + DEFERRED_OFFSET + len(dfr)] = dfr
        off += CHILD_SIZE
    return bytes(out)

def read_eff_source(filepath):
    root = ET.parse(filepath).getroot()
    links = []
    for inf in root.findall('influx'):
        action = inf.find('./Actions/Influx')
        if action is None:
            continue
        links.append(InfluxLink(
            (action.findtext('fn_influx_effect_forward') or '').strip(),
            (action.findtext('fn_influx_effect_deferred') or '').strip(),
        ))
    return links

def _add(parent, tag, text=None):
    n = ET.SubElement(parent, tag)
    if text is not None:
        n.text = ' %s ' % text
    return n

def build_canonical_eff(links):
    root = ET.Element('root')
    for index, link in enumerate(links, 1):
        inf = ET.SubElement(root, 'influx')
        _add(inf, 'serialiseVersionData', '2')
        _add(inf, 'windFactor_', '0.000000')
        _add(inf, 'explicitTransform_', 'false')
        _add(inf, 'explicitPosition_', '0.000000 0.000000 0.000000')
        _add(inf, 'explicitDirection_', '0.000000 0.000000 1.000000')
        _add(inf, 'localOffset_', '0.000000 0.000000 0.000000')
        _add(inf, 'maxLod_', '800.000000')
        _add(inf, 'fixedFrameRate_', '-1.000000')
        actions = ET.SubElement(inf, 'Actions')
        act = ET.SubElement(actions, 'Influx')
        _add(act, 'delay_', '0.000000')
        _add(act, 'minimumAge_', '0.000000')
        _add(act, 'name_', 'Influx %d' % index)
        _add(act, 'fn_influx_effect_forward', link.forward)
        _add(act, 'fn_influx_effect_deferred', link.deferred)
        _add(act, 'local_effect', 'false')
        renderer = ET.SubElement(inf, 'Renderer')
        mesh = ET.SubElement(renderer, 'MeshParticleRenderer')
        _add(mesh, 'viewDependent_', 'false')
        _add(mesh, 'local_', 'false')
        _add(mesh, 'visualName_', 'particles/holder_model/holder_model.visual')
        _add(mesh, 'doubleSided_', 'false')
        _add(mesh, 'materialFX_', '1')
        _add(mesh, 'sortType_', '1')
        _add(inf, 'capacity', '1')
        box = ET.SubElement(inf, 'boundingBox')
        _add(box, 'min', '-0.591060 -0.591060 -0.591060')
        _add(box, 'max', '0.591060 0.591060 0.591060')
    ET.SubElement(root, 'metaData')
    addition = ET.SubElement(root, 'addition')
    _add(addition, 'inv_render_groups', '0')
    return root

def write_eff_source(filepath, links):
    tree = ET.ElementTree(build_canonical_eff(list(links)))
    try:
        ET.indent(tree, space='\\t')
    except Exception:
        pass
    tree.write(filepath, encoding='utf-8', xml_declaration=False)
