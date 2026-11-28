"""Analytical surface moment candidates for Drag research, not native export.

All points are convex core geometry in one body frame. Coordinates of the
returned moments are relative to the supplied mass center in principal axes.
No native armUV interpretation is assumed.
"""
import numpy as np
from scipy.spatial import ConvexHull
from .havok_drag_mass_frame import projected_areas


def surface_triangles(parts, axes, origin):
    parts=list(parts); projected_areas(parts,axes)
    R=np.asarray(axes,dtype=float); origin=np.asarray(origin,dtype=float)
    if origin.shape!=(3,) or not np.isfinite(origin).all():
        raise ValueError('Invalid mass center')
    triangles=[]; normals=[]; areas=[]
    for p in parts:
        v=np.unique((np.asarray(p,dtype=float)-origin)@R,axis=0)
        o=v.mean(axis=0); rank=np.linalg.matrix_rank(v-o)
        if rank<2:continue
        if rank==2:
            _,_,vt=np.linalg.svd(v-o,full_matrices=False)
            v=v[ConvexHull((v-o)@vt[:2].T).vertices]
            t=np.asarray([v[[0,i,i+1]] for i in range(1,len(v)-1)])
            av=np.cross(t[:,1]-t[:,0],t[:,2]-t[:,0])/2
            a=np.linalg.norm(av,axis=1); n=av/a[:,None]
            t=np.concatenate((t,t)); n=np.concatenate((n,-n)); a=np.tile(a,2)
        else:
            h=ConvexHull(v);t=v[h.simplices]
            a=np.linalg.norm(np.cross(t[:,1]-t[:,0],t[:,2]-t[:,0]),axis=1)/2
            n=h.equations[:,:3]
        triangles.extend(t); normals.extend(n); areas.extend(a)
    if not triangles:raise ValueError('No nondegenerate surfaces')
    return np.asarray(triangles),np.asarray(normals),np.asarray(areas)


def surface_moments(parts, axes, origin):
    """Directional integrated torque and exact second moments of lever arms.

    Normal force candidate per unit projected area: -n. Six rows follow
    +X,-X,+Y,-Y,+Z,-Z. The candidate is not a validated native coefficient.
    """
    t,n,a=surface_triangles(parts,axes,origin)
    c=t.mean(axis=1); l=np.cross(t,n[:,None,:]); lc=l.mean(axis=1)
    # Exact mean of outer products of a linear field over a triangle.
    l2=(np.einsum('tvi,tvj->tij',l,l)+9*np.einsum('ti,tj->tij',lc,lc))/12
    p2=(np.einsum('tvi,tvj->tij',t,t)+9*np.einsum('ti,tj->tij',c,c))/12
    rows=[]
    for axis in range(3):
        e=np.eye(3)[axis]
        for sign in (1,-1):
            w=a*np.maximum(sign*n[:,axis],0); area=w.sum()
            if area<=0:raise ValueError('Undefined directional moment')
            rows.append(dict(axis=axis,sign=sign,area=float(area),
                center=w@c/area,normal_torque=-(w@lc)/area,
                axis_torque=-(w@np.cross(c,sign*e))/area,
                lever_second_moment=np.einsum('t,tij->ij',w,l2)/area,
                position_second_moment=np.einsum('t,tij->ij',w,p2)/area))
    return rows
