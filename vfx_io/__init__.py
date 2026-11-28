# -*- coding: utf-8 -*-
from __future__ import annotations
import os
import bpy
from bpy.app.handlers import persistent
from .operators import CLASSES, menu_import, menu_export
from . import particle_engine

_registered = False

@persistent
def auto_load_vfx_lib_handler(dummy):
    lib_path = os.path.join(os.path.dirname(__file__), 'vfx_lib.blend')
    if not os.path.isfile(lib_path):
        return
    try:
        with bpy.data.libraries.load(lib_path, link=False) as (data_from, data_to):
            groups_to_load = [ng for ng in data_from.node_groups if ng not in bpy.data.node_groups]
            if groups_to_load:
                data_to.node_groups = groups_to_load
    except Exception as exc:
        print('[WoT VFX/EFF] vfx_lib.blend load failed:', exc)

def _load_library_now():
    try:
        auto_load_vfx_lib_handler(None)
    except Exception:
        pass
    return None

def register():
    global _registered
    if _registered:
        return
    particle_engine.register()
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(menu_import)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)
    if auto_load_vfx_lib_handler not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(auto_load_vfx_lib_handler)
    try:
        bpy.app.timers.register(_load_library_now, first_interval=0.25)
    except Exception:
        pass
    _registered = True
    print('[WoT VFX/EFF] modern EFF parent + VFX pipeline registered')

def unregister():
    global _registered
    if not _registered:
        return
    try: bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    except Exception: pass
    try: bpy.types.TOPBAR_MT_file_import.remove(menu_import)
    except Exception: pass
    try:
        if auto_load_vfx_lib_handler in bpy.app.handlers.load_post:
            bpy.app.handlers.load_post.remove(auto_load_vfx_lib_handler)
    except Exception:
        pass
    for cls in reversed(CLASSES):
        try: bpy.utils.unregister_class(cls)
        except Exception: pass
    try: particle_engine.unregister()
    except Exception: pass
    _registered = False
    print('[WoT VFX/EFF] unregistered')
