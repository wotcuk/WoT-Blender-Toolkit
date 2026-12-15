# SPDX-License-Identifier: MIT
"""Read the existing V4.3 N-panel profiles for Fresh TAG0 without source ITEMs.

Profiles remain the UI's single source of truth. No Blender UI changes.
"""
import json
import math

from pathlib import Path
_DEFAULTS = json.loads((Path(__file__).parent.parent/'native_v28'/'authoring_defaults.json').read_text(encoding='utf8'))
_SECTIONS={'MOTION':'motion','CONTACT':'dynamic_contact','DESTRUCTION':'fracture'}
# Only fields explicitly exposed in the profile catalog and present in native defaults.
# Avoid treating reference IDs or internal flags as UI floats.
from .havok_profiles import FIELDS as _UI_FIELDS
FIELDS={kind:tuple(k for k in sorted(_UI_FIELDS[kind]) if '$.'+k in _DEFAULTS[section])
        for kind,section in _SECTIONS.items()}


def _dict_property(obj, key):
    try:
        s=obj.get(key,'{}')
        value=json.loads(s) if isinstance(s,str) else s
    except (TypeError,ValueError) as exc:
        raise ValueError('Malformed Havok profile JSON '+key+': '+str(exc))
    if not isinstance(value,dict):
        raise ValueError('Expected JSON object in '+key)
    return value


def resolved(root, owner, kind, region=-1):
    """Return selected profile values, or None when no profile is selected.

    Respect both the N-panel's imported native fallback and user NEW profile
    selections. The actual N-panel values are on the root ID, not p['values'].
    """
    if owner is None:
        return None
    if kind not in FIELDS:
        raise ValueError('Unknown Havok profile kind '+str(kind))
    from . import havok_profile_ui
    rows=_dict_property(root,'hk_profiles_v43')
    key=havok_profile_ui.current(root,owner,kind,region)
    if key=='NONE' or key is None:
        return None
    p=rows.get(key)
    if not p or p.get('kind')!=kind or p.get('deleted'):
        raise ValueError('Missing/deleted '+kind+' profile selected on '+owner.name+': '+str(key))
    if 'number' not in p or not isinstance(p.get('values'),dict):
        raise ValueError('Invalid '+kind+' profile row: '+str(key))
    out={}
    for field in FIELDS[kind]:
        if field not in p['values']:
            # Some profiles have only a subset of the available properties;
            # unmodified native defaults remain for those unavailable fields.
            continue
        item_key=havok_profile_ui.field_key(p,field)
        raw=havok_profile_ui.read_field(root,p,field,p['values'][field])
        value=float(raw)
        if not math.isfinite(value):
            raise ValueError('Non-finite '+kind+' profile field '+item_key)
        default=_DEFAULTS[_SECTIONS[kind]]['$.'+field]
        if isinstance(default,int):
            if isinstance(raw,bool) or value!=int(value):
                raise ValueError('Integer required '+field)
            out[field]=int(value)
        else:out[field]=value
    if not out:
        raise ValueError('Selected '+kind+' profile has no recognized values: '+str(key))
    return out
