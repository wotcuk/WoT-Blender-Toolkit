# -*- coding: utf-8 -*-

import bpy

from .importer import load_bw_sequence
from .operators import CLASSES, menu_import, menu_export
from . import editor_structure

_registered = False


def register():
    global _registered
    if _registered:
        return
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(menu_import)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)
    editor_structure.register()
    _registered = True


def unregister():
    global _registered
    if not _registered:
        return
    try:
        editor_structure.unregister()
    except Exception:
        pass
    try:
        bpy.types.TOPBAR_MT_file_import.remove(menu_import)
    except Exception:
        pass
    try:
        bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    except Exception:
        pass
    for cls in reversed(CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    _registered = False


__all__ = ["load_bw_sequence", "register", "unregister", "editor_structure"]
