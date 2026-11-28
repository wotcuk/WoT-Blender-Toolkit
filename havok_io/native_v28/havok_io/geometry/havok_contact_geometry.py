"""Planar face contact of convex hulls. Geometric moments, not native joint inertia."""
import numpy as np
from scipy.spatial import ConvexHull

def facets(v,tol):
    v=np.asarray(v,dtype=float)
    if v.ndim!=2 or v.shape[1]!=3 or not np.isfinite(v).all():raise ValueError('Invalid vertices')
    faces={}
    for eq in ConvexHull(v).equations:
        n,d=eq[:3],eq[3]; ids=tuple(np.flatnonzero(abs(v@n+d)<=tol))
        if len(ids)>=3:faces.setdefault(ids,(n,d,v[list(ids)]))
    return list(faces.values())

def cross(a,b):return a[0]*b[1]-a[1]*b[0]
def clip(poly,other,eps):
    for a,b in zip(other,np.roll(other,-1,axis=0)):
        if not len(poly):break
        edge=b-a;out=[];prev=poly[-1];dp=cross(edge,prev-a)
        for p in poly:
            d=cross(edge,p-a)
            if (d>=-eps)!=(dp>=-eps) and d!=dp:out.append(prev+(p-prev)*dp/(dp-d))
            if d>=-eps:out.append(p)
            prev=p;dp=d
        poly=np.asarray(out)
    return poly

def planar_contact(a,b,*,distance_tolerance=1e-5,angle_tolerance=1e-6):
    """Largest overlapping opposing planar face; None for absent or point/edge-only contact."""
    if distance_tolerance<=0 or not 0<angle_tolerance<1:raise ValueError('Invalid tolerance')
    best=None
    for n,d,va in facets(a,distance_tolerance*.1):
        for m,e,vb in facets(b,distance_tolerance*.1):
            if n@m>-1+angle_tolerance or max(abs(vb@n+d))>distance_tolerance or max(abs(va@m+e))>distance_tolerance:continue
            origin=va[0];u=np.cross(np.eye(3)[np.argmin(abs(n))],n);u/=np.linalg.norm(u);v=np.cross(n,u);axes=np.stack([u,v],axis=1)
            pa=(va-origin)@axes;pb=(vb-origin)@axes
            p=clip(pa[ConvexHull(pa).vertices],pb[ConvexHull(pb).vertices],distance_tolerance**2)
            if len(p)<3:continue
            q=np.roll(p,-1,axis=0);c=p[:,0]*q[:,1]-p[:,1]*q[:,0];area=c.sum()/2
            if area<=distance_tolerance**2 or (best and area<=best['area']):continue
            center=((p+q)*c[:,None]).sum(axis=0)/(6*area);p=p-center;q=np.roll(p,-1,axis=0);c=p[:,0]*q[:,1]-p[:,1]*q[:,0]
            ix=np.sum(c*(p[:,1]**2+p[:,1]*q[:,1]+q[:,1]**2))/12;iy=np.sum(c*(p[:,0]**2+p[:,0]*q[:,0]+q[:,0]**2))/12;ixy=np.sum(c*(2*p[:,0]*p[:,1]+p[:,0]*q[:,1]+q[:,0]*p[:,1]+2*q[:,0]*q[:,1]))/24
            shift=np.mean(vb@n+d)/2
            best=dict(point=(origin+axes@center+shift*n).tolist(),normal=n.tolist(),axis_u=u.tolist(),axis_v=v.tolist(),area=float(area),area_moments=[float(ix),float(iy),float(ixy)])
    return best
