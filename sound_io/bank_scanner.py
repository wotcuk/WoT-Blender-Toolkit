# -*- coding: utf-8 -*-
"""Find Wwise Event ShortIDs/names in WoT banks and game resources offline."""
import glob
import hashlib
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path

try:
    import bpy
except Exception:
    bpy = None

from .wwise_offline_core import Bank, HIRC_NAMES, fnv1_32, graph_closure

_CACHE = {}
_NAME_CACHE = {}

# Resource types which commonly contain serialized Sound3D/Event strings.  We
# deliberately skip texture/audio/large geometry payloads: the reverse lookup
# hashes candidate strings from game data, it does not need to parse them.
_TEXTISH_EXTS = {
    '.xml', '.prefab', '.json', '.txt', '.def', '.cfg', '.ini', '.settings',
    '.py', '.pyc', '.model', '.visual', '.vfx', '.vfxbin', '.eff', '.effbin',
    '.seq', '.sequence', '.animation', '.meta', '.list', '.yaml', '.yml',
}
_TOKEN_RE = re.compile(rb'[A-Za-z][A-Za-z0-9_\-]{3,159}')
_MAX_MEMBER_BYTES = 24 * 1024 * 1024
_SMALL_UNKNOWN_MEMBER = 2 * 1024 * 1024
_SKIP_EXTS = {
    '.dds','.png','.jpg','.jpeg','.tga','.webp','.wem','.wav','.ogg','.mp3','.bnk',
    '.primitives','.primitives_processed','.primitives_skinned','.primitives_skinned_processed',
    '.anim','.anim_processed','.font','.ttf','.otf','.mp4','.avi','.usm',
}


def _file_locator(path):
    return {'kind':'file','path':os.path.abspath(path)}


def _zip_locator(archive, member):
    return {'kind':'zip','archive':os.path.abspath(archive),'member':member}


def locator_label(loc):
    if not loc:
        return ''
    if loc.get('kind') == 'blend_media':
        return loc.get('label') or loc.get('text','')
    if loc.get('kind') == 'zip':
        return '%s::%s' % (loc.get('archive',''), loc.get('member',''))
    return loc.get('path','')


def read_locator(loc):
    if loc.get('kind') == 'blend_media':
        from .unified_bank import unpack_media
        return unpack_media(loc)
    if loc.get('kind') == 'file':
        return Path(loc['path']).read_bytes()
    if loc.get('kind') == 'zip':
        with zipfile.ZipFile(loc['archive'], 'r') as z:
            return z.read(loc['member'])
    raise ValueError('Unknown bank locator')


def bank_from_locator(loc):
    return Bank(read_locator(loc), locator_label(loc))


def _loose_banks(game_path):
    seen=set()
    patterns=[
        os.path.join(game_path,'res','audioww','**','*.bnk'),
        os.path.join(game_path,'res_mods','*','audioww','**','*.bnk'),
        os.path.join(game_path,'mods','*','res','audioww','**','*.bnk'),
    ]
    for pat in patterns:
        for p in glob.glob(pat, recursive=True):
            ap=os.path.abspath(p)
            if ap not in seen:
                seen.add(ap); yield _file_locator(ap)


def _package_banks(game_path):
    pkgs=glob.glob(os.path.join(game_path,'res','packages','audioww*.pkg'))
    for archive in sorted(pkgs):
        try:
            with zipfile.ZipFile(archive,'r') as z:
                names=[n for n in z.namelist() if n.lower().endswith('.bnk')]
            names.sort(key=lambda n:(0 if os.path.basename(n).lower() in {'abilities.bnk','gui_hangar.bnk','init.bnk'} else 1, n.lower()))
            for name in names:
                yield _zip_locator(archive,name)
        except Exception as exc:
            print('[WoT Sound IO] package scan failed %s: %s' % (archive,exc))


def all_bank_locators(game_path):
    yield from _loose_banks(game_path)
    yield from _package_banks(game_path)


def find_events(game_path, event_names):
    names=[str(x) for x in event_names if str(x).strip()]
    wanted={fnv1_32(n):n for n in names}
    found={}
    key=(os.path.abspath(game_path or ''),tuple(sorted(wanted)))
    if key in _CACHE:
        return dict(_CACHE[key])
    if not os.path.isdir(game_path or ''):
        return found
    print('[WoT Sound IO] scanning banks for %d Event(s)...' % len(wanted))
    for loc in all_bank_locators(game_path):
        if len(found) == len(wanted):
            break
        try:
            bank=bank_from_locator(loc)
            om=bank.object_map()
            for eid,name in wanted.items():
                if eid in found:
                    continue
                obj=om.get(eid)
                if obj is not None and obj.type_id == 4:
                    found[eid]=loc
                    print('[WoT Sound IO] Event %s (%u) -> %s' % (name,eid,locator_label(loc)))
        except Exception:
            continue
    _CACHE[key]=dict(found)
    return found


def find_event(game_path,event_name):
    eid=fnv1_32(event_name)
    return find_events(game_path,[event_name]).get(eid)


def find_runtime_donor_event(game_path, preferred_names=None):
    """Deprecated compatibility shim. Direct HIRC export no longer uses donors."""
    return None

def event_in_bank(path,event_name):
    bank=Bank.from_file(path)
    obj=bank.object_map().get(fnv1_32(event_name))
    return bank if obj is not None and obj.type_id==4 else None



# ---------------------------------------------------------------------------
# Full installed-game BNK corpus audit.
# ---------------------------------------------------------------------------

_CORPUS_AUDIT_VERSION = 6
_CORPUS_MEMORY = {}

def _corpus_cache_path(game_path):
    stamp = _game_stamp(game_path)
    base = ''
    if bpy is not None:
        try:
            base = bpy.utils.user_resource(
                'CONFIG', path='wot_sound_io/bank_corpus_audit_v4', create=True
            ) or ''
        except Exception:
            base = ''
    if not base:
        base = os.path.join(tempfile.gettempdir(), 'wot_sound_io', 'bank_corpus_audit_v4')
        os.makedirs(base, exist_ok=True)
    return os.path.join(base, 'corpus_%s.json' % stamp)


def _iter_banks_efficient(game_path):
    """Yield (locator, Bank, origin) while opening each audioww package once."""
    seen = set()
    for loc in _loose_banks(game_path):
        label = locator_label(loc)
        if label in seen:
            continue
        seen.add(label)
        origin = 'mod' if ('\\res_mods\\' in label.lower() or '\\mods\\' in label.lower()) else 'core_loose'
        try:
            yield loc, bank_from_locator(loc), origin
        except Exception as exc:
            yield loc, exc, origin

    for archive in sorted(glob.glob(os.path.join(game_path, 'res', 'packages', 'audioww*.pkg'))):
        try:
            with zipfile.ZipFile(archive, 'r') as z:
                names = sorted(n for n in z.namelist() if n.lower().endswith('.bnk'))
                for name in names:
                    loc = _zip_locator(archive, name)
                    label = locator_label(loc)
                    if label in seen:
                        continue
                    seen.add(label)
                    try:
                        yield loc, Bank(z.read(name), label), 'core_package'
                    except Exception as exc:
                        yield loc, exc, 'core_package'
        except Exception as exc:
            # Package-level failure is represented as a synthetic locator so it
            # cannot be silently ignored by the safety gate.
            loc = {'kind': 'zip', 'archive': os.path.abspath(archive), 'member': '<PACKAGE_OPEN>'}
            yield loc, exc, 'core_package'


def _family_key(type_counts):
    return '|'.join('%s:%d' % (k, int(v)) for k, v in sorted((type_counts or {}).items()))


def scan_bank_corpus(game_path, force=False):
    """Parse every installed WoT BNK and build a safety/support matrix.

    This pass is intentionally bank-exhaustive but not O(Event^2): all banks,
    chunks, BKHD forms, HIRC object types and Sound source layouts are scanned.
    Every bank/chunk/HIRC object is audited for exact parse/roundtrip support.
    Event graph construction is handled by the editor HIRC 2..22 serializer, so
    this audit no longer searches the game installation for a donor Event.
    """
    root = os.path.abspath(game_path or '')
    if not os.path.isdir(root):
        raise RuntimeError('WoT game path is not configured or does not exist')
    stamp = _game_stamp(root)
    mem_key = (root, stamp, _CORPUS_AUDIT_VERSION)
    if not force and mem_key in _CORPUS_MEMORY:
        return dict(_CORPUS_MEMORY[mem_key])
    cache_path = _corpus_cache_path(root)
    if not force:
        try:
            cached = json.loads(Path(cache_path).read_text(encoding='utf-8'))
            if (cached.get('version') == _CORPUS_AUDIT_VERSION
                    and cached.get('stamp') == stamp
                    and cached.get('game_path') == root):
                _CORPUS_MEMORY[mem_key] = cached
                return dict(cached)
        except Exception:
            pass

    from collections import Counter
    header_sizes = Counter()
    chunk_layouts = Counter()
    hirc_type_ids = Counter()
    hirc_type_names = Counter()
    bank_hirc_signatures = Counter()
    parse_failures = []
    roundtrip_failures = []
    banks_discovered = 0
    banks_parsed = 0
    events = 0
    sounds = 0
    patchable_sounds = 0
    external_sounds = 0

    for loc, bank_or_exc, origin in _iter_banks_efficient(root):
        banks_discovered += 1
        label = locator_label(loc)
        if isinstance(bank_or_exc, Exception):
            parse_failures.append({'source': label, 'origin': origin, 'error': str(bank_or_exc)})
            continue
        bank = bank_or_exc
        banks_parsed += 1
        bkhd = bank.chunk('BKHD')
        header_sizes[len(bkhd.payload) if bkhd else -1] += 1
        chunk_layouts['/'.join(c.tag for c in bank.chunks)] += 1
        if not bank.exact_roundtrip():
            roundtrip_failures.append({'source': label, 'origin': origin})

        objs = bank.hirc_objects()
        bank_types = Counter()
        media = bank.media()
        for obj in objs:
            hirc_type_ids[int(obj.type_id)] += 1
            hirc_type_names[obj.type_name] += 1
            bank_types[obj.type_name] += 1
            if obj.type_id == 2:
                sounds += 1
                if len(obj.payload) >= 14:
                    source_id = int.from_bytes(obj.payload[5:9], 'little')
                    if source_id in media:
                        patchable_sounds += 1
                    else:
                        external_sounds += 1
                else:
                    external_sounds += 1
            elif obj.type_id == 4:
                events += 1

        bank_hirc_signatures[_family_key(bank_types)] += 1

    unknown_ids = sorted(int(tid) for tid in hirc_type_ids if int(tid) not in HIRC_NAMES)
    core_parse_failures = [x for x in parse_failures if x.get('origin','').startswith('core_')]
    core_roundtrip_failures = [x for x in roundtrip_failures if x.get('origin','').startswith('core_')]
    report = {
        'version': _CORPUS_AUDIT_VERSION,
        'game_path': root,
        'stamp': stamp,
        'banks_discovered': banks_discovered,
        'banks_parsed': banks_parsed,
        'events_scanned': events,
        'sounds_scanned': sounds,
        'embedded_patchable_sounds': patchable_sounds,
        'external_or_unpatchable_sounds': external_sounds,
        'header_sizes': {str(k): v for k, v in sorted(header_sizes.items())},
        'chunk_layouts': dict(sorted(chunk_layouts.items())),
        'hirc_type_ids': {str(k): v for k, v in sorted(hirc_type_ids.items())},
        'hirc_type_names': dict(sorted(hirc_type_names.items())),
        'bank_hirc_signature_count': len(bank_hirc_signatures),
        'bank_hirc_signatures': dict(bank_hirc_signatures.most_common()),
        'unknown_hirc_type_ids': unknown_ids,
        'parse_failures': parse_failures,
        'roundtrip_failures': roundtrip_failures,
        'core_parse_failures': core_parse_failures,
        'core_roundtrip_failures': core_roundtrip_failures,
        'complete_core_parse': not core_parse_failures and not core_roundtrip_failures,
        'opaque_preserve_all_hirc_types': True,
        'policy': {
            'imported_graphs': 'OPAQUE_BYTE_PRESERVE',
            'audio_only_edits': 'PATCH_CAKSOUND_SOURCE_ONLY',
            'new_events': 'EDITOR_HIRC_2_22_DIRECT',
            'imported_hirc_edits': 'SOURCE_BANK_OVERRIDE_FROM_EDITOR_GRAPH',
            'complex_topology_changes': 'EDITOR_GRAPH_OR_BLOCK_IF_REFERENCES_INVALID',
            'unknown_or_unparseable_core_bank': 'BLOCK_EXPORT',
        },
    }
    try:
        Path(cache_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception as exc:
        print('[WoT Sound IO] corpus audit cache write failed: %s' % exc)
    _CORPUS_MEMORY[mem_key] = report
    print('[WoT Sound IO] FULL BNK CORPUS: %d/%d banks, %d Events, %d Sounds, %d HIRC types, %d bank signatures' % (
        banks_parsed, banks_discovered, events, sounds, len(hirc_type_ids), len(bank_hirc_signatures)))
    if parse_failures:
        print('[WoT Sound IO] corpus parse failures: %d (core=%d)' % (len(parse_failures), len(core_parse_failures)))
    return dict(report)


def ensure_corpus_audit(game_path, force=False):
    report = scan_bank_corpus(game_path, force=force)
    if not report.get('complete_core_parse'):
        first = (report.get('core_parse_failures') or report.get('core_roundtrip_failures') or [{}])[0]
        raise RuntimeError(
            'WoT BNK corpus audit is not clean; refusing to export a potentially invalid bank. '
            'First core failure: %s' % (first.get('source') or first)
        )
    if report.get('unknown_hirc_type_ids'):
        raise RuntimeError(
            'WoT BNK corpus contains unknown HIRC type ID(s): %s. Export is blocked until they are preserved/decoded safely.' %
            ', '.join(str(x) for x in report['unknown_hirc_type_ids'])
        )
    # Custom HIRC is serialized from editor controls. No donor lookup occurs.
    return report

# ---------------------------------------------------------------------------
# Reverse Event ShortID -> name resolution from the installed WoT game.
# ---------------------------------------------------------------------------

def _game_stamp(game_path):
    """Cheap cache stamp which changes when the package set/game build changes."""
    root = os.path.abspath(game_path or '')
    pkg_dir = os.path.join(root, 'res', 'packages')
    parts = [root]
    try:
        for p in sorted(glob.glob(os.path.join(pkg_dir, '*.pkg'))):
            st = os.stat(p)
            parts.append('%s:%d:%d' % (os.path.basename(p), int(st.st_size), int(st.st_mtime)))
        for p in sorted(glob.glob(os.path.join(root, 'res', 'audioww', '**', '*.bnk'), recursive=True)):
            st = os.stat(p)
            parts.append('loose:%s:%d:%d' % (os.path.relpath(p, root), int(st.st_size), int(st.st_mtime)))
    except Exception:
        pass
    return hashlib.sha1('\n'.join(parts).encode('utf-8', 'ignore')).hexdigest()[:20]


def _name_cache_path(game_path):
    stamp = _game_stamp(game_path)
    base = ''
    if bpy is not None:
        try:
            base = bpy.utils.user_resource('CONFIG', path='wot_sound_io/event_name_index_v2', create=True) or ''
        except Exception:
            base = ''
    if not base:
        base = os.path.join(tempfile.gettempdir(), 'wot_sound_io', 'event_name_index_v2')
        os.makedirs(base, exist_ok=True)
    return os.path.join(base, 'event_names_%s.json' % stamp)


def _load_disk_name_cache(game_path):
    key = os.path.abspath(game_path or '')
    if key in _NAME_CACHE:
        return _NAME_CACHE[key]
    out = {}
    try:
        data = json.loads(Path(_name_cache_path(game_path)).read_text(encoding='utf-8'))
        for k, v in (data.get('events') or {}).items():
            try:
                eid = int(k) & 0xFFFFFFFF
            except Exception:
                continue
            name = str(v or '').strip()
            if name and fnv1_32(name) == eid:
                out[eid] = name
    except Exception:
        pass
    _NAME_CACHE[key] = out
    return out


def _save_disk_name_cache(game_path, mapping):
    try:
        path = _name_cache_path(game_path)
        Path(path).write_text(json.dumps({
            'game_path': os.path.abspath(game_path or ''),
            'stamp': _game_stamp(game_path),
            'events': {str(int(k) & 0xFFFFFFFF): str(v) for k, v in sorted(mapping.items())},
        }, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception as exc:
        print('[WoT Sound IO] Event name cache write failed: %s' % exc)


def remember_event_names(game_path, names):
    """Feed already-known serialized prefab/script Event names into the cache."""
    if not os.path.isdir(game_path or ''):
        return
    cache = _load_disk_name_cache(game_path)
    changed = False
    for name in names or ():
        name = str(name or '').strip()
        if len(name) < 4:
            continue
        eid = fnv1_32(name)
        if cache.get(eid) != name:
            cache[eid] = name
            changed = True
    if changed:
        _save_disk_name_cache(game_path, cache)


def _feed_blob(blob, unresolved, found):
    if not blob or not unresolved:
        return
    # Event names in WoT assets are overwhelmingly identifier-like ASCII
    # strings (gp_..., vo_..., gui_..., etc). Hash every candidate and compare
    # only with the target ShortIDs from the imported bank.
    seen = set()
    for raw in _TOKEN_RE.findall(blob):
        if raw in seen:
            continue
        seen.add(raw)
        try:
            name = raw.decode('ascii')
        except Exception:
            continue
        eid = fnv1_32(name)
        if eid in unresolved:
            found[eid] = name
            unresolved.discard(eid)


def _scan_loose_game_resources(game_path, unresolved, found):
    for base in (os.path.join(game_path, 'res'), os.path.join(game_path, 'res_mods')):
        if not os.path.isdir(base) or not unresolved:
            continue
        for root, dirs, files in os.walk(base):
            # Audio packages/banks are handled elsewhere and textures are never
            # useful for an Event-name string corpus.
            lowroot = root.lower().replace('\\', '/')
            if '/packages' in lowroot or '/audioww' in lowroot:
                continue
            for fn in files:
                if not unresolved:
                    return
                ext = os.path.splitext(fn)[1].lower()
                if ext not in _TEXTISH_EXTS:
                    continue
                path = os.path.join(root, fn)
                try:
                    if os.path.getsize(path) > _MAX_MEMBER_BYTES:
                        continue
                    _feed_blob(Path(path).read_bytes(), unresolved, found)
                except Exception:
                    continue


def _package_priority(path):
    name = os.path.basename(path).lower()
    # Scripts/config/prefab-heavy archives first so normal imports resolve very
    # quickly; the remaining packages are still scanned if IDs remain unknown.
    if name == 'scripts.pkg': return (0, name)
    if 'gui' in name: return (1, name)
    if 'misc' in name or 'shared' in name: return (2, name)
    if 'vehicle' in name: return (3, name)
    return (4, name)


def _scan_game_binaries(game_path, unresolved, found):
    # A minority of Event names are referenced directly by client DLL/EXE
    # strings rather than prefab/script assets. Scan these after loose resources
    # but before the large package corpus.
    roots = [game_path, os.path.join(game_path, 'win64'), os.path.join(game_path, 'win32')]
    seen = set()
    for base in roots:
        if not os.path.isdir(base) or not unresolved:
            continue
        try:
            names = os.listdir(base)
        except Exception:
            continue
        for fn in names:
            if not unresolved:
                return
            path = os.path.join(base, fn)
            if not os.path.isfile(path) or path in seen:
                continue
            seen.add(path)
            if os.path.splitext(fn)[1].lower() not in {'.exe','.dll','.pyd'}:
                continue
            try:
                # Chunked scan avoids allocating an entire game DLL. Keep an
                # overlap so a candidate string crossing a chunk boundary is
                # still discovered.
                tail = b''
                with open(path, 'rb') as f:
                    while unresolved:
                        chunk = f.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        blob = tail + chunk
                        _feed_blob(blob, unresolved, found)
                        tail = blob[-192:]
            except Exception:
                continue


def _scan_game_packages(game_path, unresolved, found):
    pkg_dir = os.path.join(game_path, 'res', 'packages')
    packages = sorted(glob.glob(os.path.join(pkg_dir, '*.pkg')), key=_package_priority)
    for pi, archive in enumerate(packages):
        if not unresolved:
            return
        # Event names are references *to* audioww banks, so scanning the very
        # large audio packages is low-value and would duplicate BNK work.
        if os.path.basename(archive).lower().startswith('audioww'):
            continue
        before = len(unresolved)
        try:
            with zipfile.ZipFile(archive, 'r') as z:
                for info in z.infolist():
                    if not unresolved:
                        break
                    ext = os.path.splitext(info.filename)[1].lower()
                    if ext in _SKIP_EXTS or info.file_size > _MAX_MEMBER_BYTES:
                        continue
                    # Known serialized/script formats are always scanned. Small
                    # unknown binary/config members are also useful because WoT
                    # packed resources can use extensionless/custom formats.
                    if ext not in _TEXTISH_EXTS and info.file_size > _SMALL_UNKNOWN_MEMBER:
                        continue
                    try:
                        _feed_blob(z.read(info), unresolved, found)
                    except Exception:
                        continue
        except Exception as exc:
            print('[WoT Sound IO] Event-name package scan failed %s: %s' % (archive, exc))
            continue
        if len(unresolved) != before:
            print('[WoT Sound IO] Event-name scan %s: resolved %d, remaining %d' % (
                os.path.basename(archive), before - len(unresolved), len(unresolved)))
        elif pi % 12 == 0:
            print('[WoT Sound IO] Event-name scan: %d unresolved...' % len(unresolved))


def resolve_event_names(game_path, event_ids, force_rescan=False):
    """Resolve Wwise Event ShortIDs by scanning the installed WoT resources.

    The imported BNK supplies the target IDs.  WoT resource/package strings are
    hashed with the exact Wwise FNV-1 algorithm; only exact ID matches are
    accepted.  Unknown IDs are intentionally returned without fabricated names.
    """
    ids = {int(x) & 0xFFFFFFFF for x in (event_ids or ())}
    if not ids or not os.path.isdir(game_path or ''):
        return {}
    cache = _load_disk_name_cache(game_path)
    found = {} if force_rescan else {eid: cache[eid] for eid in ids if eid in cache}
    unresolved = ids.difference(found)
    if not unresolved:
        return found

    print('[WoT Sound IO] resolving %d Event ShortID name(s) from WoT game resources...' % len(unresolved))
    _scan_loose_game_resources(game_path, unresolved, found)
    if unresolved:
        _scan_game_binaries(game_path, unresolved, found)
    if unresolved:
        _scan_game_packages(game_path, unresolved, found)

    if found:
        cache.update(found)
        _save_disk_name_cache(game_path, cache)
    print('[WoT Sound IO] Event-name resolution: %d/%d resolved%s' % (
        len(found), len(ids), ('; %d unknown' % len(unresolved)) if unresolved else ''))
    return found
