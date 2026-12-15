# -*- coding: utf-8 -*-
import os
import json
import traceback

import bpy
from bpy_extras.io_utils import ImportHelper, ExportHelper

from .prefab_bridge import (
    import_event, add_direct_event, append_variant, remove_variant,
    ensure_editable_variants, emitter_objects_for_event, export_prefab_sound_banks,
)
from .project import event_record, load_project, save_project, variants_from_record
from .runtime import play_event, stop_all
from .decoder_bootstrap import install_decoder
from .converter_bootstrap import install_ffmpeg
from .waveform_editor import WOT_SOUND_OT_edit_audio
from .hirc_editor import CLASSES as HIRC_EDITOR_CLASSES


def _root_col(context):
    try:
        from ..prefab.resource import root_from_object, resource_from_object
        root = root_from_object(context.active_object)
        return root, resource_from_object(root) if root else None
    except Exception:
        return None, None


def _collection(context, name=''):
    if name:
        col = bpy.data.collections.get(name)
        if col is not None:
            return col
    return _root_col(context)[1]


def _u32(value):
    """Normalize any Wwise/HIRC identifier to its real uint32 value."""
    return int(value or 0) & 0xFFFFFFFF


def _u32_as_blender_i32(value):
    """Losslessly carry a uint32 through Blender's signed IntProperty."""
    value = _u32(value)
    return value if value <= 0x7FFFFFFF else value - 0x100000000


def _reopen_editor(event_name, collection_name, editor_scope='EVENT', target_hirc_id=0, resume_token=''):
    def cb():
        try:
            for win in bpy.context.window_manager.windows:
                for area in win.screen.areas:
                    if area.type != 'VIEW_3D':
                        continue
                    region = next((r for r in area.regions if r.type == 'WINDOW'), None)
                    if region is None:
                        continue
                    with bpy.context.temp_override(window=win, area=area, region=region, space_data=area.spaces.active):
                        bpy.ops.wot_sound.edit_audio(
                            'INVOKE_DEFAULT',
                            event_name=event_name,
                            collection_name=collection_name,
                            editor_scope=editor_scope,
                            initial_audio_target_hirc_id=_u32_as_blender_i32(target_hirc_id),
                            resume_token=resume_token,
                        )
                    return None
        except Exception:
            traceback.print_exc()
        return None
    bpy.app.timers.register(cb, first_interval=0.10)


class WOT_SOUND_OT_import_event(bpy.types.Operator):
    bl_idname='wot_sound.import_event'; bl_label='Import Wwise Event'; bl_options={'REGISTER','UNDO'}
    event_name:bpy.props.StringProperty(name='Event')
    source_bnk:bpy.props.StringProperty(name='Source BNK (optional)')
    def invoke(self,context,event): return context.window_manager.invoke_props_dialog(self,width=520)
    def draw(self,context):
        self.layout.prop(self,'event_name'); from ..wot_vfs.path_picker import draw_operator_path; draw_operator_path(self.layout,self,'source_bnk',kind='SOUND'); self.layout.label(text='Leave BNK empty to search WoT audioww banks automatically.',icon='INFO')
    def execute(self,context):
        try:
            from ..wot_vfs.path_picker import resource_as_windows_path
            with resource_as_windows_path(self.source_bnk, context) as bank_path:
                import_event(_root_col(context)[1], self.event_name, context, bank_path)
            self.report({'INFO'},'Event imported: '+self.event_name); return {'FINISHED'}
        except Exception as exc: self.report({'ERROR'},str(exc)); return {'CANCELLED'}


class WOT_SOUND_OT_import_direct(bpy.types.Operator,ImportHelper):
    bl_idname='wot_sound.import_direct'; bl_label='Import Audio as New Event'; bl_options={'REGISTER','UNDO'}
    filter_glob:bpy.props.StringProperty(default='*.*',options={'HIDDEN'})
    event_name:bpy.props.StringProperty(name='New Event')
    def execute(self,context):
        name=(self.event_name or ('mod_'+os.path.splitext(os.path.basename(self.filepath))[0])).strip()
        try: add_direct_event(_root_col(context)[1],name,self.filepath); self.report({'INFO'},'Audio Event added: '+name); return {'FINISHED'}
        except Exception as exc: self.report({'ERROR'},str(exc)); return {'CANCELLED'}


class WOT_SOUND_OT_add_variant(bpy.types.Operator,ImportHelper):
    bl_idname='wot_sound.add_variant'; bl_label='Add Audio Variant'; bl_options={'REGISTER','UNDO'}
    filter_glob:bpy.props.StringProperty(default='*.*',options={'HIDDEN'})
    event_name:bpy.props.StringProperty(options={'HIDDEN'})
    collection_name:bpy.props.StringProperty(options={'HIDDEN'})
    reopen_editor:bpy.props.BoolProperty(default=False,options={'HIDDEN'})
    target_hirc_id:bpy.props.IntProperty(default=0,options={'HIDDEN'})
    staged_record_json:bpy.props.StringProperty(default='',options={'HIDDEN'})
    def execute(self,context):
        col=_collection(context,self.collection_name)
        if col is None: self.report({'ERROR'},'Prefab sound collection not found'); return {'CANCELLED'}
        try:
            staged=None
            if self.staged_record_json:
                try: staged=json.loads(self.staged_record_json)
                except Exception: staged=None
            target_hirc_id = _u32(self.target_hirc_id)
            rec=append_variant(col,self.event_name,self.filepath,target_hirc_id,staged); self.collection_name=col.name
            self.report({'INFO'},'Variant %d added: %s' % (len(variants_from_record(rec)),os.path.basename(self.filepath)))
            if self.reopen_editor: _reopen_editor(self.event_name,col.name,'EVENT',target_hirc_id)
            return {'FINISHED'}
        except Exception as exc: traceback.print_exc(); self.report({'ERROR'},str(exc)); return {'CANCELLED'}


class WOT_SOUND_OT_replace_audio(bpy.types.Operator,ImportHelper):
    bl_idname='wot_sound.replace_audio'; bl_label='Replace Audio (keep Sound)'
    filter_glob:bpy.props.StringProperty(default='*.*',options={'HIDDEN'})
    resume_token:bpy.props.StringProperty(default='',options={'HIDDEN'})

    def _resume(self):
        from .waveform_editor import _REPLACE_SESSIONS
        session=_REPLACE_SESSIONS.get(self.resume_token)
        if session:
            _reopen_editor(session['event'],session['collection'],'EVENT',session['target'],self.resume_token)

    def execute(self,context):
        from .waveform_editor import _REPLACE_SESSIONS
        from .media_replace import replace_record_audio
        from .audio_convert import prepare_audio_source
        session=_REPLACE_SESSIONS.get(self.resume_token)
        if not session:return {'CANCELLED'}
        try:
            prepared=prepare_audio_source(self.filepath,allow_install=True)
            replace_record_audio(session['record'],session['sid'],prepared)
            self.report({'INFO'},'Audio replaced; APPLY to save. Sound and graph unchanged.')
            result={'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc));result={'CANCELLED'}
        self._resume()
        return result

    def cancel(self,context):
        self._resume()


class WOT_SOUND_OT_remove_variant(bpy.types.Operator):
    bl_idname='wot_sound.remove_variant'; bl_label='Remove Selected Audio Variant'; bl_options={'REGISTER','UNDO'}
    event_name:bpy.props.StringProperty(options={'HIDDEN'})
    collection_name:bpy.props.StringProperty(options={'HIDDEN'})
    def execute(self,context):
        col=_collection(context,self.collection_name)
        try: rec=remove_variant(col,self.event_name); self.report({'INFO'},'Variant removed; %d remain' % len(variants_from_record(rec))); return {'FINISHED'}
        except Exception as exc: self.report({'ERROR'},str(exc)); return {'CANCELLED'}


class WOT_SOUND_OT_make_editable(bpy.types.Operator):
    bl_idname='wot_sound.make_editable'; bl_label='Make Original Event Editable'; bl_options={'REGISTER','UNDO'}
    event_name:bpy.props.StringProperty(options={'HIDDEN'})
    def execute(self,context):
        col=_root_col(context)[1]
        try:
            rec=ensure_editable_variants(col,self.event_name); self.report({'INFO'},'%d original variant(s) ready for editing' % len(variants_from_record(rec))); return {'FINISHED'}
        except Exception as exc: self.report({'ERROR'},str(exc)); return {'CANCELLED'}



class WOT_SOUND_OT_edit_bank_graph(bpy.types.Operator):
    bl_idname='wot_sound.edit_bank_graph'; bl_label='Wwise Bank Graph / Pro Mode'; bl_options={'REGISTER','BLOCKING'}
    collection_name:bpy.props.StringProperty(options={'HIDDEN'})
    def execute(self,context):
        col=_collection(context,self.collection_name)
        if col is None:
            self.report({'ERROR'},'Prefab sound collection not found'); return {'CANCELLED'}
        events=list(load_project(col).get('events',{}).keys())
        event_name=events[0] if events else ''
        try:
            bpy.ops.wot_sound.edit_audio('INVOKE_DEFAULT',event_name=event_name,collection_name=col.name,editor_scope='BANK',start_tab='HIRC')
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc(); self.report({'ERROR'},str(exc)); return {'CANCELLED'}


class WOT_SOUND_OT_preview_event(bpy.types.Operator):
    bl_idname='wot_sound.preview_event'; bl_label='Preview Wwise Event'
    event_name:bpy.props.StringProperty()
    def execute(self,context):
        root,col=_root_col(context)
        try:
            location=None
            if root is not None:
                emitters=emitter_objects_for_event(root,self.event_name)
                if emitters: location=emitters[0].matrix_world.translation.copy()
            play_event(col,self.event_name,location); return {'FINISHED'}
        except Exception as exc: traceback.print_exc(); self.report({'ERROR'},str(exc)); return {'CANCELLED'}


class WOT_SOUND_OT_stop(bpy.types.Operator):
    bl_idname='wot_sound.stop'; bl_label='Stop Wwise Preview'
    def execute(self,context): stop_all(); return {'FINISHED'}


class WOT_SOUND_OT_install_decoder(bpy.types.Operator):
    bl_idname='wot_sound.install_decoder'; bl_label='Install / Repair WEM Decoder'
    force:bpy.props.BoolProperty(default=False,options={'HIDDEN'})
    def execute(self,context):
        try: p=install_decoder(force=bool(self.force)); self.report({'INFO'},'WEM decoder ready: '+p); return {'FINISHED'}
        except Exception as exc: self.report({'ERROR'},str(exc)); return {'CANCELLED'}


class WOT_SOUND_OT_install_converter(bpy.types.Operator):
    bl_idname='wot_sound.install_converter'; bl_label='Install / Repair Universal Audio Converter'
    force:bpy.props.BoolProperty(default=False,options={'HIDDEN'})
    def execute(self,context):
        try: p=install_ffmpeg(force=bool(self.force)); self.report({'INFO'},'Converter ready: '+p); return {'FINISHED'}
        except Exception as exc: self.report({'ERROR'},str(exc)); return {'CANCELLED'}


class WOT_SOUND_OT_reset_audio_edit(bpy.types.Operator):
    bl_idname='wot_sound.reset_audio_edit'; bl_label='Reset All Variant Edits'; bl_options={'REGISTER','UNDO'}
    event_name:bpy.props.StringProperty(options={'HIDDEN'})
    def execute(self,context):
        col=_root_col(context)[1]
        try:
            rec=ensure_editable_variants(col,self.event_name); variants=variants_from_record(rec)
            for v in variants: v['audio_edit']={}
            project=load_project(col); stored=dict(project['events'][self.event_name]); stored['variants']=variants; project['events'][self.event_name]=stored; save_project(col,project); return {'FINISHED'}
        except Exception as exc: self.report({'ERROR'},str(exc)); return {'CANCELLED'}


class WOT_SOUND_OT_remove_project_event(bpy.types.Operator):
    bl_idname='wot_sound.remove_project_event'
    bl_label='Delete Wwise Event'
    bl_description='Delete this Event from the Blender sound project and remove its prefab Sound3D/Sequence references'
    bl_options={'REGISTER','UNDO'}

    event_name:bpy.props.StringProperty(options={'HIDDEN'})
    collection_name:bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self,context,event):
        return context.window_manager.invoke_confirm(self,event)

    def execute(self,context):
        event_name=str(self.event_name or '').strip()
        col=_collection(context,self.collection_name)
        if col is None:
            self.report({'ERROR'},'Prefab sound collection not found')
            return {'CANCELLED'}
        if not event_name:
            self.report({'ERROR'},'Event name is empty')
            return {'CANCELLED'}

        try:
            root=None
            try:
                from ..prefab.resource import root_object
                root=root_object(col)
            except Exception:
                root=None

            if root is not None:
                from ..prefab.editor import delete_sound_event_everywhere
                delete_sound_event_everywhere(root,event_name,remove_project=True)
            else:
                from .project import remove_event
                remove_event(col,event_name)

            self.report({'INFO'},'Wwise Event deleted: '+event_name)
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}


def _report_bank_export(operator, root, col, context, path):
    path = str(path or '').strip()
    if not path:
        operator.report({'ERROR'}, 'Set Sound Bank Output first')
        return {'CANCELLED'}
    try:
        from ..wot_vfs.path_picker import export_target_path
        path = export_target_path(path, context)
        batch = export_prefab_sound_banks(root, context, path)
        results = batch.get('results', [])
        if not results:
            operator.report({'INFO'}, 'No changed/new sound Events require BNK output')
        else:
            operator.report(
                {'INFO'},
                'BNK export: %d file(s), %d source override(s)' % (
                    len(results), batch.get('source_override_count', 0)
                )
            )
        for result in results:
            print('[WoT Sound IO] %s -> %s' % (result.get('role'), result.get('path')))
            if result.get('audio_mods_xml'):
                print('[WoT Sound IO] AUDIO_MODS_XML -> %s%s' % (
                    result.get('audio_mods_xml'),
                    ' (updated)' if result.get('audio_mods_xml_changed') else ' (already registered)'
                ))
        return {'FINISHED'}
    except Exception as exc:
        traceback.print_exc()
        operator.report({'ERROR'}, str(exc))
        return {'CANCELLED'}


class WOT_SOUND_OT_export_bank_file(bpy.types.Operator, ExportHelper):
    """File > Export entry for a prefab-owned Wwise sound project."""
    bl_idname = 'export_scene.wot_sound_bank'
    bl_label = 'Export WoT Wwise Sound Bank (.bnk)'
    bl_options = set()

    filename_ext = '.bnk'
    filter_glob: bpy.props.StringProperty(default='*.bnk', options={'HIDDEN'})
    collection_name: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        root, col = _root_col(context)
        if root is None or col is None:
            return False
        try:
            return bool((load_project(col).get('events') or {}))
        except Exception:
            return False

    def invoke(self, context, event):
        root, col = _root_col(context)
        if root is None or col is None:
            self.report({'ERROR'}, 'Select an object from a WoT prefab with a sound project')
            return {'CANCELLED'}
        self.collection_name = col.name

        configured = str(getattr(col, 'wot_sound_bank_output', '') or '').strip()
        if configured:
            self.filepath = configured
        else:
            base = str(col.name or 'wot_blender_custom')
            if base.lower().endswith('.prefab'):
                base = base[:-7]
            self.filepath = base + '.bnk'
        return ExportHelper.invoke(self, context, event)

    def execute(self, context):
        col = _collection(context, self.collection_name)
        if col is None:
            self.report({'ERROR'}, 'Prefab sound collection not found')
            return {'CANCELLED'}
        try:
            from ..prefab.resource import root_object
            root = root_object(col)
        except Exception:
            root = None
        if root is None:
            self.report({'ERROR'}, 'Prefab sound root not found')
            return {'CANCELLED'}

        path = str(self.filepath or '').strip()
        if not path:
            self.report({'ERROR'}, 'Choose a BNK output path')
            return {'CANCELLED'}
        col.wot_sound_bank_output = path
        return _report_bank_export(self, root, col, context, path)


class WOT_SOUND_OT_export_bank(bpy.types.Operator):
    bl_idname='wot_sound.export_bank'; bl_label='Build Sound Bank'
    def execute(self,context):
        root,col=_root_col(context)
        path=str(getattr(col,'wot_sound_bank_output','') or '').strip() if col is not None else ''
        return _report_bank_export(self,root,col,context,path)


CLASSES=(
    WOT_SOUND_OT_import_event,WOT_SOUND_OT_import_direct,WOT_SOUND_OT_add_variant,WOT_SOUND_OT_replace_audio,WOT_SOUND_OT_remove_variant,WOT_SOUND_OT_make_editable,
    WOT_SOUND_OT_remove_project_event,WOT_SOUND_OT_edit_audio,WOT_SOUND_OT_edit_bank_graph,WOT_SOUND_OT_reset_audio_edit,WOT_SOUND_OT_preview_event,WOT_SOUND_OT_stop,
    WOT_SOUND_OT_install_decoder,WOT_SOUND_OT_install_converter,WOT_SOUND_OT_export_bank_file,WOT_SOUND_OT_export_bank,
) + HIRC_EDITOR_CLASSES


def menu_export(self, context):
    # Always present in File > Export. poll() greys it out when the active
    # selection is not a prefab-owned Wwise sound project.
    self.layout.operator(
        WOT_SOUND_OT_export_bank_file.bl_idname,
        text='WoT Wwise Sound Bank (.bnk)',
        icon='SPEAKER',
    )
