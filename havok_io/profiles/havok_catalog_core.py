# SPDX-License-Identifier: MIT
"""Shared, Blender-independent hknpMaterial template normalization.

Only exact observed material field combinations are export presets.  The
secondary 'surface family' key ignores userData for *statistics only*: WoT may
use userData for gameplay, so it must not be discarded when exporting.
"""
import hashlib
import json
from collections import Counter


def template_id(values):
    content = json.dumps(values, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(content.encode('utf-8')).hexdigest()[:16]


def classify(values):
    # These are descriptive flags, NOT purported WoT material names.
    if values.get('triggerType', 0):
        return 'TRIGGER'
    if float(values.get('softContactForceFactor', 0) or 0) > 0:
        return 'SOFT_CONTACT'
    if values.get('isExclusive', 0):
        return 'EXCLUSIVE'
    return 'CONTACT'


def surface_family_id(values):
    # Statistical grouping only. Do not substitute for a full template ID.
    return template_id({k: v for k, v in values.items() if k != 'userData'})


def catalog_from_raw(raw, source_name='', *, include_uneditable=False):
    from .havok_full_graph import read_layout, read_element
    from .havok_native_materials import SURFACE_FIELDS
    supported = {path for path, _ in SURFACE_FIELDS}
    layout = read_layout(raw)
    result = []
    for item in layout['items'][1:]:
        if item['type'] != 'hknpMaterial' or not item['count']:
            continue
        for element in range(item['count']):
            fields = read_element(raw, item['index'], element, layout=layout, include_readonly=True)
            reflected = {f['path']: f['value'] for f in fields if f['value'] is not None}
            values = {f['path']: f['value'] for f in fields
                      if f['editable'] and f['path'] in supported and f['value'] is not None}
            if not values and not include_uneditable:
                continue
            result.append({
                'id': template_id(values) if values else None,
                'family': surface_family_id(values) if values else None,
                'type': classify(values) if values else 'UNSUPPORTED',
                'values': values,
                'example': str(source_name), 'count': 1,
                # Reflective scalar differences are inventory only. They may
                # include read-only members and must not be exported as edits.
                'reflected_id': template_id(reflected),
                'reflected_values': reflected,
            })
    return result


def merge_catalog(records):
    merged = {}
    for item in records:
        if not isinstance(item, dict) or not isinstance(item.get('values'), dict):
            continue
        values = item['values']
        try:
            key = template_id(values)
        except (ValueError, TypeError):
            continue
        if key not in merged:
            merged[key] = {
                'id': key, 'family': surface_family_id(values),
                'type': classify(values), 'values': dict(values),
                'example': str(item.get('example', '')),
                'count': int(item.get('count', 1)),
            }
        else:
            merged[key]['count'] += int(item.get('count', 1))
    return sorted(merged.values(), key=lambda it: (-it['count'], it['type'], it['id']))


def compact_catalog(records, minimum_count=4, friction_tolerance=0.04,
                    restitution_tolerance=0.035):
    """Pick representative *exact* observed records for the Blender preset UI.

    Close but bitwise-different fields are grouped only for preset discovery.
    The chosen representative retains every original scalar, and no source
    physics material is ever rewritten just because it was hidden from the UI.
    """
    eligible = [r for r in merge_catalog(records)
                if int(r.get('count', 0)) >= minimum_count]
    if not eligible and records:
        eligible = merge_catalog(records)[:1]
    groups = []
    flags = ('isExclusive','triggerType','frictionCombinePolicy',
             'restitutionCombinePolicy','userData','massChangerCategory')
    for rec in eligible:
        v = rec['values']
        match = next((g for g in groups if
                      rec['type'] == g[0]['type'] and
                      all(v.get(k) == g[0]['values'].get(k) for k in flags) and
                      abs(float(v.get('dynamicFriction', 0)) -
                          float(g[0]['values'].get('dynamicFriction', 0))) <= friction_tolerance and
                      abs(float(v.get('staticFriction', 0)) -
                          float(g[0]['values'].get('staticFriction', 0))) <= friction_tolerance and
                      abs(float(v.get('restitution', 0)) -
                          float(g[0]['values'].get('restitution', 0))) <= restitution_tolerance), None)
        if match:
            match.append(rec)
        else:
            groups.append([rec])
    selected = []
    for group in groups:
        primary = dict(group[0])
        primary['merged_exact_profiles'] = [r['id'] for r in group]
        primary['count'] = sum(int(r['count']) for r in group)
        selected.append(primary)
    return sorted(selected, key=lambda r: (-r['count'], r['type'], r['id']))
