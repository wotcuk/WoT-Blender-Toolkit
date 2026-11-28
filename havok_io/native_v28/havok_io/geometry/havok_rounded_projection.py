"""Geometric projection of a convex core plus spherical margin.
Exact planar offset area, first and second moments via disjoint polygon,
edge rectangles, and circular sectors. Not a native Havok drag formula.
"""
import math
import numpy as np
from scipy.spatial import ConvexHull
from .havok_drag_geometry import projected_geometry

def rounded_projected_geometry(vertices,radius):
    p=np.asarray(vertices,dtype=float);r=float(radius)
    if not math.isfinite(r) or r<0:raise ValueError('Nonnegative finite radius required')
    base=projected_geometry(p)
    for row in base:
        axis=row['axis'];uv=[i for i in range(3) if i!=axis];q=p[:,uv];q=q[ConvexHull(q).vertices];o=np.mean(q,axis=0);q=q-o
        a=row['area'];c=np.asarray(row['centroid'])-o;f=a*c;J=np.asarray(row['second_moment'])+a*np.outer(c,c)
        nxt=np.roll(q,-1,axis=0);e=nxt-q;L=np.linalg.norm(e,axis=1);t=e/L[:,None];n=np.column_stack([t[:,1],-t[:,0]])
        def add(area,center,central):
            nonlocal a,f,J
            a+=area;f+=area*center;J+=central+area*np.outer(center,center)
        if r:
            for i in range(len(q)):
                area=L[i]*r;center=(q[i]+nxt[i])/2+r*n[i]/2
                add(area,center,area*(L[i]**2*np.outer(t[i],t[i])+r*r*np.outer(n[i],n[i]))/12)
            for i in range(len(q)):
                u=n[i-1];v=n[i];theta=math.atan2(u[0]*v[1]-u[1]*v[0],u@v)
                if theta<=0:raise ValueError('Nonconvex projection')
                w=np.array([-u[1],u[0]]);R=np.column_stack([u,w]);area=r*r*theta/2
                local_first=r**3/3*np.array([math.sin(theta),1-math.cos(theta)])
                local_second=r**4/4*np.array([[theta/2+math.sin(2*theta)/4,math.sin(theta)**2/2],[math.sin(theta)**2/2,theta/2-math.sin(2*theta)/4]])
                cen=R@local_first/area;central=R@local_second@R.T-area*np.outer(cen,cen)
                add(area,q[i]+cen,central)
        expected=row['area']+r*L.sum()+math.pi*r*r
        if not math.isclose(a,expected,rel_tol=1e-10,abs_tol=1e-12):raise ValueError('Offset area verification failed')
        center=f/a;central=J-a*np.outer(center,center)
        row.update(core_area=row['area'],perimeter=float(L.sum()),area=float(a),centroid=(center+o).tolist(),second_moment=central.tolist(),half_extent=row['half_extent']+r)
    return base
