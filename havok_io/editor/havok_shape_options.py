"""Editable solid Convex options used by the native rigid export adapters."""
import json,math
from .havok_profile_fields import BASE
KEY='hk_v62_shape_options'
DEFAULTS={'density':1.,'convex_radius':0.,'max_penetration':BASE['max_penetration']}

def validate(values):
    if set(values)!=set(DEFAULTS):raise ValueError('Incomplete solid Convex parameters')
    out={k:float(v) for k,v in values.items()}
    if not all(math.isfinite(v) for v in out.values()) or out['density']<=0 or min(out['convex_radius'],out['max_penetration'])<0:
        raise ValueError('Density must be positive; collision lengths must be nonnegative and finite')
    return out

def fresh_options(ob):
    from .havok_collision_overrides import shape_value
    return validate(dict(DEFAULTS,**json.loads(ob.get(KEY,'{}')))|shape_value(ob))
