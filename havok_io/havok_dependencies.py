"""Optional Havok compiler dependencies and consent-based Blender installer."""
import importlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import textwrap
import uuid

import bpy


def dependency_path():
    base = os.environ.get('LOCALAPPDATA') if os.name == 'nt' else None
    return Path(base or str(Path.home() / '.local' / 'share')) / 'ARES' / 'HavokPython' / ('py%d%d' % sys.version_info[:2])


def configure():
    # Preserve compatibility with the older external CMD installer. A new,
    # verified installation lives in a separate directory (DLL-safe on Windows).
    root = dependency_path()
    candidates = [root]
    try:
        token = (root / 'active-install.txt').read_text(encoding='ascii').strip()
        if re.fullmatch(r'[0-9a-f]{32}', token):
            candidates.append(root / 'installs' / token)
    except (OSError, UnicodeError):
        pass
    for candidate in candidates:
        path = str(candidate)
        if candidate.is_dir() and path not in sys.path:
            sys.path.insert(0, path)
    importlib.invalidate_caches()


class DependencyError(RuntimeError):
    pass


_registered = False
_dialog_open = False
_prompt_reason = ''
_process = None
_log_path = None
_status = ''
_restart_required = False


def _probe():
    configure()
    import numpy
    from scipy.spatial import ConvexHull
    from scipy.spatial.transform import Rotation


def require():
    """Guard every dependency-backed path before calling the native compiler."""
    try:
        _probe()
    except (ImportError, OSError, ValueError, RuntimeError, AttributeError) as exc:
        if _restart_required:
            raise DependencyError('Havok dependencies installed. Save your work, restart Blender, then retry.') from exc
        if _process is not None:
            raise DependencyError('Havok dependencies are being installed. Wait for the result, then retry.') from exc
        _schedule_prompt(str(exc))
        raise DependencyError('Havok compiler dependencies unavailable: ' + str(exc) +
                              '. Use the installation dialog or Add-on Preferences > Havok Dependencies.') from exc


def _schedule_prompt(reason):
    global _prompt_reason
    if not _registered or bpy.app.background or _dialog_open:
        return
    _prompt_reason = reason
    # ImportHelper executes inside the file browser. Wait until it closes
    # before showing a dialog in a regular Blender window.
    if not bpy.app.timers.is_registered(_show_prompt):
        bpy.app.timers.register(_show_prompt, first_interval=0.2)


def _window_context():
    wm = getattr(bpy.context, 'window_manager', None)
    if wm is None:
        return None
    windows = list(wm.windows)
    current = getattr(bpy.context, 'window', None)
    if current in windows:
        windows.remove(current)
        windows.insert(0, current)
    for window in windows:
        screen = window.screen
        if screen is None or all(a.type == 'FILE_BROWSER' for a in screen.areas):
            continue
        area = next((a for a in screen.areas if a.type == 'VIEW_3D'), None)
        if area is None:
            area = next((a for a in screen.areas if a.type != 'FILE_BROWSER' and
                         any(r.type == 'WINDOW' for r in a.regions)), None)
        if area is None:
            continue
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        if region is not None:
            return dict(window=window, area=area, region=region)
    return None


def _show_prompt():
    if not _registered or _dialog_open or _process is not None:
        return None
    context = _window_context()
    if context is None:
        return 0.3
    try:
        with bpy.context.temp_override(**context):
            bpy.ops.wot_havok.install_dependencies('INVOKE_DEFAULT')
    except Exception as exc:
        print('[Havok dependencies] Could not open the install dialog:', exc)
    return None


def _notify(title, lines, icon='INFO'):
    print('[Havok dependencies]', title, ' | '.join(lines))
    if bpy.app.background or not _registered:
        return
    context = _window_context()
    if context is None:
        return
    def draw(menu, _context):
        for line in lines:
            for part in textwrap.wrap(line, width=75) or ['']:
                menu.layout.label(text=part)
    try:
        with bpy.context.temp_override(**context):
            bpy.context.window_manager.popup_menu(draw, title=title, icon=icon)
    except Exception as exc:
        print('[Havok dependencies] Notification unavailable:', exc)


def _blender_python():
    # In official Windows Blender builds sys.executable may be blender.exe.
    # Do not pass -m pip to that executable or use a random system Python.
    candidates = [Path(sys.executable)]
    for prefix in (sys.prefix, sys.base_prefix):
        for name in ('python.exe', 'python3.exe', 'python3', 'python',
                     'python%d.%d' % sys.version_info[:2]):
            candidates.extend((Path(prefix) / 'bin' / name, Path(prefix) / name))
    for path in candidates:
        if path.name.lower().startswith('python') and path.is_file():
            return str(path)
    raise RuntimeError('Blender Python executable not found in its installation.')


def _online_allowed():
    return bool(getattr(bpy.app, 'online_access', True))


def _options():
    version = ''
    parent = ''
    try:
        import numpy
        version = str(numpy.__version__)
        numpy_parent = Path(numpy.__file__).resolve().parent.parent
        # Do not depend on an earlier ARES installation that may be damaged.
        if not numpy_parent.is_relative_to(dependency_path().resolve()):
            parent = str(numpy_parent)
    except (ImportError, OSError, ValueError, RuntimeError, AttributeError, TypeError):
        pass
    return dict(target=str(dependency_path()), python_version=list(sys.version_info[:2]),
                pointer_size=struct.calcsize('P'), numpy_version=version, numpy_parent=parent)


def _redraw():
    wm = getattr(bpy.context, 'window_manager', None)
    if wm:
        for window in wm.windows:
            if window.screen:
                for area in window.screen.areas:
                    area.tag_redraw()


def _finish_install():
    global _process, _status, _restart_required
    if _process is None:
        return None
    if _process.poll() is None:
        return 0.5
    code = _process.returncode
    _process = None
    log = str(_log_path)
    if code != 0:
        _status = 'Installation failed. Retry or see the log.'
        _notify('Havok installation failed', [
            'No unverified dependency installation was activated.',
            'Check the connection, Python wheel compatibility and the log:',
            log], 'ERROR')
    else:
        # Do not unload/reload compiled modules already present in Blender.
        # A completely missing SciPy can normally be activated immediately.
        already_loaded = any(k == 'scipy' or k.startswith('scipy.') for k in sys.modules)
        try:
            if already_loaded:
                raise RuntimeError('SciPy was already imported; restart to replace it safely.')
            _probe()
        except Exception:
            _restart_required = True
            _status = 'Installed and verified. Restart Blender.'
            _notify('Havok dependencies installed', [
                'NumPy / SciPy passed validation in Blender Python.',
                'Save your work and restart Blender, then retry the previous operation.'])
        else:
            _status = 'Dependencies installed and ready.'
            _notify('Havok dependencies installed', [
                'NumPy / SciPy are ready. Retry the previous import or export.'], 'CHECKMARK')
    _redraw()
    return None


class WOT_HAVOK_OT_install_dependencies(bpy.types.Operator):
    bl_idname = 'wot_havok.install_dependencies'
    bl_label = 'Install Havok Dependencies'
    bl_description = 'Download and validate compatible NumPy / SciPy wheels for Blender Python'

    def invoke(self, context, event):
        global _dialog_open, _prompt_reason
        if _dialog_open or _process is not None:
            self.report({'INFO'}, 'Havok dependency installation is already open or running.')
            return {'CANCELLED'}
        if _restart_required:
            self.report({'INFO'}, 'Dependencies installed. Save your work and restart Blender.')
            return {'CANCELLED'}
        try:
            _probe()
        except (ImportError, OSError, ValueError, RuntimeError, AttributeError) as exc:
            _prompt_reason = str(exc)
        else:
            self.report({'INFO'}, 'Havok dependencies are already available.')
            return {'FINISHED'}
        _dialog_open = True
        self._installation_confirmed_dialog = True
        try:
            return context.window_manager.invoke_props_dialog(
                self, width=520, title='Havok Dependencies Required',
                confirm_text='Install', cancel_default=True)
        except Exception:
            _dialog_open = False
            self._installation_confirmed_dialog = False
            raise

    def draw(self, context):
        col = self.layout.column()
        col.label(text='The Havok compiler requires NumPy and SciPy.', icon='ERROR')
        for line in textwrap.wrap(_prompt_reason, width=68)[:4]:
            col.label(text=line)
        col.separator()
        col.label(text='Install compatible Python wheels from PyPI?')
        col.label(text='User folder only; no administrator rights needed.')
        col.label(text='The previous operation was stopped safely. Retry after installation.')
        if not _online_allowed():
            col.separator()
            col.label(text='Online Access is disabled in Blender.', icon='ERROR')
            col.label(text='Enable Allow Online Access in Preferences > System first.')

    def cancel(self, context):
        global _dialog_open
        self._installation_confirmed_dialog = False
        _dialog_open = False

    def execute(self, context):
        global _dialog_open, _process, _log_path, _status
        # A scripted EXEC_DEFAULT call must not bypass the explicit dialog.
        if not _dialog_open or not getattr(self, '_installation_confirmed_dialog', False):
            self.report({'WARNING'}, 'Open the Havok dependency confirmation dialog first.')
            return {'CANCELLED'}
        self._installation_confirmed_dialog = False
        _dialog_open = False
        if _process is not None:
            return {'CANCELLED'}
        if not _online_allowed():
            self.report({'ERROR'}, 'Enable Allow Online Access in Blender Preferences > System, then retry.')
            return {'CANCELLED'}
        try:
            python = _blender_python()
            root = dependency_path()
            root.mkdir(parents=True, exist_ok=True)
            _log_path = root / ('install-' + uuid.uuid4().hex[:12] + '.log')
            worker = Path(__file__).with_name('havok_dependency_installer.py')
            with _log_path.open('wb') as log:
                _process = subprocess.Popen(
                    [python, '-I', str(worker), json.dumps(_options())],
                    stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            _status = 'Installing NumPy / SciPy in the background...'
            bpy.app.timers.register(_finish_install, first_interval=0.5, persistent=True)
            self.report({'INFO'}, _status)
            _redraw()
            return {'FINISHED'}
        except (OSError, RuntimeError, ValueError) as exc:
            _status = 'Could not start the dependency installer.'
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


def draw_preferences(layout):
    box = layout.box()
    box.label(text='Havok Dependencies', icon='MOD_PHYSICS')
    row = box.row()
    row.operator_context = 'INVOKE_DEFAULT'
    row.enabled = _process is None and not _dialog_open and not _restart_required
    row.operator(WOT_HAVOK_OT_install_dependencies.bl_idname, icon='IMPORT')
    if _status:
        box.label(text=_status, icon='INFO')
    if _log_path and _process is None and 'failed' in _status.lower():
        box.label(text='See installation log in: ' + str(dependency_path()))


def register():
    global _registered
    bpy.utils.register_class(WOT_HAVOK_OT_install_dependencies)
    _registered = True
    if _process is not None and not bpy.app.timers.is_registered(_finish_install):
        bpy.app.timers.register(_finish_install, first_interval=0.5, persistent=True)


def unregister():
    global _registered, _dialog_open
    _registered = False
    _dialog_open = False
    for timer in (_show_prompt, _finish_install):
        if bpy.app.timers.is_registered(timer):
            bpy.app.timers.unregister(timer)
    if getattr(WOT_HAVOK_OT_install_dependencies, 'is_registered', False):
        bpy.utils.unregister_class(WOT_HAVOK_OT_install_dependencies)
