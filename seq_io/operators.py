# -*- coding: utf-8 -*-

import os
import bpy
from bpy_extras.io_utils import ImportHelper, ExportHelper

from .importer import load_bw_sequence
from .exporter import export_bw_sequence, dependency_original_available
from . import editor_structure as es


def _active_root(context):
    obj = getattr(context, "active_object", None)
    if obj is None:
        return None
    if bool(obj.get(es.PROP_SEQ_ROOT, False)):
        return obj
    return es.find_seq_root(obj)


def _route_items(kind):
    def items(self, context):
        out = [
            ('AUTO', 'Automatic', 'Create an organized dependency folder next to the exported .seq and update resource paths'),
            ('MANUAL', 'Manual', 'Export this dependency class to a directory you choose'),
        ]
        root = _active_root(context)
        if root is not None and dependency_original_available(root, kind):
            out.append(('ORIGINAL', 'Original', 'Write back to the existing writable res_mods source path'))
        return out
    return items


class WOT_OT_ImportSequence(bpy.types.Operator, ImportHelper):
    bl_idname = "import_scene.wot_sequence"
    bl_label = "Import BigWorld Sequence (.seq)"
    bl_options = {"PRESET", "UNDO"}

    filename_ext = ".seq"
    filter_glob: bpy.props.StringProperty(default="*.seq", options={"HIDDEN"})

    def execute(self, context):
        return load_bw_sequence(self.filepath)


class WOT_OT_ExportSequence(bpy.types.Operator, ExportHelper):
    bl_idname = "export_scene.wot_sequence"
    bl_label = "Export BigWorld Sequence (.seq)"
    bl_options = {"PRESET"}

    filename_ext = ".seq"
    filter_glob: bpy.props.StringProperty(default="*.seq", options={"HIDDEN"})

    seq_format: bpy.props.EnumProperty(
        name="SEQ Format",
        items=(
            ('PACKED', 'Packed', 'BigWorld packed XML; same .seq extension'),
            ('UNPACKED', 'Unpacked', 'Human-readable normal XML; same .seq extension'),
        ),
        default='UNPACKED',
    )

    export_anim_processed: bpy.props.BoolProperty(name="Export anim_processed", default=False)
    anim_route: bpy.props.EnumProperty(name="anim_processed Path", items=_route_items('ANIM'))
    anim_manual_dir: bpy.props.StringProperty(name="Manual anim_processed Folder")

    export_models: bpy.props.BoolProperty(name="Export Model", default=False)
    model_route: bpy.props.EnumProperty(name="Model Path", items=_route_items('MODEL'))
    model_manual_dir: bpy.props.StringProperty(name="Manual Model Folder")

    export_bnk: bpy.props.BoolProperty(name="Export BNK", default=False)
    bnk_route: bpy.props.EnumProperty(name="BNK Path", items=_route_items('BNK'))
    bnk_manual_dir: bpy.props.StringProperty(name="Manual BNK Folder")

    @classmethod
    def poll(cls, context):
        return _active_root(context) is not None

    def invoke(self, context, event):
        root = _active_root(context)
        if root is None:
            self.report({'ERROR'}, 'Select a WoT SEQ Root or one of its members')
            return {'CANCELLED'}
        # Original is the natural default when it is actually writable; when it
        # is not present in the dynamic enum, Automatic is selected as requested.
        self.anim_route = 'ORIGINAL' if dependency_original_available(root, 'ANIM') else 'AUTO'
        self.model_route = 'ORIGINAL' if dependency_original_available(root, 'MODEL') else 'AUTO'
        self.bnk_route = 'ORIGINAL' if dependency_original_available(root, 'BNK') else 'AUTO'
        src = str(root.get('wot_seq_source_file', '') or '')
        if src and os.path.isfile(src):
            self.filepath = src
        else:
            self.filepath = os.path.join(os.path.expanduser('~'), str(root.get(es.PROP_SEQ_NAME, root.name) or root.name) + '.seq')
        return ExportHelper.invoke(self, context, event)

    def draw(self, context):
        layout = self.layout
        root = _active_root(context)

        fmt = layout.box()
        fmt.label(text="SEQ XML Format", icon='FILE')
        fmt.prop(self, "seq_format", expand=True)
        fmt.label(text="Packed and Unpacked both use the .seq extension.", icon='INFO')

        if root is not None:
            box = layout.box()
            box.label(text="Resource: %s" % str(root.get(es.PROP_SEQ_NAME, root.name) or root.name), icon='ANIM')
            try:
                fps = float(context.scene.render.fps) / float(context.scene.render.fps_base or 1.0)
                start = float(root.get('wot_seq_start_frame', 0.0) or 0.0)
                end = float(root.get('wot_seq_end_frame', start) or start)
                box.label(text="Duration: %.6f s" % ((end-start)/fps if fps else 0.0))
            except Exception:
                pass

        dep = layout.box()
        dep.label(text="Dependencies", icon='PACKAGE')

        col = dep.column(align=True)
        col.prop(self, "export_anim_processed")
        if self.export_anim_processed:
            col.prop(self, "anim_route", expand=True)
            if self.anim_route == 'MANUAL':
                col.prop(self, 'anim_manual_dir', text='Folder')
            col.label(text="Automatic uses <seq>_anim and automatic package selection.", icon='INFO')

        dep.separator()
        col = dep.column(align=True)
        col.prop(self, "export_models")
        if self.export_models:
            col.prop(self, "model_route", expand=True)
            if self.model_route == 'MANUAL':
                col.prop(self, 'model_manual_dir', text='Folder')
            col.label(text="Automatic uses <seq>_model and the model exporter's automatic shader/vertex rules.", icon='INFO')

        dep.separator()
        col = dep.column(align=True)
        col.prop(self, "export_bnk")
        if self.export_bnk:
            col.prop(self, "bnk_route", expand=True)
            if self.bnk_route == 'MANUAL':
                col.prop(self, 'bnk_manual_dir', text='Folder')
            col.label(text="Sound Event tracks remain in .seq; this optionally rebuilds the editable Wwise bank.", icon='INFO')

        layout.label(text="New nested SEQ resources with no source file are automatically saved beside the parent.", icon='INFO')

    def execute(self, context):
        root = _active_root(context)
        if root is None:
            self.report({'ERROR'}, 'Select a WoT SEQ Root or one of its members')
            return {'CANCELLED'}
        try:
            path = export_bw_sequence(
                self.filepath,
                root=root,
                context=context,
                packed=(self.seq_format == 'PACKED'),
                export_anim=self.export_anim_processed,
                anim_route=self.anim_route,
                anim_manual_dir=self.anim_manual_dir,
                export_model=self.export_models,
                model_route=self.model_route,
                model_manual_dir=self.model_manual_dir,
                export_bnk=self.export_bnk,
                bnk_route=self.bnk_route,
                bnk_manual_dir=self.bnk_manual_dir,
            )
            self.report({'INFO'}, 'SEQ exported: %s' % path)
            return {'FINISHED'}
        except Exception as exc:
            import traceback
            traceback.print_exc()
            self.report({'ERROR'}, 'SEQ export failed: %s' % exc)
            return {'CANCELLED'}


CLASSES = (
    WOT_OT_ImportSequence,
    WOT_OT_ExportSequence,
)


def menu_import(self, context):
    self.layout.operator(
        WOT_OT_ImportSequence.bl_idname,
        text="BigWorld Sequence (.seq)",
        icon="ANIM",
    )


def menu_export(self, context):
    # Keep the File > Export entry visible at all times. The operator poll
    # greys it out unless a WoT SEQ root/member is the active selection.
    self.layout.operator(
        WOT_OT_ExportSequence.bl_idname,
        text="BigWorld Sequence (.seq)",
        icon="ANIM",
    )
