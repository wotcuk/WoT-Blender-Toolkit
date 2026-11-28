"""Semantic inputs for native Box, Sphere and Cylinder and low-dimensional Convex.
Native topology is never copied. Unsupported mass conventions fail closed.
"""
import numpy as np
from scipy.spatial import ConvexHull
from .havok_io import havok_primitive_compiler as prim
from .havok_io.havok_rounded_mass import rounded_box, rounded_polygon_cylinder
from .havok_io.havok_convex_rebuild import planar_convex

KINDS={'hknpBoxShape':'Box','hknpSphereShape':'Sphere','hknpCylinderShape':'Cylinder'}

def points(m,sid):
    from .blender_rigid_import import values
    ar=values(m,sid)['$.hull.vertices']
    return np.array([[values(m,ar,j)['$.'+k] for k in 'xyz'] for j in range(m['records'][ar]['count'])])

def preview(m,sid):
    p=points(m,sid)
    if len(p)<3:return p.tolist(),[]
    q=p-p.mean(axis=0);s=np.linalg.svd(q,compute_uv=False);tol=max(np.ptp(p,axis=0).max()*3e-6,1e-7)
    if s[-1]<=tol:
        if s[1]<=tol:
            if np.linalg.matrix_rank(q)==3:
                from .havok_io.havok_polygon_hull import exact_triangular_hull
                g=exact_triangular_hull(p);return g['vertices'],g['polygons']
            if np.linalg.matrix_rank(q)<2:return p.tolist(),[]
        g=planar_convex(p,distance_tolerance=tol);return g['vertices'],[list(range(len(g['vertices'])))]
    from ..havok_mesh_edit_policy import preview_faces
    try:return p.tolist(),preview_faces(p)
    except (ValueError,KeyError):return p.tolist(),ConvexHull(q).simplices.tolist()

def cache_mass(k,g,r,rho,policy):
    if policy=='core' or k=='Sphere':return prim.mass_from_geometry(k,g,rho)
    if policy=='expanded_box' and k=='Box':
        # Native thin Box caches can use the radius-expanded OBB rather than
        # the Minkowski-rounded surface. Axes are rows of the local frame.
        o=g['obb'];e=np.asarray([o[3],o[7],o[11]],float)+float(r);R=np.asarray([o[0:3],o[4:7],o[8:11]],float)
        v=float(8*np.prod(e));m=v*float(rho);J=R.T@np.diag(m*(np.sum(e**2)-e**2)/3)@R
        return dict(volume=v,mass=m,center=np.asarray(o[12:15]),inertia=J)
    if policy=='ideal_cylinder' and k=='Cylinder':
        a,b=np.asarray(g['a'][:3]),np.asarray(g['b'][:3]);d=b-a;h=float(np.linalg.norm(d));u=d/h;R=g['a'][3];v=np.pi*R**2*h;m=rho*v;P=np.outer(u,u)
        return dict(volume=v,mass=m,center=(a+b)/2,inertia=m*(3*R**2+h**2)/12*(np.eye(3)-P)+m*R**2/2*P)
    if policy!='rounded':raise ValueError('Unsupported primitive mass policy')
    if k=='Box':
        o=g['obb'];return rounded_box([o[3],o[7],o[11]],r,rho,o[12:15],[o[0:3],o[4:7],o[8:11]])
    if k=='Cylinder':return rounded_polygon_cylinder(g['a'][:3],g['b'][:3],g['a'][3],r,rho)
    raise ValueError('Unsupported rounded primitive')

def geometry(s):
    k=s['kind'];r=s['convex_radius']
    if k=='Box':return prim.box(s['center'],s['half_extents'],s['axes'])
    if k=='Sphere':return prim.sphere(s['center'],s['radius'])
    return prim.cylinder(s['a'],s['b'],s['radius'],convex_radius=r)

def template(m,sid):
    from .blender_rigid_import import values,source_cache
    t=m['types'][m['records'][sid]['type']]['name'];k=KINDS[t];v=values(m,sid);r=v['$.convexRadius'];p=points(m,sid)
    if (v['$.type'],v['$.dispatchType'],v['$.numShapeKeyBits'])!=(prim_type(k),2,0):raise ValueError('Unsupported primitive fields')
    s=dict(kind=k,density=1.,flags=v['$.flags'],user_data=v['$.userData'],convex_radius=r,max_penetration=v['$.maxAllowedPenetration'])
    if k=='Box':
        o=[v['$.obb[%d]'%i] for i in range(16)];s.update(axes=[o[0:3],o[4:7],o[8:11]],center=o[12:15],half_extents=[o[3],o[7],o[11]])
    elif k=='Sphere':
        if len(p)!=1:raise ValueError('Sphere needs one center vertex')
        s.update(center=p[0].tolist(),radius=r)
    else:
        a=[v['$.a[%d]'%i] for i in range(4)];b=[v['$.b[%d]'%i] for i in range(4)];s.update(a=a[:3],b=b[:3],radius=a[3])
    g=geometry(s)
    # Check the actual source hull agrees with the semantic primitive.
    if k!='Sphere':fit(s,p,np.eye(3))
    if v['$.properties.properties']:
        from .blender_destruction_live import source_mass, property_spec, rows, typ
        from .general_mass import imported_density
        rho=imported_density(m,sid)
        props=[property_spec(m,x['$.object']) for x in rows(m,v['$.properties.properties']) if typ(m,x['$.object'])!='hknpShapeMassProperties']
        if props:s['imported_shape_properties']=props
        if rho is not None:s.update(density=rho,shape_mass_cache='geometry')
    return s

def prim_type(k):return {'Box':5,'Sphere':1,'Cylinder':3}[k]

def fit(s,points,linear):
    """Fit live vertices in destination Shape frame. Source axes are semantic
    orientation inputs, not cached hull topology. Reject distorted primitives."""
    s=dict(s);p=np.asarray(points,float);L=np.asarray(linear,float);k=s['kind'];r=s['convex_radius']
    if not len(p) or not np.isfinite(p).all():raise ValueError('Empty primitive')
    if k=='Sphere':
        if len(p)!=1 or not np.allclose(L.T@L,np.eye(3),atol=2e-6):raise ValueError('Sphere requires single center and rigid transform; edit radius parameter')
        s.update(center=p[0].tolist());return s
    tol=max(np.ptp(p,axis=0).max()*2e-5,2e-6)
    if k=='Box':
        axes=np.asarray(s['axes'])@L.T;axes/=np.linalg.norm(axes,axis=1)[:,None]
        if np.linalg.det(axes)<0:axes[2]*=-1
        if not np.allclose(axes@axes.T,np.eye(3),atol=2e-6):raise ValueError('Sheared box')
        x=p@axes.T;lo=x.min(0);hi=x.max(0);e=(hi-lo)/2;c=(hi+lo)/2
        # Loop cuts/subdivision add points on the same box. The support
        # corners, not the authoring mesh vertex count, define this primitive.
        from itertools import product
        if min(e)<=0 or any(not np.any(np.max(np.abs(x-(c+e*np.asarray(sign))),axis=1)<=tol) for sign in product((-1,1),repeat=3)):
            raise ValueError('Edited Box is not a box; use Edit as Convex for free-form geometry')
        s.update(axes=axes.tolist(),center=(c@axes).tolist(),half_extents=e.tolist())
    else:
        if len(p)>128:
            # Redundant coplanar loop-cut vertices do not change a cylinder.
            try:p=p[ConvexHull(p-p.mean(axis=0)).vertices]
            except Exception:pass  # existing strict primitive validation below
        u=L@(np.asarray(s['b'])-s['a']);u/=np.linalg.norm(u);z=p@u;lo,hi=z.min(),z.max();c=p.mean(0);axis=c-(c@u)*u;rad=np.linalg.norm(p-z[:,None]*u-axis,axis=1);R=float(rad.mean())
        if len(p)!=128 or min(R,hi-lo)<=0 or max(abs(rad-R))>tol or max(np.minimum(abs(z-lo),abs(z-hi)))>tol:raise ValueError('Edited Cylinder is not a regular cylinder; use Edit as Convex for free-form geometry')
        # Check regular rings, not just a pair of coplanar circles.
        v=np.eye(3)[np.argmin(abs(u))];v=np.cross(u,v);v/=np.linalg.norm(v);w=np.cross(u,v)
        for level in (lo,hi):
            ring=p[abs(z-level)<=tol]-axis;ang=np.sort(np.arctan2(ring@w,ring@v));steps=np.diff(np.r_[ang,ang[0]+2*np.pi])
            if len(ang)!=64 or max(abs(steps-2*np.pi/64))>2e-3:raise ValueError('Edited Cylinder ring is irregular')
        s.update(a=(axis+(lo-r)*u).tolist(),b=(axis+(hi+r)*u).tolist(),radius=R+r)
    return s
