"""Fresh Dynamic Debris controller graph, for the observed DefaultEmissionInfo variant.
Authoring inputs are explicit scalar/UUID profiles. No source records or random
fracture generation. The engine owns runtime emission/splitting behavior.
"""
import math
from .native_mesh_model import Builder
from .native_destruction_model import _row

KEY=200


def _uuid(prefix,values):
    v=list(values)
    if len(v)!=4 or any(not isinstance(x,int) or not 0<=x<2**32 for x in v):raise ValueError('UUID needs four uint32 values')
    return {prefix+'.data[%d]'%i:x for i,x in enumerate(v)}


def append_context(model,destruction,body_ids,body_id,profile):
    """Map stable owner ID to native bodyId (destruction body array ordinal).
    The caller supplies body_ids in the order used by append_destruction.
    """
    b=Builder(model);b.m=model;ds=_row(b,destruction,'hkndDestructionSystemData');owners=model['records'][ds['$.bodyCinfos']];body_ids=list(body_ids)
    if len(body_ids)!=owners['count'] or len(set(body_ids))!=len(body_ids) or body_id not in body_ids:raise ValueError('Invalid destruction body ID map')
    ix=body_ids.index(body_id);owner=read_row(b,ds['$.bodyCinfos'],ix)
    if not owner['$.hInstance']:raise ValueError('Debris requires an owned hierarchy')
    names=('rootToLeafRatio','minimumSize','maxDistanceForConnection','refitPhysicsShapes','splitDisjointPieces','flattenHierarchy','maxNumPieces','insertType','positionSource','generationType','gap')
    if set(profile)!=set(names)|{'controlShapesUuid','emissionSources'}:raise ValueError('Missing or excess debris profile fields')
    row={'$.'+n:profile[n] for n in names};row.update(_uuid('$.controlShapesUuid',profile['controlShapesUuid']))
    for n in ('rootToLeafRatio','minimumSize','maxDistanceForConnection','gap'):
        if not math.isfinite(row['$.'+n]) or row['$.'+n]<0:raise ValueError('Invalid '+n)
    for n in ('maxNumPieces','insertType','positionSource','generationType','refitPhysicsShapes','splitDisjointPieces','flattenHierarchy'):
        if not isinstance(row['$.'+n],int) or row['$.'+n]<0:raise ValueError('Invalid '+n)
    if any(row['$.'+n] not in (0,1) for n in ('splitDisjointPieces','flattenHierarchy')):raise ValueError('Invalid bool')
    dt=b.type('hkndDebrisFracture');st=b.type('hkndDebrisFracture::EmissionSource');et=b.type('hkndDebrisFractureInfo::DefaultEmissionInfo');ct=b.type('hkndDynamicFractureContext')
    sources=list(profile['emissionSources'])
    if not sources:raise ValueError('At least one explicit emission source required')
    # Validate all source profiles before allocating.
    for source in sources:
        if not source:raise ValueError('Empty debris collection')
        for c in source:
            if set(c)!={'debrisTemplateUuid','density'} or not math.isfinite(c['density']) or c['density']<0:raise ValueError('Invalid default emission profile')
            _uuid('$.debrisTemplateUuid',c['debrisTemplateUuid'])
    srows=[]
    for source in sources:
        collections=[]
        for c in source:
            ref=b.add(et,[{**_uuid('$.debrisTemplateUuid',c['debrisTemplateUuid']),'$.density':c['density']}],16);collections.append({'$':ref})
        ref=b.add(st,[{'$.debrisCollections':b.array(st,'$.debrisCollections',collections)}],16);srows.append({'$':ref})
    row['$.emissionSources']=b.array(dt,'$.emissionSources',srows);fracture=b.add(dt,[row],16)
    context=b.add(ct,[{'$.fractureEngine':0,'$.fracture':fracture,'$.destructionData':destruction,'$.bodyId':ix}],16)
    return context


def read_row(b,ref,index=0):
    rec=b.m['records'][ref]
    if not 0<=index<rec['count']:raise ValueError('Row outside ITEM')
    return {f[3]:c[index] for f,c in zip(b.fields(rec['type']),rec['columns']) if c is not None}


def attach_context(model,context,piece_id,piece_index,*,replace=False):
    """Attach property key 200 to a semantic fracture piece. Copy property list
    to avoid mutating any other pieces that share the old ITEM. No new UI.
    """
    b=Builder(model);b.m=model;c=_row(b,context,'hkndDynamicFractureContext');d=_row(b,c['$.destructionData'],'hkndDestructionSystemData');o=read_row(b,d['$.bodyCinfos'],c['$.bodyId']);hi=_row(b,o['$.hInstance'],'hkndHierarchyInstance');h=_row(b,hi['$.hierarchy'],'hkndHierarchy');pieces=h['$.fracturePieces'];i=piece_index[piece_id];p=read_row(b,pieces,i);old=p['$.properties.entries'];rec=model['records'][pieces];pt=rec['type'];et=b.ref_type(pt,'$.properties.entries');rows=[] if not old else [read_row(b,old,j) for j in range(model['records'][old]['count'])];hits=[j for j,r in enumerate(rows) if r['$.key']==KEY]
    if len(hits)>1 or (hits and not replace):raise ValueError('Piece already has Dynamic Debris property')
    row={'$.object':context,'$.key':KEY}
    if hits:rows[hits[0]]=row
    else:rows.append(row)
    new=b.add(et,rows);col=next(j for j,f in enumerate(b.fields(pt)) if f[3]=='$.properties.entries');rec['columns'][col][i]=new
    return new


def import_profile(model, context, destruction, owner_index):
    """Decode observed default-emission context into scalar/UUID authoring input."""
    from .native_motion_model import row_values as val
    def row(i,t):
        if not i or model['types'][model['records'][i]['type']]['name']!=t or model['records'][i]['count']!=1:raise ValueError('Unsupported Debris record '+t)
        return val(model,i)
    def refs(i):
        if not i:raise ValueError('Empty Debris array')
        return [val(model,i,j)['$'] for j in range(model['records'][i]['count'])]
    c=row(context,'hkndDynamicFractureContext')
    if c['$.fractureEngine'] or c['$.destructionData']!=destruction or c['$.bodyId']!=owner_index:raise ValueError('Unsupported Debris context ownership')
    d=row(c['$.fracture'],'hkndDebrisFracture')
    names=('rootToLeafRatio','minimumSize','maxDistanceForConnection','refitPhysicsShapes','splitDisjointPieces','flattenHierarchy','maxNumPieces','insertType','positionSource','generationType','gap')
    p={n:d['$.'+n] for n in names}
    p['controlShapesUuid']=[d['$.controlShapesUuid.data[%d]'%i] for i in range(4)]
    p['emissionSources']=[]
    for ref in refs(d['$.emissionSources']):
        s=row(ref,'hkndDebrisFracture::EmissionSource');collections=[]
        for ref2 in refs(s['$.debrisCollections']):
            e=row(ref2,'hkndDebrisFractureInfo::DefaultEmissionInfo');collections.append(dict(debrisTemplateUuid=[e['$.debrisTemplateUuid.data[%d]'%i] for i in range(4)],density=e['$.density']))
        p['emissionSources'].append(collections)
    return p
