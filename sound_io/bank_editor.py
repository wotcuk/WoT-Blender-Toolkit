# -*- coding: utf-8 -*-
"""Standalone Wwise .bnk resource editor for WoT Blender Tool.

A bank is represented by a Blender Collection with one root Empty.  Event HIRC
objects are child Empties.  Audio editing reuses the existing waveform/variant
editor and sound project JSON stored on the Collection.
"""
import os
import traceback
from pathlib import Path

import bpy
from bpy_extras.io_utils import ExportHelper, ImportHelper

from .bank_builder import build_bank
from .bank_scanner import _file_locator, resolve_event_names
from .prefab_bridge import add_empty_direct_event, game_path, make_import_record_by_id
from .project import PROP_PROJECT, empty_project, load_project, save_project, variants_from_record
from .wwise_offline_core import Bank, fnv1_32

_ROOT_TAG = 'wot_bnk_root'
_EVENT_TAG = 'wot_bnk_event'


def is_bank_collection(col):
    try:
        return bool(col and getattr(col, 'wot_bnk_is_resource', False))
    except Exception:
        return False


def bank_collection_from_object(obj):
    cur = obj
    seen = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        try:
            for col in cur.users_collection:
                if is_bank_collection(col):
                    return col
        except Exception:
            pass
        cur = getattr(cur, 'parent', None)
    return None


def bank_root(col):
    if not is_bank_collection(col):
        return None
    for obj in col.objects:
        try:
            if bool(obj.get(_ROOT_TAG, False)):
                return obj
        except Exception:
            pass
    return None


def bank_root_from_object(obj):
    col = bank_collection_from_object(obj)
    return bank_root(col) if col else None


def bank_context(context):
    obj = getattr(context, 'active_object', None)
    col = bank_collection_from_object(obj)
    return (bank_root(col), col) if col else (None, None)


def event_name_from_object(obj):
    try:
        if obj and bool(obj.get(_EVENT_TAG, False)):
            return str(obj.get('wot_bnk_event_name') or '')
    except Exception:
        pass
    return ''


def _safe_event_object_name(name, eid):
    name = str(name or '').strip() or ('Event_%u' % (int(eid) & 0xFFFFFFFF))
    return name


def _unique_collection_name(base):
    base = str(base or 'NewSoundBank.bnk')
    if bpy.data.collections.get(base) is None:
        return base
    stem, ext = os.path.splitext(base)
    i = 2
    while bpy.data.collections.get('%s.%03d%s' % (stem, i, ext)) is not None:
        i += 1
    return '%s.%03d%s' % (stem, i, ext)


def create_bank_resource(context, name='NewSoundBank.bnk', source_path=''):
    if not str(name).lower().endswith('.bnk'):
        name = str(name) + '.bnk'
    col = bpy.data.collections.new(_unique_collection_name(os.path.basename(name)))
    context.scene.collection.children.link(col)
    col.wot_bnk_is_resource = True
    col.wot_bnk_source_path = os.path.abspath(source_path) if source_path else ''
    col.wot_sound_bundle_imported = True
    if source_path:
        col.wot_sound_bank_output = os.path.abspath(source_path)

    root = bpy.data.objects.new(os.path.basename(name), None)
    root.empty_display_type = 'CUBE'
    root.empty_display_size = 0.45
    root[_ROOT_TAG] = True
    root['wot_bnk_source_path'] = col.wot_bnk_source_path
    col.objects.link(root)
    save_project(col, empty_project())
    return root, col


def _event_objects(col):
    out = {}
    for obj in list(col.objects):
        try:
            if bool(obj.get(_EVENT_TAG, False)):
                out[str(obj.get('wot_bnk_event_name') or '')] = obj
        except Exception:
            continue
    return out


def sync_event_objects(col):
    root = bank_root(col)
    if root is None:
        return
    project = load_project(col)
    events = project.get('events', {}) or {}
    existing = _event_objects(col)

    for name, rec in events.items():
        eid = int(rec.get('event_id') or fnv1_32(name)) & 0xFFFFFFFF
        obj = existing.pop(name, None)
        if obj is None:
            obj = bpy.data.objects.new(_safe_event_object_name(name, eid), None)
            obj.empty_display_type = 'SPHERE'
            obj.empty_display_size = 0.18
            col.objects.link(obj)
            obj.parent = root
        obj[_EVENT_TAG] = True
        obj['wot_bnk_event_name'] = str(name)
        # Blender ID properties use signed C integers in a few UI paths; keep
        # Wwise uint32 IDs as decimal strings to remain lossless.
        obj['wot_bnk_event_id'] = str(eid)
        obj['wot_bnk_event_new'] = bool(rec.get('mode') == 'DIRECT_AUDIO' and not rec.get('source'))
        if obj.name != _safe_event_object_name(name, eid):
            obj.name = _safe_event_object_name(name, eid)

    for _name, obj in existing.items():
        try:
            bpy.data.objects.remove(obj, do_unlink=True)
        except Exception:
            pass


def _select_object(context, obj):
    if obj is None:
        return
    try:
        for other in context.view_layer.objects:
            other.select_set(False)
    except Exception:
        pass
    try:
        obj.hide_set(False)
        obj.hide_viewport = False
        obj.select_set(True)
        context.view_layer.objects.active = obj
    except Exception:
        pass


def import_bank_resource(context, filepath):
    filepath = os.path.abspath(os.path.expanduser(filepath))
    bank = Bank.from_file(filepath)
    event_ids = []
    seen = set()
    for obj in bank.hirc_objects():
        if obj.type_id == 4 and obj.object_id not in seen:
            seen.add(obj.object_id)
            event_ids.append(int(obj.object_id) & 0xFFFFFFFF)

    names = resolve_event_names(game_path(context), event_ids)
    root, col = create_bank_resource(context, os.path.basename(filepath), filepath)
    from .unified_bank import pack_media, import_project
    locator = pack_media(bank)
    project = import_project(bank, names, locator)

    save_project(col, project)
    sync_event_objects(col)
    _select_object(context, root)
    unresolved = len(event_ids) - len(names)
    print('[WoT BNK] imported %s: %d Event(s), %d name(s) resolved from game, %d unresolved' % (
        os.path.basename(filepath), len(event_ids), len(names), unresolved))
    return root, col, len(event_ids), unresolved


def _all_event_records(col):
    return list((load_project(col).get('events') or {}).items())


def _rename_event(col, old_name, new_name):
    old_name = str(old_name or '').strip()
    new_name = str(new_name or '').strip()
    if not old_name or not new_name:
        raise RuntimeError('Event name cannot be empty')
    project = load_project(col)
    events = project.setdefault('events', {})
    rec = events.get(old_name)
    if rec is None:
        raise RuntimeError('Event not found: %s' % old_name)
    if new_name != old_name and new_name in events:
        raise RuntimeError('Event already exists: %s' % new_name)

    rec = dict(rec)
    source_id = int(rec.get('source_event_id') or rec.get('event_id') or fnv1_32(old_name)) & 0xFFFFFFFF
    new_id = fnv1_32(new_name)
    rec['event_name'] = new_name
    rec['event_id'] = new_id
    rec['event_name_resolved'] = True
    if rec.get('source'):
        rec.setdefault('source_event_id', source_id)
        rec['event_renamed'] = bool(new_id != source_id)
    if new_name != old_name:
        events.pop(old_name, None)
        events[new_name] = rec
    else:
        events[old_name] = rec
    save_project(col, project)
    sync_event_objects(col)
    return rec


def _event_sort_item(item):
    name, rec = item
    new_first = 0 if (rec.get('mode') == 'DIRECT_AUDIO' and not rec.get('source')) else 1
    return (new_first, str(name).lower())


# UI-only cache. Never share a mutable project with editing/export code.
# Comparing the stored JSON also handles undo/redo and edits from other tools.
_EVENT_PAGE_SIZE = 32
_panel_cache = None


def _panel_event_index(col, search):
    global _panel_cache
    raw = getattr(col, PROP_PROJECT, '') or ''
    cache = _panel_cache
    if cache is None or cache['raw'] != raw:
        events = load_project(col).get('events') or {}
        rows = []
        by_name = {}
        for name, rec in sorted(events.items(), key=_event_sort_item):
            # Equivalent to len(variants_from_record(rec)), without allocating
            # normalized copies of audio variants just to display a count.
            variants = rec.get('variants')
            count = (sum(isinstance(v, dict) for v in variants)
                     if isinstance(variants, list) else int(bool(rec.get('audio_path'))))
            item = (name, str(name).lower(),
                    rec.get('mode') == 'DIRECT_AUDIO' and not rec.get('source'),
                    count, rec.get('event_id'))
            rows.append(item)
            by_name[name] = item
        cache = {'raw': raw, 'rows': rows, 'by_name': by_name,
                 'search': None, 'matches': None}
        _panel_cache = cache
    if cache['search'] != search:
        cache['matches'] = ([item for item in cache['rows'] if search in item[1]]
                            if search else cache['rows'])
        cache['search'] = search
    return cache


def _panel_page_bounds(matches, requested_page):
    pages = max(1, (len(matches) + _EVENT_PAGE_SIZE - 1) // _EVENT_PAGE_SIZE)
    page = max(0, min(int(requested_page), pages - 1))
    start = page * _EVENT_PAGE_SIZE
    return page, pages, start, min(start + _EVENT_PAGE_SIZE, len(matches))


def _reset_event_page(wm, context):
    wm.wot_bnk_event_page = 0


class WOT_BNK_OT_event_page(bpy.types.Operator):
    bl_idname = 'wot_bnk.event_page'
    bl_label = 'Change Wwise Event List Page'
    bl_options = {'INTERNAL'}
    page: bpy.props.IntProperty(default=0, min=0, options={'HIDDEN'})

    def execute(self, context):
        context.window_manager.wot_bnk_event_page = self.page
        if context.area is not None:
            context.area.tag_redraw()
        return {'FINISHED'}


class WOT_BNK_OT_import(bpy.types.Operator, ImportHelper):
    bl_idname = 'wot_bnk.import_bank'
    bl_label = 'Import Wwise Sound Bank'
    bl_options = {'REGISTER', 'UNDO'}
    filename_ext = '.bnk'
    filter_glob: bpy.props.StringProperty(default='*.bnk', options={'HIDDEN'})

    def execute(self, context):
        try:
            _root, _col, count, unresolved = import_bank_resource(context, self.filepath)
            msg = 'BNK imported: %d Events' % count
            if unresolved:
                msg += ' (%d IDs still unnamed)' % unresolved
            self.report({'INFO'}, msg)
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, 'BNK import failed: %s' % exc)
            return {'CANCELLED'}


class WOT_BNK_OT_new(bpy.types.Operator):
    bl_idname = 'wot_bnk.new_bank'
    bl_label = 'Wwise Sound Bank (.bnk)'
    bl_options = {'REGISTER', 'UNDO'}
    bank_name: bpy.props.StringProperty(name='Bank Name', default='NewSoundBank.bnk')

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=420)

    def execute(self, context):
        try:
            root, _col = create_bank_resource(context, self.bank_name or 'NewSoundBank.bnk')
            _select_object(context, root)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class WOT_BNK_OT_select_event(bpy.types.Operator):
    bl_idname = 'wot_bnk.select_event'
    bl_label = 'Select Wwise Event'
    event_name: bpy.props.StringProperty(options={'HIDDEN'})
    collection_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        col = bpy.data.collections.get(self.collection_name)
        if not is_bank_collection(col):
            return {'CANCELLED'}
        obj = _event_objects(col).get(self.event_name)
        _select_object(context, obj)
        return {'FINISHED'}


class WOT_BNK_OT_add_event(bpy.types.Operator):
    bl_idname = 'wot_bnk.add_event'
    bl_label = 'Add Wwise Event'
    bl_options = {'REGISTER', 'UNDO'}
    event_name: bpy.props.StringProperty(name='Event Name', default='new_event')
    collection_name: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=420)

    def execute(self, context):
        col = bpy.data.collections.get(self.collection_name) if self.collection_name else bank_context(context)[1]
        if not is_bank_collection(col):
            self.report({'ERROR'}, 'Select a WoT BNK resource')
            return {'CANCELLED'}
        name = str(self.event_name or '').strip()
        if not name:
            self.report({'ERROR'}, 'Event name cannot be empty')
            return {'CANCELLED'}
        if name in (load_project(col).get('events') or {}):
            self.report({'ERROR'}, 'Event already exists: %s' % name)
            return {'CANCELLED'}
        try:
            add_empty_direct_event(col, name)
            sync_event_objects(col)
            obj = _event_objects(col).get(name)
            _select_object(context, obj)
            self.report({'INFO'}, 'Empty Event added: %s' % name)
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class WOT_BNK_OT_delete_event(bpy.types.Operator):
    bl_idname = 'wot_bnk.delete_event'
    bl_label = 'Delete Wwise Event'
    bl_description = 'Remove this Event from the bank project and future BNK exports'
    bl_options = {'REGISTER', 'UNDO'}
    collection_name: bpy.props.StringProperty(options={'HIDDEN'})
    event_name: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        col = bpy.data.collections.get(self.collection_name)
        if not is_bank_collection(col):
            self.report({'ERROR'}, 'WoT bank project not found')
            return {'CANCELLED'}
        name = str(self.event_name or '').strip()
        project = load_project(col)
        events = project.get('events') or {}
        if not name or name not in events:
            self.report({'WARNING'}, 'Event no longer exists: ' + name)
            return {'CANCELLED'}
        # The exported HIRC list is generated from load_project(col)['events'].
        # Remove it there first; sync_event_objects then removes the stale
        # Blender Empty instead of recreating the deleted Event later.
        del events[name]
        project['events'] = events
        save_project(col, project)
        sync_event_objects(col)
        self.report({'INFO'}, 'Event removed from bank export: ' + name)
        return {'FINISHED'}


class WOT_BNK_OT_edit_event(bpy.types.Operator):
    bl_idname = 'wot_bnk.edit_event'
    bl_label = 'Wwise Event Properties'
    bl_options = {'REGISTER', 'UNDO'}
    collection_name: bpy.props.StringProperty(options={'HIDDEN'})
    old_name: bpy.props.StringProperty(options={'HIDDEN'})
    event_name: bpy.props.StringProperty(name='Event Name')

    def invoke(self, context, event):
        col = bpy.data.collections.get(self.collection_name)
        rec = (load_project(col).get('events') or {}).get(self.old_name) if col else None
        if rec is None:
            return {'CANCELLED'}
        self.event_name = self.old_name
        return context.window_manager.invoke_props_dialog(self, width=520)

    def draw(self, context):
        layout = self.layout
        col = bpy.data.collections.get(self.collection_name)
        rec = (load_project(col).get('events') or {}).get(self.old_name, {}) if col else {}
        layout.prop(self, 'event_name')
        box = layout.box()
        box.label(text='Event ShortID: %u' % fnv1_32(self.event_name or self.old_name), icon='KEY_HLT')
        if rec.get('source_event_id') is not None:
            box.label(text='Original ShortID: %u' % (int(rec.get('source_event_id')) & 0xFFFFFFFF))
        if rec.get('source_bank_id') is not None:
            box.label(text='Source Bank ID: %u' % (int(rec.get('source_bank_id')) & 0xFFFFFFFF))
        box.label(text='HIRC closure: %d object(s)' % int(rec.get('closure_hirc') or 0))
        box.label(text='Audio variants: %d' % len(variants_from_record(rec)))
        if rec.get('source_label'):
            box.label(text=str(rec.get('source_label')), icon='FILE_SOUND')
        if rec.get('source') and fnv1_32(self.event_name or self.old_name) != int(rec.get('source_event_id') or rec.get('event_id') or 0):
            layout.label(text='Renaming changes the Event ShortID in the exported bank.', icon='INFO')

    def execute(self, context):
        col = bpy.data.collections.get(self.collection_name)
        if not is_bank_collection(col):
            return {'CANCELLED'}
        try:
            rec = _rename_event(col, self.old_name, self.event_name)
            obj = _event_objects(col).get(rec.get('event_name'))
            _select_object(context, obj)
            self.report({'INFO'}, 'Event updated: %s' % rec.get('event_name'))
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class WOT_BNK_OT_rescan_names(bpy.types.Operator):
    bl_idname = 'wot_bnk.rescan_names'
    bl_label = 'Rescan WoT Event Names'
    collection_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        col = bpy.data.collections.get(self.collection_name)
        if not is_bank_collection(col):
            return {'CANCELLED'}
        project = load_project(col)
        events = project.setdefault('events', {})
        unresolved = []
        for name, rec in events.items():
            source_id = int(rec.get('source_event_id') or rec.get('event_id') or 0) & 0xFFFFFFFF
            if rec.get('source') and (not rec.get('event_name_resolved') or fnv1_32(name) != source_id):
                unresolved.append(source_id)
        if not unresolved:
            self.report({'INFO'}, 'All imported Event names are already resolved')
            return {'FINISHED'}
        try:
            mapping = resolve_event_names(game_path(context), unresolved, force_rescan=True)
            renames = []
            occupied = set(events)
            for old, rec in list(events.items()):
                source_id = int(rec.get('source_event_id') or rec.get('event_id') or 0) & 0xFFFFFFFF
                new = mapping.get(source_id)
                if not new or (new in occupied and new != old):
                    continue
                if new != old:
                    events.pop(old, None)
                    occupied.discard(old)
                    rec = dict(rec)
                    rec['event_name'] = new
                    rec['event_id'] = source_id
                    rec['event_name_resolved'] = True
                    rec['event_renamed'] = False
                    events[new] = rec
                    occupied.add(new)
                    renames.append((old, new))
                else:
                    rec['event_name_resolved'] = True
            save_project(col, project)
            sync_event_objects(col)
            self.report({'INFO'}, 'Resolved %d Event name(s) from WoT' % len(renames))
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class WOT_BNK_OT_export(bpy.types.Operator, ExportHelper):
    bl_idname = 'wot_bnk.export_bank'
    bl_label = 'Export Wwise Sound Bank'
    filename_ext = '.bnk'
    filter_glob: bpy.props.StringProperty(default='*.bnk', options={'HIDDEN'})
    collection_name: bpy.props.StringProperty(options={'HIDDEN'})

    replace_existing_bank: bpy.props.BoolProperty(name='Replace Existing Bank', description='Allow this bank to replace the matching existing bank and reuse its Event IDs', default=False)

    def draw(self, context):
        self.layout.prop(self, 'replace_existing_bank')
        self.layout.label(text='Matching bank ID and filename required for replacement')

    def invoke(self, context, event):
        col = bpy.data.collections.get(self.collection_name) if self.collection_name else bank_context(context)[1]
        if col:
            src = str(getattr(col, 'wot_bnk_source_path', '') or '')
            name = os.path.basename(src) if src else (col.name if col.name.lower().endswith('.bnk') else col.name + '.bnk')
            self.filepath = os.path.join(os.path.expanduser('~'), name)
        return ExportHelper.invoke(self, context, event)

    def execute(self, context):
        col = bpy.data.collections.get(self.collection_name) if self.collection_name else bank_context(context)[1]
        if not is_bank_collection(col):
            self.report({'ERROR'}, 'Select a WoT BNK resource')
            return {'CANCELLED'}
        try:
            from .unified_bank import export_collection
            result = export_collection(col, self.filepath, self.replace_existing_bank, game_path(context))
            col.wot_sound_bank_output = result['path']
            self.report({'INFO'}, 'BNK exported: %s (%d Events/media graph, %d media)' % (
                result['path'], result['hirc'], result['media']))
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, 'BNK export failed: %s' % exc)
            return {'CANCELLED'}


class VIEW3D_PT_wot_bnk(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'WoT BNK'
    bl_label = 'WoT BNK'

    @classmethod
    def poll(cls, context):
        return bank_collection_from_object(context.active_object) is not None

    def draw(self, context):
        layout = self.layout
        root, col = bank_context(context)
        if col is None or root is None:
            return
        layout.label(text=root.name, icon='FILE_SOUND')
        if getattr(col, 'wot_bnk_source_path', ''):
            layout.label(text=os.path.basename(col.wot_bnk_source_path), icon='LINKED')

        tree = layout.operator('wot_sound.edit_audio', text='Bank Tree', icon='NODETREE')
        tree.collection_name = col.name
        tree.editor_scope = 'BANK'
        tree.start_tab = 'HIRC'
        header = layout.row(align=True)
        header.prop(context.window_manager, 'wot_bnk_event_search', text='', icon='VIEWZOOM')
        rescan = header.operator('wot_bnk.rescan_names', text='', icon='FILE_REFRESH')
        rescan.collection_name = col.name
        add = header.operator('wot_bnk.add_event', text='', icon='ADD')
        add.collection_name = col.name

        wm = context.window_manager
        search = str(wm.wot_bnk_event_search or '').strip().lower()
        index = _panel_event_index(col, search)
        matches = index['matches']
        page, pages, start, end = _panel_page_bounds(matches, wm.wot_bnk_event_page)
        if pages > 1:
            nav = layout.row(align=True)
            first = nav.row(align=True)
            first.enabled = page > 0
            first.operator('wot_bnk.event_page', text='', icon='REW').page = 0
            first.operator('wot_bnk.event_page', text='', icon='TRIA_LEFT').page = max(0, page - 1)
            nav.label(text='%d / %d' % (page + 1, pages))
            last = nav.row(align=True)
            last.enabled = page + 1 < pages
            last.operator('wot_bnk.event_page', text='', icon='TRIA_RIGHT').page = min(pages - 1, page + 1)
            last.operator('wot_bnk.event_page', text='', icon='FF').page = pages - 1
        if matches:
            layout.label(text='%d-%d / %d matching Events' % (start + 1, end, len(matches)))
        for name, _lower, is_new, count, _event_id in matches[start:end]:
            row = layout.row(align=True)
            if is_new:
                row.alert = True
            sel = row.operator('wot_bnk.select_event', text=name, icon='SOUND' if count else 'OUTLINER_OB_EMPTY')
            sel.event_name = name
            sel.collection_name = col.name
            snd = row.operator('wot_sound.edit_audio', text='', icon='SOUND')
            snd.event_name = name
            snd.collection_name = col.name
            edit = row.operator('wot_bnk.edit_event', text='', icon='GREASEPENCIL')
            edit.collection_name = col.name
            edit.old_name = name
            delete = row.operator('wot_bnk.delete_event', text='', icon='TRASH')
            delete.collection_name = col.name
            delete.event_name = name
        if not matches:
            layout.label(text='No matching Events', icon='INFO')

        box = layout.box()
        box.label(text='%d Event(s)' % len(index['rows']), icon='SOUND')
        selected_name = event_name_from_object(context.active_object)
        if selected_name:
            item = index['by_name'].get(selected_name)
            box.label(text='Selected: %s' % selected_name)
            box.label(text='ShortID: %s' % str((item[4] if item else None) or fnv1_32(selected_name)))
            box.label(text='%d audio variant(s)' % (item[3] if item else 0))

        exp = layout.operator('wot_bnk.export_bank', text='Export %s' % root.name, icon='EXPORT')
        exp.collection_name = col.name


def menu_import(self, context):
    self.layout.operator('wot_bnk.import_bank', text='Wwise Sound Bank (.bnk)', icon='FILE_SOUND')


def menu_export(self, context):
    col = bank_collection_from_object(context.active_object)
    if col is None:
        return
    op = self.layout.operator('wot_bnk.export_bank', text='Wwise Sound Bank (.bnk)', icon='FILE_SOUND')
    op.collection_name = col.name


def menu_add(self, context):
    # A BNK is a scene-level resource, never the SEQ Sound sequenceObject
    # itself. Keep it available regardless of selection; the operator creates
    # its own resource Collection and does not parent it under the active object.
    self.layout.separator()
    self.layout.operator('wot_bnk.new_bank', text='Wwise Sound Bank (.bnk)', icon='FILE_SOUND')


CLASSES = (
    WOT_BNK_OT_import, WOT_BNK_OT_new, WOT_BNK_OT_select_event,
    WOT_BNK_OT_add_event, WOT_BNK_OT_delete_event, WOT_BNK_OT_edit_event, WOT_BNK_OT_rescan_names,
    WOT_BNK_OT_export, WOT_BNK_OT_event_page, VIEW3D_PT_wot_bnk,
)

_registered = False


def register():
    global _registered
    if _registered:
        return
    bpy.types.Collection.wot_bnk_is_resource = bpy.props.BoolProperty(name='WoT BNK Resource', default=False)
    bpy.types.Collection.wot_bnk_source_path = bpy.props.StringProperty(name='Source BNK', subtype='FILE_PATH', default='')
    bpy.types.WindowManager.wot_bnk_event_search = bpy.props.StringProperty(name='Event Search', default='', update=_reset_event_page)
    bpy.types.WindowManager.wot_bnk_event_page = bpy.props.IntProperty(name='Event Page', default=0, min=0, options={'SKIP_SAVE'})
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(menu_import)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)
    bpy.types.VIEW3D_MT_add.append(menu_add)
    _registered = True


def unregister():
    global _registered, _panel_cache
    _panel_cache = None
    if not _registered:
        return
    for menu, fn in ((bpy.types.VIEW3D_MT_add, menu_add), (bpy.types.TOPBAR_MT_file_export, menu_export), (bpy.types.TOPBAR_MT_file_import, menu_import)):
        try:
            menu.remove(fn)
        except Exception:
            pass
    for cls in reversed(CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    for owner, name in ((bpy.types.WindowManager, 'wot_bnk_event_page'), (bpy.types.WindowManager, 'wot_bnk_event_search'), (bpy.types.Collection, 'wot_bnk_source_path'), (bpy.types.Collection, 'wot_bnk_is_resource')):
        try:
            delattr(owner, name)
        except Exception:
            pass
    _registered = False
