"""Experimental complete Drag profile from convex core polygons and mass frame.

No native Drag values are required. Face vertex mean (not polygon centroid)
weights facing projected surface areas. Existing polygon topology matters:
triangulating an n-gon can change the computed coefficients. Runtime behavior
and native tolerance/degenerate-face conventions remain unverified.
"""
import numpy as np
from .havok_drag_mass_frame import projected_areas
from .havok_drag_arms import drag_arms


def drag_profile(parts, axes, origin):
    """parts: iterable of dict(vertices, polygons[, normals]).

    Vertices in a common body frame; polygon loops outward-oriented. Optional
    normals are corresponding outward geometry normals in that same frame.
    For planar parts provide both opposite faces. No automatic hull changes.
    Returns the 48 floats in native Drag field order, plus directional centers
    for diagnostics (not a serialized field).
    """
    parts=list(parts);R=np.asarray(axes,dtype=float);o=np.asarray(origin,dtype=float)
    points=[np.asarray(p['vertices'],dtype=float) for p in parts]
    projected_areas(points,R)
    if o.shape!=(3,) or not np.isfinite(o).all():raise ValueError('Invalid mass center')
    normals=[];areas=[];centers=[]
    for p,v in zip(parts,points):
        v=(v-o)@R;fs=p['polygons'];ns=p.get('normals')
        if not len(fs) or (ns is not None and len(ns)!=len(fs)):raise ValueError('Missing polygon geometry')
        for i,face in enumerate(fs):
            face=list(face)
            if len(face)<3 or len(set(face))!=len(face) or any(not isinstance(k,(int,np.integer)) or k<0 or k>=len(v) for k in face):raise ValueError('Invalid polygon indices')
            q=v[face];av=np.cross(q[1:-1]-q[0],q[2:]-q[0])/2
            if ns is None:
                n=av.sum(axis=0)
            else:
                n=np.asarray(ns[i],dtype=float)
                if n.shape!=(3,) or not np.isfinite(n).all():raise ValueError('Invalid face normal')
                n=n@R
            length=np.linalg.norm(n)
            if length<=0 or not np.isfinite(length):raise ValueError('Degenerate face normal')
            n=n/length;area=np.abs(av@n).sum()
            if not np.isfinite(area) or area<=0:raise ValueError('Degenerate face area')
            normals.append(n);areas.append(area);centers.append(q.mean(axis=0))
    n=np.asarray(normals);a=np.asarray(areas);c=np.asarray(centers)
    cc=np.empty((3,2,3));effect=np.empty((6,4))
    for ax in range(3):
        for j,sign in enumerate((1,-1)):
            w=a*np.maximum(sign*n[:,ax],0.);area=w.sum()
            if not np.isfinite(area) or area<0:raise ValueError('Invalid directional area')
            if area==0:
                # No force along this direction; moment and offset are zero.
                cc[ax,j]=0.;effect[ax*2+j]=0.;continue
            cc[ax,j]=w@c/area
            effect[ax*2+j,:3]=-(w@np.cross(c,n))/area
            effect[ax*2+j,3]=area
    center=np.column_stack((cc.mean(axis=1),np.linalg.norm(cc[:,0]-cc[:,1],axis=1)/2))
    arms=drag_arms(points,R,o)
    if not np.isfinite(np.r_[center.ravel(),effect.ravel(),arms]).all():raise ValueError('Nonfinite Drag result')
    return dict(centerAndOffset=center.tolist(),angularEffectsAndArea=effect.tolist(),armUVs=arms,directional_centers=cc.tolist())
