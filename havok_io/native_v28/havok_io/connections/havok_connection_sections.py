"""Experimental explicit slab contact geometry, not verified Havok policy.
Clip a convex hull by a slab and project to the connection plane. Zero half
width is the exact plane section. No original native coefficients used.
"""
import numpy as np
from scipy.spatial import ConvexHull, QhullError
from .havok_connection_codec import frame
from .havok_contact_geometry import clip


def prepare(vertices):
    p=np.asarray(vertices,dtype=float)
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<4 or not np.isfinite(p).all():
        raise ValueError('Finite solid convex vertices required')
    p=np.unique(p,axis=0)
    try:h=ConvexHull(p-p.mean(axis=0))
    except QhullError as e:raise ValueError('Degenerate solid') from e
    s=h.simplices
    e=np.unique(np.sort(np.concatenate([s[:,[0,1]],s[:,[1,2]],s[:,[2,0]]]),axis=1),axis=0)
    return p,e


def local_coordinates(prepared,origin,basis):
    p,e=prepared; R=frame(basis); o=np.asarray(origin,dtype=float)
    if o.shape!=(3,) or not np.isfinite(o).all():raise ValueError('Invalid origin')
    return (p-o)@R,e


def slab_polygon(local,half_width=0.):
    p,e=local; w=float(half_width)
    if not np.isfinite(w) or w<0:raise ValueError('Invalid half width')
    a,b=e.T; d=p[:,2]; tol=max(float(np.ptp(p,axis=0).max())*1e-12,1e-14)
    pts=[p[(d>=-w-tol)&(d<=w+tol),:2]]
    for z in sorted(set((-w,w))):
        s=d-z; mask=((s[a]<0)&(s[b]>0))|((s[a]>0)&(s[b]<0)); i,j=a[mask],b[mask]
        pts.append((p[i,:2]*s[j,None]-p[j,:2]*s[i,None])/(s[j]-s[i])[:,None])
    q=np.unique(np.concatenate(pts,axis=0),axis=0)
    if len(q)<3:return None
    try:return q[ConvexHull(q-q.mean(axis=0)).vertices]
    except QhullError:return None


def section_moments(poly):
    if poly is None or len(poly)<3:return None
    p=np.asarray(poly,dtype=float);base=p.mean(axis=0);p=p-base;q=np.roll(p,-1,axis=0); c=p[:,0]*q[:,1]-p[:,1]*q[:,0]; A=float(c.sum()/2)
    if A<=0:return None
    centroid=((p+q)*c[:,None]).sum(axis=0)/(6*A);p=p-centroid;q=np.roll(p,-1,axis=0);c=p[:,0]*q[:,1]-p[:,1]*q[:,0]
    ix=np.sum(c*(p[:,1]**2+p[:,1]*q[:,1]+q[:,1]**2))/12
    iy=np.sum(c*(p[:,0]**2+p[:,0]*q[:,0]+q[:,0]**2))/12
    ixy=np.sum(c*(2*p[:,0]*p[:,1]+p[:,0]*q[:,1]+q[:,0]*p[:,1]+2*q[:,0]*q[:,1]))/24
    return dict(area=A,centroid=(centroid+base).tolist(),ix=float(ix),iy=float(iy),ixy=float(ixy))


def shared_section(local_a,local_b,width_a=0.,width_b=0.):
    a=slab_polygon(local_a,width_a); b=slab_polygon(local_b,width_b)
    if a is None or b is None:return None
    scale=max(float(np.ptp(a,axis=0).max()),float(np.ptp(b,axis=0).max()),1e-12)
    return section_moments(clip(a,b,scale**2*1e-12))


def union_moments(polygons):
    """Integrate the planar union of convex polygons. Sweep all vertex/edge
    intersection x events; within a slab each boundary is linear. Three-point
    Gaussian quadrature integrates all moments through degree three exactly.
    No optional GIS dependency and no double counting overlapping parts.
    """
    pp=[np.asarray(p,float) for p in polygons if p is not None and len(p)>=3]
    if not pp:return None
    base=np.concatenate(pp).mean(axis=0);pp=[p-base for p in pp]
    edges=[];events=[]
    for p in pp:
        events.extend(p[:,0]);ee=[]
        for a,b in zip(p,np.roll(p,-1,axis=0)):
            if a[0]==b[0]:continue
            lo,hi=sorted((a[0],b[0]));m=(b[1]-a[1])/(b[0]-a[0]);c=a[1]-m*a[0];ee.append((lo,hi,m,c))
        edges.append(ee)
    flat=[e for ee in edges for e in ee]
    for i,(l,h,m,c) in enumerate(flat):
        for l2,h2,m2,c2 in flat[i+1:]:
            if m==m2 or max(l,l2)>=min(h,h2):continue
            x=(c2-c)/(m-m2)
            if max(l,l2)<x<min(h,h2):events.append(x)
    xs=sorted(set(events));result=np.zeros(6)
    # Integrals [A, xA, yA, y^2 A, x^2 A, xyA].
    for l,h in zip(xs,xs[1:]):
        if h<=l:continue
        mid=(l+h)/2;half=(h-l)/2
        for q,w in ((-np.sqrt(3/5),5/9),(0.,8/9),(np.sqrt(3/5),5/9)):
            x=mid+half*q;intervals=[]
            for ee in edges:
                yy=[m*x+c for lo,hi,m,c in ee if lo<x<hi]
                if len(yy)>=2:intervals.append((min(yy),max(yy)))
            merged=[]
            for a,b in sorted(intervals):
                if merged and a<=merged[-1][1]:merged[-1]=(merged[-1][0],max(merged[-1][1],b))
                else:merged.append((a,b))
            for a,b in merged:
                dy=b-a;y=(b*b-a*a)/2;yy=(b**3-a**3)/3
                result+=half*w*np.array([dy,x*dy,y,yy,x*x*dy,x*y])
    A,x,y,ix,iy,ixy=result
    if A<=0:return None
    c=np.array([x,y])/A
    return dict(area=float(A),centroid=(c+base).tolist(),ix=float(ix-A*c[1]**2),iy=float(iy-A*c[0]**2),ixy=float(ixy-A*c[0]*c[1]))


def compound_section(parts_a,parts_b,origin,basis,half_width):
    """Intersect the unions of both endpoint cross sections without bridging gaps."""
    def polygons(parts):
        return [p for v,r in parts if (p:=slab_polygon(local_coordinates(prepare(v),origin,basis),half_width+r)) is not None]
    a,b=polygons(parts_a),polygons(parts_b);intersections=[]
    for p in a:
        for q in b:
            if np.any(p.max(axis=0)<q.min(axis=0)) or np.any(q.max(axis=0)<p.min(axis=0)):continue
            scale=max(float(np.ptp(p,axis=0).max()),float(np.ptp(q,axis=0).max()),1e-12)
            v=clip(p,q,scale**2*1e-12)
            if v is not None and len(v)>=3:intersections.append(v)
    return union_moments(intersections)
