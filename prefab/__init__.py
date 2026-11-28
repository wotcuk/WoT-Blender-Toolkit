# -*- coding: utf-8 -*-
"""WoT CGF prefab import/live editor integration."""
import bpy

from .operators import CLASSES as OPERATOR_CLASSES
from .ui import CLASSES as UI_CLASSES, menu_import, menu_export, menu_add
from . import resource, proxies, playback, scene_sync

_CLASSES = OPERATOR_CLASSES + UI_CLASSES
_registered = False


def register():
    global _registered
    if _registered:
        return

    # Resource metadata must exist before any importer/proxy code runs.
    resource.register()
    proxies.register()
    playback.register()
    scene_sync.register()

    for c in _CLASSES:
        bpy.utils.register_class(c)

    bpy.types.TOPBAR_MT_file_import.append(menu_import)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)
    bpy.types.VIEW3D_MT_add.append(menu_add)

    _registered = True
    print('[WoT Prefab v1.29] resource/object-graph + Wwise sound editor registered')


def unregister():
    global _registered
    if not _registered:
        return

    try:
        bpy.types.VIEW3D_MT_add.remove(menu_add)
    except Exception:
        pass
    try:
        bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    except Exception:
        pass
    try:
        bpy.types.TOPBAR_MT_file_import.remove(menu_import)
    except Exception:
        pass

    for c in reversed(_CLASSES):
        try:
            bpy.utils.unregister_class(c)
        except Exception:
            pass

    scene_sync.unregister()
    playback.unregister()
    proxies.unregister()
    resource.unregister()

    _registered = False
    print('[WoT Prefab v1.29] resource/object-graph + Wwise sound editor unregistered')
