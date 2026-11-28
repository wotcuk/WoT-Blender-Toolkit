# -*- coding: utf-8 -*-
"""Read-only overlay index for WoT pkg/wotmod resources, persisted outside .blend.

Does not import Blender; suitable for unit tests and Blender timer-driven indexing.
Only explicit make_directory() writes to game resources (res_mods only).
"""
import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

SCHEMA = 4
VFS_LAYER = {'RES_MODS': 0, 'WOTMOD': 1, 'PKG': 2}


def normal_path(value):
    value = str(value or '').replace('\\', '/').strip().strip('/')
    if not value or value == '.':
        return ''
    if '\x00' in value or ':' in value or value.startswith('//'):
        raise ValueError('Invalid WoT resource path')
    parts = value.split('/')
    if any(part in ('.', '..') for part in parts) or any(not part for part in parts):
        raise ValueError('Invalid WoT resource path')
    return '/'.join(parts)


def virtual_entry(name, source):
    path = normal_path(name)
    if source == 'WOTMOD':
        # A .wotmod has a resource root named "res"; omit that mountpoint.
        if path.lower().startswith('res/'):
            path = path[4:]
        elif path.lower() == 'res':
            path = ''
        else:
            return ''
    elif source == 'PKG' and path.lower().startswith('res/'):
        path = path[4:]
    return path


def game_version(game_path):
    xml = os.path.join(game_path, 'version.xml')
    try:
        with open(xml, 'rb') as f:
            raw = f.read(32768).decode('utf-8-sig', 'replace')
        m = re.search(r'<version>\s*(?:v\.)?\s*([0-9]+(?:\.[0-9]+)+)', raw, re.I)
        if m:
            return m.group(1)
    except OSError:
        pass
    root = os.path.join(game_path, 'res_mods')
    try:
        names = [x for x in os.listdir(root) if re.match(r'^\d+(?:\.\d+)+$', x) and os.path.isdir(os.path.join(root, x))]
        if names:
            return max(names, key=lambda name: tuple(map(int, name.split('.'))))
    except OSError:
        pass
    return ''


def default_cache_dir():
    try:
        import bpy
        return bpy.utils.user_resource('CONFIG', path='wot_bigworld_vfs', create=True)
    except ImportError:
        return os.path.join(os.path.expanduser('~'), '.config', 'wot_bigworld_vfs')


class VirtualWoTIndex:
    def __init__(self, game_path, cache_dir=None):
        self.game_path = os.path.normpath(os.path.abspath(os.path.expanduser(str(game_path))))
        if not os.path.isdir(os.path.join(self.game_path, 'res', 'packages')):
            raise ValueError('Not a World of Tanks directory: %s' % self.game_path)
        self.version = game_version(self.game_path)
        cache_dir = cache_dir or default_cache_dir()
        os.makedirs(cache_dir, exist_ok=True)
        ident = hashlib.sha256(os.path.normcase(self.game_path).encode('utf-8')).hexdigest()[:20]
        self.cache_file = os.path.join(cache_dir, 'wot_assets_%s.sqlite3' % ident)
        self.db = sqlite3.connect(self.cache_file, timeout=20)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=20000')
        self.db.execute('PRAGMA synchronous=NORMAL')
        self._create_schema()
        self.resmod_files = {}
        self.resmod_dirs = {'': ''}
        self.change_counter = 0
        self.staging_root = None
        self._prepare_versions()

    def _create_schema(self):
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS archives (archive TEXT PRIMARY KEY, source TEXT NOT NULL, size INTEGER, mtime INTEGER);
        CREATE TABLE IF NOT EXISTS files (
          archive TEXT NOT NULL, source TEXT NOT NULL, logical TEXT NOT NULL,
          logical_key TEXT NOT NULL, parent_key TEXT NOT NULL,
          name TEXT NOT NULL, extension TEXT NOT NULL, physical_entry TEXT NOT NULL,
          size INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (archive, logical_key));
        CREATE INDEX IF NOT EXISTS ix_files_parent ON files(parent_key,source);
        CREATE INDEX IF NOT EXISTS ix_files_path ON files(logical_key,source);
        CREATE TABLE IF NOT EXISTS dirs (
          archive TEXT NOT NULL, source TEXT NOT NULL,
          logical TEXT NOT NULL, logical_key TEXT NOT NULL,
          parent_key TEXT NOT NULL, name TEXT NOT NULL,
          PRIMARY KEY (archive, logical_key));
        CREATE INDEX IF NOT EXISTS ix_dirs_parent ON dirs(parent_key,source);
        ''')
        # A prior VFS cache uses 8 columns. Upgrade its table before writes;
        # schema v4 then rebuilds archive metadata once to fill file sizes.
        columns = {r[1] for r in self.db.execute('PRAGMA table_info(files)')}
        if 'size' not in columns:
            self.db.execute('ALTER TABLE files ADD COLUMN size INTEGER NOT NULL DEFAULT 0')
        ver = self.db.execute('SELECT value FROM settings WHERE key="schema"').fetchone()
        if ver is None:
            self.db.execute('INSERT INTO settings VALUES ("schema", ?)', (str(SCHEMA),))
        elif ver[0] != str(SCHEMA):
            # Rebuild archive metadata for new fields, but retain per-user UI
            # preferences and the last visited folder across schema updates.
            ui_settings = list(self.db.execute(
                "SELECT key,value FROM settings WHERE key LIKE 'ui_%' "
                "OR key IN ('last_visited_folder','last_visited_folder_set')"))
            self.db.executescript('DELETE FROM files; DELETE FROM dirs; DELETE FROM archives; DELETE FROM settings;')
            self.db.execute('INSERT INTO settings VALUES ("schema", ?)', (str(SCHEMA),))
            self.db.executemany('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',ui_settings)
        self.db.commit()

    def setting(self, key, default=''):
        r = self.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return r[0] if r else default

    def _set_setting(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)', (key, str(value)))

    def _clear_archive(self, path):
        self.db.execute('DELETE FROM files WHERE archive=?', (path,))
        self.db.execute('DELETE FROM dirs WHERE archive=?', (path,))
        self.db.execute('DELETE FROM archives WHERE archive=?', (path,))

    def _clear_source(self, source):
        self.db.execute('DELETE FROM files WHERE source=?', (source,))
        self.db.execute('DELETE FROM dirs WHERE source=?', (source,))
        self.db.execute('DELETE FROM archives WHERE source=?', (source,))

    def _prepare_versions(self):
        # Game version is a mandatory invalidation key for official archives.
        if self.setting('game_version') != self.version:
            self._clear_source('PKG')
            self._clear_source('WOTMOD')
            self._set_setting('wotmods_indexed', '0')
            self._set_setting('game_version', self.version)
            self.db.commit()

    def _archive_paths(self, source):
        folder = (os.path.join(self.game_path, 'res', 'packages') if source == 'PKG'
                  else os.path.join(self.game_path, 'mods', self.version))
        suffix = '.pkg' if source == 'PKG' else '.wotmod'
        out = []
        if source == 'PKG':
            try:
                out = [os.path.join(folder, e.name) for e in os.scandir(folder) if e.is_file() and e.name.lower().endswith(suffix)]
            except OSError:
                pass
        else:
            for current, dirs, names in os.walk(folder):
                dirs.sort()
                for name in names:
                    if name.lower().endswith(suffix):
                        out.append(os.path.join(current, name))
        return sorted(out, key=lambda x: x.casefold())

    def pending_archives(self, source='PKG', force=False):
        if source not in ('PKG','WOTMOD'):
            raise ValueError(source)
        found = self._archive_paths(source)
        if source == 'WOTMOD' and force:
            self._clear_source('WOTMOD')
            self._set_setting('wotmods_indexed', '0')
            self.db.commit()
        rows = {r[0]: (r[1],r[2]) for r in self.db.execute('SELECT archive,size,mtime FROM archives WHERE source=?', (source,))}
        stale = set(rows) - set(found)
        if stale:
            # Old version mods must not shadow the active version even when
            # the wotmod index is deliberately refreshed only by the user.
            for path in stale:
                self._clear_archive(path)
            self.db.commit()
        if source == 'WOTMOD' and self.setting('wotmods_indexed') == '1' and not force:
            return []
        pending = []
        for path in found:
            st = os.stat(path)
            if force or path not in rows or rows[path] != (st.st_size, st.st_mtime_ns):
                pending.append((source, path, st.st_size, st.st_mtime_ns))
        return pending

    def index_archive(self, source, archive, size=None, mtime=None):
        if source not in ('PKG','WOTMOD'):
            raise ValueError(source)
        st = os.stat(archive)
        if size is None: size = st.st_size
        if mtime is None: mtime = st.st_mtime_ns
        files = []
        directories = set()
        with zipfile.ZipFile(archive, 'r') as z:
            for info in z.infolist():
                try:
                    logical = virtual_entry(info.filename, source)
                except ValueError:
                    continue
                if not logical:
                    continue
                parts = logical.split('/')
                for i in range(1, len(parts)):
                    directories.add('/'.join(parts[:i]))
                if info.is_dir():
                    directories.add(logical)
                    continue
                files.append((archive, source, logical, logical.casefold(), '/'.join(parts[:-1]).casefold(), parts[-1], os.path.splitext(parts[-1])[1].casefold(), info.filename, info.file_size))
        dir_rows = []
        for logical in directories:
            parts=logical.split('/')
            dir_rows.append((archive, source, logical, logical.casefold(), '/'.join(parts[:-1]).casefold(),parts[-1]))
        with self.db:
            self._clear_archive(archive)
            self.db.executemany('INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?)', files)
            self.db.executemany('INSERT OR REPLACE INTO dirs VALUES (?,?,?,?,?,?)', dir_rows)
            self.db.execute('INSERT OR REPLACE INTO archives VALUES (?,?,?,?)',(archive,source,size,mtime))
        self.change_counter += 1
        return len(files)

    def index_many(self, items):
        for entry in items:
            try:
                count = self.index_archive(*entry)
                yield entry[1], count, None
            except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                yield entry[1], 0, str(exc)

    def finish_mod_index(self):
        with self.db:
            self._set_setting('wotmods_indexed', '1')

    def scan_res_mods(self):
        """Re-read writable loose file tree once per browser opening."""
        root = self.resmods_root
        files, dirs = {}, {'': ''}
        if os.path.isdir(root):
            for folder, subdirs, names in os.walk(root):
                rel = os.path.relpath(folder, root)
                rel = '' if rel == '.' else rel.replace(os.sep, '/')
                dirs[rel.casefold()] = rel
                for name in subdirs:
                    sub = (rel + '/' + name).strip('/')
                    dirs[sub.casefold()] = sub
                for name in names:
                    logical = (rel + '/' + name).strip('/')
                    physical = os.path.join(folder,name)
                    try: size = os.stat(physical).st_size
                    except OSError: size = 0
                    files[logical.casefold()] = {'path': logical, 'name': name, 'source': 'RES_MODS', 'archive': '', 'entry': physical, 'size': size}
        self.resmod_files = files
        self.resmod_dirs = dirs
        self.change_counter += 1

    @property
    def resmods_root(self):
        if not self.version:
            raise ValueError('Game version unresolved: cannot safely target res_mods')
        return os.path.join(self.game_path, 'res_mods', self.version)

    def list_dir(self, folder='', extensions=None, show_all=False):
        folder = normal_path(folder)
        folder_key = folder.casefold()
        extensions = tuple(x.casefold() for x in (extensions or ()))
        directories = {}
        # Directory LABEL priority differs from effective FILE override priority:
        # PKG directory names take precedence, then WOTMOD, then loose res_mods.
        rows = self.db.execute(
            'SELECT logical,name,source FROM dirs WHERE parent_key=? '
            'ORDER BY CASE source WHEN "PKG" THEN 0 WHEN "WOTMOD" THEN 1 ELSE 2 END,archive',
            (folder_key,))
        for path, name, source in rows:
            directories.setdefault(path.casefold(), {'path':path,'name':name,'is_dir':True,'source':source})
        prefix = (folder_key + '/') if folder_key else ''
        for key,directory in self.resmod_dirs.items():
            if key and key.startswith(prefix) and '/' not in key[len(prefix):]:
                directories.setdefault(key, {'path':directory,'name':directory.rsplit('/',1)[-1],'is_dir':True,'source':'RES_MODS'})
        files = {}
        query = self.db.execute('SELECT logical,name,source,archive,physical_entry,size FROM files WHERE parent_key=? ORDER BY CASE source WHEN "WOTMOD" THEN 0 ELSE 1 END,archive', (folder_key,))
        for path,name,source,archive,entry,size in query:
            k = path.casefold()
            if k not in files:
                files[k] = {'path':path,'name':name,'is_dir':False,'source':source,'archive':archive,'entry':entry,'size':size}
        for k,v in self.resmod_files.items():
            if k.startswith(prefix) and '/' not in k[len(prefix):]:
                files[k] = dict(v, is_dir=False)
        if extensions and not show_all:
            files = {k:v for k,v in files.items() if v['name'].casefold().endswith(extensions)}
        return sorted(directories.values(),key=lambda x:x['name'].casefold()) + sorted(files.values(),key=lambda x:x['name'].casefold())

    def search_names(self, needle, extensions=None, show_all=False, limit=1000):
        """Find all overlay layers with bounded SQL queries, including loose mods.

        Unlike the old all-row walk, PKG hits can no longer fill the cap before
        a matching WOTMOD or RES_MODS resource is considered. Archive bytes are
        never loaded for searching.
        """
        needle = str(needle or '').strip().casefold()
        if not needle:
            return [], False
        limit = max(1, min(int(limit), 2000))
        allowed = tuple(ext.casefold() for ext in (extensions or ()))
        pattern = needle
        cap = max(3000, limit * 4)
        dirs, files = {}, {}
        def matches(name):
            return needle in name.casefold()
        # First loose entries, then archive labels: PKG directory labels win.
        for key, path in self.resmod_dirs.items():
            if key and matches(path.rsplit('/',1)[-1]):
                dirs[key] = {'path':path,'name':path.rsplit('/',1)[-1],
                             'is_dir':True,'source':'RES_MODS'}
        for source in ('WOTMOD','PKG'):
            for path,name in self.db.execute(
                    'SELECT logical,name FROM dirs WHERE source=? AND instr(lower(name), ?) > 0 '
                    "LIMIT ?", (source, pattern, cap)):
                if matches(name):
                    dirs[path.casefold()] = {'path':path,'name':name,'is_dir':True,'source':source}
        # Files: higher-priority layers win for identical *virtual paths*.
        for source in ('PKG','WOTMOD'):
            for path,name,archive,member,size in self.db.execute(
                    'SELECT logical,name,archive,physical_entry,size FROM files '
                    'WHERE source=? AND instr(lower(name), ?) > 0 LIMIT ?',
                    (source,pattern,cap)):
                if not matches(name):continue
                if allowed and not show_all and not name.casefold().endswith(allowed):continue
                files[path.casefold()] = {
                    'path':path,'name':name,'is_dir':False,'source':source,
                    'archive':archive,'entry':member,'size':size}
        for key,rec in self.resmod_files.items():
            if matches(rec['name']) and (not allowed or show_all or
                                            rec['name'].casefold().endswith(allowed)):
                files[key] = dict(rec,is_dir=False)
        all_rows = list(dirs.values()) + list(files.values())
        if len(all_rows) > limit:
            # Keep loose files and .wotmod overrides visible even if tens of
            # thousands of package names match a short query. Otherwise PKG
            # names would hide all mod results under the 1200-item UI cap.
            def importance(row):
                return {'RES_MODS':0,'WOTMOD':1,'PKG':2}.get(row['source'],3)
            all_rows.sort(key=lambda e:(importance(e), not e['is_dir'],
                                        e['name'].casefold(),e['path'].casefold()))
            all_rows = all_rows[:limit]
            truncated = True
        else:
            truncated = False
        all_rows.sort(key=lambda e:(not e['is_dir'],e['name'].casefold(),e['path'].casefold()))
        return all_rows, truncated

    def wotmod_archives(self):
        """Indexed active-version mods only, no archive reopening."""
        return [r[0] for r in self.db.execute(
            "SELECT archive FROM archives WHERE source='WOTMOD' ORDER BY archive COLLATE NOCASE")]

    def list_dir_view(self, folder='', extensions=None, show_all=False,
                      view='GLOBAL', archive=''):
        """List one layer without touching files in packages or mod archives.

        GLOBAL preserves the existing priority and folder-label rules.
        RES_MODS is the physical loose mod tree only. WOTMOD is ONE archive.
        """
        if view == 'GLOBAL':
            return self.list_dir(folder, extensions, show_all)
        folder = normal_path(folder)
        key = folder.casefold()
        allowed = tuple(x.casefold() for x in (extensions or ()))
        prefix = (key + '/') if key else ''
        if view == 'RES_MODS':
            dirs = [{'path':p, 'name':p.rsplit('/',1)[-1], 'is_dir':True,
                     'source':'RES_MODS'} for k,p in self.resmod_dirs.items()
                    if k and k.startswith(prefix) and '/' not in k[len(prefix):]]
            files = [dict(r, is_dir=False) for k,r in self.resmod_files.items()
                     if k.startswith(prefix) and '/' not in k[len(prefix):]
                     and (show_all or not allowed or r['name'].casefold().endswith(allowed))]
        elif view == 'WOTMOD':
            if not archive or archive not in self.wotmod_archives():
                return []
            dirs = [{'path':p, 'name':name, 'is_dir':True, 'source':'WOTMOD'}
                    for p,name in self.db.execute(
                        'SELECT logical,name FROM dirs WHERE archive=? AND parent_key=?', (archive,key))]
            files = [{'path':p, 'name':name, 'is_dir':False, 'source':'WOTMOD',
                      'archive':archive, 'entry':member, 'size':size}
                     for p,name,member,size in self.db.execute(
                         'SELECT logical,name,physical_entry,size FROM files WHERE archive=? AND parent_key=?',
                         (archive,key))
                     if show_all or not allowed or name.casefold().endswith(allowed)]
        else:
            raise ValueError('Invalid VFS view: '+str(view))
        return (sorted(dirs,key=lambda e:e['name'].casefold())+
                sorted(files,key=lambda e:e['name'].casefold()))

    def search_names_view(self, needle, extensions=None, show_all=False,
                          limit=1200, view='GLOBAL', archive=''):
        if view == 'GLOBAL':
            return self.search_names(needle,extensions,show_all,limit)
        needle = str(needle or '').strip().casefold()
        if not needle:
            return [], False
        limit = max(1,min(int(limit),2000))
        allowed = tuple(ext.casefold() for ext in (extensions or ()))
        if view == 'RES_MODS':
            dirs = [{'path':p, 'name':p.rsplit('/',1)[-1], 'is_dir':True,
                     'source':'RES_MODS'} for k,p in self.resmod_dirs.items()
                    if k and needle in p.rsplit('/',1)[-1].casefold()]
            files = [dict(rec, is_dir=False) for rec in self.resmod_files.values()
                     if needle in rec['name'].casefold() and
                     (show_all or not allowed or rec['name'].casefold().endswith(allowed))]
        elif view == 'WOTMOD':
            if not archive or archive not in self.wotmod_archives():
                return [], False
            # Query indexed names only; file content is not decompressed.
            candidates = list(self.db.execute(
                'SELECT logical,name,1,NULL,NULL FROM dirs WHERE archive=? '
                'AND instr(lower(name), ?) > 0 LIMIT ?', (archive,needle,limit*4)))
            candidates += list(self.db.execute(
                'SELECT logical,name,0,physical_entry,size FROM files WHERE archive=? '
                'AND instr(lower(name), ?) > 0 LIMIT ?', (archive,needle,limit*4)))
            dirs = [{'path':p,'name':name,'is_dir':True,'source':'WOTMOD'}
                    for p,name,is_dir,member,size in candidates if is_dir and needle in name.casefold()]
            files = [{'path':p,'name':name,'is_dir':False,'source':'WOTMOD',
                      'archive':archive,'entry':member,'size':size}
                     for p,name,is_dir,member,size in candidates if not is_dir and
                     needle in name.casefold() and
                     (show_all or not allowed or name.casefold().endswith(allowed))]
        else:
            raise ValueError('Invalid VFS view: '+str(view))
        rows = sorted(dirs, key=lambda e:(e['name'].casefold(),e['path'].casefold())) + sorted(
            files, key=lambda e:(e['name'].casefold(),e['path'].casefold()))
        return rows[:limit], len(rows)>limit

    def lookup_from_archive(self, logical, archive):
        """Explicit browsing of a .wotmod must display the chosen mod's bytes."""
        if archive not in self.wotmod_archives():
            return None
        key = normal_path(logical).casefold()
        row = self.db.execute(
            'SELECT logical,name,physical_entry,size FROM files WHERE archive=? AND logical_key=?',
            (archive,key)).fetchone()
        if row:
            return {'path':row[0],'name':row[1],'is_dir':False,'source':'WOTMOD',
                    'archive':archive,'entry':row[2],'size':row[3]}
        return None

    def read_record_bytes(self, record, max_bytes=24*1024*1024):
        """Read an indexed record, optionally from a selected .wotmod layer."""
        if int(record.get('size') or 0)>max_bytes:
            raise ValueError('File exceeds in-memory editor limit')
        if record['source']=='RES_MODS':
            with open(record['entry'],'rb') as stream:
                data=stream.read(max_bytes+1)
        else:
            with zipfile.ZipFile(record['archive'],'r') as z:
                info=z.getinfo(record['entry'])
                if info.file_size>max_bytes:
                    raise ValueError('Archive member exceeds in-memory editor limit')
                with z.open(info) as stream:
                    data=stream.read(max_bytes+1)
        if len(data)>max_bytes:
            raise ValueError('File exceeds in-memory editor limit')
        return data

    def is_directory_view(self, logical, view='GLOBAL', archive=''):
        if view=='GLOBAL':return self.is_directory(logical)
        key=normal_path(logical).casefold()
        if not key:return True
        if view=='RES_MODS':return key in self.resmod_dirs
        if view=='WOTMOD':
            return bool(archive in self.wotmod_archives() and self.db.execute(
                'SELECT 1 FROM dirs WHERE archive=? AND logical_key=? LIMIT 1',
                (archive,key)).fetchone())
        return False

    def lookup(self, logical):
        logical = normal_path(logical)
        key = logical.casefold()
        if key in self.resmod_files:
            return self.resmod_files[key]
        r = self.db.execute('SELECT logical,name,source,archive,physical_entry,size FROM files WHERE logical_key=? ORDER BY CASE source WHEN "WOTMOD" THEN 0 ELSE 1 END,archive LIMIT 1', (key,)).fetchone()
        if r:
            return {'path':r[0],'name':r[1],'is_dir':False,'source':r[2],'archive':r[3],'entry':r[4],'size':r[5]}
        return None

    def is_directory(self, logical):
        logical = normal_path(logical)
        key = logical.casefold()
        if not key:
            return True
        if key in self.resmod_dirs:
            return True
        return self.db.execute('SELECT 1 FROM dirs WHERE logical_key=? LIMIT 1',(key,)).fetchone() is not None

    def directory_source(self, logical):
        logical = normal_path(logical)
        if not logical:
            return 'PKG'
        row = self.db.execute(
            'SELECT source FROM dirs WHERE logical_key=? ORDER BY '
            'CASE source WHEN "PKG" THEN 0 WHEN "WOTMOD" THEN 1 ELSE 2 END LIMIT 1',
            (logical.casefold(),)).fetchone()
        if row:
            return row[0]
        return 'RES_MODS' if logical.casefold() in self.resmod_dirs else None


    def read_bytes(self, logical, max_bytes=24 * 1024 * 1024):
        """Read one effective WoT resource in memory without extracting an archive."""
        record = self.lookup(logical)
        if record is None:
            raise FileNotFoundError(logical)
        if int(record.get('size') or 0) > max_bytes:
            raise ValueError('File exceeds in-memory editor limit')
        if record['source'] == 'RES_MODS':
            with open(record['entry'], 'rb') as stream:
                data = stream.read(max_bytes + 1)
        else:
            with zipfile.ZipFile(record['archive'], 'r') as archive:
                info = archive.getinfo(record['entry'])
                if info.file_size > max_bytes:
                    raise ValueError('Archive member exceeds in-memory editor limit')
                with archive.open(info) as stream:
                    data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError('File exceeds in-memory editor limit')
        return data

    def materialize(self, logical, cache_dir=None):
        found = self.lookup(logical)
        if found is None:
            raise FileNotFoundError(logical)
        if found['source'] == 'RES_MODS':
            return found['entry']
        logical = normal_path(found['path'])
        session_root = cache_dir or self.staging_root
        if session_root:
            # ONE unique folder per import, with the original virtual layout:
            # related .visual/.primitives/.dds can resolve relative to .model.
            target = os.path.join(session_root, *logical.split('/'))
        else:
            # Legacy loose-file finder calls outside a VFS import can use the
            # persistent fallback, separated by archive to avoid collisions.
            root = os.path.join(default_cache_dir(), 'extracted')
            archive_sig = hashlib.sha256(os.path.normcase(found['archive']).encode()).hexdigest()[:20]
            target = os.path.join(root, archive_sig, *logical.split('/'))
        # A stable extracted file is fine if the containing archive has not changed.
        archive_stat = os.stat(found['archive'])
        if os.path.isfile(target) and os.path.getmtime(target) >= archive_stat.st_mtime:
            return target
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zipfile.ZipFile(found['archive'], 'r') as z:
            if z.getinfo(found['entry']).file_size > 512 * 1024 * 1024:
                raise ValueError('Individual extracted file exceeds 512 MiB safety limit')
            with z.open(found['entry']) as src, open(target+'.part','wb') as dst:
                shutil.copyfileobj(src,dst)
        os.replace(target+'.part', target)
        os.utime(target, None)
        return target

    def target_in_res_mods(self, logical):
        logical=normal_path(logical)
        if not logical:
            return self.resmods_root
        base=os.path.abspath(self.resmods_root)
        target=os.path.abspath(os.path.join(base,*logical.split('/')))
        if os.path.commonpath((base,target)) != base:
            raise ValueError('Path outside res_mods')
        return target

    def make_directory(self, logical):
        # Intentional write is allowed only to res_mods, never package or mod.
        target = self.target_in_res_mods(logical)
        os.makedirs(target, exist_ok=True)
        self.scan_res_mods()
        return target

    def close(self):
        self.db.close()
