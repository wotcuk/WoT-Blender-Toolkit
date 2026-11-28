# -*- coding: utf-8 -*-
"""Nested WoT prefab-reference composition helpers.

A serialized GameObject may contain a top-level ``prefab`` field.  That field is
not another component and must not be flattened into the parent resource.  It is
an external prefab instance.  The parent GameObject keeps its own UUID,
components/flags/transform and may also provide an ``overrides`` map keyed by
UUIDs from the referenced prefab.

This module keeps those two concerns separate:

* resolve/load the referenced .prefab exactly (unpacked resources or .pkg),
* apply the instance's UUID-keyed overrides to a private effective copy,
* diff an edited effective copy back to a sparse overrides map for parent export.
"""

import copy
import os

from .schema import load_prefab_file, walk_game_objects, index_game_objects

try:
    from ..file_finder import WoTFileFinder
except Exception:
    WoTFileFinder = None


MAX_REFERENCE_DEPTH = 16


def _split_pkg_reference(resource_path):
    text = str(resource_path or '').replace('\\', '/').strip()
    if '::' in text:
        pkg, internal = text.split('::', 1)
        return pkg.strip(), internal.lstrip('/')
    return '', text.lstrip('/')


def _find_unpacked_exact(resource_path, base_dir):
    """Resolve a resource path without unsafe basename/deep-search fallback."""
    if not resource_path:
        return None
    try:
        if os.path.isabs(resource_path) and os.path.isfile(resource_path):
            return os.path.abspath(resource_path)
    except Exception:
        pass

    _pkg, rel = _split_pkg_reference(resource_path)
    if not rel or any(part == '..' for part in rel.split('/')):
        return None

    # A bare filename may intentionally live next to the parent prefab.
    if base_dir:
        direct = os.path.normpath(os.path.join(os.path.abspath(base_dir), *rel.split('/')))
        if os.path.isfile(direct):
            return direct

    # Most WoT prefab references are root-relative (content/..., particles/...).
    current = os.path.abspath(base_dir or os.getcwd())
    while True:
        candidate = os.path.normpath(os.path.join(current, *rel.split('/')))
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return None


def resolve_prefab_resource(resource_path, base_dir):
    """Return a concrete .prefab file for one serialized prefab reference."""
    if not resource_path:
        return None

    exact = _find_unpacked_exact(resource_path, base_dir)
    if exact:
        return exact

    if WoTFileFinder is None:
        return None

    pkg_hint, internal = _split_pkg_reference(resource_path)
    if not internal:
        return None
    finder = WoTFileFinder()
    try:
        return finder.find(
            target_file=internal,
            base_dir=base_dir or '',
            internal_path=internal,
            force_pkg=True,
            pkg_name=(pkg_hint or None),
        )
    except Exception:
        return None


def normalized_reference_key(path):
    try:
        return os.path.normcase(os.path.abspath(path))
    except Exception:
        return str(path or '').replace('\\', '/').lower()


def prefab_reference_nodes(root):
    for node in walk_game_objects(root):
        ref = node.get('prefab')
        if isinstance(ref, str) and ref.strip():
            yield node


def _deep_merge_dict(dst, patch):
    for key, value in (patch or {}).items():
        if value is None:
            dst.pop(key, None)
            continue
        old = dst.get(key)
        if isinstance(old, dict) and isinstance(value, dict):
            _deep_merge_dict(old, value)
        else:
            dst[key] = copy.deepcopy(value)
    return dst


def _set_path(container, parts, value):
    if not parts:
        return
    current = container
    for part in parts[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            child = {}
            current[part] = child
        current = child
    leaf = parts[-1]
    if value is None:
        current.pop(leaf, None)
    else:
        current[leaf] = copy.deepcopy(value)


def _apply_component_dict_patch(component, patch):
    """Apply an override component object, including slash-addressed fields."""
    for raw_key, value in (patch or {}).items():
        key = str(raw_key)
        if '/' in key:
            _set_path(component, [p for p in key.split('/') if p], value)
            continue
        if value is None:
            component.pop(key, None)
        elif isinstance(value, dict) and isinstance(component.get(key), dict):
            _apply_component_dict_patch(component[key], value)
        else:
            component[key] = copy.deepcopy(value)


def _apply_components_patch(node, comp_patch):
    comps = node.setdefault('components', {})
    if not isinstance(comps, dict):
        comps = {}
        node['components'] = comps

    for raw_key, value in (comp_patch or {}).items():
        key = str(raw_key)
        if '/' in key:
            comp_name, remainder = key.split('/', 1)
            if value is None and comp_name not in comps:
                continue
            comp = comps.get(comp_name)
            if not isinstance(comp, dict):
                comp = {}
                comps[comp_name] = comp
            _set_path(comp, [p for p in remainder.split('/') if p], value)
            continue

        if value is None:
            comps.pop(key, None)
        elif isinstance(value, dict):
            comp = comps.get(key)
            if not isinstance(comp, dict):
                comp = {}
                comps[key] = comp
            _apply_component_dict_patch(comp, value)
        else:
            comps[key] = copy.deepcopy(value)


def _materialize_override_child(raw_child):
    clone = copy.deepcopy(raw_child)
    raw_components = clone.get('components')
    if isinstance(raw_components, dict):
        clone['components'] = {}
        _apply_components_patch(clone, raw_components)
    children = clone.get('children')
    if isinstance(children, list):
        clone['children'] = [
            _materialize_override_child(child) if isinstance(child, dict) else copy.deepcopy(child)
            for child in children
        ]
    return clone


def _merge_children(node, children_patch):
    if not isinstance(children_patch, list):
        return
    children = node.setdefault('children', [])
    if not isinstance(children, list):
        children = []
        node['children'] = children
    by_uuid = {
        str(child.get('uuid') or ''): child
        for child in children if isinstance(child, dict) and child.get('uuid')
    }
    for incoming in children_patch:
        if not isinstance(incoming, dict):
            continue
        uid = str(incoming.get('uuid') or '')
        if uid and uid in by_uuid:
            _merge_node_patch(by_uuid[uid], incoming)
        else:
            clone = _materialize_override_child(incoming)
            children.append(clone)
            if uid:
                by_uuid[uid] = clone


def _merge_node_patch(node, patch):
    if not isinstance(node, dict) or not isinstance(patch, dict):
        return
    for key, value in patch.items():
        if key == 'uuid':
            # Overrides target the source UUID; changing it would break the key.
            continue
        if key == 'components':
            _apply_components_patch(node, value if isinstance(value, dict) else {})
        elif key == 'children':
            _merge_children(node, value)
        elif value is None:
            node.pop(key, None)
        elif isinstance(value, dict) and isinstance(node.get(key), dict):
            _deep_merge_dict(node[key], value)
        else:
            node[key] = copy.deepcopy(value)


def apply_instance_overrides(data, overrides):
    """Return (effective_data, stats) after applying a parent instance override map.

    The observed corpus uses both whole-component patches and slash-addressed
    component fields such as ``cgf::TransformComponent/position/x``.  Component
    value ``null`` removes a component.  ``children`` patches add/merge children.
    """
    out = copy.deepcopy(data)
    stats = {'requested': 0, 'applied': 0, 'missing': []}
    if not isinstance(overrides, dict) or not overrides:
        return out, stats

    for source_uuid, patch in overrides.items():
        stats['requested'] += 1
        idx = index_game_objects(out.get('objects') or {})
        node = idx.get(str(source_uuid))
        if node is None:
            stats['missing'].append(str(source_uuid))
            continue
        if isinstance(patch, dict):
            _merge_node_patch(node, patch)
            stats['applied'] += 1
    return out, stats


def load_prefab_instance_data(filepath, overrides=None):
    base = load_prefab_file(filepath)
    return apply_instance_overrides(base, overrides)


def _equivalent(base, edited, tol=1.0e-6):
    if isinstance(base, bool) or isinstance(edited, bool):
        return base == edited
    if isinstance(base, (int, float)) and isinstance(edited, (int, float)):
        try:
            return abs(float(base) - float(edited)) <= tol
        except Exception:
            return base == edited
    if isinstance(base, dict) and isinstance(edited, dict):
        if set(base.keys()) != set(edited.keys()):
            return False
        return all(_equivalent(base[k], edited[k], tol) for k in base.keys())
    if isinstance(base, list) and isinstance(edited, list):
        return len(base) == len(edited) and all(
            _equivalent(a, b, tol) for a, b in zip(base, edited)
        )
    return base == edited


def _dict_leaf_diff(base, edited, prefix, out, warnings):
    """Emit slash-addressed leaf edits under one component name."""
    if isinstance(base, dict) and isinstance(edited, dict):
        for key in sorted(set(base.keys()) | set(edited.keys()), key=str):
            child_prefix = prefix + '/' + str(key)
            if key not in edited:
                # Null path deletion is the natural inverse of the observed
                # slash-addressed override form. Keep a warning because corpus
                # evidence for null is strongest at whole-component level.
                out[child_prefix] = None
                warnings.append('nested field deletion encoded as null: %s' % child_prefix)
            elif key not in base:
                out[child_prefix] = copy.deepcopy(edited[key])
            else:
                _dict_leaf_diff(base[key], edited[key], child_prefix, out, warnings)
        return
    if not _equivalent(base, edited):
        out[prefix] = copy.deepcopy(edited)


def _encode_component_override_value(value):
    """Encode a full component value into the slash-field form seen in overrides."""
    if not isinstance(value, dict):
        return copy.deepcopy(value)
    if not value:
        return {}
    out = {}

    def rec(obj, prefix=''):
        if isinstance(obj, dict):
            if not obj and prefix:
                out[prefix] = {}
                return
            for key, child in obj.items():
                path = (prefix + '/' + str(key)) if prefix else str(key)
                if isinstance(child, dict):
                    rec(child, path)
                else:
                    out[path] = copy.deepcopy(child)
        else:
            if prefix:
                out[prefix] = copy.deepcopy(obj)
    rec(value)
    return out


def _encode_override_child(node):
    """Encode an effective GameObject back into overrides.children representation."""
    out = {}
    for key, value in (node or {}).items():
        if key == 'components' and isinstance(value, dict):
            comps = {}
            for comp_name, comp_value in value.items():
                comps[str(comp_name)] = _encode_component_override_value(comp_value)
            out['components'] = comps
        elif key == 'children' and isinstance(value, list):
            out['children'] = [
                _encode_override_child(child) if isinstance(child, dict) else copy.deepcopy(child)
                for child in value
            ]
        else:
            out[key] = copy.deepcopy(value)
    return out


def _components_diff(base_components, edited_components, warnings):
    base_components = base_components if isinstance(base_components, dict) else {}
    edited_components = edited_components if isinstance(edited_components, dict) else {}
    patch = {}
    for name in sorted(set(base_components.keys()) | set(edited_components.keys()), key=str):
        if name not in edited_components:
            patch[name] = None
        elif name not in base_components:
            patch[name] = _encode_component_override_value(edited_components[name])
        elif not _equivalent(base_components[name], edited_components[name]):
            b = base_components[name]
            e = edited_components[name]
            if isinstance(b, dict) and isinstance(e, dict):
                _dict_leaf_diff(b, e, str(name), patch, warnings)
            else:
                patch[name] = copy.deepcopy(e)
    return patch


def _parent_map(root):
    out = {}
    def rec(node, parent=None):
        uid = str(node.get('uuid') or '')
        if uid:
            out[uid] = parent
        for child in node.get('children', []) or []:
            if isinstance(child, dict):
                rec(child, node)
    rec(root)
    return out


def build_instance_overrides(base_data, edited_data):
    """Diff one edited nested prefab instance back to a parent ``overrides`` map.

    Existing source GameObjects are patched by source UUID. New children are
    emitted through their source parent's ``children`` override. Source child
    deletion has no verified corpus encoding, so it is reported and omitted
    rather than inventing a destructive format.
    """
    base_root = (base_data or {}).get('objects') or {}
    edit_root = (edited_data or {}).get('objects') or {}
    base_idx = index_game_objects(base_root)
    edit_idx = index_game_objects(edit_root)
    base_parents = _parent_map(base_root)
    edit_parents = _parent_map(edit_root)
    overrides = {}
    warnings = []

    for uid, base_node in base_idx.items():
        uid = str(uid or '')
        if not uid:
            continue
        edited = edit_idx.get(uid)
        if edited is None:
            warnings.append('source GameObject deletion not encoded in overrides: %s' % uid)
            continue

        patch = {}
        if not _equivalent(base_node.get('name'), edited.get('name')):
            patch['name'] = edited.get('name')
        if not _equivalent(base_node.get('flags'), edited.get('flags')):
            if 'flags' in edited:
                patch['flags'] = copy.deepcopy(edited.get('flags'))
            else:
                patch['flags'] = None
        if not _equivalent(base_node.get('prefab'), edited.get('prefab')):
            if 'prefab' in edited:
                patch['prefab'] = edited.get('prefab')
            else:
                patch['prefab'] = None
        if not _equivalent(base_node.get('overrides'), edited.get('overrides')):
            if 'overrides' in edited:
                patch['overrides'] = copy.deepcopy(edited.get('overrides'))
            else:
                patch['overrides'] = None

        comp_patch = _components_diff(
            base_node.get('components') or {},
            edited.get('components') or {},
            warnings,
        )
        if comp_patch:
            patch['components'] = comp_patch

        # New direct children are represented inside the source parent's patch.
        base_children = {
            str(c.get('uuid') or '') for c in (base_node.get('children') or [])
            if isinstance(c, dict) and c.get('uuid')
        }
        additions = []
        for child in edited.get('children', []) or []:
            if not isinstance(child, dict):
                continue
            cuid = str(child.get('uuid') or '')
            if cuid and cuid not in base_children and cuid not in base_idx:
                additions.append(_encode_override_child(child))
        if additions:
            patch['children'] = additions

        if patch:
            overrides[uid] = patch

    # New nodes whose parent is itself new are already included in that new
    # subtree. New nodes attached to a source parent were handled above.
    for uid, edited in edit_idx.items():
        uid = str(uid or '')
        if not uid or uid in base_idx:
            continue
        parent = edit_parents.get(uid)
        if parent is None:
            warnings.append('new root-level GameObject cannot be encoded in instance overrides: %s' % uid)
            continue
        parent_uid = str(parent.get('uuid') or '')
        if parent_uid not in base_idx:
            continue

    return overrides, warnings
