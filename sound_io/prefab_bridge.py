# -*- coding: utf-8 -*-
"""Bridge between serialized prefab Sound3D GameObjects and offline Wwise data."""
import os
import tempfile
from pathlib import Path

try:
    import bpy
except Exception:
    bpy = None

from .project import load_project, save_project, upsert_event, variants_from_record
from .bank_scanner import (
    find_events, find_event, event_in_bank, _file_locator,
    bank_from_locator, locator_label, remember_event_names,
)
from .wwise_offline_core import fnv1_32, graph_closure
from .wwise_v150_semantics import semantic_decode
from .audio_convert import prepare_audio_source


def game_path(context):
    try:
        root_pkg = __package__.split('.')[0]
        addon = context.preferences.addons.get(root_pkg)
        return os.path.abspath(os.path.expanduser(addon.preferences.wot_game_path)) if addon else ''
    except Exception:
        return ''


def _execution_variants(bank, event_id):
    """Return authored playable media variants with Random/Sequence weights."""
    om = bank.object_map()
    media = bank.media()
    out = []
    seen_path = set()

    def walk(oid, weight=None):
        key = (int(oid or 0), int(weight or -1))
        if not oid or oid not in om or key in seen_path:
            return
        seen_path.add(key)
        obj = om[oid]
        sem = semantic_decode(bank, obj)
        if obj.type_id == 4:
            for aid in sem.get('actions', []) or []:
                walk(int(aid), weight)
        elif obj.type_id == 3:
            if sem.get('kind') == 'Play':
                walk(int(sem.get('target_id') or 0), weight)
        elif obj.type_id == 2:
            mid = int(sem.get('source_id') or 0)
            if mid and mid in media:
                out.append({
                    'media_id': mid,
                    'sound_id': int(oid),
                    'weight': int(weight if weight is not None else 50000),
                })
        elif obj.type_id == 5:
            playlist = sem.get('playlist') or []
            if playlist:
                for item in playlist:
                    walk(int(item.get('play_id') or 0), int(item.get('weight') or 50000))
            else:
                for child_id in (sem.get('children') or {}).get('ids', []) or []:
                    walk(int(child_id), weight)
        elif obj.type_id in (6, 7, 9):
            for child_id in (sem.get('children') or {}).get('ids', []) or []:
                walk(int(child_id), weight)

    walk(int(event_id))
    dedup = []
    seen = set()
    for item in out:
        key = (item['sound_id'], item['media_id'])
        if key in seen:
            continue
        seen.add(key)
        dedup.append(item)
    return dedup


def _execution_media(bank, event_id):
    out = []
    for item in _execution_variants(bank, event_id):
        if item['media_id'] not in out:
            out.append(item['media_id'])
    return out


def make_import_record_by_id(event_name, event_id, locator, bank=None):
    bank = bank if bank is not None else bank_from_locator(locator)
    event_id = int(event_id) & 0xFFFFFFFF
    obj = bank.object_map().get(event_id)
    if obj is None or obj.type_id != 4:
        raise RuntimeError('Event not found in selected bank: %s (%u)' % (event_name, event_id))
    closure = graph_closure(bank, [event_id])
    authored = _execution_variants(bank, event_id)
    variants = []
    for item in authored:
        mid = int(item['media_id']); sid = int(item.get('sound_id') or 0)
        variants.append({
            'variant_id': 'wem_%u_sound_%u' % (mid, sid),
            'kind': 'IMPORTED_WEM',
            'media_id': mid,
            'original_media_id': mid,
            'sound_id': sid,
            'weight': int(item.get('weight') or 50000),
            'audio_edit': {},
        })
    return {
        'mode': 'IMPORTED_BNK',
        'event_name': event_name,
        'event_id': event_id,
        'source_event_id': event_id,
        'event_name_resolved': bool(str(event_name or '').strip()) and fnv1_32(event_name) == event_id,
        'source': locator,
        'source_label': locator_label(locator),
        'source_bank_id': bank.header.bank_id,
        'closure_hirc': closure['hirc_count'],
        'closure_media': closure['media_count'],
        'preview_media_ids': [x['media_id'] for x in authored],
        'origin_media_ids': [x['media_id'] for x in authored],
        'authored_variant_count': len(authored),
        'variants': variants,
    }


def make_import_record(event_name, locator):
    return make_import_record_by_id(event_name, fnv1_32(event_name), locator)


def import_event(collection, event_name, context, source_bnk=''):
    event_name = str(event_name or '').strip()
    if not event_name:
        raise RuntimeError('Event name is empty')
    if source_bnk:
        bank = event_in_bank(source_bnk, event_name)
        if bank is None:
            raise RuntimeError('Event is not present in selected BNK')
        locator = _file_locator(source_bnk)
    else:
        locator = find_event(game_path(context), event_name)
        if not locator:
            raise RuntimeError('Event was not found in WoT audio banks: %s' % event_name)
    return upsert_event(collection, event_name, make_import_record(event_name, locator))


def _variant_from_prepared(prepared, name=None, weight=50000):
    return {
        'name': str(name or os.path.basename(prepared['source_path']) or 'Audio'),
        'source_audio_path': prepared['source_path'],
        'audio_path': prepared['managed_path'],
        'audio_backend': prepared['backend'],
        'audio_source_ext': prepared['source_ext'],
        'audio_edit': {},
        'weight': int(weight),
    }


def add_direct_event(collection, event_name, audio_path):
    event_name = str(event_name or '').strip()
    if not event_name:
        raise RuntimeError('Event name is empty')
    prepared = prepare_audio_source(audio_path, allow_install=True)
    variant = _variant_from_prepared(prepared)
    return upsert_event(collection, event_name, {
        'mode': 'DIRECT_AUDIO',
        'event_name': event_name,
        'event_id': fnv1_32(event_name),
        'variants': [variant],
        'selected_variant': 0,
    })


def add_empty_direct_event(collection, event_name):
    event_name = str(event_name or '').strip()
    if not event_name:
        raise RuntimeError('Event name is empty')
    return upsert_event(collection, event_name, {
        'mode': 'DIRECT_AUDIO',
        'event_name': event_name,
        'event_id': fnv1_32(event_name),
        'variants': [],
        'selected_variant': -1,
    })


def _imported_variant_dir():
    if bpy is not None:
        try:
            p = bpy.utils.user_resource('CONFIG', path='wot_sound_io/imported_event_variants_v1', create=True)
            if p:
                return os.path.abspath(p)
        except Exception:
            pass
    p = os.path.join(tempfile.gettempdir(), 'wot_sound_io', 'imported_event_variants_v1')
    os.makedirs(p, exist_ok=True)
    return os.path.abspath(p)


def ensure_editable_variants(collection, event_name):
    """Materialize all authored Event variants into editable Blender records.

    Existing WEM variants keep their original media/sound IDs so BNK export can
    preserve the authored HIRC graph when the variant count/order is unchanged.
    """
    project = load_project(collection)
    events = project.setdefault('events', {})
    rec = dict(events.get(str(event_name or ''), {}) or {})
    if not rec:
        raise RuntimeError('Event not found in Blender sound project: %s' % event_name)

    variants = variants_from_record(rec)
    bank = None
    if rec.get('source'):
        bank = bank_from_locator(rec['source'])

    if not variants and bank is not None and not rec.get('hirc_graph') and (rec.get('source') or {}).get('kind')!='blend_media':
        items = _execution_variants(bank, int(rec.get('source_event_id') or rec.get('event_id') or fnv1_32(event_name)))
        variants = []
        for item in items:
            mid = int(item['media_id'])
            variants.append({
                'variant_id': 'wem_%u_sound_%u' % (mid, int(item.get('sound_id') or 0)),
                'name': 'WEM %u' % mid,
                'kind': 'IMPORTED_WEM',
                'media_id': mid,
                'original_media_id': mid,
                'sound_id': int(item.get('sound_id') or 0),
                'weight': int(item.get('weight') or 50000),
                'audio_edit': {},
            })
        rec.setdefault('origin_media_ids', [int(v.get('media_id') or 0) for v in variants])

    if bank is not None:
        root = _imported_variant_dir()
        media = bank.media()
        authored = [] if (rec.get('source') or {}).get('kind')=='blend_media' else _execution_variants(bank, int(rec.get('source_event_id') or rec.get('event_id') or fnv1_32(event_name)))
        by_mid = {int(x['media_id']): x for x in authored}
        for i, variant in enumerate(variants):
            if variant.get('kind') != 'IMPORTED_WEM':
                continue
            mid = int(variant.get('original_media_id') or variant.get('media_id') or variant.get('source_media_id') or 0)
            if not mid:
                continue
            blob = media.get(mid)
            if blob is None:
                continue
            path = os.path.join(root, '%u_%u.wem' % (int(bank.header.bank_id), mid))
            if not os.path.isfile(path) or os.path.getsize(path) != len(blob):
                Path(path).write_bytes(blob)
            item = by_mid.get(mid, {})
            variant['kind'] = 'IMPORTED_WEM'
            variant['media_id'] = mid
            variant['original_media_id'] = mid
            variant['sound_id'] = int(variant.get('sound_id') or variant.get('source_sound_id') or item.get('sound_id') or 0)
            variant['weight'] = int(variant.get('weight') or item.get('weight') or 50000)
            variant['name'] = str(variant.get('name') or ('WEM %u' % mid))
            variant['source_audio_path'] = str(variant.get('source_audio_path') or ('%s :: WEM %u' % (rec.get('source_label') or 'Source BNK', mid)))
            variant['audio_path'] = path
            variant['audio_backend'] = 'IMPORTED_WEM'
            variant['audio_source_ext'] = '.wem'
            variant.setdefault('audio_edit', {})

    rec['variants'] = variants
    rec['selected_variant'] = -1 if not variants else max(0, min(len(variants)-1, int(rec.get('selected_variant', 0) or 0)))
    # Merely opening the waveform editor must not force a custom bank. Imported
    # Events remain original/untouched until APPLY or +/- actually changes the
    # editable Event. Existing editable records remain editable.
    if rec.get('source'):
        if rec.get('mode') in {'EDITABLE_VARIANTS', 'EDITABLE_COPY'}:
            rec['mode'] = 'EDITABLE_VARIANTS'
        else:
            rec['mode'] = 'IMPORTED_BNK'
    else:
        rec['mode'] = 'DIRECT_AUDIO'
    events[event_name] = rec
    save_project(collection, project)
    print('[WoT Sound IO] editable Event %s: %d variant(s)' % (event_name, len(variants)))
    return rec


def append_variant(collection, event_name, audio_path, target_hirc_id=0, record_override=None):
    rec = dict(record_override or {}) if record_override else ensure_editable_variants(collection, event_name)
    if not rec:
        rec = ensure_editable_variants(collection, event_name)
    prepared = prepare_audio_source(audio_path, allow_install=True)
    variants = variants_from_record(rec)
    variants.append(_variant_from_prepared(prepared))
    project = load_project(collection)
    stored = dict(rec if record_override else project.setdefault('events', {}).get(event_name, rec))
    stored['mode'] = 'EDITABLE_VARIANTS' if stored.get('source') else 'DIRECT_AUDIO'
    stored['variants'] = variants
    stored['selected_variant'] = len(variants) - 1
    # If AUDIO was opened from a specific playback container, author the new
    # Sound HIRC directly under that container. This also makes empty custom
    # Random/Sequence nodes usable without first creating a raw Sound node.
    from .hirc_graph import attach_variant_to_container
    graph = dict(stored.get('hirc_graph') or {})
    if graph or int(target_hirc_id or 0):
        # This must be atomic. Previously an attach error was printed and then
        # the media variant was saved anyway, leaving an orphan AUDIO entry that
        # later required BUILD SIMPLE GRAPH and could collide with existing HIRC
        # IDs. If the selected graph node cannot own Sound objects, fail without
        # mutating the project.
        graph, sound = attach_variant_to_container(
            graph, event_name, len(variants) - 1, int(target_hirc_id or 0)
        )
        # Editor-visible CAkSound name is distinct from the media/variant label.
        # Imported banks often do not carry authored object strings, so newly
        # created Sounds use the source filename stem as a stable searchable name.
        stem = os.path.splitext(os.path.basename(str(audio_path or '')))[0].strip()
        if stem:
            sound['name'] = stem
        stored['hirc_graph'] = graph
        stored['hirc_graph_dirty'] = True
        variants[-1]['sound_id'] = int(sound.get('object_id', 0) or 0)
        variants[-1]['sound_name'] = str(sound.get('name') or '')
        stored['variants'] = variants
    project['events'][event_name] = stored
    save_project(collection, project)
    return stored


def remove_variant(collection, event_name, index=None):
    rec = ensure_editable_variants(collection, event_name)
    variants = variants_from_record(rec)
    if not variants:
        return rec
    if index is None:
        index = int(rec.get('selected_variant', 0) or 0)
    index = max(0, min(len(variants) - 1, int(index)))
    victim = variants[index]
    victim_sound_id = int(victim.get('sound_id') or victim.get('source_sound_id') or 0)
    variants.pop(index)
    project = load_project(collection)
    stored = dict(project.setdefault('events', {}).get(event_name, rec))
    try:
        from .hirc_graph import remove_variant_sound
        if stored.get('hirc_graph'):
            stored['hirc_graph'] = remove_variant_sound(stored.get('hirc_graph'), index, victim_sound_id)
            stored['hirc_graph_dirty'] = True
    except Exception:
        import traceback; traceback.print_exc()
    stored['variants'] = variants
    stored['selected_variant'] = max(0, min(len(variants) - 1, index))
    stored['mode'] = 'EDITABLE_VARIANTS' if stored.get('source') else 'DIRECT_AUDIO'
    project['events'][event_name] = stored
    save_project(collection, project)
    return stored


def serialized_sound_emitters(root):
    from ..prefab.raw_storage import load_raw_prefab
    from ..prefab.schema import walk_game_objects
    data = load_raw_prefab(root)
    out = []
    for node in walk_game_objects(data['objects']):
        comp = (node.get('components') or {}).get('BW::Sound3DComponent')
        if isinstance(comp, dict):
            out.append((node, comp))
    return out


def _live_object_for_uuid(root, node_uuid):
    try:
        from ..prefab.resource import resource_from_object, object_uuid
        collection = resource_from_object(root)
        if collection is not None:
            for obj in collection.all_objects:
                try:
                    if object_uuid(obj) == node_uuid:
                        return obj
                except Exception:
                    pass
    except Exception:
        pass
    return None



def _sequence_track_object_ids(data):
    try:
        from ..prefab.schema import sequence_owners
        out = set()
        for _owner, seq in sequence_owners(data['objects']):
            for layer in (seq.get('layers') or []):
                for track in (layer.get('tracks') or []):
                    uid = str(track.get('object') or '')
                    if uid:
                        out.add(uid)
        return out
    except Exception:
        return set()


def stateless_sound_emitters(root):
    """Serialized Sound3D GameObjects which are not referenced by any Sequence."""
    from ..prefab.raw_storage import load_raw_prefab
    data = load_raw_prefab(root)
    used = _sequence_track_object_ids(data)
    out = []
    for node, comp in serialized_sound_emitters(root):
        if str(node.get('uuid') or '') not in used:
            out.append((node, comp))
    return out


def ensure_stateless_event_emitter(root, event_name):
    """Ensure a bank-created Event also exists in the prefab as an unassigned Sound GO."""
    event_name = str(event_name or '').strip()
    if not root or not event_name:
        return None
    for node, comp in serialized_sound_emitters(root):
        if str(comp.get('Event name') or '') == event_name:
            return node.get('uuid')
    from ..prefab.raw_storage import load_raw_prefab
    from ..prefab.gameobject import add_game_object, KIND_SOUND
    data = load_raw_prefab(root)
    parent_uuid = str((data.get('objects') or {}).get('uuid') or '')
    safe = ''.join(ch if (ch.isalnum() or ch == '_') else '_' for ch in event_name).strip('_') or 'sound'
    if not safe.lower().endswith('_sfx'):
        safe += '_sfx'
    uid = add_game_object(root, parent_uuid, KIND_SOUND, safe[-80:], resource=event_name)
    try:
        from ..prefab.importer import ensure_scene_game_object
        ensure_scene_game_object(root, uid)
    except Exception:
        pass
    return uid


def sync_project_events_to_prefab(root, old_event_names=None, renamed_names=None):
    """Mirror Wwise project Event existence into serialized prefab Sound3D objects.

    New bank-level Events become stateless/unassigned emitters. Removed Events
    remove every matching Sound track/emitter. Pro Event renames preserve the
    existing Sequence assignment and simply rename every Sound3D Event reference.
    """
    if not root:
        return
    from ..prefab.resource import resource_from_object
    from .project import load_project
    collection = resource_from_object(root)
    if collection is None:
        return
    project_names = set(load_project(collection).get('events', {}).keys())
    old_names = set(old_event_names or [])
    renamed_names = dict(renamed_names or {})
    if renamed_names:
        from ..prefab.editor import rename_sound_event_everywhere
        for old_name, new_name in renamed_names.items():
            try: rename_sound_event_everywhere(root, old_name, new_name)
            except Exception:
                import traceback; traceback.print_exc()
    for name in sorted(project_names):
        ensure_stateless_event_emitter(root, name)
    # A renamed Event is not a deletion; its existing emitter/track has already
    # been updated above and must not be removed.
    removed = (old_names - project_names) - set(renamed_names.keys())
    if removed:
        from ..prefab.editor import delete_sound_event_everywhere
        for name in sorted(removed):
            try:
                delete_sound_event_everywhere(root, name, remove_project=False)
            except Exception:
                import traceback; traceback.print_exc()


def ensure_serialized_emitter_objects(root):
    from ..prefab.importer import ensure_scene_game_object
    resolved = []
    for node, comp in serialized_sound_emitters(root):
        uid = node.get('uuid') or ''
        obj = _live_object_for_uuid(root, uid)
        if obj is None and uid:
            obj = ensure_scene_game_object(root, uid)
        resolved.append((node, comp, obj))
    return resolved


def emitter_objects_for_event(root, event_name):
    event_name = str(event_name or '')
    out = []
    for node, comp, obj in ensure_serialized_emitter_objects(root):
        if str(comp.get('Event name') or '') == event_name and obj is not None:
            out.append(obj)
    return out


def _prefab_emitter_matches(root, event_name, emitter_uuid=''):
    event_name=str(event_name or ''); emitter_uuid=str(emitter_uuid or '')
    rows=[]
    for node, comp, obj in ensure_serialized_emitter_objects(root):
        if str(comp.get('Event name') or '') != event_name:
            continue
        uid=str(node.get('uuid') or '')
        if emitter_uuid and uid != emitter_uuid:
            continue
        rows.append((node,comp,obj))
    return rows


def prefab_emitter_volume(root, event_name, emitter_uuid=''):
    rows=_prefab_emitter_matches(root,event_name,emitter_uuid)
    if not rows:
        return None
    # Without a concrete emitter UUID, expose the value only when every emitter
    # for this Event agrees. This avoids silently editing several unrelated
    # Prefab Sound3D instances as if they were one Wwise HIRC property.
    vals=[float((comp or {}).get('Volume',1.0) or 0.0) for _node,comp,_obj in rows]
    if not emitter_uuid and any(abs(v-vals[0])>1e-6 for v in vals[1:]):
        return None
    return vals[0]


def set_prefab_emitter_volume(root, event_name, emitter_uuid, value):
    value=max(0.0,float(value)); rows=_prefab_emitter_matches(root,event_name,emitter_uuid)
    if not rows:
        return False
    target_ids={str(node.get('uuid') or '') for node,_comp,_obj in rows}
    # Prefer the existing Prefab track proxy. Assigning its RNA property runs the
    # same update callback as the N-panel, so both views remain immediately in sync.
    try:
        from ..prefab.constants import PROP_PROXY, PROP_PROXY_OBJECT_UUID, PROP_INSTANCE_ID
        from ..prefab.resource import instance_id
        iid=instance_id(root)
        changed=False
        if bpy is not None:
            for proxy in bpy.data.objects:
                if not proxy.get(PROP_PROXY) or proxy.get(PROP_INSTANCE_ID)!=iid:
                    continue
                if str(proxy.get(PROP_PROXY_OBJECT_UUID) or '') in target_ids and hasattr(proxy,'wot_prefab_sound_volume'):
                    proxy.wot_prefab_sound_volume=value; changed=True
        if changed:
            return True
    except Exception:
        pass
    # Stateless emitters have no sequence track proxy. Update their serialized
    # Sound3D component directly instead.
    from ..prefab.raw_storage import load_raw_prefab, update_raw_prefab
    from ..prefab.schema import walk_game_objects
    data=load_raw_prefab(root); changed=False
    for node in walk_game_objects(data['objects']):
        if str(node.get('uuid') or '') not in target_ids:
            continue
        comp=(node.get('components') or {}).get('BW::Sound3DComponent')
        if isinstance(comp,dict):
            comp['Volume']=value; changed=True
    if changed: update_raw_prefab(root,data)
    return changed


def prefab_event_names(root):
    """Unique Event names serialized by the prefab right now."""
    names = []
    seen = set()
    for _node, comp, _obj in ensure_serialized_emitter_objects(root):
        event_name = str(comp.get('Event name') or '').strip()
        if event_name and event_name not in seen:
            seen.add(event_name)
            names.append(event_name)
    return names


def auto_import_prefab_events(root, context, force=False):
    try:
        from ..prefab.resource import resource_from_object
        collection = resource_from_object(root)
    except Exception as exc:
        print('[WoT Sound IO] prefab auto import unavailable:', exc)
        return 0
    if collection is None or (not force and not getattr(collection, 'wot_sound_auto_import', True)):
        return 0
    emitters = ensure_serialized_emitter_objects(root)
    project = load_project(collection)
    known = project.setdefault('events', {})
    names = []
    for node, comp, obj in emitters:
        event_name = str(comp.get('Event name') or '').strip()
        if event_name and event_name not in known and event_name not in names:
            names.append(event_name)
        if obj is not None and event_name:
            print('[WoT Sound IO] serialized emitter %s -> %s' % (node.get('name') or node.get('uuid'), event_name))
    if not names:
        return 0
    try:
        remember_event_names(game_path(context), names)
    except Exception:
        pass
    found = find_events(game_path(context), names)
    count = 0
    for name in names:
        locator = found.get(fnv1_32(name))
        if not locator:
            print('[WoT Sound IO] Event not found in WoT banks: %s' % name)
            continue
        try:
            known[name] = make_import_record(name, locator)
            count += 1
        except Exception as exc:
            print('[WoT Sound IO] Event import failed %s: %s' % (name, exc))
    save_project(collection, project)
    print('[WoT Sound IO] prefab Event auto-import: %d/%d' % (count, len(names)))
    return count


def ensure_prefab_bank_records(root, context):
    """Return every live prefab Event record for self-contained BNK export.

    A prefab custom bank is only built when at least one Event changed, but once
    it is needed *all* currently serialized Sound3D Events must live in that one
    bank.  Missing untouched stock Events are therefore resolved from the WoT
    installation even when automatic import was disabled in the editor.
    """
    try:
        from ..prefab.resource import resource_from_object
        collection = resource_from_object(root)
    except Exception:
        collection = None
    if collection is None:
        raise RuntimeError('Prefab sound Collection was not found')

    names = prefab_event_names(root)
    if not names:
        raise RuntimeError('Prefab has no serialized Wwise Sound3D Events to bundle')

    # Populate any stock Event which was never opened in the Blender sound UI.
    auto_import_prefab_events(root, context, force=True)
    project = load_project(collection)
    events = project.setdefault('events', {})
    missing = [name for name in names if not isinstance(events.get(name), dict)]
    if missing:
        shown = ', '.join(missing[:8])
        if len(missing) > 8:
            shown += ', ... (+%d)' % (len(missing) - 8)
        raise RuntimeError('Cannot build a self-contained prefab BNK; Event(s) could not be resolved from WoT banks: %s' % shown)

    records = [(name, dict(events[name])) for name in names]

    # Before *any* custom-bank export, audit every installed WoT BNK once per
    # game-package stamp.  This is the hard safety gate requested for the v150
    # exporter: all core banks must parse/round-trip cleanly and every shipped
    # HIRC type must be known to the opaque-preservation layer.
    from .bank_scanner import ensure_corpus_audit
    gp = game_path(context)
    audit = ensure_corpus_audit(gp, force=False)
    # Corpus audit remains a structural safety check. New custom HIRC is built
    # from editor controls and therefore needs no donor Event metadata.
    patched = []
    for name, rec in records:
        rec = dict(rec)
        rec['_runtime_corpus_stamp'] = str(audit.get('stamp') or '')
        rec['_runtime_corpus_banks'] = int(audit.get('banks_parsed') or 0)
        rec['_runtime_corpus_hirc_types'] = len(audit.get('hirc_type_ids') or {})
        patched.append((name, rec))
    records = patched
    return records


def _source_bank_relative_path(rec):
    """Return source BNK path relative to audioww root (ownership path)."""
    loc = (rec or {}).get('source') or {}
    raw = ''
    if loc.get('kind') == 'zip':
        raw = str(loc.get('member') or '').replace('\\', '/')
    elif loc.get('kind') == 'file':
        raw = str(loc.get('path') or '').replace('\\', '/')
    low = raw.lower()
    marker = '/audioww/'
    if marker in low:
        idx = low.rfind(marker)
        rel = raw[idx + len(marker):]
    elif low.startswith('audioww/'):
        rel = raw[len('audioww/'):]
    else:
        rel = os.path.basename(raw)
    rel = rel.lstrip('/').replace('..', '_')
    if not rel.lower().endswith('.bnk'):
        rel = os.path.basename(raw) or 'source.bnk'
    return rel


def _source_locator_key(rec):
    loc = (rec or {}).get('source') or {}
    if loc.get('kind') == 'zip':
        return ('zip', os.path.abspath(str(loc.get('archive') or '')), str(loc.get('member') or '').replace('\\', '/'))
    return ('file', os.path.abspath(str(loc.get('path') or '')))



def _resolve_export_output_paths(custom_bank_path, has_custom, has_sources):
    """Resolve custom BNK file + shared audioww output root.

    ``Sound Bank Output`` is a FILE_PATH in Blender.  It must still remain
    meaningful on a source-only re-export, where there is no newly-created
    custom record in the current session.  Previously the selected path was
    discarded in that case, which caused the misleading output-folder error.
    """
    raw_text = str(custom_bank_path or '').strip()
    raw_output = os.path.abspath(os.path.expanduser(raw_text)) if raw_text else ''
    if (has_custom or has_sources) and not raw_output:
        raise RuntimeError('Sound Bank Output is required for changed/new sound Events')

    output_is_dir = False
    if raw_output:
        try:
            output_is_dir = os.path.isdir(raw_output)
        except Exception:
            output_is_dir = False
        if raw_text.rstrip()[-1:] in ('/', '\\'):
            output_is_dir = True

    custom_path = ''
    if has_custom:
        if output_is_dir:
            custom_path = os.path.join(raw_output, 'wot_blender_custom.bnk')
        else:
            custom_path = raw_output
            if custom_path and not custom_path.lower().endswith('.bnk'):
                custom_path += '.bnk'

    if raw_output:
        output_root = raw_output if output_is_dir else os.path.dirname(raw_output)
    else:
        output_root = ''
    if has_sources and not output_root:
        raise RuntimeError('Sound Bank Output folder could not be resolved for source-bank updates')
    return custom_path, output_root

def plan_prefab_bank_exports(root, context, custom_bank_path):
    """Plan source-owned override BNKs plus one custom bank for brand-new Events.

    Rules:
      * unchanged stock Event -> no BNK output
      * stock Event with audio-only edit -> full original source BNK override
      * new/source-less Event -> custom bank
      * imported HIRC edit with same Event identity -> source-bank override
      * imported Event rename -> new custom-bank Event using the edited HIRC graph
    """
    try:
        from ..prefab.resource import resource_from_object
        collection = resource_from_object(root)
    except Exception:
        collection = None
    if collection is None:
        raise RuntimeError('Prefab sound Collection was not found')

    names = prefab_event_names(root)
    if not names:
        return {'custom': None, 'sources': [], 'unchanged': [], 'audit': None}

    auto_import_prefab_events(root, context, force=True)
    project = load_project(collection)
    events = project.setdefault('events', {})
    missing = [name for name in names if not isinstance(events.get(name), dict)]
    if missing:
        raise RuntimeError(
            'Prefab Event(s) could not be resolved from WoT banks: %s' % ', '.join(missing[:8])
        )

    from .audio_edit import variant_has_edits
    from .bank_builder import topology_preservable
    from .bank_scanner import ensure_corpus_audit

    custom_records = []
    source_groups = {}
    unchanged = []
    needs_audit = False

    for name in names:
        rec = dict(events[name])
        mode = rec.get('mode')
        source = rec.get('source')
        if rec.get('force_custom_bank'):
            custom_records.append((name, rec)); needs_audit = True
            continue
        if source and rec.get('hirc_graph_dirty') and rec.get('hirc_graph'):
            key = _source_locator_key(rec)
            group = source_groups.setdefault(key, {
                'relative_path': _source_bank_relative_path(rec),
                'source': rec.get('source'),
                'records': [],
            })
            group['records'].append((name, rec)); needs_audit = True
            continue
        if mode == 'IMPORTED_BNK' and source:
            unchanged.append(name)
            continue
        if not source:
            if mode in {'DIRECT_AUDIO', 'EDITABLE_COPY', 'EDITABLE_VARIANTS'}:
                custom_records.append((name, rec))
                needs_audit = True
            else:
                unchanged.append(name)
            continue

        source_eid = int(rec.get('source_event_id') or rec.get('event_id') or fnv1_32(name)) & 0xFFFFFFFF
        target_eid = int(rec.get('event_id') or fnv1_32(name)) & 0xFFFFFFFF
        variants = variants_from_record(rec)
        audio_changed = any(variant_has_edits(v) for v in variants)
        topo_ok = topology_preservable(rec)
        identity_changed = target_eid != source_eid

        # Merely imported/opened stock Events remain owned by the shipped game bank.
        if not audio_changed and topo_ok and not identity_changed:
            unchanged.append(name)
            continue

        # Do not silently destroy authored Wwise semantics by flattening a stock
        # Event into the generic custom graph.
        if identity_changed:
            raise RuntimeError(
                'Imported stock Event %s was renamed. Keep its original Event identity or create a separate new custom Event.' % name
            )
        if not topo_ok:
            raise RuntimeError(
                'Imported stock Event %s changed its authored Sound topology. Audio/length replacement is supported, '
                'but adding/removing variants in the original Wwise graph is intentionally blocked for now.' % name
            )
        if not audio_changed:
            unchanged.append(name)
            continue

        key = _source_locator_key(rec)
        group = source_groups.setdefault(key, {
            'relative_path': _source_bank_relative_path(rec),
            'source': rec.get('source'),
            'records': [],
        })
        group['records'].append((name, rec))
        needs_audit = True

    audit = None
    if needs_audit:
        gp = game_path(context)
        audit = ensure_corpus_audit(gp, force=False)
        if custom_records:
            patched = []
            for name, rec in custom_records:
                rec = dict(rec)
                rec['_runtime_corpus_stamp'] = str(audit.get('stamp') or '')
                rec['_runtime_corpus_banks'] = int(audit.get('banks_parsed') or 0)
                rec['_runtime_corpus_hirc_types'] = len(audit.get('hirc_type_ids') or {})
                patched.append((name, rec))
            custom_records = patched

    custom_path, output_root = _resolve_export_output_paths(
        custom_bank_path, bool(custom_records), bool(source_groups)
    )

    source_outputs = []
    seen_dest = {}
    for key, group in source_groups.items():
        rel = group['relative_path'].replace('/', os.sep)
        dest = os.path.abspath(os.path.join(output_root, rel))
        old_key = seen_dest.get(dest.lower())
        if old_key is not None and old_key != key:
            raise RuntimeError(
                'Two different source banks map to the same output path %s. Preserve their audioww subdirectories.' % dest
            )
        seen_dest[dest.lower()] = key
        if custom_path and dest.lower() == custom_path.lower():
            raise RuntimeError('Custom BNK path collides with source-owned override %s' % dest)
        source_outputs.append({
            'path': dest,
            'relative_path': group['relative_path'],
            'source': group['source'],
            'records': group['records'],
        })

    return {
        'custom': ({'path': custom_path, 'records': custom_records} if custom_records else None),
        'sources': sorted(source_outputs, key=lambda x: x['relative_path'].lower()),
        'unchanged': unchanged,
        'audit': audit,
    }


def export_prefab_sound_banks(root, context, custom_bank_path):
    """Execute the ownership-preserving prefab BNK export plan."""
    from .bank_builder import build_bank, build_source_override_bank
    plan = plan_prefab_bank_exports(root, context, custom_bank_path)
    results = []

    custom = plan.get('custom')
    if custom:
        result = build_bank(custom['path'], custom['records'])
        result = dict(result)
        result['role'] = 'CUSTOM_NEW_EVENTS'
        # WoT does not automatically load arbitrary brand-new banks from
        # res_mods/audioww. Register only the custom bank in audio_mods.xml;
        # source-owned overrides retain the stock bank identity and must not be
        # double-loaded.
        from .audio_mods_xml import ensure_audio_mods_xml
        xml_path, xml_changed = ensure_audio_mods_xml(
            os.path.dirname(os.path.abspath(custom['path'])),
            [os.path.basename(custom['path'])],
        )
        result['audio_mods_xml'] = xml_path
        result['audio_mods_xml_changed'] = bool(xml_changed)
        results.append(result)

    for item in plan.get('sources') or []:
        result = build_source_override_bank(item['path'], item['records'])
        result = dict(result)
        result['role'] = 'SOURCE_BANK_OVERRIDE'
        result['relative_path'] = item['relative_path']
        results.append(result)

    return {
        'results': results,
        'unchanged': list(plan.get('unchanged') or []),
        'audit': plan.get('audit'),
        'custom_created': bool(custom),
        'source_override_count': len(plan.get('sources') or []),
    }
