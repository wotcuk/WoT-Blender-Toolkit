"""Fresh native property records from semantic imported identities; no source ITEMs."""
from .native_mesh_model import Builder
from .native_body_model import string

KINDS={'hknpDestructionShapeName','hknpDestructionShapeUuid','hknpDestructionShapeProperties','hkndDestructibleMeshBinding'}

def append_property(b,p):
    t=p['type'];fields=dict(p['fields'])
    if t not in KINDS:raise ValueError('Unsupported imported property '+t)
    tid=b.type(t)
    if t=='hknpDestructionShapeName':fields['$.string']=string(b,p['name'])
    if t=='hkndDestructibleMeshBinding':fields['$.boneBindings']=b.array(tid,'$.boneBindings',p['bindings'])
    for _,_,kind,path,_ in b.fields(tid):
        if kind.endswith('_ref') and path in fields and path not in ('$.string','$.boneBindings') and fields[path]:raise ValueError('Unresolved property reference '+path)
    return b.add(tid,[fields],16)

def attach_shape_properties(model,shape,properties):
    if not properties:return
    b=Builder(model);b.m=model;rec=model['records'][shape];tid=rec['type'];col=next(i for i,f in enumerate(b.fields(tid)) if f[3]=='$.properties.properties')
    ref=rec['columns'][col][0];existing=[{'$.object':v} for v in model['records'][ref]['columns'][0]] if ref else []
    rec['columns'][col][0]=b.array(tid,'$.properties.properties',existing+[{'$.object':append_property(b,p)} for p in properties])

def piece_properties(model,properties):
    b=Builder(model);b.m=model;tid=b.type('hkndFracturePiece');return b.array(tid,'$.properties.entries',[{'$.object':append_property(b,p),'$.key':p['key']} for p in properties])
