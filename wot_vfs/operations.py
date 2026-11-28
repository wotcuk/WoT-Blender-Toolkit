# -*- coding: utf-8 -*-
"""Copy/move/delete/rename operations for a read-only WoT archive overlay.

Only res_mods is writable. Archive entries are streamed; originals are never
extracted en masse or modified. Large operations are rejected before writing.
"""
import os
import shutil
import tempfile
import uuid
import zipfile
from .index import normal_path

MAX_FILES = 2000
MAX_BYTES = 512 * 1024 * 1024
CHUNK = 1024 * 1024


def _check_target(index, logical):
    logical = normal_path(logical)
    path = index.target_in_res_mods(logical)
    root = os.path.realpath(index.resmods_root)
    # Absolute-path containment isn't enough when a loose folder is a symlink.
    current = index.resmods_root
    for part in logical.split('/') if logical else []:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ValueError('Symlink write destinations are not allowed')
    if os.path.commonpath((root, os.path.realpath(os.path.dirname(path)))) != root:
        raise ValueError('Destination escapes res_mods')
    return path


def _entry_file_list(index, logical):
    logical = normal_path(logical)
    k = logical.casefold()
    current = index.lookup(logical)
    if current and not index.is_directory(logical):
        return [current]
    if not index.is_directory(logical):
        raise FileNotFoundError(logical)
    prefix = k + '/' if k else ''
    # SQLite uses indexed logical paths; no zip is opened just to enumerate a directory.
    sources = index.db.execute(
        'SELECT logical FROM files WHERE logical_key LIKE ? ESCAPE "\\"',
        (prefix.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%',)
    )
    logicals = {path.casefold(): path for (path,) in sources if path.casefold().startswith(prefix)}
    logicals.update({key: rec['path'] for key, rec in index.resmod_files.items() if key.startswith(prefix)})
    result = [index.lookup(name) for name in logicals.values()]
    return [row for row in result if row is not None]


def _source_sizes(records):
    size = 0
    opened = {}
    try:
        for rec in records:
            if rec['source'] == 'RES_MODS':
                if os.path.islink(rec['entry']):
                    raise ValueError('Symlink sources are not allowed')
                amount = os.path.getsize(rec['entry'])
            else:
                zip_obj = opened.get(rec['archive'])
                if zip_obj is None:
                    zip_obj = zipfile.ZipFile(rec['archive'], 'r')
                    opened[rec['archive']] = zip_obj
                info = zip_obj.getinfo(rec['entry'])
                amount = info.file_size
            size += amount
            if size > MAX_BYTES:
                raise ValueError('Operation exceeds 512 MiB safety limit')
    finally:
        for z in opened.values():
            z.close()
    return size


def plan(index, logical):
    logical = normal_path(logical)
    records = _entry_file_list(index, logical)
    if len(records) > MAX_FILES:
        raise ValueError('Operation exceeds %d files safety limit' % MAX_FILES)
    return records, _source_sizes(records)


def _transfer_one(rec, target):
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + '.wot-vfs-' + uuid.uuid4().hex[:10]
    try:
        if rec['source'] == 'RES_MODS':
            with open(rec['entry'], 'rb') as src, open(tmp, 'xb') as dst:
                shutil.copyfileobj(src, dst, CHUNK)
        else:
            with zipfile.ZipFile(rec['archive'], 'r') as z:
                with z.open(rec['entry']) as src, open(tmp, 'xb') as dst:
                    shutil.copyfileobj(src, dst, CHUNK)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def copy_logical(index, logical, destination, *, dest_name=None):
    """Copy effective overlay (highest priority file per virtual path) to res_mods.

    Destination is a virtual *directory*. Copying an archive folder to its
    parent copies its effective entries as res_mods overrides (no suffix).
    """
    logical = normal_path(logical)
    destination = normal_path(destination)
    root_name = dest_name or logical.rsplit('/', 1)[-1]
    root_name = normal_path(root_name)
    if '/' in root_name:
        raise ValueError('New name must be a single file or folder name')
    is_dir = index.is_directory(logical)
    records, total = plan(index, logical)
    out_root = '/'.join(filter(None, (destination, root_name)))
    _check_target(index, out_root)
    if is_dir and (out_root.casefold() == logical.casefold() or out_root.casefold().startswith(logical.casefold() + '/')):
        # Allow archive folder -> same path: only write missing/overriding loose
        # entries. If there is a RES_MODS file, avoid copying it onto itself.
        if out_root.casefold() != logical.casefold():
            raise ValueError('Cannot copy folder into its own child')
    if not is_dir and out_root.casefold() == logical.casefold() and index.lookup(logical)['source'] == 'RES_MODS':
        return 0, 0, out_root
    operations = []
    for rec in records:
        if is_dir:
            relative = rec['path'][len(logical):].lstrip('/') if logical else rec['path']
            target = '/'.join((out_root, relative)).strip('/')
        else:
            target = out_root
        dest = _check_target(index, target)
        if rec['source'] == 'RES_MODS' and os.path.normcase(os.path.abspath(rec['entry'])) == os.path.normcase(os.path.abspath(dest)):
            continue
        operations.append((rec, dest))
    # Finish safety validation before making any changes.
    for rec, dest in operations:
        _check_target(index, os.path.relpath(dest, index.resmods_root).replace(os.sep, '/'))
    if is_dir:
        os.makedirs(_check_target(index, out_root), exist_ok=True)
    for rec, dest in operations:
        _transfer_one(rec, dest)
    index.scan_res_mods()
    return len(operations), total, out_root


def delete_loose(index, logical):
    logical = normal_path(logical)
    target = _check_target(index, logical)
    if not logical:
        raise ValueError('Cannot delete res_mods root')
    if not os.path.lexists(target):
        raise FileNotFoundError('Only res_mods entries can be deleted')
    if os.path.islink(target):
        raise ValueError('Cannot delete linked files or directories')
    if os.path.isdir(target):
        shutil.rmtree(target)
    else:
        os.unlink(target)
    index.scan_res_mods()


def move_loose(index, logical, new_folder, new_name=None):
    logical = normal_path(logical)
    new_folder = normal_path(new_folder)
    old = _check_target(index, logical)
    if not logical or not os.path.exists(old):
        raise FileNotFoundError('Cut/move requires a real res_mods entry')
    if os.path.islink(old):
        raise ValueError('Cannot move symlinks')
    name = new_name or logical.rsplit('/', 1)[-1]
    name = normal_path(name)
    if '/' in name:
        raise ValueError('Name must be a single component')
    new_logical = '/'.join(filter(None, (new_folder, name)))
    target = _check_target(index, new_logical)
    if os.path.normcase(old) == os.path.normcase(target):
        return new_logical
    if os.path.commonpath((os.path.abspath(old), os.path.abspath(target))) == os.path.abspath(old):
        raise ValueError('Cannot move a directory inside itself')
    if os.path.lexists(target):
        raise FileExistsError('Destination already exists; refusing to overwrite on move')
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.move(old, target)
    index.scan_res_mods()
    return new_logical


def rename(index, logical, name):
    logical = normal_path(logical)
    name = normal_path(name)
    if not name or '/' in name:
        raise ValueError('Rename expects a single new name')
    # Confirming F2 without changing the name must NEVER unpack an archive
    # directory into res_mods or trigger a large overlay copy.
    if not logical or name.casefold() == logical.rsplit('/', 1)[-1].casefold():
        return logical
    parent = logical.rpartition('/')[0]
    loose = os.path.lexists(_check_target(index, logical))
    # Directory labels prefer PKG/WOTMOD even when parts are overridden in
    # res_mods. Renaming such a merged folder MUST copy the effective union.
    overlay_dir = index.is_directory(logical) and index.directory_source(logical) in ('PKG', 'WOTMOD')
    if loose and not overlay_dir:
        return move_loose(index, logical, parent, name)
    _, _, dest = copy_logical(index, logical, parent, dest_name=name)
    return dest


def copy_external_to_resmods(index, physical_paths, directory):
    """Paste CF_HDROP from Explorer; never use string clipboard as a path."""
    directory = normal_path(directory)
    inputs = [os.path.abspath(p) for p in physical_paths]
    if not inputs:
        raise ValueError('Clipboard has no files')
    records = []
    total = 0
    for src in inputs:
        if os.path.islink(src) or not os.path.exists(src):
            raise ValueError('Missing or symlink clipboard source: %s' % src)
        if os.path.isdir(src):
            for root, subs, names in os.walk(src, followlinks=False):
                if any(os.path.islink(os.path.join(root,x)) for x in subs + names):
                    raise ValueError('Symlink source in directory')
                for n in names:
                    full = os.path.join(root,n)
                    tail = os.path.relpath(full, os.path.dirname(src))
                    records.append((full, os.path.join(directory,tail).replace(os.sep,'/')))
        else:
            records.append((src, '/'.join(filter(None,(directory,os.path.basename(src))))))
    if len(records) > MAX_FILES:
        raise ValueError('Clipboard exceeds file limit')
    for source, target in records:
        total += os.path.getsize(source)
        if total > MAX_BYTES:
            raise ValueError('Clipboard exceeds size limit')
        dst = _check_target(index, target)
        try:
            nested = os.path.commonpath((os.path.realpath(source),os.path.realpath(dst))) == os.path.realpath(source)
        except ValueError:  # Windows clipboard source may be on a different drive.
            nested = False
        if nested and os.path.isdir(source):
            raise ValueError('Cannot paste a folder into itself')
    for source,target in records:
        dst = _check_target(index, target)
        if os.path.normcase(source) == os.path.normcase(dst):
            continue
        _transfer_one({'source':'RES_MODS','entry':source}, dst)
    # Empty external directories should be preserved, too.
    for src in inputs:
        if os.path.isdir(src):
            folder = '/'.join(filter(None,(directory, os.path.basename(src))))
            os.makedirs(_check_target(index,folder),exist_ok=True)
    index.scan_res_mods()
    return len(records), total


def move_external_to_resmods(index, physical_paths, directory):
    """Honor Windows Explorer Cut (Preferred DropEffect MOVE) without overwriting.

    Preflight limits and destinations before moving a single source. A source
    must really be a file/folder and must not contain linked paths.
    """
    directory = normal_path(directory)
    paths = [os.path.abspath(p) for p in physical_paths]
    if not paths:
        raise ValueError('Clipboard has no files')
    total, count, moves = 0, 0, []
    for source in paths:
        if not os.path.exists(source) or os.path.islink(source):
            raise ValueError('Missing or linked source: %s' % source)
        name = os.path.basename(source.rstrip(os.sep))
        destination = _check_target(index, '/'.join(filter(None,(directory,name))))
        if os.path.normcase(source) == os.path.normcase(destination):
            continue
        try:
            child = os.path.commonpath((os.path.realpath(source),os.path.realpath(destination))) == os.path.realpath(source)
        except ValueError:
            child = False
        if child and os.path.isdir(source):
            raise ValueError('Cannot move a folder inside itself')
        if os.path.lexists(destination):
            raise FileExistsError('Cut destination already exists: %s' % destination)
        if os.path.isdir(source):
            for parent, subdirs, files in os.walk(source, followlinks=False):
                if any(os.path.islink(os.path.join(parent,x)) for x in subdirs+files):
                    raise ValueError('Source contains symbolic links')
                count += len(files)
                for filename in files:
                    total += os.path.getsize(os.path.join(parent,filename))
        else:
            count += 1
            total += os.path.getsize(source)
        if count > MAX_FILES or total > MAX_BYTES:
            raise ValueError('Cut operation exceeds safety limits')
        moves.append((source,destination))
    for source,dest in moves:
        os.makedirs(os.path.dirname(dest),exist_ok=True)
        shutil.move(source,dest)
    index.scan_res_mods()
    return len(moves),total
