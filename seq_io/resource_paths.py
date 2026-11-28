# -*- coding: utf-8 -*-
"""Translate physical VFS staging paths into persistent BigWorld resource IDs.

Safe to import outside Blender. The archive importer and Blender native picker
materialize assets into temporary directories; these directories are never
valid game resource identifiers.
"""
import os
import re

_TEMP_ROOTS = (
    r"/(?:wot_vfs_import_[^/]+|wot_vfs_tank_[^/]+|WoT_Addon_Temp)/",
)


def logical_resource(value):
    text = str(value or "").strip().replace("\\", "/")
    if not text:
        return ""
    for pattern in _TEMP_ROOTS:
        match = re.search(pattern, "/" + text.lstrip("/"), flags=re.I)
        if match:
            return text.lstrip("/")[match.end()-1:] if text.startswith("/") else ("/"+text.lstrip("/"))[match.end():]
    low = text.lower()
    for token in ("/res_mods/", "/mods/"):
        if token in low:
            parts = text[low.index(token) + len(token):].split("/")
            if len(parts) >= 2 and parts[0]:
                return "/".join(parts[1:])
    if "/res/" in low:
        return text[low.index("/res/") + 5:]
    if re.match(r"^[a-zA-Z]:/", text) or text.startswith("//") or text.startswith("/"):
        return ""  # cannot safely guess a VFS identity for a random desktop file
    parts = [p for p in text.split("/") if p and p != "."]
    if ".." in parts:
        return ""
    return "/".join(parts)


def safe_resource(value, fallback=""):
    logical = logical_resource(value)
    if logical:
        return logical
    return logical_resource(fallback)
