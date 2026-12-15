"""Fresh primitive geometry, independent of source DATA.
Polygon angle encoding is experimental; no game-runtime claim.
Box extents and cylinder radius are core geometry, excluding convex radius.
"""
import math, numpy as np
from .havok_export_geometry import hull
from .havok_mass_compiler import solid

def vec(x):
    a=np.asarray(x,dtype=float)
    if a.shape!=(3,) or not np.isfinite(a).all():raise ValueError('Finite 3-vector required')
    return a

def positive(x):
    x=float(x)
    if not math.isfinite(x) or x<=0:raise ValueError('Positive finite value required')
    return x

def poly(vertices,faces,*,support_normals=None,analytic_normals=False):
    p=np.asarray(vertices,dtype=np.float32).astype(float); f=[list(x) for x in faces]
    if p.ndim!=2 or p.shape[1]!=3 or not 4<=len(p)<=256 or not np.isfinite(p).all() or len(set(map(tuple,p)))!=len(p):raise ValueError('Invalid convex vertices')
    center=p.mean(axis=0);scale=float(np.ptp(p,axis=0).max());tol=max(scale*3e-6,1e-7);norm=[];planes=[];edges={};ve={}
    if analytic_normals:
        tol=max(tol,2*float(np.linalg.norm(np.spacing(np.max(np.abs(p),axis=0).astype(np.float32)).astype(float))))
    for j,fs in enumerate(f):
        if not 3<=len(fs)<=255 or len(set(fs))!=len(fs) or min(fs)<0 or max(fs)>=len(p):raise ValueError('Invalid polygon')
        q=p[fs]-p[fs[0]];n=np.cross(q,np.roll(q,-1,axis=0)).sum(axis=0);l=np.linalg.norm(n)
        if l<=0 or (support_normals is None and l<=tol*tol):raise ValueError('Degenerate face')
        n/=l
        if support_normals is not None:
            expected=np.asarray(support_normals[j],float)
            if n@expected<0:fs.reverse();n=-n
            if analytic_normals:n=expected/np.linalg.norm(expected)
        elif n@(center-p[fs[0]])>0:fs.reverse();n=-n
        d=-float(n@p[fs[0]])
        if max(abs((p[fs]-p[fs[0]])@n))>tol or max((p-p[fs[0]])@n)>tol or (support_normals is None and n@(center-p[fs[0]])>=-max(scale*1e-12,1e-14)):raise ValueError('Nonplanar, nonconvex or flat hull')
        norm.append(n);planes.append([*n,d])
        for k,(a,b) in enumerate(zip(fs,fs[1:]+fs[:1])):
            if (a,b) in edges:raise ValueError('Duplicate directed edge')
            edges[a,b]=(j,k);ve.setdefault(a,(j,k))
    if len(ve)!=len(p) or len(edges)>65535 or any((b,a) not in edges for a,b in edges) or len(p)-len(edges)//2+len(f)!=2:raise ValueError('Invalid closed convex topology')
    inds=[];rows=[];links=[]
    for j,fs in enumerate(f):
        adj=[edges[b,a] for a,b in zip(fs,fs[1:]+fs[:1])];angles=[math.acos(float(np.clip(norm[j]@norm[k],-1,1))) for k,_ in adj]
        # Candidate half-angle code, not guaranteed to reproduce Havok's exact heuristic.
        code=min(255,max(0,int(min(angles)*255/math.pi+1e-6)))
        rows.append((len(inds),len(fs),code));inds+=fs;links+=adj
    return dict(vertices=p.tolist(),polygons=f,planes=planes,faces=rows,indices=inds,faceLinks=links,vertexEdges=[ve[i] for i in range(len(p))])

def convex(points):
    return poly(*hull(points))

def point_convex(vertices):
    p=np.asarray(vertices,dtype=np.float32)
    if p.ndim!=2 or p.shape[1]!=3 or not 2<=len(p)<=256 or not np.isfinite(p).all() or len(set(map(tuple,p)))!=len(p):raise ValueError("Invalid point convex")
    return dict(vertices=p.tolist(),planes=[],faces=[],indices=[],faceLinks=[],vertexEdges=[],point_only=True)

def box(center,half_extents,axes=None):
    c=vec(center);e=vec(half_extents);R=np.eye(3) if axes is None else np.asarray(axes,dtype=float)
    if min(e)<=0 or R.shape!=(3,3) or not np.allclose(R@R.T,np.eye(3),atol=1e-6) or np.linalg.det(R)<0:raise ValueError('Positive core extents and proper orthonormal row axes required')
    # Native Box topology verified against 625 original WoT records.
    # Local vertex bits encode negative X/Y/Z, and planes are +X,-X,+Y,-Y,+Z,-Z.
    v=[c+(np.array([sx,sy,sz])*e)@R for sz in (1,-1) for sy in (1,-1) for sx in (1,-1)]
    faces=[(2,6,4,0),(1,5,7,3),(1,0,4,5),(7,6,2,3),(3,2,0,1),(7,5,4,6)]
    g=poly(v,faces,support_normals=[R[0],-R[0],R[1],-R[1],R[2],-R[2]],analytic_normals=True)
    g['faces']=[(i,n,127) for i,n,_ in g['faces']]
    g['vertexEdges']=[(4,2),(2,0),(4,1),(4,0),(5,2),(5,1),(0,1),(5,0)]
    g['obb']=[x for a,b in zip(R,e) for x in (*a,b)]+[*c,0.5];return g

def cylinder(a,b,radius,*,convex_radius=0.):
    a,b=vec(a),vec(b);r=positive(radius);d=b-a;l=positive(np.linalg.norm(d));u=d/l; cr=float(convex_radius)
    if not math.isfinite(cr) or not 0<=cr<min(r,l/2):raise ValueError("Invalid cylinder convex radius")
    # Native radial frame: use Y or Z, not the least of all three axes.
    # Reproduces vertex 0 direction for all 124 original Cylinder records.
    v=np.cross(u,[0,1,0]) if abs(u[1])<abs(u[2]) else np.cross([0,0,1],u)
    v/=np.linalg.norm(v);w=np.cross(u,v)
    p=[c+(r-cr)*(math.cos(2*math.pi*j/64)*v+math.sin(2*math.pi*j/64)*w) for c in (a+cr*u,b-cr*u) for j in range(64)]
    fs=[tuple(range(63,-1,-1)),tuple(range(64,128))]+[(j,(j+1)%64,(j+1)%64+64,j+64) for j in range(64)]
    normals=[-u,u]+[math.cos(2*math.pi*(j+.5)/64)*v+math.sin(2*math.pi*(j+.5)/64)*w for j in range(64)]
    g=poly(p,fs,support_normals=normals,analytic_normals=True)
    g['faces']=[(i,n,127 if n==64 else 8) for i,n,_ in g['faces']]
    # Native vertex-to-edge entry points (not arbitrary incident edges).
    g['vertexEdges']=[(65,1)]+[(j+2,0) for j in range(1,63)]+[(65,0),(65,2)]+[(1,j) for j in range(1,64)]
    g['a']=[*a,r];g['b']=[*b,0.5000038146972656];g['convex_radius']=cr;return g

def triangle(vertices):
    p=np.asarray(vertices,dtype=np.float32).astype(float)
    if p.shape!=(3,3) or not np.isfinite(p).all():raise ValueError('Three finite vertices required')
    n=np.cross(p[1]-p[0],p[2]-p[0]);n/=positive(np.linalg.norm(n));q=[*n,-float(n@p[0])];rev=[-x for x in q]
    return dict(vertices=p.tolist(),planes=[q,rev,q,q],faces=[(0,4,127),(4,4,127),(0,4,127),(0,4,127)],indices=[0,1,2,0,2,1,0,0],faceLinks=[],vertexEdges=[])

def sphere(center,radius):
    return dict(vertices=[vec(center).tolist()],planes=[],faces=[],indices=[],faceLinks=[],vertexEdges=[],radius=positive(radius))

def mass_from_geometry(kind,g,density=1.):
    rho=positive(density)
    if kind=='Sphere':
        r=g['radius'];v=4*math.pi*r**3/3;m=v*rho;return dict(volume=v,mass=m,center=np.array(g['vertices'][0]),inertia=np.eye(3)*(2*m*r*r/5))
    if kind=='Triangle':raise ValueError('Triangle is a surface, not a closed solid')
    if kind=='Box':
        o=g['obb'];e=np.array([o[3],o[7],o[11]],float);R=np.array([o[0:3],o[4:7],o[8:11]],float);v=float(8*np.prod(e));m=rho*v
        return dict(volume=v,mass=m,center=np.asarray(o[12:15]),inertia=R.T@np.diag(m*(np.sum(e**2)-e**2)/3)@R)
    # Convex collision polygons can share an artificial fan diagonal with
    # another facet. Use an independent triangulated hull for mass, not those
    # polygon fans. Cylinder still integrates its 64-sided core.
    from .havok_mass_compiler import convex_solid
    return convex_solid(g['vertices'],density=rho)
