"""Experimental coplanar facet merging, to remove artificial triangulation edges.
No change to default exporter or minHalfAngle encoding. Uses original input points.
"""
import numpy as np
from scipy.spatial import ConvexHull,QhullError
from .havok_convex_rebuild import points
from .havok_primitive_compiler import poly

def merged_polygon_hull(vertices, *, plane_relative_tolerance=2e-7, normal_tolerance=2e-6):
    p=points(vertices); pt=float(plane_relative_tolerance); nt=float(normal_tolerance)
    if not (0<pt<=1e-6 and 0<nt<=1e-5):raise ValueError('Invalid facet merge tolerances')
    o=p.mean(axis=0); scale=float(np.ptp(p,axis=0).max()); tol=max(scale*pt,1e-12)
    try:q=ConvexHull(p-o)
    except QhullError as e:raise ValueError('No full dimensional hull') from e
    used=sorted(q.vertices); remap={v:i for i,v in enumerate(used)}; v=p[used]; faces=[]
    for i,s in enumerate(q.simplices):
        f=[remap[x] for x in s]; a,b,c=v[f]
        if np.cross(b-a,c-a)@q.equations[i,:3]<0:f.reverse()
        faces.append(f)
    equations=q.equations; remaining=set(range(len(faces))); groups=[]
    while remaining:
        seed=min(remaining); remaining.remove(seed); g=[seed]; todo=[seed]; n=equations[seed,:3]; d=equations[seed,3]
        while todo:
            i=todo.pop()
            for j in sorted(q.neighbors[i]):
                if j not in remaining:continue
                if np.linalg.norm(equations[j,:3]-n)>nt:continue
                if np.max(np.abs((v[faces[j]]-o)@n+d))>tol:continue
                remaining.remove(j);g.append(j);todo.append(j)
        groups.append(g)
    result=[]
    for group in groups:
        edges=set()
        for i in group:
            f=faces[i]
            for a,b in zip(f,f[1:]+f[:1]):
                if (b,a) in edges:edges.remove((b,a))
                else:edges.add((a,b))
        nextv=dict(edges); valid=len(nextv)==len(edges) and len(set(nextv.values()))==len(edges)
        f=[]
        if valid:
            start=min(nextv); k=start
            while k not in f and k in nextv:f.append(k);k=nextv[k]
            valid=k==start and len(f)==len(edges) and 3<=len(f)<=255
        if not valid:raise ValueError('Merged facet has no single simple boundary')
        # Every original facet vertex must still lie on this support plane. No movement.
        result.append(f)
    # Qhull can omit coplanar interior points; retain only actual boundary vertices.
    uu=sorted(set(x for f in result for x in f)); mp={x:i for i,x in enumerate(uu)}
    g=poly(v[uu],[[mp[x] for x in f] for f in result]); planes=np.array(g['planes']); outside=float(np.max(p@planes[:,:3].T+planes[:,3]))
    if outside>max(scale*3e-6,1e-7):raise ValueError('Merged hull clips input')
    g.update(max_support_violation=max(0.,outside),triangle_count=len(faces),merged_face_count=len(result));return g


def exact_triangular_hull(vertices):
    """Fallback using a dimension-conditioned Qhull triangulation, no point jitter.
    The known support normals give consistent winding even for very thin solids.
    All generated planes are independently checked by poly().
    """
    p=points(vertices);o=p.mean(0);_,sing,axes=np.linalg.svd(p-o,full_matrices=False)
    if len(sing)!=3 or sing[-1]<=sing[0]*np.finfo(float).eps*len(p):raise ValueError('No full dimensional hull')
    transform=axes.T/sing
    try:h=ConvexHull((p-o)@transform)
    except QhullError as e:raise ValueError('No full dimensional hull') from e
    used=sorted(h.vertices);mp={i:j for j,i in enumerate(used)};norm=h.equations[:,:3]@transform.T;norm/=np.linalg.norm(norm,axis=1)[:,None]
    return poly(p[used],[[mp[i] for i in f] for f in h.simplices],support_normals=norm,analytic_normals=True)

def polygon_hull(vertices, *, plane_relative_tolerance=2e-7, normal_tolerance=2e-6):
    try:return merged_polygon_hull(vertices,plane_relative_tolerance=plane_relative_tolerance,normal_tolerance=normal_tolerance)
    except ValueError:
        return exact_triangular_hull(vertices)
