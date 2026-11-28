"""Triangle collision-cache policy. Geometry is a thin triangular prism.
The thickness and inertia multiplier are semantic inputs, not cached moments.
"""
import math
import numpy as np

def triangle_mass(vertices, density, thickness, multiplier=1.):
    a=np.asarray(vertices,dtype=float)
    if a.shape!=(3,3) or not np.isfinite(a).all() or not all(math.isfinite(x) and x>0 for x in (density,thickness,multiplier)):
        raise ValueError('Invalid triangle mass input')
    cross=np.cross(a[1]-a[0],a[2]-a[0]);area=np.linalg.norm(cross)/2
    if area<=0:raise ValueError('Degenerate triangle mass geometry')
    n=cross/(2*area);center=a.mean(axis=0);p=a-center;volume=float(area*thickness);mass=volume*density
    cov=(p.T@p+thickness**2*np.outer(n,n))/12
    return dict(volume=volume,mass=mass,center=center,inertia=mass*multiplier*(np.trace(cov)*np.eye(3)-cov))
