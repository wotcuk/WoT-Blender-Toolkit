# -*- coding: utf-8 -*-
"""Ephemeral VFS input staging. Never persist temporary Windows paths in a .blend.

File Browser still receives a real file for native import/export operators. Once
its execute() returns, files are packed/virtualized and staging is removed.
"""
import functools
import os
import shutil
import sys
import tempfile
import uuid

_PENDING = {}
_CURRENT = None
_PATCHED = set()


def resolve_model_entry(index, logical):
    """For direct .visual/.primitives selection, import its owning .model.

    The existing Blender importer reads a .model XML to determine the actual
    .visual and .primitives resource paths. A .visual_processed cannot be
    treated as .model XML. Resource lookup uses the effective overlay.
    """
    from .index import normal_path
    logical=normal_path(logical)
    low=logical.casefold()
    suffixes=('.visual_processed','.visual','.primitives_processed','.primitives')
    suffix=next((ext for ext in suffixes if low.endswith(ext)),None)
    if suffix is None:
        return logical
    stem=logical[:-len(suffix)]
    model=stem+'.model'
    if index.lookup(model):
        return model
    # Some WoT models have a different filename, but their <node> and
    # <nodelessVisual> reference the chosen visual. Check bounded siblings.
    import io
    from xml.etree import ElementTree
    from ..common.XmlUnpacker import XmlUnpacker
    directory=logical.rpartition('/')[0]
    target=stem.casefold()
    basename=stem.rsplit('/',1)[-1].casefold()
    siblings=[item for item in index.list_dir(directory,show_all=True)
              if not item['is_dir'] and item['name'].casefold().endswith('.model')]
    if len(siblings)>128:
        raise ValueError('More than 128 neighboring .model files: select the matching .model explicitly')
    for item in siblings:
        try:
            data=index.read_bytes(item['path'],max_bytes=2*1024*1024)
            if data[:4]==b'EN\xa1b':
                tree=XmlUnpacker().read(io.BytesIO(data))
            else:
                tree=ElementTree.fromstring(data)
            for node in tree.iter():
                if node.tag.casefold() not in ('node','nodelessvisual','billboardvisual') or not node.text:
                    continue
                value=node.text.strip().replace('\\','/').strip('/').casefold()
                if value == target or (value == basename and item['path'].rpartition('/')[0].casefold()==directory.casefold()):
                    return item['path']
        except Exception:
            continue
    raise FileNotFoundError('A matching .model was not found for '+logical+
                            '. Select the associated .model file or check its resource reference.')


def _is_within_directory(candidate, directory):
    """Return False (rather than crashing) if paths are on different drives.

    Import staging is normally on C: while WoT/res_mods may be on I:.
    Windows os.path.commonpath raises ValueError for that perfectly normal
    situation; a different drive simply means we must copy to the stage.
    """
    candidate = os.path.normcase(os.path.abspath(candidate))
    directory = os.path.normcase(os.path.abspath(directory))
    try:
        return os.path.commonpath((candidate, directory)) == directory
    except (ValueError, OSError):
        return False


def stage_input(index, logical, companions=()):
    """Stage a selected import plus model-side companions in ONE temporary tree.

    This also supports the importer path with Import Textures disabled (which
    checks sibling .visual/.primitives directly instead of calling the finder).
    All data is read from the effective overlay, never written to .pkg/.wotmod.
    """
    from .index import normal_path
    logical = normal_path(logical)
    root = tempfile.mkdtemp(prefix='wot_vfs_import_')

    def stage_one(resource):
        resource = normal_path(resource)
        physical = index.materialize(resource, cache_dir=root)
        # res_mods data must be staged too, so all paths belong to the import
        # session, can be virtualized, and are removed at session completion.
        if not _is_within_directory(physical, root):
            target = os.path.join(root, *resource.split('/'))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.getsize(physical) > 512 * 1024 * 1024:
                raise ValueError('Resource exceeds 512 MiB staging limit')
            shutil.copyfile(physical, target)
            physical = target
        return physical

    try:
        physical = stage_one(logical)
        sidecars = set(companions)
        if logical.casefold().endswith('.model'):
            stem=logical[:-len('.model')]
            for ext in ('.visual_processed','.visual','.primitives_processed','.primitives'):
                sidecars.add(stem+ext)
        for item in sorted(sidecars):
            item = normal_path(item)
            if item != logical and index.lookup(item):
                stage_one(item)
        _PENDING[os.path.normcase(os.path.abspath(physical))] = (root, logical)
        return physical
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise


def stage_for_path(path):
    return _PENDING.get(os.path.normcase(os.path.abspath(str(path or ''))))


def current_stage():
    return _CURRENT


def _as_virtual(value, root):
    try:
        full = os.path.normcase(os.path.abspath(os.path.expanduser(str(value))))
        prefix = os.path.normcase(os.path.abspath(root))
        if os.path.commonpath((full, prefix)) != prefix or full == prefix:
            return None
        relative = os.path.relpath(full, prefix).replace(os.sep, '/')
        from .index import normal_path
        return normal_path(relative)
    except (ValueError, TypeError, OSError):
        return None


def _rewrite_idprops(datablock, root):
    try:
        keys = list(datablock.keys())
    except (AttributeError, RuntimeError):
        return
    for key in keys:
        try:
            old = datablock[key]
            if isinstance(old, str):
                logical = _as_virtual(old, root)
                if logical is not None:
                    datablock[key] = logical
        except Exception:
            continue


def finish_stage(path, previous_images=None):
    """Only run after the Blender importer returns, not when picker closes."""
    global _CURRENT
    key = os.path.normcase(os.path.abspath(str(path or '')))
    job = _PENDING.pop(key, None)
    if job is None:
        return
    root, logical = job
    can_delete = True
    try:
        import bpy
        # Don't sweep every texture; only physical images under the staging root.
        for image in bpy.data.images:
            try:
                newly_created = previous_images is not None and image.as_pointer() not in previous_images
                existing = str(getattr(image, 'filepath', '') or '')
                full = bpy.path.abspath(existing)
                virtual = _as_virtual(full, root)
                if virtual is None and not newly_created:
                    continue
                if virtual is None:
                    # DDS -> TGA/PNG conversion may have been packed by the
                    # legacy importer and removed from the Windows temp dir.
                    # It is safe to replace its pathname with a relative name.
                    if image.packed_file and os.path.normcase(full).startswith(os.path.normcase(tempfile.gettempdir()) + os.sep):
                        image.filepath = ''
                    continue
                if not image.packed_file:
                    try:
                        image.pack()
                    except Exception as exc:
                        print('[WoT VFS] Could not pack image %r: %s' % (image.name, exc))
                        can_delete = False  # Never leave a broken un-packed texture.
                        continue
                image.filepath = virtual
            except Exception as exc:
                print('[WoT VFS] Image finalization warning:', exc)
                can_delete = False
        for collection_name in ('objects','materials','actions','collections','meshes','armatures','scenes','node_groups'):
            try:
                collection = getattr(bpy.data, collection_name)
                for datablock in collection:
                    _rewrite_idprops(datablock, root)
                    try:
                        if collection_name == 'objects' and datablock.type == 'ARMATURE':
                            source = str(datablock.get('bw_model_source_path','') or '')
                            if source and not datablock.get('bw_model_resource_path') and not os.path.isabs(source):
                                stem, ext = os.path.splitext(source)
                                datablock['bw_model_resource_path'] = stem + '.model'
                    except Exception:
                        pass
            except Exception as exc:
                print('[WoT VFS] Metadata finalization warning:', exc)
    finally:
        if can_delete:
            shutil.rmtree(root, ignore_errors=True)
        else:
            print('[WoT VFS] Some imported images could not be packed. Stage retained:',root)
        _CURRENT = None


def _make_wrapped_execute(original):
    # Keep the exact (self, context) Blender RNA callback signature.
    @functools.wraps(original)
    def wrapped(self, context):
        global _CURRENT
        path = getattr(self, 'filepath', '')
        job = stage_for_path(path)
        is_tank = getattr(self, 'bl_idname', '') == 'import_model.dummy_load'
        if job is None and is_tank:
            root = tempfile.mkdtemp(prefix='wot_vfs_tank_')
            path = os.path.join(root, '__tank_import__')
            _PENDING[os.path.normcase(os.path.abspath(path))] = (root, '')
            job = (root, '')
        if job is None:
            return original(self, context)
        root, _virtual = job
        try:
            import bpy
            previous_images = {img.as_pointer() for img in bpy.data.images}
        except Exception:
            previous_images = None
        index = None
        old_root = None
        try:
            from . import _index
            index = _index(context)
            old_root = index.staging_root
            index.staging_root = root
            _CURRENT = root
            return original(self, context)
        finally:
            if index is not None:
                index.staging_root = old_root
            finish_stage(path, previous_images)
    return wrapped


def wrap_file_operators(package):
    """Wrap import operators *before bpy.utils.register_class*, once only.

    Normal importer logic and its advanced options remain unchanged.
    """
    import bpy
    from bpy_extras.io_utils import ImportHelper
    for module_name, module in tuple(sys.modules.items()):
        if not (module_name == package or module_name.startswith(package + '.')) or module is None:
            continue
        for value in vars(module).values():
            if not isinstance(value, type) or value.__module__ != module_name:
                continue
            if value in _PATCHED:
                continue
            try:
                is_blender_operator = issubclass(value, bpy.types.Operator)
                imported = issubclass(value, ImportHelper)
            except (TypeError, AttributeError):
                continue
            tank_operator = getattr(value, 'bl_idname', '') == 'import_model.dummy_load'
            if not is_blender_operator or not (imported or tank_operator) or 'execute' not in value.__dict__:
                continue
            original = value.__dict__['execute']
            value.execute = _make_wrapped_execute(original)
            _PATCHED.add(value)


def discard_other_stages(keep_path=None):
    """Release staging selections superseded by another native file pick."""
    keep = os.path.normcase(os.path.abspath(str(keep_path))) if keep_path else None
    for key, job in tuple(_PENDING.items()):
        if key != keep:
            shutil.rmtree(job[0], ignore_errors=True)
            _PENDING.pop(key, None)


def discard_stage(path):
    key = os.path.normcase(os.path.abspath(str(path or '')))
    job = _PENDING.pop(key, None)
    if job:
        shutil.rmtree(job[0], ignore_errors=True)


def cleanup_pending():
    for root,_ in list(_PENDING.values()):
        shutil.rmtree(root, ignore_errors=True)
    _PENDING.clear()


# Native Blender file pickers cannot browse a ZIP directory. We stage ONLY a
# temporary empty folder skeleton. No archive resources are extracted here.
_FOLDER_PICKER_STAGES = []  # (temporary root, last selected virtual folder)

def stage_directory_picker(logical):
    from .index import normal_path
    logical = normal_path(logical)
    cleanup_folder_pickers()
    root = tempfile.mkdtemp(prefix='wot_vfs_folder_')
    directory = os.path.join(root, *logical.split('/')) if logical else root
    os.makedirs(directory, exist_ok=True)
    _FOLDER_PICKER_STAGES.append(root)
    return directory

def virtual_folder_picker_path(physical):
    from .index import normal_path
    full = os.path.normcase(os.path.abspath(str(physical or '')))
    for root in reversed(_FOLDER_PICKER_STAGES):
        base = os.path.normcase(os.path.abspath(root))
        try:
            if os.path.commonpath((full,base)) != base:
                continue
            sub = os.path.relpath(full,base)
            # Folder-picker stages contain DIRECTORIES ONLY.  Blender may
            # append any filename (including one without a dot) to its
            # filepath; never interpret that filename as another VFS folder.
            # Existing directories, on the other hand, are selected as-is.
            if not os.path.isdir(full):
                sub = os.path.dirname(sub)
            return normal_path(sub.replace(os.sep,'/')) if sub not in ('','.','..') else ''
        except (ValueError,OSError):
            continue
    return None

def cleanup_folder_pickers():
    while _FOLDER_PICKER_STAGES:
        shutil.rmtree(_FOLDER_PICKER_STAGES.pop(),ignore_errors=True)
