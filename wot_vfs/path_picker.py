# -*- coding: utf-8 -*-
"""One native Blender folder button + the existing WoT VFS panel.

Never write a staged Windows pathname to persistent WoT RNA or .blend data.
The native file browser can show a read-only virtual directory via a temporary
empty folder skeleton; this module destroys the skeleton when the picker ends.
"""
import os
import bpy
from bpy.props import StringProperty, EnumProperty, BoolProperty

# Nested operator dialogs are not ID datablocks. Only this short-lived bridge
# keeps their *currently open* operator instance. No paths are stored here.
_DIALOG_OWNERS = {}


def draw_operator_path(layout, operator, prop, *, kind='ANY', directory=False, purpose='RESOURCE', text=None):
    """Show native source field alongside exactly one folder button.

    This is for Shift+A/invoke_props_dialog operator RNA fields. Parent operator
    lifetime is checked when file selection returns; a stale dialog is never
    silently written into a different Blender operator.
    """
    token = str(id(operator))
    if len(_DIALOG_OWNERS) > 32:
        _DIALOG_OWNERS.clear()
    _DIALOG_OWNERS[token] = operator
    row = layout.row(align=True)
    if text is None:
        row.prop(operator, prop)
    else:
        row.prop(operator, prop, text=text)
    pick = row.operator('wot_vfs.pick_path', text='', icon='FILE_FOLDER')
    pick.owner_type = 'DIALOG'
    pick.dialog_token = token
    pick.property_name = prop
    pick.filter_kind = kind
    pick.choose_directory = directory
    pick.vfs_purpose = purpose
    return row


def _logical_from_windows_path(index, path, directory=False):
    from .index import normal_path
    if not path:
        return ''
    physical = bpy.path.abspath(path)
    root = os.path.abspath(index.resmods_root)
    physical = os.path.abspath(physical)
    try:
        if os.path.commonpath((os.path.normcase(physical), os.path.normcase(root))) == os.path.normcase(root):
            return normal_path(os.path.relpath(physical, root).replace(os.sep, '/'))
    except (ValueError, OSError):
        pass
    return physical


def _owner_lookup(kind, name):
    lookup = {
        'OBJECT': bpy.data.objects,
        'SCENE': bpy.data.scenes,
        'COLLECTION': bpy.data.collections,
        'MATERIAL': bpy.data.materials,
    }.get(kind)
    return lookup.get(name) if lookup is not None else None


class WOTVFS_OT_PickPath(bpy.types.Operator):
    bl_idname = 'wot_vfs.pick_path'
    bl_label = 'Browse WoT Resource Path'
    bl_description = 'Choose with the Blender file browser or its WoT File System button'
    bl_options = {'INTERNAL'}

    filepath: StringProperty(name='Path', subtype='FILE_PATH')
    directory: StringProperty(name='Directory', subtype='DIR_PATH', options={'HIDDEN'})
    filename: StringProperty(name='Filename', options={'HIDDEN'})
    owner_type: EnumProperty(items=[(k,k,'') for k in
                        ('OBJECT','SCENE','COLLECTION','MATERIAL','TEXTURE','CURVE_TRACK','DIALOG')],
                        options={'HIDDEN', 'SKIP_SAVE'})
    owner_name: StringProperty(options={'HIDDEN'})
    property_name: StringProperty(options={'HIDDEN'})
    dialog_token: StringProperty(options={'HIDDEN'})
    choose_directory: BoolProperty(default=False, options={'HIDDEN'})
    filter_kind: EnumProperty(items=[(k,k,'') for k in
        ('ANY','TEXTURE','MODEL','PREFAB','SEQ','VFX','ANIM','SOUND','CTREE','SHADER')],
        default='ANY', options={'HIDDEN', 'SKIP_SAVE'})
    vfs_purpose: EnumProperty(items=[('RESOURCE','Resource path',''),('EXPORT','Export target','')],default='RESOURCE', options={'HIDDEN', 'SKIP_SAVE'})
    # Used by .track-folder selectors: preserve the filename inside new folder.
    append_filename: StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        base = ''
        if self.owner_type == 'TEXTURE':
            material = bpy.data.materials.get(self.owner_name)
            if material:
                for p in material.wot_visual_properties:
                    if p.property_name == self.property_name and p.prop_type == 'TEXTURE':
                        base = str(p.imported_path or '')
                        break
        elif self.owner_type == 'CURVE_TRACK':
            obj = bpy.data.objects.get(self.owner_name)
            if obj:
                base = str(obj.wot_segment_track.track_resource or '')
        elif self.owner_type == 'DIALOG':
            owner = _DIALOG_OWNERS.get(self.dialog_token)
            if owner:
                base = str(getattr(owner, self.property_name, '') or '')
        else:
            owner = _owner_lookup(self.owner_type, self.owner_name)
            if owner:
                key = self.property_name
                base = str(owner.get(key[1:-1].strip('"\''), '') if key.startswith('[') else getattr(owner, key, '') or '')
        base = str(base or '').strip()
        # An existing SET FROM BLENDER field is explicitly a directory target.
        # Set this BEFORE opening Blender's native browser, so the same picker
        # semantics apply both to Windows and the VFS bridge.
        from .picker_specs import is_set_from_blender
        if is_set_from_blender(base):
            self.choose_directory = True
            self.vfs_purpose = 'EXPORT'
            base = ''
        if os.path.isabs(base) or (len(base) > 2 and base[1] == ':'):
            start = bpy.path.abspath(base)
            if self.choose_directory:
                self.directory = start if os.path.isdir(start) else os.path.dirname(start)
                self.filepath = os.path.join(self.directory, 'SET_FROM_BLENDER')
            else:
                self.filepath = start
        else:
            self.directory = bpy.path.abspath('//')
            self.filepath = os.path.join(self.directory, 'SET_FROM_BLENDER')
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        from . import _index, import_session
        try:
            index = _index(context)
            physical = bpy.path.abspath(self.filepath or self.directory)
            staged_file = import_session.stage_for_path(physical)
            staged_folder = import_session.virtual_folder_picker_path(physical)
            if staged_file is not None:
                logical = staged_file[1]
            elif staged_folder is not None:
                # A VFS folder is a directory selection, not a new resource
                # filename.  Never append the native Blender filename field
                # (which may be SET_FROM_BLENDER, empty, or user-supplied).
                logical = staged_folder
            else:
                selected = physical
                if self.choose_directory:
                    selected = physical if os.path.isdir(physical) else os.path.dirname(physical)
                logical = _logical_from_windows_path(index, selected)
            if self.append_filename and self.choose_directory:
                logical = logical.rstrip('/\\') + '/' + self.append_filename if logical else self.append_filename
            if self.owner_type == 'TEXTURE':
                material = bpy.data.materials.get(self.owner_name)
                if material is None:
                    raise RuntimeError('Material no longer exists')
                item = next((p for p in material.wot_visual_properties
                    if p.property_name == self.property_name and p.prop_type == 'TEXTURE'), None)
                if item is None:
                    raise RuntimeError('Texture property no longer exists')
                # A chosen DDS is an input texture, not an output directory.
                # Read its source format and load Image into the existing node.
                if logical.lower().endswith('.dds'):
                    from .material_texture import assign_texture
                    assign_texture(material, self.property_name, logical, context)
                else:
                    item.imported_path = logical
            elif self.owner_type == 'CURVE_TRACK':
                obj = bpy.data.objects.get(self.owner_name)
                if obj is None:
                    raise RuntimeError('Track no longer exists')
                obj.wot_segment_track.track_resource = logical
                chassis = None
                try:
                    from ..segmented_chassis import data as track_data
                    chassis = track_data.find_chassis(obj)
                except Exception:
                    pass
                if chassis:
                    chassis['wot_segment_xml_dirty'] = True
            elif self.owner_type == 'DIALOG':
                owner = _DIALOG_OWNERS.get(self.dialog_token)
                if owner is None:
                    raise RuntimeError('Original dialog is no longer open')
                setattr(owner, self.property_name, logical)
            else:
                owner = _owner_lookup(self.owner_type, self.owner_name)
                if owner is None:
                    raise RuntimeError('Original Blender object no longer exists')
                key = self.property_name
                if key.startswith('['):
                    owner[key[1:-1].strip('"\'')] = logical
                else:
                    setattr(owner, key, logical)
            # Only a confirmed export destination may be created in res_mods.
            if self.vfs_purpose == 'EXPORT' and not os.path.isabs(logical):
                parent = logical if self.choose_directory else logical.rpartition('/')[0]
                index.make_directory(parent)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        finally:
            import_session.cleanup_folder_pickers()
            import_session.discard_other_stages(None)

    def cancel(self, context):
        from . import import_session
        import_session.cleanup_folder_pickers()
        import_session.discard_other_stages(None)


def register():
    bpy.utils.register_class(WOTVFS_OT_PickPath)


def unregister():
    _DIALOG_OWNERS.clear()
    bpy.utils.unregister_class(WOTVFS_OT_PickPath)



def export_target_path(logical_or_windows, context=None):
    """Only for actual export execution: resolve logical WoT paths to res_mods.

    Preserve the user's native Windows paths verbatim, including Blender //.
    """
    from .index import normal_path
    raw = str(logical_or_windows or '').strip()
    if not raw:
        return ''
    if os.path.isabs(raw) or raw.startswith('//') or (len(raw)>2 and raw[1] == ':'):
        return bpy.path.abspath(raw)
    from . import _index
    return _index(context or bpy.context).target_in_res_mods(normal_path(raw))


from contextlib import contextmanager

@contextmanager
def resource_as_windows_path(path, context):
    """Stage a virtual input only while a legacy filesystem-based loader runs."""
    from . import _index, import_session
    raw = str(path or '').strip()
    if not raw or os.path.isfile(bpy.path.abspath(raw)):
        yield bpy.path.abspath(raw) if raw else ''
        return
    from .index import normal_path
    if os.path.isabs(raw) or raw.startswith('//') or (len(raw) > 2 and raw[1] == ':'):
        yield bpy.path.abspath(raw)
        return
    index = _index(context)
    logical = normal_path(raw)
    if index.lookup(logical) is None:
        yield raw
        return
    staged = import_session.stage_input(index, logical)
    try:
        yield staged
    finally:
        import_session.discard_stage(staged)
