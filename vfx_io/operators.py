# -*- coding: utf-8 -*-
from __future__ import annotations
import os
import tempfile
import shutil
import traceback
import subprocess
from pathlib import Path
import bpy
from bpy_extras.io_utils import ImportHelper

from . import core_vfx_unpacker, core_vfx_packer
from .import_bw_vfx import load_vfx_pipeline
from .export_bw_vfx import export_vfx_pipeline
from .eff_io import import_eff, collect_entries, entries_to_links, write_eff
from .resource_resolver import (
    get_game_path, resmods_info_for_path, resource_path_from_filesystem,
    target_for_resource, plan_child_vfx_export, logical_vfx_path,
    physical_with_format,
)

VFX_EXPORT_FORMATS = [
    ('VFXBIN', 'Compiled Binary (.vfxbin)', 'Compiled VFX binary'),
    ('VFX', 'XML Source (.vfx)', 'Editable VFX XML source'),
    ('MEMORY', 'Write Game Memory', 'Use the existing memory export path'),
]
EFF_EXPORT_FORMATS = [
    ('EFFBIN', 'Compiled Binary (.effbin)', 'Modern Influx parent binary'),
    ('EFF', 'XML Source (.eff)', 'Canonical editable EFF source'),
]
CHILD_VFX_FORMATS = [
    ('VFXBIN', 'Compiled VFX (.vfxbin)', 'Export child VFX as compiled binary'),
    ('VFX', 'Source VFX (.vfx)', 'Export child VFX as XML source'),
]

def addon_root_name():
    return __package__.split('.')[0]

def _prefs(context):
    addon = context.preferences.addons.get(addon_root_name())
    return addon.preferences if addon else None

def _mark_vfx_root(root, source_path, logical_resource_path='', origin_info=None, display_format=''):
    if root is None:
        return root
    root['wot_vfx_root'] = True
    root['wot_vfx_source_path'] = os.path.abspath(source_path) if source_path else ''
    fmt = display_format or ('VFXBIN' if str(source_path).lower().endswith('.vfxbin') else 'VFX')
    root['wot_vfx_source_format'] = fmt
    if logical_resource_path:
        root['wot_vfx_resource_path'] = logical_vfx_path(logical_resource_path)
    if origin_info:
        root['wot_vfx_origin'] = origin_info.get('origin', '')
        if origin_info.get('package'):
            root['wot_vfx_package'] = origin_info['package']
        if origin_info.get('resmods_version'):
            root['wot_vfx_resmods_version'] = origin_info['resmods_version']
    return root

def load_vfx_file(context, filepath, parent=None, logical_resource_path=None, origin_info=None, passive=False):
    filepath = os.path.abspath(filepath)
    low = filepath.lower()
    original_format = 'VFXBIN' if low.endswith('.vfxbin') else 'VFX'
    xml_path = filepath
    if original_format == 'VFXBIN':
        temp_root = Path(tempfile.gettempdir()) / 'WoT_Addon_Temp' / 'vfx_unpacked' / str(abs(hash(filepath)))
        temp_root.mkdir(parents=True, exist_ok=True)
        isolated_bin = temp_root / os.path.basename(filepath)
        shutil.copy2(filepath, isolated_bin)
        xml_path = str(temp_root / (Path(filepath).stem + '.vfx'))
        core_vfx_unpacker.unpack_single_vfxbin(str(isolated_bin), xml_path)

    logical = logical_resource_path
    if not logical:
        logical, _ = resource_path_from_filesystem(context, filepath)
    display_name = os.path.basename(filepath)
    root = load_vfx_pipeline(
        xml_path,
        parent_obj=parent,
        display_name=display_name,
        source_info={
            'source_path': filepath,
            'source_format': original_format,
            'resource_path': logical,
            'origin': (origin_info or {}).get('origin', 'filesystem'),
            'package': (origin_info or {}).get('package', ''),
        },
        passive=bool(passive),
    )
    root = _mark_vfx_root(root, filepath, logical, origin_info, original_format)
    if root is not None and passive:
        root['wot_vfx_prefab_passive'] = True
    return root


def _walk_objects(root):
    stack = [root]
    seen = set()
    while stack:
        obj = stack.pop()
        if obj is None or obj.as_pointer() in seen:
            continue
        seen.add(obj.as_pointer())
        yield obj
        stack.extend(list(obj.children))

def _materials_using_image(root):
    out = {}
    for obj in _walk_objects(root):
        data = getattr(obj, 'data', None)
        for mat in getattr(data, 'materials', []) if data is not None else []:
            nt = getattr(mat, 'node_tree', None)
            if nt is None: continue
            for node in nt.nodes:
                image = getattr(node, 'image', None)
                if image is not None:
                    out.setdefault(image, set()).add(mat)
    return out

def _texture_export_target(context, vfx_target, image):
    auto = bool(image.get('wot_vfx_texture_auto_path', True))
    custom = str(image.get('wot_vfx_texture_export_path', '') or '')
    if not auto and custom:
        return os.path.abspath(bpy.path.abspath(custom))
    base = os.path.splitext(os.path.basename(vfx_target))[0] + '_textures'
    return os.path.join(os.path.dirname(os.path.abspath(vfx_target)), base, image.name + '.dds')

def _write_image_dds(context, image, target):
    os.makedirs(os.path.dirname(target), exist_ok=True)
    src = bpy.path.abspath(image.filepath or '')
    ext = os.path.splitext(src)[1].lower()
    fmt = str(image.get('wot_vfx_texture_format', 'KEEP_DDS' if ext == '.dds' else 'BC3')).upper()
    if ext == '.dds' and os.path.isfile(src) and fmt in {'KEEP_DDS','KEEP','DDS'}:
        if os.path.abspath(src) != os.path.abspath(target):
            shutil.copy2(src, target)
        return target
    temp_dir = Path(tempfile.gettempdir()) / 'WoT_Addon_Temp' / 'texture_export'
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_png = temp_dir / (str(abs(hash(image.name))) + '.png')
    old_path = image.filepath_raw
    old_fmt = image.file_format
    try:
        image.filepath_raw = str(temp_png)
        image.file_format = 'PNG'
        image.save()
    finally:
        image.filepath_raw = old_path
        image.file_format = old_fmt
    texconv = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'texconv.exe')
    if not os.path.isfile(texconv):
        raise RuntimeError('texconv.exe not found for selected non-DDS VFX texture')
    dds_fmt = {'BC1':'BC1_UNORM','BC3':'BC3_UNORM','BC5':'BC5_UNORM','BC7':'BC7_UNORM'}.get(fmt, 'BC3_UNORM')
    cmd = [texconv, '-y', '-f', dds_fmt, '-o', os.path.dirname(target), str(temp_png)]
    cp = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    generated = os.path.join(os.path.dirname(target), temp_png.stem + '.DDS')
    if not os.path.isfile(generated):
        generated = os.path.join(os.path.dirname(target), temp_png.stem + '.dds')
    if cp.returncode != 0 or not os.path.isfile(generated):
        raise RuntimeError('texconv failed: ' + (cp.stdout or '')[-600:])
    if os.path.abspath(generated) != os.path.abspath(target):
        os.replace(generated, target)
    return target

def export_selected_vfx_textures(context, root_obj, vfx_target):
    mats_by_image = _materials_using_image(root_obj)
    count = 0
    game = get_game_path(context)
    rm = resmods_info_for_path(game, vfx_target)
    for image, mats in mats_by_image.items():
        if not bool(image.get('wot_vfx_export_texture', False)):
            continue
        target = _texture_export_target(context, vfx_target, image)
        _write_image_dds(context, image, target)
        serialized = target.replace('\\','/')
        if rm:
            try:
                serialized = os.path.relpath(target, rm['version_root']).replace('\\','/')
            except Exception:
                pass
        for mat in mats:
            mat['particle.ch_fn_texture'] = serialized
        image['wot_vfx_last_export_path'] = target
        count += 1
    return count

def export_vfx_object(context, root_obj, filepath, export_format):
    filepath = os.path.abspath(filepath)
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    export_selected_vfx_textures(context, root_obj, filepath)
    if export_format == 'VFX':
        target = physical_with_format(filepath, 'VFX')
        export_vfx_pipeline(root_obj, target)
        return target
    if export_format == 'VFXBIN':
        target = physical_with_format(filepath, 'VFXBIN')
        prefs = _prefs(context)
        if prefs and getattr(prefs, 'wot_use_jit_compiler', False):
            from .export_bw_vfxbin import export_vfxbin_pipeline
            export_vfxbin_pipeline(context, root_obj, target)
        else:
            temp_xml = os.path.splitext(target)[0] + '_temp.vfx'
            try:
                export_vfx_pipeline(root_obj, temp_xml)
                core_vfx_packer.pack_vfx_to_vfxbin(temp_xml, target)
            finally:
                try:
                    if os.path.isfile(temp_xml): os.remove(temp_xml)
                except Exception:
                    pass
        return target
    raise ValueError('Unsupported VFX export format: ' + str(export_format))

class Import_EffFile(bpy.types.Operator, ImportHelper):
    bl_idname = 'import_model.bweff'
    bl_label = 'Import EFF Parent'
    bl_options = {'UNDO'}
    filename_ext = '.eff;.effbin'
    filter_glob: bpy.props.StringProperty(default='*.eff;*.effbin', options={'HIDDEN'})

    def execute(self, context):
        try:
            import_eff(context, str(self.filepath), load_vfx_file)
            self.report({'INFO'}, 'EFF parent + child VFX imported')
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, 'EFF import failed: %s' % exc)
            return {'CANCELLED'}

class Import_VfxFile(bpy.types.Operator, ImportHelper):
    bl_idname = 'import_model.bw_vfx_new'
    bl_label = 'Import VFX'
    bl_options = {'UNDO'}
    filename_ext = '.vfx;.vfxbin'
    filter_glob: bpy.props.StringProperty(default='*.vfx;*.vfxbin', options={'HIDDEN'})

    def execute(self, context):
        try:
            load_vfx_file(context, str(self.filepath))
            self.report({'INFO'}, 'VFX imported')
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, 'VFX import failed: %s' % exc)
            return {'CANCELLED'}

class EXPORT_OT_scan_wot_memory(bpy.types.Operator):
    bl_idname = 'export_model.scan_wot_memory'
    bl_label = 'Scan and Find in Memory'
    bl_options = {'REGISTER'}

    def execute(self, context):
        prefs = _prefs(context)
        target_file = getattr(prefs, 'wot_mem_target_file', '') if prefs else ''
        if not target_file or not os.path.exists(target_file):
            self.report({'ERROR'}, 'Select a target .vfxbin in addon preferences first')
            return {'CANCELLED'}
        try:
            from .export_bw_memory import scan_vfxbin_in_memory
            address, pid, max_size = scan_vfxbin_in_memory(target_file)
            if not address:
                self.report({'WARNING'}, 'VFXBIN not found in game memory')
                return {'CANCELLED'}
            context.scene['wot_mem_address_str'] = str(address)
            context.scene['wot_mem_pid'] = pid
            context.scene['wot_mem_max_size'] = max_size
            self.report({'INFO'}, 'Found at %s' % hex(address))
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, 'Memory scan failed: %s' % exc)
            return {'CANCELLED'}

class Export_VfxFile(bpy.types.Operator):
    bl_idname = 'export_model.bw_vfx_new'
    bl_label = 'Export VFX / VFXBIN'
    bl_options = {'REGISTER'}

    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.vfx;*.vfxbin', options={'HIDDEN'})
    export_format: bpy.props.EnumProperty(name='Export Format', items=VFX_EXPORT_FORMATS, default='VFXBIN')
    auto_target: bpy.props.BoolProperty(default=False, options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not obj or obj.type != 'EMPTY':
            return False
        # Explicit marker is authoritative. Root_* fallback preserves already
        # imported VFX scenes created by the previous addon version.
        return bool(obj.get('wot_vfx_root')) or (
            obj.name.startswith('Root_') and not obj.get('wot_eff_root')
        )

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'export_format')
        if self.auto_target and self.export_format != 'MEMORY':
            layout.label(text='Auto target: ' + self.filepath, icon='FILE_FOLDER')
        if self.export_format == 'MEMORY':
            prefs = _prefs(context)
            box = layout.box()
            box.label(text='Live memory export', icon='MEMORY')
            box.label(text=os.path.basename(getattr(prefs, 'wot_mem_target_file', '') or 'No target selected'))
            box.operator(EXPORT_OT_scan_wot_memory.bl_idname, icon='VIEWZOOM')

    def invoke(self, context, event):
        obj = context.active_object
        self.export_format = 'VFXBIN'
        self.auto_target = False
        source = str(obj.get('wot_vfx_source_path', ''))
        game = get_game_path(context)
        rm = resmods_info_for_path(game, source) if source else None
        logical = str(obj.get('wot_vfx_resource_path', ''))
        if rm:
            self.export_format = str(obj.get('wot_vfx_source_format', 'VFXBIN'))
            self.filepath = source
            self.auto_target = True
            return context.window_manager.invoke_props_dialog(self, width=620)
        if logical:
            auto = target_for_resource(context, logical, 'VFXBIN')
            if auto:
                self.filepath = auto
                self.auto_target = True
                return context.window_manager.invoke_props_dialog(self, width=620)
        base = os.path.splitext(obj.name)[0] or 'effect'
        self.filepath = os.path.join(os.path.expanduser('~'), base + '.vfxbin')
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def check(self, context):
        if self.export_format == 'MEMORY' or not self.filepath:
            return False
        desired = '.vfxbin' if self.export_format == 'VFXBIN' else '.vfx'
        low = self.filepath.lower()
        if low.endswith('.vfxbin'):
            base = self.filepath[:-7]
        elif low.endswith('.vfx'):
            base = self.filepath[:-4]
        else:
            base = self.filepath
        new = base + desired
        if new != self.filepath:
            self.filepath = new
            return True
        return False

    def execute(self, context):
        root_obj = context.active_object
        if self.export_format == 'MEMORY':
            scn = context.scene
            addr = int(scn.get('wot_mem_address_str', '0') or 0)
            if not addr:
                self.report({'ERROR'}, 'Scan the VFXBIN in game memory first')
                return {'CANCELLED'}
            prefs = _prefs(context)
            try:
                from .export_bw_memory import export_memory_pipeline
                temp_target = os.path.join(tempfile.gettempdir(), 'wot_vfx_memory_export.vfxbin')
                export_memory_pipeline(
                    context, root_obj, temp_target,
                    scn.get('wot_mem_pid', 0), addr, scn.get('wot_mem_max_size', 0),
                    getattr(prefs, 'wot_mem_target_file', ''),
                )
                self.report({'INFO'}, 'VFX written to game memory')
                return {'FINISHED'}
            except Exception as exc:
                traceback.print_exc()
                self.report({'ERROR'}, 'Memory export failed: %s' % exc)
                return {'CANCELLED'}
        try:
            target = export_vfx_object(context, root_obj, self.filepath, self.export_format)
            logical, in_rm = resource_path_from_filesystem(context, target)
            root_obj['wot_vfx_source_path'] = target
            root_obj['wot_vfx_source_format'] = self.export_format
            root_obj['wot_vfx_resource_path'] = logical
            root_obj['wot_vfx_origin'] = 'resmods' if in_rm else 'filesystem'
            self.report({'INFO'}, 'VFX exported: %s' % target)
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, 'VFX export failed: %s' % exc)
            return {'CANCELLED'}

class Export_EffFile(bpy.types.Operator):
    bl_idname = 'export_model.bw_eff_new'
    bl_label = 'Export EFF / EFFBIN'
    bl_options = {'REGISTER'}

    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.eff;*.effbin', options={'HIDDEN'})
    export_format: bpy.props.EnumProperty(name='EFF Format', items=EFF_EXPORT_FORMATS, default='EFFBIN')
    export_vfx: bpy.props.BoolProperty(name='Export child VFX files', default=True)
    vfx_format: bpy.props.EnumProperty(name='Child VFX Format', items=CHILD_VFX_FORMATS, default='VFXBIN')
    quick_target: bpy.props.BoolProperty(default=False, options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return bool(obj and obj.type == 'EMPTY' and obj.get('wot_eff_root'))

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'export_format')
        layout.prop(self, 'export_vfx')
        if self.export_vfx:
            layout.prop(self, 'vfx_format')
        if self.quick_target:
            layout.separator()
            layout.label(text='Quick res_mods target:', icon='FILE_FOLDER')
            layout.label(text=self.filepath)

    def invoke(self, context, event):
        root = context.active_object
        self.export_format = 'EFFBIN'
        self.vfx_format = 'VFXBIN'
        self.export_vfx = True
        self.quick_target = False
        source = str(root.get('wot_eff_source_path', ''))
        game = get_game_path(context)
        rm = resmods_info_for_path(game, source) if source else None
        if rm:
            self.export_format = str(root.get('wot_eff_source_format', 'EFFBIN'))
            self.filepath = source
            self.quick_target = True
            return context.window_manager.invoke_props_dialog(self, width=650)

        name = root.name
        if name.lower().endswith('.effbin'):
            name = name[:-7]
        elif name.lower().endswith('.eff'):
            name = name[:-4]
        self.filepath = os.path.join(os.path.expanduser('~'), name + '.effbin')
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def check(self, context):
        if not self.filepath:
            return False
        desired = '.effbin' if self.export_format == 'EFFBIN' else '.eff'
        low = self.filepath.lower()
        if low.endswith('.effbin'):
            base = self.filepath[:-7]
        elif low.endswith('.eff'):
            base = self.filepath[:-4]
        else:
            base = self.filepath
        new = base + desired
        if new != self.filepath:
            self.filepath = new
            return True
        return False

    def execute(self, context):
        eff_root = context.active_object
        try:
            target = os.path.abspath(self.filepath)
            target = os.path.splitext(target)[0] + ('.effbin' if self.export_format == 'EFFBIN' else '.eff')
            os.makedirs(os.path.dirname(target), exist_ok=True)
            entries = collect_entries(eff_root)
            exported_vfx = 0

            if self.export_vfx:
                # Export every represented VFX branch. Its logical path is then
                # rewritten according to the EFF destination rules.
                for item in entries:
                    for role in ('forward', 'deferred'):
                        vfx_root = item.get(role + '_vfx')
                        branch = item.get(role + '_branch')
                        entry_node = item.get(role + '_node')
                        old_logical = item.get(role + '_path', '')
                        if vfx_root is None:
                            continue
                        physical, logical = plan_child_vfx_export(
                            context, target, old_logical, vfx_root.name, self.vfx_format
                        )
                        export_vfx_object(context, vfx_root, physical, self.vfx_format)
                        exported_vfx += 1
                        item[role + '_path'] = logical
                        # A content branch may contain several VFX files, so
                        # resource paths belong to the indexed VFX entry, not to
                        # the shared content_deferred/content_forward container.
                        if entry_node is not None:
                            entry_node['wot_eff_vfx_resource_path'] = logical
                        vfx_root['wot_vfx_source_path'] = physical
                        vfx_root['wot_vfx_source_format'] = self.vfx_format
                        vfx_root['wot_vfx_resource_path'] = logical
                        vfx_root['wot_vfx_origin'] = 'resmods' if resmods_info_for_path(get_game_path(context), physical) else 'filesystem'

            links = entries_to_links(entries)
            write_eff(target, self.export_format, links)

            eff_root['wot_eff_source_path'] = target
            eff_root['wot_eff_source_format'] = self.export_format
            rm = resmods_info_for_path(get_game_path(context), target)
            eff_root['wot_eff_origin'] = 'resmods' if rm else 'filesystem'
            if rm:
                eff_root['wot_eff_resource_path'] = rm.get('resource_path', '')
                eff_root['wot_eff_resmods_version'] = rm.get('version', '')
            eff_root.name = os.path.basename(target)
            self.report({'INFO'}, 'EFF exported: %s%s' % (
                target,
                ' | child VFX: %d' % exported_vfx if self.export_vfx else '',
            ))
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, 'EFF export failed: %s' % exc)
            return {'CANCELLED'}

CLASSES = (
    Import_EffFile,
    Import_VfxFile,
    EXPORT_OT_scan_wot_memory,
    Export_VfxFile,
    Export_EffFile,
)

def menu_import(self, context):
    self.layout.operator(Import_EffFile.bl_idname, text='BigWorld Effect Parent (.eff / .effbin)')
    self.layout.operator(Import_VfxFile.bl_idname, text='BigWorld VFX (.vfx / .vfxbin)')

def menu_export(self, context):
    self.layout.operator(Export_EffFile.bl_idname, text='BigWorld Effect Parent (.eff / .effbin)')
    self.layout.operator(Export_VfxFile.bl_idname, text='BigWorld VFX (.vfx / .vfxbin / memory)')
