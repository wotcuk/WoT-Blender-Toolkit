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
            from .havok_io.havok_mass_compiler import convex_solid
            return convex_solid(p,density=rho)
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


def region_geometry(vertices,faces=None):
    """Use evaluated mesh faces; old point-only API reconstructs a hull.
    Exact-coordinate welding and removal of zero-area triangles are limited
    to Easy's metadata-free meshes. No surface area or shape is approximated.
    """
    from .havok_io.havok_mass_compiler import hull_triangles
    p=np.asarray(vertices,dtype=np.float32).astype(float)
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<3 or not np.isfinite(p).all():raise ValueError('Region needs finite mesh vertices')
    if faces is None:
        p,faces=hull_triangles(p)
    if not len(faces):raise ValueError('Region needs mesh faces')
    p,inv=np.unique(p,axis=0,return_inverse=True);out=[];skipped=0
    for f in faces:
        if len(f)<3 or any(not isinstance(i,(int,np.integer)) or not 0<=i<len(inv) for i in f):raise ValueError('Invalid Region face index')
        # Evaluated Blender input is triangulated already. Legacy n-gons
        # retain the same fan convention used elsewhere in the compiler.
        for j in range(1,len(f)-1):
            t=[int(inv[i]) for i in (f[0],f[j],f[j+1])];a,b,c=p[t]
            if len(set(t))<3 or not np.any(np.cross(b-a,c-a)):
                skipped+=1;continue
            out.append(t)
    if not out:raise ValueError('Region has no positive-area collision triangles')
    if skipped:print('[Havok Easy Region] Ignored %d zero-area triangles during export'%skipped)
    used=sorted({i for f in out for i in f});remap={i:j for j,i in enumerate(used)}
    return p[used].tolist(),[[remap[i] for i in f] for f in out]


def region_mass(vertices,triangles,density,thickness):
    """One mass calculation per connected shell. Repair winding for moments
    only; do not modify authored collision faces, tags, or Blender data.
    Open/nonmanifold shells use their own support hull. Planar shells use
    area times thickness. Independent shells never bridge empty space.
    """
    from collections import defaultdict
    from .havok_io.havok_mass_compiler import solid,combine,convex_solid
    from .havok_io.havok_triangle_mass import triangle_mass
    edges=defaultdict(list);adj=defaultdict(list)
    for j,t in enumerate(triangles):
        for a,b in zip(t,t[1:]+t[:1]):edges[min(a,b),max(a,b)].append((j,a<b))
    for e in edges.values():
        # Link by shared edge, even on a nonmanifold surface, but only
        # a two-face edge can determine a consistent winding constraint.
        j,sign=e[0]
        for k,other in e[1:]:
            relation=(sign==other);adj[j].append((k,relation));adj[k].append((j,relation))
    left=set(range(len(triangles)));parts=[];methods=[]
    while left:
        start=min(left);left.remove(start);flip={start:False};todo=[start];valid=True
        while todo:
            j=todo.pop()
            for k,relation in adj[j]:
                expect=flip[j]^relation
                if k in flip:
                    if flip[k]!=expect:valid=False
                else:flip[k]=expect;left.discard(k);todo.append(k)
        fs=[triangles[j][::-1] if flip[j] else triangles[j] for j in sorted(flip)]
        used=np.unique(np.asarray(fs));p=vertices[used]
        # Strict integration still rejects open/nonmanifold boundaries.
        if valid:
            try:parts.append(solid(vertices,fs,density=density));methods.append('solid');continue
            except ValueError:pass
        try:parts.append(convex_solid(p,density=density));methods.append('hull');continue
        except ValueError:
            if np.linalg.matrix_rank(p-p.mean(0))>=3:raise
        parts.append(combine([triangle_mass(vertices[list(t)],density,thickness) for t in fs]));methods.append('surface')
    if any(x!='solid' for x in methods):print('[Havok Region Mass] '+', '.join(methods)+' (collision faces retained)')
    return combine(parts)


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
    if policy not in ('solid_or_surface','solid','surface','solid_or_hull'):raise ValueError('Invalid mesh mass policy')
    if policy=='solid_or_hull':return region_mass(unique,tri,rho,thick)
    if policy!='surface':
        try:return solid(unique,tri,density=rho)
        except ValueError:
            if policy=='solid':raise
    return combine([triangle_mass(unique[list(t)],rho,thick) for t in tri])
