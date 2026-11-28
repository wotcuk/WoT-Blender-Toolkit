# -*- coding: utf-8 -*-
"""Safe audio_mods.xml sidecar maintenance for custom WoT SoundBanks."""
from __future__ import annotations

import os
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path


def _bank_name(entry):
    if entry is None:
        return ''
    child = entry.find('name')
    if child is not None and (child.text or '').strip():
        return (child.text or '').strip()
    # Compatibility with older WoT layouts: <bank>foo.bnk</bank>.
    return (entry.text or '').strip()


def _indent(elem, level=0):
    pad = '\n' + ('  ' * level)
    if len(elem):
        if not elem.text or not elem.text.strip():
            elem.text = pad + '  '
        for child in elem:
            _indent(child, level + 1)
        if not elem[-1].tail or not elem[-1].tail.strip():
            elem[-1].tail = pad
    if level and (not elem.tail or not elem.tail.strip()):
        elem.tail = pad


def ensure_audio_mods_xml(directory, bank_names, priority=50):
    """Merge new custom BNKs into ``audio_mods.xml`` without deleting user data.

    Only *new custom banks* should be passed here. A source-owned override uses
    the original stock BNK identity and is intentionally not double-loaded.
    """
    directory = os.path.abspath(os.path.expanduser(os.fspath(directory)))
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, 'audio_mods.xml')
    names = []
    for raw in bank_names or []:
        name = str(raw or '').replace('\\', '/').strip().lstrip('/')
        if name and name.lower().endswith('.bnk') and name.lower() not in {x.lower() for x in names}:
            names.append(name)
    if not names:
        return path, False

    if os.path.isfile(path):
        try:
            parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
            tree = ET.parse(path, parser=parser)
            root = tree.getroot()
        except Exception as exc:
            raise RuntimeError('Existing audio_mods.xml is invalid; it was not overwritten: %s' % exc)
    else:
        root = ET.Element('audio_mods.xml')
        tree = ET.ElementTree(root)

    load = root.find('loadBanks')
    if load is None:
        load = ET.SubElement(root, 'loadBanks')
    existing = {_bank_name(x).lower() for x in load.findall('bank') if _bank_name(x)}
    changed = False
    for name in names:
        if name.lower() in existing:
            continue
        bank = ET.SubElement(load, 'bank')
        ET.SubElement(bank, 'name').text = name
        ET.SubElement(bank, 'priority').text = str(int(priority))
        existing.add(name.lower())
        changed = True

    if changed or not os.path.isfile(path):
        _indent(root)
        fd, tmp = tempfile.mkstemp(prefix='audio_mods_', suffix='.xml', dir=directory)
        os.close(fd)
        try:
            tree.write(tmp, encoding='utf-8', xml_declaration=True)
            os.replace(tmp, path)
        finally:
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except Exception:
                pass
    return path, changed
