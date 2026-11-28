"""Append generated compound native records to a TYPE-based model.
Child shape references must already exist in the same model. No source DATA.
Full world/resource creation is outside this module.
"""
from .native_mesh_model import Builder,aabb
from .havok_io.havok_compound_compiler import compile_compound,instance_bounds


def source_radius_policy(model,sid):
    """The observed native alternatives are zero or max native child radius."""
    import math
    from .native_motion_model import row_values as val
    v=val(model,sid);r=v['$.convexRadius']
    if r==0:return 'zero'
    ar=v['$.instances.elements'];refs=[val(model,ar,i)['$.shape'] for i in range(model['records'][ar]['count'])]
    mr=max((val(model,ref)['$.convexRadius'] for ref in refs if ref),default=0.)
    if not math.isfinite(r) or r<0:raise ValueError('Invalid source Compound radius')
    if not math.isclose(r,mr,rel_tol=1e-6,abs_tol=1e-8):return {'explicit':float(r)}
    return 'max_children'


def rigid_instance_fields(rotation, translation, source_flags=64):
    """Encode the observed unscaled native instance layouts. Source 70 is
    retained for rigid rotations; source 66 can also represent identity.
    The rotation-only case uses the same transform-enabled representation.
    """
    import numpy as np
    from .havok_io.havok_fracture_compiler import rotation_matrix
    R=rotation_matrix(rotation);t=np.asarray(translation,float)
    if t.shape!=(3,) or not np.isfinite(t).all() or source_flags not in (64,66,70):raise ValueError('Invalid rigid instance')
    rotated=not np.allclose(R,np.eye(3),atol=1e-8,rtol=0)
    moved=not np.allclose(t,0,atol=1e-8,rtol=0)
    flags=70 if rotated else max(source_flags,66 if moved else 64)
    if flags==64:return {}
    return dict(rotation=list(rotation) if rotated else [0,0,0,1],translation=t.tolist() if moved else [0,0,0],flags=flags)


def validate_source_rigid_instance(row):
    import numpy as np
    from .havok_io.havok_fracture_compiler import rotation_matrix
    q=[row['$.rotation[%d]'%i] for i in range(4)];t=[row['$.translation.'+k] for k in 'xyz'];flags=row['$.flags']
    if [row['$.scale.'+k] for k in 'xyz']!=[1,1,1]:raise ValueError('Scaled native instance not migrated')
    R=rotation_matrix(q)
    if flags not in (64,66,70) or (flags<70 and not np.allclose(R,np.eye(3),atol=1e-6,rtol=0)) or (flags==64 and not np.allclose(t,0,atol=1e-6,rtol=0)):
        raise ValueError('Unsupported native instance transform')
    return flags


def append_compound(model, instances, *, dynamic=False, mutable=False, user_data=0, radius_policy='zero'):
    if mutable and not dynamic:raise ValueError('Mutable compound requires dynamic tree')
    b=Builder(model);b.m=model;tid=b.type('hknpCompoundShape');bounds=[];rows=[]
    for inst in instances:
        ref=inst['shape'];rec=model['records'].get(ref)
        if rec is None or rec['count']!=1 or not model['types'][rec['type']]['name'].startswith('hknp') or 'Shape' not in model['types'][rec['type']]['name']:raise ValueError('Invalid child shape reference')
        q=inst.get('rotation',(0,0,0,1));t=inst.get('translation',(0,0,0));s=inst.get('scale',(1,1,1))
        bounds.append(instance_bounds(inst['vertices'],q,t,s,inst.get('radius',0)))
        # Instance flags supplied explicitly by caller. Identity default from known examples.
        flags=inst.get('flags',64)
        if flags==64 and (tuple(q)!=(0,0,0,1) or tuple(t)!=(0,0,0) or tuple(s)!=(1,1,1)):raise ValueError('Nonidentity transform needs explicit native instance flags')
        rows.append({**{'$.rotation[%d]'%i:x for i,x in enumerate(q)},**{'$.translation.'+a:x for a,x in zip('xyz',t)},**{'$.scale.'+a:x for a,x in zip('xyz',s)},'$.flags':flags,'$.shapeTag':inst.get('shapeTag',65535),'$.destructionTag':inst.get('destructionTag',65535),'$.shape':ref})
    import math
    from .native_motion_model import row_values as val
    if isinstance(radius_policy,dict) and set(radius_policy)=={'explicit'}:
        native_radius=float(radius_policy['explicit'])
        if not math.isfinite(native_radius) or native_radius<0:raise ValueError('Invalid explicit Compound radius')
    elif radius_policy in ('zero','max_children'):
        native_radius=max((val(model,i['shape'])['$.convexRadius'] for i in instances),default=0.) if radius_policy=='max_children' else 0.
    else:raise ValueError('Unknown Compound radius policy')
    g=compile_compound(bounds,dynamic=dynamic)
    for i,r in enumerate(rows):r['$.leafIndex']=g['instanceLeafIndices'][i]
    instid=b.array(tid,'$.instances.elements',rows);pre='$.boundingVolumeData.'
    tree=g['aabbTree'];ar=[{'$.aabb.'+k+'[%d]'%i:x for k in ('min','max') for i,x in enumerate(v[k])} for v in tree['nodes']]
    sr=[{**{'$.'+k+'[%d]'%i:x for k in ('lx','hx','ly','hy','lz','hz','data') for i,x in enumerate(v[k])},'$.isLeaf':int(v['isLeaf'])} for v in g['simdTree']['nodes']]
    row={'$.type':12,'$.dispatchType':3,'$.flags':4,'$.numShapeKeyBits':g['instanceKeyBits'],'$.convexRadius':native_radius,'$.userData':user_data,'$.properties.properties':0,'$.shapeTagCodecInfo':4294967295,'$.instances.elements':instid,'$.instances.firstFree':-1,'$.instances.numAllocated':len(rows),'$.instanceVelocities':0,'$.boundingRadius':g['boundingRadius'],'$.isMutable':int(mutable),'$.estimatedNumShapeKeys':sum(inst.get('estimated_keys',1) for inst in instances),pre+'aabbTree.nodes':b.array(tid,pre+'aabbTree.nodes',ar),pre+'simdTree.nodes':b.array(tid,pre+'simdTree.nodes',sr),pre+'simdTree.isCompact':int(not dynamic),pre+'type':g['type']}
    row.update(aabb('$.aabb',g['aabb']));row.update({pre+'aabbTree.'+k:tree[k] for k in ('firstFree','numLeaves','path','root')});return b.add(tid,[row],16),g


def attach_mass_property(model,shape_id,properties,*,inertia_multiplier=1.0):
    """Attach a freshly calculated native mass property to a shape with no properties.
    Reject existing properties rather than overwrite a material/destruction graph.
    """
    import struct
    from .havok_io.havok_mass_compiler import pack_mass
    b=Builder(model);b.m=model;rec=model['records'][shape_id];tid=rec['type'];fields=b.fields(tid);pidx=next(i for i,f in enumerate(fields) if f[3]=='$.properties.properties')
    if rec['count']!=1 or rec['columns'][pidx]!=[0]:raise ValueError('Shape already has properties or multiple rows')
    raw=pack_mass(properties,inertia_multiplier=inertia_multiplier);mt=b.type('hknpShapeMassProperties');row={'$.propertyKey':61696};prefix='$.compressedMassProperties.'
    # Follow exact reflected signedness for the packed 16-bit fields.
    for off,w,k,path,sub in b.fields(mt):
        if not path.startswith(prefix):continue
        chunk=raw[off-8:off-8+w]
        if k=='float_bits':row[path]=struct.unpack('<f',chunk)[0]
        else:row[path]=int.from_bytes(chunk,'little',signed=bool(model['types'][sub]['resolved_format']&512))
    mass_id=b.add(mt,[row],16);prop=b.array(tid,'$.properties.properties',[{'$.object':mass_id}]);rec['columns'][pidx]=[prop];return mass_id,raw
