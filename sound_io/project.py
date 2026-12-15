# -*- coding: utf-8 -*-
"""Persistent per-prefab Wwise project metadata stored on the prefab Collection.

Project v4 stores editable audio variants, per-Event HIRC 2..22 graphs and Pro bank-level orphan HIRC objects.
Old v1/v2 records are migrated lazily when read.
"""
import json
import os
import copy

PROJECT_VERSION = 4
PROP_PROJECT = 'wot_sound_project_json'


def empty_project():
    return {'version': PROJECT_VERSION, 'events': {}}


def load_project(collection):
    if collection is None:
        return empty_project()
    raw = getattr(collection, PROP_PROJECT, '') or ''
    if not raw:
        return empty_project()
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('project is not a dict')
        data.setdefault('version', PROJECT_VERSION)
        data.setdefault('events', {})
        return data
    except Exception:
        return empty_project()


def save_project(collection, project):
    if collection is None:
        return
    project = dict(project or {})
    project['version'] = PROJECT_VERSION
    project.setdefault('events', {})
    setattr(collection, PROP_PROJECT, json.dumps(project, ensure_ascii=False, separators=(',', ':')))


def event_record(collection, event_name):
    return load_project(collection).get('events', {}).get(str(event_name or ''))


def upsert_event(collection, event_name, record):
    project = load_project(collection)
    project.setdefault('events', {})[str(event_name)] = dict(record or {})
    save_project(collection, project)
    return project['events'][str(event_name)]


def remove_event(collection, event_name):
    project = load_project(collection)
    project.setdefault('events', {}).pop(str(event_name or ''), None)
    save_project(collection, project)


def _normalize_variant(v, index=0):
    out = dict(v or {})
    path = str(out.get('audio_path') or '')
    source = str(out.get('source_audio_path') or path)
    out.setdefault('variant_id', str(out.get('source_media_id') or out.get('media_id') or out.get('source_sound_id') or ('variant_%d' % index)))
    out.setdefault('name', os.path.basename(source) if source and ' :: ' not in source else ('Variant %d' % (index + 1)))
    out.setdefault('source_audio_path', source)
    out.setdefault('audio_path', path)
    out.setdefault('audio_backend', '')
    out.setdefault('audio_source_ext', os.path.splitext(path)[1].lower() if path else '')
    out.setdefault('audio_edit', {})
    out.setdefault('weight', 50000)
    return out


def variants_from_record(rec):
    if not rec:
        return []
    raw = rec.get('variants')
    if isinstance(raw, list):
        return [_normalize_variant(v, i) for i, v in enumerate(raw) if isinstance(v, dict)]
    # v1 legacy single-audio record.
    if rec.get('audio_path'):
        return [_normalize_variant({
            'variant_id': 'legacy_audio_0',
            'name': os.path.basename(str(rec.get('source_audio_path') or rec.get('audio_path') or 'Audio')),
            'source_audio_path': rec.get('source_audio_path') or rec.get('audio_path'),
            'audio_path': rec.get('audio_path'),
            'audio_backend': rec.get('audio_backend', ''),
            'audio_source_ext': rec.get('audio_source_ext', ''),
            'audio_edit': dict(rec.get('audio_edit') or {}),
            'weight': 50000,
        }, 0)]
    return []


# Compatibility name used by the audio engine.
def record_variants(rec):
    return variants_from_record(rec)


def selected_variant_index(rec):
    variants = variants_from_record(rec)
    if not variants:
        return -1
    try:
        idx = int((rec or {}).get('selected_variant', 0) or 0)
    except Exception:
        idx = 0
    return max(0, min(len(variants) - 1, idx))


def _record_topology_changed(rec):
    if not rec or not rec.get('source'):
        return False
    origin = [int(x) for x in (rec.get('origin_media_ids') or rec.get('preview_media_ids') or [])]
    variants = variants_from_record(rec)
    mids = [int(v.get('original_media_id') or v.get('media_id') or 0) for v in variants]
    try:
        authored_count = int(rec.get('authored_variant_count') or len(origin))
    except Exception:
        authored_count = len(origin)
    return (not origin or origin != mids or authored_count != len(variants) or
            any(v.get('kind') != 'IMPORTED_WEM' or not int(v.get('sound_id') or 0) for v in variants))


def _record_audio_edited(rec):
    try:
        from .audio_edit import variant_has_edits
        return any(variant_has_edits(v) for v in variants_from_record(rec))
    except Exception:
        return False


def record_needs_bank_export(rec):
    rec = dict(rec or {})
    mode = rec.get('mode')
    if rec.get('hirc_graph_dirty'):
        return True
    if mode == 'IMPORTED_BNK':
        return False
    if mode == 'DIRECT_AUDIO' and not rec.get('source'):
        return True
    if not rec.get('source'):
        return mode in {'EDITABLE_COPY', 'EDITABLE_VARIANTS'}
    # Imported stock Events only need an override bank when the user actually
    # edits audio or changes authored topology/identity. Merely importing or
    # opening the waveform editor stays on the original game bank.
    source_eid = int(rec.get('source_event_id') or rec.get('event_id') or 0) & 0xFFFFFFFF
    target_eid = int(rec.get('event_id') or source_eid) & 0xFFFFFFFF
    return (_record_audio_edited(rec) or _record_topology_changed(rec) or target_eid != source_eid)


def custom_events(collection):
    # Compatibility helper: returns only Events which truly require generated
    # bank output. Source-owned stock Events are later routed back to their own
    # original BNK by prefab_bridge.export_prefab_sound_banks().
    out = []
    for name, rec in load_project(collection).get('events', {}).items():
        if record_needs_bank_export(rec):
            out.append((name, rec))
    return out


def needs_bank_export(collection):
    return bool(custom_events(collection))


def ensure_hirc_graph(collection, event_name):
    """Create/synchronize the editable HIRC 2..22 graph for an Event."""
    name = str(event_name or '')
    project = load_project(collection)
    rec = dict(project.setdefault('events', {}).get(name, {}) or {})
    if not rec:
        raise RuntimeError('Event not found: %s' % name)
    from .hirc_graph import ensure_record_graph
    rec, graph = ensure_record_graph(rec, name, variants_from_record(rec))
    project['events'][name] = rec
    save_project(collection, project)
    return graph


def update_hirc_graph(collection, event_name, graph, dirty=True):
    name = str(event_name or '')
    project = load_project(collection)
    rec = dict(project.setdefault('events', {}).get(name, {}) or {})
    if not rec:
        raise RuntimeError('Event not found: %s' % name)
    rec['hirc_graph'] = dict(graph or {})
    if dirty:
        rec['hirc_graph_dirty'] = True
    project['events'][name] = rec
    save_project(collection, project)
    return rec


def normalized_bank_path(collection, prefab_path=None):
    raw = str(getattr(collection, 'wot_sound_bank_output', '') or '').strip()
    if raw:
        from ..wot_vfs.path_picker import export_target_path
        return export_target_path(raw)
    if prefab_path and needs_bank_export(collection):
        base, _ = os.path.splitext(os.path.abspath(prefab_path))
        return base + '.bnk'
    return ''


def rename_editable_event(collection, old_name, new_name):
    old_name = str(old_name or '').strip(); new_name = str(new_name or '').strip()
    if not old_name or not new_name or old_name == new_name:
        return False
    project = load_project(collection); events = project.setdefault('events', {})
    rec = events.get(old_name)
    if not rec or rec.get('mode') not in {'DIRECT_AUDIO', 'EDITABLE_COPY', 'EDITABLE_VARIANTS'} or new_name in events:
        return False
    rec = dict(rec); rec['event_name'] = new_name
    try:
        from .wwise_offline_core import fnv1_32
        rec['event_id'] = fnv1_32(new_name)
    except Exception:
        pass
    events[new_name] = rec; events.pop(old_name, None); save_project(collection, project); return True


# ---------------------------------------------------------------------------
# Shared HIRC project graph helpers (v4)
# ---------------------------------------------------------------------------

def _oid(obj):
    try:
        return int((obj or {}).get('object_id', 0) or 0) & 0xFFFFFFFF
    except Exception:
        return 0


def _tid(obj):
    try:
        return int((obj or {}).get('type_id', 0) or 0)
    except Exception:
        return 0


def project_event_names(collection):
    return list(load_project(collection).get('events', {}).keys())


def _copy_shared_object_for_local(source, local=None):
    """Copy one HIRC object while preserving the event-local role label.

    The same authored HIRC ID can be present in several imported Event closures.
    Its binary/control state is shared, but each Event record may use a different
    local role (notably ``variant:N`` for Sound objects).  Keeping the local role
    makes AUDIO <-> Sound matching stable while every editable parameter remains
    one logical object across the project.
    """
    out = copy.deepcopy(source or {})
    if local and local.get('role'):
        out['role'] = local.get('role')
    return out


def propagate_hirc_graph(collection, source_event_name, graph, dirty=True):
    """Save ``graph`` and synchronize equal HIRC IDs across all Event records."""
    name = str(source_event_name or '')
    project = load_project(collection)
    events = project.setdefault('events', {})
    source_rec = dict(events.get(name, {}) or {})
    if not source_rec:
        raise RuntimeError('Event not found: %s' % name)
    source_rec['hirc_graph'] = copy.deepcopy(graph or {})
    if dirty:
        source_rec['hirc_graph_dirty'] = True
    events[name] = source_rec

    # Only explicitly rebuilt/new HIRC objects are shared authoring changes.
    # Event closures also contain many untouched parent/bus/mixer objects purely
    # as context; propagating those copies made unrelated Event records dirty and
    # could later manufacture contradictory source-bank replacements.
    changed = {
        (_tid(o), _oid(o)): o
        for o in (graph or {}).get('objects', [])
        if _oid(o) and (o.get('rebuild_from_controls') or not o.get('source_payload_hex'))
    }
    if changed:
        for other_name, raw in list(events.items()):
            if other_name == name:
                continue
            rec = dict(raw or {})
            og = copy.deepcopy(rec.get('hirc_graph') or {})
            objs = og.get('objects') or []
            touched = False
            for i, local in enumerate(objs):
                src = changed.get((_tid(local), _oid(local)))
                if src is None:
                    continue
                objs[i] = _copy_shared_object_for_local(src, local)
                touched = True
            if touched:
                og['objects'] = objs
                rec['hirc_graph'] = og
                # Shared HIRC state is project-global, but export dirtiness is
                # event-local.  Updating another Event's contextual copy must
                # NOT make that Event an independent source-bank edit.  The
                # initiating Event already carries hirc_graph_dirty and one
                # canonical replacement is enough to patch the shared object in
                # the source BNK.  Preserve an existing dirty flag only when
                # that other Event already had its own explicit edits.
                events[other_name] = rec
    save_project(collection, project)
    return events[name]


def _graph_forward_refs(obj, objects):
    p = (obj or {}).get('params') or {}
    tid = _tid(obj)
    refs = []
    if tid == 4:
        refs += [int(x) & 0xFFFFFFFF for x in (p.get('actions') or [])]
    elif tid == 3:
        target = int(p.get('target_id', 0) or 0) & 0xFFFFFFFF
        from .hirc_graph import action_owns_playback
        if target and action_owns_playback(obj):
            refs.append(target)
    else:
        refs += [int(x) & 0xFFFFFFFF for x in (p.get('children') or [])]
    # parent-id authored families can omit explicit child lists
    oid = _oid(obj)
    for candidate in objects:
        cp = (candidate.get('params') or {})
        cn = cp.get('node') or {}
        parent = int(cn.get('parent_id', cp.get('parent_id', 0)) or 0) & 0xFFFFFFFF
        if parent == oid:
            refs.append(_oid(candidate))
    return refs


def _event_closure_objects(graph, root_id, owner_name=None):
    objects = list((graph or {}).get('objects') or [])
    by_id = {_oid(o): o for o in objects if _oid(o)}
    root_id = int(root_id or 0) & 0xFFFFFFFF
    active, stack = set(), [root_id] if root_id else []
    # A Pro graph contains the whole bank, but foreign reference targets must
    # not acquire a second Event's variant indices on split/reopen.
    owners=(graph or {}).get('object_owners') or {}
    def foreign(oid):
        names=owners.get(str(oid),[])
        return bool(owner_name is not None and names and owner_name not in names)
    while stack:
        oid = int(stack.pop() or 0) & 0xFFFFFFFF
        if not oid or oid in active or oid not in by_id:
            continue
        active.add(oid)
        obj=by_id[oid]
        refs=_graph_forward_refs(obj, objects)
        if _tid(obj)==3:
            p=obj.get('params') or {}; target=int(p.get('target_id',0) or 0)&0xffffffff
            if foreign(target): refs=[v for v in refs if v!=target]
        stack.extend(refs)

    # Parent mixers are inherited context, but do not pull in their sibling tree.
    for oid in list(active):
        cur = by_id.get(oid)
        guard = set()
        while cur is not None:
            p = cur.get('params') or {}; n = p.get('node') or {}
            parent = int(n.get('parent_id', p.get('parent_id', 0)) or 0) & 0xFFFFFFFF
            if not parent or parent in guard or parent not in by_id:
                break
            guard.add(parent); active.add(parent); cur = by_id.get(parent)

    # Shared routing/FX resources referenced by an active object are closure data.
    for oid in list(active):
        obj = by_id.get(oid) or {}; p = obj.get('params') or {}; n = p.get('node') or {}
        for rid in (n.get('output_bus_id', 0), n.get('attenuation_id', 0),
                    p.get('override_bus_id', 0), p.get('fx_id', 0)):
            rid = int(rid or 0) & 0xFFFFFFFF
            if rid in by_id and not foreign(rid):
                active.add(rid)
        for slot in ((n.get('fx') or {}).get('slots') or []):
            rid = int(slot.get('fx_id', 0) or 0) & 0xFFFFFFFF
            if rid in by_id and not foreign(rid):
                active.add(rid)
    for oid,obj in by_id.items():
        if _tid(obj) in (8,14,16,17,18) and owner_name is not None and owner_name in owners.get(str(oid),[]):
            active.add(oid)
    return [copy.deepcopy(o) for o in objects if _oid(o) in active]


def bank_graph_from_project(collection, project=None):
    """Merge every Event graph into one deduplicated Pro/Bank graph."""
    from .hirc_graph import ensure_record_graph
    project = load_project(collection) if project is None else project
    events = project.setdefault('events', {})
    merged = []
    index = {}
    event_names = {}
    owners = {}
    changed_records = False
    for name, raw in list(events.items()):
        rec = dict(raw or {})
        graph=rec.get('hirc_graph')
        if not graph or graph.get('auto_topology'):
            rec, graph = ensure_record_graph(rec, name, variants_from_record(rec))
        if rec != raw:
            events[name] = rec; changed_records = True
        root = int(graph.get('root_event_id', rec.get('event_id', 0)) or 0) & 0xFFFFFFFF
        if root:
            event_names[str(root)] = str(name)
        for obj in graph.get('objects') or []:
            key = (_tid(obj), _oid(obj))
            if not key[1]:
                continue
            owners.setdefault(str(key[1]), [])
            if name not in owners[str(key[1])]:
                owners[str(key[1])].append(name)
            candidate = obj
            # Imported Event payloads do not carry Wwise string names. The
            # per-Event graph therefore starts with a technical label such as
            # `Event 1319618057`. In Bank/Pro mode the project key is the
            # authoritative callable Event name and must be what the user sees
            # and what APPLY writes back.
            if _tid(candidate) == 4 and _oid(candidate) == root:
                candidate=dict(candidate,name=str(name))
            if key not in index:
                index[key] = len(merged); merged.append(copy.deepcopy(candidate))
            else:
                # Prefer an explicitly rebuilt/edited instance over preserved raw.
                current = merged[index[key]]
                if candidate.get('rebuild_from_controls') and not current.get('rebuild_from_controls'):
                    merged[index[key]] = copy.deepcopy(candidate)
                elif _tid(candidate) == 4 and _oid(candidate) == root:
                    # Event names are project metadata, not HIRC payload bytes.
                    merged[index[key]]['name'] = str(name)
    # Pro-mode can intentionally author shared/unattached HIRC before wiring it
    # into an Event. Preserve those objects at project scope so APPLY/reopen does
    # not silently discard them.
    for obj in list(project.get('bank_orphans') or []):
        key = (_tid(obj), _oid(obj))
        if not key[1]:
            continue
        owners.setdefault(str(key[1]), [])
        if key not in index:
            index[key] = len(merged); merged.append(copy.deepcopy(obj))
    if changed_records:
        save_project(collection, project)
    return {
        'version': 1,
        'preset': 'BANK_PROJECT_GRAPH',
        'bank_mode': True,
        'auto_topology': False,
        'objects': merged,
        'root_event_id': 0,
        'selected': 0 if merged else -1,
        'event_names': event_names,
        'object_owners': owners,
    }


def apply_bank_graph(collection, graph):
    """Split a Pro/Bank graph back into per-Event project records.

    Event HIRC objects are the bank roots.  Removing an Event node removes its
    project record.  New Event nodes create DIRECT_AUDIO records with no media;
    users then add media from that Event's normal AUDIO editor.
    """
    from .wwise_offline_core import fnv1_32
    project = load_project(collection)
    old_events = dict(project.setdefault('events', {}) or {})
    old_by_id = {}
    for name, rec in old_events.items():
        try:
            eid = int(rec.get('event_id') or rec.get('source_event_id') or fnv1_32(name)) & 0xFFFFFFFF
        except Exception:
            eid = fnv1_32(name)
        old_by_id[eid] = (name, rec)

    event_nodes = [o for o in (graph or {}).get('objects', []) if _tid(o) == 4]
    # Pro-mode rename changes the Event ID because WoT addresses Events by the
    # FNV hash of their visible name. Keep an explicit new-id -> old-id bridge so
    # media/variant/source ownership survives that identity change.
    rename_ids = {}
    for new_id, old_id in dict((graph or {}).get('event_renames') or {}).items():
        try: rename_ids[int(new_id) & 0xFFFFFFFF] = int(old_id) & 0xFFFFFFFF
        except Exception: pass
    renamed_names = {}
    new_events = {}
    used_names = set()
    for ev in event_nodes:
        eid = _oid(ev)
        name = str(ev.get('name') or '').strip() or ('event_%u' % eid)
        # Event names are unique project keys.  Preserve a stable readable suffix
        # rather than silently overwriting another Event with the same name.
        base = name; n = 2
        while name in used_names:
            name = '%s_%d' % (base, n); n += 1
        used_names.add(name)
        lookup_id = eid
        if lookup_id not in old_by_id and lookup_id in rename_ids:
            lookup_id = rename_ids[lookup_id]
        old_name, old_rec = old_by_id.get(lookup_id, (None, {}))
        # Recovery for projects touched by the older Pro-mode UI: imported Event
        # nodes used their technical `Event <id>` label as if it were the real
        # Wwise Event name. Preserve the known project name for that exact ID.
        if old_name and name in {'Event %u' % eid, 'Event %d' % eid, 'event_%u' % eid}:
            name = str(old_name)
        rec = dict(old_rec or {})
        if old_name and old_name != name:
            renamed_names[str(old_name)] = name
            # A renamed imported Event cannot replace the shipped source-bank
            # Event in-place because its callable ID changes. Export it as a new
            # custom Event while still reading its original WEM/media from the
            # remembered source bank.
            if rec.get('source'):
                rec['force_custom_bank'] = True
        rec['event_name'] = name
        rec['event_id'] = eid
        if not rec:
            rec['mode'] = 'DIRECT_AUDIO'; rec['variants'] = []; rec['selected_variant'] = -1
        elif not rec.get('mode'):
            rec['mode'] = 'DIRECT_AUDIO' if not rec.get('source') else 'IMPORTED_BNK'
        closure = _event_closure_objects(graph, eid, old_name or name)
        local_graph = {
            'version': 1,
            'preset': 'BANK_PROJECT_EVENT',
            'auto_topology': False,
            'objects': closure,
            'root_event_id': eid,
            'selected': next((i for i, o in enumerate(closure) if _tid(o) == 4 and _oid(o) == eid), 0),
        }
        # Restore event-local Sound roles from the previous graph when possible.
        old_roles = {}
        if old_rec:
            for o in ((old_rec.get('hirc_graph') or {}).get('objects') or []):
                old_roles[(_tid(o), _oid(o))] = o.get('role')
        for o in local_graph['objects']:
            role = old_roles.get((_tid(o), _oid(o)))
            if role:
                o['role'] = role
        sound_ids={_oid(o) for o in closure if _tid(o)==2}
        rec['variants']=[v for v in variants_from_record(rec) if not int(v.get('sound_id') or 0) or int(v.get('sound_id') or 0) in sound_ids]
        rec['selected_variant']=min(int(rec.get('selected_variant',0)),len(rec['variants'])-1)
        rec['hirc_graph'] = local_graph
        rec['hirc_graph_dirty'] = True
        new_events[name] = rec

    project['events'] = new_events
    covered = set()
    for rec in new_events.values():
        for obj in ((rec.get('hirc_graph') or {}).get('objects') or []):
            if _oid(obj): covered.add((_tid(obj), _oid(obj)))
    project['bank_orphans'] = [
        copy.deepcopy(obj) for obj in ((graph or {}).get('objects') or [])
        if _oid(obj) and (_tid(obj), _oid(obj)) not in covered
    ]
    save_project(collection, project)
    return {
        'events': new_events,
        'removed_names': [n for n in old_events if n not in new_events],
        'added_names': [n for n in new_events if n not in old_events],
        'renamed_names': renamed_names,
    }
