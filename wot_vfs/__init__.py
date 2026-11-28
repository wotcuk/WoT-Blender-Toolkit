# -*- coding: utf-8 -*-
"""WoT archive overlay browser with persistent index and res_mods-only writes."""
import os
import shutil
import tempfile
import time
import sys
import bpy
from bpy.props import StringProperty, EnumProperty, IntProperty, CollectionProperty, PointerProperty, BoolProperty, FloatProperty
from .index import VirtualWoTIndex, normal_path, game_version, default_cache_dir
from . import operations, clipboard, import_session, editor, image_editor, path_picker, pyc_editor
from .picker_specs import native_picker_spec

_CATALOG = None
_SCAN_QUEUE = []
_SCAN_ERRORS = []
_SCAN_DONE = 0
_SCAN_TOTAL = 0
_SCAN_TIMER_ACTIVE = False
_DIALOG_ACTIVE = False
_CLOSE_REQUESTED = False
_OPEN_SESSION_ID = 0
_EDIT_DIALOG_ACTIVE = False
_ADDON_KEYMAPS = []
_CLIPBOARD = None    # (logical, mode, clipboard_seq, stage_root, source_paths)
_LAST_CLICK = ('', 0.0)
_SEARCH_TRUNCATED = False
# Local results are owned by the current folder. Only the visible rows are
# filtered while typing: no SQLite access / CollectionProperty recreation.
_ROWS_REVISION = 0
_LOCAL_NAME_CACHE = ()
_SORT_ORDER_CACHE = {}
_REDRAW_TIMER_PENDING = False
_POPUP_REGION = None
_ACTIVE_ROUTER = None
_MENU_REGION = None
_MENU_OPEN = False
_MENU_GENERATION = 0
_NATIVE_OWNER = None
_PENDING_NATIVE = None
_LIST_ROWS = 15
_REAL_ROW_COUNT = 0
_ROWS_SIGNATURE = None
_INDEX_REFRESH_PENDING = False
_REDRAW_SESSION = -1
_SELECTION_FILENAME = ''

_GLOBAL_RESULTS_CACHE = {}  # live RAM only, invalidated by source scans
_SORT_KEYS = {'NAME': 'Name', 'EXT': 'Type', 'SIZE': 'Size', 'SOURCE': 'Location'}
_SOURCE_ORDER = {'PKG': 0, 'WOTMOD': 1, 'RES_MODS': 2}
_WIDTH_DIRTY = set()
_WIDTH_TIMER_RUNNING = False
_WIDTH_RESTORING = False
_WIDTH_LAST_CHANGE = 0.0
# Old clickable '│' operators were invoked after click release (so they
# interpreted subsequent mouse motion as a drag). A native RNA slider is a
# true mouse-press-and-drag widget, and never leaves an orphan modal operator.
_COLUMN_GRIP_FRACTIONS = {'NAME': .84, 'EXT': .76, 'SIZE': .64, 'SOURCE': .78, 'PATH': .78}
_WIDTH_DEFAULTS = {'NAME': .48, 'EXT': .20, 'SIZE': .14, 'SOURCE': .18, 'PATH': .30}
_WOTMOD_CHOICES = []


FILTER_TYPES = {
    'ANY': (),
    'TEXTURE': ('.dds', '.png', '.tga', '.jpg', '.jpeg', '.bmp'),
    'MODEL': ('.model', '.temp_model', '.visual', '.visual_processed', '.primitives', '.primitives_processed'),
    'HAVOK': ('.havok',),
    'DYNAMIC_MODEL': ('.model', '.temp_model'),
    'SEGMENT_MODEL': ('.model',),
    'MODEL_EXPORT': ('.temp_model',),
    'VFX_ONLY': ('.vfx', '.vfxbin'),
    'EFF_ONLY': ('.eff', '.effbin'),
    'BNK': ('.bnk',),
    'AUDIO': ('.wem', '.wav', '.ogg', '.mp3', '.flac', '.m4a', '.aiff', '.opus', '.aac', '.wma'),
    'SHADER': ('.fx', '.fxo', '.fxbin'),
    'PREFAB': ('.prefab',), 'SEQ': ('.seq',),
    'VFX': ('.vfx', '.vfxbin', '.eff', '.effbin'),
    'ANIM': ('.animation', '.anim', '.anim_processed'),
    'SOUND': ('.bnk', '.wem', '.wav', '.ogg', '.mp3', '.flac', '.m4a', '.aiff', '.opus', '.aac', '.wma'), 'CTREE': ('.ctree',),
}


def _game_path(context):
    addon = context.preferences.addons.get(__package__.split('.')[0])
    return str(getattr(getattr(addon, 'preferences', None), 'wot_game_path', '') or '')


def _index(context):
    global _CATALOG
    path = _game_path(context)
    if not path:
        raise ValueError('Set WoT Game Path in add-on preferences')
    if _CATALOG is None or os.path.normcase(_CATALOG.game_path) != os.path.normcase(os.path.abspath(path)):
        if _CATALOG:
            _SCAN_QUEUE.clear()
            _CATALOG.close()
        _CATALOG = VirtualWoTIndex(path)
    return _CATALOG


def _index_tick():
    global _SCAN_TIMER_ACTIVE, _SCAN_DONE, _INDEX_REFRESH_PENDING
    if not _DIALOG_ACTIVE and _SCAN_QUEUE:
        # Resume from completed SQLite archive records next time WFS opens.
        # No archive scanning / UI polling should continue over normal work.
        _SCAN_QUEUE.clear()
        _SCAN_TIMER_ACTIVE = False
        return None
    if not _SCAN_QUEUE:
        _SCAN_TIMER_ACTIVE = False
        try:
            if _CATALOG and _CATALOG.setting('wotmods_indexed') != '1':
                _CATALOG.finish_mod_index()
        except Exception:
            pass
        return None
    source,path,size,mtime = _SCAN_QUEUE.pop(0)
    try:
        _CATALOG.index_archive(source,path,size,mtime)
        _GLOBAL_RESULTS_CACHE.clear()
    except Exception as exc:
        _SCAN_ERRORS.append((path,str(exc)))
    _SCAN_DONE += 1
    if _SCAN_DONE % 4 == 0 or not _SCAN_QUEUE:
        try:
            if _DIALOG_ACTIVE:
                if _ACTIVE_ROUTER is not None:
                    _INDEX_REFRESH_PENDING = True
                else:
                    _entries_refresh(bpy.context)
        except Exception:
            pass
    return 0.03


def start_indexing(context, force_mods=False):
    global _SCAN_TOTAL,_SCAN_DONE,_SCAN_TIMER_ACTIVE,_CATALOG
    index = _index(context)
    if index.version != game_version(index.game_path):
        _SCAN_QUEUE.clear()
        index.close()
        _CATALOG = VirtualWoTIndex(index.game_path)
        index = _CATALOG
    index.scan_res_mods()
    _GLOBAL_RESULTS_CACHE.clear()
    if not _SCAN_TIMER_ACTIVE:
        _SCAN_QUEUE.extend(index.pending_archives('PKG'))
        _SCAN_QUEUE.extend(index.pending_archives('WOTMOD',force=force_mods))
        _SCAN_TOTAL = len(_SCAN_QUEUE)
        _SCAN_DONE = 0
        if _SCAN_QUEUE:
            _SCAN_TIMER_ACTIVE = True
            bpy.app.timers.register(_index_tick,first_interval=0.01)
        elif index.setting('wotmods_indexed') != '1':
            index.finish_mod_index()
    return index


def _wotmod_items(self, context):
    # Keep allocated EnumProperty strings alive: Blender retains C pointers.
    global _WOTMOD_CHOICES
    try:
        archives = _index(context).wotmod_archives()
    except Exception:
        archives = []
    labels = {}
    for path in archives:
        labels[os.path.basename(path).casefold()] = labels.get(os.path.basename(path).casefold(), 0) + 1
    choices = [('__CHOOSE__','Select a .wotmod...','Select the mod archive to browse')]
    for path in archives:
        name = os.path.basename(path)
        label = name if labels[name.casefold()] == 1 else os.path.relpath(path, _index(context).game_path)
        choices.append((path, label, path))
    _WOTMOD_CHOICES = choices
    return _WOTMOD_CHOICES


def _view_changed(self,context):
    if not _DIALOG_ACTIVE:return
    _remember_ui(context,'view_scope',self.view_scope)
    if self.view_scope == 'WOTMOD':
        try:
            if self.wotmod_archive not in _index(context).wotmod_archives():
                self.wotmod_archive = '__CHOOSE__'
        except Exception:
            self.wotmod_archive = '__CHOOSE__'
    # Folder selection from another view may point to an absent folder.
    if not _index(context).is_directory_view(self.folder,self.view_scope,self.wotmod_archive):
        _visit(context,'')
    else:
        _visit(context,self.folder)


def _wotmod_changed(self,context):
    if not _DIALOG_ACTIVE:return
    _remember_ui(context,'wotmod_archive',self.wotmod_archive)
    if self.view_scope=='WOTMOD':
        _visit(context,self.folder if _index(context).is_directory_view(
            self.folder,'WOTMOD',self.wotmod_archive) else '')


def _state(context):
    return context.window_manager.wot_vfs_browser


def _store_current_folder(context, folder):
    """Per-game persistent last VISITED directory, never last file's directory."""
    try:
        idx = _index(context)
        logical = normal_path(folder)
        # Browsing is read-only: write only the SQLite UI preference.
        with idx.db:
            idx._set_setting('last_visited_folder', logical)
            idx._set_setting('last_visited_folder_set', '1')
    except Exception as exc:
        print('[WoT VFS] Could not remember browser folder:', exc)


def _visit(context, folder):
    state = _state(context)
    state.folder = normal_path(folder)
    state.filename = ''
    _clear_selection(state)
    # Changing directories finishes BOTH local filtering and global search.
    # The same _visit() function handles opening a folder and going up.
    state.search_mode=False
    state.search_query=''
    if state.search_text:
        state.search_text=''
    _store_current_folder(context, state.folder)
    if state.target == 'EXPLORER':
        _remember_ui(context, 'explorer_last_search_mode', '0')
    _entries_refresh(context)


def _active_native_hwnd():
    """Return a process-owned, active Windows HWND (never another app)."""
    if sys.platform != 'win32':
        return None
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.WinDLL('user32', use_last_error=True)
        u.GetActiveWindow.restype = wintypes.HWND
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        hwnd = u.GetActiveWindow()
        pid = wintypes.DWORD()
        if not hwnd or hwnd != u.GetForegroundWindow():
            return None
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return hwnd if pid.value == os.getpid() else None
    except (OSError, AttributeError, ValueError):
        return None


def _post_popup_escape(hwnd):
    if not hwnd or hwnd != _active_native_hwnd():
        return False
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.WinDLL('user32', use_last_error=True)
        u.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        u.PostMessageW.restype = wintypes.BOOL
        # Target only the verified owner HWND. No global key injection.
        if not u.PostMessageW(hwnd, 0x0100, 0x1b, 0x00010001):
            return False
        u.PostMessageW(hwnd, 0x0101, 0x1b, 0xC0010001)
        return True
    except (OSError, AttributeError, ValueError):
        return False


def _request_close(context=None):
    """Dismiss the real native dialog after applying the selection once.

    A Python operator cannot close invoke_props_dialog via its RNA API.
    Blender's supported event_simulate is gated by a startup flag; on Windows
    send ESC only to the verified foreground owner. On failure keep WFS usable.
    """
    global _CLOSE_REQUESTED
    router = _ACTIVE_ROUTER
    if not _DIALOG_ACTIVE:
        return True
    if router is None or not router._owner_valid():
        return False
    if router._session != _OPEN_SESSION_ID or _EDIT_DIALOG_ACTIVE or _MENU_OPEN:
        return False
    window = router._window
    if context is not None:
        try:
            if context.window.as_pointer() != window.as_pointer():
                return False
        except (ReferenceError, AttributeError, RuntimeError):
            return False
    if not _popup_bounds(_POPUP_REGION) and not router._last_bounds:
        return False
    sent = False
    if '--enable-event-simulate' in sys.argv and hasattr(window, 'event_simulate'):
        try:
            window.event_simulate(type='ESC', value='PRESS')
            sent = True
        except (RuntimeError, AttributeError, TypeError):
            pass
    if not sent:
        sent = _post_popup_escape(router._hwnd)
    if not sent:
        return False
    _CLOSE_REQUESTED = True
    router._close_deadline = time.monotonic() + .65
    _save_widths_now()
    return True


def _remember_ui(context, key, value):
    try:
        db = _index(context)
        with db.db:
            db._set_setting('ui_'+key, value)
    except Exception as ex:
        print('[WoT VFS] UI preference save failed:', ex)


def _save_widths_now():
    """Write all current column widths atomically; safe if Blender is closing."""
    global _WIDTH_TIMER_RUNNING
    if not _WIDTH_DIRTY:
        _WIDTH_TIMER_RUNNING = False
        return None
    index = _CATALOG
    try:
        if index is not None:
            state = bpy.context.window_manager.wot_vfs_browser
            with index.db:
                for col in tuple(_WIDTH_DIRTY):
                    index._set_setting('ui_width_'+col, getattr(state, 'width_'+col.lower()))
            _WIDTH_DIRTY.clear()
    except Exception as ex:
        print('[WoT VFS] Could not save widths:', ex)
    _WIDTH_TIMER_RUNNING = False
    return None


def _save_widths_debounced():
    if time.monotonic() - _WIDTH_LAST_CHANGE < .45:
        return .20
    return _save_widths_now()


def _column_width_changed(self, context, col):
    global _WIDTH_LAST_CHANGE, _WIDTH_TIMER_RUNNING
    if _WIDTH_RESTORING or not _DIALOG_ACTIVE:
        return
    _WIDTH_DIRTY.add(col)
    _WIDTH_LAST_CHANGE = time.monotonic()
    _redraw(context)
    if not _WIDTH_TIMER_RUNNING:
        _WIDTH_TIMER_RUNNING = True
        bpy.app.timers.register(_save_widths_debounced, first_interval=.6)


def _restore_ui(context, state):
    """Migrate away from corrupted widths created by the old click operators.

    Migration happens ONCE per game index. Later real slider drags persist.
    """
    global _WIDTH_RESTORING
    index = _index(context)
    sort = index.setting('ui_sort_key', 'NAME')
    state.sort_key = sort if sort in _SORT_KEYS else 'NAME'
    state.sort_desc = index.setting('ui_sort_desc', '0') == '1'
    reset = index.setting('ui_column_slider_v1', '') != '1'
    _WIDTH_RESTORING = True
    try:
        for col, default in _WIDTH_DEFAULTS.items():
            try:
                val = default if reset else float(index.setting('ui_width_'+col, default))
            except (ValueError, TypeError):
                val = default
            setattr(state, 'width_'+col.lower(), max(.10, min(.70, val)))
    finally:
        _WIDTH_RESTORING = False
    if reset:
        with index.db:
            for col in _WIDTH_DEFAULTS:
                index._set_setting('ui_width_'+col, getattr(state, 'width_'+col.lower()))
            index._set_setting('ui_column_slider_v1', '1')


def _sort_rows(rows, state):
    key = state.sort_key
    def sort_key(entry):
        if key == 'NAME': return (entry['name'].casefold(),entry['path'].casefold())
        if key == 'EXT': return ((entry.get('extension') or '').casefold(),entry['name'].casefold())
        if key == 'SIZE': return (int(entry.get('size') or 0),entry['name'].casefold())
        if key == 'SOURCE': return (_SOURCE_ORDER.get(entry['source'],9),entry['name'].casefold())
        return (entry['path'].casefold(),entry['name'].casefold())
    # Keep folders first as Windows Explorer does, in both directions.
    directories = [e for e in rows if e['is_dir']]
    files = [e for e in rows if not e['is_dir']]
    return sorted(directories,key=sort_key,reverse=state.sort_desc) + sorted(files,key=sort_key,reverse=state.sort_desc)


def _human_size(n):
    if n is None:return '—'
    try: n=int(n)
    except (TypeError,ValueError):return '—'
    for unit in ('B','KB','MB','GB','TB'):
        if n<1024 or unit=='TB':
            return ('%d %s' if unit=='B' else '%.1f %s') % (n,unit)
        n/=1024.0


def _type_label(entry):
    if entry['is_dir']:return 'Folder'
    return (entry.get('extension') or 'File').upper().lstrip('.')


def _visible_columns(state):
    return ['NAME', 'EXT', 'SIZE', 'SOURCE'] + (['PATH'] if state.search_mode else [])


def _col_widths(state, search_mode=False):
    keys = _visible_columns(state)
    raw = [max(.10, float(getattr(state, 'width_'+key.lower()))) for key in keys]
    total = sum(raw)
    fractions = [x/total for x in raw]
    # Prevent a saved/dragged value from crushing a column below a usable
    # size (which previously made the separator invisible/unreachable).
    minimum = .085 if len(keys) == 5 else .11
    small = {i for i, share in enumerate(fractions) if share < minimum}
    while small and len(small) < len(fractions):
        for i in small:
            fractions[i] = minimum
        free = [i for i in range(len(fractions)) if i not in small]
        free_total = sum(raw[i] for i in free)
        available = 1.0 - len(small)*minimum
        for i in free:
            fractions[i] = available*raw[i]/free_total
        new_small = {i for i, share in enumerate(fractions) if share < minimum}
        if new_small.issubset(small):
            break
        small |= new_small
    return fractions


def _tag_popup_ui(context=None):
    popup = _POPUP_REGION
    if popup is None or not _DIALOG_ACTIVE:
        return False
    try:
        popup.tag_refresh_ui()
        popup.tag_redraw()
        return True
    except (ReferenceError, RuntimeError, TypeError, ValueError, AttributeError):
        return False


def _deferred_keyboard_redraw():
    global _REDRAW_TIMER_PENDING
    _REDRAW_TIMER_PENDING = False
    if _DIALOG_ACTIVE and _REDRAW_SESSION == _OPEN_SESSION_ID:
        if not _tag_popup_ui():
            _tag_owner_redraw()
    return None


def _tag_owner_redraw():
    # The owner is a window, never the transient TOPBAR menu or popup region.
    router = _ACTIVE_ROUTER
    if router is not None:
        try:
            for area in router._window.screen.areas:
                area.tag_redraw()
        except (ReferenceError, RuntimeError, AttributeError):
            pass


def _redraw(context=None):
    """Coalesce changes; never rebuild UI blocks twice inside the same event."""
    global _REDRAW_TIMER_PENDING, _REDRAW_SESSION
    if not _DIALOG_ACTIVE:
        return
    _REDRAW_SESSION = _OPEN_SESSION_ID
    if not _REDRAW_TIMER_PENDING:
        _REDRAW_TIMER_PENDING = True
        try:
            bpy.app.timers.register(_deferred_keyboard_redraw, first_interval=0.0)
        except (ReferenceError, RuntimeError, ValueError):
            _REDRAW_TIMER_PENDING = False


def _clear_selection(state):
    global _LAST_CLICK, _SELECTION_FILENAME, _PENDING_NATIVE
    _LAST_CLICK = ('', 0.0)
    _PENDING_NATIVE = None
    router = _ACTIVE_ROUTER
    if router is not None:
        router._native_last_xy = None
        router._native_click_view = None
        router._blank_candidate = None
    state.selected = -1
    if state.filename == _SELECTION_FILENAME:
        state.filename = ''
    _SELECTION_FILENAME = ''


def _popup_bounds(region):
    try:
        if region is None or not region.as_pointer() or region.width <= 0 or region.height <= 0:
            return None
        return (region.x, region.y, region.x + region.width, region.y + region.height)
    except (ReferenceError, RuntimeError, AttributeError):
        return None


def _inside(bounds, event):
    return bool(bounds and bounds[0] <= event.mouse_x < bounds[2] and bounds[1] <= event.mouse_y < bounds[3])


def _selected(state):
    if 0 <= state.selected < len(state.entries):
        entry = state.entries[state.selected]
        if not entry.placeholder:
            return entry
    return None


def _entries_refresh(context):
    """Fetch on actual query/navigation changes; never on a column sort.

    Global results are retained in RAM for the current indexed game/query. In
    particular, changing the sort criterion never touches SQLite, clears
    CollectionProperty rows or recreates 1200 Blender RNA objects.
    """
    global _SEARCH_TRUNCATED, _ROWS_REVISION, _LOCAL_NAME_CACHE, _REAL_ROW_COUNT, _ROWS_SIGNATURE
    state = _state(context)
    old = _selected(state)
    old_path = old.path if old else ''
    idx = _index(context)
    if state.search_mode:
        key = (idx.cache_file, idx.change_counter, state.search_query.casefold(), state.filter_kind, bool(state.show_all), state.view_scope, state.wotmod_archive)
        cached = _GLOBAL_RESULTS_CACHE.get(key)
        if cached is None:
            cached = idx.search_names_view(state.search_query,
                         FILTER_TYPES.get(state.filter_kind,()),state.show_all,limit=1200,
                         view=state.view_scope,archive=state.wotmod_archive)
            _GLOBAL_RESULTS_CACHE.clear()  # cache only most recent query
            _GLOBAL_RESULTS_CACHE[key] = cached
        rows, _SEARCH_TRUNCATED = cached
    else:
        _SEARCH_TRUNCATED = False
        rows = idx.list_dir_view(state.folder,FILTER_TYPES.get(state.filter_kind,()),
                                state.show_all,view=state.view_scope,archive=state.wotmod_archive)
        # Local search is handled by UIList.filter_items in memory.
        # Re-querying SQLite and rebuilding RNA on EVERY letter caused stalls.
    signature = (state.folder, state.view_scope, state.wotmod_archive, state.search_mode,
                 tuple((e['path'], e['source'], bool(e['is_dir']), str(e.get('size') or 0)) for e in rows))
    if _ROWS_SIGNATURE == signature and len(state.entries) == len(rows):
        _redraw(context)
        return
    _ROWS_SIGNATURE = signature
    if _ACTIVE_ROUTER is not None:
        _ACTIVE_ROUTER._native_row_click = None
        _ACTIVE_ROUTER._native_last_xy = None
        _ACTIVE_ROUTER._native_click_view = None
        _ACTIVE_ROUTER._blank_candidate = None
    state.entries.clear()
    _REAL_ROW_COUNT = len(rows)
    _ROWS_REVISION += 1
    _SORT_ORDER_CACHE.clear()
    _LOCAL_NAME_CACHE = tuple(str(e['name']).casefold() for e in rows)
    restored = -1
    # List rows are stored once. UIList.filter_items sorts their DISPLAY
    # order without reconstructing data when only sort_key changes.
    for entry in rows:
        item = state.entries.add()
        item.name = entry['name']; item.path = entry['path']
        item.is_dir = bool(entry['is_dir']); item.source = entry['source']
        item.extension = '' if item.is_dir else os.path.splitext(item.name)[1]
        item.size = str(entry.get('size') or 0) if not item.is_dir else ''
        if item.path == old_path:
            restored = len(state.entries)-1
    # Native UIList fills the remaining height with non-interactive labels.
    # Never create fake LISTROW items: Blender highlights all LISTROWs on hover.
    state.selected = restored
    if restored < 0:
        _clear_selection(state)
    _redraw(context)


def _list_sort_order(entries, state):
    """Blender UIList neworder is original_index -> displayed_position."""
    cache_key = (_ROWS_REVISION, state.sort_key, bool(state.sort_desc))
    cached = _SORT_ORDER_CACHE.get(cache_key)
    if cached is not None and len(cached) == len(entries):
        return cached
    col = state.sort_key
    def key(i):
        e = entries[i]
        if col == 'EXT': k = (e.extension.casefold(), e.name.casefold())
        elif col == 'SIZE': k = (int(e.size or 0), e.name.casefold())
        elif col == 'SOURCE': k = (_SOURCE_ORDER.get(e.source, 9), e.name.casefold())
        else: k = (e.name.casefold(),e.path.casefold())
        return k
    dirs = [i for i,e in enumerate(entries) if not e.placeholder and e.is_dir]
    files = [i for i,e in enumerate(entries) if not e.placeholder and not e.is_dir]
    empty = [i for i,e in enumerate(entries) if e.placeholder]
    ordered = (sorted(dirs,key=key,reverse=state.sort_desc) +
               sorted(files,key=key,reverse=state.sort_desc) + empty)
    neworder = [0] * len(entries)
    for position, old_index in enumerate(ordered):
        neworder[old_index] = position
    _SORT_ORDER_CACHE.clear()
    _SORT_ORDER_CACHE[cache_key] = neworder
    return neworder


def _selection_updated(self,context):
    global _SELECTION_FILENAME, _PENDING_NATIVE, _LAST_CLICK
    # Native UIList fires the active-index update for row clicks, including
    # a repeated click on the same row. Only a real mouse gesture recorded
    # by this popup's router can count toward double-click activation.
    router = _ACTIVE_ROUTER
    click = getattr(router, '_native_row_click', None) if router else None
    if router is not None:
        router._native_row_click = None
        if click is not None:
            router._blank_candidate = None
    entry = _selected(self)
    if entry is None:
        # A placeholder is a genuine native UIList row, not a file.
        if self.selected != -1:
            self.selected = -1
        if self.filename == _SELECTION_FILENAME:
            self.filename = ''
        _SELECTION_FILENAME = ''
        _PENDING_NATIVE = None
        _LAST_CLICK = ('', 0.0)
        return
    if _PENDING_NATIVE and _PENDING_NATIVE != entry.path:
        _PENDING_NATIVE = None
    if not entry.is_dir:
        self.filename = entry.name
        _SELECTION_FILENAME = entry.name
    elif self.filename == _SELECTION_FILENAME:
        self.filename = ''
        _SELECTION_FILENAME = ''
    if (_DIALOG_ACTIVE and click is not None and router._session == _OPEN_SESSION_ID
            and time.monotonic() - click[0] < .75):
        _native_row_activated(context, self, entry, router, click)


def _row_view_key(state):
    return (_ROWS_REVISION, state.folder, state.view_scope, state.wotmod_archive,
            state.search_mode, state.search_text, state.sort_key, state.sort_desc)


def _visible_indices(state):
    entries = state.entries
    q = '' if state.search_mode else state.search_text.casefold()
    order = _list_sort_order(entries, state)
    return sorted((i for i,e in enumerate(entries) if not e.placeholder and
                   (not q or q in e.name.casefold())), key=lambda i: order[i])


def _remember_row_geometry(context, state, router, click):
    """Calibrate native UIList row position from an actual selection event.

    Python's UIList API exposes neither its rectangle nor hit-testing for the
    native blank labels. Use the popup layout and a real row click as anchor.
    Only short lists have blank labels, so their scroll offset is always zero.
    """
    try:
        visible = _visible_indices(state)
        if len(visible) >= _LIST_ROWS or state.selected not in visible:
            return
        bounds = _popup_bounds(_POPUP_REGION) or router._last_bounds
        if not bounds:
            return
        unit = max(12, round(20 * float(context.preferences.system.ui_scale)))
        _, x, y = click
        pos = visible.index(state.selected)
        expected = bounds[3] - 6.65 * unit
        top = max(y + pos * unit, min(expected, y + (pos+1)*unit))
        router._list_anchor = (bounds[3] - top, unit, bounds[3]-bounds[1])
    except (AttributeError, ValueError, ReferenceError, RuntimeError):
        pass


def _blank_hit(context, state, router, event, bounds):
    """Conservative hit test for native non-interactive padding only."""
    if not bounds or _selected(state) is None:
        return False
    visible = _visible_indices(state)
    if len(visible) >= _LIST_ROWS:
        return False
    unit = max(12, round(20 * float(context.preferences.system.ui_scale)))
    anchor = getattr(router, '_list_anchor', None)
    top = bounds[3] - (anchor[0] if anchor and anchor[1] == unit else 6.65 * unit)
    bottom = top - _LIST_ROWS * unit
    # Avoid header, column grips, popup edge and the disclosure / OK footer.
    return (bounds[0]+unit <= event.mouse_x < bounds[2]-unit and
            bottom <= event.mouse_y < top - len(visible)*unit)


def _queue_row_open(context, state, entry, router):
    global _LAST_CLICK
    if getattr(router, '_activation_pending', False):
        return
    router._activation_pending = True
    _LAST_CLICK = ('', 0.0)
    router._native_last_xy = None
    path, session, window = entry.path, _OPEN_SESSION_ID, router._window
    view = _row_view_key(state)
    def open_after_row_update():
        router._activation_pending = False
        if (not _DIALOG_ACTIVE or _CLOSE_REQUESTED or session != _OPEN_SESSION_ID or
                _ACTIVE_ROUTER is not router):
            return None
        try:
            with bpy.context.temp_override(window=window):
                active = _state(bpy.context)
                chosen = _selected(active)
                if chosen is not None and chosen.path == path and _row_view_key(active) == view:
                    bpy.ops.wot_vfs.activate_entry('EXEC_DEFAULT', index=active.selected, open_item=True)
        except (ReferenceError, RuntimeError, AttributeError) as exc:
            print('[WoT VFS] Row activation skipped:', exc)
        return None
    bpy.app.timers.register(open_after_row_update, first_interval=0.0)


def _same_row_double(state, router, click):
    entry = _selected(state)
    if entry is None or getattr(router, '_activation_pending', False):
        return False
    now, x, y = click
    previous_xy = getattr(router, '_native_last_xy', None)
    return bool(_LAST_CLICK[0] == entry.path and 0 <= now - _LAST_CLICK[1] < .45
                and getattr(router, '_native_click_view', None) == _row_view_key(state)
                and previous_xy is not None and abs(x-previous_xy[0]) <= 8
                and abs(y-previous_xy[1]) <= 8)


def _native_row_activated(context, state, entry, router, click):
    """Record real native selection; explicit second click is handled in router."""
    global _LAST_CLICK
    router._blank_candidate = None  # real row wins over the padding hit test
    _remember_row_geometry(context, state, router, click)
    if _same_row_double(state, router, click):
        _queue_row_open(context, state, entry, router)
        return
    now, x, y = click
    router._native_last_xy = (x,y)
    router._native_click_view = _row_view_key(state)
    _LAST_CLICK = (entry.path, now)


class WOTVFS_Entry(bpy.types.PropertyGroup):
    placeholder: BoolProperty(default=False, options={'SKIP_SAVE'})
    path: StringProperty()
    is_dir: BoolProperty()
    source: StringProperty()
    extension: StringProperty()
    size: StringProperty(default='')


class WOTVFS_State(bpy.types.PropertyGroup):
    folder: StringProperty(default='')
    view_scope: EnumProperty(name='View',items=[('GLOBAL','All','Merged game resources'),('RES_MODS','Rmod','Only loose mod files'),('WOTMOD','Wmod','One selected mod archive')],default='GLOBAL',update=_view_changed)
    wotmod_archive: EnumProperty(name='Mod archive',items=_wotmod_items,update=_wotmod_changed)
    filename: StringProperty(name='Filename',default='')
    filter_kind: EnumProperty(name='File type',items=[(k,k.title(),'') for k in FILTER_TYPES],default='ANY')
    # Diagnostic override for the active import/export extension filter.
    # It changes VFS visibility only, never the active source layer or exporter.
    show_all: BoolProperty(
        name='Show All Files',
        description='Show all file extensions in the selected source view, ignoring the current file type filter',
        default=False,
        update=lambda self, ctx: _entries_refresh(ctx) if _DIALOG_ACTIVE else None,
    )
    entries: CollectionProperty(type=WOTVFS_Entry)
    selected: IntProperty(default=-1,update=_selection_updated)
    purpose: StringProperty(default='RESOURCE')
    target: StringProperty(default='NONE')
    material_name: StringProperty()
    prop_name: StringProperty()
    object_name: StringProperty()
    attr_name: StringProperty()
    choose_directory: BoolProperty(default=False)
    search_text: StringProperty(name='Search name', default='', options={'TEXTEDIT_UPDATE'}, update=lambda self,ctx: _search_text_changed(self,ctx))
    search_query: StringProperty(default='')
    search_mode: BoolProperty(default=False)
    sort_key: EnumProperty(items=[(k,v,'') for k,v in _SORT_KEYS.items()], default='NAME')
    sort_desc: BoolProperty(default=False)
    width_name: FloatProperty(default=.48, min=.10, max=.70, precision=2, subtype='FACTOR', options={'SKIP_SAVE'}, update=lambda self, ctx: _column_width_changed(self, ctx, 'NAME'))
    width_ext: FloatProperty(default=.20, min=.10, max=.70, precision=2, subtype='FACTOR', options={'SKIP_SAVE'}, update=lambda self, ctx: _column_width_changed(self, ctx, 'EXT'))
    width_size: FloatProperty(default=.14, min=.10, max=.70, precision=2, subtype='FACTOR', options={'SKIP_SAVE'}, update=lambda self, ctx: _column_width_changed(self, ctx, 'SIZE'))
    width_source: FloatProperty(default=.18, min=.10, max=.70, precision=2, subtype='FACTOR', options={'SKIP_SAVE'}, update=lambda self, ctx: _column_width_changed(self, ctx, 'SOURCE'))
    width_path: FloatProperty(default=.30, min=.10, max=.70, precision=2, subtype='FACTOR', options={'SKIP_SAVE'}, update=lambda self, ctx: _column_width_changed(self, ctx, 'PATH'))


def _search_text_changed(self,context):
    if not _DIALOG_ACTIVE:
        return
    try:
        entry = _selected(self)
        if entry and not self.search_mode and self.search_text.casefold() not in entry.name.casefold():
            _clear_selection(self)
        _redraw(context)
    except Exception as exc:
        print('[WoT VFS] Keyboard redraw failed:', exc)


def _draw_columns(layout, state, strings, header=False, index=-1):
    """Aligned header and rows, with native Blender mouse-drag controls.

    Header width fields are true RNA numeric sliders. They track LEFTMOUSE
    press-drag-release natively, unlike operator buttons which invoke only
    after a click has been released. There are NO fake vertical borders: the
    previous ones disappeared in narrow columns and stole click targets.
    """
    cols = _visible_columns(state)
    fractions = _col_widths(state, state.search_mode)
    remainder = layout.row(align=True)
    for i, column in enumerate(cols):
        rest = sum(fractions[i:])
        if i < len(cols)-1:
            split = remainder.split(factor=max(.08, min(.92, fractions[i]/rest)), align=True)
            cell = split.row(align=True)
            remainder = split.row(align=True)
        else:
            cell = remainder
        if i < len(cols)-1:
            sub = cell.split(factor=_COLUMN_GRIP_FRACTIONS[column], align=True)
            body = sub.row(align=True)
            grip = sub.row(align=True)
        else:
            body, grip = cell, None
        if header:
            if column == 'PATH':
                body.label(text='Virtual path')
            else:
                arrow = (' ▲' if not state.sort_desc else ' ▼') if state.sort_key == column else ''
                body.operator('wot_vfs.sort', text=_SORT_KEYS[column]+arrow, emboss=True).column=column
            if grip is not None:
                # This native numeric field is the actual *hold-and-drag*
                # resizing target.  No custom modal event handler necessary.
                grip.prop(state, 'width_'+column.lower(), text='', slider=True)
        elif index >= 0:
            if i == 0:
                body.label(text=strings[i], icon='FILE_FOLDER' if state.entries[index].is_dir else 'FILE', translate=False)
            else:
                body.label(text=strings[i], translate=False)
            if grip is not None:
                grip.label(text='')


class WOTVFS_UL_Files(bpy.types.UIList):
    bl_idname='WOTVFS_UL_files'

    def filter_items(self, context, data, propname):
        state = _state(context)
        entries = getattr(data, propname)
        count = len(entries)
        key = (_ROWS_REVISION, state.sort_key, bool(state.sort_desc))
        cached = _SORT_ORDER_CACHE.get(key)
        order = cached if cached is not None and len(cached) == count else _list_sort_order(list(entries), state)
        q = '' if state.search_mode else state.search_text.casefold()
        names = _LOCAL_NAME_CACHE
        real = _REAL_ROW_COUNT
        if len(names) != real or count < real:
            real = sum(not e.placeholder for e in entries)
            names = tuple(e.name.casefold() for e in entries if not e.placeholder)
        flag = self.bitflag_filter_item
        visible = [flag if not q or q in name else 0 for name in names]
        # Ignore any legacy placeholder left by an older in-memory version.
        visible.extend(0 for _ in range(count - real))
        return visible, order


    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        state=_state(context)
        # The context is attached to every column, not just Name.
        layout.context_pointer_set('wot_vfs_entry', item)
        if item.placeholder:
            layout.label(text='')
            return
        vals=(item.name,
              'Folder' if item.is_dir else (item.extension or 'File').upper().lstrip('.'),
              '—' if item.is_dir else _human_size(item.size),item.source)
        if state.search_mode: vals += (item.path,)
        _draw_columns(layout,state,vals,index=index)

    def draw_filter(self, context, layout):
        """Read-only type-to-search display plus the global-search button."""
        state = _state(context)
        row=layout.row(align=True)
        # AutoCAD-style type-to-search: the browser's modal keyboard router
        # edits state.search_text, not an active Blender text widget. Keeping
        # this read-only also prevents Ctrl+C/X/V from being stolen by a field.
        typed = state.search_text
        row.label(text=('Search: ' + typed) if typed else 'Type to search...', icon='VIEWZOOM')
        run=row.row(align=True)
        run.enabled=bool(state.search_text.strip())
        run.operator('wot_vfs.search',text='',icon='VIEWZOOM')
        if state.search_mode:
            row.operator('wot_vfs.exit_search',text='',icon='X')
        # Deliberately omit built-in alphabetical/reverse-sort buttons:
        # our column headers own the sort state and make it persistent.


class WOTVFS_OT_Sort(bpy.types.Operator):
    bl_idname='wot_vfs.sort';bl_label='Sort by column'
    column: StringProperty()
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def execute(self,context):
        s=_state(context)
        if self.column not in _SORT_KEYS:return {'CANCELLED'}
        if s.sort_key==self.column:
            s.sort_desc=not s.sort_desc
        else:
            s.sort_key=self.column
            # First Source click: RES_MODS on top; reverse shows PKG on top.
            s.sort_desc=(self.column=='SOURCE')
        _remember_ui(context,'sort_key',s.sort_key)
        _remember_ui(context,'sort_desc',int(s.sort_desc))
        _redraw(context)  # no SQLite query and no RNA list reallocation
        return {'FINISHED'}




def _start_global_search(context):
    state = _state(context)
    query = state.search_text.strip()
    if not query:
        return False
    _clear_selection(state)
    state.search_query = query
    state.search_mode = True
    if state.target == 'EXPLORER':
        _remember_ui(context, 'explorer_last_search_mode', '1')
        _remember_ui(context, 'explorer_last_search_query', query)
    # This is the ONLY database search: Enter or the magnifier, never typing.
    _entries_refresh(context)
    _redraw(context)
    return True


class WOTVFS_OT_Search(bpy.types.Operator):
    bl_idname='wot_vfs.search';bl_label='Search all indexed game resources'
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def execute(self,context):
        if not _start_global_search(context):
            self.report({'WARNING'},'Enter a name to search')
            return {'CANCELLED'}
        return {'FINISHED'}


class WOTVFS_OT_ExitSearch(bpy.types.Operator):
    bl_idname='wot_vfs.exit_search';bl_label='Exit search'
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def execute(self,context):
        s=_state(context)
        s.search_mode=False
        s.search_query=''
        s.search_text=''
        if s.target == 'EXPLORER':
            _remember_ui(context, 'explorer_last_search_mode', '0')
        _entries_refresh(context)
        return {'FINISHED'}


def _navigate_native_file_browser(context, physical, *, choose_directory=False):
    """Synchronize the native Blender File Browser without renaming its file.

    When browsing a VFS *folder*, do not write that folder's final component
    into Blender's filename field.  This matters particularly for exporters
    using the sentinel ``SET_FROM_BLENDER`` or an intentionally blank name.
    Selecting an actual VFS *file* is a separate, explicit double-click action.
    """
    physical = os.path.abspath(physical)
    folder_only = bool(choose_directory or os.path.isdir(physical))
    directory = physical if folder_only else os.path.dirname(physical)
    if not os.path.isdir(directory):
        raise FileNotFoundError('Selected folder does not exist: ' + directory)

    if _NATIVE_OWNER is None:
        raise RuntimeError('The original Blender File Browser is no longer available')
    window, area, owner_op = _NATIVE_OWNER
    if not any(w.as_pointer() == window.as_pointer() for w in context.window_manager.windows):
        raise RuntimeError('The original Blender File Browser was closed')
    if not any(a.as_pointer() == area.as_pointer() for a in window.screen.areas):
        raise RuntimeError('The original Blender File Browser changed')
    if area.type != 'FILE_BROWSER':
        raise RuntimeError('The original Blender File Browser changed')
    if area is None:
        raise RuntimeError('The original Blender File Browser is no longer available')

    # Capture BEFORE assigning active_operator.filepath: Blender can derive
    # FileSelectParams.filename from the last path component automatically.
    space = area.spaces.active
    params = getattr(space, 'params', None)
    op = getattr(space, 'active_operator', None)
    if params is None or (op.as_pointer() if op else None) != owner_op:
        raise RuntimeError('The original Blender file selection is no longer active')
    if folder_only:
        original_name = str(getattr(params, 'filename', '') or '')
        # Do not replace an empty name with the chosen directory name and do
        # not normalize SET FROM BLENDER / SET_FROM_BLENDER.
        browser_path = os.path.join(directory, original_name) if original_name else (directory + os.sep)
    else:
        original_name = None
        browser_path = physical

    def sync_browser(refresh=False):
        if area.type != 'FILE_BROWSER':
            return
        space = area.spaces.active
        op = getattr(space, 'active_operator', None)
        params = getattr(space, 'params', None)
        if params is None or (op.as_pointer() if op else None) != owner_op:
            return
        if hasattr(op, 'filepath'):
            op.filepath = browser_path
        if hasattr(op, 'directory'):
            op.directory = directory + os.sep
        params.directory = os.fsencode(directory + os.sep)
        if folder_only:
            # Keep whatever was in Blender's filename input BEFORE we opened
            # WoT VFS, even when it was deliberately left blank.
            params.filename = original_name
        else:
            params.filename = os.path.basename(physical)
            # ImportHelper operators can also keep a separate multi-file list.
            # Never leave the previous file selection there when picking one
            # explicit file. Some native operators expose no mutable list.
            files = getattr(op, 'files', None)
            if files is not None and hasattr(files, 'clear') and hasattr(files, 'add'):
                try:
                    files.clear()
                    files.add().name = params.filename
                except (AttributeError, RuntimeError, TypeError):
                    pass
        area.tag_redraw()
        if refresh and window is not None:
            region = next((r for r in area.regions if r.type == 'WINDOW'), None)
            try:
                if region is not None:
                    with bpy.context.temp_override(window=window, area=area, region=region):
                        bpy.ops.file.refresh('EXEC_DEFAULT')
            except (AttributeError, RuntimeError, TypeError):
                pass

    sync_browser(refresh=False)
    session = _OPEN_SESSION_ID

    def after_popup():
        if session != _OPEN_SESSION_ID:
            return None
        try:
            # bpy_prop_collection.__contains__ accepts *names*, not Window
            # objects.  Testing a window object with `in` raises TypeError in
            # Blender 4.3.  Identity via RNA pointers is reliable here.
            if window is not None:
                try:
                    pointer = window.as_pointer()
                    if not any(w.as_pointer() == pointer for w in bpy.context.window_manager.windows):
                        return None
                except (ReferenceError, RuntimeError, AttributeError):
                    return None
            sync_browser(refresh=True)
        except (ReferenceError, RuntimeError, AttributeError, TypeError) as exc:
            print('[WoT VFS] Native File Browser refresh skipped:', exc)
        return None
    bpy.app.timers.register(after_popup, first_interval=0.12)


def _selection_plan(state, explicit_file=False):
    """Return virtual path and whether the user requested a directory.

    A manually entered resource filename remains supported outside the native
    browser. For native pickers the highlighted row is the only file choice.
    """
    entry = _selected(state)
    if entry and entry.is_dir:
        return normal_path(entry.path), True
    if entry and explicit_file and not state.choose_directory:
        return normal_path(entry.path), False
    if state.choose_directory or state.target == 'FILE_BROWSER':
        return normal_path(state.folder), True
    if state.filename:
        return normal_path('/'.join(filter(None, (state.folder, state.filename)))), False
    return normal_path(state.folder), True


def _loose_file_path(idx, logical, state):
    """Only use a real loose resource; do not silently substitute an overlay
    file when the user explicitly browses a WOTMOD archive."""
    if state.view_scope == 'WOTMOD':
        return None
    record = idx.lookup(logical)
    if record and record['source'] == 'RES_MODS':
        physical = os.path.abspath(record['entry'])
        if not os.path.isfile(physical):
            raise FileNotFoundError(physical)
        return physical
    return None


def _apply_selection(context, state, explicit_file=False):
    idx = _index(context)
    logical, folder_only = _selection_plan(state, explicit_file)
    if state.target == 'EXPLORER':
        raise ValueError('Standalone Explorer opens editable resources by double-click')
    if state.purpose == 'IMPORT' and not folder_only and not idx.lookup(logical):
        raise FileNotFoundError(logical)
    if state.purpose == 'EXPORT':
        idx.make_directory(logical if folder_only else logical.rpartition('/')[0])
    elif state.target == 'TEXTURE' and state.choose_directory:
        idx.make_directory(logical)
    if state.target == 'TEXTURE':
        material = bpy.data.materials.get(state.material_name)
        if material is None:
            raise ValueError('Material no longer exists')
        from .material_texture import assign_texture
        assign_texture(material, state.prop_name, logical, context)
        return logical
    if state.target == 'OBJECT':
        obj = bpy.data.objects.get(state.object_name)
        if obj is None:
            raise ValueError('Object no longer exists')
        if state.attr_name.startswith('['):
            obj[state.attr_name[1:-1].strip('"\'')] = logical
        else:
            setattr(obj, state.attr_name, logical)
        return logical
    if state.target == 'FILE_BROWSER':
        if folder_only:
            loose_dir = idx.target_in_res_mods(logical)
            if state.purpose == 'EXPORT' or (state.view_scope != 'WOTMOD' and os.path.isdir(loose_dir)):
                directory = loose_dir
            else:
                directory = import_session.stage_directory_picker(logical)
            _navigate_native_file_browser(context, directory, choose_directory=True)
            import_session.discard_other_stages()
            return logical
        if state.purpose == 'EXPORT':
            physical = idx.target_in_res_mods(logical)
        else:
            # Preserve the existing model importer convention: visual and
            # primitives selections resolve to their owning .model file.
            import_logical = logical
            if state.purpose == 'IMPORT' and state.filter_kind in ('MODEL', 'DYNAMIC_MODEL'):
                import_logical = import_session.resolve_model_entry(idx, logical)
            physical = _loose_file_path(idx, import_logical, state)
            if physical is None:
                if idx.lookup(import_logical):
                    physical = import_session.stage_input(idx, import_logical,
                        companions=(logical,) if import_logical != logical else ())
                else:
                    directory = import_session.stage_directory_picker(logical.rpartition('/')[0])
                    physical = os.path.join(directory, logical.rpartition('/')[2])
        _navigate_native_file_browser(context, physical, choose_directory=False)
        import_session.discard_other_stages(physical)
        return logical
    return logical


class WOTVFS_OT_Up(bpy.types.Operator):
    bl_idname='wot_vfs.up'; bl_label='Parent Folder'
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def execute(self,context):
        state=_state(context)
        if state.search_mode:
            _visit(context,state.folder)
        else:
            _visit(context, state.folder.rpartition('/')[0])
        return {'FINISHED'}


def _open_explorer_resource(context, state, entry, report, *, request_close=True):
    """Same validation and editor launch for double-click and native OK."""
    if editor.supported(entry.path) or image_editor.supported(entry.path):
        # First finish closing the file explorer, then
        # move to the Scripting/Text Editor workspace.
        logical = entry.path
        index = _index(context)
        # Validate binary/XML now so errors are reported
        # while the chooser is still open.
        selected_record = (index.lookup_from_archive(logical,state.wotmod_archive)
                           if state.view_scope=='WOTMOD' else index.lookup(logical))
        if selected_record is None:
            raise FileNotFoundError(logical)
        if logical.lower().endswith('.pyc'):
            pyc_editor.validate_pyc27(index.read_record_bytes(selected_record,
                                      max_bytes=pyc_editor.MAX_PYC_SIZE))
            if not pyc_editor.has_decompiler():
                bpy.ops.wot_vfs.pyc_setup('INVOKE_DEFAULT')
                return False
        elif editor.supported(logical):
            editor.decode_resource(logical,index.read_record_bytes(selected_record))
        else:
            raw = index.read_record_bytes(selected_record,
                                   max_bytes=image_editor.MAX_DDS_BYTES)
            if logical.lower().endswith('.png'):
                image_editor.png_header(raw)
            else:
                image_editor.dds_header(raw)
        window = context.window
        chosen_archive = selected_record.get('archive') if state.view_scope=='WOTMOD' else None
        session = _OPEN_SESSION_ID
        if request_close and not _request_close(context):
            report({'WARNING'}, 'Could not dismiss the native WFS dialog; use OK.')
            return False
        def install_resource():
            if session != _OPEN_SESSION_ID or _CATALOG is not index:
                return None
            try:
                if image_editor.supported(logical):
                    image_editor.open_index_image(index, logical, window, archive=chosen_archive)
                else:
                    editor.open_index_resource(index, logical, window, archive=chosen_archive)
            except Exception as exc:
                print('[WoT VFS] Could not open resource:',exc)
            return None
        bpy.app.timers.register(install_resource,first_interval=.12)
    else:
        report({'WARNING'},'No built-in editor for '+entry.name)
        return False
    return True


class WOTVFS_OT_EntryActivate(bpy.types.Operator):
    """Single click selects; double click enters a folder or accepts a file."""
    bl_idname='wot_vfs.activate_entry';bl_label='Select / Open item'
    index: IntProperty(default=-1)
    open_item: BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def invoke(self,context,event):
        global _LAST_CLICK
        state=_state(context)
        # Explicit index remains supported by older internal callers.
        index = self.index if self.index >= 0 else state.selected
        if not 0 <= index < len(state.entries):
            _clear_selection(state)
            return {'FINISHED'}
        entry=state.entries[index]
        if entry.placeholder:
            _clear_selection(state)
            return {'FINISHED'}
        path=entry.path
        now=time.monotonic()
        double=(event.value=='DOUBLE_CLICK' or
                (_LAST_CLICK[0]==path and now-_LAST_CLICK[1]<0.42))
        state.selected=index
        _LAST_CLICK=(path,now)
        if double:
            _LAST_CLICK=('',0.0)
            return self._open(context,state,entry)
        return {'FINISHED'}

    def _open(self,context,state,entry):
        if entry.is_dir:
            _visit(context,entry.path)
        else:
            state.filename=entry.name
            if state.target == 'EXPLORER':
                try:
                    _open_explorer_resource(context,state,entry,self.report)
                except Exception as exc:
                    self.report({'ERROR'},str(exc))
            else:
                try:
                    bpy.ops.wot_vfs.accept('EXEC_DEFAULT',explicit_file=True)
                except Exception as exc:
                    self.report({'ERROR'},str(exc))
        return {'FINISHED'}

    def execute(self,context):
        state=_state(context)
        if 0<=self.index<len(state.entries):
            if state.entries[self.index].placeholder:
                _clear_selection(state)
                return {'FINISHED'}
            state.selected=self.index
            if self.open_item:
                return self._open(context,state,state.entries[self.index])
            return {'FINISHED'}
        return {'CANCELLED'}


class WOTVFS_OT_Accept(bpy.types.Operator):
    bl_idname='wot_vfs.accept';bl_label='Use selected WoT path'
    explicit_file: BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def execute(self,context):
        try:
            state = _state(context)
            if not self.explicit_file:
                _clear_selection(state)
                state.filename = ''
            _apply_selection(context, state, explicit_file=self.explicit_file)
            if not _request_close(context):
                # Do not disable the popup when its native close cannot be sent.
                self.report({'WARNING'}, 'Could not dismiss the native WFS dialog; use OK.')
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc));return {'CANCELLED'}


class WOTVFS_OT_Refresh(bpy.types.Operator):
    bl_idname='wot_vfs.refresh';bl_label='Refresh and reindex WotMods'
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def execute(self,context):
        if _SCAN_TIMER_ACTIVE:
            _index(context).scan_res_mods()
        else:
            start_indexing(context,force_mods=True)
        _entries_refresh(context)
        return {'FINISHED'}


class WOTVFS_OT_SetView(bpy.types.Operator):
    """Switch VFS view without letting an expanded enum fill the entire toolbar."""
    bl_idname = 'wot_vfs.set_view'
    bl_label = 'Select WoT source view'
    bl_options = {'INTERNAL'}
    scope: EnumProperty(
        items=[('GLOBAL', 'All', 'Combined resource view'),
               ('RES_MODS', 'Rmod', 'res_mods only'),
               ('WOTMOD', 'Wmod', 'Selected .wotmod archive')]
    )

    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def execute(self, context):
        state = _state(context)
        if state.view_scope != self.scope:
            # The existing RNA update callback retains folder navigation,
            # archive selection, result refresh and SQLite persistence.
            state.view_scope = self.scope
        return {'FINISHED'}


class WOTVFS_OT_CreateFolder(bpy.types.Operator):
    bl_idname='wot_vfs.create_folder';bl_label='New folder (res_mods)'
    bl_description='Create a folder in res_mods at the current WoT path'
    directory_name: StringProperty(name='Folder name',default='NewFolder')
    @classmethod
    def poll(cls,context):
        return _DIALOG_ACTIVE and not _state(context).search_mode
    def invoke(self,context,event):
        global _MENU_OPEN
        _MENU_OPEN = False
        global _EDIT_DIALOG_ACTIVE
        if _state(context).search_mode:
            self.report({'WARNING'},'Leave global search to create a folder')
            return {'CANCELLED'}
        self._session = _OPEN_SESSION_ID
        self._folder = _state(context).folder
        _EDIT_DIALOG_ACTIVE = True
        result = context.window_manager.invoke_props_dialog(self)
        if 'RUNNING_MODAL' not in result:
            _EDIT_DIALOG_ACTIVE = False
        return result
    def execute(self,context):
        global _EDIT_DIALOG_ACTIVE
        _EDIT_DIALOG_ACTIVE = False
        try:
            name=normal_path(self.directory_name)
            if not name or '/' in name:raise ValueError('Enter a single folder name')
            state=_state(context)
            if state.search_mode or not _DIALOG_ACTIVE or getattr(self,'_session',None) != _OPEN_SESSION_ID:
                raise ValueError('New folder requires the original WFS folder')
            _index(context).make_directory('/'.join(filter(None,(self._folder,name))))
            _entries_refresh(context)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc));return {'CANCELLED'}
    def cancel(self,context):
        global _EDIT_DIALOG_ACTIVE
        _EDIT_DIALOG_ACTIVE=False


def _draw_actions(layout,context):
    layout.operator_context='INVOKE_DEFAULT'
    state=_state(context)
    selected=_selected(state)

    def action(ident,title,icon,shortcut='',enabled=True):
        row=layout.row()
        row.enabled=enabled
        # Blender menus reserve their own accelerator column. A nested split
        # is squeezed into that area (Cut/Delete overlap). Use one button.
        label = title + ('  (' + shortcut + ')' if shortcut else '')
        return row.operator(ident,text=label,icon=icon,emboss=True)

    if selected:
        action('wot_vfs.copy','Copy','COPYDOWN','Ctrl+C').cut=False
        action('wot_vfs.copy','Cut','PASTEDOWN','Ctrl+X',selected.source=='RES_MODS').cut=True
        action('wot_vfs.rename','Rename','GREASEPENCIL','F2')
        action('wot_vfs.delete','Delete','TRASH','Del',selected.source=='RES_MODS')
        action('wot_vfs.export_to_resmods','Export to res_mods','EXPORT')
        layout.separator()
    action('wot_vfs.paste','Paste','PASTEDOWN','Ctrl+V',not state.search_mode)
    action('wot_vfs.create_folder','New folder','NEWFOLDER','',not state.search_mode)


class WOTVFS_MT_Context(bpy.types.Menu):
    bl_idname='WOTVFS_MT_context';bl_label='WoT File Actions'
    def draw(self,context):
        _draw_actions(self.layout,context)


def _popup_actions(context):
    """Show the original actions; place a scoped RMB guard AFTER the UI menu."""
    global _MENU_OPEN, _MENU_REGION, _MENU_GENERATION
    session = _OPEN_SESSION_ID
    _MENU_GENERATION += 1
    generation = _MENU_GENERATION
    def draw(menu, ctx):
        global _MENU_REGION
        if _DIALOG_ACTIVE and session == _OPEN_SESSION_ID and generation == _MENU_GENERATION:
            try:
                popup = getattr(ctx, 'region_popup', None)
                if popup is not None and (not _POPUP_REGION or popup.as_pointer() != _POPUP_REGION.as_pointer()):
                    _MENU_REGION = popup
            except (ReferenceError, RuntimeError, AttributeError):
                pass
            _draw_actions(menu.layout,ctx)
    _MENU_OPEN = True
    _MENU_REGION = None
    entry = _selected(_state(context))
    try:
        context.window_manager.popup_menu(draw,title=(entry.name if entry else 'WoT File Actions'),icon='NONE')
        # Blender 4.3 adds UI handlers at the head of the modal list, even
        # above an existing MODAL_PRIORITY operator. Install the menu-only
        # guard *after* popup_menu returns; do not re-register the main router.
        result = bpy.ops.wot_vfs.menu_guard('INVOKE_DEFAULT')
        if 'RUNNING_MODAL' not in result:
            print('[WoT VFS] Context menu RMB guard did not start:', result)
    except Exception:
        _MENU_OPEN = False
        _MENU_REGION = None
        raise


class WOTVFS_OT_MenuGuard(bpy.types.Operator):
    """Block nested Blender context menus only while our own menu is open."""
    bl_idname = 'wot_vfs.menu_guard'
    bl_label = 'WoT File Actions input guard'
    bl_options = {'INTERNAL','MODAL_PRIORITY'}

    def invoke(self,context,event):
        if not _DIALOG_ACTIVE or not _MENU_OPEN or context.window is None:
            return {'CANCELLED'}
        self._session = _OPEN_SESSION_ID
        self._generation = _MENU_GENERATION
        self._window = context.window.as_pointer()
        self._anchor = (event.mouse_x,event.mouse_y) if event else None
        self._opened = time.monotonic()
        self._bounds = None
        self._away = False
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _finish(self):
        global _MENU_OPEN, _MENU_REGION
        if self._session == _OPEN_SESSION_ID and self._generation == _MENU_GENERATION:
            _MENU_OPEN = False
            _MENU_REGION = None
        return {'FINISHED','PASS_THROUGH'}

    def modal(self,context,event):
        if (not _DIALOG_ACTIVE or _CLOSE_REQUESTED or not _MENU_OPEN or
                self._session != _OPEN_SESSION_ID or self._generation != _MENU_GENERATION):
            return self._finish()
        try:
            if context.window is None or context.window.as_pointer()!=self._window:
                return {'PASS_THROUGH'}
        except (ReferenceError,RuntimeError,AttributeError):
            return self._finish()
        # NEVER let the second RMB hit Blender's menu-item context handler.
        # Consume both PRESS and RELEASE (and synthesized CLICK/DOUBLE_CLICK).
        if event.type == 'RIGHTMOUSE':
            return {'RUNNING_MODAL'}
        if event.type in {'ESC','RET','NUMPAD_ENTER','WINDOW_DEACTIVATE'}:
            return self._finish()
        if event.type == 'LEFTMOUSE' and event.value in {'RELEASE','CLICK'}:
            return self._finish()
        bounds = _popup_bounds(_MENU_REGION)
        if bounds:
            self._bounds = bounds
        if event.type in {'MOUSEMOVE','INBETWEEN_MOUSEMOVE'} and time.monotonic()-self._opened > .18:
            # Native popup menus dismiss on mouse-away; pass the move event
            # to Blender first, finish on a subsequent timer/event. The
            # guard does not depend on a transient RNA region staying valid.
            if self._bounds:
                x0,y0,x1,y1 = self._bounds
                self._away = not _inside((x0-32,y0-32,x1+32,y1+32),event)
            elif self._anchor:
                x,y = self._anchor
                self._away = abs(event.mouse_x-x)>380 or abs(event.mouse_y-y)>300
        if self._away and event.type=='TIMER' and time.monotonic()-self._opened > .4:
            return self._finish()
        return {'PASS_THROUGH'}

    def cancel(self,context):
        self._finish()


class WOTVFS_OT_ExportToResmods(bpy.types.Operator):
    """Write an effective overlay copy to the SAME virtual res_mods path."""
    bl_idname='wot_vfs.export_to_resmods';bl_label='Export to res_mods'
    bl_description='Copy the effective WoT resource or folder into the same path in res_mods'
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def execute(self,context):
        global _MENU_OPEN
        _MENU_OPEN = False
        try:
            logical,_=_selected_logical(context)
            parent=logical.rpartition('/')[0]
            files,total,_=operations.copy_logical(_index(context),logical,parent)
            _entries_refresh(context)
            self.report({'INFO'},'Exported %d files (%.1f MiB) to res_mods'%(files,total/1048576))
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}


class WOTVFS_OT_EntryActions(bpy.types.Operator):
    bl_idname='wot_vfs.entry_actions';bl_label='File actions'
    index: IntProperty(default=-1)
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def invoke(self,context,event):
        _state(context).selected=self.index
        _popup_actions(context)
        return {'FINISHED'}


def _selected_logical(context):
    item=_selected(_state(context))
    if not item: raise ValueError('Select a file or folder first')
    return item.path,item


def _clear_clipboard_stage():
    global _CLIPBOARD
    if _CLIPBOARD and _CLIPBOARD[3]:
        shutil.rmtree(_CLIPBOARD[3],ignore_errors=True)
    _CLIPBOARD=None


class WOTVFS_OT_Copy(bpy.types.Operator):
    bl_idname='wot_vfs.copy';bl_label='Copy or cut'
    bl_description='Copy a resource into the Windows clipboard; cut is restricted to res_mods'
    cut: BoolProperty(default=False)
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def execute(self,context):
        global _MENU_OPEN
        _MENU_OPEN = False
        global _CLIPBOARD
        try:
            logical,item=_selected_logical(context)
            idx=_index(context)
            if self.cut and item.source!='RES_MODS':
                raise ValueError('Only loose res_mods entries can be cut')
            # Safety planning BEFORE allocating staging or replacing clipboard.
            records,total=operations.plan(idx,logical)
            loose=idx.target_in_res_mods(logical)
            if self.cut:
                if not os.path.exists(loose):raise ValueError('Only res_mods can be cut')
                stage=None; paths=[loose]
            elif os.path.exists(loose) and item.source=='RES_MODS' and not item.is_dir:
                stage=None; paths=[loose]
            else:
                stage=tempfile.mkdtemp(prefix='wot_vfs_clip_')
                # Materialize *effective overlay* in a clipboard directory that
                # Windows Explorer sees as ordinary files and folders.
                source_folder=logical.rpartition('/')[0]
                root_name=logical.rsplit('/',1)[-1]
                dest=os.path.join(stage,root_name)
                if item.is_dir:os.makedirs(dest,exist_ok=True)
                for rec in records:
                    relative=rec['path'][len(logical):].lstrip('/') if item.is_dir else ''
                    physical=os.path.join(dest,*relative.split('/')) if relative else dest
                    operations._transfer_one(rec,physical)
                paths=[dest]
            try:
                if clipboard.available():clipboard.put_files(paths,cut=self.cut)
            except Exception:
                if stage:shutil.rmtree(stage,ignore_errors=True)
                raise
            current_seq=clipboard.sequence()
            _clear_clipboard_stage()
            _CLIPBOARD=(logical,'CUT' if self.cut else 'COPY',current_seq,stage,paths)
            self.report({'INFO'},('%s to Windows clipboard (%d files; %.1f MiB)' % ('Cut' if self.cut else 'Copied',len(records),total/1048576.0)))
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc));return {'CANCELLED'}


class WOTVFS_OT_Paste(bpy.types.Operator):
    bl_idname='wot_vfs.paste';bl_label='Paste into selected folder'
    bl_description='Paste Windows files or copied WoT resources into the current res_mods folder'
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def execute(self,context):
        global _MENU_OPEN
        _MENU_OPEN = False
        global _CLIPBOARD
        try:
            if _state(context).search_mode:
                raise ValueError('Leave global search to paste into a folder')
            idx=_index(context)
            state=_state(context)
            item=_selected(state)
            # Pasting always targets the CURRENT directory, not whichever
            # archive folder happens to remain selected in the list.
            destination=state.folder
            # The Windows clipboard is authoritative. If another app replaced it,
            # its CF_HDROP is used, NOT the stale internal VFS selection.
            files,is_cut=clipboard.read_files()
            internal = _CLIPBOARD and (not clipboard.available() or clipboard.sequence()==_CLIPBOARD[2])
            if internal:
                logical,mode,_,stage,_ = _CLIPBOARD
                if mode=='CUT':
                    operations.move_loose(idx,logical,destination)
                    _clear_clipboard_stage()
                else:
                    operations.copy_logical(idx,logical,destination)
            elif files:
                if is_cut:
                    # Explorer Cut is an explicit move request. Refuse collisions;
                    # never silently overwrite an external or WoT source.
                    operations.move_external_to_resmods(idx,files,destination)
                else:
                    operations.copy_external_to_resmods(idx,files,destination)
            else:
                raise ValueError('Windows clipboard contains no files or folders')
            _entries_refresh(context)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc));return {'CANCELLED'}


class WOTVFS_OT_Rename(bpy.types.Operator):
    bl_idname='wot_vfs.rename';bl_label='Rename folder/file'
    bl_description='Rename a loose res_mods item, or copy an archive item under a new name in res_mods'
    new_name: StringProperty(name='New name')
    @classmethod
    def poll(cls,context):
        return _DIALOG_ACTIVE and _selected(_state(context)) is not None
    def invoke(self,context,event):
        global _MENU_OPEN
        _MENU_OPEN = False
        global _EDIT_DIALOG_ACTIVE
        item = _selected(_state(context))
        if item is None:
            return {'CANCELLED'}
        self._path = item.path
        self._session = _OPEN_SESSION_ID
        self.new_name=item.name
        _EDIT_DIALOG_ACTIVE=True
        result = context.window_manager.invoke_props_dialog(self)
        if 'RUNNING_MODAL' not in result:
            _EDIT_DIALOG_ACTIVE=False
        return result
    def execute(self,context):
        global _EDIT_DIALOG_ACTIVE
        _EDIT_DIALOG_ACTIVE=False
        try:
            if getattr(self, '_session', None) != _OPEN_SESSION_ID or not _DIALOG_ACTIVE:
                raise ValueError('The original WFS selection is no longer active')
            logical = self._path
            new_logical = operations.rename(_index(context), logical, self.new_name)
            _entries_refresh(context)
            state = _state(context)
            for i, entry in enumerate(state.entries):
                if entry.path.casefold() == new_logical.casefold():
                    state.selected = i
                    break
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc));return {'CANCELLED'}
    def cancel(self,context):
        global _EDIT_DIALOG_ACTIVE
        _EDIT_DIALOG_ACTIVE=False


class WOTVFS_OT_Delete(bpy.types.Operator):
    bl_idname='wot_vfs.delete';bl_label='Delete from res_mods'
    bl_description='Delete selected loose res_mods file or folder only'
    @classmethod
    def poll(cls, context):
        return _DIALOG_ACTIVE and hasattr(context.window_manager, 'wot_vfs_browser')

    def invoke(self,context,event):
        global _MENU_OPEN
        _MENU_OPEN = False
        global _EDIT_DIALOG_ACTIVE
        item = _selected(_state(context))
        if not _DIALOG_ACTIVE or item is None or item.source != 'RES_MODS':
            return {'CANCELLED'}
        self._path = item.path
        self._session = _OPEN_SESSION_ID
        _EDIT_DIALOG_ACTIVE = True
        return context.window_manager.invoke_confirm(self,event)
    def cancel(self,context):
        global _EDIT_DIALOG_ACTIVE
        _EDIT_DIALOG_ACTIVE = False
    def execute(self,context):
        global _EDIT_DIALOG_ACTIVE
        _EDIT_DIALOG_ACTIVE = False
        try:
            if not _DIALOG_ACTIVE or getattr(self, '_session', None) != _OPEN_SESSION_ID:
                raise ValueError('Delete requires confirmation in the original WFS session')
            logical = self._path
            operations.delete_loose(_index(context),logical)
            _entries_refresh(context)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc));return {'CANCELLED'}


class WOTVFS_OT_Close(bpy.types.Operator):
    bl_idname = 'wot_vfs.close'
    bl_label = 'Close WoT File System'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        _store_current_folder(context, _state(context).folder)
        _request_close(context)
        return {'FINISHED'}


def _type_to_search_value(event, current):
    """Return edited text, or None if the key belongs to Blender/shortcuts.

    The event's Unicode payload is primary (supports Turkish and non-US
    keyboard layouts). Fallbacks cover numpad keys on Blender builds that
    don't populate event.unicode for every printable key. No polling loop.
    """
    if event.value != 'PRESS':
        return None
    if event.ctrl or event.alt or getattr(event, 'oskey', False):
        return None
    key = event.type
    if key == 'BACK_SPACE':
        return current[:-1]
    # Delete is the VFS delete shortcut; Enter runs global search; Esc,
    # F2, navigation arrows and all other special keys remain untouched.
    if key in {'RET', 'NUMPAD_ENTER', 'DEL', 'ESC', 'F2', 'TAB'}:
        return None
    letter = getattr(event, 'unicode', '') or ''
    if not letter:
        if len(key) == 1 and ('A' <= key <= 'Z' or '0' <= key <= '9'):
            letter = key if getattr(event, 'shift', False) else key.lower()
        elif key.startswith('NUMPAD_') and key[7:].isdigit():
            letter = key[7:]
        else:
            letter = {
                'SPACE': ' ', 'PERIOD': '.', 'COMMA': ',',
                'MINUS': '-', 'PLUS': '+', 'SLASH': '/',
                'SEMI_COLON': ';', 'QUOTE': "'", 'EQUAL': '=',
                'LEFT_BRACKET': '[', 'RIGHT_BRACKET': ']',
                'BACK_SLASH': chr(92), 'ACCENT_GRAVE': '`',
                'NUMPAD_PERIOD': '.', 'NUMPAD_SLASH': '/',
                'NUMPAD_ASTERIX': '*', 'NUMPAD_MINUS': '-',
                'NUMPAD_PLUS': '+',
            }.get(key, '')
    # Don't interpret control characters, dead-key composition steps, or
    # key-up events as search input. Blender supplies actual printable Unicode.
    if not letter or not letter.isprintable():
        return None
    return current + letter


class WOTVFS_OT_EventRouter(bpy.types.Operator):
    """Keyboard / direct right-click handling while the separate popup is shown."""
    bl_idname='wot_vfs.event_router'
    bl_label='WoT File System shortcuts'
    bl_options={'INTERNAL', 'MODAL_PRIORITY'}

    _timer = None
    _closed = True

    def invoke(self,context,event):
        global _ACTIVE_ROUTER
        self._session = _OPEN_SESSION_ID
        self._wm = context.window_manager
        self._window = context.window
        self._screen = context.window.screen.as_pointer()
        self._closed = False
        self._left_down = self._scroll_drag = self._right_down = False
        self._last_motion = 0.0
        self._native_row_click = None
        self._native_last_xy = None
        self._native_click_view = None
        self._activation_pending = False
        self._double_press = False
        self._blank_candidate = None
        self._list_anchor = None
        self._hwnd = _active_native_hwnd()
        self._last_bounds = None
        self._menu_anchor = None
        self._menu_opened = 0.0
        self._logged_error = False
        try:
            self._timer = self._wm.event_timer_add(0.04, window=self._window)
            context.window_manager.modal_handler_add(self)
            _ACTIVE_ROUTER = self
            return {'RUNNING_MODAL'}
        except Exception as exc:
            self._cleanup()
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}

    def _cleanup(self):
        global _ACTIVE_ROUTER
        if self._closed: return
        self._closed=True
        if self._timer is not None:
            try: self._wm.event_timer_remove(self._timer)
            except (ReferenceError, RuntimeError, AttributeError): pass
            self._timer=None
        if _ACTIVE_ROUTER is self: _ACTIVE_ROUTER=None

    def cancel(self,context):
        # Only the actual dialog's cancel/execute owns its UI state.
        self._cleanup()

    def _owner_valid(self):
        # Window-menu invocations can start in TOPBAR or a temporary region.
        # UI refresh also replaces temporary regions. Neither ends the dialog.
        try:
            pointer = self._window.as_pointer()
            return any(w.as_pointer() == pointer for w in self._wm.windows) and self._window.screen.as_pointer() == self._screen
        except (ReferenceError, RuntimeError, AttributeError):
            return False

    def modal(self,context,event):
        try:
            return self._modal_router(context,event)
        except Exception as exc:
            # A failed hit-test/redraw must not disable a live native dialog.
            if not self._logged_error:
                print('[WoT VFS] Input event failed:', repr(exc))
                self._logged_error = True
            if (_DIALOG_ACTIVE and self._session == _OPEN_SESSION_ID and
                    event.type == 'RIGHTMOUSE' and (self._right_down or _MENU_OPEN or _inside(self._last_bounds,event))):
                return {'RUNNING_MODAL'}
            return {'PASS_THROUGH'}

    def _modal_router(self,context,event):
        global _DIALOG_ACTIVE, _CLOSE_REQUESTED, _EDIT_DIALOG_ACTIVE, _POPUP_REGION, _MENU_REGION, _MENU_OPEN, _INDEX_REFRESH_PENDING
        if self._closed or self._session != _OPEN_SESSION_ID:
            self._cleanup()
            return {'FINISHED','PASS_THROUGH'}
        if not _DIALOG_ACTIVE or not self._owner_valid():
            _DIALOG_ACTIVE=False; _CLOSE_REQUESTED=True; _EDIT_DIALOG_ACTIVE=False
            _POPUP_REGION=None; _MENU_REGION=None; _MENU_OPEN=False
            self._cleanup()
            return {'FINISHED','PASS_THROUGH'}
        # This handler is registered in one window only. A different window
        # must never receive WFS keyboard/clipboard handling.
        try:
            if context.window is None or context.window.as_pointer() != self._window.as_pointer():
                return {'PASS_THROUGH'}
        except (ReferenceError, RuntimeError, AttributeError):
            return {'PASS_THROUGH'}
        now = time.monotonic()
        if _CLOSE_REQUESTED:
            # Allow the real native popup to process ESC. A queued key that
            # does not reach it must never leave the dialog disabled.
            if now < getattr(self, '_close_deadline', 0.0):
                return {'PASS_THROUGH'}
            _CLOSE_REQUESTED = False
        if event.type == 'TIMER':
            if getattr(event, 'timer', None) != self._timer:
                return {'PASS_THROUGH'}
            if self._left_down and self._scroll_drag and not _EDIT_DIALOG_ACTIVE and not _MENU_OPEN:
                # Only refresh the native list, never recreate its data here.
                _tag_popup_ui()
            elif _INDEX_REFRESH_PENDING and not self._left_down and not _EDIT_DIALOG_ACTIVE and not _MENU_OPEN:
                _INDEX_REFRESH_PENDING = False
                _entries_refresh(context)
            return {'PASS_THROUGH'}
        if event.type == 'WINDOW_DEACTIVATE':
            self._native_row_click = None
            self._native_last_xy = None
            self._double_press = False
            self._blank_candidate = None
            self._left_down = self._scroll_drag = self._right_down = False
            _MENU_OPEN = False
            _MENU_REGION = None
            return {'PASS_THROUGH'}
        bounds = _popup_bounds(_POPUP_REGION)
        if bounds:
            self._last_bounds = bounds
        else:
            bounds = self._last_bounds
        # The native dialog owns lifetime, not hit-test coordinates. On its
        # first frame or during rebuild, do not lose keyboard or right-click.
        inside = _inside(bounds,event) if bounds else True
        if _EDIT_DIALOG_ACTIVE:
            self._left_down = self._scroll_drag = self._right_down = False
            return {'PASS_THROUGH'}
        # An open WFS context menu must NEVER forward another RMB to Blender's
        # generic button menu. In particular its original RELEASE is not a
        # dismiss event. Left click / Escape are left to native menu handling.
        if _MENU_OPEN:
            menu_bounds = _popup_bounds(_MENU_REGION)
            if event.type == 'RIGHTMOUSE':
                self._right_down = False
                return {'RUNNING_MODAL'}
            if event.type in {'LEFTMOUSE','ESC','RET','NUMPAD_ENTER'}:
                if event.type != 'LEFTMOUSE' or event.value in {'RELEASE','CLICK'}:
                    _MENU_OPEN = False
                    _MENU_REGION = None
                return {'PASS_THROUGH'}
            if event.type in {'MOUSEMOVE','INBETWEEN_MOUSEMOVE'} and now-self._menu_opened > .18:
                # Native menus auto-dismiss when the pointer moves away.
                # Keep a margin for Blender's menu-movement tolerance.
                if menu_bounds:
                    x0,y0,x1,y1 = menu_bounds
                    away = not _inside((x0-24,y0-24,x1+24,y1+24),event)
                elif self._menu_anchor:
                    x,y = self._menu_anchor
                    away = abs(event.mouse_x-x)>360 or abs(event.mouse_y-y)>280
                else:
                    away = False
                if away:
                    _MENU_OPEN = False
                    _MENU_REGION = None
            return {'PASS_THROUGH'}
        if event.type == 'RIGHTMOUSE':
            self._native_row_click = None
            self._native_last_xy = None
            self._blank_candidate = None
            if event.value == 'PRESS':
                self._right_down = inside
                return {'RUNNING_MODAL'} if inside else {'PASS_THROUGH'}
            if self._right_down or inside:
                was_pressed = self._right_down
                self._right_down = False
                if was_pressed and inside and event.value in {'RELEASE','CLICK'}:
                    try:
                        clicked = getattr(context, 'wot_vfs_entry', None)
                        if clicked is not None:
                            for i, entry in enumerate(_state(context).entries):
                                if entry.as_pointer() == clicked.as_pointer():
                                    if entry.placeholder:
                                        _clear_selection(_state(context))
                                    else:
                                        _state(context).selected = i
                                    break
                    except (ReferenceError, RuntimeError, AttributeError):
                        pass
                    self._menu_anchor = (event.mouse_x,event.mouse_y)
                    self._menu_opened = now
                    _popup_actions(context)
                return {'RUNNING_MODAL'}
            return {'PASS_THROUGH'}
        if event.type == 'LEFTMOUSE':
            state = _state(context)
            click = (now,event.mouse_x,event.mouse_y)
            if event.value in {'PRESS','DOUBLE_CLICK'}:
                if self._double_press:
                    return {'RUNNING_MODAL'}
                self._native_row_click = click if inside else None
                self._left_down = inside
                self._last_motion = now
                scale = max(.75, float(context.preferences.system.ui_scale))
                visible_count = sum(not e.placeholder and (state.search_mode or not state.search_text or state.search_text.casefold() in e.name.casefold()) for e in state.entries)
                self._scroll_drag = bool(bounds and inside and visible_count > _LIST_ROWS and event.mouse_x >= bounds[2]-30*scale)
                self._blank_candidate = None
                if self._scroll_drag:
                    self._native_row_click = None
                    self._native_last_xy = None
                elif inside and not _blank_hit(context,state,self,event,bounds) and _same_row_double(state, self, click):
                    # Native LISTROW only handles PRESS; DOUBLE_CLICK need not
                    # change its RNA index. Consume second press and open once
                    # after the release so ESC cannot close an in-flight click.
                    self._double_press = True
                    self._native_row_click = None
                    self._double_view = _row_view_key(state)
                    self._double_click = click
                    return {'RUNNING_MODAL'}
                elif inside and _blank_hit(context,state,self,event,bounds):
                    self._blank_candidate = (click, _row_view_key(state))
            elif event.value == 'RELEASE':
                if self._double_press:
                    self._double_press = False
                    self._left_down = self._scroll_drag = False
                    entry = _selected(state)
                    if (entry and inside and self._double_view == _row_view_key(state)
                            and entry.path == _LAST_CLICK[0] and now-self._double_click[0] < .8
                            and abs(event.mouse_x-self._double_click[1]) <= 8
                            and abs(event.mouse_y-self._double_click[2]) <= 8):
                        _queue_row_open(context,state,entry,self)
                    return {'RUNNING_MODAL'}
                candidate = self._blank_candidate
                if candidate:
                    press, view = candidate
                    if (inside and view == _row_view_key(state) and
                            abs(event.mouse_x-press[1]) <= 6 and abs(event.mouse_y-press[2]) <= 6 and
                            _blank_hit(context,state,self,event,bounds)):
                        # Defer until Blender has processed the release/CLICK.
                        # A native row selection cancels this exact ticket.
                        session, window = self._session, self._window
                        def clear_after_native_click():
                            if (not _DIALOG_ACTIVE or _CLOSE_REQUESTED or session != _OPEN_SESSION_ID or
                                    _ACTIVE_ROUTER is not self or self._blank_candidate is not candidate):
                                return None
                            self._blank_candidate = None
                            self._native_row_click = None
                            try:
                                with bpy.context.temp_override(window=window):
                                    active = _state(bpy.context)
                                    if _row_view_key(active) == view:
                                        _clear_selection(active)
                                        _redraw(bpy.context)
                            except (ReferenceError, RuntimeError, AttributeError):
                                pass
                            return None
                        bpy.app.timers.register(clear_after_native_click,first_interval=.025)
                    else:
                        self._blank_candidate = None
                if self._scroll_drag:
                    _redraw(context)
                self._left_down = self._scroll_drag = False
            return {'PASS_THROUGH'}
        if event.type in {'MOUSEMOVE','INBETWEEN_MOUSEMOVE'}:
            if self._native_row_click is not None and (abs(event.mouse_x-self._native_row_click[1]) > 8 or abs(event.mouse_y-self._native_row_click[2]) > 8):
                self._native_row_click = None
            if self._native_last_xy is not None and (abs(event.mouse_x-self._native_last_xy[0]) > 8 or abs(event.mouse_y-self._native_last_xy[1]) > 8):
                self._native_last_xy = None
            if self._left_down and self._scroll_drag:
                self._last_motion = now
                _redraw(context)
            return {'PASS_THROUGH'}
        if event.type in {'WHEELUPMOUSE','WHEELDOWNMOUSE','TRACKPADPAN'}:
            self._native_row_click = None
            self._native_last_xy = None
            self._blank_candidate = None
            if inside:
                _redraw(context)
            return {'PASS_THROUGH'}
        self._native_row_click = None
        # Native archive dropdowns keep their own keyboard focus. Do not use
        # a foreign/transient popup as a blanket gate for the whole browser.
        try:
            child = getattr(context,'region_popup',None)
            if (child is not None and _POPUP_REGION is not None and
                    child.as_pointer()!=_POPUP_REGION.as_pointer() and
                    _inside(_popup_bounds(child),event)):
                return {'PASS_THROUGH'}
        except (ReferenceError, RuntimeError, AttributeError):
            pass
        # Typing is keyboard-first, independent of pointer location and of
        # native UIList filter disclosure. No hover/focus requirement.
        try:
            prop = getattr(context, 'button_prop', None)
            focused = getattr(prop, 'identifier', '') if prop is not None else ''
        except (ReferenceError, RuntimeError, AttributeError):
            focused = ''
        if focused in {'filename','search_text','directory_name','new_name'}:
            return {'PASS_THROUGH'}
        if event.type == 'ESC':
            # Do not consume ESC: the Blender-owned popup must dismiss itself.
            return {'PASS_THROUGH'}
        if event.value != 'PRESS':
            return {'PASS_THROUGH'}
        state = _state(context)
        try:
            if event.type in {'RET','NUMPAD_ENTER'} and not (event.ctrl or event.alt or getattr(event, 'oskey', False)):
                if state.search_text.strip():
                    _start_global_search(context)
                    return {'RUNNING_MODAL'}
                return {'PASS_THROUGH'}
            if event.type == 'DEL' and not (event.ctrl or event.alt):
                selected = _selected(state)
                if selected and selected.source == 'RES_MODS' and not getattr(event,'is_repeat',False):
                    bpy.ops.wot_vfs.delete('INVOKE_DEFAULT')
                return {'RUNNING_MODAL'}
            if event.type == 'F2' and not (event.ctrl or event.alt):
                if _selected(state) and not getattr(event,'is_repeat',False):
                    bpy.ops.wot_vfs.rename('INVOKE_DEFAULT')
                return {'RUNNING_MODAL'}
            if event.ctrl and not event.alt and event.type in {'C','X','V'}:
                if getattr(event,'is_repeat',False):
                    return {'RUNNING_MODAL'}
                selected = _selected(state)
                if event.type == 'C' and selected:
                    bpy.ops.wot_vfs.copy('EXEC_DEFAULT',cut=False)
                elif event.type == 'X' and selected and selected.source == 'RES_MODS':
                    bpy.ops.wot_vfs.copy('EXEC_DEFAULT',cut=True)
                elif event.type == 'V' and not state.search_mode:
                    bpy.ops.wot_vfs.paste('EXEC_DEFAULT')
                return {'RUNNING_MODAL'}
            updated = _type_to_search_value(event,state.search_text)
            if updated is not None:
                if updated != state.search_text:
                    if state.search_mode:
                        state.search_mode=False
                        state.search_query=''
                        _clear_selection(state)
                        _entries_refresh(context)
                        if state.target=='EXPLORER':
                            _remember_ui(context,'explorer_last_search_mode','0')
                    state.search_text=updated
                return {'RUNNING_MODAL'}
        except Exception as exc:
            self.report({'ERROR'},str(exc))
            return {'RUNNING_MODAL'}
        return {'PASS_THROUGH'}


class WOTVFS_OT_Open(bpy.types.Operator):
    """Only a helper popup; native Import/Export operator retains all its options."""
    bl_idname='wot_vfs.open';bl_label='WoT File System';bl_options={'INTERNAL'}
    purpose: EnumProperty(items=(('RESOURCE','Resource path',''),('IMPORT','Import',''),('EXPORT','Export','')))
    target: EnumProperty(items=(('NONE','None',''),('TEXTURE','Imported Path',''),('OBJECT','Object path',''),('FILE_BROWSER','Native File Browser',''),('EXPLORER','Standalone explorer','')))
    material_name: StringProperty(options={'HIDDEN'})
    prop_name: StringProperty(options={'HIDDEN'})
    object_name: StringProperty(options={'HIDDEN'})
    attr_name: StringProperty(options={'HIDDEN'})
    filter_kind: EnumProperty(items=[(k,k.title(),'') for k in FILTER_TYPES],default='ANY')
    choose_directory: BoolProperty(default=False)
    initial: StringProperty(options={'HIDDEN'})

    def invoke(self,context,event):
        global _DIALOG_ACTIVE, _CLOSE_REQUESTED, _OPEN_SESSION_ID, _EDIT_DIALOG_ACTIVE, _POPUP_REGION, _MENU_REGION, _MENU_OPEN, _NATIVE_OWNER, _PENDING_NATIVE, _LIST_ROWS, _INDEX_REFRESH_PENDING, _ROWS_SIGNATURE
        if _DIALOG_ACTIVE: return {'CANCELLED'}
        _MENU_REGION = None
        _MENU_OPEN = False
        _PENDING_NATIVE = None
        _NATIVE_OWNER = None
        _ROWS_SIGNATURE = None
        _INDEX_REFRESH_PENDING = False
        if context.window is None:
            return {'CANCELLED'}
        ui_scale = max(.75, float(context.preferences.system.ui_scale))
        width = min(960, max(280, int(context.window.width / ui_scale - 64)))
        _LIST_ROWS = max(3, min(15, int((context.window.height / ui_scale - 300) / 24)))
        if self.target == 'FILE_BROWSER':
            area = context.area
            if area is None or area.type != 'FILE_BROWSER':
                self.report({'ERROR'}, 'Open WFS from the original File Browser')
                return {'CANCELLED'}
            native_op = getattr(area.spaces.active, 'active_operator', None)
            _NATIVE_OWNER = (context.window, area, native_op.as_pointer() if native_op else None)
        try:
            # A new dialog must not retain a region owned by the last one.
            _POPUP_REGION = None
            _EDIT_DIALOG_ACTIVE = False
            index = start_indexing(context)
            if _CLIPBOARD and clipboard.available() and clipboard.sequence()!=_CLIPBOARD[2]:
                _clear_clipboard_stage()
            state = _state(context)
            # The last visited VIRTUAL directory overrides the last selected
            # import filename. Works after Cancel/outside click and across restarts.
            saved_folder = index.setting('last_visited_folder', '')
            if index.setting('last_visited_folder_set') == '1' and index.is_directory(saved_folder):
                initial_folder = saved_folder
            else:
                initial = self.initial
                if self.target == 'TEXTURE':
                    material=bpy.data.materials.get(self.material_name)
                    if material:
                        for prop in material.wot_visual_properties:
                            if prop.property_name==self.prop_name and prop.prop_type=='TEXTURE':
                                initial = str(prop.imported_path or '')
                                break
                elif self.target == 'OBJECT':
                    obj=bpy.data.objects.get(self.object_name)
                    if obj:
                        key=self.attr_name[1:-1].strip('"\'') if self.attr_name.startswith('[') else self.attr_name
                        initial=str(obj.get(key,'') if self.attr_name.startswith('[') else getattr(obj,key,'') or '')
                elif self.target == 'FILE_BROWSER':
                    fileop=getattr(context.space_data,'active_operator',None)
                    native=str(getattr(fileop,'filepath','') or '')
                    pending=import_session.stage_for_path(native)
                    if pending:
                        initial=pending[1]
                    else:
                        try:
                            absolute=os.path.abspath(native)
                            root=os.path.abspath(index.resmods_root)
                            if os.path.commonpath((absolute,root))==root:
                                initial=os.path.relpath(absolute,root).replace(os.sep,'/')
                        except Exception:
                            pass
                try:
                    initial=normal_path(initial)
                except ValueError:
                    initial=''
                initial_folder=initial if self.choose_directory and index.is_directory(initial) else initial.rpartition('/')[0]
                if not index.is_directory(initial_folder):
                    initial_folder=''
            _restore_ui(context,state)
            last_view = index.setting('ui_view_scope','GLOBAL')
            state.view_scope = last_view if last_view in ('GLOBAL','RES_MODS','WOTMOD') else 'GLOBAL'
            selected_mod = index.setting('ui_wotmod_archive','__CHOOSE__')
            state.wotmod_archive = selected_mod if selected_mod in index.wotmod_archives() else '__CHOOSE__'
            if not index.is_directory_view(initial_folder,state.view_scope,state.wotmod_archive):
                initial_folder = ''
            state.search_mode=False
            state.search_text=''
            state.search_query=''
            state.folder=initial_folder
            state.filename=''
            state.filter_kind='ANY' if self.target=='EXPLORER' else self.filter_kind
            state.selected=-1
            for key in ('purpose','target','material_name','prop_name','object_name','attr_name','choose_directory'):
                setattr(state,key,getattr(self,key))
            if self.target == 'EXPLORER' and index.setting('ui_explorer_last_search_mode', '0') == '1':
                saved_query = index.setting('ui_explorer_last_search_query', '')
                if saved_query:
                    state.search_mode = True
                    state.search_text = saved_query
                    state.search_query = saved_query
            _entries_refresh(context)
            global _LAST_CLICK
            _LAST_CLICK=('',0.0)
            _DIALOG_ACTIVE=True
            _CLOSE_REQUESTED=False
            _OPEN_SESSION_ID += 1
            self._session = _OPEN_SESSION_ID
            # Keep the caller's original native Import/Export controls.
            result=context.window_manager.invoke_props_dialog(self,width=width,title='WoT File System')
            if 'RUNNING_MODAL' not in result:
                _DIALOG_ACTIVE=False
                return result
            # Blender's popup operator and a keyboard/mouse modal handler cannot
            # reliably be the SAME operator. A second lightweight router runs
            # while the popup exists and forwards everything else to Blender.
            try:
                bpy.ops.wot_vfs.event_router('INVOKE_DEFAULT')
            except Exception as exc:
                print('[WoT VFS] Shortcut router unavailable:',exc)
            return result
        except Exception as exc:
            _DIALOG_ACTIVE=False
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}

    def draw(self,context):
        global _POPUP_REGION
        # Capture the real popup region here as well as in draw_filter(); the
        # keyboard modal handler otherwise has only the underlying AREA.
        try:
            popup = getattr(context, 'region_popup', None)
            if popup is None and getattr(getattr(context,'region',None),'type',None)=='TEMPORARY':
                popup = context.region
            if popup is not None:
                _POPUP_REGION = popup
        except (ReferenceError, RuntimeError, AttributeError):
            pass
        layout=self.layout
        state=_state(context)
        # Native OK/Cancel footer is the sole dialog lifetime owner.
        header=layout.row(align=True)
        # Keep the title and diagnostic checkbox compact; otherwise a Blender
        # label/prop can expand to consume the space reserved for Select WotMod.
        title_part = header.row(align=True)
        title_part.ui_units_x = 11.0
        title_part.label(text='WoT File System', icon='FILE_FOLDER')
        show_part = header.row(align=True)
        show_part.ui_units_x = 13.0
        show_part.prop(state, 'show_all', text='Show All Files')
        # A chosen .wotmod remains on this same row without covering the flag.
        if state.view_scope == 'WOTMOD':
            archive_part = header.row(align=True)
            archive_part.ui_units_x = 18.0
            archive_part.prop(state, 'wotmod_archive', text='')
        box=layout.box()
        row=box.row(align=True)
        row.operator('wot_vfs.up',text='',icon='BACK')
        row.label(text=('search: '+state.search_query) if state.search_mode else ('/'+state.folder))
        if state.search_mode:
            row.operator('wot_vfs.exit_search',text='',icon='X')
        row.operator('wot_vfs.refresh',text='',icon='FILE_REFRESH')
        # Compact 3-button control, with explicit labels and a FIXED width.
        # EnumProperty(expand=True) used to stretch over the whole toolbar;
        # these buttons instead change the same persisted state property.
        scope_buttons = row.row(align=True)
        scope_buttons.ui_units_x = 10.5
        scope_buttons.alignment = 'RIGHT'
        for scope, title in (('GLOBAL', 'All'), ('RES_MODS', 'Rmod'), ('WOTMOD', 'Wmod')):
            button = scope_buttons.operator(
                'wot_vfs.set_view', text=title, translate=False,
                depress=(state.view_scope == scope))
            button.scope = scope
        # Original keyboard-first search lives in UIList.draw_filter.
        # The list has a scrollbar (and edge padding). Reserve that space
        # in the header rather than pretending it is the same full width.
        hdr=box.row(align=True)
        hdr_left=hdr.split(factor=.975,align=True)
        header_body=hdr_left.row(align=True)
        hdr_left.row(align=True).label(text='')
        _draw_columns(header_body,state,(),header=True)
        box.template_list('WOTVFS_UL_files','vfs',state,'entries',state,'selected',rows=_LIST_ROWS,maxrows=_LIST_ROWS)
        if state.search_mode and _SEARCH_TRUNCATED:
            box.label(text='First 1200 matches; use a longer query',icon='INFO')
        if self.target not in ('FILE_BROWSER','EXPLORER') and not self.choose_directory:
            box.prop(state,'filename',text='Resource file')
        if (self.choose_directory or (self.target=='FILE_BROWSER' and self.purpose=='EXPORT')) and not state.search_mode:
            row=box.row(align=True)
            row.operator('wot_vfs.accept',text='Use current folder',icon='CHECKMARK')
        if _SCAN_TIMER_ACTIVE:
            layout.label(text='Building index: %d / %d archives'%(_SCAN_DONE,_SCAN_TOTAL),icon='TIME')
        if _SCAN_ERRORS:
            layout.label(text='%d archive warning(s); see console'%len(_SCAN_ERRORS),icon='ERROR')

    def execute(self,context):
        if not _CLOSE_REQUESTED:
            try:
                state = _state(context)
                entry = _selected(state)
                if self.target == 'EXPLORER':
                    if entry and not entry.is_dir:
                        _open_explorer_resource(context, state, entry, self.report, request_close=False)
                    elif entry and entry.is_dir:
                        # Standalone explorer has no external path recipient.
                        # Remember the requested directory for next opening.
                        _visit(context, entry.path)
                elif self.target in {'FILE_BROWSER','TEXTURE','OBJECT','NONE'}:
                    _apply_selection(context, state, explicit_file=bool(entry and not entry.is_dir))
            except Exception as exc:
                self.report({'ERROR'}, str(exc))
                self.cancel(context)
                return {'CANCELLED'}
        self.cancel(context)
        return {'FINISHED'}

    def cancel(self,context):
        global _DIALOG_ACTIVE, _EDIT_DIALOG_ACTIVE, _CLOSE_REQUESTED, _POPUP_REGION, _MENU_REGION, _MENU_OPEN, _NATIVE_OWNER, _PENDING_NATIVE, _INDEX_REFRESH_PENDING
        if getattr(self,'_session',_OPEN_SESSION_ID) != _OPEN_SESSION_ID:
            return
        _DIALOG_ACTIVE=False
        _CLOSE_REQUESTED=True
        _EDIT_DIALOG_ACTIVE=False
        _POPUP_REGION=None
        _MENU_REGION=None
        _MENU_OPEN=False
        _NATIVE_OWNER=None
        _PENDING_NATIVE=None
        _INDEX_REFRESH_PENDING=False
        try:
            if bpy.app.timers.is_registered(_deferred_keyboard_redraw):
                bpy.app.timers.unregister(_deferred_keyboard_redraw)
            global _REDRAW_TIMER_PENDING
            _REDRAW_TIMER_PENDING = False
            _store_current_folder(context,_state(context).folder)
            _save_widths_now()
        except (ReferenceError, RuntimeError, AttributeError):
            pass


def _filebrowser_native_operator(context):
    """Return the native File Browser's operator when Blender exposes it."""
    space = getattr(context, 'space_data', None)
    if space is None or getattr(space, 'type', None) != 'FILE_BROWSER':
        return None
    try:
        op = getattr(space, 'active_operator', None)
        if op is None:
            op = getattr(space, 'operator', None)
        return op
    except (AttributeError, ReferenceError, RuntimeError):
        return None


def _native_filebrowser_picker_spec(context):
    """Show the button even when 4.3 hides the file operator's RNA identity.

    Never guess that an unknown operator is a model/prefab/texture importer:
    unknown operators use the unfiltered RESOURCE picker. Recognised
    operators keep the exact existing filters from picker_specs.py.
    """
    op = _filebrowser_native_operator(context)
    if op is not None:
        try:
            spec = native_picker_spec(op)
            if spec is not None:
                return spec
        except (AttributeError, ReferenceError, RuntimeError, TypeError):
            pass
        # All "SET FROM BLENDER" markers mean an output DIRECTORY, including
        # when the operator's RNA name is unavailable in a modal file picker.
        try:
            from .picker_specs import is_set_from_blender
            if any(is_set_from_blender(getattr(op, key, ''))
                   for key in ('filename', 'filepath')):
                return ('EXPORT', 'ANY', True)
        except (AttributeError, ReferenceError, RuntimeError, TypeError):
            pass
    return ('RESOURCE', 'ANY', False)


def _draw_filebrowser_button(self, context):
    """Draw in the always-present directory/path panel, NOT the modal header.

    Blender's modal Import/Export selector can hide FILEBROWSER_HT_header and
    the operator-options sidebar. FILEBROWSER_PT_directory_path stays visible
    alongside the native directory input. Never suppress this button merely
    because active_operator is not exposed to Python in a specific build.
    """
    space = getattr(context, 'space_data', None)
    if space is None or getattr(space, 'type', None) != 'FILE_BROWSER':
        return
    try:
        if getattr(space, 'browse_mode', 'FILES') != 'FILES':
            return  # Asset browser is not a WoT resource picker.
    except (AttributeError, ReferenceError, RuntimeError):
        return
    mode, kind, folder_only = _native_filebrowser_picker_spec(context)
    row = self.layout.row(align=True)
    row.operator_context = 'INVOKE_DEFAULT'
    button = row.operator('wot_vfs.open', text='WoT File System', icon='FILE_FOLDER')
    button.target = 'FILE_BROWSER'
    button.purpose = mode
    button.filter_kind = kind
    button.choose_directory = folder_only


class WOTVFS_PT_FileBrowser(bpy.types.Panel):
    bl_label='WoT File System'
    bl_space_type='FILE_BROWSER'
    bl_region_type='TOOL_PROPS'
    bl_options={'HIDE_HEADER'}

    @classmethod
    def poll(cls, context):
        space = getattr(context, 'space_data', None)
        if space is None:
            return False
        return native_picker_spec(getattr(space, 'active_operator', None)) is not None

    def draw(self, context):
        # Explicitly map the *actual file operator* and not incidental words
        # in its id.  E.g. wot_prefab.add_dynamic_model is a MODEL import,
        # whereas import_scene.wot_prefab is a PREFAB import.
        spec = native_picker_spec(context.space_data.active_operator)
        if spec is None:
            return
        mode, kind, folder_only = spec
        button = self.layout.operator('wot_vfs.open', text='WoT File System', icon='FILE_FOLDER')
        button.target = 'FILE_BROWSER'
        button.purpose = mode
        button.filter_kind = kind
        button.choose_directory = folder_only




_EXPLORER_OPEN_PENDING = False


class WOTVFS_OT_OpenExplorer(bpy.types.Operator):
    """Open explorer from a stable editor context, after the Window menu closes."""
    bl_idname = 'wot_vfs.open_explorer'
    bl_label = 'WoT File Explorer'
    bl_description = 'Open the standalone WoT virtual file explorer'

    def execute(self, context):
        global _EXPLORER_OPEN_PENDING
        if _DIALOG_ACTIVE or _EXPLORER_OPEN_PENDING or context.window is None:
            return {'CANCELLED'}
        window = context.window
        session = _OPEN_SESSION_ID
        _EXPLORER_OPEN_PENDING = True
        def open_after_menu():
            global _EXPLORER_OPEN_PENDING
            _EXPLORER_OPEN_PENDING = False
            if _DIALOG_ACTIVE or session != _OPEN_SESSION_ID:
                return None
            try:
                pointer = window.as_pointer()
                if not any(w.as_pointer()==pointer for w in bpy.context.window_manager.windows):
                    return None
                areas = [a for a in window.screen.areas if a.type not in {'TOPBAR','STATUSBAR'}]
                areas.sort(key=lambda a: (a.type=='VIEW_3D',a.width*a.height),reverse=True)
                for area in areas:
                    region = next((r for r in area.regions if r.type=='WINDOW'),None)
                    if region is not None:
                        with bpy.context.temp_override(window=window,area=area,region=region):
                            bpy.ops.wot_vfs.open('INVOKE_DEFAULT',target='EXPLORER')
                        break
            except Exception as exc:
                print('[WoT VFS] Explorer open failed:', repr(exc))
            return None
        try:
            bpy.app.timers.register(open_after_menu,first_interval=.04)
        except Exception:
            _EXPLORER_OPEN_PENDING = False
            raise
        return {'FINISHED'}

    def invoke(self, context, event):
        return self.execute(context)


def _register_explorer_shortcut():
    """Use Blender's add-on keyconfig, never overwrite the user's keymaps."""
    if _ADDON_KEYMAPS:
        return
    wm = getattr(bpy.context, 'window_manager', None)
    kc = getattr(getattr(wm, 'keyconfigs', None), 'addon', None)
    if kc is None:
        return  # Background mode can have no keyboard configuration.
    km = kc.keymaps.new(name='Window', space_type='EMPTY', region_type='WINDOW')
    kmi = km.keymap_items.new('wot_vfs.open_explorer', 'E', 'PRESS',
                            ctrl=True, alt=True, shift=True)
    _ADDON_KEYMAPS.append((km, kmi))


def _unregister_explorer_shortcut():
    for km, kmi in _ADDON_KEYMAPS:
        try:
            km.keymap_items.remove(kmi)
        except (ReferenceError, RuntimeError, ValueError):
            pass
    _ADDON_KEYMAPS.clear()


def draw_explorer_shortcut_preferences(layout, context):
    """Expose the actual editable Blender keymap in the add-on Preferences."""
    layout.label(text='WoT File Explorer:', icon='FILE_FOLDER')
    wm = context.window_manager
    configurations = getattr(wm, 'keyconfigs', None)
    if configurations is None:
        layout.label(text='Keymaps are not available in background mode', icon='INFO')
        return

    # The user keyconfig reflects saved user overrides. The add-on keyconfig
    # supplies the new default until Blender creates the user-facing entry.
    for kc in (configurations.user, configurations.addon):
        if kc is None:
            continue
        km = kc.keymaps.get('Window')
        if km is None:
            continue
        for kmi in km.keymap_items:
            if kmi.idname == 'wot_vfs.open_explorer':
                try:
                    import rna_keymap_ui
                    col = layout.column(align=True)
                    col.context_pointer_set('keymap', km)
                    rna_keymap_ui.draw_kmi([], kc, km, kmi, col, 0)
                except Exception:
                    layout.label(text='Shortcut: Ctrl+Alt+Shift+E (edit in Keymap Preferences)')
                return
    layout.label(text='Edit or restore it in Preferences > Keymap > Window', icon='INFO')

CLASSES=(WOTVFS_Entry,WOTVFS_State,WOTVFS_UL_Files,WOTVFS_OT_Sort,
         WOTVFS_OT_Search,WOTVFS_OT_ExitSearch,WOTVFS_OT_Up,
         WOTVFS_OT_EntryActivate,WOTVFS_OT_Accept,WOTVFS_OT_Refresh,
         WOTVFS_OT_SetView,WOTVFS_OT_CreateFolder,WOTVFS_MT_Context,WOTVFS_OT_EntryActions,WOTVFS_OT_ExportToResmods,
         WOTVFS_OT_Copy,WOTVFS_OT_Paste,WOTVFS_OT_Rename,WOTVFS_OT_Delete,
         WOTVFS_OT_Close,WOTVFS_OT_MenuGuard,WOTVFS_OT_EventRouter,WOTVFS_OT_Open,
         WOTVFS_OT_OpenExplorer)


def _window_menu(self, context):
    self.layout.operator_context = 'INVOKE_DEFAULT'
    self.layout.operator('wot_vfs.open_explorer',text='WoT File Explorer',icon='FILE_FOLDER')
    self.layout.operator('wot_vfs.pyc_setup', text='WoT PYC Tools Setup', icon='PREFERENCES')


def install_import_hooks(package):
    import_session.wrap_file_operators(package)


def register():
    for cls in CLASSES:bpy.utils.register_class(cls)
    _register_explorer_shortcut()
    bpy.types.WindowManager.wot_vfs_browser=PointerProperty(type=WOTVFS_State)
    pyc_editor.register()
    editor.register()
    image_editor.register()
    path_picker.register()
    # The modal native file selector hides its HEADER and often hides its
    # TOOL_PROPS region. Its directory/path panel is displayed in both cases.
    file_path_panel = getattr(bpy.types, 'FILEBROWSER_PT_directory_path', None)
    if file_path_panel is not None:
        file_path_panel.prepend(_draw_filebrowser_button)
    window_menu = getattr(bpy.types, 'TOPBAR_MT_window', None)
    if window_menu is not None:
        window_menu.append(_window_menu)


def unregister():
    global _CATALOG,_SCAN_TIMER_ACTIVE,_DIALOG_ACTIVE,_CLOSE_REQUESTED,_EDIT_DIALOG_ACTIVE,_POPUP_REGION,_REDRAW_TIMER_PENDING,_OPEN_SESSION_ID
    global _EXPLORER_OPEN_PENDING
    _EXPLORER_OPEN_PENDING = False
    _OPEN_SESSION_ID += 1
    _DIALOG_ACTIVE=False; _CLOSE_REQUESTED=True; _EDIT_DIALOG_ACTIVE=False; _POPUP_REGION=None
    if _ACTIVE_ROUTER is not None: _ACTIVE_ROUTER._cleanup()
    if bpy.app.timers.is_registered(_deferred_keyboard_redraw):
        bpy.app.timers.unregister(_deferred_keyboard_redraw)
    _REDRAW_TIMER_PENDING=False
    _unregister_explorer_shortcut()
    window_menu = getattr(bpy.types, 'TOPBAR_MT_window', None)
    if window_menu is not None:
        try:window_menu.remove(_window_menu)
        except Exception:pass
    file_path_panel = getattr(bpy.types, 'FILEBROWSER_PT_directory_path', None)
    if file_path_panel is not None:
        try:
            file_path_panel.remove(_draw_filebrowser_button)
        except Exception:
            pass
    # Also detach the old header callback if this module was hot-reloaded.
    old_header = getattr(bpy.types, 'FILEBROWSER_HT_header', None)
    if old_header is not None:
        try:
            old_header.remove(_draw_filebrowser_button)
        except Exception:
            pass
    path_picker.unregister()
    image_editor.unregister()
    editor.unregister()
    pyc_editor.unregister()
    _DIALOG_ACTIVE=False
    _save_widths_now()
    if hasattr(bpy.types.WindowManager,'wot_vfs_browser'):
        del bpy.types.WindowManager.wot_vfs_browser
    if bpy.app.timers.is_registered(_index_tick):
        bpy.app.timers.unregister(_index_tick)
    _SCAN_TIMER_ACTIVE=False
    _SCAN_QUEUE.clear()
    _save_widths_now()
    if bpy.app.timers.is_registered(_save_widths_debounced):
        bpy.app.timers.unregister(_save_widths_debounced)
    import_session.cleanup_pending()
    import_session.cleanup_folder_pickers()
    _clear_clipboard_stage()
    if _CATALOG:
        _CATALOG.close();_CATALOG=None
    for cls in reversed(CLASSES):bpy.utils.unregister_class(cls)
