"""Fresh Piece identity and BoneBinding fields for the one-palette policy.
Native property keys match reference hkRefCountedProperties entries (1,3,6,5).
This is not a claim of WoT runtime compatibility.
"""
import uuid,struct
from .native_mesh_model import Builder
from .native_body_model import string


def words(owner,piece,kind):
    return struct.unpack('<4I',uuid.uuid5(uuid.NAMESPACE_OID,owner+'\0'+piece+'\0'+kind).bytes)


def bind_piece(model,owner,piece,shape,info):
    b=Builder(model);b.m=model
    index,count,label=info['bone_index'],info['bone_count'],info['bone_label']
    if type(index)!=int or type(count)!=int or not 0<=index<count<=65535:raise ValueError('Invalid bone palette')
    slots=info.get('bone_indices',[index])
    if not slots or slots!=sorted(set(slots)) or slots[0]!=index or any(type(i)!=int or not 0<=i<count for i in slots):raise ValueError('Invalid multi-bone palette')
    uid=words(owner,piece,'physics');binding=words(owner,piece,'binding')
    st=b.type('hknpDestructionShapeName');ut=b.type('hknpDestructionShapeUuid');mt=b.type('hkndDestructibleMeshBinding');pt=b.type('hkndFracturePiece')
    name=b.add(st,[{'$.propertyKey':61953,'$.string':string(b,label)}],16)
    def add_uuid(v):return b.add(ut,[{'$.propertyKey':61954,**{'$.uuid.data[%d]'%i:x for i,x in enumerate(v)}}],16)
    physical=add_uuid(uid);driving=add_uuid(binding)
    bones=b.array(mt,'$.boneBindings',[{'$.drivenBoneIndex':slot,**{'$.drivingPieceIdentity.data[%d]'%i:x for i,x in enumerate(binding)}} for slot in slots])
    mb=b.add(mt,[{'$.partId':count,'$.boneBindings':bones}],16)
    entries=b.array(pt,'$.properties.entries',[{'$.object':r,'$.key':k} for k,r in [(1,name),(3,physical),(6,driving),(5,mb)]])
    # Shape property map: identity/name in addition to existing shape fields.
    rec=model['records'][shape];tid=rec['type'];col=next(i for i,f in enumerate(b.fields(tid)) if f[3]=='$.properties.properties')
    old=rec['columns'][col][0];refs=[]
    if old:
        ar=model['records'][old];refs=list(ar['columns'][0])
        if any(model['types'][model['records'][r]['type']]['name'] in ('hknpDestructionShapeName','hknpDestructionShapeUuid') for r in refs):raise ValueError('Shared bone Shape identity not supported')
    rec['columns'][col][0]=b.array(tid,'$.properties.properties',[{'$.object':r} for r in refs+[name,physical]])
    return entries
