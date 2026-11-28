"""Explicit vertex-only hull regeneration and planar Convex variant.
SciPy is needed for Qhull; this independent R&D module is not a Blender patch.
No native face/plane/index input. No point jitter or silent projection.
The general minHalfAngle algorithm remains experimental.
"""
import numpy as np
from scipy.spatial import ConvexHull,QhullError
from .havok_primitive_compiler import poly


def points(vertices):
    p=np.asarray(vertices,dtype=np.float32).astype(float)
    if p.ndim!=2 or p.shape[1]!=3 or not 3<=len(p)<=8192 or not np.isfinite(p).all():raise ValueError('Finite Nx3 points required')
    p=np.unique(p,axis=0)
    if len(p)<3:raise ValueError('Insufficient distinct points')
    return p


def rebuild_convex(vertices):
    """Fresh solid triangular hull; preserve the convex support of input points.
    Face ordering and adjacency are regenerated. Does not promise native
    welding equivalence or exact source topology. Flat solids are rejected.
    """
    p=points(vertices)
    try:q=ConvexHull(p-p.mean(axis=0))
    except QhullError as e:raise ValueError('No full dimensional hull') from e
    used=sorted(q.vertices);mp={v:i for i,v in enumerate(used)}
    g=poly(p[used],[[mp[v] for v in f] for f in q.simplices]);planes=np.array(g['planes']);outside=float(np.max(p@planes[:,:3].T+planes[:,3]));tol=max(np.ptp(p,axis=0).max()*3e-6,1e-7)
    if outside>tol:raise ValueError('Rebuilt hull clips source points')
    g['max_support_violation']=max(outside,0.);return g


def planar_convex(vertices,*,distance_tolerance):
    """Explicit planar collision surface, not a solid.
    Rebuild two opposed polygon faces, padded to four, and reciprocal links.
    Input coordinates are not projected or extruded. The author supplies the
    permitted distance from the best-fit plane; no implicit flattening.
    """
    p=points(vertices);tol=float(distance_tolerance)
    if not np.isfinite(tol) or tol<=0:raise ValueError('Positive planar tolerance required')
    c=p.mean(axis=0);q=p-c;_,s,axes=np.linalg.svd(q,full_matrices=False)
    n=axes[-1];u=axes[0];v=np.cross(n,u);err=float(np.max(abs(q@n)))
    if err>tol:raise ValueError('Input exceeds planar tolerance')
    try:boundary=ConvexHull(np.column_stack((q@u,q@v))).vertices
    except QhullError as e:raise ValueError('No planar polygon') from e
    p=p[boundary];N=len(p)
    if not 3<=N<=255:raise ValueError('Planar polygon vertex limit')
    # Two real faces, two repeated SIMD padding entries. Opposite winding.
    d=-float(n@c);pl=[*n,d];rev=[-x for x in pl];f=list(range(N));r=f[::-1]
    edges={}
    for j,fs in enumerate((f,r)):
        for k,(a,b) in enumerate(zip(fs,fs[1:]+fs[:1])):edges[a,b]=(j,k)
    links=[edges[b,a] for fs in (f,r) for a,b in zip(fs,fs[1:]+fs[:1])]
    return dict(vertices=p.tolist(),planes=[pl,rev,pl,pl],faces=[(0,N,127),(N,N,127),(0,N,127),(0,N,127)],indices=f+r,faceLinks=links,vertexEdges=[(0,i) for i in f],planar=True,plane_error=err)
