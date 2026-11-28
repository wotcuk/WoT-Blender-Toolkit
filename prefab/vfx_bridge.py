# -*- coding: utf-8 -*-
"""Prefab <-> EFF/VFX live scene bridge.

BW::Particle stays the serialized prefab component.  The imported EFF/VFX tree
is editor-only live data parented under the owning GameObject, so the owner's
cgf::TransformComponent remains the single source of placement for export.
"""
from __future__ import annotations
import os
import bpy

from .schema import walk_game_objects
from .resource import object_uuid


def _find_scene_owner(collection, uid):
    for obj in collection.all_objects:
        try:
            if object_uuid(obj) == uid:
                return obj
        except Exception:
            pass
    return None


def _is_eff_path(path):
    low = str(path or '').lower()
    return low.endswith('.eff') or low.endswith('.effbin')


def _is_vfx_path(path):
    low = str(path or '').lower()
    return low.endswith('.vfx') or low.endswith('.vfxbin')


def import_prefab_effects(root_obj, data, collection, context, report=None):
    report = report if report is not None else []
    from ..vfx_io.resource_resolver import resolve_eff_resource, resolve_vfx_resource
    from ..vfx_io.eff_io import import_eff
    from ..vfx_io.operators import load_vfx_file

    imported = 0
    for node in walk_game_objects(data['objects']):
        comp = (node.get('components') or {}).get('BW::Particle')
        if not isinstance(comp, dict):
            continue
        effect = str(comp.get('effect') or '').strip()
        if not effect:
            continue
        owner = _find_scene_owner(collection, node.get('uuid'))
        if owner is None:
            report.append('EFF/VFX PASSIVE IMPORT: %s -> owner missing' % effect)
            continue
        # Do not duplicate when scene sync/re-import bridge is called again.
        duplicate = next((c for c in owner.children if str(c.get('wot_prefab_effect_resource','')) == effect), None)
        if duplicate is not None:
            continue
        try:
            if _is_eff_path(effect) or not _is_vfx_path(effect):
                result = resolve_eff_resource(context, effect)
                if not result.get('found'):
                    report.append('EFF PASSIVE MISSING: %s' % effect)
                    owner['wot_prefab_effect_missing'] = effect
                    continue
                def _passive_loader(ctx, path, **kwargs):
                    kwargs['passive'] = True
                    return load_vfx_file(ctx, path, **kwargs)
                fx = import_eff(context, result['path'], _passive_loader, parent=owner, collection=collection, logical_resource_path=effect)
            else:
                result = resolve_vfx_resource(context, effect)
                if not result.get('found'):
                    report.append('VFX PASSIVE MISSING: %s' % effect)
                    owner['wot_prefab_effect_missing'] = effect
                    continue
                fx = load_vfx_file(context, result['path'], parent=owner, logical_resource_path=effect, origin_info=result, passive=True)
            if fx is not None:
                fx.location = (0.0, 0.0, 0.0)
                fx.rotation_euler = (0.0, 0.0, 0.0)
                fx.scale = (1.0, 1.0, 1.0)
                fx['wot_prefab_effect_resource'] = effect
                fx['wot_prefab_owner_uuid'] = node.get('uuid') or ''
                fx['wot_prefab_embedded_effect'] = True
                fx['wot_vfx_prefab_passive'] = True
                imported += 1
                report.append('EFF/VFX PASSIVE IMPORT: %s -> %s' % (effect, owner.name))
        except Exception as exc:
            report.append('EFF/VFX PASSIVE IMPORT ERROR: %s -> %s' % (effect, exc))
    return imported
