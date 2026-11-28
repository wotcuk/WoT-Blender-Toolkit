# -*- coding: utf-8 -*-
import math
from mathutils import Matrix, Euler, Vector

# Same basis swap already used by the parent WoT-Blender-Toolkit.
# C is symmetric and self-inverse, so the same operation converts both ways.
C_BW_TO_BL = Matrix((
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 1.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
))


def _clean_zero(value, eps=1.0e-10):
    value = float(value)
    return 0.0 if abs(value) <= eps else value


def clean_angle_deg(value, snap_eps=5.0e-5):
    """Normalize an angle calculated from LIVE Blender transforms.

    No original/raw key value is consulted.  Matrix/Euler round-trips can turn
    an exact Blender-equivalent right angle into values such as -90.000016.
    Snap only when the computed value is extremely close to an integer degree.
    """
    value = _clean_zero(value, 1.0e-9)
    nearest = round(value)
    if abs(value - nearest) <= snap_eps:
        return float(nearest)
    return float(value)


def clean_time_seconds(value, eps=5.0e-7):
    """Remove float32/frame-conversion noise without consulting source keys."""
    value = _clean_zero(value, 1.0e-10)
    rounded = round(value, 6)
    if abs(value - rounded) <= eps:
        return float(rounded)
    return float(value)


def complete_transform_component(transform):
    """Return a fully serialized cgf::TransformComponent.

    Export always writes position + rotation + scale, including identity/default
    channels that were omitted in a compact source prefab.
    """
    v = bw_transform_values(transform or {})
    return {
        'position': {
            'x': _clean_zero(v['position.x']),
            'y': _clean_zero(v['position.y']),
            'z': _clean_zero(v['position.z']),
        },
        'rotation': {
            'x': clean_angle_deg(v['rotation.x']),
            'y': clean_angle_deg(v['rotation.y']),
            'z': clean_angle_deg(v['rotation.z']),
        },
        'scale': {
            'x': _clean_zero(v['scale.x']),
            'y': _clean_zero(v['scale.y']),
            'z': _clean_zero(v['scale.z']),
        },
    }


def _f(v, key, default):
    try: return float(v.get(key, default))
    except Exception: return float(default)


def bw_transform_values(transform):
    transform = transform or {}
    p = transform.get('position') or {}
    r = transform.get('rotation') or {}
    s = transform.get('scale') or {}
    return {
        'position.x': _f(p,'x',0.0), 'position.y': _f(p,'y',0.0), 'position.z': _f(p,'z',0.0),
        'rotation.x': _f(r,'x',0.0), 'rotation.y': _f(r,'y',0.0), 'rotation.z': _f(r,'z',0.0),
        'scale.x': _f(s,'x',1.0), 'scale.y': _f(s,'y',1.0), 'scale.z': _f(s,'z',1.0),
    }


def bw_values_to_matrix(values):
    p = Vector((values['position.x'], values['position.y'], values['position.z']))
    e = Euler((
        math.radians(values['rotation.x']),
        math.radians(values['rotation.y']),
        math.radians(values['rotation.z']),
    ), 'XYZ')
    s = (values['scale.x'], values['scale.y'], values['scale.z'], 1.0)
    return Matrix.Translation(p) @ e.to_matrix().to_4x4() @ Matrix.Diagonal(s)


def bw_matrix_to_bl(bw_matrix):
    return C_BW_TO_BL @ bw_matrix @ C_BW_TO_BL


def bl_matrix_to_bw(bl_matrix):
    return C_BW_TO_BL @ bl_matrix @ C_BW_TO_BL


def bw_transform_to_bl_matrix(transform):
    return bw_matrix_to_bl(bw_values_to_matrix(bw_transform_values(transform)))


def apply_transform_component(obj, transform):
    obj.matrix_basis = bw_transform_to_bl_matrix(transform)


def property_key(parameter):
    parts=[]
    for x in parameter.get('property',[]) or []:
        if isinstance(x,dict) and '__cvalue__' in x:
            parts.append(str(x['__cvalue__']))
    if len(parts)==2:
        return parts[0]+'.'+parts[1]
    if len(parts)==1 and parts[0]=='rotation':
        return 'rotation'
    return None


def bw_rotation_dict(raw):
    if not isinstance(raw,dict): return None
    return {
        'rotation.x': _f(raw,'x',0.0),
        'rotation.y': _f(raw,'y',0.0),
        'rotation.z': _f(raw,'z',0.0),
    }


def bl_matrix_to_transform_component(bl_matrix):
    """Convert a LIVE Blender local matrix to a complete CGF Transform."""
    bw = bl_matrix_to_bw(bl_matrix)
    loc, quat, scale = bw.decompose()
    eul = quat.to_euler('XYZ')
    return {
        'position': {
            'x': _clean_zero(loc.x),
            'y': _clean_zero(loc.y),
            'z': _clean_zero(loc.z),
        },
        'rotation': {
            'x': clean_angle_deg(math.degrees(float(eul.x))),
            'y': clean_angle_deg(math.degrees(float(eul.y))),
            'z': clean_angle_deg(math.degrees(float(eul.z))),
        },
        'scale': {
            'x': _clean_zero(scale.x),
            'y': _clean_zero(scale.y),
            'z': _clean_zero(scale.z),
        },
    }
