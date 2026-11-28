# -*- coding: utf-8 -*-
"""WoT Wwise sound input/output integration for the Blender addon."""
import bpy
from .operators import CLASSES, menu_export
from . import runtime, bank_editor
_registered=False

def register():
    global _registered
    if _registered: return
    bpy.types.Collection.wot_sound_project_json=bpy.props.StringProperty(name='Wwise Project JSON',default='')
    bpy.types.Collection.wot_sound_auto_import=bpy.props.BoolProperty(name='Auto Import Wwise Events',default=True)
    bpy.types.Collection.wot_sound_bundle_imported=bpy.props.BoolProperty(name='Bundle Imported Events',default=False)
    bpy.types.Collection.wot_sound_bank_output=bpy.props.StringProperty(name='Sound Bank Output',default='')
    for c in CLASSES: bpy.utils.register_class(c)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)
    runtime.register(); bank_editor.register(); _registered=True
    print('[WoT Sound IO] Wwise BNK/Event integration registered')

def unregister():
    global _registered
    if not _registered: return
    try: bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    except Exception: pass
    try: bank_editor.unregister()
    except Exception: pass
    runtime.unregister()
    for c in reversed(CLASSES):
        try: bpy.utils.unregister_class(c)
        except Exception: pass
    for n in ('wot_sound_project_json','wot_sound_auto_import','wot_sound_bundle_imported','wot_sound_bank_output'):
        try: delattr(bpy.types.Collection,n)
        except Exception: pass
    _registered=False
