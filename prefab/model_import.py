# -*- coding: utf-8 -*-
import os
from pathlib import Path
import bpy
from mathutils import Matrix

from .constants import (
    PROP_INSTANCE_ID, PROP_SERIALIZED_UUID, PROP_DYNAMIC_MODEL,
    PROP_MODEL_OWNER_UUID, PROP_MODEL_ROLE, PROP_IS_GO,
)
from .transforms import apply_transform_component

try:
    from ..import_bw_primitives_textured import load_bw_primitive_textured
    from ..import_bw_primitives import load_bw_primitive_from_file
    from ..file_finder import WoTFileFinder
except Exception:
    load_bw_primitive_textured = None
    load_bw_primitive_from_file = None
    WoTFileFinder = None


def _new_objects(before_names):
    return [o for o in bpy.data.objects if o.name not in before_names]


def _top_level_of_new(objects):
    s=set(objects)
    return [o for o in objects if o.parent not in s]


def _mark_group(objects, instance_id, owner_uuid):
    for o in objects:
        o[PROP_INSTANCE_ID]=instance_id
        o[PROP_MODEL_OWNER_UUID]=owner_uuid


def _find_unpacked_exact(model_path, prefab_dir):
    """Resolve a WoT resource path without ever falling back to basename search.

    Prefabs normally store root-relative resource paths such as
    ``vehicles/sweden/.../Hull.model``.  The prefab itself can be anywhere in an
    unpacked resource tree, so walk upward and append the *complete* resource
    path at each level.  This is deliberately different from WoTFileFinder's
    generic deep-search fallback: ``Hull.model`` is not a unique filename.
    """
    if not model_path or not prefab_dir:
        return None

    rel = str(model_path).replace('\\', '/').lstrip('/')
    # Resource references are not filesystem traversal instructions.
    if any(part == '..' for part in rel.split('/')):
        return None

    current = os.path.abspath(prefab_dir)
    while True:
        candidate = os.path.normpath(os.path.join(current, *rel.split('/')))
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return None


def _find_model_file(model_path, prefab_dir, finder):
    if not model_path:
        return None

    # Editor-created prefabs may temporarily store an absolute filesystem path
    # when the chosen model is outside res_mods. It is not a valid final WoT
    # resource path, but Blender should still be able to reopen/edit it.
    try:
        if os.path.isabs(model_path) and os.path.isfile(model_path):
            return os.path.abspath(model_path)
    except Exception:
        pass

    # 1) Unpacked resources: exact full resource path only.
    exact = _find_unpacked_exact(model_path, prefab_dir)
    if exact:
        return exact

    # 2) Game packages: force exact ``internal_path`` lookup.
    # Never call the normal finder mode here because it performs a recursive
    # basename search before package lookup.  With names such as Hull.model that
    # can silently resolve a completely different vehicle (e.g. Ares).
    if finder is None:
        return None
    try:
        return finder.find(
            target_file=model_path,
            base_dir=prefab_dir,
            internal_path=model_path.replace('\\', '/'),
            force_pkg=True,
        )
    except Exception:
        return None


def import_dynamic_model(node, parent_obj, collection, instance_id, prefab_dir, report, existing_anchor=None, explicit_file=None, import_textures=True, import_empty=True):
    comps=node.get('components') or {}
    dyn=comps.get('BW::DynamicModel') or {}
    model_path=dyn.get('modelName') or ''
    owner_uuid=node.get('uuid','')
    name=node.get('name') or os.path.basename(model_path) or 'DynamicModel'

    # A DynamicModel is a component of the serialized GO, not a second GO.
    # Reuse an already represented structural object (most importantly when the
    # prefab root itself owns BW::DynamicModel).
    if existing_anchor is None:
        anchor=bpy.data.objects.new(name,None)
        collection.objects.link(anchor)
        anchor.parent=parent_obj
    else:
        anchor=existing_anchor

    # The anchor is the serialized DynamicModel GameObject; its UUID/components
    # are mirrored by importer/resource helpers. Keep only the convenient model
    # path alias here.
    anchor[PROP_DYNAMIC_MODEL]=model_path
    apply_transform_component(anchor, comps.get('cgf::TransformComponent') or {})

    finder=WoTFileFinder() if WoTFileFinder is not None else None
    found=os.path.abspath(explicit_file) if explicit_file else _find_model_file(model_path,prefab_dir,finder)
    if found:
        report.append('MODEL SOURCE: %s -> %s' % (model_path, found))
    if not found or load_bw_primitive_textured is None:
        anchor.empty_display_type='CUBE'
        anchor.empty_display_size=.5
        report.append('MODEL NOT FOUND: %s' % model_path)
        return {'anchor':anchor,'armature':None,'objects':[anchor],'model_path':model_path,'uuid':owner_uuid}

    before=set(bpy.data.objects.keys())
    context={'last_pkg': getattr(finder,'last_found_pkg',None)}
    try:
        if import_textures or load_bw_primitive_from_file is None:
            load_bw_primitive_textured(
                collection, Path(found), import_empty=bool(import_empty),
                finder=finder, context=context
            )
        else:
            load_bw_primitive_from_file(
                collection, Path(found), bool(import_empty)
            )
    except Exception as exc:
        report.append('MODEL IMPORT FAILED: %s -> %s' % (model_path,exc))
        return {'anchor':anchor,'armature':None,'objects':[anchor],'model_path':model_path,'uuid':owner_uuid}

    created=_new_objects(before)
    _mark_group(created,instance_id,owner_uuid)
    top=_top_level_of_new(created)
    for obj in top:
        obj.parent=anchor
        try: obj.matrix_parent_inverse=Matrix.Identity(4)
        except Exception: pass

    arms=[o for o in created if o.type=='ARMATURE']
    arm=arms[0] if arms else None
    if arm is not None:
        try: arm.hide_set(False)
        except Exception: pass
        try: arm.hide_viewport=False
        except Exception: pass
        try: arm.show_in_front=True
        except Exception: pass
        arm[PROP_INSTANCE_ID]=instance_id
        arm[PROP_MODEL_OWNER_UUID]=owner_uuid
        arm[PROP_DYNAMIC_MODEL]=model_path
        report.append('MODEL OK: %s -> armature %s' % (model_path,arm.name))
    else:
        report.append('MODEL IMPORTED WITHOUT ARMATURE: %s' % model_path)

    return {'anchor':anchor,'armature':arm,'objects':[anchor]+created,'model_path':model_path,'uuid':owner_uuid}


def apply_state_switcher_visibility(root_node, model_bindings, report):
    sw=(root_node.get('components') or {}).get('BW::StateSwitcherComponent')
    if not isinstance(sw,dict): return
    role_by_uuid={str(v):str(k) for k,v in sw.items() if isinstance(v,str)}
    for uid,b in model_bindings.items():
        role=role_by_uuid.get(uid,'')
        if not role: continue
        for o in b['objects']:
            o[PROP_MODEL_ROLE]=role
        # Import every resource, but make the normal state the default view.
        hidden=(role!='normal')
        for o in b['objects']:
            try: o.hide_set(hidden)
            except Exception: pass
            try: o.hide_render=hidden
            except Exception: pass
        report.append('MODEL STATE: %s -> %s%s' % (b['model_path'],role,' (hidden)' if hidden else ''))


def model_resource_path_from_file(filepath):
    """Return (serialized_model_name, is_game_resource_path).

    A directly browsable file normally comes from res_mods. If it is inside
    ``.../res_mods/<version>/`` store the WoT resource-relative path. Any
    other filesystem location is kept as an absolute editor path and should
    trigger a warning because WoT will not resolve it as a packaged resource.
    """
    if not filepath:
        return '', False
    # A VFS import is staged on disk only for the native importer.  The
    # serialized DynamicModel.modelName MUST remain the WoT-relative path.
    # ImportHelper gets the staging filename, not the archive URI.
    try:
        from ..wot_vfs.import_session import stage_for_path
        selected = stage_for_path(filepath)
        if selected and selected[1]:
            return selected[1], True
    except (ImportError, AttributeError, OSError, ValueError):
        pass
    full = os.path.abspath(filepath).replace('\\', '/')
    low = full.lower()
    marker = '/res_mods/'
    pos = low.find(marker)
    if pos >= 0:
        tail = full[pos + len(marker):]
        parts = tail.split('/')
        if len(parts) >= 2:
            return '/'.join(parts[1:]), True
    return full, False
