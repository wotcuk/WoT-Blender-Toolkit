"""Drag geometry in the principal inertia frame, excluding convex margins.
Only projected areas are validated against native Drag. Directional surface
centers and offsets are diagnostic candidates, not a full native profile.
"""
from itertools import permutations
import numpy as np
from scipy.spatial import ConvexHull


def aligned_principal_frame(inertia):
    """Choose the principal axes closest to the input XYZ axes.
    Axis-order hypothesis for shapes without an explicit mass cache; ties
    in degenerate eigenspaces are not a recovered native convention.
    """
    I=np.asarray(inertia,dtype=float)
    if I.shape!=(3,3) or not np.isfinite(I).all() or not np.allclose(I,I.T):raise ValueError('Invalid inertia')
    values,R=np.linalg.eigh(I)
    if min(values)<=0:raise ValueError('Nonpositive inertia')
    perm=max(permutations(range(3)),key=lambda p:sum(abs(R[i,p[i]]) for i in range(3)))
    R=R[:,perm];R*=np.where(np.diag(R)<0,-1.,1.)
    if np.linalg.det(R)<0:R[:,np.argmin(abs(np.diag(R)))]*=-1
    return R


def projected_areas(parts, axes):
    """Sum core convex projections (not the union silhouette).
    Input vertices all in one body frame. Flat convex parts are allowed.
    """
    R=np.asarray(axes,dtype=float)
    if R.shape!=(3,3) or not np.isfinite(R).all() or not np.allclose(R.T@R,np.eye(3),atol=1e-8) or np.linalg.det(R)<0:raise ValueError('Expected proper orthonormal frame')
    total=np.zeros(3);count=0
    for p in parts:
        v=np.asarray(p,dtype=float)
        if v.ndim!=2 or v.shape[1]!=3 or len(v)<3 or not np.isfinite(v).all():raise ValueError('Invalid convex points')
        v=(v-v.mean(axis=0))@R;count+=1
        for ax in range(3):
            q=np.unique(v[:,[i for i in range(3) if i!=ax]],axis=0)
            if len(q)<3 or np.linalg.matrix_rank(q-q.mean(axis=0))<2:continue
            total[ax]+=ConvexHull(q).volume
    if not count:raise ValueError('No parts')
    return total


def directional_centers(parts, axes, origin):
    """Area-weighted centers of facing convex surfaces, analytical candidate.
    No guessed native angular effects or armUVs. Supports planar parts.
    """
    R=np.asarray(axes,dtype=float);origin=np.asarray(origin,dtype=float)
    if origin.shape!=(3,) or not np.isfinite(origin).all():raise ValueError('Invalid origin')
    parts=list(parts);projected_areas(parts,R)  # frame/input validation
    areas=np.zeros((3,2));first=np.zeros((3,2,3))
    for p in parts:
        v=np.unique((np.asarray(p)-origin)@R,axis=0);o=v.mean(axis=0);_,_,vt=np.linalg.svd(v-o,full_matrices=False);rank=np.linalg.matrix_rank(v-o)
        if rank<2:continue
        if rank==2:
            q=(v-o)@vt[:2].T;v=v[ConvexHull(q).vertices];tris=np.array([v[[0,i,i+1]] for i in range(1,len(v)-1)])
            av=np.cross(tris[:,1]-tris[:,0],tris[:,2]-tris[:,0])/2
            tris=np.concatenate((tris,tris));av=np.concatenate((av,-av))
        else:
            h=ConvexHull(v);tris=v[h.simplices];av=h.equations[:,:3]*np.linalg.norm(np.cross(tris[:,1]-tris[:,0],tris[:,2]-tris[:,0]),axis=1)[:,None]/2
        mid=tris.mean(axis=1)
        for ax in range(3):
            for j,sign in enumerate((1,-1)):
                w=np.maximum(sign*av[:,ax],0);areas[ax,j]+=w.sum();first[ax,j]+=w@mid
    if np.any(areas<=0):raise ValueError('Undefined directional center')
    centers=first/areas[:,:,None]
    return dict(areas=areas,centers=centers,midpoints=centers.mean(axis=1),offsets=np.diag(centers[:,0]-centers[:,1])/2)
