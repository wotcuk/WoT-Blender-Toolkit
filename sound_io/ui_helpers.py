# -*- coding: utf-8 -*-
from .project import event_record, needs_bank_export, variants_from_record, selected_variant_index, load_project
from .decoder_bootstrap import decoder_status
from .converter_bootstrap import converter_status


def draw_sound_controls(layout, collection, event_name, emitter_uuid=''):
    rec = event_record(collection, event_name) if collection and event_name else None
    box = layout.box(); box.label(text='Wwise / Sound Bank', icon='SPEAKER')
    box.label(text='Emitter is the serialized prefab Sound3D GameObject above.', icon='LINKED')
    status=decoder_status()
    if status.get('ready'): box.label(text='WEM decoder: ready',icon='CHECKMARK')
    else:
        row=box.row(align=True); row.label(text='WEM decoder installs automatically when needed',icon='INFO'); row.operator('wot_sound.install_decoder',text='Install',icon='IMPORT')

    if rec:
        mode=rec.get('mode','?'); variants=variants_from_record(rec)
        if mode=='IMPORTED_BNK':
            authored=int(rec.get('authored_variant_count') or len(rec.get('preview_media_ids') or []) or 1)
            box.label(text='Original Wwise Event • %d authored variant(s)' % authored,icon='CHECKMARK')
            if rec.get('source_label'): box.label(text=rec['source_label'])
            box.label(text='Editing this Event in AUDIO/Sound Graph creates a custom BNK override.',icon='INFO')
        else:
            box.label(text='%s • %d variant(s)' % (mode,len(variants)),icon='CHECKMARK')
            if variants:
                idx=selected_variant_index(rec); name=variants[idx].get('name','Variant') if idx>=0 else 'Variant'
                box.label(text='Selected: %s' % name,icon='SOUND')

        # Event membership is owned by the Prefab Sound rows / Bank Graph.
        # Variant +/- is owned by the AUDIO editor. Keeping duplicate destructive
        # buttons here made Prefab, project and HIRC state drift apart.
        row=box.row(align=True)
        edit=row.operator('wot_sound.edit_audio',text='Open Audio / Event Graph',icon='SOUND'); edit.event_name=event_name; edit.collection_name=collection.name; edit.editor_scope='EVENT'; edit.emitter_uuid=str(emitter_uuid or '')

        row=box.row(align=True); preview=row.operator('wot_sound.preview_event',text='Preview Random Event',icon='PLAY'); preview.event_name=event_name; row.operator('wot_sound.stop',text='Stop',icon='PAUSE')
        reset=row.operator('wot_sound.reset_audio_edit',text='Reset Edits',icon='RECOVER_LAST'); reset.event_name=event_name
    else:
        row=box.row(align=True); op=row.operator('wot_sound.import_event',text='Find Existing Event'); op.event_name=event_name or ''
        direct=row.operator('wot_sound.import_direct',text='New Event From Audio'); direct.event_name=event_name or ''


def draw_export_controls(layout, collection):
    box=layout.box(); box.label(text='Sound Bank Export',icon='SPEAKER')
    pro=box.operator('wot_sound.edit_bank_graph',text='BANK GRAPH / PRO MODE',icon='NODETREE')
    pro.collection_name=collection.name if collection else ''
    box.label(text='Pro Mode edits the complete bank HIRC/event hierarchy; event buttons below open Normal Event Mode.',icon='INFO')
    if collection is not None:
        try:
            events=list((load_project(collection).get('events') or {}).keys())
        except Exception:
            events=[]
        if events:
            ebox=box.box(); ebox.label(text='WoT BNK Events (%d)' % len(events),icon='SOUND')
            for event_name in events:
                row=ebox.row(align=True); row.label(text=str(event_name))
                op=row.operator('wot_sound.edit_audio',text='',icon='SOUND')
                op.event_name=str(event_name); op.collection_name=collection.name; op.editor_scope='EVENT'; op.start_tab='HIRC'
                dele=row.operator('wot_sound.remove_project_event',text='',icon='TRASH')
                dele.event_name=str(event_name); dele.collection_name=collection.name
    box.prop(collection,'wot_sound_auto_import',text='Auto-import prefab Events'); box.prop(collection,'wot_sound_bundle_imported',text='Bundle untouched imported Events')
    output_row=box.row(align=True)
    output_row.prop(collection,'wot_sound_bank_output',text='BNK Output')
    picker=output_row.operator('wot_vfs.pick_path',text='',icon='FILE_FOLDER')
    picker.owner_type='COLLECTION';picker.owner_name=collection.name
    picker.property_name='wot_sound_bank_output';picker.filter_kind='SOUND';picker.vfs_purpose='EXPORT'
    row=box.row(align=True); row.enabled=bool(getattr(collection,'wot_sound_bank_output','')); row.operator('wot_sound.export_bank',text='Build BNK',icon='EXPORT')
    if needs_bank_export(collection) and not getattr(collection,'wot_sound_bank_output',''): box.label(text='Edited/new Events require a BNK output path before prefab export.',icon='ERROR')
    status=converter_status()
    if status.get('ready'): box.label(text='Universal converter fallback: ready',icon='CHECKMARK')
    else:
        row=box.row(align=True); row.label(text='Common formats use Blender; fallback installs on demand.',icon='INFO'); row.operator('wot_sound.install_converter',text='Install fallback',icon='IMPORT')
    box.label(text='Variant + accepts any audio file supported by Blender/FFmpeg/WEM decoder.',icon='FILE_SOUND')
    box.label(text='Prefab still stores only Event names; no BNK path is serialized into it.',icon='INFO')
