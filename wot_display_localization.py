# -*- coding: utf-8 -*-
"""Lazy World of Tanks display-name localization for the Blender UI.

This module deliberately sits at the presentation boundary. Callers keep the
native WoT ids/keys untouched and ask for translated labels only while Blender
is building a visible UI row / enum list.
"""

from __future__ import annotations

import gettext
import os
import re
import unicodedata
import zipfile
from io import BytesIO
from xml.etree import ElementTree as ET


# WoT's British vehicle text domain is named ``gb_vehicles`` although the
# item_defs directory / addon nation id is ``uk``.
_NATION_TEXT_DOMAIN = {
    "uk": "gb_vehicles",
}

_domain_cache = {}
_text_cache = {}

# (game_root, nation, tank_id, modelsSet) -> localization key (or "" when absent).
# This cache is intentionally populated only from the skin enum draw path.
_style_key_cache = {}

# (game_root, nation) -> tuple(package member names)
_style_member_cache = {}

_STYLE_ROOT = "scripts/item_defs/customization/styles/"


def clear_cache():
    """Forget loaded catalogs and lazily discovered style mappings."""
    _domain_cache.clear()
    _text_cache.clear()
    _style_key_cache.clear()
    _style_member_cache.clear()


def vehicle_localization_key(nation, internal_name):
    """Build the key WoT uses for vehicle/module display names."""
    nation = str(nation or "").strip().lower()
    internal_name = str(internal_name or "").strip()
    if not nation or not internal_name:
        return ""
    domain = _NATION_TEXT_DOMAIN.get(nation, "%s_vehicles" % nation)
    return "#%s:%s" % (domain, internal_name)


def _normal_game_root(game_path):
    return os.path.normcase(
        os.path.abspath(os.path.expanduser(str(game_path or "")))
    )


def _catalog_path(game_path, domain):
    if not game_path or not domain:
        return ""

    game_path = os.path.abspath(os.path.expanduser(str(game_path)))
    domain = str(domain).strip()

    # Current clients use res/text/lc_messages. Keep LC_MESSAGES as a harmless
    # compatibility fallback for older clients/mod layouts.
    for folder in ("lc_messages", "LC_MESSAGES"):
        path = os.path.join(game_path, "res", "text", folder, domain + ".mo")
        if os.path.isfile(path):
            return path
    return ""


def _translator(game_path, domain):
    root = _normal_game_root(game_path)
    cache_key = (root, str(domain or ""))
    if cache_key in _domain_cache:
        return _domain_cache[cache_key]

    result = None
    path = _catalog_path(game_path, domain)
    if path:
        try:
            with open(path, "rb") as stream:
                result = gettext.GNUTranslations(stream)
        except Exception as exc:
            # UI localization must never be able to break the importer panel.
            print("[WoT UI Localization] Could not read %s: %s" % (path, exc))
            result = None

    _domain_cache[cache_key] = result
    return result


# A localization key is not itself a display label. Do not restrict labels
# to ASCII/Latin: the installed client can use any Unicode script.
_KEY_PATTERN = re.compile(r"^#?[A-Za-z0-9_.-]+:.+$")


def _looks_like_mojibake(value):
    # Detect common UTF-8-as-Latin-1/Windows-1252 corruption only when an
    # actual UTF-8 decoding of the suspicious bytes succeeds. Do not attempt
    # to guess the original language or display a guessed repaired string.
    for encoding in ("latin-1", "cp1252"):
        for start, char in enumerate(value):
            try:
                first = char.encode(encoding)
            except UnicodeError:
                continue
            if len(first) != 1:
                continue
            lead = first[0]
            width = (2 if 0xC2 <= lead <= 0xDF else
                     3 if 0xE0 <= lead <= 0xEF else
                     4 if 0xF0 <= lead <= 0xF4 else 0)
            if not width or start + width > len(value):
                continue
            fragment = value[start:start + width]
            try:
                fixed = fragment.encode(encoding).decode("utf-8", errors="strict")
            except UnicodeError:
                continue
            if fixed != fragment:
                return True
    return False


def _valid_display_label(value):
    if not isinstance(value, str) or not value.strip():
        return False
    if "\ufffd" in value or _looks_like_mojibake(value):
        return False
    # Invalid controls, surrogates and private-use glyphs are not labels.
    # Keep valid format characters such as ZWJ/ZWNJ used by some languages.
    if any(unicodedata.category(c) in {"Cc", "Cs", "Co"} for c in value):
        return False
    if not any(not c.isspace() and unicodedata.category(c) not in {"Cf", "Mn", "Me"}
               for c in value):
        return False
    if _KEY_PATTERN.fullmatch(value.strip()) and value.strip().startswith("#"):
        return False
    if re.fullmatch(r"[?\u25a1\u25a0]+", value.strip()):
        return False
    return True


def resolve_key(game_path, localization_key, fallback=""):
    """Resolve a WoT ``#domain:msgid`` key using the installed client text.

    Missing keys/catalogs are intentionally silent and return *fallback*. The
    resolved result is cached, so repeated Blender draw calls are dictionary
    lookups after the first visible occurrence.
    """
    raw_key = str(localization_key or "").strip()
    fallback = str(fallback or "")
    if not raw_key:
        return fallback

    if raw_key.startswith("#"):
        raw_key = raw_key[1:]
    if ":" not in raw_key:
        return fallback or raw_key

    domain, msgid = raw_key.split(":", 1)
    domain = domain.strip()
    msgid = msgid.strip()
    if not domain or not msgid:
        return fallback or msgid

    root = _normal_game_root(game_path)
    cache_key = (root, domain, msgid)
    cached = _text_cache.get(cache_key)
    if cached is not None:
        return cached or fallback or msgid

    tr = _translator(game_path, domain)
    translated = ""
    if tr is not None:
        try:
            value = tr.gettext(msgid)
            if (_valid_display_label(value) and
                    value.strip() not in (msgid, raw_key, "#" + raw_key)):
                translated = value.strip()
        except Exception:
            translated = ""

    _text_cache[cache_key] = translated
    return translated or fallback or msgid


def resolve_vehicle_label(game_path, nation, internal_name, localization_key=""):
    """Resolve a vehicle/chassis/turret/gun label without changing its id."""
    internal_name = str(internal_name or "")
    key = str(localization_key or "").strip()
    if key and not key.startswith("#") and not _KEY_PATTERN.fullmatch(key):
        # Some XML definitions already contain a literal native userString.
        # Keep it when it is real text; otherwise use the actual module ID.
        return key if _valid_display_label(key) else internal_name
    if not key:
        key = vehicle_localization_key(nation, internal_name)
    return resolve_key(game_path, key, internal_name)


def _local_style_files(game_path, nation):
    """Return unpacked customization style XMLs for one nation, if present."""
    root = os.path.join(
        os.path.abspath(os.path.expanduser(str(game_path or ""))),
        "res", "scripts", "item_defs", "customization", "styles",
    )
    nation = str(nation or "").strip().lower()
    result = []

    aggregate = os.path.join(root, nation + ".xml")
    if os.path.isfile(aggregate):
        result.append(aggregate)

    nation_dir = os.path.join(root, nation)
    if os.path.isdir(nation_dir):
        try:
            for dirpath, _dirnames, filenames in os.walk(nation_dir):
                for filename in filenames:
                    if filename.lower().endswith(".xml"):
                        result.append(os.path.join(dirpath, filename))
        except OSError:
            pass

    return result


def _package_style_members(game_path, nation):
    """List relevant style XML members once; contents stay lazy."""
    game_root = _normal_game_root(game_path)
    nation = str(nation or "").strip().lower()
    cache_key = (game_root, nation)
    cached = _style_member_cache.get(cache_key)
    if cached is not None:
        return cached

    result = []
    scripts_pkg = os.path.join(game_root, "res", "packages", "scripts.pkg")
    if os.path.isfile(scripts_pkg) and nation:
        aggregate = _STYLE_ROOT + nation + ".xml"
        nation_prefix = _STYLE_ROOT + nation + "/"
        try:
            with zipfile.ZipFile(scripts_pkg, "r") as archive:
                for name in archive.namelist():
                    normalized = name.replace("\\", "/")
                    normalized_low = normalized.lower()
                    if not normalized_low.endswith(".xml"):
                        continue
                    if (normalized_low == aggregate.lower() or
                            normalized_low.startswith(nation_prefix.lower())):
                        result.append(name)
        except Exception as exc:
            print("[WoT UI Localization] Could not inspect styles in scripts.pkg: %s" % exc)

    result = tuple(result)
    _style_member_cache[cache_key] = result
    return result


def _source_priority(name, targets):
    """Read likely per-style files first, aggregate nation XML second."""
    low = str(name or "").replace("\\", "/").lower()
    base = low.rsplit("/", 1)[-1]
    for skin_id in targets:
        if str(skin_id).lower() in base:
            return 0
    if base.endswith(".xml") and "/styles/" in low and base.count("_") == 0:
        return 1
    return 2


def _parse_style_xml(raw_data):
    if not raw_data:
        return None
    try:
        if raw_data.lstrip().startswith(b"<"):
            return ET.fromstring(raw_data)

        # Packed BigWorld XML. Import lazily so ordinary vehicle/module label
        # drawing does not pull any extra parser work into the UI path.
        from .common.XmlUnpacker import XmlUnpacker
        return XmlUnpacker().read(BytesIO(raw_data))
    except Exception:
        return None


def _direct_child_text(node, wanted_tag):
    wanted_tag = str(wanted_tag).lower()
    for child in list(node):
        tag = str(child.tag).rsplit("}", 1)[-1].lower()
        if tag == wanted_tag:
            return (child.text or "").strip()
    return ""


def _style_vehicle_filter_allows(style_node, parent_map, tank_id):
    """Return False only when a containing itemGroup explicitly excludes tank."""
    tank_id = str(tank_id or "").strip()
    if not tank_id:
        return True

    node = style_node
    while node is not None:
        tag = str(node.tag).rsplit("}", 1)[-1].lower()
        if tag == "itemgroup":
            vehicles_text = ""
            for child in node.iter():
                child_tag = str(child.tag).rsplit("}", 1)[-1].lower()
                if child_tag == "vehicles":
                    vehicles_text = (child.text or "").strip()
                    if vehicles_text:
                        break
            if not vehicles_text:
                return True
            vehicle_ids = set()
            for token in vehicles_text.replace(",", " ").split():
                token = token.strip()
                if token:
                    vehicle_ids.add(token.split(":", 1)[-1])
            return tank_id in vehicle_ids
        node = parent_map.get(node)
    return True


def _extract_style_keys(root, targets, tank_id=""):
    """Extract modelsSet -> userString from a parsed WoT style definition."""
    if root is None or not targets:
        return {}

    targets = set(str(value) for value in targets)
    found = {}
    parent_map = {
        child: parent
        for parent in root.iter()
        for child in list(parent)
    }

    # Normal WoT schema:
    #   <style>
    #     <modelsSet>GB100_Manticore_BXI_3DSt</modelsSet>
    #     <userString>#vehicle_customization:special_style/...</userString>
    #   </style>
    for node in root.iter():
        tag = str(node.tag).rsplit("}", 1)[-1].lower()
        if tag != "style":
            continue
        models_set = _direct_child_text(node, "modelsSet")
        if models_set not in targets:
            continue
        if not _style_vehicle_filter_allows(node, parent_map, tank_id):
            continue
        user_string = _direct_child_text(node, "userString")
        if user_string.startswith("#") and ":" in user_string:
            found[models_set] = user_string

    # Compatibility fallback for old/grouped definitions where modelsSet can
    # sit on itemGroup and the group contains one style carrying userString.
    missing = targets.difference(found)
    if missing:
        for group in root.iter():
            tag = str(group.tag).rsplit("}", 1)[-1].lower()
            if tag != "itemgroup":
                continue
            models_set = _direct_child_text(group, "modelsSet")
            if models_set not in missing:
                continue
            style_children = [
                child for child in list(group)
                if str(child.tag).rsplit("}", 1)[-1].lower() == "style"
            ]
            if len(style_children) == 1:
                style_node = style_children[0]
                if not _style_vehicle_filter_allows(style_node, parent_map, tank_id):
                    continue
                user_string = _direct_child_text(style_node, "userString")
                if user_string.startswith("#") and ":" in user_string:
                    found[models_set] = user_string

    return found

def _raw_mentions_any(raw_data, targets):
    # Packed BigWorld XML keeps string payloads as UTF-8, so this inexpensive
    # filter avoids parsing unrelated style files.
    for skin_id in targets:
        try:
            if str(skin_id).encode("utf-8") in raw_data:
                return True
        except Exception:
            continue
    return False


def _discover_style_keys(game_path, nation, skin_ids, tank_id=""):
    """Lazily map the requested modelsSet ids to WoT style localization keys."""
    game_root = _normal_game_root(game_path)
    nation = str(nation or "").strip().lower()
    tank_id = str(tank_id or "").strip()
    requested = [str(value) for value in skin_ids if value and value != "default"]
    if not requested:
        return {}

    result = {}
    unresolved = set()
    for skin_id in requested:
        cache_key = (game_root, nation, tank_id, skin_id)
        if cache_key in _style_key_cache:
            key = _style_key_cache[cache_key]
            if key:
                result[skin_id] = key
        else:
            unresolved.add(skin_id)

    if not unresolved:
        return result

    # 1) Unpacked client tree, when available.
    local_files = _local_style_files(game_root, nation)
    local_files.sort(key=lambda path: _source_priority(path, unresolved))
    for path in local_files:
        if not unresolved:
            break
        try:
            with open(path, "rb") as stream:
                raw_data = stream.read()
        except OSError:
            continue
        if not _raw_mentions_any(raw_data, unresolved):
            continue
        found = _extract_style_keys(_parse_style_xml(raw_data), unresolved, tank_id)
        if found:
            result.update(found)
            unresolved.difference_update(found)

    # 2) Normal installed client: styles live inside res/packages/scripts.pkg.
    if unresolved:
        scripts_pkg = os.path.join(game_root, "res", "packages", "scripts.pkg")
        members = list(_package_style_members(game_root, nation))
        members.sort(key=lambda name: _source_priority(name, unresolved))
        if os.path.isfile(scripts_pkg) and members:
            try:
                with zipfile.ZipFile(scripts_pkg, "r") as archive:
                    for member in members:
                        if not unresolved:
                            break
                        try:
                            raw_data = archive.read(member)
                        except Exception:
                            continue
                        if not _raw_mentions_any(raw_data, unresolved):
                            continue
                        found = _extract_style_keys(_parse_style_xml(raw_data), unresolved, tank_id)
                        if found:
                            result.update(found)
                            unresolved.difference_update(found)
            except Exception as exc:
                print("[WoT UI Localization] Could not read customization styles: %s" % exc)

    # Cache both hits and misses. A Blender redraw must never rescan scripts.pkg.
    for skin_id in requested:
        cache_key = (game_root, nation, tank_id, skin_id)
        _style_key_cache[cache_key] = result.get(skin_id, "")

    return result


def resolve_skin_labels(game_path, nation, skin_ids, tank_id=""):
    """Resolve the current tank's model-set IDs to localized 3D-style names.

    Only the few skin entries requested by the current Blender enum are looked
    up. Native Enum identifiers remain the original modelsSet strings.
    """
    skin_ids = [str(value or "") for value in skin_ids]
    labels = {}
    unresolved = []

    for skin_id in skin_ids:
        if not skin_id:
            labels[skin_id] = skin_id
            continue
        if skin_id == "default":
            labels[skin_id] = "Default"
            continue

        # Cheap compatibility path: a few clients/mod packs may provide an
        # exact key named after the modelsSet itself.
        direct = resolve_key(
            game_path,
            "#vehicle_customization:%s" % skin_id,
            skin_id,
        )
        if direct != skin_id:
            labels[skin_id] = direct
        else:
            unresolved.append(skin_id)

    if unresolved:
        style_keys = _discover_style_keys(game_path, nation, unresolved, tank_id)
        for skin_id in unresolved:
            localization_key = style_keys.get(skin_id, "")
            if localization_key:
                labels[skin_id] = resolve_key(
                    game_path,
                    localization_key,
                    skin_id,
                )
            else:
                labels[skin_id] = skin_id

    return labels


def resolve_skin_label(game_path, skin_id, nation="", tank_id=""):
    """Compatibility wrapper for callers resolving one skin at a time."""
    skin_id = str(skin_id or "")
    return resolve_skin_labels(game_path, nation, [skin_id], tank_id).get(skin_id, skin_id)
