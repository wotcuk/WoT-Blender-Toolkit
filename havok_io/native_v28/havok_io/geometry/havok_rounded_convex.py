"""Mass of convex polyhedron Minkowski-summed with a ball.
Boundary flux integration over translated faces, edge cylinders, vertex normal cones.
Mathematical model, not a confirmed Havok inertia policy. No source binary.
"""
import math
import numpy as np
from .havok_primitive_compiler import poly
from .havok_mass_compiler import solid


def rounded_convex(vertices, polygons, radius, density=1., *, quadrature=24, expected_volume=None, volume_tolerance=.015):
    r=float(radius);rho=float(density)
    if not math.isfinite(r) or r<0 or not math.isfinite(rho) or rho<=0 or not isinstance(quadrature,int) or not 4<=quadrature<=64:raise ValueError('Invalid radius, density or quadrature')
    g=poly(vertices,polygons);p=np.asarray(g['vertices']);faces=g['polygons'];norm=np.asarray(g['planes'])[:,:3]
    if not r:return solid(p,[(f[0],f[j],f[j+1]) for f in faces for j in range(1,len(f)-1)],density=rho)
    if expected_volume is not None:
        # Steiner volume is exact for the rounded convex set. Reject this
        # candidate before numerical boundary integration if it cannot match.
        edge_map={};area=0.
        for j,f in enumerate(faces):
            for a,b in zip(f,f[1:]+f[:1]):edge_map.setdefault(tuple(sorted((a,b))),[]).append(j)
            a=p[f[0]]
            for k in range(1,len(f)-1):area+=np.linalg.norm(np.cross(p[f[k]]-a,p[f[k+1]]-a))/2
        curv=sum(np.linalg.norm(p[b]-p[a])*math.acos(float(np.clip(norm[fs[0]]@norm[fs[1]],-1,1)))/2 for (a,b),fs in edge_map.items())
        from scipy.spatial import ConvexHull
        volume=ConvexHull(p-p.mean(0)).volume+area*r+curv*r*r+4*math.pi*r**3/3
        if abs(volume/expected_volume-1)>volume_tolerance+2e-6:raise ValueError('Rounded Convex volume cannot match source')
    origin=p.mean(axis=0);p=p-origin
    x,w=np.polynomial.legendre.leggauss(quadrature);x=(x+1)/2;w=w/2
    U,V=np.meshgrid(x,x,indexing='ij');W=np.outer(w,w).ravel();u=U.ravel();v=V.ravel();total=0.;first=np.zeros(3);second=np.zeros((3,3));area=0.;edge_curvature=0.;omega=0.
    def flux(q,n,weights):
        nonlocal total,first,second
        q=np.asarray(q);n=np.broadcast_to(n,q.shape);f=np.einsum('ij,ij->i',q,n)*weights
        total+=f.sum()/3;first+=(f[:,None]*q).sum(axis=0)/4;second+=q.T@(q*f[:,None])/5
    edge={};incident=[set() for _ in p]
    for j,f in enumerate(faces):
        n=norm[j]
        for a,b in zip(f,f[1:]+f[:1]):edge.setdefault(tuple(sorted((a,b))),[]).append(j);incident[a].add(j)
        for k in range(1,len(f)-1):
            a,b,c=p[[f[0],f[k],f[k+1]]];jac=np.linalg.norm(np.cross(b-a,c-a));area+=jac/2
            q=a+u[:,None]*(b-a)+((1-u)*v)[:,None]*(c-a)+r*n;flux(q,n,W*(1-u)*jac)
    for (a,b),fs in edge.items():
        if len(fs)!=2:raise ValueError('Open edge')
        n,m=norm[fs];dot=float(np.clip(n@m,-1,1));d=m-dot*n;sin_theta=float(np.linalg.norm(d));theta=math.atan2(sin_theta,dot);length=np.linalg.norm(p[b]-p[a]);edge_curvature+=length*theta/2
        if sin_theta<1e-12 and dot>0:continue
        if sin_theta<1e-15:raise ValueError('Opposed normals on solid hull edge')
        d/=sin_theta;ang=theta*v;nn=np.cos(ang)[:,None]*n+np.sin(ang)[:,None]*d
        q=p[a]+u[:,None]*(p[b]-p[a])+r*nn;flux(q,nn,W*r*length*theta)
    for i,fs in enumerate(incident):
        ns=norm[sorted(fs)];axis=ns.sum(axis=0);axis/=np.linalg.norm(axis)
        # The outward normal cone is a spherical convex polygon. For a true
        # extreme vertex its normals lie in a common open hemisphere around
        # an interior primal direction; use cyclic order from tangent plane.
        direction=p[i].copy();direction/=np.linalg.norm(direction) if np.linalg.norm(direction) else 1
        if np.any(ns@direction<=0):raise ValueError('Invalid normal cone hemisphere')
        # Use an interior cone point for the spherical fan, and sort projected
        # normals around it on the gnomonic plane with positive denominator.
        e=np.cross(direction,np.eye(3)[np.argmin(abs(direction))]);e/=np.linalg.norm(e);f=np.cross(direction,e)
        proj=ns/(ns@direction)[:,None];center=axis/(axis@direction)
        angles=np.arctan2((proj-center)@f,(proj-center)@e);ns=ns[np.argsort(angles)]
        def spherical_flux(a,b,c,depth=0):
            nonlocal omega
            # Integrating a very wide spherical triangle through its chordal
            # parametrization is ill-conditioned near the origin. Bisect the
            # longest great-circle edge until all edges are <=60 degrees.
            # Each subtriangle covers exactly the same normal cone area.
            dots=[float(a@b),float(b@c),float(c@a)];k=int(np.argmin(dots))
            if dots[k]<.5:
                if depth>=16:raise ValueError('Spherical normal cone subdivision did not converge')
                if k==1:a,b,c=b,c,a
                elif k==2:a,b,c=c,a,b
                mid=a+b;l=float(np.linalg.norm(mid))
                if l<1e-14:raise ValueError('Antipodal normal cone edge')
                mid/=l;spherical_flux(a,mid,c,depth+1);spherical_flux(mid,b,c,depth+1);return
            jac=abs(np.linalg.det(np.stack((a,b,c))))
            if jac<1e-14:return
            q=a+u[:,None]*(b-a)+((1-u)*v)[:,None]*(c-a);length=np.linalg.norm(q,axis=1);nn=q/length[:,None]
            weights=W*(1-u)*jac/length**3;omega+=2*math.atan2(jac,1+a@b+b@c+c@a);flux(p[i]+r*nn,nn,weights*r*r)
        for a,b in zip(ns,np.roll(ns,-1,axis=0)):spherical_flux(axis,a,b)
    core=solid(p,[(f[0],f[j],f[j+1]) for f in faces for j in range(1,len(f)-1)])
    expected=core['volume']+area*r+edge_curvature*r*r+4*math.pi*r**3/3
    if abs(omega-4*math.pi)>1e-6 or not math.isclose(total,expected,rel_tol=2e-6,abs_tol=1e-12):raise ValueError('Normal cone/flux volume verification failed; increase quadrature or inspect geometry')
    center=first/total;Q=second-total*np.outer(center,center);I=rho*(np.trace(Q)*np.eye(3)-Q)
    if np.linalg.eigvalsh(I).min()<=0:raise ValueError('Invalid rounded inertia')
    return dict(volume=total,mass=rho*total,center=center+origin,inertia=I,steiner_volume=expected,solid_angle=omega)
