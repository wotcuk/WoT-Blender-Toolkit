"""Experimental series-compliance joint geometry model; not a native runtime guarantee.
No source coefficients are needed. Reject unsupported cases instead of guessing.
"""
import math
import struct
import numpy as np
from scipy.spatial import ConvexHull, QhullError
from .havok_connection_codec import frame
from .havok_contact_geometry import clip


def volume_center(vertices):
    v=np.asarray(vertices,dtype=float)
    if v.ndim!=2 or v.shape[1]!=3 or len(v)<4 or not np.isfinite(v).all():
        raise ValueError('Finite solid convex vertices required')
    v=np.unique(v,axis=0);o=v.mean(axis=0)
    try:h=ConvexHull(v)
    except QhullError as exc:raise ValueError("Degenerate convex hull") from exc
    q=v[h.simplices]-o
    dv=np.abs(np.einsum('ij,ij->i',q[:,0],np.cross(q[:,1],q[:,2])))/6
    volume=float(dv.sum())
    if not math.isfinite(volume) or volume<=0:raise ValueError('Degenerate convex volume')
    return o+(dv@q.sum(axis=1))/(4*volume)


def section_polygon(vertices,origin,basis):
    p=np.unique(np.asarray(vertices,dtype=float),axis=0)-origin
    h=ConvexHull(p);e=np.unique(np.sort(np.stack([h.simplices[:,0:2],h.simplices[:,1:3],h.simplices[:,[2,0]]]).reshape(-1,2),axis=1),axis=0)
    d=p@basis[:,2];a,b=e.T;mask=d[a]*d[b]<0;a=a[mask];b=b[mask]
    pts=np.concatenate((p[abs(d)<1e-7],(p[a]*d[b,None]-p[b]*d[a,None])/(d[b]-d[a])[:,None]))
    q=np.unique(pts@basis[:,:2],axis=0)
    if len(q)<3 or np.linalg.matrix_rank(q-q.mean(axis=0))<2:raise ValueError('Missing solid section')
    return q[ConvexHull(q).vertices]


def polygon_moments(p):
    if len(p)<3:raise ValueError('No overlapping section')
    q=np.roll(p,-1,axis=0);c=p[:,0]*q[:,1]-p[:,1]*q[:,0];area=float(c.sum()/2)
    if area<=1e-10:raise ValueError('No positive overlapping area')
    centroid=((p+q)*c[:,None]).sum(axis=0)/(6*area)
    p=p-centroid;q=np.roll(p,-1,axis=0);c=p[:,0]*q[:,1]-p[:,1]*q[:,0]
    ix=float(np.sum(c*(p[:,1]**2+p[:,1]*q[:,1]+q[:,1]**2))/12)
    iy=float(np.sum(c*(p[:,0]**2+p[:,0]*q[:,0]+q[:,0]**2))/12)
    return area,centroid,ix,iy


def stiffness(area,center_a,center_b,origin,basis,elasticity_a,elasticity_b):
    """Series-compliance model; equal E reduces to prior formula. Mixed E is a physical authoring model, not verified native equivalence."""
    R=frame(basis);o=np.asarray(origin,dtype=float);a=np.asarray(center_a,dtype=float);b=np.asarray(center_b,dtype=float)
    if any(v.shape!=(3,) or not np.isfinite(v).all() for v in (o,a,b)):
        raise ValueError('Invalid coordinates')
    area=float(area);ea=float(elasticity_a);eb=float(elasticity_b)
    if not np.isfinite([area,ea,eb]).all() or area<=0 or ea<=0 or eb<=0:
        raise ValueError('Positive area and positive elasticities required')
    distances=(abs(float((a-o)@R[:,2])),abs(float((b-o)@R[:,2])))
    if sum(distances)<=1e-12:raise ValueError('Zero connection depth')
    k=area/(2*(distances[0]/ea+distances[1]/eb))
    if not math.isfinite(k):raise ValueError('Stiffness overflow')
    return k,distances


def half_word(x):
    x=float(x)
    if not math.isfinite(x) or not 0<=x<=65504:raise ValueError('Outside finite positive binary16 range')
    raw=struct.pack('<e',x)
    if x>0 and struct.unpack('<e',raw)[0]==0:raise ValueError('Binary16 underflow')
    return struct.unpack('<H',raw)[0]


def bounded_half_word(x):
    """Finite positive binary16 saturation policy for automatic authoring.
    Report clamping instead of creating infinite/zero stiffness or area.
    """
    import warnings
    x=float(x)
    if not math.isfinite(x) or x<=0:raise ValueError('Positive finite value required')
    y=min(max(x,2**-24),65504.)
    if x!=y:warnings.warn('Connection binary16 range: %g limited to %g'%(x,y),RuntimeWarning,stacklevel=2)
    return half_word(y)


def connection_geometry(vertices_a,vertices_b,origin,basis,elasticity_a,elasticity_b):
    """Compute candidates for data[2:4] and centroidal area moments.
    Does not generate angular elasticity, native flags, or elasticity frames.
    Requires common frame; excludes convex margins and special fracture shapes.
    """
    R=frame(basis);o=np.asarray(origin,dtype=float)
    a=volume_center(vertices_a);b=volume_center(vertices_b)
    p=section_polygon(vertices_a,o,R);q=section_polygon(vertices_b,o,R)
    area,c,ix,iy=polygon_moments(clip(p,q,1e-12))
    k,d=stiffness(area,a,b,o,R,elasticity_a,elasticity_b)
    return dict(area=area,section_center=o+R[:,:2]@c,inertia_xx=ix,inertia_yy=iy,stiffness=k,depths=d,data_words=[0,15360,half_word(area),half_word(k)])
