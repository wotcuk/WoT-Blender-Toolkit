# -*- coding: utf-8 -*-

"""Metadata and path helpers shared by raw BigWorld animation import/export.

This module deliberately knows nothing about prefab animation state.  It stores
only information belonging to a standalone .anim_processed/.animation resource
and the armature/model it targets.
"""

import os
import re
import json
import struct

try:
    import bpy
except Exception:  # pragma: no cover - allows light-weight offline inspection
    bpy = None


# -----------------------------------------------------------------------------
# Animation package/container formats already supported by importer.py.
# -----------------------------------------------------------------------------
PACKAGING_FORMATS = {
    0: {
        "id": "DENSE_FLOAT32",
        "name": "Dense Float32",
        "description": "Every frame stores full Float32 position/rotation/scale data for every bone.",
    },
    1: {
        "id": "SPARSE_FLOAT32",
        "name": "Sparse Float32",
        "description": "Keyed tracks are stored sparsely using Float32 values.",
    },
    2: {
        "id": "DENSE_QUANTIZED16",
        "name": "Dense Quantized16",
        "description": "Every frame is stored densely with uint16 values plus min/max bounds.",
    },
    3: {
        "id": "SPARSE_QUANTIZED16",
        "name": "Sparse Quantized16",
        "description": "Sparse keyed tracks use uint16 values plus min/max bounds.",
    },
}

PACKAGING_ENUM_ITEMS = tuple(
    (str(flag), info["name"], info["description"])
    for flag, info in sorted(PACKAGING_FORMATS.items())
)


# Action metadata.  Keep these independent from prefab ACTION_* properties.
PROP_PACKAGE_FLAG = "bw_anim_package_flag"
PROP_PACKAGE_ID = "bw_anim_package_id"
PROP_PACKAGE_NAME = "bw_anim_package_name"
PROP_MODEL_PATH = "bw_anim_model_path"
PROP_HAS_MODEL_REFERENCE = "bw_anim_has_model_reference"
PROP_SOURCE_PATH = "bw_anim_source_path"
PROP_RESOURCE_PATH = "bw_anim_resource_path"
PROP_SOURCE_ORIGIN = "bw_anim_source_origin"
PROP_LAST_EXPORT_PATH = "bw_anim_last_export_path"
PROP_LAST_EXPORT_RESOURCE_PATH = "bw_anim_last_export_resource_path"
PROP_DURATION = "bw_anim_duration"

# Immutable source metadata captured on import. Export choices must never
# destroy these values: Automatic Packaging/model/timing restoration refers
# to the imported resource, not to the most recent export settings.
PROP_SOURCE_PACKAGE_FLAG = "bw_anim_source_package_flag"
PROP_SOURCE_MODEL_PATH = "bw_anim_source_model_path"
PROP_SOURCE_HAS_MODEL_REFERENCE = "bw_anim_source_has_model_reference"
PROP_SOURCE_FPS = "bw_anim_source_fps"
PROP_SOURCE_FRAME_COUNT = "bw_anim_source_frame_count"
PROP_EDITOR_FPS = "bw_anim_editor_fps"

# Exact .anim_processed structural/template metadata captured on import.
# These fields let the exporter preserve compiler-owned fixed bytes rather than
# inventing values that may be rejected by the game.
PROP_PROLOGUE_HEX = "bw_anim_prologue_hex"
PROP_RESERVED_U32 = "bw_anim_reserved_u32"
PROP_SPARSE_HEADER_HEX = "bw_anim_sparse_header_hex"
PROP_BONE_ORDER_JSON = "bw_anim_bone_order_json"
PROP_TEMPLATE_FLAG = "bw_anim_template_flag"
PROP_SPARSE_STATS_JSON = "bw_anim_sparse_stats_json"

# Armature-side model source aliases used by standalone animation export.
PROP_ARMATURE_MODEL_PATH = "bw_model_resource_path"
PROP_ARMATURE_MODEL_SOURCE = "bw_model_source_path"


_MODEL_EXTENSIONS = (
    ".visual_processed",
    ".primitives_processed",
    ".visual",
    ".primitives",
    ".temp_model",
    ".model",
)


def normalize_resource_path(path):
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _absolute(path):
    if not path:
        return ""
    text = os.path.expanduser(str(path))
    # Keep Windows absolute paths stable even when this module is inspected on
    # another OS (useful for tests and portable project tooling).
    if re.match(r"^[A-Za-z]:[\\/]", text):
        return text
    try:
        return os.path.abspath(text)
    except Exception:
        return text


def game_root_from_blender():
    if bpy is None:
        return ""
    try:
        root_name = (__package__ or "").split(".")[0]
        addon = bpy.context.preferences.addons.get(root_name)
        if addon is not None:
            value = str(getattr(addon.preferences, "wot_game_path", "") or "").strip()
            if value:
                return _absolute(value)
    except Exception:
        pass

    # Be tolerant of addon folder aliases used during development/install.
    try:
        for item in bpy.context.preferences.addons:
            prefs = getattr(item, "preferences", None)
            value = str(getattr(prefs, "wot_game_path", "") or "").strip()
            if value:
                return _absolute(value)
    except Exception:
        pass
    return ""


def resource_path_from_filesystem(filepath, game_root=None):
    """Return ``(resource_path, origin)`` for a physical file when resolvable.

    Resource paths are recognized below WoT ``res/`` and
    ``res_mods/<version>/``.  A normal desktop/editor path intentionally
    returns an empty logical path so a user can author it manually.
    """
    full = _absolute(filepath).replace("\\", "/")
    if not full:
        return "", "NONE"
    low = full.lower()

    root = _absolute(game_root or game_root_from_blender()).replace("\\", "/").rstrip("/")
    if root:
        root_low = root.lower()
        res_prefix = root_low + "/res/"
        if low.startswith(res_prefix):
            return normalize_resource_path(full[len(root) + len("/res/"):]), "GAME_RES"

        mods_prefix = root_low + "/res_mods/"
        if low.startswith(mods_prefix):
            tail = full[len(root) + len("/res_mods/"):]
            parts = tail.split("/")
            if len(parts) >= 2 and parts[0]:
                return normalize_resource_path("/".join(parts[1:])), "RES_MODS"

    # Fallback for an unpacked/portable WoT tree when preferences are not set.
    marker = "/res_mods/"
    pos = low.find(marker)
    if pos >= 0:
        tail = full[pos + len(marker):]
        parts = tail.split("/")
        if len(parts) >= 2 and parts[0]:
            return normalize_resource_path("/".join(parts[1:])), "RES_MODS"

    marker = "/res/"
    pos = low.find(marker)
    if pos >= 0:
        tail = full[pos + len(marker):]
        if tail:
            return normalize_resource_path(tail), "GAME_RES"

    return "", "FILESYSTEM"


def model_resource_path_from_filesystem(filepath, game_root=None):
    logical, origin = resource_path_from_filesystem(filepath, game_root=game_root)
    if not logical:
        return "", origin
    low = logical.lower()
    for ext in _MODEL_EXTENSIONS:
        if low.endswith(ext):
            logical = logical[: -len(ext)] + ".model"
            break
    return logical, origin


def mark_armature_model_source(armature, source_path="", resource_path=""):
    if armature is None or getattr(armature, "type", None) != "ARMATURE":
        return
    source = _absolute(source_path)
    logical = normalize_resource_path(resource_path)
    if source:
        armature[PROP_ARMATURE_MODEL_SOURCE] = source
    if logical:
        armature[PROP_ARMATURE_MODEL_PATH] = logical


def packaging_info(flag):
    try:
        return PACKAGING_FORMATS.get(int(flag))
    except Exception:
        return None


def store_structural_template(action, *, prologue=b"", reserved_u32=0,
                              sparse_header=b"", bone_names=(), template_flag=None,
                              sparse_stats=None):
    if action is None:
        return
    if prologue:
        action[PROP_PROLOGUE_HEX] = bytes(prologue).hex()
    action[PROP_RESERVED_U32] = int(reserved_u32) & 0xFFFFFFFF
    if sparse_header:
        action[PROP_SPARSE_HEADER_HEX] = bytes(sparse_header).hex()
    elif PROP_SPARSE_HEADER_HEX in action:
        try:
            del action[PROP_SPARSE_HEADER_HEX]
        except Exception:
            pass
    action[PROP_BONE_ORDER_JSON] = json.dumps(list(bone_names), ensure_ascii=False)
    if template_flag is not None:
        action[PROP_TEMPLATE_FLAG] = int(template_flag)
    if sparse_stats:
        action[PROP_SPARSE_STATS_JSON] = json.dumps(dict(sparse_stats), sort_keys=True)
    elif PROP_SPARSE_STATS_JSON in action:
        try:
            del action[PROP_SPARSE_STATS_JSON]
        except Exception:
            pass


def structural_template_metadata(action):
    if action is None:
        return {}
    out = {}
    try:
        raw = str(action.get(PROP_PROLOGUE_HEX, "") or "")
        out["prologue"] = bytes.fromhex(raw) if raw else b""
    except Exception:
        out["prologue"] = b""
    try:
        out["reserved_u32"] = int(action.get(PROP_RESERVED_U32, 0)) & 0xFFFFFFFF
    except Exception:
        out["reserved_u32"] = 0
    try:
        raw = str(action.get(PROP_SPARSE_HEADER_HEX, "") or "")
        out["sparse_header"] = bytes.fromhex(raw) if raw else b""
    except Exception:
        out["sparse_header"] = b""
    try:
        raw_names = str(action.get(PROP_BONE_ORDER_JSON, "") or "")
        names = json.loads(raw_names) if raw_names else []
        out["bone_names"] = [str(v) for v in names] if isinstance(names, list) else []
    except Exception:
        out["bone_names"] = []
    try:
        out["template_flag"] = int(action.get(PROP_TEMPLATE_FLAG, -1))
    except Exception:
        out["template_flag"] = -1
    try:
        raw_stats = str(action.get(PROP_SPARSE_STATS_JSON, "") or "")
        stats = json.loads(raw_stats) if raw_stats else {}
        out["sparse_stats"] = {str(k): float(v) for k, v in stats.items()} if isinstance(stats, dict) else {}
    except Exception:
        out["sparse_stats"] = {}
    return out


def store_import_metadata(action, *, package_flag, model_path, source_path,
                          logical_resource_path="", duration=0.0,
                          prologue=b"", reserved_u32=0, sparse_header=b"",
                          bone_names=(), sparse_stats=None,
                          source_fps=0.0, source_frame_count=0, editor_fps=0.0):
    if action is None:
        return
    info = packaging_info(package_flag)
    action[PROP_PACKAGE_FLAG] = int(package_flag)
    action[PROP_SOURCE_PACKAGE_FLAG] = int(package_flag)
    action[PROP_PACKAGE_ID] = info["id"] if info else "UNKNOWN"
    action[PROP_PACKAGE_NAME] = info["name"] if info else "Unknown"

    model = normalize_resource_path(model_path)
    action[PROP_MODEL_PATH] = model
    action[PROP_HAS_MODEL_REFERENCE] = bool(model)
    action[PROP_SOURCE_MODEL_PATH] = model
    action[PROP_SOURCE_HAS_MODEL_REFERENCE] = bool(model)
    action[PROP_SOURCE_FPS] = float(source_fps or 0.0)
    action[PROP_SOURCE_FRAME_COUNT] = int(source_frame_count or 0)
    action[PROP_EDITOR_FPS] = float(editor_fps or 0.0)

    source = _absolute(source_path)
    action[PROP_SOURCE_PATH] = source

    logical = normalize_resource_path(logical_resource_path)
    origin = "LOGICAL"
    if not logical:
        logical, origin = resource_path_from_filesystem(source)
    action[PROP_RESOURCE_PATH] = logical
    action[PROP_SOURCE_ORIGIN] = origin
    action[PROP_DURATION] = float(duration or 0.0)
    store_structural_template(
        action,
        prologue=prologue,
        reserved_u32=reserved_u32,
        sparse_header=sparse_header,
        bone_names=bone_names,
        template_flag=package_flag,
        sparse_stats=sparse_stats,
    )



def recover_source_file_metadata(action):
    """Repair immutable source metadata from the original .anim_processed file.

    Older Actions created before the standalone exporter stored only a mutable
    package flag (and sometimes no bone-order metadata).  If the original source
    path is still available, the source file itself is authoritative.  This is
    especially important for Automatic Packaging and for keeping helper /
    *_BlendBone bones out of the exported channel table.
    """
    if action is None:
        return {}
    source = str(action.get(PROP_SOURCE_PATH, "") or "")
    if not source or not os.path.isfile(source):
        return {}

    try:
        with open(source, "rb") as fh:
            prologue = fh.read(27)
            if len(prologue) != 27:
                return {}

            raw = fh.read(4)
            if len(raw) != 4:
                return {}
            path_len = struct.unpack("<I", raw)[0]
            if path_len > 16 * 1024 * 1024:
                return {}
            model_raw = fh.read(path_len)
            if len(model_raw) != path_len:
                return {}
            model_path = model_raw.decode("utf-8", errors="replace")

            raw = fh.read(4)
            if len(raw) != 4:
                return {}
            bone_count = struct.unpack("<I", raw)[0]
            if bone_count > 100000:
                return {}
            bone_names = []
            for _ in range(bone_count):
                raw = fh.read(4)
                if len(raw) != 4:
                    return {}
                n = struct.unpack("<I", raw)[0]
                if n > 1024 * 1024:
                    return {}
                name_raw = fh.read(n)
                if len(name_raw) != n:
                    return {}
                bone_names.append(name_raw.decode("utf-8", errors="replace"))

            raw = fh.read(8)
            if len(raw) != 8:
                return {}
            flag, payload_size = struct.unpack("<II", raw)
            if flag not in PACKAGING_FORMATS:
                return {}
            payload_offset = fh.tell()

            frame_count = 0
            fps = 0.0
            sparse_header = b""
            if flag in (0, 2):
                raw = fh.read(12)
                if len(raw) == 12:
                    frame_count, _bone_count_check, fps = struct.unpack("<IIf", raw)
            else:
                sparse_header = fh.read(28)

        file_size = os.path.getsize(source)
        actual_payload_size = max(0, file_size - payload_offset)
        info = {
            "source_path": source,
            "model_path": normalize_resource_path(model_path),
            "bone_names": bone_names,
            "package_flag": int(flag),
            "payload_size": int(payload_size),
            "actual_payload_size": int(actual_payload_size),
            "frame_count": int(frame_count),
            "fps": float(fps or 0.0),
            "prologue": bytes(prologue),
            "sparse_header": bytes(sparse_header),
        }

        # The source file is immutable authority.  Repair only source/template
        # metadata; do not overwrite the user's current manual export choice.
        action[PROP_SOURCE_PACKAGE_FLAG] = int(flag)
        action[PROP_SOURCE_MODEL_PATH] = info["model_path"]
        action[PROP_SOURCE_HAS_MODEL_REFERENCE] = bool(info["model_path"])
        action[PROP_SOURCE_FPS] = float(info["fps"])
        action[PROP_SOURCE_FRAME_COUNT] = int(info["frame_count"])
        action[PROP_BONE_ORDER_JSON] = json.dumps(bone_names, ensure_ascii=False)
        action[PROP_TEMPLATE_FLAG] = int(flag)
        action[PROP_PROLOGUE_HEX] = bytes(prologue).hex()
        action[PROP_RESERVED_U32] = int(payload_size) & 0xFFFFFFFF
        if sparse_header:
            action[PROP_SPARSE_HEADER_HEX] = bytes(sparse_header).hex()

        # If the mutable/current package metadata is missing or invalid, seed it
        # from the source.  Otherwise leave it alone; Automatic Packaging reads
        # PROP_SOURCE_PACKAGE_FLAG, not the last manual export format.
        try:
            current_flag = int(action.get(PROP_PACKAGE_FLAG, -1))
        except Exception:
            current_flag = -1
        if current_flag not in PACKAGING_FORMATS:
            pkg = packaging_info(flag)
            action[PROP_PACKAGE_FLAG] = int(flag)
            action[PROP_PACKAGE_ID] = pkg["id"] if pkg else "UNKNOWN"
            action[PROP_PACKAGE_NAME] = pkg["name"] if pkg else "Unknown"

        if not normalize_resource_path(action.get(PROP_MODEL_PATH, "")) and info["model_path"]:
            action[PROP_MODEL_PATH] = info["model_path"]
        return info
    except Exception:
        return {}


def source_model_path_from_action(action):
    """Recover the immutable model reference from the imported source file.

    This also repairs Actions imported with an older addon build that did not
    yet store PROP_SOURCE_MODEL_PATH separately.
    """
    if action is None:
        return ""
    value = normalize_resource_path(action.get(PROP_SOURCE_MODEL_PATH, ""))
    if value:
        return value
    source = str(action.get(PROP_SOURCE_PATH, "") or "")
    if not source or not os.path.isfile(source):
        return ""
    try:
        with open(source, "rb") as fh:
            if len(fh.read(27)) != 27:
                return ""
            raw_len = fh.read(4)
            if len(raw_len) != 4:
                return ""
            length = int.from_bytes(raw_len, "little")
            if length <= 0 or length > 16 * 1024 * 1024:
                return ""
            raw = fh.read(length)
            if len(raw) != length:
                return ""
        return normalize_resource_path(raw.decode("utf-8", errors="replace"))
    except Exception:
        return ""

def model_path_from_armature(armature, action=None):
    """Return the best known WoT model resource path for an armature."""
    if action is not None:
        value = normalize_resource_path(action.get(PROP_MODEL_PATH, ""))
        if value:
            return value
        # A previous export may intentionally disable Model Reference. Keep the
        # imported source path available as a fallback instead of destroying it.
        value = source_model_path_from_action(action)
        if value:
            return value

    if armature is None or getattr(armature, "type", None) != "ARMATURE":
        return ""

    # Standard raw-model import marker added by this animation rework.
    value = normalize_resource_path(armature.get(PROP_ARMATURE_MODEL_PATH, ""))
    if value:
        return value

    # Prefab DynamicModel importer already records the exact serialized path.
    value = normalize_resource_path(armature.get("wot_prefab_dynamic_model", ""))
    if value:
        return value

    # Tank N-panel import: master carries directory, child carries model filename.
    filename = str(armature.get("bw_export_filename", "") or "").strip()
    parent = getattr(armature, "parent", None)
    while parent is not None:
        base = normalize_resource_path(parent.get("bw_export_base_path", ""))
        if base and filename:
            return normalize_resource_path(base.rstrip("/") + "/" + filename + ".model")
        parent = getattr(parent, "parent", None)

    # Last chance for directly imported model files.
    source = str(armature.get(PROP_ARMATURE_MODEL_SOURCE, "") or "")
    logical, _origin = model_resource_path_from_filesystem(source)
    return logical


def action_resource_path(action):
    if action is None:
        return ""
    return normalize_resource_path(
        action.get(PROP_LAST_EXPORT_RESOURCE_PATH, "")
        or action.get(PROP_RESOURCE_PATH, "")
    )


def update_export_metadata(action, *, filepath, resource_path="", package_flag=None,
                           model_path="", write_model_reference=True):
    if action is None:
        return
    full = _absolute(filepath)
    action[PROP_LAST_EXPORT_PATH] = full

    logical = normalize_resource_path(resource_path)
    if not logical:
        logical, _origin = resource_path_from_filesystem(full)
    action[PROP_LAST_EXPORT_RESOURCE_PATH] = logical
    if logical:
        action[PROP_RESOURCE_PATH] = logical

    if package_flag is not None:
        info = packaging_info(package_flag)
        action[PROP_PACKAGE_FLAG] = int(package_flag)
        action[PROP_PACKAGE_ID] = info["id"] if info else "UNKNOWN"
        action[PROP_PACKAGE_NAME] = info["name"] if info else "Unknown"

    model = normalize_resource_path(model_path) if write_model_reference else ""
    action[PROP_MODEL_PATH] = model
    action[PROP_HAS_MODEL_REFERENCE] = bool(write_model_reference and model)
