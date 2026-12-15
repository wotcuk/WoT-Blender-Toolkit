"""Source-validated mass policies for vertex-only Convex shapes.
A vertex-only hull can be a flat polygon or a 3D point set; the absence of
faces in native data does not imply a zero-volume mass model. No native
mass, COM or inertia values are copied by these calculators.
"""
import numpy as np
from .havok_planar_mass import planar_mass
from .havok_offset_mass import offset_mass


def point_mass(vertices,density,radius,policy):
    p=np.asarray(vertices,float);rho=float(density);r=float(radius)
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<2 or not np.isfinite(p).all() or not np.isfinite(rho) or rho<=0 or not np.isfinite(r) or r<0:raise ValueError('Invalid point mass inputs')
    k=policy['point_mass']
    if k=='capsule' and set(policy)=={'point_mass'}:
        if len(p)!=2 or r<=0:raise ValueError('Capsule requires two distinct endpoints and a positive radius')
        from ..general_mass import geometry_mass
        return geometry_mass('Convex',dict(vertices=p),rho,r,min(.001,r))
    if k=='aabb' and set(policy)=={'point_mass','include_radius'}:
        if type(policy['include_radius'])!=bool:raise ValueError('Invalid point AABB radius option')
        size=np.maximum(np.ptp(p,axis=0)+(2*r if policy['include_radius'] else 0),2**-20)
        v=float(np.prod(size));m=rho*v
        return dict(volume=v,mass=m,center=(p.min(0)+p.max(0))/2,inertia=np.diag((np.sum(size**2)-size**2)*m/8))
    if k=='planar' and set(policy)=={'point_mass','thickness'}:
        return planar_mass(p,rho,policy['thickness'])
    if k=='hull' and set(policy)=={'point_mass','include_radius'}:
        if type(policy['include_radius'])!=bool:raise ValueError('Invalid point hull radius option')
        return offset_mass(p,r if policy['include_radius'] else 0.,rho)
    raise ValueError('Unknown point mass policy')


def select_policy(vertices,density,radius,target,center_step):
    p=np.asarray(vertices,float);rank=np.linalg.matrix_rank(p-p.mean(0),tol=max(np.ptp(p,axis=0).max()*3e-6,1e-7))
    candidates=[dict(point_mass='aabb',include_radius=b) for b in ([False,True] if radius else [False])]
    if rank==1 and len(p)==2 and radius>0:candidates.insert(0,dict(point_mass='capsule'))
    if rank==2:candidates.extend(dict(point_mass='planar',thickness=t) for t in (.0001,.001,.005,.0075,.01))
    elif rank==3:candidates.extend(dict(point_mass='hull',include_radius=b) for b in ([False,True] if radius else [False]))
    best=None
    for policy in candidates:
        try:q=point_mass(p,density,radius,policy)
        except ValueError:continue
        if np.max(abs(q['center']-target['center']))>max(center_step*4,1e-4):continue
        for f in (1.,1.5):
            err=max(abs(q['volume']/target['volume']-1),np.linalg.norm(q['inertia']*f-target['inertia'])/max(np.linalg.norm(target['inertia']),1e-30))
            if best is None or err<best[0]:best=(err,policy,f)
    if best is None or best[0]>.015:raise ValueError('Unverified point Convex mass convention')
    return best[1],best[2],best[0]
