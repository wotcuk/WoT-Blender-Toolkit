"""Drag armUVs: projected signed first moments in principal inertia frame.

Each convex core is projected separately (overlap is counted per part).
For each projection, integrate positive/negative coordinate magnitude over
half planes relative to mass center. No original native coefficients used.
Native ordering is recovered from 13 geometric reference records (156 values).
"""
import numpy as np
from scipy.spatial import ConvexHull
from .havok_drag_mass_frame import projected_areas

# (projection normal, lever coordinate). First triplet U, second triplet V.
ARM_PAIRS = ((1,2),(0,2),(0,1),(2,1),(2,0),(1,0))


def clip_halfplane(poly, axis, sign):
    """Clip a CCW 2D polygon to sign*coordinate >= 0."""
    poly=np.asarray(poly,dtype=float);out=[]
    if not len(poly):return np.empty((0,2))
    for a,b in zip(poly,np.roll(poly,-1,axis=0)):
        da=sign*a[axis];db=sign*b[axis]
        if da>=0:out.append(a.copy())
        if (da<0<db) or (db<0<da):
            p=(a*db-b*da)/(db-da);p[axis]=0.;out.append(p)
    return np.asarray(out,dtype=float).reshape(-1,2)


def first_moment(poly, axis, sign):
    q=clip_halfplane(poly,axis,sign)
    if len(q)<3:return 0.
    b=np.roll(q,-1,axis=0)
    cross=q[:,0]*b[:,1]-q[:,1]*b[:,0]
    # centroid numerator = integral of coordinate, not area-normalized
    return max(0.,float(sign*np.sum((q[:,axis]+b[:,axis])*cross)/6))


def drag_arms(parts, axes, origin):
    """Return 12 armUVs in native order, using exact polygon integration."""
    parts=list(parts);R=np.asarray(axes,dtype=float);o=np.asarray(origin,dtype=float)
    projected_areas(parts,R) # validation including proper rotation and finite input
    if o.shape!=(3,) or not np.isfinite(o).all():raise ValueError('Invalid mass center')
    moments=np.zeros((3,3,2))
    for part in parts:
        v=(np.asarray(part,dtype=float)-o)@R
        for a in range(3):
            coords=[k for k in range(3) if k!=a];p=np.unique(v[:,coords],axis=0)
            if len(p)<3 or np.linalg.matrix_rank(p-p.mean(0))<2:continue
            poly=p[ConvexHull(p).vertices]
            for k in coords:
                for s,sign in enumerate((1,-1)):
                    moments[a,k,s]+=first_moment(poly,coords.index(k),sign)
    return [float(moments[a,k,s]) for group in (ARM_PAIRS[:3],ARM_PAIRS[3:]) for s in (0,1) for a,k in group]
