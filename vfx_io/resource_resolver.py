# -*- coding: utf-8 -*-
from __future__ import annotations
import os
import re
import tempfile
import zipfile
from pathlib import Path
import bpy

_PKG_NAMES = {}
_PKG_NAMES_CI = {}

def addon_root_name():
    pkg=str(__package__ or '')
    return pkg.rsplit('.',1)[0] if '.' in pkg else pkg

def get_game_path(context=None):
    """Resolve the actual addon preference under classic and bl_ext installs."""
    try:
        ctx=context or bpy.context
        addons=ctx.preferences.addons
        addon=addons.get(addon_root_name())
        if addon:
            path=str(getattr(addon.preferences,'wot_game_path','') or '').strip()
            if path:
                return os.path.abspath(os.path.expanduser(path))
        # Compatibility fallback for package namespaces changed by Blender.
        for item in addons:
            try:
                path=str(getattr(item.preferences,'wot_game_path','') or '').strip()
            except Exception:
                continue
            if path and os.path.isdir(os.path.join(path,'res','packages')):
                return os.path.abspath(os.path.expanduser(path))
    except Exception:
        pass
    return ''

def current_game_version(game_path):
    version_file = os.path.join(game_path, 'version.xml')
    if os.path.isfile(version_file):
        try:
            text = Path(version_file).read_text(encoding='utf-8', errors='ignore')
            m = re.search(r'<version>\s*v\.([0-9\.]+)\s*#', text)
            if m:
                return m.group(1)
        except Exception:
            pass
    return ''

def normalize_resource(path):
    return str(path or '').split('\x00',1)[0].replace('\\','/').strip().lstrip('/')

def logical_vfx_path(path):
    p = str(path or '').replace('\\', '/')
    low = p.lower()
    if low.endswith('.vfxbin'):
        return p[:-7] + '.vfx'
    if not low.endswith('.vfx'):
        return p + '.vfx'
    return p

def physical_with_format(path, fmt):
    fmt = str(fmt).upper()
    ext = '.vfxbin' if fmt == 'VFXBIN' else '.vfx'
    p = os.path.splitext(str(path))[0] + ext
    return os.path.normpath(p)

def resmods_info_for_path(game_path, filepath):
    if not game_path or not filepath:
        return None
    full = os.path.abspath(filepath).replace('\\', '/')
    root = os.path.abspath(os.path.join(game_path, 'res_mods')).replace('\\', '/').rstrip('/') + '/'
    if not full.lower().startswith(root.lower()):
        return None
    tail = full[len(root):]
    parts = tail.split('/')
    if len(parts) < 2:
        return None
    version = parts[0]
    resource = '/'.join(parts[1:])
    return {
        'version': version,
        'version_root': os.path.join(game_path, 'res_mods', version),
        'resource_path': resource,
    }

def detect_origin(context, filepath):
    game = get_game_path(context)
    info = resmods_info_for_path(game, filepath)
    if info:
        return 'resmods', info
    return 'filesystem', None

def resmods_versions(game_path):
    root = Path(game_path) / 'res_mods'
    result = []
    cur = current_game_version(game_path)
    if cur and (root / cur).is_dir():
        result.append(root / cur)
    if root.is_dir():
        for p in sorted([x for x in root.iterdir() if x.is_dir()], key=lambda x: x.name, reverse=True):
            if p not in result:
                result.append(p)
    return result

def _candidate_resource_paths(resource_path):
    p = normalize_resource(resource_path)
    if not p:
        return []
    root, ext = os.path.splitext(p)
    ext = ext.lower()
    if ext == '.vfxbin':
        return [root + '.vfxbin', root + '.vfx']
    if ext == '.vfx':
        return [root + '.vfx', root + '.vfxbin']
    return [p + '.vfx', p + '.vfxbin']

def _pkg_members(pkg):
    key = str(pkg)
    hit = _PKG_NAMES.get(key)
    if hit is not None:
        return hit
    try:
        with zipfile.ZipFile(pkg, 'r') as z:
            hit = set(z.namelist())
    except Exception:
        hit = set()
    _PKG_NAMES[key] = hit
    _PKG_NAMES_CI[key] = {str(name).lower(): name for name in hit}
    return hit


def _pkg_actual_member(pkg, requested):
    """WoT resource lookup is Windows-like; package member case should not break it."""
    key = str(pkg)
    names = _pkg_members(pkg)
    if requested in names:
        return requested
    ci = _PKG_NAMES_CI.get(key)
    if ci is None:
        ci = {str(name).lower(): name for name in names}
        _PKG_NAMES_CI[key] = ci
    return ci.get(str(requested).lower())


_VFX_FINDER = None

def _shared_file_finder():
    global _VFX_FINDER
    if _VFX_FINDER is None:
        try:
            from ..file_finder import WoTFileFinder
            _VFX_FINDER=WoTFileFinder()
        except Exception:
            return None
    return _VFX_FINDER


def _package_hint(resource_path):
    p=normalize_resource(resource_path).lower()
    # Modern EFF/VFX resources are carried by particles.pkg.  Keep the helper
    # explicit so future resource families can add a direct package without
    # falling back to an O(number-of-packages) scan.
    if p.startswith('particles/'):
        return 'particles.pkg'
    return ''


def _find_in_hint_package(game_path, resource_path):
    """Use the existing optimized FileFinder package cache, but no global scan."""
    package=_package_hint(resource_path)
    if not package:
        return None
    finder=_shared_file_finder()
    if finder is None:
        return None
    pkg_dir=os.path.join(game_path,'res','packages')
    rel=normalize_resource(resource_path)
    try:
        hit=finder._check_package(pkg_dir,package,rel)
        if hit:
            return hit
        # Official paths normally match case.  On the rare case-only mismatch,
        # reuse FileFinder's already-populated one-package member set instead of
        # scanning every .pkg archive.
        from .. import file_finder as _ffmod
        pkg_name=package if package.lower().endswith('.pkg') else package+'.pkg'
        pkg_path=os.path.join(pkg_dir,pkg_name)
        members=_ffmod._pkg_list_cache.get(pkg_path,set())
        wanted=rel.lower()
        actual=next((name for name in members if str(name).lower()==wanted),None)
        if actual:
            return finder._check_package(pkg_dir,package,actual)
    except Exception:
        return None
    return None

def resolve_vfx_resource(context, resource_path):
    raw = str(resource_path or '').strip()
    if not raw:
        return {'found': False, 'resource_path': '', 'origin': 'missing'}

    # Absolute/editor paths are allowed for editing, but normal WoT resource
    # paths are searched in res_mods first and package archives second.
    try:
        if os.path.isabs(raw) and os.path.isfile(raw):
            return {
                'found': True,
                'path': os.path.abspath(raw),
                'resource_path': logical_vfx_path(raw),
                'origin': 'filesystem',
                'actual_format': 'VFXBIN' if raw.lower().endswith('.vfxbin') else 'VFX',
            }
    except Exception:
        pass

    game_path = get_game_path(context)
    candidates = _candidate_resource_paths(raw)
    if game_path:
        for version_root in resmods_versions(game_path):
            for rel in candidates:
                p = version_root.joinpath(*normalize_resource(rel).split('/'))
                if p.is_file():
                    return {
                        'found': True,
                        'path': str(p),
                        'resource_path': logical_vfx_path(normalize_resource(raw)),
                        'origin': 'resmods',
                        'resmods_version': version_root.name,
                        'actual_format': 'VFXBIN' if p.suffix.lower() == '.vfxbin' else 'VFX',
                    }

        # EFF/VFX paths already name the resource family.  Hit particles.pkg
        # directly through WoTFileFinder's global member cache; never walk all
        # 100+ game packages for every child effect.
        for rel in candidates:
            hit=_find_in_hint_package(game_path,rel)
            if hit:
                return {
                    'found': True,
                    'path': str(hit),
                    'resource_path': logical_vfx_path(normalize_resource(raw)),
                    'origin': 'package',
                    'package': _package_hint(rel),
                    'actual_format': 'VFXBIN' if str(hit).lower().endswith('.vfxbin') else 'VFX',
                }

    return {
        'found': False,
        'resource_path': logical_vfx_path(normalize_resource(raw)),
        'origin': 'missing',
    }

def resource_path_from_filesystem(context, filepath):
    game = get_game_path(context)
    info = resmods_info_for_path(game, filepath)
    if info:
        return logical_vfx_path(info['resource_path']), True
    return logical_vfx_path(os.path.abspath(filepath).replace('\\', '/')), False

def current_resmods_root(context):
    game = get_game_path(context)
    if not game:
        return ''
    version = current_game_version(game)
    if not version:
        versions = resmods_versions(game)
        if versions:
            return str(versions[0])
        return ''
    root = Path(game) / 'res_mods' / version
    root.mkdir(parents=True, exist_ok=True)
    return str(root)

def target_for_resource(context, resource_path, fmt='VFXBIN'):
    root = current_resmods_root(context)
    if not root or not resource_path or os.path.isabs(str(resource_path)):
        return ''
    logical = logical_vfx_path(normalize_resource(resource_path))
    physical = physical_with_format(os.path.join(root, *logical.split('/')), fmt)
    return physical

def plan_child_vfx_export(context, eff_target, logical_resource, vfx_name, fmt):
    eff_target = os.path.abspath(eff_target)
    game = get_game_path(context)
    eff_rm = resmods_info_for_path(game, eff_target)
    logical = logical_vfx_path(logical_resource or '')
    filename = os.path.basename(logical.replace('/', os.sep)) if logical else ''
    if not filename:
        filename = os.path.splitext(os.path.basename(vfx_name or 'effect'))[0] + '.vfx'

    if eff_rm:
        # If EFF already has a valid WoT resource path, preserve that logical
        # resource location and materialize the chosen physical format there.
        if logical and not os.path.isabs(logical):
            logical = normalize_resource(logical)
            physical = physical_with_format(os.path.join(eff_rm['version_root'], *logical.split('/')), fmt)
            return physical, logical_vfx_path(logical)
        # Unresolved path: put beside EFF, but because this is res_mods we can
        # still derive a valid WoT resource-relative path.
        physical = physical_with_format(os.path.join(os.path.dirname(eff_target), filename), fmt)
        rel = os.path.relpath(physical_with_format(physical, 'VFX'), eff_rm['version_root']).replace('\\', '/')
        return physical, logical_vfx_path(rel)

    # Outside res_mods there is no valid game-relative root. Per editor policy,
    # export child VFX beside EFF and serialize the absolute editor path.
    physical = physical_with_format(os.path.join(os.path.dirname(eff_target), filename), fmt)
    logical_abs = physical_with_format(physical, 'VFX').replace('\\', '/')
    return physical, logical_abs


def _candidate_eff_paths(resource_path):
    p = normalize_resource(resource_path)
    if not p:
        return []
    root, ext = os.path.splitext(p)
    ext = ext.lower()
    if ext == '.effbin':
        return [root + '.effbin', root + '.eff']
    if ext == '.eff':
        return [root + '.eff', root + '.effbin']
    return [p + '.eff', p + '.effbin']

def resolve_eff_resource(context, resource_path):
    raw = str(resource_path or '').strip()
    if not raw:
        return {'found': False, 'resource_path': '', 'origin': 'missing'}
    try:
        if os.path.isabs(raw) and os.path.isfile(raw):
            return {'found': True, 'path': os.path.abspath(raw), 'resource_path': raw.replace('\\','/'), 'origin': 'filesystem', 'actual_format': 'EFFBIN' if raw.lower().endswith('.effbin') else 'EFF'}
    except Exception:
        pass
    game_path = get_game_path(context)
    candidates = _candidate_eff_paths(raw)
    if game_path:
        for version_root in resmods_versions(game_path):
            for rel in candidates:
                p = version_root.joinpath(*normalize_resource(rel).split('/'))
                if p.is_file():
                    return {'found': True, 'path': str(p), 'resource_path': normalize_resource(raw), 'origin': 'resmods', 'resmods_version': version_root.name, 'actual_format': 'EFFBIN' if p.suffix.lower()=='.effbin' else 'EFF'}
        for rel in candidates:
            hit=_find_in_hint_package(game_path,rel)
            if hit:
                return {'found': True, 'path': str(hit), 'resource_path': normalize_resource(raw), 'origin': 'package', 'package': _package_hint(rel), 'actual_format': 'EFFBIN' if str(hit).lower().endswith('.effbin') else 'EFF'}

    return {'found': False, 'resource_path': normalize_resource(raw), 'origin': 'missing'}
