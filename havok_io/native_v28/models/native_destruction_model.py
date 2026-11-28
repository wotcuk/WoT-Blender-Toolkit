"""Explicit native scene/destruction ownership; one physics system per scene.
No triangle sources, body clones, dynamic debris, or engine policy inferred.
"""
from .native_mesh_model import Builder
from .native_body_model import string

def _row(b,ref,kind):
    r=b.m['records'].get(ref)
    if not r or r['count']!=1 or b.m['types'][r['type']]['name']!=kind:raise ValueError('Expected '+kind)
    return {f[3]:c[0] for f,c in zip(b.fields(r['type']),r['columns']) if c is not None}

def append_world(model,fields):
    b=Builder(model);b.m=model;t=b.type('hknpRefWorldCinfo');return b.add(t,[{('$.info'+k[1:] if not k.startswith('$.info.') else k):v for k,v in fields.items()}],16)

def append_scene(model,system,world):
    b=Builder(model);b.m=model;_row(b,system,'hknpPhysicsSystemData');_row(b,world,'hknpRefWorldCinfo');t=b.type('hknpPhysicsSceneData')
    return b.add(t,[{'$.systemDatas':b.array(t,'$.systemDatas',[{'$':system}]),'$.worldCinfo':world}],16)

def append_destruction(model,scene,library,owners,body_ids):
    b=Builder(model);b.m=model;sc=_row(b,scene,'hknpPhysicsSceneData');_row(b,library,'hkndMaterialLibrary')
    arr=model['records'][sc['$.systemDatas']]
    if arr['count']!=1:raise ValueError('Only single-system destruction scenes supported')
    system=_row(b,arr['columns'][0][0],'hknpPhysicsSystemData');n=model['records'][system['$.bodyCinfos']]['count']
    body_ids=list(body_ids);owners=list(owners)
    if len(body_ids)!=n or len(set(body_ids))!=n:raise ValueError('Body ID map mismatch')
    lookup={v:i for i,v in enumerate(body_ids)};rows=[];used=set();uuids=set()
    for o in owners:
        bid=o['body'];idx=lookup[bid] if bid is not None else -1
        inst=o['instance'];uuid=tuple(o['uuid'])
        if bid is not None and inst:
            if bid in used:raise ValueError('Multiple fracture hierarchies for one rigid body')
            used.add(bid)
        if len(uuid)!=4 or any(not isinstance(v,int) or not 0<=v<2**32 for v in uuid):raise ValueError('Invalid native UUID')
        uuids.add(uuid)
        if inst:
            h=_row(b,inst,'hkndHierarchyInstance');hr=_row(b,h['$.hierarchy'],'hkndHierarchy')
            if hr['$.mtlLibrary']!=library:raise ValueError('Hierarchy material library mismatch')
        if bid is None and inst:raise ValueError('Unowned hierarchy not implemented')
        row={'$.userData':o['userData'],'$.name':string(b,o['name']),'$.hInstance':inst,'$.flags':o['flags'],'$.rigidBodyIndex':idx,'$.controller':o['controller']}
        row.update({'$.uuid.data[%d]'%i:v for i,v in enumerate(uuid)});rows.append(row)
    t=b.type('hkndDestructionSystemData');tri=b.add(b.type('hkndTriangleSourceManager'),[{'$.triSources':0}],16)
    return b.add(t,[{'$.physicsData':scene,'$.mtlLibrary':library,'$.triSourceManager':tri,'$.bodyCinfos':b.array(t,'$.bodyCinfos',rows),'$.bodyClones':0}],16)
