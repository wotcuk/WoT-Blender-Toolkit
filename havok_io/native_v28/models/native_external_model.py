"""Create a pure external convex compressed shape from newly generated children."""
from .native_mesh_model import Builder,make_model
from .havok_io.havok_compound_compiler import instance_bounds
from .havok_io.havok_convex_sections import external_mesh


def append_external(model, instances, *, user_data=0):
    b=Builder(model);b.m=model;rows=[];bounds=[];tags=[]
    for inst in instances:
        ref=inst['shape'];rec=model['records'].get(ref)
        if not rec or rec['count']!=1 or model['types'][rec['type']]['name'] not in ('hknpConvexShape','hknpTriangleShape','hknpBoxShape','hknpSphereShape','hknpCylinderShape'):raise ValueError('External child must be generated convex or triangle')
        q=inst.get('rotation',(0,0,0,1));t=inst.get('translation',(0,0,0));s=inst.get('scale',(1,1,1));flags=inst.get('flags',64)
        if flags==64 and (max(abs(x) for x in q[:3])>1e-12 or abs(abs(q[3])-1)>1e-12 or tuple(t)!=(0,0,0) or tuple(s)!=(1,1,1)):raise ValueError('Explicit nonidentity instance flags required')
        bounds.append(instance_bounds(inst['vertices'],q,t,s,inst.get('radius',0)))
        tag=inst.get('shapeTag',65535);tags.append(tag)
        rows.append({**{'$.rotation[%d]'%i:x for i,x in enumerate(q)},**{'$.translation.'+a:x for a,x in zip('xyz',t)},**{'$.scale.'+a:x for a,x in zip('xyz',s)},'$.flags':flags,'$.shapeTag':tag,'$.destructionTag':inst.get('destructionTag',65535),'$.shape':ref,'$.leafIndex':0})
    g=external_mesh(bounds,tags);_,sid,did=make_model(model,g,model=model,external_rows=rows,user_data=user_data)
    return sid,did,g


def external_aabb_mass(instances,density):
    """V39 native static External Convex cache: radius-expanded AABB, inertia x1.5."""
    import numpy as np
    bounds=[instance_bounds(i['vertices'],i.get('rotation',(0,0,0,1)),i.get('translation',(0,0,0)),i.get('scale',(1,1,1)),i.get('radius',0)) for i in instances]
    lo=np.min([x[0] for x in bounds],axis=0);hi=np.max([x[1] for x in bounds],axis=0);size=hi-lo;vol=float(np.prod(size));mass=vol*float(density)
    if not np.isfinite(mass) or mass<=0 or vol<=0:raise ValueError('Invalid External AABB mass')
    return dict(mass=mass,volume=vol,center=(hi+lo)/2,inertia=np.diag((np.sum(size**2)-size**2)*mass/8))
