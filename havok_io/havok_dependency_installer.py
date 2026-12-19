"""Private worker run by Blender's own Python, never by the Blender UI thread."""
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid


def _run(args, **kwargs):
    print('[Havok installer] Running:', ' '.join(str(a) for a in args), flush=True)
    return subprocess.run(args, check=True, **kwargs)


def _pip_python(temp, env):
    python = sys.executable
    result = subprocess.run([python, '-I', '-m', 'pip', '--version'], env=env)
    if result.returncode == 0:
        return python
    # Blender distributions may ship ensurepip but not an initialized pip.
    # Bootstrap inside a disposable virtual environment, not Program Files.
    venv = temp / 'pip-venv'
    _run([python, '-I', '-m', 'venv', str(venv)], env=env, timeout=180)
    executable = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if not executable.is_file():
        raise RuntimeError('Could not initialize pip in a private virtual environment')
    return str(executable)


_VERIFY = """
import sys
from pathlib import Path
target = Path(sys.argv[1]).resolve()
numpy_parent = sys.argv[2]
if numpy_parent:
    sys.path.insert(0, numpy_parent)
sys.path.insert(0, str(target))
import numpy
import scipy
from scipy.spatial import ConvexHull, cKDTree, HalfspaceIntersection
from scipy.spatial.distance import cdist
from scipy.spatial.transform import Rotation
assert Path(scipy.__file__).resolve().is_relative_to(target), scipy.__file__
if sys.argv[3]:
    assert numpy.__version__ == sys.argv[3], numpy.__version__
if numpy_parent:
    assert Path(numpy.__file__).resolve().is_relative_to(Path(numpy_parent).resolve()), numpy.__file__
else:
    assert Path(numpy.__file__).resolve().is_relative_to(target), numpy.__file__
assert ConvexHull(numpy.array([[0,0,0],[1,0,0],[0,1,0],[0,0,1]])).volume > 0
assert Rotation.identity().as_quat().shape == (4,)
print('Verified NumPy', numpy.__version__, 'and SciPy', scipy.__version__)
"""


def install(options):
    if list(sys.version_info[:2]) != options['python_version'] or struct.calcsize('P') != options['pointer_size']:
        raise RuntimeError('Wrong Python version/architecture; Blender Python is required')
    root = Path(options['target'])
    root.mkdir(parents=True, exist_ok=True)
    releases = root / 'installs'
    releases.mkdir(exist_ok=True)
    token = uuid.uuid4().hex
    stage = releases / token
    marker_tmp = root / ('.active-' + token)
    published = False
    numpy_version = options.get('numpy_version', '')
    numpy_parent = options.get('numpy_parent', '')
    # Pin the NumPy already loaded by Blender. Do not upgrade it in place.
    if numpy_version and not re.fullmatch(r'[0-9][0-9A-Za-z.+!-]*', numpy_version):
        raise RuntimeError('Unsupported Blender NumPy version: ' + numpy_version)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('PIP_')}
    env['PIP_CONFIG_FILE'] = os.devnull
    env['PYTHONIOENCODING'] = 'utf-8'
    try:
        with tempfile.TemporaryDirectory(prefix='havok-pip-', dir=root) as tmp:
            python = _pip_python(Path(tmp), env)
            # Ask pip to resolve SciPy against Blender's exact NumPy version.
            # Only binary wheels are accepted; no compilers or admin rights.
            packages = ['scipy', 'numpy==' + numpy_version if numpy_version else 'numpy']
            _run([python, '-I', '-m', 'pip', '--isolated', 'install',
                  '--disable-pip-version-check', '--no-input', '--no-warn-script-location',
                  '--index-url', 'https://pypi.org/simple', '--only-binary=:all:',
                  '--timeout', '30', '--retries', '2', '--target', str(stage),
                  *packages], env=env, timeout=600)
            if numpy_parent:
                # Keep Blender's existing NumPy, rather than shadowing it with
                # a duplicate. Pip resolved compatibility before this removal.
                for item in stage.iterdir():
                    name = item.name.lower()
                    if name in ('numpy', 'numpy.libs') or name.startswith('numpy-'):
                        if item.is_dir():
                            shutil.rmtree(item)
                        else:
                            item.unlink()
            # Validate the real compiled extensions using the original Python,
            # not the temporary environment. A failed download/import leaves
            # the previous dependency installation unchanged.
            _run([sys.executable, '-I', '-c', _VERIFY, str(stage),
                  numpy_parent, numpy_version], env=env, timeout=90)
        marker_tmp.write_text(token, encoding='ascii')
        os.replace(marker_tmp, root / 'active-install.txt')
        published = True
        print('[Havok installer] Installation verified and activated.', flush=True)
    finally:
        if not published:
            shutil.rmtree(stage, ignore_errors=True)
        if marker_tmp.exists():
            marker_tmp.unlink()


if __name__ == '__main__':
    install(json.loads(sys.argv[1]))
