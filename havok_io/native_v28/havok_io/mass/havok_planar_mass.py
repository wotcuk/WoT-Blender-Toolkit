"""Mass of a thin convex polygon prism; no source cache values used."""
import numpy as np
from scipy.spatial import ConvexHull

def planar_mass(vertices,density,thickness,multiplier=1.):
    p=np.asarray(vertices,float)
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<3 or not np.isfinite(p).all() or not all(np.isfinite(x) and x>0 for x in (density,thickness,multiplier)):raise ValueError('Invalid planar mass input')
    c=p.mean(0);q=p-c;_,s,R=np.linalg.svd(q,full_matrices=False);n=R[-1];tol=max(np.ptp(p,axis=0).max()*3e-6,1e-7)
    if max(abs(q@n))>tol or s[1]<=s[0]*np.finfo(float).eps*len(p):raise ValueError('Not a planar polygon')
    p=p[ConvexHull((q@R[:2].T)/s[:2]).vertices];area=0.;first=np.zeros(3);second=np.zeros((3,3));a=p[0]-c
    for j in range(1,len(p)-1):
        b,d=p[j]-c,p[j+1]-c;A=np.linalg.norm(np.cross(b-a,d-a))/2;s=a+b+d;area+=A;first+=A*s/3;second+=A*(np.outer(s,s)+np.outer(a,a)+np.outer(b,b)+np.outer(d,d))/12
    center=first/area;cov=second/area-np.outer(center,center)+thickness**2*np.outer(n,n)/12;vol=area*thickness;m=vol*density
    return dict(volume=vol,mass=m,center=c+center,inertia=m*multiplier*(np.trace(cov)*np.eye(3)-cov))


def planar_fan_mass(vertices,density,thickness):
    """Native-observed polygon fan: local triangle inertia x1.5, unscaled
    parallel-axis terms. The fan apex is the mean of the boundary vertices.
    A triangular polygon is one triangle, not three artificial subtriangles.
    """
    from .havok_triangle_mass import triangle_mass
    from .havok_mass_compiler import combine
    p=np.asarray(vertices,float)
    # Reuse planar validation and positive physical input checks.
    planar_mass(p,density,thickness)
    o=p.mean(0);_,_,basis=np.linalg.svd(p-o,full_matrices=False)
    p=p[ConvexHull((p-o)@basis[:2].T).vertices]
    if len(p)==3:return triangle_mass(p,density,thickness,1.5)
    center=p.mean(0)
    return combine([triangle_mass([center,a,b],density,thickness,1.5)
                    for a,b in zip(p,np.roll(p,-1,axis=0))])
