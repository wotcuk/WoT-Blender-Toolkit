"""Pro fresh Piece runtime metadata. No native offsets, imported ITEMs, or Easy changes.
All Pro geometry is baked to the current authoring coordinate frame. Body mass
caches and piece mass caches are computed from the same semantic geometry.
"""
import copy
from .native_mesh_model import Builder
from .native_body_model import string,world_mass
from .native_body_mass import with_mass_cache
from .native_bone_binding import words

def _col(b,ref,key):
    r=b.m['records'][ref];return next(c for f,c in zip(b.fields(r['type']),r['columns']) if f[3]==key)

def _refs(b,ref):
    a=_col(b,ref,'$.properties.properties')[0]
    return list(b.m['records'][a]['columns'][0]) if a else []

def _type(b,ref):return b.m['types'][b.m['records'][ref]['type']]['name']

def _set_refs(b,ref,refs):
    tid=b.m['records'][ref]['type'];_col(b,ref,'$.properties.properties')[0]=b.array(tid,'$.properties.properties',[{'$.object':r} for r in refs])

def prepare_mass_caches(model,asset,build,mass):
    b=Builder(model);b.m=model;done=set()
    for oid,owner in asset['destruction']['owners'].items():
        if oid not in asset.get('pro_piece_metadata_owners',asset['destruction']['owners']):continue
        body=asset['bodies'][owner['body']];mt=body['motionType']
        if mt==0:continue # Static body has no simulated mass.
        for p in owner.get('parts',[]):
            sid=p['shape']
            if sid is None:continue
            ref=build(sid)['ref']
            if ref in done:continue
            props=mass(sid)
            # Rigid body or hierarchy root uses exact Body total. Leaf/group
            # mass for fracture is already determined from its leaf masses.
            if sid==body['shape']:
                props=world_mass([dict(properties=props,rotation=[0,0,0,1],translation=[0,0,0])],mass=body['mass'])
            clone,_,_=with_mass_cache(model,ref,props)
            _col(b,ref,'$.properties.properties')[0]=_col(b,clone,'$.properties.properties')[0]
            done.add(ref)

def complete_metadata(model,asset,build,bone_records):
    b=Builder(model);b.m=model;done=set()
    for oid,owner in asset['destruction']['owners'].items():
        if oid not in asset.get('pro_piece_metadata_owners',asset['destruction']['owners']):continue
        parents={p.get('parent') for p in owner.get('parts',[])}
        for p in owner.get('parts',[]):
            if p['shape'] is None:continue
            pid=p['id'];ref=build(p['shape'])['ref']
            if ref in done:raise ValueError('Pro Piece shape shared across identities')
            done.add(ref);refs=_refs(b,ref);uid=words(oid,pid,'physics')
            if (oid,pid) not in bone_records:
                # Synthetic root: property map has a name and physical UUID;
                # no BoneBinding is generated for a non-rendered root.
                u=b.add(b.type('hknpDestructionShapeUuid'),[{'$.propertyKey':61954,**{'$.uuid.data[%d]'%i:v for i,v in enumerate(uid)}}],16)
                name=b.add(b.type('hknpDestructionShapeName'),[{'$.propertyKey':61953,'$.string':string(b,owner['name'] if p.get('parent') is None else str(pid))}],16)
                bone_records[oid,pid]=b.array(b.type('hkndFracturePiece'),'$.properties.entries',[{'$.object':name,'$.key':1},{'$.object':u,'$.key':3}]);refs.append(u)
            # No duplicate Name/UUID on a bone-driven shape. Matrix identity:
            # geometry and hierarchy transforms are baked in the same frame.
            d={'$.propertyKey':61952,'$.isHierarchicalCompound':0,'$.hasDestructionShapes':int(pid in parents)}
            d.update({'$.worldFromShape[%d]'%i:float(i%5==0) for i in range(16)})
            d.update({'$.sceneNodeUuid.data[%d]'%i:v for i,v in enumerate(uid)})
            meta=b.add(b.type('hknpDestructionShapeProperties'),[d],16)
            _set_refs(b,ref,refs+[meta])


def verify_piece_metadata(model,modules):
    """Validate the final packed graph, not the pre-serialization references."""
    import math
    from .native_motion_model import row_values
    from .native_modules import inventory
    from .havok_io.havok_fracture_compiler import topology
    b=Builder(model);b.m=model
    def row(ref,i=0):return row_values(model,ref,i)
    def rows(ref):return [row(ref,i) for i in range(model['records'][ref]['count'])] if ref else []
    def identity(r,key):return tuple(r[key+'[%d]'%i] for i in range(4))
    inv={r['name']:r for r in inventory(model)};verified={}
    for mod in modules:
        a=mod.get('destruction',{})
        if not a.get('pro_piece_metadata'):continue
        r=next(r for r in inv[mod['name']]['resources'] if r['type']=='hkndDestructionSystemData')
        native=rows(row(r['item'])['$.bodyCinfos']);system=r['systems'][0];count=0
        for oid,o in a['destruction']['owners'].items():
            if oid not in a.get('pro_piece_metadata_owners',a['destruction']['owners']):continue
            index=list(a['destruction']['owners']).index(oid);owner=native[index];body=row(system['body_array'],owner['$.rigidBodyIndex']);spec=a['bodies'][o['body']];mt=spec['motionType'];parents={p.get('parent') for p in o['parts']};idx=topology(o['parts'],o.get('connections',[]))['index']
            native_pieces=rows(row(row(owner['$.hInstance'])['$.hierarchy'])['$.fracturePieces'])
            def expected_mass(sid):
                if sid==spec['shape']:return float(spec['mass'])
                sh=a['shapes'][sid]
                if 'pro_fixed_mass' in sh:return float(sh['pro_fixed_mass'])
                if sh['kind']=='Compound':return sum(expected_mass(c['shape']) for c in sh['instances'])
                raise ValueError('Missing explicit Pro leaf mass')
            for p in o['parts']:
                if p['shape'] is None:continue
                np=native_pieces[idx[p['id']]];shape=row(np['$.shape'])['$.physicsShape'];refs=_refs(b,shape);types=[_type(b,i) for i in refs]
                def require(t):
                    if types.count(t)!=1:raise ValueError('Pro Piece needs exactly one '+t)
                    return row(refs[types.index(t)])
                meta=require('hknpDestructionShapeProperties');uid=require('hknpDestructionShapeUuid')
                if identity(meta,'$.sceneNodeUuid.data')!=identity(uid,'$.uuid.data') or identity(uid,'$.uuid.data')!=words(oid,p['id'],'physics') or meta['$.hasDestructionShapes']!=int(p['id'] in parents):raise ValueError('Pro Piece destruction identity mismatch')
                if np['$.lodMask']!=p['lodMask']:raise ValueError('Pro Piece lodMask mismatch')
                if mt:
                    mass=require('hknpShapeMassProperties')['$.compressedMassProperties.mass']
                    if not math.isclose(mass,expected_mass(p['shape']),rel_tol=1e-6):raise ValueError('Pro Piece native mass mismatch')
                elif 'hknpShapeMassProperties' in types:raise ValueError('Static Piece has unexpected simulated mass')
                count+=1
            if mt and not math.isclose(body['$.mass'],spec['mass'],rel_tol=1e-6):raise ValueError('Pro Body native mass mismatch')
        verified[mod['name']]=count
    return verified
