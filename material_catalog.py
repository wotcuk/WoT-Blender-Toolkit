# -*- coding: utf-8 -*-
"""WoT 2026-10-26 visual shader/property inventory, embedded in addon.

Menu suggestions are STRICT intersections of (shader resource path, property
value type), not globally popular property names. A scan proves a property
has been used together with a shader, not that arbitrary new values are safe.
Nothing is read from disk at runtime and no Blender timer is installed.
"""
from .material_catalog_data import CATALOG_TYPES


def normalize_shader(value):
    """Normalize path separators/casing only for matching, never for export."""
    path = str(value or '').strip().replace('\\', '/').lstrip('/').lower()
    if path.startswith('res/'):
        path = path[4:]
    return path


# Construct once on addon import: trivial compared with scanning 94k visuals.
_by_shader_and_type = {}
for _ptype, _rows in CATALOG_TYPES.items():
    for _entry in _rows:
        for _shader, _count in _entry['shaders'].items():
            _key = (normalize_shader(_shader), _ptype)
            _map = _by_shader_and_type.setdefault(_key, {})
            _name = _entry['name']
            _map[_name] = _map.get(_name, 0) + int(_count)

_BY_SHADER_AND_TYPE = {
    key: tuple(sorted(scores, key=lambda n: (-scores[n], n.casefold(), n)))
    for key, scores in _by_shader_and_type.items()
}
del _by_shader_and_type


def property_names(prop_type, shader_path):
    """Game-observed names ONLY for that exact shader AND property type."""
    return _BY_SHADER_AND_TYPE.get(
        (normalize_shader(shader_path), str(prop_type or '').strip().upper()), ()
    )
