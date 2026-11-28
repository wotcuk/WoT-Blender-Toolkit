"""Convex sharp plane offset mass policy. Independent from native hull indices.
Use double precision half-space intersection and oriented triangular boundary.
"""
import numpy as np
from scipy.spatial import ConvexHull, HalfspaceIntersection, QhullError
from .havok_mass_compiler import solid

def offset_mass(vertices,radius,density=1.):
    p=np.asarray(vertices,float);r=float(radius)
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<4 or not np.isfinite(p).all() or not np.isfinite(r) or r<0:raise ValueError('Invalid offset mass geometry')
    o=p.mean(0);p=p-o
    try:
        h=ConvexHull(p);hs=h.equations.copy();hs[:,3]-=r
        if r:
            v=HalfspaceIntersection(hs,np.zeros(3)).intersections
            h=ConvexHull(v)
        else:v=p
    except QhullError as e:raise ValueError('Offset hull construction failed') from e
    triangles=[]
    for f,eq in zip(h.simplices,h.equations):
        f=list(map(int,f));a,b,c=v[f]
        if np.cross(b-a,c-a)@eq[:3]<0:f.reverse()
        triangles.append(f)
    q=solid(v,triangles,density=density);q['center']+=o;return q
