# -*- coding: utf-8 -*-
"""Build WoT/Wwise v150 banks from the Blender Wwise editor.

Imported stock graphs may still be preserved byte-for-byte when untouched, but
new/custom Events are synthesized directly from the HIRC 2..22 editor model.
No game-bank donor HIRC graph is required or cloned.
"""
import os
from pathlib import Path

from .wwise_offline_core import (
    WWISE_V150, WOT_V150_XOR, Bank, Chunk, HircObject,
    fnv1_32, p32, u32, graph_closure, object_references,
    serialize_hirc, build_stid, build_media_chunks, sha256_bytes,
)
from .bank_scanner import bank_from_locator
from .audio_convert import audio_file_to_wem_blob, wave_format_tag
from .audio_edit import variant_has_edits, bake_variant_audio
from .project import record_variants
from .hirc_graph import (ensure_record_graph, graph_to_hirc_objects, action_target_types,
                         ACTION_KIND_TO_CODE, ACTION_GAME_SYNC_KINDS, action_owns_playback)

_DEFAULT_HASH = bytes.fromhex('0d4891fdb64be18f22ad86aff75dc34d')
_PCM_PLUGIN_ID = 0x00010001


def _unique_id(seed, used):
    i = 0
    while True:
        text = seed if i == 0 else '%s#%d' % (seed, i)
        value = fnv1_32(text)
        if value and value not in used:
            used.add(value)
            return value
        i += 1


def _make_bkhd(output_name, template_bank=None):
    bank_id = fnv1_32(Path(output_name).stem)
    alt = template_bank.header.alt_values if template_bank else 16
    project = template_bank.header.project_id if template_bank else 1453
    bank_type = template_bank.header.bank_type if template_bank else 0
    bank_hash = template_bank.header.bank_hash if template_bank else _DEFAULT_HASH
    padding = template_bank.header.padding if template_bank else b'\0\0\0\0'
    vals = [WWISE_V150, bank_id, fnv1_32('sfx'), alt]
    vals = [vals[i] ^ WOT_V150_XOR[i] for i in range(4)]
    return b''.join(p32(x) for x in vals) + p32(project) + p32(bank_type) + bank_hash + padding, bank_id


def _variant_media_blob(event_rec, variant):
    # Untouched imported WEMs stay byte-identical when their original graph is
    # also preserved. Any edited/direct path is baked to PCM first and then
    # wrapped by audio_file_to_wem_blob as WAVEFORMATEXTENSIBLE PCM WEM -- the
    # exact container proven to play in WoT 2.3.1.3 runtime tests.
    if variant.get('kind') == 'IMPORTED_WEM' and not variant_has_edits(variant):
        bank = bank_from_locator(event_rec.get('source'))
        mid = int(variant.get('original_media_id') or variant.get('media_id') or 0)
        blob = bank.media().get(mid)
        if blob is None:
            raise RuntimeError('Original WEM missing for imported variant: %u' % mid)
        return blob
    return audio_file_to_wem_blob(bake_variant_audio(event_rec, variant, force=False))


def _structure_preserved(rec):
    if not rec.get('source'):
        return False
    origin = [int(x) for x in (rec.get('origin_media_ids') or rec.get('preview_media_ids') or [])]
    variants = record_variants(rec)
    mids = [int(v.get('original_media_id') or v.get('media_id') or 0) for v in variants]
    return (bool(origin) and origin == mids
            and all(v.get('kind') == 'IMPORTED_WEM' for v in variants)
            and all(not variant_has_edits(v) for v in variants))


def _topology_preservable(rec):
    """True when an imported Event keeps the authored Sound-slot topology.

    Audio edits are allowed here.  For every WoT HIRC family (Switch/Blend/
    Music/Motion/etc.) the safest edit is to keep the graph bytes untouched and
    patch only the CAkSound source header for the specific authored Sound slot.
    """
    if not rec.get('source'):
        return False
    origin = [int(x) for x in (rec.get('origin_media_ids') or rec.get('preview_media_ids') or [])]
    variants = record_variants(rec)
    mids = [int(v.get('original_media_id') or v.get('media_id') or 0) for v in variants]
    if not origin or origin != mids or len(origin) != len(variants):
        return False
    try:
        authored_count = int(rec.get('authored_variant_count') or len(origin))
    except Exception:
        authored_count = len(origin)
    if authored_count != len(variants):
        return False
    return all(v.get('kind') == 'IMPORTED_WEM' and int(v.get('sound_id') or 0) for v in variants)


def _event_has_complex_topology(bank, event_id):
    closure = graph_closure(bank, [int(event_id) & 0xFFFFFFFF])
    simple = {'Event', 'Action', 'Sound', 'RandomSequenceContainer', 'ActorMixer', 'Attenuation', 'LayerContainer'}
    return not set((closure.get('type_counts') or {}).keys()).issubset(simple)


def _build_editor_event(event_name, rec, output_bank_id, used):
    """Build a custom Event directly from editor controls (zero donor HIRC)."""
    variants = record_variants(rec)
    rec2, graph = ensure_record_graph(rec, event_name, variants)
    objects_spec = list(graph.get('objects') or [])
    if not objects_spec:
        raise RuntimeError('HIRC graph is empty: %s' % event_name)

    # Root Event identity follows the prefab Event name/record. The graph editor
    # stores stable object IDs for all other objects.
    expected_event_id = int(rec.get('event_id') or fnv1_32(event_name)) & 0xFFFFFFFF
    roots = [o for o in objects_spec if int(o.get('type_id', 0)) == 4]
    root = next((o for o in roots if int(o.get('object_id', 0)) == int(graph.get('root_event_id', 0) or 0)), roots[0] if roots else None)
    if root is None:
        raise RuntimeError('HIRC graph has no Event root: %s' % event_name)
    old_root_id = int(root.get('object_id', 0)) & 0xFFFFFFFF
    if old_root_id != expected_event_id:
        # Renaming a custom Event updates only references that are part of the
        # editable graph model; imported opaque objects never take this path.
        root['object_id'] = expected_event_id
        graph['root_event_id'] = expected_event_id
        for o in objects_spec:
            p = o.get('params') or {}
            if int(p.get('target_id', 0) or 0) == old_root_id: p['target_id'] = expected_event_id
            for key in ('children', 'actions'):
                if isinstance(p.get(key), list): p[key] = [expected_event_id if int(x)==old_root_id else x for x in p[key]]

    if not variants:
        actions={int(o.get('object_id',0))&0xffffffff:o for o in objects_spec if int(o.get('type_id',0))==3}
        linked=[actions.get(int(a)&0xffffffff) for a in (root.get('params') or {}).get('actions',[])]
        def valid_no_media_action(a):
            if a is None: return False
            p=a.get('params') or {}; kind=str(p.get('kind','PLAY')).upper()
            if kind in ACTION_GAME_SYNC_KINDS:
                keys={'SET_STATE':('state_group_id','state_id'),'SET_SWITCH':('switch_group_id','switch_id'),'SET_RTPC':('rtpc_id',),'RESET_RTPC':('rtpc_id',)}[kind]
                return all(int(p.get(k,0) or 0) for k in keys)
            allowed=action_target_types(kind)
            return bool(allowed and int(p.get('target_id',0) or 0))
        if not linked or any(not valid_no_media_action(a) for a in linked):
            raise RuntimeError('Event has no sound variants or valid target/control Actions: %s' % event_name)
        if any(int(o.get('type_id',0))==2 for o in objects_spec):
            raise RuntimeError('Control-only Event must reference a Sound owned by another Event, not duplicate it: %s' % event_name)


    graph_ids = []
    for o in objects_spec:
        oid = int(o.get('object_id', 0)) & 0xFFFFFFFF
        if not oid:
            raise RuntimeError('HIRC object has zero ID in Event %s' % event_name)
        if oid in graph_ids or oid in used:
            raise RuntimeError('HIRC ID collision in Event %s: %u' % (event_name, oid))
        graph_ids.append(oid)
    used.update(graph_ids)

    media = {}; order = []; media_by_variant = {}
    for i, variant in enumerate(variants):
        mid = _unique_id('%s:media:%d' % (event_name, i), used)
        blob = _variant_media_blob(rec, variant)
        tag = wave_format_tag(blob)
        if tag not in (0xFFFE, 0xFFFF, 1, 2, 3, 0x11):
            raise RuntimeError('Unsupported WEM format for %s variant %d' % (event_name, i + 1))
        media[mid] = blob; order.append(mid); media_by_variant[i] = (mid, len(blob), _PCM_PLUGIN_ID if tag == 0xFFFE else None)

    # Work on a graph copy with any root-id update above.
    graph = dict(graph); graph['objects'] = objects_spec
    objects = graph_to_hirc_objects(graph, output_bank_id, media_by_variant)
    if not any(o.type_id == 4 and o.object_id == expected_event_id for o in objects):
        raise RuntimeError('Serialized HIRC graph lost Event root %u' % expected_event_id)
    return objects, media, order



def _validate_authored_action_target(obj, object_map):
    if obj.type_id!=3 or len(obj.payload)<7: return
    raw=int.from_bytes(obj.payload[:2],'little'); code=raw & 0xff00
    kind=next((k for k,v in ACTION_KIND_TO_CODE.items() if v==code),None)
    allowed=action_target_types(kind) if kind else None
    if not allowed: return
    if kind not in {'PLAY','PLAY_EVENT'} and (raw & 0xff) not in (2,3): return
    target=u32(obj.payload,2)
    if target not in object_map or object_map[target].type_id not in allowed:
        raise RuntimeError('%s Action %u targets missing/incompatible HIRC %u; include the target Event in the same exported BNK' % (kind,obj.object_id,target))

def build_bank(output_path, event_records):
    output_path = os.path.abspath(os.path.expanduser(output_path))
    if not output_path.lower().endswith('.bnk'):
        output_path += '.bnk'
    os.makedirs(os.path.dirname(output_path) or '.', exist_ok=True)
    event_records = [(str(name), dict(rec or {})) for name, rec in event_records]

    # Resolve/cached source banks once.
    source_cache = {}
    def get_bank(loc):
        key = repr(loc)
        if key not in source_cache:
            source_cache[key] = bank_from_locator(loc)
        return source_cache[key]

    sources = []
    for name, rec in event_records:
        if rec.get('source'):
            bank = get_bank(rec['source'])
            sources.append((name, rec, bank))
    # Source bank metadata is reused when available; a source-less custom bank
    # uses the v150 WoT defaults in _make_bkhd. No donor graph is required.
    template = sources[0][2] if sources else None

    bkhd, bank_id = _make_bkhd(os.path.basename(output_path), template)
    used = set()
    out_objects = []
    object_by_id = {}
    media = {}
    media_order = []
    authored_control_ids=set()
    explicit_reference_checks=[]

    # 1) Imported Events: preserve every HIRC class as opaque authored bytes.
    #    When only the audio changes, patch *only* CAkSound source fields. This
    #    works for Switch/Blend/Music/Motion and future opaque object types
    #    without reconstructing their binary layouts.
    for event_name, rec, bank in sources:
        mode = rec.get('mode')
        preserve = (not rec.get('hirc_graph_dirty')) and (mode == 'IMPORTED_BNK' or (
            mode in {'EDITABLE_VARIANTS', 'EDITABLE_COPY'} and _topology_preservable(rec)
        ))
        if not preserve:
            # Topology/HIRC edits are handled by the explicit editor-graph path
            # below instead of cloning a generic graph.
            continue

        source_eid = int(rec.get('source_event_id') or rec.get('event_id') or fnv1_32(event_name)) & 0xFFFFFFFF
        target_eid = int(rec.get('event_id') or fnv1_32(event_name)) & 0xFFFFFFFF
        closure = graph_closure(bank, [source_eid])
        selected = set(closure['hirc_ids'])

        # Renaming a root Event is safe only when nothing inside its own closure
        # points back to the Event object. Rather than guessing an opaque field,
        # fail safe if such an unusual topology is encountered.
        if target_eid != source_eid:
            for oid in closure['hirc_ids']:
                if oid == source_eid:
                    continue
                obj = bank.object_map()[oid]
                for ref in object_references(bank, obj, include_media=False):
                    if ref['kind'] == 'hirc' and ref['value'] == source_eid:
                        raise RuntimeError(
                            'Cannot safely rename Event %s: authored graph contains an inbound Event reference '
                            'from HIRC %u. Original graph is preserved instead of guessing this opaque field.' %
                            (event_name, oid)
                        )

        variants = record_variants(rec)
        by_sound = {}
        if mode in {'EDITABLE_VARIANTS', 'EDITABLE_COPY'}:
            for variant in variants:
                sid = int(variant.get('sound_id') or 0)
                if sid:
                    by_sound[sid] = variant

        # Preserve source DIDX order for every media item in the closure.
        source_media = bank.media()
        closure_media = set(closure['media_ids'])
        for entry in bank.didx_entries():
            mid = int(entry.media_id)
            if mid not in closure_media or mid not in source_media:
                continue
            blob = source_media[mid]
            if mid in media and media[mid] != blob:
                raise RuntimeError('WEM ID collision while merging imported Events: %u' % mid)
            if mid not in media_order:
                media_order.append(mid)
            media[mid] = blob
            used.add(mid)

        edited_sound_ids = set()
        for obj in bank.hirc_objects():
            if obj.object_id not in selected:
                continue
            payload = bytearray(obj.payload)

            if obj.type_id == 3 and len(payload) >= 14 and u32(payload, 10) == bank.header.bank_id:
                payload[10:14] = p32(bank_id)

            variant = by_sound.get(int(obj.object_id)) if obj.type_id == 2 else None
            if variant is not None and variant_has_edits(variant):
                if len(payload) < 14:
                    raise RuntimeError('CAkSound %u is too short for safe source patching' % obj.object_id)
                blob = _variant_media_blob(rec, variant)
                if wave_format_tag(blob) != 0xFFFE:
                    raise RuntimeError(
                        'Edited imported Event %s must bake to runtime-proven WAVEFORMATEXTENSIBLE PCM-WEM' % event_name
                    )
                new_mid = _unique_id('%s:opaque_media:%u' % (event_name, obj.object_id), used)
                payload[0:4] = p32(_PCM_PLUGIN_ID)
                payload[5:9] = p32(new_mid)
                payload[9:13] = p32(len(blob))
                media[new_mid] = blob
                media_order.append(new_mid)
                edited_sound_ids.add(int(obj.object_id))

            new_id = target_eid if (obj.type_id == 4 and obj.object_id == source_eid) else obj.object_id
            new_obj = HircObject(obj.type_id, new_id, bytes(payload), len(out_objects))
            old = object_by_id.get(new_obj.object_id)
            if old is not None:
                if old.type_id != new_obj.type_id or old.payload != new_obj.payload:
                    raise RuntimeError(
                        'HIRC ID collision while merging opaque imported Events: %u. '
                        'Exporter refuses to remap an unproven complex graph.' % new_obj.object_id
                    )
                continue
            object_by_id[new_obj.object_id] = new_obj
            out_objects.append(new_obj)
            used.add(new_obj.object_id)

        expected_edited = {
            int(v.get('sound_id') or 0) for v in variants if variant_has_edits(v)
        }
        expected_edited.discard(0)
        if expected_edited != edited_sound_ids:
            missing = sorted(expected_edited - edited_sound_ids)
            raise RuntimeError(
                'Imported Event %s audio edit could not be matched to authored CAkSound object(s): %s' %
                (event_name, ', '.join(str(x) for x in missing))
            )

    # 2) New/edited Events: serialize the HIRC editor graph directly.
    for event_name, rec in event_records:
        mode = rec.get('mode')
        custom = (mode == 'DIRECT_AUDIO' or bool(rec.get('hirc_graph_dirty')) or (
            mode in {'EDITABLE_COPY', 'EDITABLE_VARIANTS'} and not _topology_preservable(rec)
        ))
        if not custom:
            continue
        if rec.get('source') and not rec.get('hirc_graph_dirty'):
            source_bank = get_bank(rec['source'])
            source_eid = int(rec.get('source_event_id') or rec.get('event_id') or fnv1_32(event_name)) & 0xFFFFFFFF
            if _event_has_complex_topology(source_bank, source_eid):
                raise RuntimeError(
                    'Event %s has a complex imported graph. Open HIRC GRAPH and explicitly convert/edit it before changing topology.' % event_name
                )
        objects, mm, order = _build_editor_event(event_name, rec, bank_id, used)
        specs={int(o.get('object_id',0))&0xffffffff:o for o in (rec.get('hirc_graph') or {}).get('objects',[])}
        for obj in objects:
            spec=specs.get(obj.object_id,{})
            if obj.type_id==3 and (not spec.get('source_payload_hex') or spec.get('rebuild_from_controls')): authored_control_ids.add(obj.object_id)
            for key,rid in (spec.get('bank_reference_fields') or {}).items():
                explicit_reference_checks.append((obj.object_id,key,int(rid)))
            if obj.object_id in object_by_id:
                raise RuntimeError('HIRC ID collision: %u' % obj.object_id)
            object_by_id[obj.object_id] = HircObject(
                obj.type_id, obj.object_id, obj.payload, len(out_objects)
            )
            out_objects.append(object_by_id[obj.object_id])
        for mid in order:
            if mid in media and media[mid] != mm[mid]:
                raise RuntimeError('WEM ID collision: %u' % mid)
            media[mid] = mm[mid]
            if mid not in media_order:
                media_order.append(mid)

    # Exact action targets must exist in the resulting bank. The generic
    # reference miner only detects IDs that already exist, not missing IDs.
    for obj in out_objects:
        if obj.object_id not in authored_control_ids or obj.type_id!=3 or len(obj.payload)<7: continue
        _validate_authored_action_target(obj,object_by_id)

    for oid,key,rid in explicit_reference_checks:
        types={14} if key.endswith('attenuation_id') else {16,17} if key.endswith('fx_id') else {8,18}
        target=object_by_id.get(rid)
        if target is None or target.type_id not in types:
            raise RuntimeError('HIRC %u references missing/incompatible %s %u; export its owner Event too' % (oid,key,rid))

    if not out_objects:
        raise RuntimeError('No Events selected for sound bank export')

    alignment = (template.media_alignment() or template.header.alignment or 16) if template is not None else 16
    didx, data = build_media_chunks(media, media_order, alignment)
    stid = build_stid([(bank_id, Path(output_path).stem)])
    chunks = [
        Chunk('BKHD', bkhd, 0), Chunk('DIDX', didx, 0),
        Chunk('DATA', data, 0), Chunk('HIRC', serialize_hirc(out_objects), 0),
        Chunk('STID', stid, 0),
    ]
    blob = b''.join(c.to_bytes() for c in chunks)
    check = Bank(blob, '<Blender-built>')
    if not check.exact_roundtrip():
        raise RuntimeError('Internal BNK round-trip validation failed')

    # Hard graph/media validation. Unsupported structures fail export rather
    # than producing a BNK that WoT will only reject at startup/playback time.
    expected_ids = []
    for name, rec in event_records:
        expected_ids.append(int(rec.get('event_id') or fnv1_32(name)) & 0xFFFFFFFF)
    for eid in expected_ids:
        closure = graph_closure(check, [eid])
        if closure.get('dangling_references'):
            raise RuntimeError('Exported Event %u contains dangling HIRC/media references' % eid)
        for oid in closure['hirc_ids']:
            obj = check.object_map()[oid]
            if obj.type_id == 2 and len(obj.payload) >= 13:
                mid = u32(obj.payload, 5)
                if mid in check.media() and u32(obj.payload, 9) != len(check.media()[mid]):
                    raise RuntimeError('Sound %u media size does not match DIDX/DATA payload' % oid)

    Path(output_path).write_bytes(blob)
    return {
        'path': output_path,
        'bytes': len(blob),
        'sha256': sha256_bytes(blob),
        'bank_id': check.header.bank_id,
        'hirc': len(check.hirc_objects()),
        'media': len(check.media()),
        'runtime_graph_mode': 'EDITOR_HIRC_2_22_DIRECT',
        'pcm_wem_mode': 'WAVEFORMATEXTENSIBLE',
    }


def topology_preservable(rec):
    """Public fail-safe query used by prefab/source-bank export planning."""
    return _topology_preservable(rec)


def record_has_audio_edits(rec):
    return any(variant_has_edits(v) for v in record_variants(rec))


def build_source_override_bank(output_path, event_records):
    """Patch audio in ONE original WoT bank while preserving the whole bank.

    This is intentionally different from build_bank(): imported stock Events are
    not extracted/merged into a custom bank. The source bank remains the owner,
    every untouched chunk/HIRC object is retained, and only authored CAkSound
    source fields for explicitly edited variants are changed.
    """
    output_path = os.path.abspath(os.path.expanduser(output_path))
    if not output_path.lower().endswith('.bnk'):
        output_path += '.bnk'
    os.makedirs(os.path.dirname(output_path) or '.', exist_ok=True)
    records = [(str(name), dict(rec or {})) for name, rec in event_records]
    if not records:
        raise RuntimeError('No edited source Events were supplied')

    source_locs = [rec.get('source') for _name, rec in records]
    if any(not loc for loc in source_locs):
        raise RuntimeError('Source-bank override received a non-imported Event')
    first_key = repr(source_locs[0])
    if any(repr(loc) != first_key for loc in source_locs[1:]):
        raise RuntimeError('Source-bank override can patch only one original BNK at a time')

    bank = bank_from_locator(source_locs[0])
    source_base = os.path.basename(str(bank.source).split('::')[-1].replace('\\', '/'))
    if os.path.basename(output_path).lower() != source_base.lower():
        raise RuntimeError(
            'Stock bank ownership must be preserved: output basename must stay %s, got %s' %
            (source_base, os.path.basename(output_path))
        )
    if bank.chunk('HIRC') is None or bank.chunk('DIDX') is None or bank.chunk('DATA') is None:
        raise RuntimeError(
            'Source bank %s has no embedded HIRC+DIDX+DATA media layout; audio replacement is not yet safe for this bank family' %
            source_base
        )

    original_objects = bank.hirc_objects()
    original_map = bank.object_map()
    original_media = bank.media()
    media = dict(original_media)
    media_order = [int(e.media_id) for e in bank.didx_entries()]
    used = set(int(o.object_id) for o in original_objects)
    used.update(media_order)

    patch_by_sound = {}
    event_ids = []
    graph_records = []
    graph_media_maps = {}
    for event_name, rec in records:
        source_eid = int(rec.get('source_event_id') or rec.get('event_id') or fnv1_32(event_name)) & 0xFFFFFFFF
        target_eid = int(rec.get('event_id') or fnv1_32(event_name)) & 0xFFFFFFFF
        if target_eid != source_eid:
            raise RuntimeError(
                'Renaming an imported stock Event changes source-bank identity. Keep %s unchanged or create a separate new custom Event.' % event_name
            )
        closure = graph_closure(bank, [source_eid]); closure_ids = set(closure['hirc_ids']); event_ids.append(source_eid)
        variants = record_variants(rec)
        graph_dirty = bool(rec.get('hirc_graph_dirty') and rec.get('hirc_graph'))
        if not graph_dirty and not _topology_preservable(rec):
            raise RuntimeError(
                'Event %s changed its authored topology. Open HIRC / GRAPH and explicitly author the replacement graph before exporting.' % event_name
            )

        # Prepare media mapping for control-driven imported graphs. Untouched
        # variants reuse their original media ID; edited/new variants receive a
        # new embedded PCM-WEM ID in this source-owned bank.
        media_by_variant = {}
        for i, variant in enumerate(variants):
            sid = int(variant.get('sound_id') or 0)
            original_mid = int(variant.get('original_media_id') or variant.get('media_id') or 0)
            if variant_has_edits(variant) or not original_mid:
                blob = _variant_media_blob(rec, variant)
                if wave_format_tag(blob) != 0xFFFE:
                    raise RuntimeError('Edited/imported Event %s must bake to WAVEFORMATEXTENSIBLE PCM-WEM' % event_name)
                seed_sid = sid if sid else i
                new_mid = _unique_id('WOTTOOL:SOURCE:%u:%u:media' % (int(bank.header.bank_id), int(seed_sid)), used)
                media[new_mid] = blob; media_order.append(new_mid); media_by_variant[i] = (new_mid, len(blob))
            elif original_mid in media:
                media_by_variant[i] = (original_mid, len(media[original_mid]))

            # An explicitly replaced preset authors *new* CAkSound objects.
            # Its edited media tuple is written through graph_to_hirc_objects;
            # trying to patch a removed stock Sound ID here would fail (or,
            # worse, unintentionally modify a shared Sound in another Event).
            preset_replaced = bool(graph_dirty and (rec.get('hirc_graph') or {}).get('replaced_by_preset'))
            if variant_has_edits(variant) and sid and not preset_replaced:
                if sid not in closure_ids:
                    raise RuntimeError('Edited variant in %s is not attached to an authored CAkSound object' % event_name)
                obj = original_map.get(sid)
                if obj is None or obj.type_id != 2:
                    raise RuntimeError('Edited Sound ID %u in %s is not a CAkSound' % (sid, event_name))
                if sid in patch_by_sound:
                    raise RuntimeError('CAkSound %u is shared by multiple selected Events and has multiple edits' % sid)
                patch_by_sound[sid] = (event_name, rec, variant, media_by_variant[i])

        if graph_dirty:
            graph_records.append((event_name, rec, closure_ids))
            graph_media_maps[event_name] = media_by_variant

    if not patch_by_sound and not graph_records:
        raise RuntimeError('No actual audio/HIRC edits were found in source bank %s' % source_base)

    # Serialize explicitly edited HIRC graphs first. Existing object IDs are
    # replaced in place; new user objects are appended. Missing old closure
    # objects are retained as harmless/unreferenced data to avoid deleting a
    # shared object used by another Event in the same bank.
    graph_replace = {}
    graph_replace_meta = {}
    graph_append = []
    graph_changed_ids = set()
    for event_name, rec, closure_ids in graph_records:
        graph = rec.get('hirc_graph') or {}
        generated = graph_to_hirc_objects(graph, int(bank.header.bank_id), graph_media_maps.get(event_name))
        spec_by_id = {
            int(x.get('object_id', 0) or 0) & 0xFFFFFFFF: x
            for x in (graph.get('objects') or [])
            if int(x.get('object_id', 0) or 0)
        }
        root_id = int(rec.get('source_event_id') or rec.get('event_id') or fnv1_32(event_name)) & 0xFFFFFFFF
        if not any(o.type_id == 4 and o.object_id == root_id for o in generated):
            raise RuntimeError('Edited graph %s no longer contains its source Event root' % event_name)
        for o in generated:
            original = original_map.get(o.object_id)
            spec = spec_by_id.get(int(o.object_id), {}) or {}
            role = str(spec.get('role') or '')

            # Per-Event editor graphs intentionally contain shared parent/mixer/
            # routing objects and sibling Sounds as context. A record may be
            # graph-dirty only because ONE object in that closure was edited.
            # Do not let an unchanged contextual copy compete with a canonical
            # edited copy produced by the Event that actually owns the object.
            unchanged_existing = (
                original is not None and
                original.type_id == o.type_id and
                original.payload == o.payload
            )
            if unchanged_existing:
                continue

            # A CAkSound can appear in many imported Event closures because the
            # closure walks through a shared Actor Mixer.  Only the Event where
            # that Sound has role=variant:N owns its media tuple.  Contextual
            # copies can serialize a different source/media header when another
            # Event is dirty (especially after waveform baking), even though the
            # user never authored two different Sounds.  Treat the variant owner
            # as authoritative instead of reporting a false shared-HIRC conflict.
            sound_owner = (int(o.type_id) == 2 and role.startswith('variant:'))
            meta = {
                'event_name': event_name,
                'role': role,
                'sound_owner': sound_owner,
                'explicit': bool(spec.get('rebuild_from_controls')),
            }

            old = graph_replace.get(o.object_id)
            old_meta = graph_replace_meta.get(o.object_id, {})
            if old is not None and (old.type_id != o.type_id or old.payload != o.payload):
                if int(o.type_id) == 2 and int(old.type_id) == 2:
                    if meta['sound_owner'] and not old_meta.get('sound_owner'):
                        # Replace a sibling/context candidate with the Sound's
                        # real Event/variant payload.
                        pass
                    elif old_meta.get('sound_owner') and not meta['sound_owner']:
                        # The authoritative Sound was already collected; ignore
                        # this closure-only copy.
                        continue
                    elif not meta['sound_owner'] and not old_meta.get('sound_owner'):
                        # Two non-owning closure copies are never allowed to
                        # decide a Sound replacement. Keep the first candidate;
                        # an owning Event record, if selected, will supersede it.
                        continue
                    else:
                        raise RuntimeError(
                            'Conflicting explicit edits for CAkSound %u in owning Events %s and %s. '
                            'A shared Sound object must have one canonical media/HIRC state.' % (
                                o.object_id, old_meta.get('event_name', '?'), event_name)
                        )
                else:
                    raise RuntimeError(
                        'Conflicting explicit HIRC edits for shared object %u. '
                        'The same shared Wwise object was changed to two different states.' % o.object_id
                    )
            graph_replace[o.object_id] = o
            graph_replace_meta[o.object_id] = meta
            graph_changed_ids.add(o.object_id)
            if original is None:
                if o.object_id in used:
                    # It may have been reserved as a graph ID by another record.
                    pass
                # Do not append the same newly-authored shared object twice.
                if not any(x.object_id == o.object_id for x in graph_append):
                    graph_append.append(o)
                used.add(o.object_id)

    out_objects = []
    changed_sound_ids = set()
    for obj in original_objects:
        base_obj = graph_replace.get(int(obj.object_id))
        payload = base_obj.payload if base_obj is not None else obj.payload
        out_type = base_obj.type_id if base_obj is not None else obj.type_id
        if base_obj is not None and out_type != obj.type_id:
            raise RuntimeError('Cannot change HIRC type for existing object %u in a source bank' % obj.object_id)
        patch = patch_by_sound.get(int(obj.object_id))
        if patch is not None:
            event_name, rec, variant, media_pair = patch
            if len(payload) < 14:
                raise RuntimeError('CAkSound %u is too short for source patching' % obj.object_id)
            new_mid, new_size = media_pair
            p = bytearray(payload); p[0:4] = p32(_PCM_PLUGIN_ID); p[5:9] = p32(new_mid); p[9:13] = p32(new_size); payload = bytes(p)
            changed_sound_ids.add(int(obj.object_id)); graph_changed_ids.add(int(obj.object_id))
        out_objects.append(HircObject(out_type, obj.object_id, payload, len(out_objects)))
    for obj in graph_append:
        out_objects.append(HircObject(obj.type_id,obj.object_id,obj.payload,len(out_objects)))

    if changed_sound_ids != set(patch_by_sound):
        raise RuntimeError('Internal source-bank Sound patch validation failed')

    alignment = bank.media_alignment() or bank.header.alignment or 16
    didx, data = build_media_chunks(media, media_order, alignment)
    hirc = serialize_hirc(out_objects)
    replacements = {'DIDX': didx, 'DATA': data, 'HIRC': hirc}
    chunks = [Chunk(c.tag, replacements.get(c.tag, c.payload), 0) for c in bank.chunks]
    blob = b''.join(c.to_bytes() for c in chunks)
    check = Bank(blob, '<Blender-source-override>')

    if not check.exact_roundtrip():
        raise RuntimeError('Source-bank override round-trip validation failed')
    if check.header.bank_id != bank.header.bank_id or check.header.version != bank.header.version:
        raise RuntimeError('Source-bank BKHD identity changed unexpectedly')
    if [c.tag for c in check.chunks] != [c.tag for c in bank.chunks]:
        raise RuntimeError('Source-bank chunk topology changed unexpectedly')
    if len(check.hirc_objects()) != len(original_objects) + len(graph_append):
        raise RuntimeError('Source-bank HIRC object count changed outside explicit graph additions')

    checked_map = check.object_map()
    for oid in graph_changed_ids:
        obj=checked_map.get(oid)
        if obj is None or obj.type_id!=3 or len(obj.payload)<7: continue
        _validate_authored_action_target(obj,checked_map)
    for obj in original_objects:
        newer = checked_map.get(obj.object_id)
        if newer is None or newer.type_id != obj.type_id:
            raise RuntimeError('Source-bank HIRC identity changed for %u' % obj.object_id)
        if obj.object_id not in graph_changed_ids and newer.payload != obj.payload:
            raise RuntimeError('Untouched HIRC %u changed during source-bank export' % obj.object_id)

    for eid in event_ids:
        closure = graph_closure(check, [eid])
        if closure.get('dangling_references'):
            raise RuntimeError('Patched stock Event %u contains dangling references' % eid)

    Path(output_path).write_bytes(blob)
    return {
        'path': output_path,
        'bank_id': int(check.header.bank_id),
        'hirc': len(check.hirc_objects()),
        'media': len(check.media()),
        'edited_sounds': len(changed_sound_ids),
        'edited_hirc_objects': len(graph_changed_ids),
        'added_hirc_objects': len(graph_append),
        'source_bank': source_base,
        'bytes': len(blob),
        'sha256': sha256_bytes(blob),
        'mode': 'SOURCE_OVERRIDE',
    }
