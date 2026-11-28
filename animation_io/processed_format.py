# -*- coding: utf-8 -*-
"""Exact structural reader/writer helpers for WoT ``.anim_processed`` files.

The Blender-facing importer/exporter lives in sibling modules.  This file only
handles the binary container and the four payload packings already understood
by the addon.

A current WoT file is used as the structural template for the fixed compiler
prologue/reserved fields.  Those bytes are copied verbatim instead of guessed.
For sparse files the template header is also retained and every field whose
meaning can be proven from the source layout is updated together with the
known section offsets.  This is deliberately stricter than emitting made-up
reserved bytes: if no compatible structural template exists, export fails.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import struct
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


PROLOGUE_SIZE = 27
FLAG_DENSE_FLOAT32 = 0
FLAG_SPARSE_FLOAT32 = 1
FLAG_DENSE_QUANTIZED16 = 2
FLAG_SPARSE_QUANTIZED16 = 3
VALID_FLAGS = (0, 1, 2, 3)

TRACK_POS = 0
TRACK_ROT = 1
TRACK_SCALE = 2
TRACK_NAMES = {0: "pos", 1: "rot", 2: "scale"}
TRACK_COMPONENTS = {0: 3, 1: 4, 2: 3}


class AnimFormatError(ValueError):
    pass


def _need(data: bytes, pos: int, size: int, label: str) -> None:
    if pos < 0 or size < 0 or pos + size > len(data):
        raise AnimFormatError(
            "%s is truncated/out of range (offset=%d size=%d file=%d)"
            % (label, pos, size, len(data))
        )


def _u32(data: bytes, pos: int) -> int:
    _need(data, pos, 4, "uint32")
    return struct.unpack_from("<I", data, pos)[0]


def _f32(data: bytes, pos: int) -> float:
    _need(data, pos, 4, "float32")
    return struct.unpack_from("<f", data, pos)[0]


def _read_string(data: bytes, pos: int, label: str) -> Tuple[str, int]:
    length = _u32(data, pos)
    pos += 4
    if length > len(data) - pos:
        raise AnimFormatError("%s length is invalid: %d" % (label, length))
    raw = data[pos:pos + length]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
    return text, pos + length


def _write_string(text: str) -> bytes:
    raw = str(text or "").encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


@dataclass
class CommonHeader:
    prologue: bytes
    model_path: str
    bone_names: List[str]
    flag: int
    reserved_u32: int
    payload_offset: int


@dataclass
class SparseLayout:
    start: int
    header: bytes
    bounds: Optional[Tuple[float, ...]]
    table_start: int
    table_end: int
    off_dynamic: int
    off_static: int
    dynamic_offsets: List[int]
    static_offsets: List[int]
    dynamic_ranges: List[Tuple[int, int]] = field(default_factory=list)
    static_ranges: List[Tuple[int, int]] = field(default_factory=list)
    max_time: float = 0.0
    max_key_count: int = 0
    min_time_step: float = 0.0
    parsed_end: int = 0

    @property
    def dynamic_count(self) -> int:
        return len(self.dynamic_offsets)

    @property
    def static_count(self) -> int:
        return len(self.static_offsets)

    @property
    def dynamic_base(self) -> int:
        return self.start + self.off_dynamic

    @property
    def static_base(self) -> int:
        return self.start + self.off_static

    @property
    def dynamic_bytes(self) -> int:
        if self.static_base >= self.dynamic_base:
            return self.static_base - self.dynamic_base
        if not self.dynamic_ranges:
            return 0
        return max(end for _start, end in self.dynamic_ranges) - self.dynamic_base

    @property
    def static_bytes(self) -> int:
        if not self.static_ranges:
            return 0
        return max(end for _start, end in self.static_ranges) - self.static_base

    @property
    def table_bytes(self) -> int:
        return self.table_end - self.table_start

    @property
    def payload_bytes(self) -> int:
        return max(0, self.parsed_end - self.start)


@dataclass
class ParsedAnimation:
    header: CommonHeader
    tracks: Dict[str, Dict[str, List[Tuple[float, Tuple[float, ...]]]]]
    duration: float
    fps: float = 0.0
    frame_count: int = 0
    bounds: Optional[Tuple[float, ...]] = None
    sparse: Optional[SparseLayout] = None
    parsed_end: int = 0


@dataclass
class StructuralTemplate:
    flag: int
    prologue: bytes
    reserved_u32: int
    sparse_header: bytes = b""
    sparse_source_stats: Dict[str, float] = field(default_factory=dict)
    source_description: str = ""


def parse_common_header(data: bytes) -> CommonHeader:
    if len(data) < PROLOGUE_SIZE + 4:
        raise AnimFormatError(".anim_processed file is too small")
    prologue = bytes(data[:PROLOGUE_SIZE])
    pos = PROLOGUE_SIZE
    model_path, pos = _read_string(data, pos, "model path")
    bone_count = _u32(data, pos)
    pos += 4
    if bone_count > 100000:
        raise AnimFormatError("unreasonable bone count: %d" % bone_count)
    names: List[str] = []
    for index in range(bone_count):
        name, pos = _read_string(data, pos, "bone[%d]" % index)
        names.append(name)
    flag = _u32(data, pos)
    pos += 4
    if flag not in VALID_FLAGS:
        raise AnimFormatError("unsupported animation package flag: %d" % flag)
    reserved = _u32(data, pos)
    pos += 4
    return CommonHeader(
        prologue=prologue,
        model_path=model_path,
        bone_names=names,
        flag=flag,
        reserved_u32=reserved,
        payload_offset=pos,
    )


def _empty_tracks(names: Sequence[str]):
    return {name: {"pos": [], "rot": [], "scale": []} for name in names}


def _dequantize(value: int, lo: float, hi: float) -> float:
    if hi == lo:
        return float(lo)
    return float(lo) + (float(value) / 65535.0) * (float(hi) - float(lo))


def _component_bounds(bounds: Sequence[float], tid: int):
    if tid == TRACK_POS:
        return ((bounds[0], bounds[1]), (bounds[2], bounds[3]), (bounds[4], bounds[5]))
    if tid == TRACK_ROT:
        return (
            (bounds[12], bounds[13]), (bounds[14], bounds[15]),
            (bounds[16], bounds[17]), (bounds[18], bounds[19]),
        )
    return ((bounds[6], bounds[7]), (bounds[8], bounds[9]), (bounds[10], bounds[11]))


def parse_sparse_layout(data: bytes, header: CommonHeader) -> Tuple[SparseLayout, dict, float]:
    start = header.payload_offset
    _need(data, start, 28, "sparse header")
    sparse_header = bytes(data[start:start + 28])

    # Both sparse packings use the same seven-field control header.
    # Sparse Quantized16 then adds its 20-float quantization bounds immediately
    # after this header. Keeping these clock/count fields exact is critical:
    # the game uses them independently from the packet tables.
    if header.flag in (FLAG_SPARSE_FLOAT32, FLAG_SPARSE_QUANTIZED16):
        (
            sparse_frame_count,
            sparse_bone_count,
            sparse_fps,
            dynamic_count_header,
            off1,
            static_count_header,
            off2,
        ) = struct.unpack_from("<IIfIIII", data, start)

        if sparse_frame_count > 10000000:
            raise AnimFormatError("unreasonable sparse frame count: %d" % sparse_frame_count)
        if sparse_bone_count != len(header.bone_names):
            raise AnimFormatError(
                "sparse bone count mismatch: payload=%d header=%d"
                % (sparse_bone_count, len(header.bone_names))
            )
        if not math.isfinite(float(sparse_fps)) or float(sparse_fps) <= 0.0:
            raise AnimFormatError("invalid sparse FPS: %r" % (sparse_fps,))
    else:
        sparse_frame_count = 0
        sparse_bone_count = len(header.bone_names)
        sparse_fps = 0.0
        dynamic_count_header = None
        static_count_header = None
        off1 = _u32(data, start + 16)
        off2 = _u32(data, start + 24)

    cursor = start + 28
    bounds: Optional[Tuple[float, ...]] = None
    if header.flag == FLAG_SPARSE_QUANTIZED16:
        _need(data, cursor, 80, "sparse quantization bounds")
        bounds = struct.unpack_from("<20f", data, cursor)
        cursor += 80

    table_start = cursor
    t1c = _u32(data, cursor)
    cursor += 4
    if t1c > 1000000:
        raise AnimFormatError("unreasonable dynamic packet count: %d" % t1c)
    if header.flag == FLAG_SPARSE_FLOAT32 and t1c != dynamic_count_header:
        raise AnimFormatError(
            "sparse dynamic count mismatch: header=%d table=%d"
            % (dynamic_count_header, t1c)
        )
    _need(data, cursor, 4 * t1c, "dynamic offset table")
    t1o = list(struct.unpack_from("<%dI" % t1c, data, cursor)) if t1c else []
    cursor += 4 * t1c

    t2c = _u32(data, cursor)
    cursor += 4
    if t2c > 1000000:
        raise AnimFormatError("unreasonable static packet count: %d" % t2c)
    if header.flag == FLAG_SPARSE_FLOAT32 and t2c != static_count_header:
        raise AnimFormatError(
            "sparse static count mismatch: header=%d table=%d"
            % (static_count_header, t2c)
        )
    _need(data, cursor, 4 * t2c, "static offset table")
    t2o = list(struct.unpack_from("<%dI" % t2c, data, cursor)) if t2c else []
    cursor += 4 * t2c
    table_end = cursor

    tracks = _empty_tracks(header.bone_names)
    max_time = 0.0
    max_key_count = 0
    min_time_step = 0.0
    dynamic_ranges: List[Tuple[int, int]] = []
    static_ranges: List[Tuple[int, int]] = []
    value_size = 4 if header.flag == FLAG_SPARSE_FLOAT32 else 2
    value_code = "f" if value_size == 4 else "H"

    for rel in t1o:
        pos = start + off1 + rel
        _need(data, pos, 9, "dynamic packet header")
        tid, bidx, key_count = struct.unpack_from("<BII", data, pos)
        if tid not in TRACK_NAMES:
            raise AnimFormatError("invalid dynamic track id: %d" % tid)
        if bidx >= len(header.bone_names):
            raise AnimFormatError("dynamic packet bone index out of range: %d" % bidx)
        if key_count > 10000000:
            raise AnimFormatError("unreasonable dynamic key count: %d" % key_count)
        pos += 9
        _need(data, pos, key_count * 4, "dynamic key times")
        times = struct.unpack_from("<%df" % key_count, data, pos) if key_count else ()
        pos += key_count * 4
        max_key_count = max(max_key_count, int(key_count))
        for _i in range(1, len(times)):
            _dt = float(times[_i]) - float(times[_i - 1])
            if _dt > 1.0e-8 and (min_time_step <= 0.0 or _dt < min_time_step):
                min_time_step = _dt
        comps = TRACK_COMPONENTS[tid]
        count = key_count * comps
        _need(data, pos, count * value_size, "dynamic key values")
        raw = struct.unpack_from("<%d%s" % (count, value_code), data, pos) if count else ()
        pos += count * value_size
        dynamic_ranges.append((start + off1 + rel, pos))

        bn = header.bone_names[bidx]
        out_track = tracks[bn][TRACK_NAMES[tid]]
        cbounds = _component_bounds(bounds, tid) if bounds is not None else None
        for index, time_value in enumerate(times):
            vals = tuple(raw[index * comps:(index + 1) * comps])
            if cbounds is not None:
                vals = tuple(_dequantize(vals[c], cbounds[c][0], cbounds[c][1]) for c in range(comps))
            out_track.append((float(time_value), tuple(float(v) for v in vals)))
            max_time = max(max_time, float(time_value))

    for rel in t2o:
        pos = start + off2 + rel
        _need(data, pos, 5, "static packet header")
        tid, bidx = struct.unpack_from("<BI", data, pos)
        if tid not in TRACK_NAMES:
            raise AnimFormatError("invalid static track id: %d" % tid)
        if bidx >= len(header.bone_names):
            raise AnimFormatError("static packet bone index out of range: %d" % bidx)
        pos += 5
        comps = TRACK_COMPONENTS[tid]
        _need(data, pos, comps * value_size, "static packet values")
        vals = struct.unpack_from("<%d%s" % (comps, value_code), data, pos)
        pos += comps * value_size
        static_ranges.append((start + off2 + rel, pos))
        if bounds is not None:
            cbounds = _component_bounds(bounds, tid)
            vals = tuple(_dequantize(vals[c], cbounds[c][0], cbounds[c][1]) for c in range(comps))
        bn = header.bone_names[bidx]
        tracks[bn][TRACK_NAMES[tid]].append((0.0, tuple(float(v) for v in vals)))

    parsed_end = table_end
    for _start, end in dynamic_ranges + static_ranges:
        parsed_end = max(parsed_end, end)

    layout = SparseLayout(
        start=start,
        header=sparse_header,
        bounds=bounds,
        table_start=table_start,
        table_end=table_end,
        off_dynamic=off1,
        off_static=off2,
        dynamic_offsets=t1o,
        static_offsets=t2o,
        dynamic_ranges=dynamic_ranges,
        static_ranges=static_ranges,
        max_time=max_time,
        max_key_count=max_key_count,
        min_time_step=min_time_step,
        parsed_end=parsed_end,
    )
    if header.flag in (FLAG_SPARSE_FLOAT32, FLAG_SPARSE_QUANTIZED16):
        duration = (
            (int(sparse_frame_count) - 1) / float(sparse_fps)
            if int(sparse_frame_count) > 0 else 0.0
        )
        return layout, tracks, float(duration)
    return layout, tracks, max_time


def parse_processed_bytes(data: bytes, *, require_exact_end: bool = False) -> ParsedAnimation:
    header = parse_common_header(data)
    tracks = _empty_tracks(header.bone_names)
    pos = header.payload_offset
    duration = 0.0
    fps = 0.0
    frame_count = 0
    bounds: Optional[Tuple[float, ...]] = None
    sparse = None

    if header.flag in (FLAG_DENSE_FLOAT32, FLAG_DENSE_QUANTIZED16):
        _need(data, pos, 12, "dense payload header")
        frame_count, bone_count_check, fps = struct.unpack_from("<IIf", data, pos)
        pos += 12
        if bone_count_check != len(header.bone_names):
            raise AnimFormatError(
                "dense bone count mismatch: payload=%d header=%d"
                % (bone_count_check, len(header.bone_names))
            )
        if frame_count > 10000000:
            raise AnimFormatError("unreasonable frame count: %d" % frame_count)
        if header.flag == FLAG_DENSE_QUANTIZED16:
            _need(data, pos, 80, "dense quantization bounds")
            bounds = struct.unpack_from("<20f", data, pos)
            pos += 80

        value_size = 40 if header.flag == FLAG_DENSE_FLOAT32 else 20
        required = frame_count * bone_count_check * value_size
        _need(data, pos, required, "dense frame data")
        for fidx in range(frame_count):
            t = float(fidx) / float(fps) if fps > 0.0 else 0.0
            for bidx, bn in enumerate(header.bone_names):
                if header.flag == FLAG_DENSE_FLOAT32:
                    raw = struct.unpack_from("<10f", data, pos)
                    pos += 40
                    p = tuple(float(v) for v in raw[0:3])
                    r = tuple(float(v) for v in raw[3:7])
                    s = tuple(float(v) for v in raw[7:10])
                else:
                    raw = struct.unpack_from("<10H", data, pos)
                    pos += 20
                    p = (
                        _dequantize(raw[0], bounds[0], bounds[1]),
                        _dequantize(raw[1], bounds[2], bounds[3]),
                        _dequantize(raw[2], bounds[4], bounds[5]),
                    )
                    r = (
                        _dequantize(raw[3], bounds[12], bounds[13]),
                        _dequantize(raw[4], bounds[14], bounds[15]),
                        _dequantize(raw[5], bounds[16], bounds[17]),
                        _dequantize(raw[6], bounds[18], bounds[19]),
                    )
                    s = (
                        _dequantize(raw[7], bounds[6], bounds[7]),
                        _dequantize(raw[8], bounds[8], bounds[9]),
                        _dequantize(raw[9], bounds[10], bounds[11]),
                    )
                tracks[bn]["pos"].append((t, p))
                tracks[bn]["rot"].append((t, r))
                tracks[bn]["scale"].append((t, s))
        duration = (frame_count - 1) / fps if frame_count > 0 and fps > 0.0 else 0.0
    else:
        sparse, tracks, duration = parse_sparse_layout(data, header)
        bounds = sparse.bounds
        if header.flag in (FLAG_SPARSE_FLOAT32, FLAG_SPARSE_QUANTIZED16):
            frame_count = struct.unpack_from("<I", sparse.header, 0)[0]
            fps = struct.unpack_from("<f", sparse.header, 8)[0]
        pos = sparse.parsed_end

    if require_exact_end and pos != len(data):
        raise AnimFormatError(
            "generated .anim_processed contains unaccounted bytes: parsed=%d file=%d delta=%d"
            % (pos, len(data), len(data) - pos)
        )

    return ParsedAnimation(
        header=header,
        tracks=tracks,
        duration=float(duration),
        fps=float(fps),
        frame_count=int(frame_count),
        bounds=bounds,
        sparse=sparse,
        parsed_end=pos,
    )


def template_from_bytes(data: bytes, source_description: str = "") -> StructuralTemplate:
    parsed = parse_processed_bytes(data, require_exact_end=False)
    stats: Dict[str, float] = {}
    sparse_header = b""
    if parsed.sparse is not None:
        sparse_header = parsed.sparse.header
        sp = parsed.sparse
        stats = {
            "bone_count": len(parsed.header.bone_names),
            "dynamic_count": sp.dynamic_count,
            "static_count": sp.static_count,
            "total_track_count": sp.dynamic_count + sp.static_count,
            "dynamic_bytes": sp.dynamic_bytes,
            "static_bytes": sp.static_bytes,
            "dynamic_span": sp.off_static - sp.off_dynamic,
            "table_bytes": sp.table_bytes,
            "payload_bytes": sp.payload_bytes,
            "max_time": parsed.duration,
            "key_count_max": sp.max_key_count,
            "min_time_step": sp.min_time_step,
            "fps_estimate": (1.0 / sp.min_time_step) if sp.min_time_step > 0.0 else 0.0,
            "frame_count_estimate": (int(round(parsed.duration / sp.min_time_step)) + 1) if sp.min_time_step > 0.0 else (1 if parsed.duration <= 0.0 else 0),
            "off_dynamic": sp.off_dynamic,
            "off_static": sp.off_static,
        }
    return StructuralTemplate(
        flag=parsed.header.flag,
        prologue=parsed.header.prologue,
        reserved_u32=parsed.header.reserved_u32,
        sparse_header=sparse_header,
        sparse_source_stats=stats,
        source_description=source_description,
    )


def common_header_bytes(template: StructuralTemplate, model_path: str,
                        bone_names: Sequence[str], flag: int) -> bytes:
    if len(template.prologue) != PROLOGUE_SIZE:
        raise AnimFormatError("structural template has invalid prologue size")
    if flag not in VALID_FLAGS:
        raise AnimFormatError("invalid package flag: %r" % (flag,))

    # The 27-byte prefix is not opaque.  In current WoT processed animations
    # its first two fields mirror the exported sample clock:
    #   +0  uint32 frame_count
    #   +4  float  fps
    # Bytes +8..+26 contain compiler/compression settings and are retained from
    # the source-compatible template.  The values at +0/+4 are patched after
    # the payload has been built.
    out = bytearray(template.prologue)
    out += _write_string(model_path)
    out += struct.pack("<I", len(bone_names))
    for name in bone_names:
        out += _write_string(name)

    # The uint32 after the package flag is the payload byte count, NOT a
    # template/reserved value.  Emit a placeholder and patch it once the final
    # file size and payload offset are known.
    out += struct.pack("<II", flag, 0)
    return bytes(out)


def finalize_container_bookkeeping(data: bytes, *, frame_count: int, fps: float) -> bytes:
    """Patch every size/clock field that depends on the generated animation.

    Proven from real WoT files:
      * prologue +0  == exported frame count
      * prologue +4  == exported FPS
      * header uint32 immediately before payload == exact payload byte size

    Keeping an unrelated template's values here can let the file parse for a
    while and then crash the game, so these fields are always regenerated.
    """
    if len(data) < PROLOGUE_SIZE + 12:
        raise AnimFormatError("generated animation is too small")
    if frame_count < 0:
        raise AnimFormatError("negative animation frame count")
    if not math.isfinite(float(fps)) or float(fps) <= 0.0:
        raise AnimFormatError("animation FPS must be positive")

    out = bytearray(data)
    struct.pack_into("<I", out, 0, int(frame_count) & 0xFFFFFFFF)
    struct.pack_into("<f", out, 4, float(fps))

    header = parse_common_header(bytes(out))
    payload_size = len(out) - int(header.payload_offset)
    if payload_size < 0 or payload_size > 0xFFFFFFFF:
        raise AnimFormatError("generated animation payload size is invalid")
    struct.pack_into("<I", out, int(header.payload_offset) - 4, int(payload_size))
    return bytes(out)


def compute_bounds(samples_by_bone: Sequence[Sequence[Tuple[Tuple[float, ...], Tuple[float, ...], Tuple[float, ...]]]]) -> Tuple[float, ...]:
    # Component order in the file's 20-float bound block is fixed and mirrors
    # importer.py: pos XYZ, scale XYZ, rotation XYZW; each component stores min,max.
    values = [[] for _ in range(10)]
    for bone_frames in samples_by_bone:
        for pos, rot, scale in bone_frames:
            packed = tuple(pos) + tuple(scale) + tuple(rot)
            for idx, value in enumerate(packed):
                values[idx].append(float(value))
    if not any(values):
        defaults = [0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 1.0]
        values = [[v] for v in defaults]

    pairs: List[float] = []
    for arr in values:
        if not arr:
            arr = [0.0]
        lo = min(arr)
        hi = max(arr)
        if not math.isfinite(lo) or not math.isfinite(hi):
            raise AnimFormatError("non-finite animation value cannot be quantized")
        pairs.extend((float(lo), float(hi)))
    # values order currently pos xyz, scale xyz, rot xyzw, exactly file bounds order.
    return tuple(pairs)


def quantize(value: float, lo: float, hi: float) -> int:
    value = float(value)
    if not math.isfinite(value):
        raise AnimFormatError("non-finite animation value cannot be quantized")
    if hi <= lo:
        return 0
    q = int(round((value - lo) * 65535.0 / (hi - lo)))
    return 0 if q < 0 else 65535 if q > 65535 else q


def quantize_track_value(value: Sequence[float], tid: int, bounds: Sequence[float]) -> Tuple[int, ...]:
    bpairs = _component_bounds(bounds, tid)
    return tuple(quantize(value[i], bpairs[i][0], bpairs[i][1]) for i in range(len(bpairs)))


def serialize_dense(template: StructuralTemplate, model_path: str, bone_names: Sequence[str],
                    flag: int, fps: float,
                    samples_by_bone: Sequence[Sequence[Tuple[Tuple[float, ...], Tuple[float, ...], Tuple[float, ...]]]]) -> bytes:
    if flag not in (FLAG_DENSE_FLOAT32, FLAG_DENSE_QUANTIZED16):
        raise AnimFormatError("serialize_dense received non-dense flag")
    if fps <= 0.0:
        raise AnimFormatError("animation FPS must be positive")
    if len(samples_by_bone) != len(bone_names):
        raise AnimFormatError("sample/bone count mismatch")
    frame_count = len(samples_by_bone[0]) if samples_by_bone else 0
    for frames in samples_by_bone:
        if len(frames) != frame_count:
            raise AnimFormatError("dense tracks have inconsistent frame counts")

    out = bytearray(common_header_bytes(template, model_path, bone_names, flag))
    out += struct.pack("<IIf", frame_count, len(bone_names), float(fps))
    bounds = None
    if flag == FLAG_DENSE_QUANTIZED16:
        bounds = compute_bounds(samples_by_bone)
        out += struct.pack("<20f", *bounds)

    for frame_index in range(frame_count):
        for bone_index in range(len(bone_names)):
            pos, rot, scale = samples_by_bone[bone_index][frame_index]
            if flag == FLAG_DENSE_FLOAT32:
                out += struct.pack("<10f", *(tuple(pos) + tuple(rot) + tuple(scale)))
            else:
                p = quantize_track_value(pos, TRACK_POS, bounds)
                r = quantize_track_value(rot, TRACK_ROT, bounds)
                s = quantize_track_value(scale, TRACK_SCALE, bounds)
                out += struct.pack("<10H", *(p + r + s))
    return finalize_container_bookkeeping(bytes(out), frame_count=frame_count, fps=fps)


def _is_constant(values: Sequence[Sequence[float]], epsilon: float = 1.0e-7) -> bool:
    if len(values) <= 1:
        return True
    first = values[0]
    for value in values[1:]:
        if len(value) != len(first):
            return False
        for a, b in zip(first, value):
            if abs(float(a) - float(b)) > epsilon:
                return False
    return True


def _candidate_stats_for_header(stats: Dict[str, float]) -> Dict[str, float]:
    return {
        key: stats[key]
        for key in (
            "bone_count", "dynamic_count", "static_count", "total_track_count",
            "dynamic_bytes", "static_bytes", "dynamic_span", "table_bytes",
            "payload_bytes", "max_time", "key_count_max", "min_time_step",
            "fps_estimate", "frame_count_estimate", "off_dynamic", "off_static",
        )
        if key in stats
    }


def adapt_sparse_header(template: StructuralTemplate, dest_stats: Dict[str, float]) -> bytearray:
    """Build the sparse control header.

    Both Sparse Float32 and Sparse Quantized16 use the same exact seven-field
    control layout:
        uint32 frame_count
        uint32 bone_count
        float  fps
        uint32 dynamic_count
        uint32 off_dynamic
        uint32 static_count
        uint32 off_static

    Quantized16 differs only by the 20-float bounds block that follows it.
    """
    if int(template.flag) in (FLAG_SPARSE_FLOAT32, FLAG_SPARSE_QUANTIZED16):
        required = (
            "frame_count", "bone_count", "fps", "dynamic_count",
            "off_dynamic", "static_count", "off_static",
        )
        missing = [key for key in required if key not in dest_stats]
        if missing:
            raise AnimFormatError(
                "Sparse Float32 header is missing fields: %s"
                % ", ".join(missing)
            )
        frame_count = int(dest_stats["frame_count"])
        bone_count = int(dest_stats["bone_count"])
        fps = float(dest_stats["fps"])
        dynamic_count = int(dest_stats["dynamic_count"])
        off_dynamic = int(dest_stats["off_dynamic"])
        static_count = int(dest_stats["static_count"])
        off_static = int(dest_stats["off_static"])

        if frame_count < 0 or frame_count > 10000000:
            raise AnimFormatError("invalid Sparse Float32 frame count")
        if bone_count < 0 or bone_count > 100000:
            raise AnimFormatError("invalid Sparse Float32 bone count")
        if not math.isfinite(fps) or fps <= 0.0:
            raise AnimFormatError("invalid Sparse Float32 FPS")

        return bytearray(struct.pack(
            "<IIfIIII",
            frame_count,
            bone_count,
            fps,
            dynamic_count,
            off_dynamic,
            static_count,
            off_static,
        ))

    if len(template.sparse_header) != 28:
        raise AnimFormatError(
            "sparse export requires a compatible sparse structural template"
        )
    header = bytearray(template.sparse_header)
    src = _candidate_stats_for_header(template.sparse_source_stats)
    dst = _candidate_stats_for_header(dest_stats)

    # Compatibility fallback for any future sparse variant not covered above.
    struct.pack_into("<I", header, 16, int(dst["off_dynamic"]) & 0xFFFFFFFF)
    struct.pack_into("<I", header, 24, int(dst["off_static"]) & 0xFFFFFFFF)

    for offset in (0, 4, 8, 12, 20):
        src_u = struct.unpack_from("<I", template.sparse_header, offset)[0]
        int_matches = [
            key for key, value in src.items()
            if key != "max_time" and int(value) == src_u and key in dst
        ]
        if len(int_matches) == 1:
            key = int_matches[0]
            struct.pack_into("<I", header, offset, int(dst[key]) & 0xFFFFFFFF)
            continue

        src_f = struct.unpack_from("<f", template.sparse_header, offset)[0]
        float_matches = []
        if math.isfinite(src_f):
            for key in ("max_time", "min_time_step", "fps_estimate"):
                if key in src and key in dst:
                    scale = max(1.0, abs(float(src[key])))
                    if abs(src_f - float(src[key])) <= 1.0e-5 * scale:
                        float_matches.append(key)
        if len(float_matches) == 1:
            struct.pack_into("<f", header, offset, float(dst[float_matches[0]]))

    return header



def _lerp_tuple(a: Sequence[float], b: Sequence[float], alpha: float) -> Tuple[float, ...]:
    return tuple(float(x) + (float(y) - float(x)) * float(alpha) for x, y in zip(a, b))


def _normalize_xyzw(value: Sequence[float]) -> Tuple[float, float, float, float]:
    x, y, z, w = (float(v) for v in value)
    length = math.sqrt(x*x + y*y + z*z + w*w)
    if length <= 1.0e-20:
        return (0.0, 0.0, 0.0, 1.0)
    return (x/length, y/length, z/length, w/length)


def _slerp_xyzw(a: Sequence[float], b: Sequence[float], alpha: float) -> Tuple[float, float, float, float]:
    ax, ay, az, aw = _normalize_xyzw(a)
    bx, by, bz, bw = _normalize_xyzw(b)
    dot = ax*bx + ay*by + az*bz + aw*bw
    if dot < 0.0:
        bx, by, bz, bw = -bx, -by, -bz, -bw
        dot = -dot
    dot = max(-1.0, min(1.0, dot))
    if dot > 0.9995:
        return _normalize_xyzw((
            ax + (bx-ax)*alpha,
            ay + (by-ay)*alpha,
            az + (bz-az)*alpha,
            aw + (bw-aw)*alpha,
        ))
    theta = math.acos(dot)
    sin_theta = math.sin(theta)
    if abs(sin_theta) <= 1.0e-12:
        return (ax, ay, az, aw)
    wa = math.sin((1.0-alpha)*theta) / sin_theta
    wb = math.sin(alpha*theta) / sin_theta
    return (ax*wa+bx*wb, ay*wa+by*wb, az*wa+bz*wb, aw*wa+bw*wb)


def _value_error(actual: Sequence[float], predicted: Sequence[float], tid: int) -> float:
    if tid == TRACK_ROT:
        a = _normalize_xyzw(actual)
        p = _normalize_xyzw(predicted)
        if sum(x*y for x, y in zip(a, p)) < 0.0:
            p = tuple(-v for v in p)
        return max(abs(x-y) for x, y in zip(a, p))
    return max(abs(float(x)-float(y)) for x, y in zip(actual, predicted))


def _track_reduction_tolerance(flag: int, tid: int, bounds: Optional[Sequence[float]]) -> float:
    base = 2.0e-6
    if flag != FLAG_SPARSE_QUANTIZED16 or bounds is None:
        return base
    pairs = _component_bounds(bounds, tid)
    step = max((abs(float(hi)-float(lo))/65535.0 for lo, hi in pairs), default=0.0)
    # Keep curve reduction comfortably below the quantizer's own error budget.
    return max(base, step * 0.05)


def _reduce_sparse_track_indices(times: Sequence[float], values: Sequence[Sequence[float]],
                                 tid: int, tolerance: float) -> List[int]:
    """RDP-style reduction using the interpolation the game will reconstruct.

    Position/scale use linear interpolation; quaternion tracks are tested with
    SLERP. This lets Blender CONSTANT/LINEAR/BEZIER curves be sampled densely by
    exporter.py, then encoded back into the smallest sparse key set that still
    reproduces those evaluated frame samples within tolerance.
    """
    count = len(values)
    if count <= 2:
        return list(range(count))
    kept = {0, count - 1}
    stack = [(0, count - 1)]
    while stack:
        start, end = stack.pop()
        if end <= start + 1:
            continue
        t0 = float(times[start]); t1 = float(times[end])
        if t1 <= t0 + 1.0e-12:
            continue
        worst_error = -1.0
        worst_index = -1
        for index in range(start + 1, end):
            alpha = (float(times[index]) - t0) / (t1 - t0)
            predicted = (
                _slerp_xyzw(values[start], values[end], alpha)
                if tid == TRACK_ROT else
                _lerp_tuple(values[start], values[end], alpha)
            )
            error = _value_error(values[index], predicted, tid)
            if error > worst_error:
                worst_error = error
                worst_index = index
        if worst_index >= 0 and worst_error > float(tolerance):
            kept.add(worst_index)
            stack.append((start, worst_index))
            stack.append((worst_index, end))
    return sorted(kept)

def serialize_sparse(template: StructuralTemplate, model_path: str, bone_names: Sequence[str],
                     flag: int, fps: float,
                     samples_by_bone: Sequence[Sequence[Tuple[Tuple[float, ...], Tuple[float, ...], Tuple[float, ...]]]]) -> bytes:
    if flag not in (FLAG_SPARSE_FLOAT32, FLAG_SPARSE_QUANTIZED16):
        raise AnimFormatError("serialize_sparse received non-sparse flag")
    if fps <= 0.0:
        raise AnimFormatError("animation FPS must be positive")
    if len(samples_by_bone) != len(bone_names):
        raise AnimFormatError("sample/bone count mismatch")
    frame_count = len(samples_by_bone[0]) if samples_by_bone else 0
    for frames in samples_by_bone:
        if len(frames) != frame_count:
            raise AnimFormatError("sparse tracks have inconsistent frame counts")

    times = [float(i) / float(fps) for i in range(frame_count)]
    bounds = compute_bounds(samples_by_bone) if flag == FLAG_SPARSE_QUANTIZED16 else None
    dyn_packets: List[bytes] = []
    stat_packets: List[bytes] = []
    max_dynamic_key_count = 0
    min_dynamic_time_step = 0.0

    # Real WoT Sparse Float32 files are track-major: all position tracks
    # ordered by bone, then all rotation tracks, then all scale tracks. The
    # previous writer used bone-major ordering. Packets are self-describing,
    # but matching the compiler's exact order avoids another engine-side
    # assumption. Sparse Quantized16 keeps its already-working order unchanged.
    jobs = []
    if flag == FLAG_SPARSE_FLOAT32:
        for tid in (TRACK_POS, TRACK_ROT, TRACK_SCALE):
            for bidx, frames in enumerate(samples_by_bone):
                jobs.append((bidx, tid, frames))
    else:
        for bidx, frames in enumerate(samples_by_bone):
            for tid in (TRACK_POS, TRACK_ROT, TRACK_SCALE):
                jobs.append((bidx, tid, frames))

    for bidx, tid, frames in jobs:
        if tid == TRACK_POS:
            values = [f[0] for f in frames]
        elif tid == TRACK_ROT:
            values = [f[1] for f in frames]
        else:
            values = [f[2] for f in frames]

        if not values:
            defaults = {
                TRACK_POS: (0.0, 0.0, 0.0),
                TRACK_ROT: (0.0, 0.0, 0.0, 1.0),
                TRACK_SCALE: (1.0, 1.0, 1.0),
            }
            values = [defaults[tid]]

        comps = TRACK_COMPONENTS[tid]
        reduce_tol = _track_reduction_tolerance(flag, tid, bounds)
        if _is_constant(values, epsilon=reduce_tol):
            packet = bytearray(struct.pack("<BI", tid, bidx))
            value = values[0]
            if flag == FLAG_SPARSE_FLOAT32:
                packet += struct.pack("<%df" % comps, *value)
            else:
                q = quantize_track_value(value, tid, bounds)
                packet += struct.pack("<%dH" % comps, *q)
            stat_packets.append(bytes(packet))
        else:
            selected = _reduce_sparse_track_indices(times, values, tid, reduce_tol)
            selected_times = [times[i] for i in selected]
            selected_values = [values[i] for i in selected]
            max_dynamic_key_count = max(max_dynamic_key_count, len(selected))
            for i in range(1, len(selected_times)):
                dt = float(selected_times[i]) - float(selected_times[i-1])
                if dt > 1.0e-8 and (min_dynamic_time_step <= 0.0 or dt < min_dynamic_time_step):
                    min_dynamic_time_step = dt

            packet = bytearray(struct.pack("<BII", tid, bidx, len(selected_values)))
            packet += struct.pack("<%df" % len(selected_times), *selected_times)
            if flag == FLAG_SPARSE_FLOAT32:
                flat = [float(component) for value in selected_values for component in value]
                packet += struct.pack("<%df" % len(flat), *flat)
            else:
                flat_q: List[int] = []
                for value in selected_values:
                    flat_q.extend(quantize_track_value(value, tid, bounds))
                packet += struct.pack("<%dH" % len(flat_q), *flat_q)
            dyn_packets.append(bytes(packet))

    bounds_size = 80 if bounds is not None else 0
    table_size = 4 + 4 * len(dyn_packets) + 4 + 4 * len(stat_packets)
    off_dynamic = 28 + bounds_size + table_size
    dyn_offsets: List[int] = []
    cursor = 0
    for packet in dyn_packets:
        dyn_offsets.append(cursor)
        cursor += len(packet)
    dynamic_bytes = cursor
    off_static = off_dynamic + dynamic_bytes
    stat_offsets: List[int] = []
    cursor = 0
    for packet in stat_packets:
        stat_offsets.append(cursor)
        cursor += len(packet)
    static_bytes = cursor
    payload_bytes = off_static + static_bytes
    duration = (frame_count - 1) / float(fps) if frame_count > 0 else 0.0

    dest_stats = {
        "frame_count": frame_count,
        "bone_count": len(bone_names),
        "fps": float(fps),
        "dynamic_count": len(dyn_packets),
        "static_count": len(stat_packets),
        "total_track_count": len(dyn_packets) + len(stat_packets),
        "dynamic_bytes": dynamic_bytes,
        "static_bytes": static_bytes,
        "dynamic_span": off_static - off_dynamic,
        "table_bytes": table_size,
        "payload_bytes": payload_bytes,
        "max_time": duration,
        "key_count_max": max_dynamic_key_count,
        "min_time_step": min_dynamic_time_step,
        "fps_estimate": (1.0 / min_dynamic_time_step) if min_dynamic_time_step > 0.0 else 0.0,
        "frame_count_estimate": frame_count,
        "off_dynamic": off_dynamic,
        "off_static": off_static,
    }
    sparse_header = adapt_sparse_header(template, dest_stats)

    out = bytearray(common_header_bytes(template, model_path, bone_names, flag))
    out += sparse_header
    if bounds is not None:
        out += struct.pack("<20f", *bounds)
    out += struct.pack("<I", len(dyn_offsets))
    if dyn_offsets:
        out += struct.pack("<%dI" % len(dyn_offsets), *dyn_offsets)
    out += struct.pack("<I", len(stat_offsets))
    if stat_offsets:
        out += struct.pack("<%dI" % len(stat_offsets), *stat_offsets)
    for packet in dyn_packets:
        out += packet
    for packet in stat_packets:
        out += packet
    return finalize_container_bookkeeping(bytes(out), frame_count=frame_count, fps=fps)

def serialize_processed(template: StructuralTemplate, model_path: str, bone_names: Sequence[str],
                        flag: int, fps: float,
                        samples_by_bone: Sequence[Sequence[Tuple[Tuple[float, ...], Tuple[float, ...], Tuple[float, ...]]]]) -> bytes:
    if flag in (FLAG_DENSE_FLOAT32, FLAG_DENSE_QUANTIZED16):
        return serialize_dense(template, model_path, bone_names, flag, fps, samples_by_bone)
    return serialize_sparse(template, model_path, bone_names, flag, fps, samples_by_bone)


def max_quantization_error(bounds: Sequence[float]) -> float:
    max_error = 0.0
    for idx in range(0, len(bounds), 2):
        span = abs(float(bounds[idx + 1]) - float(bounds[idx]))
        max_error = max(max_error, span / 65535.0)
    return max_error


def validate_generated_bytes(data: bytes, *, expected_flag: int,
                             expected_model_path: str, expected_bones: Sequence[str],
                             expected_reserved: Optional[int] = None,
                             expected_frame_count: Optional[int] = None,
                             expected_fps: Optional[float] = None) -> ParsedAnimation:
    parsed = parse_processed_bytes(data, require_exact_end=True)
    if parsed.header.flag != expected_flag:
        raise AnimFormatError("round-trip flag mismatch")
    if parsed.header.model_path != expected_model_path:
        raise AnimFormatError("round-trip model reference mismatch")
    if list(parsed.header.bone_names) != list(expected_bones):
        raise AnimFormatError("round-trip bone table mismatch")

    actual_payload_size = len(data) - int(parsed.header.payload_offset)
    if parsed.header.reserved_u32 != actual_payload_size:
        raise AnimFormatError(
            "round-trip payload-size field mismatch: header=%d actual=%d"
            % (parsed.header.reserved_u32, actual_payload_size)
        )
    if expected_reserved is not None and parsed.header.reserved_u32 != (int(expected_reserved) & 0xFFFFFFFF):
        raise AnimFormatError("round-trip payload-size field mismatch")

    prologue_frame_count = struct.unpack_from("<I", data, 0)[0]
    prologue_fps = struct.unpack_from("<f", data, 4)[0]
    if expected_frame_count is not None and prologue_frame_count != int(expected_frame_count):
        raise AnimFormatError("round-trip prologue frame-count mismatch")
    if expected_fps is not None and abs(float(prologue_fps) - float(expected_fps)) > 1.0e-5:
        raise AnimFormatError("round-trip prologue FPS mismatch")

    if parsed.header.flag in (FLAG_DENSE_FLOAT32, FLAG_DENSE_QUANTIZED16):
        if prologue_frame_count != int(parsed.frame_count):
            raise AnimFormatError("dense prologue/payload frame-count mismatch")
        if abs(float(prologue_fps) - float(parsed.fps)) > 1.0e-5:
            raise AnimFormatError("dense prologue/payload FPS mismatch")
    elif parsed.header.flag in (FLAG_SPARSE_FLOAT32, FLAG_SPARSE_QUANTIZED16) and parsed.sparse is not None:
        (
            sparse_frame_count,
            sparse_bone_count,
            sparse_fps,
            sparse_dynamic_count,
            sparse_off_dynamic,
            sparse_static_count,
            sparse_off_static,
        ) = struct.unpack_from("<IIfIIII", parsed.sparse.header, 0)
        if prologue_frame_count != int(sparse_frame_count):
            raise AnimFormatError(
                "sparse prologue/payload frame-count mismatch: prologue=%d sparse=%d"
                % (prologue_frame_count, sparse_frame_count)
            )
        if abs(float(prologue_fps) - float(sparse_fps)) > 1.0e-5:
            raise AnimFormatError(
                "sparse prologue/payload FPS mismatch: prologue=%r sparse=%r"
                % (prologue_fps, sparse_fps)
            )
        if int(sparse_bone_count) != len(parsed.header.bone_names):
            raise AnimFormatError("sparse bone-count mismatch")
        if int(sparse_dynamic_count) != parsed.sparse.dynamic_count:
            raise AnimFormatError("sparse dynamic-count mismatch")
        if int(sparse_static_count) != parsed.sparse.static_count:
            raise AnimFormatError("sparse static-count mismatch")
        if int(sparse_off_dynamic) != parsed.sparse.off_dynamic:
            raise AnimFormatError("sparse dynamic-offset mismatch")
        if int(sparse_off_static) != parsed.sparse.off_static:
            raise AnimFormatError("sparse static-offset mismatch")
    return parsed
