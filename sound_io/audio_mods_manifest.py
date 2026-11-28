# -*- coding: utf-8 -*-
"""WoT ``audio_mods.xml`` dependency manifest support.

The prefab format serializes Wwise Event names, not bank paths.  The game still
needs every bank which owns those Events to be loaded in the current sound
context.  This module derives the *actual* bank dependencies of a prefab from
its live Sound3D Event set and keeps a modern WoT ``audio_mods.xml`` beside the
custom BNK output.

We deliberately keep ownership metadata in an XML comment.  WoT ignores XML
comments, while the addon can safely update one prefab's dependency set on
subsequent exports without destroying entries owned by another prefab or a
manually authored sound mod.
"""
from __future__ import annotations

import json
import os
import tempfile
import xml.etree.ElementTree as ET

from .project import custom_events, load_project

_META_PREFIX = 'WOT_BLENDER_TOOL_DEPENDENCIES:'
_META_VERSION = 1
_DEFAULT_PRIORITY = 50


def _norm_bank_name(name):
    return os.path.basename(str(name or '').replace('\\', '/')).strip()


def bank_name_from_locator(locator):
    """Return the runtime bank filename from a sound_io bank locator."""
    if not isinstance(locator, dict):
        return ''
    if locator.get('kind') == 'zip':
        return _norm_bank_name(locator.get('member'))
    return _norm_bank_name(locator.get('path'))


def _prefab_event_names(root):
    if root is None:
        return []
    try:
        from .prefab_bridge import serialized_sound_emitters
        names = []
        seen = set()
        for _node, comp in serialized_sound_emitters(root):
            name = str((comp or {}).get('Event name') or '').strip()
            key = name.casefold()
            if name and key not in seen:
                seen.add(key)
                names.append(name)
        return names
    except Exception:
        return []


def prefab_bank_dependencies(root, collection, custom_bank_path=''):
    """Return bank filenames required by the serialized prefab Sound3D Events.

    - Events emitted by the custom Blender-built bank depend on that custom BNK.
    - Untouched imported Events which are *not* bundled depend on their original
      WoT bank (for example ``abilities.bnk``).
    - Project Events which are not referenced by the prefab are ignored.
    """
    if collection is None:
        return [], []
    project = load_project(collection)
    records = project.get('events') or {}
    custom_names = {str(name) for name, _rec in custom_events(collection)}
    used_names = _prefab_event_names(root)
    dependencies = []
    unresolved = []
    seen = set()

    def add(bank_name):
        bank_name = _norm_bank_name(bank_name)
        key = bank_name.casefold()
        if bank_name and key not in seen:
            seen.add(key)
            dependencies.append(bank_name)

    custom_bank = _norm_bank_name(custom_bank_path)
    for event_name in used_names:
        rec = records.get(event_name)
        if event_name in custom_names:
            if custom_bank:
                add(custom_bank)
            else:
                unresolved.append('%s (custom BNK output missing)' % event_name)
            continue
        if isinstance(rec, dict) and rec.get('source'):
            source_bank = bank_name_from_locator(rec.get('source'))
            if source_bank:
                add(source_bank)
            else:
                unresolved.append('%s (source bank name unavailable)' % event_name)
        else:
            unresolved.append('%s (source bank unresolved)' % event_name)

    return dependencies, unresolved


def _comment_nodes(root):
    return [node for node in list(root) if node.tag is ET.Comment]


def _read_meta(root):
    for node in _comment_nodes(root):
        text = str(node.text or '').strip()
        if not text.startswith(_META_PREFIX):
            continue
        raw = text[len(_META_PREFIX):].strip()
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                break
            data.setdefault('version', _META_VERSION)
            data.setdefault('owners', {})
            data.setdefault('managed_banks', [])
            return data, node
        except Exception:
            break
    return {'version': _META_VERSION, 'owners': {}, 'managed_banks': []}, None


def _bank_name(bank_elem):
    if bank_elem is None or bank_elem.tag != 'bank':
        return ''
    name = bank_elem.find('name')
    # Very old audio_mods.xml used <bank>foo.bnk</bank>.  Read it too so the
    # updater does not create an unnecessary duplicate when editing such a file.
    if name is not None and str(name.text or '').strip():
        return _norm_bank_name(name.text)
    return _norm_bank_name(bank_elem.text)


def _bank_elements(load_banks):
    return [node for node in list(load_banks) if node.tag == 'bank']


def _new_bank_element(name, priority):
    bank = ET.Element('bank')
    ET.SubElement(bank, 'name').text = _norm_bank_name(name)
    ET.SubElement(bank, 'priority').text = str(int(priority))
    return bank


def _parse_or_create(path):
    if not os.path.isfile(path):
        root = ET.Element('audio_mods.xml')
        return ET.ElementTree(root), root
    try:
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
        tree = ET.parse(path, parser=parser)
        root = tree.getroot()
    except Exception as exc:
        raise RuntimeError('Existing audio_mods.xml cannot be parsed; it was left untouched: %s' % exc)
    if root.tag != 'audio_mods.xml':
        raise RuntimeError('Existing audio_mods.xml has unexpected root <%s>; it was left untouched' % root.tag)
    return tree, root


def _write_atomic(tree, path):
    try:
        ET.indent(tree, space='    ')
    except Exception:
        pass
    directory = os.path.dirname(path) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.audio_mods_', suffix='.xml.tmp', dir=directory)
    os.close(fd)
    try:
        tree.write(tmp, encoding='utf-8', xml_declaration=False, short_empty_elements=False)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def owner_audio_mod_banks(xml_path, owner_key):
    """Return bank filenames currently owned by *owner_key* in audio_mods.xml.

    This is read-only and is used by automatic exporters to reuse the same
    collision-safe custom bank name on subsequent exports. Missing/invalid
    metadata simply behaves like no previous ownership record.
    """
    xml_path = os.path.abspath(os.path.expanduser(str(xml_path or '')))
    owner_key = str(owner_key or '').strip()
    if not xml_path or not owner_key or not os.path.isfile(xml_path):
        return []
    try:
        _tree, root = _parse_or_create(xml_path)
        meta, _node = _read_meta(root)
        values = (meta.get('owners') or {}).get(owner_key) or []
    except Exception:
        return []
    out = []
    seen = set()
    for raw in values:
        name = _norm_bank_name(raw)
        key = name.casefold()
        if name and key not in seen:
            seen.add(key); out.append(name)
    return out


def update_audio_mods_xml(xml_path, owner_key, bank_names, priority=_DEFAULT_PRIORITY):
    """Update one owner's dependency set while preserving unrelated XML data."""
    xml_path = os.path.abspath(os.path.expanduser(str(xml_path or '')))
    if not xml_path:
        raise RuntimeError('audio_mods.xml output path is empty')
    owner_key = str(owner_key or '').strip()
    if not owner_key:
        raise RuntimeError('audio_mods.xml owner key is empty')

    desired = []
    desired_seen = set()
    for name in bank_names or []:
        name = _norm_bank_name(name)
        key = name.casefold()
        if name and key not in desired_seen:
            desired_seen.add(key)
            desired.append(name)

    tree, root = _parse_or_create(xml_path)
    load_banks = root.find('loadBanks')
    if load_banks is None:
        load_banks = ET.Element('loadBanks')
        # Keep loadBanks near the top; WoT examples use it before <events>.
        root.insert(0, load_banks)

    meta, meta_node = _read_meta(root)
    owners = meta.setdefault('owners', {})
    old_managed = {_norm_bank_name(x).casefold(): _norm_bank_name(x) for x in (meta.get('managed_banks') or []) if _norm_bank_name(x)}
    old_union = set()
    for values in owners.values():
        for value in values or []:
            n = _norm_bank_name(value)
            if n:
                old_union.add(n.casefold())

    if desired:
        owners[owner_key] = list(desired)
    else:
        owners.pop(owner_key, None)

    new_union_names = {}
    for values in owners.values():
        for value in values or []:
            n = _norm_bank_name(value)
            if n:
                new_union_names.setdefault(n.casefold(), n)
    new_union = set(new_union_names)

    # Remove only entries which this addon previously created and which are no
    # longer required by any managed prefab/BNK owner.  Manual XML entries are
    # never deleted merely because they share the same directory.
    managed = dict(old_managed)
    for key in sorted(set(old_managed) - new_union):
        removed = False
        for elem in _bank_elements(load_banks):
            if _bank_name(elem).casefold() == key:
                load_banks.remove(elem)
                removed = True
                break
        managed.pop(key, None)
        if not removed:
            # The user may already have removed/rewritten it manually.
            pass

    existing = {}
    for elem in _bank_elements(load_banks):
        n = _bank_name(elem)
        if n:
            existing.setdefault(n.casefold(), n)

    # Add missing required banks in modern WoT syntax.  If a bank was already
    # present in a user's XML, leave it untouched and do not claim ownership.
    for key in sorted(new_union):
        if key in existing:
            continue
        name = new_union_names[key]
        load_banks.append(_new_bank_element(name, priority))
        existing[key] = name
        managed[key] = name

    meta['version'] = _META_VERSION
    meta['owners'] = owners
    meta['managed_banks'] = [managed[k] for k in sorted(managed)]
    meta_text = _META_PREFIX + json.dumps(meta, ensure_ascii=True, separators=(',', ':'), sort_keys=True)
    if meta_node is None:
        meta_node = ET.Comment(meta_text)
        # Metadata is a comment and therefore invisible to the WoT parser.
        root.insert(0, meta_node)
    else:
        meta_node.text = meta_text

    _write_atomic(tree, xml_path)
    return {
        'path': xml_path,
        'owner': owner_key,
        'banks': [new_union_names[k] for k in sorted(new_union)],
        'owner_banks': list(desired),
        'managed_banks': [managed[k] for k in sorted(managed)],
    }


def update_prefab_audio_mods(root, collection, custom_bank_path, owner_key=''):
    """Derive prefab dependencies and update ``audio_mods.xml`` beside BNK."""
    custom_bank_path = os.path.abspath(os.path.expanduser(str(custom_bank_path or '')))
    if not custom_bank_path:
        raise RuntimeError('A BNK output path is required to place audio_mods.xml')
    dependencies, unresolved = prefab_bank_dependencies(root, collection, custom_bank_path)
    owner_key = str(owner_key or '').strip() or ('prefab:' + str(getattr(collection, 'name', 'UnnamedPrefab')))
    xml_path = os.path.join(os.path.dirname(custom_bank_path), 'audio_mods.xml')
    result = update_audio_mods_xml(xml_path, owner_key, dependencies)
    result['unresolved_events'] = list(unresolved)
    return result
