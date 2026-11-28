# -*- coding: utf-8 -*-
"""Pure BigWorld .seq XML/packed-XML reader for the 3.0 SEQ editor.

This module deliberately knows nothing about Blender.  It converts a .seq file
into a small loss-preserving document model.  The Blender importer lives in
``seq_io.importer`` and maps this document onto ``editor_structure``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from collections import OrderedDict
import os
import re
import struct
import xml.etree.ElementTree as ET

from ..common.XmlUnpacker import XmlUnpacker


def _text(node, tag, default=""):
    child = node.find(tag) if node is not None else None
    if child is None or child.text is None:
        return default
    return str(child.text).strip()


def _bool_text(value, default=True):
    if value is None:
        return bool(default)
    value = str(value).strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return bool(default)


def _float_text(value, default=0.0):
    try:
        return float(str(value).strip())
    except Exception:
        return float(default)


def _xml_string(node):
    try:
        return ET.tostring(node, encoding="unicode")
    except Exception:
        return ""


@dataclass
class SeqFrame:
    fields: OrderedDict = field(default_factory=OrderedDict)
    raw_xml: str = ""

    def get(self, name, default=""):
        return self.fields.get(name, default)

    def text(self, name, default=""):
        value = self.get(name, default)
        return str(value).strip() if value is not None else str(default)

    def number(self, name, default=0.0):
        return _float_text(self.get(name, default), default)

    @property
    def start_time(self):
        return self.number("startTime", 0.0)

    @property
    def duration(self):
        return self.number("duration", 0.0)

    @property
    def value(self):
        return self.text("value", "")


@dataclass
class SeqTrack:
    name: str = ""
    type: str = ""
    identifier: str = ""
    property: str = ""
    editor_activated: bool = True
    editor_solo: bool = False
    frames: list[SeqFrame] = field(default_factory=list)
    fields: OrderedDict = field(default_factory=OrderedDict)
    raw_xml: str = ""


@dataclass
class SeqObject:
    name: str = "Unnamed"
    type: str = ""
    resource: str = ""
    casts_shadow: bool = False
    casts_shadow_present: bool = False
    light_type: str = ""
    editor_activated: bool = True
    editor_solo: bool = False
    tracks: list[SeqTrack] = field(default_factory=list)
    fields: OrderedDict = field(default_factory=OrderedDict)
    raw_xml: str = ""


@dataclass
class SeqDocument:
    duration: float = 0.0
    objects: list[SeqObject] = field(default_factory=list)
    events_xml: str = ""
    raw_xml: str = ""
    filepath: str = ""


def _parse_frame(node):
    fields = OrderedDict()
    for child in list(node):
        fields[str(child.tag)] = (child.text or "").strip()
    return SeqFrame(fields=fields, raw_xml=_xml_string(node))


def _parse_track(node):
    fields = OrderedDict()
    frames = []
    editor_activated = True
    editor_solo = False
    for child in list(node):
        tag = str(child.tag)
        if tag == "frame":
            frames.append(_parse_frame(child))
        elif tag == "editorOnly":
            editor_activated = _bool_text(_text(child, "activated", "true"), True)
            editor_solo = _bool_text(_text(child, "solo", "false"), False)
        else:
            fields[tag] = (child.text or "").strip()
    return SeqTrack(
        name=str(fields.get("name", "") or "").strip(),
        type=str(fields.get("type", "") or "").strip(),
        identifier=str(fields.get("identifier", "") or "").strip(),
        property=str(fields.get("property", "") or "").strip(),
        editor_activated=editor_activated,
        editor_solo=editor_solo,
        frames=frames,
        fields=fields,
        raw_xml=_xml_string(node),
    )


def _parse_object(node):
    fields = OrderedDict()
    tracks = []
    editor_activated = True
    editor_solo = False
    for child in list(node):
        tag = str(child.tag)
        if tag == "track":
            tracks.append(_parse_track(child))
        elif tag == "editorOnly":
            editor_activated = _bool_text(_text(child, "activated", "true"), True)
            editor_solo = _bool_text(_text(child, "solo", "false"), False)
        else:
            fields[tag] = (child.text or "").strip()
    casts_present = "castsShadow" in fields
    return SeqObject(
        name=str(fields.get("name", "Unnamed") or "Unnamed").strip(),
        type=str(fields.get("type", "") or "").strip().lower(),
        resource=str(fields.get("resource", "") or "").strip(),
        casts_shadow=_bool_text(fields.get("castsShadow", "false"), False),
        casts_shadow_present=casts_present,
        light_type=str(fields.get("lightType", "") or "").strip().lower(),
        editor_activated=editor_activated,
        editor_solo=editor_solo,
        tracks=tracks,
        fields=fields,
        raw_xml=_xml_string(node),
    )


def read_xml_root(filepath):
    """Read text XML or BigWorld packed XML and return an Element root."""
    with open(filepath, "rb") as stream:
        prefix = stream.read(4)
        stream.seek(0)
        # PackedXmlReader in the add-on already owns the exact BigWorld format.
        if len(prefix) == 4 and int.from_bytes(prefix, "little") == XmlUnpacker.PACKED_HEADER:
            return XmlUnpacker().read(stream)
        raw = stream.read()
    # ElementTree accepts an XML encoding declaration when fed bytes.
    return ET.fromstring(raw)


def read_seq_document(filepath):
    filepath = os.path.abspath(os.fspath(filepath))
    root = read_xml_root(filepath)
    objects = [_parse_object(node) for node in root.findall("sequenceObject")]
    events = root.find("events")
    return SeqDocument(
        duration=_float_text(_text(root, "duration", "0"), 0.0),
        objects=objects,
        events_xml=_xml_string(events) if events is not None else "",
        raw_xml=_xml_string(root),
        filepath=filepath,
    )




# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------

_FLOAT_TAGS = {
    "duration", "startTime", "speed", "fade", "blendInTime", "blendOutTime",
    "clipStartTime", "clipEndTime", "value", "inTangent", "outTangent",
}
_INT_TAGS = {"layer", "tangentMode"}


def _indent_xml(elem, level=0):
    """Pretty-print an ElementTree in the same tab-indented style used by WG."""
    pad = "\n" + "\t" * level
    child_pad = "\n" + "\t" * (level + 1)
    children = list(elem)
    if children:
        if elem.text is None or not str(elem.text).strip():
            elem.text = child_pad
        for i, child in enumerate(children):
            _indent_xml(child, level + 1)
            child.tail = child_pad if i < len(children) - 1 else pad
    elif elem.text is None:
        elem.text = ""


def xml_bytes(root, pretty=True):
    """Serialize *root* as normal UTF-8 XML bytes without an XML declaration."""
    # Work on a copy because indentation mutates .text/.tail.
    root = ET.fromstring(ET.tostring(root, encoding="utf-8"))
    if pretty:
        _indent_xml(root, 0)
    return ET.tostring(root, encoding="utf-8", short_empty_elements=True)


def _dictionary_tags(root):
    seen = set()
    out = []
    for parent in root.iter():
        for child in list(parent):
            tag = str(child.tag)
            if tag not in seen:
                seen.add(tag)
                out.append(tag)
    return out


def _looks_float_list(text):
    text = str(text or "").strip()
    if not text:
        return False
    parts = text.replace(",", " ").split()
    if not parts:
        return False
    try:
        for part in parts:
            float(part)
    except Exception:
        return False
    return True


def _encode_number(value):
    value = int(value)
    if value == 0:
        return b""
    if -128 <= value <= 127:
        return struct.pack("b", value)
    if 0 <= value <= 0xFFFF:
        return struct.pack("<H", value)
    if 0 <= value <= 0xFFFFFFFF:
        return struct.pack("<L", value)
    if value >= 0:
        return struct.pack("<Q", value)
    # XmlUnpacker only has a signed 1-byte numeric reader. Preserve unusual
    # negative integers as strings instead of manufacturing an invalid number.
    return None


def _encode_leaf(tag, text):
    """Return ``(packed_type, payload)`` accepted by :class:`XmlUnpacker`.

    BigWorld packed XML is typed.  SEQ is mostly float/vector data, booleans and
    UTF-8 resource strings.  Keeping those native types makes files acceptable
    to both the add-on's reader and the game-side DataSection reader.
    """
    tag = str(tag or "")
    raw = "" if text is None else str(text).strip()
    low = raw.lower()
    if low in {"true", "false"}:
        return 4, (b"\x01" if low == "true" else b"")
    if tag in _INT_TAGS:
        try:
            encoded = _encode_number(int(float(raw or "0")))
            if encoded is not None:
                return 2, encoded
        except Exception:
            pass
    if tag in _FLOAT_TAGS and _looks_float_list(raw):
        vals = [float(v) for v in raw.replace(",", " ").split()]
        return 3, b"".join(struct.pack("<f", float(v)) for v in vals)
    return 1, raw.encode("utf-8")


def _descriptor(data_type, end_offset):
    if end_offset < 0 or end_offset > 0x0FFFFFFF:
        raise ValueError("Packed XML element is too large")
    return struct.pack("<L", ((int(data_type) & 0xF) << 28) | int(end_offset))


def _encode_container(element, dictionary_index):
    children = list(element)

    own_text = (element.text or "").strip()
    # Mixed text+children is legal in the binary format even though .seq does
    # not use it. Preserve it as the element's own string payload.
    own_type, own_payload = (1, own_text.encode("utf-8"))

    encoded_children = []
    for child in children:
        if list(child):
            ctype = 0
            payload = _encode_container(child, dictionary_index)
        else:
            ctype, payload = _encode_leaf(child.tag, child.text)
        encoded_children.append((child, ctype, payload))

    offset = len(own_payload)
    child_desc = []
    for child, ctype, payload in encoded_children:
        offset += len(payload)
        child_desc.append((dictionary_index[str(child.tag)], ctype, offset))

    header = bytearray()
    header += struct.pack("<H", len(children))
    header += _descriptor(own_type, len(own_payload))
    for name_index, ctype, end in child_desc:
        header += struct.pack("<H", int(name_index))
        header += _descriptor(ctype, int(end))

    data = bytearray(own_payload)
    for _child, _ctype, payload in encoded_children:
        data += payload
    return bytes(header + data)


def packed_xml_bytes(root):
    """Serialize an Element root to BigWorld Packed XML.

    The writer mirrors ``common.XmlUnpacker`` exactly: 4-byte magic, one format
    byte, ASCIIZ dictionary, then the recursive DataSection descriptor stream.
    """
    tags = _dictionary_tags(root)
    if len(tags) > 0xFFFF:
        raise ValueError("Packed XML dictionary exceeds 65535 tag names")
    index = {tag: i for i, tag in enumerate(tags)}
    out = bytearray(struct.pack("<L", XmlUnpacker.PACKED_HEADER))
    out += b"\x00"  # BigWorld packed-XML dictionary/version byte.
    for tag in tags:
        out += tag.encode("utf-8") + b"\x00"
    out += b"\x00"
    out += _encode_container(root, index)
    return bytes(out)


def write_xml_root(root, filepath, packed=False, pretty=True):
    """Write text XML or BigWorld packed XML to *filepath*."""
    filepath = os.path.abspath(os.fspath(filepath))
    os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
    data = packed_xml_bytes(root) if packed else xml_bytes(root, pretty=pretty)
    tmp = filepath + ".tmp"
    with open(tmp, "wb") as stream:
        stream.write(data)
    os.replace(tmp, filepath)
    return filepath


__all__ = [
    "SeqFrame", "SeqTrack", "SeqObject", "SeqDocument",
    "read_xml_root", "read_seq_document",
    "xml_bytes", "packed_xml_bytes", "write_xml_root",
]
