"""Experimental native TAG0 graph growth for an ordinary convex physics body.

This builder does NOT write WoT destruction (hknd) records and does not claim a
blank TAG0 type dictionary can yet be generated. It appends independent typed
ITEMs to an existing Havok 2020.2 asset, preserving all original TYPE records.
No Blender dependency; input mesh is a point cloud in Havok local coordinates.
"""
import math
import struct
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import GrowingTagfile
from .havok_editor_graph import ref, convex
from .havok_convex_rebuild import build_arrays, SCHEMA
from .havok_export_geometry import hull, mass_record
from .wot_havok_scanner import all_members


def _fields(rd,item):
    it=rd.item(item)
    return {m['name']:m['offset'] for m in all_members(rd.types[it['type_index']],rd.types)}


def _copy(rd,item,element=0):
    it=rd.item(item)
    if not 0<=element<it['count']:raise ValueError('Source ITEM element out of range')
    a=it['data_offset_absolute']+element*it['stride_bytes']
    return bytearray(rd.b[a:a+it['stride_bytes']])


def _set(b,fields,key,fmt,*v):
    if key not in fields:raise ValueError('Missing reflected field: '+key)
    struct.pack_into('<'+fmt,b,fields[key],*v)


def _new(w,source,blob,count=1):
    i=w.rd.item(source)
    return w.append_item(i['type_index'],bytes(blob),count,i['flags'])


def _source_convex(rd):
    """Find a radius-zero convex with a *verifiable* mass-cache encoding."""
    for it in rd.items[1:]:
        if it['type']!='hknpConvexShape' or it['count']!=1:continue
        s=rd.read(it['index'])[0]
        if s['convexRadius']!=0:continue
        try:
            h=s['hull'];ids=[ref(h,k) for k in SCHEMA]
            if len(set(ids))!=6:continue
            if any((rd.item(src)['type'],rd.item(src)['stride_bytes'])!=SCHEMA[k]
                   for k,src in zip(SCHEMA,ids)):
                continue
            props=ref(s['properties'],'properties')
            if not props or rd.item(props)['type']!='hknpShapeProperties::Entry':continue
            entry=rd.read(props)
            if len(entry)!=1:continue
            mass=ref(entry[0],'object')
            if not mass or rd.item(mass)['type']!='hknpShapeMassProperties':continue
            masscache=rd.read(mass)[0]['compressedMassProperties']
            v,f=hull(convex(rd,s)[0])
            # Must successfully reproduce its own native encoding.
            mass_record(masscache,v,f,v,f)
            return it['index'],s,props,mass,ids,v,f
        except (ValueError,KeyError,TypeError,IndexError,OverflowError,struct.error):
            continue
    raise ValueError('No radius-zero convex mass-cache template matches the native schema')


def _choose_system(rd,sys_id=None):
    # Exclude systems with destruction body references: their body indices are
    # externally indexed and changing the array is not yet verified.
    protected=set()
    for it in rd.items[1:]:
        if it['type']!='hkndDestructionSystemData':continue
        for ds in rd.read(it['index']):
            for asset in rd.read(ref(ds,'physicsData')):
                for s in rd.read(ref(asset,'systemDatas')):
                    if isinstance(s,dict):protected.add(s.get('item_ref',0))
    candidates=[]
    for it in rd.items[1:]:
        if it['type']!='hknpPhysicsSystemData' or it['index'] in protected or it['count']!=1:continue
        system=rd.read(it['index'])[0]
        bi=ref(system,'bodyCinfos');ma=ref(system,'materials')
        if not bi or not ma or rd.item(bi)['type']!='hknpPhysicsSystemData::ExtendedBodyCinfo':continue
        rows=rd.read(bi)
        if not rows:continue
        # Prefer ordinary collision systems with a preexisting convex/compound body.
        if not any(ref(r,'shape') for r in rows):continue
        score=2 if any(ref(r,'shape') and rd.item(ref(r,'shape'))['type']=='hknpCompoundShape' for r in rows) else 1
        candidates.append((score,it['index'],system,bi))
    if sys_id is not None:candidates=[x for x in candidates if x[1]==sys_id]
    if not candidates:raise ValueError('No safe ordinary physics system found (destruction system is never grown)')
    return max(candidates,key=lambda x:(x[0],-x[1]))[1:]


def add_convex_body(raw,vertices,name='New Convex Body',position=(0,0,0),orientation=(0,0,0,1),
                    mass=1.,dynamic=False,linear_velocity=(0,0,0),angular_velocity=(0,0,0),system_item=None):
    """Append a *new independent* convex and Body to a non-destruction system.

    Returns (new_havok_bytes, report). Does not synthesize a new TYPE dictionary
    from nothing; this is native graph growth of an existing imported asset.
    """
    if not isinstance(name,str) or not name or '\0' in name or len(name.encode('utf8'))>120:
        raise ValueError('Body name must be 1..120 UTF-8 bytes without NUL')
    p,q=(tuple(float(x) for x in position),tuple(float(x) for x in orientation))
    v,w=(tuple(float(x) for x in linear_velocity),tuple(float(x) for x in angular_velocity))
    if any(not math.isfinite(x) for arr in (p,q,v,w) for x in arr):raise ValueError('Nonfinite body transform or velocity')
    if (len(p),len(q),len(v),len(w))!=(3,4,3,3) or not .999<=sum(x*x for x in q)<=1.001:
        raise ValueError('Expected position3, unit quaternion4, velocity3 and angular_velocity3')
    if dynamic and (not math.isfinite(float(mass)) or mass<=0):raise ValueError('Dynamic body requires positive mass')
    new_v,new_f=hull(vertices)
    arrays=build_arrays(new_v,new_f)
    rd=MeshReader(raw)
    system_id,system,body_id=_choose_system(rd,system_item)
    shape_id,shape,prop_id,mass_id,array_ids,old_v,old_f=_source_convex(rd)
    wtr=GrowingTagfile(raw)
    # Create independent child ITEM arrays and a mass cache, without aliasing the
    # source hull, properties or shape. Existing physics shapes are untouched.
    new_arrays={}
    for (key,src) in zip(SCHEMA,array_ids):
        it=rd.item(src);typ,stride=SCHEMA[key]
        if it['type']!=typ or it['stride_bytes']!=stride:raise ValueError('Convex hull TYPE mismatch')
        new_arrays[key]=_new(wtr,src,arrays[key],len(arrays[key])//stride)
    mass_src=rd.read(mass_id)[0]['compressedMassProperties']
    cache=mass_record(mass_src,old_v,old_f,new_v,new_f)
    massblob=_copy(rd,mass_id);_set(massblob,_fields(rd,mass_id),'compressedMassProperties','32s',cache)
    new_mass=_new(wtr,mass_id,massblob)
    propblob=_copy(rd,prop_id);_set(propblob,_fields(rd,prop_id),'object','I',new_mass)
    new_prop=_new(wtr,prop_id,propblob)
    shapeblob=_copy(rd,shape_id);sf=_fields(rd,shape_id)
    _set(shapeblob,sf,'properties','I',new_prop)
    # hull is a nested struct. The six reflected hkRelPtr fields are packed
    # back-to-back at offsets 24,28,32,36,40,44 in the verified layout.
    if sf.get('hull')!=24 or rd.item(shape_id)['stride_bytes']!=52:raise ValueError('Unknown convex shape layout')
    for j,key in enumerate(SCHEMA):struct.pack_into('<I',shapeblob,24+j*4,new_arrays[key])
    new_shape=_new(wtr,shape_id,shapeblob)
    # Every created Body has its own label ITEM; do not modify existing names.
    char_type=next((it['index'] for it in rd.items[1:] if it['type']=='char' and it['stride_bytes']==1),0)
    if not char_type:raise ValueError('No native char type in TYPE dictionary')
    name_id=_new(wtr,char_type,name.encode('utf8')+b'\0',len(name.encode('utf8'))+1)
    src_body=rd.read(body_id)[0];bblob=_copy(rd,body_id);bf=_fields(rd,body_id)
    for key,fmt,value in [('shape','I',(new_shape,)),('name','I',(name_id,)),
                          ('motionType','B',(2 if dynamic else 0,)),('mass','f',(float(mass) if dynamic else -1.,)),
                          ('position','4f',p+(1. if dynamic else 0.,)),('orientation','4f',q),
                          ('linearVelocity','4f',v+(0.,)),('angularVelocity','4f',w+(0.,)),
                          ('desiredBodyIndex','I',(16777215,)),('motionId','I',(2147483647,)),
                          ('attachedBody','i',(-1,)),('materialId','H',(0,))]:
        _set(bblob,bf,key,fmt,*value)
    motion_id=ref(system,'motionProperties')
    if dynamic:
        if not motion_id:
            # Attach a new native profile table to the ordinary physics system;
            # use a verified existing 2020.2 motion-properties record as seed.
            donor=next((it['index'] for it in rd.items[1:] if it['type']=='hknpMotionProperties' and it['count']>0),0)
            if not donor:raise ValueError('No native motion profile to instantiate')
            motion_id=_new(wtr,donor,_copy(rd,donor),1)
            sys_it=rd.item(system_id)
            system_off=sys_it['data_offset_absolute']+_fields(rd,system_id)['motionProperties']
            wtr.modify(system_off,struct.pack('<I',motion_id),'new motion table ref')
        _set(bblob,bf,'motionPropertiesId','H',0)
    else:_set(bblob,bf,'motionPropertiesId','H',65535)
    # Clone the named Body record into the *system's* body array. The root
    # hknpPhysicsSystemData already points to this array ITEM (count is in ITEM).
    bit=rd.item(body_id)
    if bit['type']!='hknpPhysicsSystemData::ExtendedBodyCinfo':raise ValueError('Unknown Body TYPE')
    body_raw=raw[bit['data_offset_absolute']:bit['data_offset_absolute']+bit['stride_bytes']*bit['count']]
    new_element=bit['count'];wtr.relocate(body_id,body_raw+bytes(bblob),new_element+1)
    out=wtr.produce();checked=MeshReader(out)
    saved=checked.read(body_id)[new_element]
    if (ref(saved,'shape')!=new_shape or ref(saved,'name')!=name_id or saved['motionType']!=(2 if dynamic else 0)
        or abs(saved['mass']-(float(mass) if dynamic else -1.))>1e-5 or
        (dynamic and saved['motionPropertiesId']!=0)):
        raise ValueError('Native appended Body failed reference roundtrip')
    if len(checked.read(ref(checked.read(system_id)[0],'bodyCinfos')))!=new_element+1:
        raise ValueError('System Body array pointer lost')
    other=checked.read(new_shape)[0]
    if not all(ref(other['hull'],key)==new_arrays[key] for key in SCHEMA):
        raise ValueError('New convex hull refs did not roundtrip')
    if ref(checked.read(new_prop)[0],'object')!=new_mass:
        raise ValueError('New convex mass-property ref failed')
    if any(ref(checked.read(shape_id)[0]['hull'],key)!=src for key,src in zip(SCHEMA,array_ids)):
        raise ValueError('Original shape was inadvertently changed')
    report={'system_item':system_id,'body_item':body_id,'body_element':new_element,
            'shape_item':new_shape,'name_item':name_id,'mass_item':new_mass,
            'geometry_vertices':len(new_v),'geometry_faces':len(new_f),
            'dynamic':bool(dynamic),'added_items':len(checked.items)-len(rd.items),
            'motion_table_item':motion_id or 0}
    return out,report
