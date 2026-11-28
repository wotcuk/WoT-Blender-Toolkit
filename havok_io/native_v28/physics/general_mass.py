"""Deterministic geometry-based mass policy for editable WoT assets.
Density is an input; body mass is normalized separately. Thin surfaces use an
explicit modelling thickness (default 1 mm), not a source-tensor search.
"""
import numpy as np
from .havok_io import havok_primitive_compiler as prim
from .havok_io.havok_planar_mass import planar_mass
from .havok_io.havok_triangle_mass import triangle_mass
from .havok_io.havok_polygon_hull import polygon_hull

def geometry_mass(kind,g,density,radius=0.,thickness=.001):
    rho=float(density);thickness=float(thickness)
    if not np.isfinite(rho) or rho<=0 or not np.isfinite(thickness) or thickness<=0:raise ValueError('Invalid mass density/thickness')
    if kind=='Triangle':return triangle_mass(g['vertices'],rho,thickness)
    if kind=='Convex':
        p=np.asarray(g['vertices'],float);rank=min(len(p)-1,np.linalg.matrix_rank(p-p.mean(0)))
        if g.get('planar') or rank==2:return planar_mass(p,rho,thickness)
        if rank==3:
            # Integrate Qhull triangles directly. Plane merging is a collision
            # representation concern, not a mass-integration requirement.
            from scipy.spatial import ConvexHull
            from .havok_io.havok_mass_compiler import solid
            o=p.mean(0);e=np.ptp(p,axis=0);h=ConvexHull((p-o)/e);faces=[]
            for f,eq in zip(h.simplices,h.equations):
                a,b,c=p[f];face=list(map(int,f))
                if np.cross(b-a,c-a)@(eq[:3]/e)<0:face.reverse()
                faces.append(face)
            return solid(p,faces,density=rho)
        # A lower-dimensional point/line has no solid volume. Model a
        # finite-radius sphere or capsule, using the declared thickness if no radius.
        r=max(float(radius),thickness/2);c=p.mean(0)
        if rank==0:return prim.mass_from_geometry('Sphere',prim.sphere(c,r),rho)
        _,_,axes=np.linalg.svd(p-c,full_matrices=False);u=axes[0];t=(p-c)@u;h=float(np.ptp(t));c=c+(t.min()+t.max())/2*u
        mc=rho*np.pi*r*r*h;ms=rho*4*np.pi*r**3/3;P=np.outer(u,u)
        # Two hemispheres: transverse moment includes centroid displacement.
        axial=mc*r*r/2+2*ms*r*r/5
        transverse=mc*(3*r*r+h*h)/12+ms*(2*r*r/5+h*h/4+3*h*r/8)
        return dict(mass=mc+ms,volume=(mc+ms)/rho,center=c,inertia=transverse*(np.eye(3)-P)+axial*P)
    return prim.mass_from_geometry(kind,g,rho)

def imported_density(m,sid):
    from .blender_destruction_live import rows,typ
    from .native_motion_model import row_values as val
    refs=[x['$.object'] for x in rows(m,val(m,sid)['$.properties.properties']) if typ(m,x['$.object'])=='hknpShapeMassProperties']
    if not refs:return None
    if len(refs)!=1:raise ValueError('Duplicate mass cache')
    p=val(m,refs[0]);a=p['$.compressedMassProperties.mass'];v=p['$.compressedMassProperties.volume']
    return float(a/v) if a>0 and v>0 and np.isfinite(a/v) else 1.


def mesh_mass(vertices,faces,density,thickness=.001,*,policy='solid_or_surface'):
    from .havok_io.havok_mass_compiler import solid,combine
    v=np.asarray(vertices,float);rho=float(density);thick=float(thickness)
    if not np.isfinite(v).all() or not np.isfinite([rho,thick]).all() or min(rho,thick)<=0:raise ValueError('Invalid mesh mass inputs')
    unique,remap=np.unique(v,axis=0,return_inverse=True);tri=[]
    for f in faces:
        for j in range(1,len(f)-1):
            t=tuple(int(remap[k]) for k in (f[0],f[j],f[j+1]));a,b,c=unique[list(t)]
            if np.linalg.norm(np.cross(b-a,c-a))>0:tri.append(t)
    if not tri:raise ValueError('No positive-area mesh for mass')
    if policy not in ('solid_or_surface','solid','surface'):raise ValueError('Invalid mesh mass policy')
    if policy!='surface':
        try:return solid(unique,tri,density=rho)
        except ValueError:
            if policy=='solid':raise
    return combine([triangle_mass(unique[list(t)],rho,thick) for t in tri])
