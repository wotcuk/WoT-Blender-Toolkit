"""Load optional Havok compiler dependencies from the Blender-specific user directory."""
import os
import sys
from pathlib import Path

def dependency_path():
    base=os.environ.get('LOCALAPPDATA') if os.name=='nt' else None
    return Path(base or str(Path.home()/'.local'/'share'))/'ARES'/'HavokPython'/('py%d%d'%sys.version_info[:2])

def configure():
    path=str(dependency_path())
    if Path(path).is_dir() and path not in sys.path:
        sys.path.insert(0,path)

def require():
    configure()
    try:
        import numpy
        from scipy.spatial import ConvexHull
        from scipy.spatial.transform import Rotation
    except (ImportError,OSError,ValueError) as exc:
        raise RuntimeError('Havok compiler dependencies unavailable: '+str(exc)+'. Run ARES_Havok_Install_Dependencies.cmd and restart Blender. Retry Easy export directly; reimport only if Pro import previously fell back. Dependency directory: '+str(dependency_path())) from exc
