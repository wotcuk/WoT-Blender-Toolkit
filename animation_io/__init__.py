# -*- coding: utf-8 -*-

import bpy

from .importer import load_bw_animation
from .operators import CLASSES, menu_export, menu_import

_registered = False


def register():
    global _registered
    if _registered:
        return
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(menu_import)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)
    _registered = True


def unregister():
    global _registered
    if not _registered:
        return
    try:
        bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    except Exception:
        pass
    try:
        bpy.types.TOPBAR_MT_file_import.remove(menu_import)
    except Exception:
        pass
    for cls in reversed(CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    _registered = False


__all__ = ["load_bw_animation", "register", "unregister"]
