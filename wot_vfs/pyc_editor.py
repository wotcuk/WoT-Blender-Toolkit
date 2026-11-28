# -*- coding: utf-8 -*-
"""Python 2.7 bytecode bridge for WoT's VFS Text Editor.

Never executes game bytecode, never modifies game archives. `uncompyle6` runs
under a separate Python 3 interpreter and compilation uses a *real* Python 2.7.
Opt-in installation is confined to Blender's per-user config directory.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile

import bpy
from bpy.props import StringProperty

PYC27_MAGIC = b'\x03\xf3\r\n'
MAX_PYC_SIZE = 20 * 1024 * 1024
_PYTHON_RELEASE_URL = 'https://www.python.org/downloads/release/python-2718/'
_install_proc = None
_install_log = ''


def user_dir():
    return bpy.utils.user_resource('CONFIG', path='wot_bigworld_vfs', create=True)


def settings_path():
    return os.path.join(user_dir(), 'pyc_tools.json')


def settings():
    try:
        with open(settings_path(), 'r', encoding='utf-8') as source:
            result = json.load(source)
            return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def set_setting(key, value):
    data = settings()
    data[key] = value
    with open(settings_path(), 'w', encoding='utf-8') as output:
        json.dump(data, output, indent=2)


def python27_path():
    configured = str(settings().get('python27', '') or '')
    if configured:
        return configured
    # Python 2.7 is an independent tool, not part of the game installation.
    # Keep the user-selected executable first, then portable discovery hints.
    candidates = [os.getenv('WOT_PYTHON27', '')]
    if os.name == 'nt':
        drive = os.environ.get('SystemDrive') or os.path.splitdrive(os.environ.get('SystemRoot', ''))[0]
        if drive:
            candidates.append(os.path.join(drive + os.sep, 'Python27', 'python.exe'))
        local = os.environ.get('LOCALAPPDATA')
        if local:
            candidates.append(os.path.join(local, 'Programs', 'Python', 'Python27', 'python.exe'))
    return next((p for p in candidates if p and os.path.isfile(p)), '')


def _flags():
    return subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0


def _call(argv, timeout=60, env=None, cwd=None):
    return subprocess.run(argv, capture_output=True, text=True, errors='replace',
                          encoding='utf-8', timeout=timeout, env=env, cwd=cwd, creationflags=_flags())


def _blender_python():
    """Do not accidentally try `blender.exe -m pip` on Windows."""
    if os.path.basename(sys.executable).lower().startswith('python') and os.path.isfile(sys.executable):
        return sys.executable
    name = 'python.exe' if os.name == 'nt' else 'python3'
    candidate = os.path.join(sys.prefix, 'bin', name)
    if os.path.isfile(candidate):
        return candidate
    raise RuntimeError('Blender Python executable missing. Install uncompyle6 manually '
                       'into Blender Python or configure the embedded interpreter.')


def _uncompyle_target():
    return os.path.join(user_dir(), 'tools', 'uncompyle6')


def _tool_env():
    env = os.environ.copy()
    # Target directory is searched before system packages in the *child* process.
    env['PYTHONPATH'] = os.pathsep.join(p for p in
        (_uncompyle_target(), env.get('PYTHONPATH', '')) if p)
    env['PYTHONIOENCODING'] = 'utf-8'
    return env


def has_decompiler():
    try:
        result = _call([_blender_python(), '-c', 'import uncompyle6, xdis'],
                       timeout=12, env=_tool_env())
        return result.returncode == 0
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return False


def valid_py27_interpreter(path=None):
    path = path or python27_path()
    if not path or not os.path.isfile(path):
        return False
    try:
        result = _call([path, '-c',
                        'import sys; print("%s.%s" % sys.version_info[:2])'], timeout=10)
        return result.returncode == 0 and result.stdout.strip() == '2.7'
    except (OSError, subprocess.TimeoutExpired):
        return False


def validate_pyc27(data):
    if len(data) < 12 or data[:4] != PYC27_MAGIC:
        raise ValueError('Not a standard CPython 2.7 .pyc (magic/header mismatch). '
                         'Custom/headerless WoT bytecode is not supported safely.')
    if len(data) > MAX_PYC_SIZE:
        raise ValueError('PYC exceeds the 20 MiB safety limit')


def decode_py27(data):
    validate_pyc27(data)
    if not has_decompiler():
        raise RuntimeError('uncompyle6 is not installed. Open WoT PYC Tools Setup '
                           'to install it with confirmation, or install manually.')
    with tempfile.TemporaryDirectory(prefix='wot_py27_decompile_') as folder:
        src = os.path.join(folder, 'source.pyc')
        with open(src, 'wb') as stream:
            stream.write(data)
        # Untrusted bytecode is parsed, never imported or executed.
        script = ('import io,sys; from uncompyle6.main import decompile_file; '
                  'buf=io.StringIO(); decompile_file(sys.argv[1],outstream=buf); '
                  'sys.stdout.write(buf.getvalue())')
        result = _call([_blender_python(), '-c', script, src],
                       env=_tool_env(), timeout=90)
        if result.returncode or not result.stdout.strip():
            raise RuntimeError('Python 2.7 decompile failed: ' +
                               (result.stderr or result.stdout or 'unknown error')[-850:])
        # Do not silently allow incomplete disassembly to be recompiled.
        for bad in ('# uncompyle6 failed', 'decompyle incomplete', 'Parse error at or near'):
            if bad.lower() in result.stdout.lower():
                raise RuntimeError('Decompiler produced incomplete Python 2.7 source')
        return result.stdout


def compile_py27(source):
    path = python27_path()
    if not valid_py27_interpreter(path):
        raise RuntimeError('Python 2.7 interpreter not configured. Open WoT PYC Tools Setup '
                           'and select python.exe from Python 2.7.18. Python 3 cannot compile this bytecode.')
    with tempfile.TemporaryDirectory(prefix='wot_py27_compile_') as folder:
        src = os.path.join(folder, 'edited.py')
        dest = os.path.join(folder, 'edited.pyc')
        # CPython 2.7 requires a PEP 263 encoding cookie for non-ASCII source.
        # Do not modify the Text datablock itself; only the temporary script.
        if any(ord(ch) > 127 for ch in source) and not any(
                'coding:' in row or 'coding=' in row for row in source.splitlines()[:2]):
            source = '# -*- coding: utf-8 -*-\n' + source
        with open(src, 'wb') as output:
            output.write(source.encode('utf-8'))
        script = ('import py_compile,sys; '
                  'py_compile.compile(sys.argv[1],cfile=sys.argv[2],doraise=True)')
        result = _call([path, '-c', script, src, dest], timeout=90)
        if result.returncode or not os.path.isfile(dest):
            raise RuntimeError('Python 2.7 compilation failed: ' +
                               (result.stderr or result.stdout or 'unknown error')[-850:])
        with open(dest, 'rb') as output:
            payload = output.read()
        validate_pyc27(payload)
        return payload


def _notify(title, message, icon='INFO'):
    def draw(self, context):
        for line in message.split('\n'):
            self.layout.label(text=line[:155])
    try:
        bpy.context.window_manager.popup_menu(draw, title=title, icon=icon)
    except Exception:
        print('[WoT PYC]', title, message)


def _check_install():
    global _install_proc, _install_log
    if _install_proc is None:
        return None
    if _install_proc.poll() is None:
        return 0.7  # Only while explicitly requested installation is running.
    proc = _install_proc
    _install_proc = None
    try:
        with open(_install_log, 'r', encoding='utf-8', errors='replace') as report:
            log = report.read()[-1300:]
        os.unlink(_install_log)
    except OSError:
        log = ''
    if proc.returncode == 0 and has_decompiler():
        _notify('WoT PYC Tools', 'uncompyle6 installed for your Blender user only. Retry opening .pyc.')
    else:
        print('[WoT PYC] Installation failed:', log)
        _notify('WoT PYC Tools', 'uncompyle6 installation failed; details in Blender console.', 'ERROR')
    return None


class WOTVFS_OT_InstallDecompiler(bpy.types.Operator):
    bl_idname = 'wot_vfs.install_py27_decompiler'
    bl_label = 'Install uncompyle6 (PyPI)'
    bl_description = 'Install uncompyle6 into Blender user config directory; requires internet. Does NOT install Python 2.7'

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        global _install_proc, _install_log
        if _install_proc is not None:
            self.report({'WARNING'}, 'Decompiler installation already in progress')
            return {'CANCELLED'}
        if has_decompiler():
            self.report({'INFO'}, 'uncompyle6 is already installed')
            return {'FINISHED'}
        try:
            import tempfile as tf
            os.makedirs(_uncompyle_target(), exist_ok=True)
            handle, _install_log = tf.mkstemp(prefix='wot_uncompyle_install_', suffix='.log', dir=user_dir())
            # Log handle becomes the subprocess stdout/stderr. Close it in parent.
            with os.fdopen(handle, 'wb') as output:
                _install_proc = subprocess.Popen([
                    _blender_python(), '-m', 'pip', 'install',
                    '--disable-pip-version-check', '--no-warn-script-location',
                    '--target', _uncompyle_target(), 'uncompyle6==3.9.3'],
                    stdout=output, stderr=subprocess.STDOUT,
                    creationflags=_flags())
            bpy.app.timers.register(_check_install, first_interval=0.7)
            self.report({'INFO'}, 'Installing uncompyle6 in user folder (consented). See console for result.')
            return {'FINISHED'}
        except (OSError, RuntimeError) as exc:
            _install_proc = None
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class WOTVFS_OT_SavePython27Path(bpy.types.Operator):
    bl_idname = 'wot_vfs.set_python27'
    bl_label = 'Set Python 2.7 executable'
    python27: StringProperty(name='Python 2.7 python.exe', subtype='FILE_PATH')

    def invoke(self, context, event):
        self.python27 = python27_path()
        return context.window_manager.invoke_props_dialog(self, width=520)

    def execute(self, context):
        path = bpy.path.abspath(self.python27)
        if not valid_py27_interpreter(path):
            self.report({'ERROR'}, 'Selected executable is not CPython 2.7')
            return {'CANCELLED'}
        set_setting('python27', path)
        self.report({'INFO'}, 'Python 2.7 configured (will be used for .pyc compilation)')
        return {'FINISHED'}


class WOTVFS_OT_Python27OfficialDownload(bpy.types.Operator):
    bl_idname = 'wot_vfs.python27_download'
    bl_label = 'Official Python 2.7.18 download'
    def execute(self, context):
        import webbrowser
        webbrowser.open(_PYTHON_RELEASE_URL)
        return {'FINISHED'}


class WOTVFS_OT_PycSetup(bpy.types.Operator):
    bl_idname = 'wot_vfs.pyc_setup'
    bl_label = 'WoT PYC Tools Setup'
    bl_description = 'Configure the Python 2.7 bytecode decompiler/compiler'

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=510)

    def draw(self, context):
        lay = self.layout
        lay.label(text='Python 2.7 bytecode only; original scripts are never executed.', icon='INFO')
        lay.label(text='Decompiler: ' + ('Installed' if has_decompiler() else 'Missing'))
        if not has_decompiler():
            lay.operator('wot_vfs.install_py27_decompiler', text='Install uncompyle6 (requires internet)', icon='IMPORT')
            lay.label(text='Install is optional, requires confirmation, and stays in Blender user config.')
        lay.separator()
        lay.label(text='Python 2.7 compiler: ' + ('Ready' if valid_py27_interpreter() else 'Not configured'))
        lay.operator('wot_vfs.set_python27', text='Choose Python 2.7 python.exe', icon='FILE_FOLDER')
        lay.operator('wot_vfs.python27_download', text='Download Python 2.7.18 (official)', icon='URL')
        lay.label(text='Python 2.7 is EOL. Install manually into an isolated folder; no automatic system changes.')

    def execute(self, context):
        return {'FINISHED'}


_CLASSES = (WOTVFS_OT_InstallDecompiler, WOTVFS_OT_SavePython27Path,
            WOTVFS_OT_Python27OfficialDownload, WOTVFS_OT_PycSetup)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
