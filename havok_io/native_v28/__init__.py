"""Isolated experimental native exporter; no Blender registration or global imports."""

# HAVOK_LAYOUT_BEGIN
# Keep legacy qualified module names; only extend this package search path.
# Group folders deliberately have no __init__.py and are not subpackages.
from pathlib import Path as _HavokLayoutPath
_havok_layout_root = _HavokLayoutPath(__file__).resolve().parent
for _havok_layout_group in ('blender', 'models', 'physics'):
    _havok_layout_dir = str(_havok_layout_root / _havok_layout_group)
    if _havok_layout_dir not in __path__:
        __path__.append(_havok_layout_dir)
del _HavokLayoutPath, _havok_layout_root, _havok_layout_group, _havok_layout_dir
# HAVOK_LAYOUT_END

