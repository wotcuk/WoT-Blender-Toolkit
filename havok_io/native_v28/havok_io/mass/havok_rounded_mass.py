"""Centroidal mass moments of rounded box and regular polygon cylinder.
Mathematical Minkowski sum of the core with a sphere, not a verified Havok
mass policy. Cylinder integrates regular polygon cross-section, not a circle.
"""
import math
import numpy as np


def rounded_box(half, radius, density=1., center=(0,0,0), axes=None):
    e=np.asarray(half,float);r=float(radius);rho=float(density);c=np.asarray(center,float);R=np.eye(3) if axes is None else np.asarray(axes,float)
    if e.shape!=(3,) or c.shape!=(3,) or R.shape!=(3,3) or not np.isfinite(e).all() or not np.isfinite(c).all() or not np.isfinite(R).all() or min(e)<=0 or not math.isfinite(r) or r<0 or not math.isfinite(rho) or rho<=0 or not np.allclose(R@R.T,np.eye(3),atol=1e-6):raise ValueError('Invalid rounded box')
    # Q is integral of x_i^2 about the symmetry center, at unit density.
    V=8*float(np.prod(e));Q=V*e**2/3
    for i in range(3):
        j,k=[a for a in range(3) if a!=i];area=4*e[j]*e[k];v=2*area*r;V+=v;Q[i]+=2*area*((e[i]+r)**3-e[i]**3)/3;Q[j]+=v*e[j]**2/3;Q[k]+=v*e[k]**2/3
    A=math.pi*r*r/4;F=r**3/3;S=math.pi*r**4/16
    for k in range(3):
        i,j=[a for a in range(3) if a!=k];length=8*e[k];v=length*A;V+=v;Q[k]+=v*e[k]**2/3
        for u in (i,j):Q[u]+=length*(e[u]**2*A+2*e[u]*F+S)
    A=math.pi*r**3/6;F=math.pi*r**4/16;S=math.pi*r**5/30;V+=8*A;Q+=8*(e**2*A+2*e*F+S)
    I=R.T@np.diag(rho*(sum(Q)-Q))@R
    return dict(volume=V,mass=rho*V,center=c,inertia=I)


def rounded_polygon_cylinder(a,b,radius,convex_radius,density=1.,sides=64):
    a=np.asarray(a,float);b=np.asarray(b,float);r=float(radius);cr=float(convex_radius);rho=float(density)
    if a.shape!=(3,) or b.shape!=(3,) or not np.isfinite(a).all() or not np.isfinite(b).all() or not all(map(math.isfinite,(r,cr,rho))):raise ValueError('Invalid cylinder input')
    length=float(np.linalg.norm(b-a));h=length/2-cr;R=r-cr;n=sides
    if not isinstance(n,int) or n<3 or h<=0 or R<=0 or cr<0 or rho<=0:raise ValueError('Invalid cylinder dimensions')
    th=math.pi/n;edge=2*R*math.sin(th);ap=R*math.cos(th);A0=n*edge*ap/2;P=n*edge;phi=2*th
    # Polar second moment of regular polygon = n triangles about origin.
    J0=A0*(3*ap**2+(edge/2)**2)/6
    def section(s):
        A=A0+P*s+math.pi*s*s
        J=J0+n*(edge*(ap*ap*s+ap*s*s+s**3/3)+edge**3*s/12+R*R*phi*s*s/2+4*R*math.sin(th)*s**3/3+phi*s**4/4)
        return A,J
    A,J=section(cr);V=2*h*A;Ia=2*h*J;It=h*J+2*h**3*A/3
    if cr:
        # Smooth quadrature on the round end cap; integrate both symmetric ends.
        xs,ws=np.polynomial.legendre.leggauss(48)
        for x,w in zip(xs,ws):
            t=(x+1)*math.pi/4;z=h+cr*math.sin(t);s=cr*math.cos(t);weight=2*w*math.pi/4*cr*math.cos(t);A,J=section(s);V+=weight*A;Ia+=weight*J;It+=weight*(J/2+z*z*A)
    u=(b-a)/length;I=rho*(It*np.eye(3)+(Ia-It)*np.outer(u,u))
    return dict(volume=V,mass=rho*V,center=(a+b)/2,inertia=I)
