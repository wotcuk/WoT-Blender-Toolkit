# -*- coding: utf-8 -*-
from __future__ import annotations
import os
from pathlib import Path
import bpy
from .eff_codec import InfluxLink, unpack_effbin, read_eff_source, pack_effbin, write_eff_source
from .resource_resolver import resolve_vfx_resource, detect_origin

PROP_EFF_ROOT = 'wot_eff_root'
PROP_EFF_BRANCH = 'wot_eff_branch'
PROP_EFF_PATH = 'wot_eff_vfx_resource_path'
PROP_EFF_LINK_INDEX = 'wot_eff_link_index'
PROP_VFX_ROOT = 'wot_vfx_root'

# Legacy properties are read for old .blend files, but new imports no longer
# create visible "Influx N" containers in the Outliner.
PROP_EFF_INFLUX = 'wot_eff_influx'


def create_empty(name, parent=None, collection=None):
    obj = bpy.data.objects.new(name, None)
    if collection is None and parent is not None:
        try:
            collection = parent.users_collection[0]
        except Exception:
            collection = None
    (collection or bpy.context.collection).objects.link(obj)
    obj.empty_display_type = 'PLAIN_AXES'
    if parent is not None:
        obj.parent = parent
    return obj


def _links_from_file(filepath):
    low = filepath.lower()
    if low.endswith('.effbin'):
        return unpack_effbin(Path(filepath).read_bytes()), 'EFFBIN'
    links = read_eff_source(filepath)
    if not links:
        raise ValueError('This .eff does not contain modern Actions/Influx VFX links; legacy Source/TintShader EFF is intentionally ignored')
    return links, 'EFF'


def _branch_container(eff_root, role, create=False, collection=None):
    role = str(role or '').lower()
    for child in eff_root.children:
        if str(child.get(PROP_EFF_BRANCH, '') or '').lower() == role:
            return child
    if not create:
        return None
    branch = create_empty('content_' + role, parent=eff_root, collection=collection)
    branch[PROP_EFF_BRANCH] = role
    branch['wot_eff_editor_container'] = True
    return branch



def _resolve_child_vfx(context, eff_filepath, eff_logical_path, child_path):
    """Resolve root-relative or EFF-relative VFX references, with .vfx/.vfxbin fallback."""
    child_path = str(child_path or '').strip()
    result = resolve_vfx_resource(context, child_path)
    if result.get('found'):
        return result

    normalized_child = child_path.replace('\\', '/').lstrip('./')
    # Some EFF files store a filename/path relative to the EFF resource folder.
    if eff_logical_path and not os.path.isabs(child_path):
        base = os.path.dirname(str(eff_logical_path).replace('\\', '/'))
        if base:
            joined = (base.rstrip('/') + '/' + normalized_child).replace('//', '/')
            rel_result = resolve_vfx_resource(context, joined)
            if rel_result.get('found'):
                rel_result['resolved_from_relative_eff_path'] = True
                return rel_result

    # Filesystem/imported EFF fallback for side-by-side editor resources.
    if not os.path.isabs(child_path):
        local = os.path.normpath(os.path.join(os.path.dirname(eff_filepath), child_path))
        root, ext = os.path.splitext(local)
        candidates = [local]
        if ext.lower() == '.vfx':
            candidates.append(root + '.vfxbin')
        elif ext.lower() == '.vfxbin':
            candidates.append(root + '.vfx')
        elif not ext:
            candidates.extend([local + '.vfx', local + '.vfxbin'])
        for candidate in candidates:
            if os.path.isfile(candidate):
                return {
                    'found': True,
                    'path': os.path.abspath(candidate),
                    'resource_path': child_path,
                    'origin': 'filesystem',
                    'actual_format': 'VFXBIN' if candidate.lower().endswith('.vfxbin') else 'VFX',
                    'resolved_from_relative_eff_path': True,
                }
    return result


def _missing_vfx(branch, logical_path, link_index, role, reason='not found'):
    name = os.path.basename(str(logical_path).replace('\\', '/')) or ('Missing_%s_%d.vfx' % (role, link_index))
    obj = create_empty('[Missing] ' + name, parent=branch)
    obj.empty_display_type = 'CUBE'
    obj.empty_display_size = 0.35
    obj['wot_vfx_missing'] = True
    obj['wot_vfx_resource_path'] = str(logical_path)
    obj[PROP_EFF_PATH] = str(logical_path)
    obj[PROP_EFF_LINK_INDEX] = int(link_index)
    obj['wot_vfx_eff_role'] = role
    obj['wot_vfx_missing_reason'] = reason
    return obj


def import_eff(context, filepath, vfx_loader, parent=None, collection=None, logical_resource_path=None):
    filepath = os.path.abspath(filepath)
    links, source_format = _links_from_file(filepath)
    collection = collection or (parent.users_collection[0] if parent is not None and parent.users_collection else context.collection)
    root = create_empty(os.path.basename(filepath), parent=parent, collection=collection)
    root[PROP_EFF_ROOT] = True
    root['wot_eff_source_path'] = filepath
    if logical_resource_path:
        root['wot_eff_resource_path'] = str(logical_resource_path)
    root['wot_eff_source_format'] = source_format
    root['wot_eff_active_content'] = 'deferred'
    root['wot_eff_active_link'] = 1 if links else 0
    root['wot_eff_link_count'] = len(links)
    root['wot_vfx_editor_tab'] = 'EMITTER'
    origin, info = detect_origin(context, filepath)
    root['wot_eff_origin'] = origin
    if info:
        root['wot_eff_resource_path'] = info.get('resource_path', '')
        root['wot_eff_resmods_version'] = info.get('version', '')

    # Visible editor hierarchy:
    # EFF
    #   content_deferred
    #       some_effect.vfx/bin
    #   content_forward
    #       another_effect.vfx/bin
    # The EFF binary still stores Actions/Influx pairs internally. Pairing is
    # preserved losslessly through wot_eff_link_index instead of an Outliner
    # object named "Influx N".
    branches = {
        'deferred': _branch_container(root, 'deferred', create=True, collection=collection),
        'forward': _branch_container(root, 'forward', create=True, collection=collection),
    }

    for index, link in enumerate(links, 1):
        for role, logical_path in (('forward', link.forward), ('deferred', link.deferred)):
            logical_path = str(logical_path or '').strip()
            if not logical_path:
                continue
            branch = branches[role]
            result = _resolve_child_vfx(context, filepath, logical_resource_path or root.get('wot_eff_resource_path', ''), logical_path)
            if not result.get('found'):
                _missing_vfx(branch, logical_path, index, role, 'VFX/VFXBIN not found in res_mods or game packages')
                continue
            try:
                vfx_root = vfx_loader(
                    context,
                    result['path'],
                    parent=branch,
                    logical_resource_path=logical_path,
                    origin_info=result,
                )
                if vfx_root is not None:
                    vfx_root['wot_vfx_eff_role'] = role
                    vfx_root[PROP_EFF_LINK_INDEX] = int(index)
                    vfx_root[PROP_EFF_PATH] = logical_path
            except Exception as exc:
                _missing_vfx(branch, logical_path, index, role, 'Import failed: %s' % exc)
                print('[WoT EFF] VFX import failed:', logical_path, exc)

    # Deferred is the default editor content. Hide Forward immediately, while
    # preserving each object's original/user visibility for later restoration.
    set_content_visibility(root, 'deferred')

    try:
        context.view_layer.objects.active = root
        root.select_set(True)
    except Exception:
        pass
    return root





def create_editor_eff(context, name="NewEffect.eff", resource_path="", vfx_creator=None,
                      initial_vfx_name="NewEffect.vfx", initial_vfx_path="",
                      create_initial_vfx=True, parent=None, collection=None):
    """Create an editable EFF using the same hierarchy/properties as import_eff.

    ``vfx_creator`` is intentionally injected by the caller to avoid a module
    cycle.  It must return ``(vfx_root, settings_obj)`` and should be the normal
    VFX editor creator.  This keeps Shift+A EFF resources indistinguishable from
    imported EFF resources to the existing N-panel/runtime.
    """
    collection = collection or (parent.users_collection[0] if parent is not None and parent.users_collection else context.collection)
    root_name = str(name or "NewEffect.eff")
    if not root_name.lower().endswith(('.eff', '.effbin')):
        root_name += '.eff'
    root = create_empty(root_name, parent=parent, collection=collection)
    root[PROP_EFF_ROOT] = True
    root['wot_eff_source_path'] = ''
    root['wot_eff_resource_path'] = str(resource_path or '').replace('\\', '/')
    root['wot_eff_source_format'] = 'EFF'
    root['wot_eff_active_content'] = 'deferred'
    root['wot_eff_active_link'] = 1 if create_initial_vfx else 0
    root['wot_eff_link_count'] = 1 if create_initial_vfx else 0
    root['wot_vfx_editor_tab'] = 'EMITTER'
    root['wot_eff_origin'] = 'editor'

    branches = {
        'deferred': _branch_container(root, 'deferred', create=True, collection=collection),
        'forward': _branch_container(root, 'forward', create=True, collection=collection),
    }

    settings_obj = None
    if create_initial_vfx and vfx_creator is not None:
        logical = str(initial_vfx_path or initial_vfx_name or 'NewEffect.vfx').replace('\\', '/')
        display = os.path.basename(logical) or str(initial_vfx_name or 'NewEffect.vfx')
        vfx_root, settings_obj = vfx_creator(
            context,
            name=display,
            resource_path=logical,
            parent=branches['deferred'],
            lod_name='LOD_0',
            emitter_name='Emitter',
        )
        if vfx_root is not None:
            vfx_root['wot_vfx_eff_role'] = 'deferred'
            vfx_root[PROP_EFF_LINK_INDEX] = 1
            vfx_root[PROP_EFF_PATH] = logical

    set_content_visibility(root, 'deferred')
    return root, settings_obj

def _walk_subtree(root):
    stack = [root]
    while stack:
        obj = stack.pop()
        yield obj
        stack.extend(list(obj.children))


def set_content_visibility(eff_root, active_role):
    """Hide the inactive content branch without destroying per-object user state."""
    active_role = str(active_role or 'deferred').lower()
    for role in ('deferred', 'forward'):
        branch = _branch_container(eff_root, role, create=False)
        if branch is None:
            continue
        hide_branch = role != active_role
        for obj in _walk_subtree(branch):
            if hide_branch:
                try:
                    if not bool(obj.get('wot_eff_content_hidden_managed', False)):
                        obj['wot_eff_content_prev_hidden'] = bool(obj.hide_get())
                        obj['wot_eff_content_hidden_managed'] = True
                    obj.hide_set(True)
                except Exception:
                    pass
            else:
                try:
                    if bool(obj.get('wot_eff_content_hidden_managed', False)):
                        obj.hide_set(bool(obj.get('wot_eff_content_prev_hidden', False)))
                        for key in ('wot_eff_content_prev_hidden', 'wot_eff_content_hidden_managed'):
                            if key in obj:
                                del obj[key]
                except Exception:
                    pass


def _legacy_influx_index(obj):
    try:
        return int(obj.get('wot_eff_influx_index', 0))
    except Exception:
        return 0


def _link_index(obj):
    cur = obj
    while cur is not None:
        try:
            if PROP_EFF_LINK_INDEX in cur:
                return int(cur.get(PROP_EFF_LINK_INDEX, 0) or 0)
            if cur.get(PROP_EFF_INFLUX):
                return _legacy_influx_index(cur)
        except Exception:
            pass
        cur = getattr(cur, 'parent', None)
    return 0


def iter_content_items(eff_root, role):
    """Return visible VFX/missing nodes for one content branch, sorted by EFF link index."""
    branch = _branch_container(eff_root, role, create=False)
    if branch is not None:
        items = [c for c in branch.children if c.get(PROP_VFX_ROOT) or c.get('wot_vfx_missing')]
        return sorted(items, key=lambda o: (_link_index(o), o.name.lower()))

    # Compatibility with scenes imported by the previous editor layout.
    legacy = []
    for influx in eff_root.children:
        if not influx.get(PROP_EFF_INFLUX):
            continue
        idx = _legacy_influx_index(influx)
        for child in influx.children:
            if str(child.get(PROP_EFF_BRANCH, '')) != role:
                continue
            for item in child.children:
                if item.get(PROP_VFX_ROOT) or item.get('wot_vfx_missing'):
                    if PROP_EFF_LINK_INDEX not in item:
                        try:
                            item[PROP_EFF_LINK_INDEX] = idx
                        except Exception:
                            pass
                    legacy.append(item)
    return sorted(legacy, key=lambda o: (_link_index(o), o.name.lower()))


def _all_link_indices(eff_root):
    indices = set()
    try:
        count = int(eff_root.get('wot_eff_link_count', 0) or 0)
    except Exception:
        count = 0
    if count > 0:
        indices.update(range(1, count + 1))
    for role in ('forward', 'deferred'):
        for item in iter_content_items(eff_root, role):
            idx = _link_index(item)
            if idx > 0:
                indices.add(idx)
    return sorted(indices)


def _entry_node(eff_root, role, index):
    for item in iter_content_items(eff_root, role):
        if _link_index(item) == index:
            return item
    return None


def collect_entries(eff_root):
    result = []
    for index in _all_link_indices(eff_root):
        item = {'index': index}
        for role in ('forward', 'deferred'):
            node = _entry_node(eff_root, role, index)
            branch = _branch_container(eff_root, role, create=False)
            if node is not None:
                path = str(node.get(PROP_EFF_PATH, '') or node.get('wot_vfx_resource_path', '') or '')
                vfx = node if node.get(PROP_VFX_ROOT) else None
            else:
                path = ''
                vfx = None
            item[role + '_branch'] = branch
            item[role + '_node'] = node
            item[role + '_path'] = path
            item[role + '_vfx'] = vfx
        result.append(item)
    return result


def entries_to_links(entries):
    return [InfluxLink(x.get('forward_path', ''), x.get('deferred_path', '')) for x in entries]


def write_eff(filepath, export_format, links):
    Path(filepath).parent.mkdir(parents=True, exist_ok=True)
    if export_format == 'EFF':
        write_eff_source(filepath, links)
    else:
        Path(filepath).write_bytes(pack_effbin(links))
