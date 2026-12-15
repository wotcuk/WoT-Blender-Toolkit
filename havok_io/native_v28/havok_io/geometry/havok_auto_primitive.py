"""Conservative export-only recognition of native solid collision primitives.

No Blender mutations. Convex inputs already mean their support hull; Surface
inputs must additionally be a closed convex, consistently wound triangle shell
with no per-face semantics. Curved fits are approximations, not lossless. Regular prisms may be
intentionally rounded to a cylinder even with very coarse polygon caps.
"""
import itertools
import math
import numpy as np
from scipy.spatial import ConvexHull, QhullError
from . import havok_primitive_compiler as prim

MAX_POINTS = 8192
CURVE_ERROR = .015  # sphere and capsule error limit
MIN_CYLINDER_CAP_VERTICES = 5  # regular pentagonal prism and above

def _surface_ok(s, p, inv, h, tol):
    faces=s.get('faces',[])
    if not faces or len(faces)>32768:return False
    tags=s.get('tags');inter=s.get('interior')
    if tags is not None and (len(tags)!=len(faces) or any(t!=65535 for t in tags)):return False
    if inter is not None and (len(inter)!=len(faces) or any(len(row)!=len(f)-2 or any(row) for f,row in zip(faces,inter))):return False
    edges={};volume=0.; used=set(); eq=h.equations
    for f in faces:
        if len(f) not in (3,4) or any(not isinstance(i,(int,np.integer)) or i<0 or i>=len(inv) for i in f):return False
        ids=[int(inv[i]) for i in f]
        if len(set(ids))!=len(ids):return False
        used.update(ids)
        for j in range(1,len(ids)-1):
            a,b,c=ids[0],ids[j],ids[j+1];q=p[[a,b,c]]
            if np.linalg.norm(np.cross(q[1]-q[0],q[2]-q[0]))<=tol*tol:return False
            # All three vertices must lie on a single supporting hull plane.
            if not np.any(np.max(np.abs(q@eq[:,:3].T+eq[:,3]),axis=0)<=tol):return False
            volume+=float(q[0]@np.cross(q[1],q[2]))/6
            for u,v in ((a,b),(b,c),(c,a)):
                key=(min(u,v),max(u,v));n,balance=edges.get(key,(0,0));edges[key]=(n+1,balance+(1 if u<v else -1))
    return (len(used)==len(p) and all(x==(2,0) for x in edges.values()) and
            math.isclose(abs(volume),h.volume,rel_tol=2e-5,abs_tol=tol**3))

def _box(q,h,tol):
    if len(q)<8:return None
    # Rank large supporting planes first; tiny sliver facets from float32
    # loop cuts must not hide an otherwise exact rectangular solid.
    t=h.points[h.simplices];area=np.linalg.norm(np.cross(t[:,1]-t[:,0],t[:,2]-t[:,0]),axis=1)
    normals=h.equations[:,:3];axes=[]
    for j in np.argsort(-area,kind='stable'):
        n=normals[j]
        if not any(abs(n@a)>1-1e-9 for a in axes):axes.append(n)
        if len(axes)==12:break
    signs=np.asarray(list(itertools.product((-1,1),repeat=3)))
    for a,b in itertools.combinations(axes,2):
        if abs(a@b)>2e-6:continue
        b=b-(a@b)*a;b/=np.linalg.norm(b);R=np.array([a,b,np.cross(a,b)])
        x=q@R.T;lo=x.min(0);hi=x.max(0);e=(hi-lo)/2;c=(hi+lo)/2
        if min(e)<=tol:continue
        errors=[float(np.min(np.linalg.norm(x-(c+e*sign),axis=1))) for sign in signs]
        if max(errors)<=tol:
            return dict(kind='Box',center=c@R,half_extents=e,axes=R),max(errors)
    return None

def _sphere(q,h,tol):
    if len(q)<42:return None
    # Centered linear sphere fit, verified against all support vertices and planes.
    c=np.linalg.lstsq(np.column_stack((2*q,np.ones(len(q)))),np.sum(q*q,axis=1),rcond=None)[0][:3]
    d=np.linalg.norm(q-c,axis=1);r=float(d.mean())
    if r<=tol or max(abs(d-r))>max(tol,r*2e-5):return None
    distances=-(h.equations[:,:3]@c+h.equations[:,3]);err=max(float(max(abs(d-r))),r-float(distances.min()))
    if distances.min()<=0 or err>CURVE_ERROR*r:return None
    return dict(kind='Sphere',center=c,radius=r),err

def _cylinder(q,h,tol):
    if len(q)<2*MIN_CYLINDER_CAP_VERTICES or len(q)%2:return None
    # A cylinder's cap normals repeat across many coplanar hull triangles.
    # Prioritize those normals, without relying on PCA (fails for equal inertia).
    normals=h.equations[:,:3].copy()
    major=np.argmax(abs(normals),axis=1)
    normals*=np.where(normals[np.arange(len(normals)),major]<0,-1.,1.)[:,None]
    _,indices,counts=np.unique(np.round(normals,5),axis=0,return_index=True,return_counts=True)
    # Skinny cap triangles can give noisy float32 normals. Try the largest
    # hull triangles and SVD axes too, while retaining all geometric checks.
    triangles=h.points[h.simplices]
    area=np.linalg.norm(np.cross(triangles[:,1]-triangles[:,0],triangles[:,2]-triangles[:,0]),axis=1)
    candidates=np.vstack((normals[indices[np.argsort(-counts,kind='stable')[:12]]],
                          normals[np.argsort(-area,kind='stable')[:12]],
                          np.linalg.svd(q,full_matrices=False)[2]))
    for u in candidates:
        z=q@u;lo,hi=float(z.min()),float(z.max());length=hi-lo
        if length<=tol:continue
        low=abs(z-lo)<=tol;high=abs(z-hi)<=tol
        if not np.all(low|high) or low.sum()!=high.sum() or low.sum()<MIN_CYLINDER_CAP_VERTICES:continue
        v=np.eye(3)[np.argmin(abs(u))];v=np.cross(u,v);v/=np.linalg.norm(v);w=np.cross(u,v)
        xy=np.column_stack((q@v,q@w));c=np.linalg.lstsq(np.column_stack((2*xy,np.ones(len(q)))),np.sum(xy*xy,axis=1),rcond=None)[0][:2]
        xy-=c;radii=np.linalg.norm(xy,axis=1);r=float(radii.mean())
        if r<=tol or max(abs(radii-r))>max(tol,r*2e-5):continue
        a=np.sort(np.mod(np.arctan2(xy[low,1],xy[low,0]),2*np.pi));b=np.sort(np.mod(np.arctan2(xy[high,1],xy[high,0]),2*np.pi))
        step=2*np.pi/len(a);gaps=np.diff(np.r_[a,a[0]+2*np.pi]);other=np.diff(np.r_[b,b[0]+2*np.pi])
        if max(abs(gaps-step))>2e-4 or max(abs(other-step))>2e-4:continue
        if abs((b[0]-a[0]+step/2)%step-step/2)>2e-4:continue
        err=float(max(abs(radii-r)))+r*(1-math.cos(float(max(gaps))/2))+r*(1-math.cos(math.pi/64))
        # A regular prism is an intentional cylinder proxy, including n=5.
        # The angular/radius/alignment checks above still reject irregular,
        # tapered or twisted prisms. Report the full approximation error but
        # do not reject the expected polygon-to-circle difference.
        axis=c[0]*v+c[1]*w
        return dict(kind='Cylinder',a=axis+lo*u,b=axis+hi*u,radius=r),err
    return None

def _capsule(q,h,tol):
    # A capsule is the Minkowski sum of a line segment and a sphere.
    # This game schema represents that support map as a two-point Convex
    # with radius and flags=1, not an invented hknpCapsuleShape TYPE.
    if len(q)<48:return None
    _,_,axes=np.linalg.svd(q-q.mean(0),full_matrices=False)
    for u in axes:
        z=q@u;lo,hi=float(z.min()),float(z.max());mid=(lo+hi)/2
        v=np.eye(3)[np.argmin(abs(u))];v=np.cross(u,v);v/=np.linalg.norm(v);w=np.cross(u,v)
        xy=np.column_stack((q@v,q@w))
        # Fit the circular equatorial rings, then verify the entire surface.
        # The outermost radial samples supply the equator estimate.
        c=np.linalg.lstsq(np.column_stack((2*xy,np.ones(len(q)))),np.sum(xy*xy,axis=1),rcond=None)[0][:2]
        for _ in range(3):
            d=np.linalg.norm(xy-c,axis=1);ring=abs(z-mid)<=max((hi-lo)/2-float(d.max()),tol)+tol
            if ring.sum()<24:break
            x=xy[ring];c=np.linalg.lstsq(np.column_stack((2*x,np.ones(len(x)))),np.sum(x*x,axis=1),rcond=None)[0][:2]
        d=np.linalg.norm(xy-c,axis=1);r=float(d.max());half=(hi-lo)/2-r
        if r<=tol or half<=max(tol,r*.05):continue
        axis=c[0]*v+c[1]*w;center=axis+mid*u;a=center-half*u;b=center+half*u
        dz=np.maximum(abs(z-mid)-half,0);rad=np.hypot(d,dz)
        if max(abs(rad-r))>max(tol,r*3e-5):continue
        n=h.equations[:,:3];support=np.maximum(n@a,n@b)+r
        gap=support+h.equations[:,3];err=max(float(np.max(abs(gap))),float(max(abs(rad-r))))
        if err>CURVE_ERROR*r:continue
        return dict(kind='Convex',mode='points',vertices=np.array([a,b]),convex_radius=r,flags=1),err
    return None


def _planar_surface(s,p,inv,tol):
    # Only a single consistently wound, hole-free, convex planar patch.
    # Check topology and the complete boundary, not just the vertex hull.
    if len(p)<3:return None
    faces=s.get('faces',[]);tags=s.get('tags');inter=s.get('interior')
    if not faces or len(faces)>32768:return None
    if tags is not None and (len(tags)!=len(faces) or any(t!=65535 for t in tags)):return None
    if inter is not None and (len(inter)!=len(faces) or any(len(row)!=len(f)-2 or any(row) for f,row in zip(faces,inter))):return None
    _,_,R=np.linalg.svd(p,full_matrices=False);q=p@R[:2].T
    plane_error=float(max(abs(p@R[2])))
    if plane_error>tol:return None
    h=ConvexHull(q);edges={};area=0.;sign=0;used=set()
    for f in faces:
        if len(f) not in (3,4) or any(not isinstance(i,(int,np.integer)) or not 0<=i<len(inv) for i in f):return None
        ids=[int(inv[i]) for i in f]
        if len(set(ids))!=len(ids):return None
        used.update(ids)
        for j in range(1,len(ids)-1):
            a,b,c=ids[0],ids[j],ids[j+1];x,y=q[b]-q[a],q[c]-q[a];A=float(x[0]*y[1]-x[1]*y[0])/2
            if abs(A)<=tol*tol or (sign and A*sign<=0):return None
            sign=1 if A>0 else -1;area+=abs(A)
            for u,v in ((a,b),(b,c),(c,a)):
                key=(min(u,v),max(u,v));count,balance=edges.get(key,(0,0));edges[key]=(count+1,balance+(1 if u<v else -1))
    if len(used)!=len(p) or not math.isclose(area,h.volume,rel_tol=2e-6,abs_tol=tol*tol):return None
    border={}
    for (u,v),(count,balance) in edges.items():
        if (count,balance)==(2,0):continue
        if count!=1 or abs(balance)!=1:return None
        if balance<0:u,v=v,u
        if u in border:return None
        border[u]=v
        if not np.any(np.max(abs(q[[u,v]]@h.equations[:,:2].T+h.equations[:,2]),axis=0)<=tol):return None
    if not border or set(border)!=set(border.values()):return None
    start=next(iter(border));loop=[];u=start
    while u not in loop:
        loop.append(u);u=border[u]
    if u!=start or len(loop)!=len(border) or not set(h.vertices)<=set(loop):return None
    corners=[i for i in loop if i in set(h.vertices)]
    if len(corners)==3:
        return dict(kind='Triangle',vertices=p[corners]),plane_error
    if len(corners)>255:return None
    from .havok_convex_rebuild import planar_convex
    planar_convex(p[corners],distance_tolerance=tol)
    return dict(kind='Convex',mode='planar',vertices=p[corners],distance_tolerance=tol,flags=67),plane_error


def recognize(s, *, curved=True, planar=False):
    kind=s['kind']
    mode=s.get('mode','solid')
    if kind not in ('Convex','CompressedMesh') or mode not in ('solid','planar') or (mode=='planar' and (kind!='Convex' or not planar)) or s.get('convex_radius',0)!=0:return None
    if any(p.get('type') not in {'hknpDestructionShapeName','hknpDestructionShapeUuid','hknpDestructionShapeProperties','hkndDestructibleMeshBinding'} for p in s.get('imported_shape_properties',[])):return None
    if kind=='Convex' and s.get('flags') not in (None,67,323,2115,2371):return None
    if kind=='CompressedMesh' and s.get('tags') is not None and any(t!=65535 for t in s['tags']):return None
    if kind=='CompressedMesh' and s.get('interior') is not None and any(any(row) for row in s['interior']):return None
    if s.get('shape_mass_cache') not in (None,False,'geometry','core'):return None
    if s.get('mesh_mass_policy')=='surface':return None
    try:
        p=np.asarray(s['vertices'],dtype=np.float32).astype(float)
        if p.ndim!=2 or p.shape[1]!=3 or not 3<=len(p)<=MAX_POINTS or not np.isfinite(p).all():return None
        p,inv=np.unique(p,axis=0,return_inverse=True);origin=p.mean(0);p-=origin
        extent=float(np.ptp(p,axis=0).max());tol=max(extent*3e-6,1e-9)
        if extent<=tol or len(p)<3:return None
        if mode=='planar':
            if s.get('shape_mass_cache') or s.get('flags') not in (None,67):return None
            from .havok_convex_rebuild import planar_convex
            g=planar_convex(p,distance_tolerance=min(tol,float(s['distance_tolerance'])))
            if len(g['vertices'])!=3:return None
            return dict(kind='Triangle',vertices=(np.asarray(g['vertices'])+origin).tolist()),g['plane_error']
        if planar and kind=='CompressedMesh' and not s.get('shape_mass_cache') and np.linalg.svd(p,compute_uv=False)[-1]<=tol:
            fit=_planar_surface(s,p,inv,tol)
            if fit is None:return None
            params,error=fit;params['vertices']=(params['vertices']+origin).tolist()
            return params,error
        if len(p)<4:return None
        h=ConvexHull(p);q=p[h.vertices]
        fit=_box(q,h,tol)
        if fit is None and curved:fit=_sphere(q,h,tol) or _cylinder(q,h,tol) or _capsule(q,h,tol)
        if fit is None:return None
        if kind=='CompressedMesh' and not _surface_ok(s,p,inv,h,tol):return None
        params,error=fit
        for key in ('center','a','b','vertices'):
            if key in params:params[key]=params[key]+origin
        params={k:v.tolist() if isinstance(v,np.ndarray) else v for k,v in params.items()}
        # Use the existing writer's geometry checks before replacing anything.
        k=params['kind']
        if k=='Box':prim.box(params['center'],params['half_extents'],params['axes'])
        elif k=='Sphere':prim.sphere(params['center'],params['radius'])
        elif k=='Cylinder':prim.cylinder(params['a'],params['b'],params['radius'])
        else:prim.point_convex(params['vertices'])
        return params,error
    except (ValueError, QhullError, np.linalg.LinAlgError, TypeError, OverflowError, KeyError):return None
