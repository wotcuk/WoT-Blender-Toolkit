"""Fresh closed-solid mass properties in a common body coordinate frame.
Signed tetrahedra; detects boundary/winding errors instead of treating every
triangle as positive volume. Non-overlapping components are combined by the
parallel-axis theorem. Uses NumPy (bundled in Blender).
"""
import math,struct
from collections import Counter,defaultdict
import numpy as np
from .havok_export_geometry import pack_vector,unpack_vector,pack_axes,decode_axes,pack_positive_vector


def solid(vertices,triangles,*,density=1.0):
    p=np.asarray(vertices,dtype=np.float64); tris=list(map(tuple,triangles));rho=float(density)
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<4 or not np.isfinite(p).all() or not math.isfinite(rho) or rho<=0:raise ValueError('Invalid solid input')
    if not tris or any(len(f)!=3 or len(set(f))!=3 or any(not isinstance(i,(int,np.integer)) or not 0<=i<len(p) for i in f) for f in tris):raise ValueError('Indexed triangles required')
    edges=Counter(); owners=defaultdict(list)
    for k,f in enumerate(tris):
        a,b,c=p[list(f)]
        if np.linalg.norm(np.cross(b-a,c-a))==0:raise ValueError('Degenerate triangle')
        for a,b in zip(f,f[1:]+f[:1]):edges[a,b]+=1;owners[tuple(sorted((a,b)))].append(k)
    if any(n!=1 or edges[b,a]!=1 for (a,b),n in edges.items()):raise ValueError('Not a consistently oriented closed manifold')
    # Each call is one connected closed boundary. Independent shells should be
    # supplied separately; cavities and self-intersection require explicit CSG.
    adj=defaultdict(set)
    for fs in owners.values():
        if len(fs)!=2:raise ValueError('Nonmanifold edge')
        a,b=fs;adj[a].add(b);adj[b].add(a)
    seen=set();todo=[0]
    while todo:
        k=todo.pop()
        if k not in seen:seen.add(k);todo.extend(adj[k]-seen)
    if len(seen)!=len(tris):raise ValueError('Multiple boundary components; use explicit separate solids')
    ix=np.asarray(tris,dtype=np.intp);o=p[np.unique(ix)].mean(axis=0);t=(p-o)[ix]
    dv=np.einsum('ij,ij->i',t[:,0],np.cross(t[:,1],t[:,2]))/6.;v=float(dv.sum());s=t.sum(axis=1)
    first=np.einsum('i,ij->j',dv,s)/4.
    second=(np.einsum('i,ij,ik->jk',dv,s,s)+np.einsum('i,ilj,ilk->jk',dv,t,t))/20.
    if not math.isfinite(v) or v==0:raise ValueError('Invalid signed volume')
    if v<0:v=-v;first=-first;second=-second
    c=first/v;cov=second-v*np.outer(c,c);I=rho*(np.trace(cov)*np.eye(3)-cov);I=(I+I.T)/2
    if not np.isfinite(I).all() or np.linalg.eigvalsh(I).min()<=0:raise ValueError('Invalid inertia')
    return dict(volume=v,mass=rho*v,center=c+o,inertia=I)


def hull_triangles(vertices):
    """Condition the hull, then orient each facet using its support normal.
    No vertex jitter, no 256-vertex limit (this is also used for mass proxies).
    """
    from scipy.spatial import ConvexHull,QhullError
    p=np.unique(np.asarray(vertices,dtype=float),axis=0)
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<4 or not np.isfinite(p).all():raise ValueError('Convex hull needs four finite points')
    o=p.mean(0);_,s,axes=np.linalg.svd(p-o,full_matrices=False)
    if len(s)!=3 or s[-1]<=s[0]*np.finfo(float).eps*max(len(p),3):raise ValueError('No full dimensional hull')
    tr=axes.T/s
    try:q=ConvexHull((p-o)@tr)
    except QhullError as exc:raise ValueError('No full dimensional hull') from exc
    normals=q.equations[:,:3]@tr.T;faces=[]
    for f,n in zip(q.simplices,normals):
        f=list(map(int,f));a,b,c=p[f]
        if np.cross(b-a,c-a)@n<0:f.reverse()
        faces.append(f)
    return p,faces


def convex_solid(vertices,*,density=1.):
    p,f=hull_triangles(vertices)
    return solid(p,f,density=density)


def combine(parts,*,mass=None):
    parts=list(parts)
    if not parts:raise ValueError('No parts')
    v=sum(x['volume'] for x in parts);m=sum(x['mass'] for x in parts)
    if not math.isfinite(m) or m<=0:raise ValueError('Invalid total mass')
    c=sum((x['mass']*x['center'] for x in parts),np.zeros(3))/m;I=np.zeros((3,3))
    for x in parts:
        d=x['center']-c;I+=x['inertia']+x['mass']*(float(d@d)*np.eye(3)-np.outer(d,d))
    if mass is not None:
        if not math.isfinite(mass) or mass<=0:raise ValueError('Invalid requested mass')
        I*=mass/m;m=float(mass)
    return dict(volume=v,mass=m,center=c,inertia=I)


def pack_mass(p, *, inertia_multiplier=1.0):
    """32-byte hkCompressedMassProperties. No source mass record required.
    Explicit multiplier, default physical homogeneous solid (1)."""
    I=np.asarray(p['inertia'],dtype=float)*float(inertia_multiplier);eig,axes=np.linalg.eigh(I);eig=eig[::-1];axes=axes[:,::-1]
    if not np.isfinite(eig).all() or eig[-1]<=0:raise ValueError('Invalid inertia tensor')
    if np.linalg.det(axes)<0:axes[:,2]*=-1
    raw=pack_vector(p['center'])+pack_positive_vector(eig)+pack_axes(axes)+struct.pack('<2f',p['mass'],p['volume'])
    c,cs=unpack_vector(raw[:8]);j,js=unpack_vector(raw[8:16]);r=decode_axes(struct.unpack('<4H',raw[16:24]));restored=r@np.diag(j)@r.T
    if np.max(np.abs(c-p['center']))>cs or not np.allclose(restored,I,rtol=.008,atol=max(js*4,np.max(j)*.002)):raise ValueError('Mass cache precision failure')
    if min(j)<=0:raise ValueError('Inertia quantized to zero')
    return raw


def scale_mass(properties,scale):
    """Exact mass moments of a positive diagonal affine scale at constant density.
    Input inertia is about the center of mass. Geometry/runtime scale semantics
    are the caller's responsibility; no assumption about Havok radius scaling.
    """
    s=np.asarray(scale,dtype=float);I=np.asarray(properties['inertia'],dtype=float);c=np.asarray(properties['center'],dtype=float);mass=float(properties['mass']);volume=float(properties['volume'])
    if s.shape!=(3,) or not np.isfinite(s).all() or np.any(s<=0) or I.shape!=(3,3) or c.shape!=(3,) or not np.isfinite(I).all() or not np.isfinite(c).all() or not math.isfinite(mass) or not math.isfinite(volume) or mass<=0 or volume<=0:raise ValueError('Invalid scaled mass input')
    if not np.allclose(I,I.T,rtol=1e-10,atol=1e-12):raise ValueError('Inertia tensor must be symmetric')
    # Invert I = tr(C) E - C, with C = integral rho (x-c)(x-c)^T dV.
    C=np.trace(I)*np.eye(3)/2-I
    if np.linalg.eigvalsh(C).min()<=0:raise ValueError('Invalid second moments')
    det=float(np.prod(s));Cnew=det*(s[:,None]*C*s[None,:]);J=np.trace(Cnew)*np.eye(3)-Cnew
    if not np.isfinite(J).all() or not math.isfinite(det*mass) or not math.isfinite(det*volume) or np.linalg.eigvalsh(J).min()<=0:raise ValueError('Scaled mass overflow/invalid inertia')
    return dict(volume=volume*det,mass=mass*det,center=c*s,inertia=J)
