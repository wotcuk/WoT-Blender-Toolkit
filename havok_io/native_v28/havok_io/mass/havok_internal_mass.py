"""Experimental mass from authored internal convex core points, never decoded bits.
Explicit sum_nonoverlapping policy: caller guarantees parts do not overlap,
including their collision margins. No claim of matching Havok's mass policy.
"""
import math
from .havok_convex_rebuild import rebuild_convex
from .havok_primitive_compiler import mass_from_geometry
from .havok_rounded_convex import rounded_convex
from .havok_mass_compiler import combine

def internal_mass(spec, *, allow_rounded=False):
    if spec.get('mass_policy')!='sum_nonoverlapping':
        raise ValueError('Internal Convex mass requires explicit nonoverlapping mass policy')
    props=[]
    for part in spec['parts']:
        rho=part.get('density',spec.get('density'))
        if rho is None or not math.isfinite(rho) or rho<=0:
            raise ValueError('Positive density required for every Internal Convex part')
        r=float(part.get('radius',0.))
        if not math.isfinite(r) or r<0:raise ValueError('Invalid Internal Convex radius')
        import numpy as np
        if np.linalg.matrix_rank(np.asarray(part['vertices'])-np.mean(part['vertices'],axis=0))==2:
            from ..general_mass import geometry_mass
            p=geometry_mass('Convex',dict(vertices=part['vertices']),rho,r);props.append(p);continue
        g=rebuild_convex(part['vertices'])
        if r:
            if not allow_rounded:raise ValueError('Rounded mass policy experimental: explicit opt-in required')
            p=rounded_convex(g['vertices'],g['polygons'],r,rho)
        else:p=mass_from_geometry('Convex',g,rho)
        props.append(p)
    return combine(props)
