"""New rigid-body system and WoT resource container from semantic inputs.
Only ordinary rigid-body resources; no destruction/trigger/constraint runtime policy.
Motion/material profiles must be supplied as complete reflected field maps.
"""
import math
import numpy as np
from .native_mesh_model import Builder
from .native_graph_edit import compact
from .havok_io.havok_fracture_compiler import rotation_matrix,point3
from .havok_io.havok_mass_compiler import combine
from .native_body_mass import with_mass_cache


def string(b,text):
    if not isinstance(text,str) or '\0' in text:raise ValueError('Invalid name')
    tid=b.type('char');signed=bool(b.m['types'][tid]['resolved_format']&512)
    return b.add(tid,[{'$':x-256 if signed and x>=128 else x} for x in text.encode('utf-8','surrogateescape')+b'\0'])

def transformed_bounds(vertices,rotation,position,radius=0.):
    p=np.asarray(vertices,dtype=float);r=float(radius)
    if p.ndim!=2 or p.shape[1]!=3 or not len(p) or not np.isfinite(p).all() or not math.isfinite(r) or r<0:raise ValueError('Invalid shape geometry')
    q=p@rotation_matrix(rotation).T+point3(position);return q.min(axis=0)-r,q.max(axis=0)+r

def world_mass(parts,*,mass=None,weighting="mass"):
    """Combine nonoverlapping local solid masses in body frame, with rigid transforms."""
    if weighting not in ("mass","volume"):raise ValueError("Unknown Compound mass weighting")
    if weighting=="volume" and mass is None:raise ValueError("Volume weighting requires a total mass")
    out=[]
    for p in parts:
        a=p['properties'];R=rotation_matrix(p['rotation']);t=point3(p['translation'])
        w=a['mass'] if weighting=="mass" else a['volume']
        if not math.isfinite(w) or w<=0 or not math.isfinite(a['mass']) or a['mass']<=0:raise ValueError("Invalid child mass/volume")
        out.append(dict(volume=a['volume'],mass=w,center=R@point3(a['center'])+t,inertia=(R@np.asarray(a['inertia'])@R.T)*(w/a['mass'])))
    return combine(out,mass=mass)


def append_system(model,bodies,materials,motions,solver_fields,*,system_name=None,allow_empty_bounds=False,allow_duplicate_names=False):
    b=Builder(model);b.m=model;sid=b.type('hknpPhysicsSystemData');tid=b.ref_type(sid,'$.bodyCinfos');bodies=list(bodies);materials=list(materials);motions=list(motions)
    if not bodies or not materials or len(materials)>65535 or len(motions)>65535:raise ValueError('Invalid system arrays')
    if not allow_duplicate_names and len({x['name'] for x in bodies})!=len(bodies):raise ValueError('Duplicate Body names')
    rows=[];boxes=[]
    for x in bodies:
        mt=x['motionType'];mid=x.get('motionPropertiesId',65535);mat=x['materialId'];shape=x['shape'];rec=model['records'].get(shape)
        if mt not in (0,1,2) or not 0<=mat<len(materials) or (mid!=65535 and not 0<=mid<len(motions)):raise ValueError('Invalid Body references')
        if not shape and not x.get('allow_shapeless',False):raise ValueError('Shapeless Body requires explicit opt-in')
        if shape and (not rec or rec['count']!=1):raise ValueError('Invalid Shape reference')
        st=rec['type'] if rec else 0;anc=set()
        while st and st not in anc:anc.add(st);st=model['types'][st].get('parent',0)
        if shape and not any(model['types'][i]['name']=='hknpShape' for i in anc):raise ValueError('Not a rigid body Shape')
        pos=point3(x.get('position',(0,0,0)));rot=x.get('rotation',(0,0,0,1));rotation_matrix(rot);vel=point3(x.get('linearVelocity',(0,0,0)));spin=point3(x.get('angularVelocity',(0,0,0)))
        if 'mass_parts' in x:
            if mt!=2:raise ValueError('Automatic mass only for Dynamic Body')
            if not shape:raise ValueError('Automatic full mass cache requires a Shape')
            properties=world_mass(x['mass_parts'],mass=x.get('mass'))
            mass=float(properties['mass'])
            shape,_,_=with_mass_cache(model,shape,properties,inertia_multiplier=x.get('inertia_multiplier',1.0))
        else:mass=float(x.get('mass',-1 if mt==0 else 0))
        drag=x.get('dragProperties',0)
        if drag and (drag not in model['records'] or model['types'][model['records'][drag]['type']]['name']!='hknpRefDragProperties' or model['records'][drag]['count']!=1):raise ValueError('Invalid drag target')
        if not math.isfinite(mass) or (mt!=0 and (mass<=0 or (mid==65535 and not (mt==2 and x.get('allow_imported_null_motion') is True)))) or (mt==0 and (np.any(vel) or np.any(spin))):raise ValueError('Invalid motion/mass')
        row={'$.shape':shape,'$.flags':x['flags'],'$.collisionCntrl':x['collisionCntrl'],'$.collisionFilterInfo':x['collisionFilterInfo'],'$.materialId':mat,'$.qualityId':x['qualityId'],'$.name':string(b,x['name']),'$.userData':x.get('userData',0),'$.motionType':mt,'$.mass':mass,'$.massDistribution':0,'$.dragProperties':drag,'$.motionPropertiesId':mid,'$.desiredBodyIndex.serialAndIndex':16777215,'$.motionId':2147483647,'$.collisionLookAheadDistance':x.get('collisionLookAheadDistance',0.),'$.localFrame':0,'$.activationPriority':x['activationPriority'],'$.extraFlags':x.get('extraFlags',0),'$.attachedBody':-1}
        for name,vec in [('position',[*pos,x.get('positionW',0.)]),('orientation',rot),('linearVelocity',[*vel,0.]),('angularVelocity',[*spin,0.])]:row.update({'$.%s[%d]'%(name,i):v for i,v in enumerate(vec)})
        rows.append(row)
        if shape:
            if not x.get('empty_shape'):boxes.append(transformed_bounds(x['vertices'],rot,pos,x.get('radius',0.)))
        elif 'vertices' in x:raise ValueError('Shapeless Body must not supply geometry')
    if not boxes:
        if not allow_empty_bounds and not all(x.get('empty_shape') for x in bodies):raise ValueError('No geometric Body for system bounds')
        # Only destruction resources: the temporary flags resource is discarded.
        boxes=[(np.zeros(3),np.zeros(3))]
    row=dict(solver_fields);row.update({'$.materials':b.array(sid,'$.materials',materials),'$.motionProperties':b.array(sid,'$.motionProperties',motions),'$.bodyCinfos':b.add(tid,rows),'$.constraintCinfos':0,'$.name':string(b,system_name) if system_name is not None else 0});ref=b.add(sid,[row],16)
    return ref,(np.min([x[0] for x in boxes],axis=0),np.max([x[1] for x in boxes],axis=0))


def append_body_flags(model,flags,bounds):
    b=Builder(model);b.m=model;tid=b.type('HKBodyFlagsData');rows=[]
    for x in flags:rows.append({'$.name':string(b,x['name']),'$.collisionFlags':x['collisionFlags'],'$.normalMatKind':x['normalMatKind'],'$.destroyedMatKind':x['destroyedMatKind']})
    row={'$.flags_':b.array(tid,'$.flags_',rows)}
    for n,v in zip(('minBounds_','maxBounds_'),bounds):row.update({'$.%s[%d]'%(n,i):a for i,a in enumerate([*point3(v),0.])})
    return b.add(tid,[row],16)


def wrap_resources(model,variants):
    """Resource handle names are supplied explicitly. Root is rebuilt as ITEM 1."""
    b=Builder(model);b.m=model;rt=b.type('hkRootLevelContainer');ct=b.type('hkMemoryResourceContainer');ht=b.type('hkMemoryResourceHandle');nv=[]
    for v in variants:
        hs=[]
        for name,ref in v['resources']:
            if ref not in model['records'] or model['records'][ref]['count']!=1:raise ValueError('Invalid resource target')
            hs.append({'$':b.add(ht,[{'$.variant':ref,'$.name':string(b,name),'$.references':0}],16)})
        cid=b.add(ct,[{'$.name':string(b,''),'$.resourceHandles':b.array(ct,'$.resourceHandles',hs),'$.children':0}],16)
        nv.append({'$.name':string(b,v['name']),'$.className':string(b,'hkResourceContainer'),'$.variant':cid})
    if not nv:raise ValueError('No variants')
    root=b.add(rt,[{'$.namedVariants':b.array(rt,'$.namedVariants',nv)}],16);return compact(model,root)
