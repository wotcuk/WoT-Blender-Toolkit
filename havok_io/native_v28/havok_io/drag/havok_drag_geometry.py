"""Independent geometric projected area/centroid/moments for a convex solid.
Not an implementation of Havok's drag sampling algorithm. Not wired into
native drag records: their angular and arm coefficient meanings are unverified.
"""
import numpy as np
from scipy.spatial import ConvexHull


def projected_geometry(vertices):
    p=np.asarray(vertices,dtype=float)
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<4 or not np.isfinite(p).all() or np.linalg.matrix_rank(p-p.mean(axis=0))!=3:raise ValueError('Nondegenerate 3D convex input required')
    out=[]
    for axis in range(3):
        uv=[i for i in range(3) if i!=axis];q=p[:,uv];q=q[ConvexHull(q).vertices];o=q.mean(axis=0);q=q-o
        v=np.roll(q,-1,axis=0);cross=q[:,0]*v[:,1]-q[:,1]*v[:,0];area=cross.sum()/2
        c=((q+v)*cross[:,None]).sum(axis=0)/(6*area)
        j0=((q[:,0]**2+q[:,0]*v[:,0]+v[:,0]**2)*cross).sum()/12-area*c[0]**2
        j1=((q[:,1]**2+q[:,1]*v[:,1]+v[:,1]**2)*cross).sum()/12-area*c[1]**2
        j01=((2*q[:,0]*q[:,1]+q[:,0]*v[:,1]+v[:,0]*q[:,1]+2*v[:,0]*v[:,1])*cross).sum()/24-area*c[0]*c[1]
        out.append(dict(axis=axis,area=float(area),centroid=(c+o).tolist(),second_moment=[[float(j0),float(j01)],[float(j01),float(j1)]],half_extent=float(np.ptp(p[:,axis])/2)))
    return out
