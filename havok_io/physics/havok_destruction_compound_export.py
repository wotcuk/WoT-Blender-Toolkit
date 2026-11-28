# -*- coding: utf-8 -*-
"""TAG0 2020.2 native authoring for a new dynamic compound Destruction root.

All dependencies are actual source-local reflected 2020.2 schemas. The source
TYPE dictionary is retained. No fresh, empty TAG0 generation is implied.
This module has no Blender dependency; only the caller translates coordinates.
"""
import math
import struct
import numpy as np
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import GrowingTagfile
from .havok_editor_graph import ref,convex
from .havok_convex_rebuild import build_arrays,SCHEMA
from .havok_export_geometry import hull,solid_properties,pack_vector,pack_axes,mass_record,unpack_vector
from .havok_graph_build import _fields,_copy,_set,_new,_source_convex

_SENTINEL=3.402820018375656e38


def _locate_destruction_root(rd,root_index):
    if type(root_index)!=int or root_index<0:raise ValueError('Destruction root index must be a nonnegative integer')
    results=[]
    for it in rd.items[1:]:
        if it['type']!='hkndDestructionSystemData':continue
        for ds in rd.read(it['index']):
            roots=ref(ds,'bodyCinfos')
            if not roots:continue
            rows=rd.read(roots)
            if root_index>=len(rows):continue
            scenes=rd.read(ref(ds,'physicsData'))
            sysrefs=[]
            for scene in scenes:
                for sr in rd.read(ref(scene,'systemDatas')):
                    idx=sr.get('item_ref',0) if isinstance(sr,dict) else 0
                    if idx and rd.item(idx)['type']=='hknpPhysicsSystemData':sysrefs.append(idx)
            if len(set(sysrefs))!=1:raise ValueError('Destruction system needs exactly one identifiable physics system')
            sys_idx=sysrefs[0]
            sy=rd.read(sys_idx)
            if len(sy)!=1:raise ValueError('Ambiguous physics system array')
            body_item=ref(sy[0],'bodyCinfos')
            if rd.item(body_item)['type']!='hknpPhysicsSystemData::ExtendedBodyCinfo':raise ValueError('Wrong hknp body array TYPE')
            seed=rows[root_index]['rigidBodyIndex']
            if not 0<=seed<len(rd.read(body_item)):raise ValueError('Destruction root references invalid native body')
            results.append((roots,root_index,body_item,seed,sys_idx))
    if len(results)!=1:raise ValueError('Destruction root is missing or ambiguous across systems')
    return results[0]


def _checked_shape_template(rd):
    for it in rd.items[1:]:
        if it['type']!='hknpCompoundShape' or it['count']!=1:continue
        c=rd.read(it['index'])[0]
        if c['type']!=12 or c['dispatchType']!=3 or c['isMutable'] or c['convexRadius']!=0:continue
        inst=ref(c['instances'],'elements');sim=ref(c['boundingVolumeData']['simdTree'],'nodes')
        if not inst or not sim or not c['boundingVolumeData']['simdTree']['isCompact']:continue
        if rd.item(inst)['stride_bytes']!=64 or rd.item(sim)['stride_bytes']!=128:continue
        if c['boundingVolumeData']['type']!=2 or ref(c['boundingVolumeData']['aabbTree'],'nodes'):continue
        props=ref(c['properties'],'properties')
        if not props:continue
        entries=rd.read(props)
        if len(entries)!=3:continue
        if [rd.item(ref(e,'object'))['type'] for e in entries]!=['hknpShapeMassProperties','hknpDestructionShapeProperties','hknpDestructionShapeUuid']:continue
        return it['index'],inst,sim,props,ref(entries[0],'object')
    raise ValueError('No verified 2020.2 compound template with destruction properties')


def _new_convex(rd,w,points,source):
    shape_id,shape,prop_id,mass_id,array_ids,old_v,old_f=source
    new_v,new_f=hull(points)
    arrays=build_arrays(new_v,new_f)
    new_arrays={}
    for key,src in zip(SCHEMA,array_ids):
        stride=SCHEMA[key][1]
        new_arrays[key]=_new(w,src,arrays[key],len(arrays[key])//stride)
    cache=mass_record(rd.read(mass_id)[0]['compressedMassProperties'],old_v,old_f,new_v,new_f)
    mb=_copy(rd,mass_id);_set(mb,_fields(rd,mass_id),'compressedMassProperties','32s',cache)
    m_new=_new(w,mass_id,mb)
    pb=_copy(rd,prop_id);_set(pb,_fields(rd,prop_id),'object','I',m_new)
    prop_new=_new(w,prop_id,pb)
    b=_copy(rd,shape_id);sf=_fields(rd,shape_id)
    if sf.get('hull')!=24 or len(b)!=52:raise ValueError('Unexpected 2020.2 convex layout')
    _set(b,sf,'properties','I',prop_new)
    for j,key in enumerate(SCHEMA):struct.pack_into('<I',b,24+4*j,new_arrays[key])
    sid=_new(w,shape_id,b)
    return sid,new_v,new_f


def _comp_mass(parts,mass):
    # Homogeneous non-overlapping convex parts. The physics cache is the sum of
    # native zero-radius convex solids, weighted to requested Body mass.
    props=[solid_properties(v,f) for v,f in parts]
    total=sum(x[0] for x in props)
    if total<=1e-12:raise ValueError('Compound has no volume')
    center=sum((volume*np.asarray(c) for volume,c,I in props),np.zeros(3))/total
    inert=np.zeros((3,3))
    for volume,c,unit_inertia in props:
        d=np.asarray(c)-center
        inert+=unit_inertia+volume*(float(d@d)*np.eye(3)-np.outer(d,d))
    inertia=inert*mass/total
    eig,axes=np.linalg.eigh(inertia)
    if eig[0]<=0:raise ValueError('Compound inertia must be positive')
    eig=eig[::-1];axes=axes[:,::-1]
    if np.linalg.det(axes)<0:axes[:,2]*=-1
    cache=pack_vector(center)+pack_vector(eig)+pack_axes(axes)+struct.pack('<2f',mass,total)
    c2,step=unpack_vector(cache[:8])
    if np.max(np.abs(c2-center))>step*1.01:raise ValueError('Packed Compound COM failed')
    return cache


def _simd_tree(bounds):
    """Compact 4-way tree: Node[0] sentinel, Node[1] internal, <=4 leaves.

    Native max-16 instances, matching 2020.2 compact tree indices and
    hknpShapeInstance.leafIndex for the leaf traversal order.
    """
    count=len(bounds)
    if count<1 or count>16:raise ValueError('Compound authoring supports 1..16 convex pieces')
    groups=[list(range(i,min(i+4,count))) for i in range(0,count,4)]
    # A node stores SoA packed min/max XYZ as four float lanes, then four u32
    # leaf instance indexes (leaf) or child node indexes (internal).
    def node_blob(entries,leaf):
        if len(entries)>4:raise AssertionError('SimdTree fanout > 4')
        coords=[]
        for coord in range(3):
            coords.append(tuple(b[0][coord] for b,x in entries)+(_SENTINEL,)*(4-len(entries)))
            coords.append(tuple(b[1][coord] for b,x in entries)+(-_SENTINEL,)*(4-len(entries)))
        ids=tuple(x for b,x in entries)+(0,)*(4-len(entries))
        return struct.pack('<24f4I',*(sum((list(x) for x in coords),[])+list(ids)))+(b'\x01' if leaf else b'\x00')+b'\0'*15
    groups_bounds=[]
    for grp in groups:
        lo=tuple(min(bounds[j][0][k] for j in grp) for k in range(3))
        hi=tuple(max(bounds[j][1][k] for j in grp) for k in range(3))
        groups_bounds.append((lo,hi))
    sentinel=node_blob([],False)
    root=node_blob([(bounds_group,i+2) for i,bounds_group in enumerate(groups_bounds)],False)
    leaves=[node_blob([(bounds[j],j) for j in group],True) for group in groups]
    # Every instance leafIndex points to the compact tree's leaf-key ordering.
    leafpos={j:i for i,j in enumerate(sum(groups,[]))}
    return sentinel+root+b''.join(leaves),leafpos


def add_destruction_compound_body(raw,parts,name,mass,position=(0,0,0),orientation=(0,0,0,1),
                                  linear_velocity=(0,0,0),angular_velocity=(0,0,0),root_index=0):
    """Append independent native convex pieces + Compound + Dynamic Body.

    Opt-in: Rebinds one existing hkndBodyCinfo root index to the new Body.
    Never synthesizes fracture hierarchy or modifies child visual bindings.
    """
    if not isinstance(name,str) or not name or '\0' in name or len(name.encode('utf8'))>120:raise ValueError('Invalid Body name')
    if not isinstance(parts,(list,tuple)) or not 1<=len(parts)<=16:raise ValueError('Need 1..16 separate convex Part meshes')
    if not math.isfinite(float(mass)) or float(mass)<=0:raise ValueError('Mass must be positive')
    position=tuple(float(x) for x in position);orientation=tuple(float(x) for x in orientation)
    linear_velocity=tuple(float(x) for x in linear_velocity);angular_velocity=tuple(float(x) for x in angular_velocity)
    if (len(position),len(orientation),len(linear_velocity),len(angular_velocity))!=(3,4,3,3):raise ValueError('Invalid transform dimensionality')
    if not all(math.isfinite(x) for seq in (position,orientation,linear_velocity,angular_velocity) for x in seq):raise ValueError('Nonfinite Body data')
    if not .999<=sum(x*x for x in orientation)<=1.001:raise ValueError('Unit quaternion required')
    rd=MeshReader(raw)
    ds_item,root_index,body_item,seed_index,system_item=_locate_destruction_root(rd,root_index)
    if rd.read(ds_item)[root_index]['rigidBodyIndex']!=seed_index:raise ValueError('Unstable destruction root')
    source=rd.read(body_item)[seed_index]
    if source['motionType']!=2 or not source['motionPropertiesId'] in range(65535):
        raise ValueError('Target Destruction root must have verified dynamic Body and valid motion profile')
    system=rd.read(system_item)[0];motion=ref(system,'motionProperties')
    if not motion or not 0<=source['motionPropertiesId']<rd.item(motion)['count']:
        raise ValueError('Dynamic Destruction motion profile missing')
    compound_src,instance_src,simd_src,props_src,mass_src=_checked_shape_template(rd)
    convex_source=_source_convex(rd)
    # V5.3: native fracture identity (UUID/bone) must not depend on Blender's
    # arbitrary child-object iteration order. Match spatially to source slots.
    from .havok_destruction_part_map import match_parts_to_fractures
    parts,part_mapping=match_parts_to_fractures(rd,parts,root_index)
    w=GrowingTagfile(raw)
    shapes=[];solids=[];boxes=[]
    for points in parts:
        sid,vs,fs=_new_convex(rd,w,points,convex_source)
        shapes.append(sid);solids.append((vs,fs))
        lo=tuple(min(v[j] for v in vs) for j in range(3));hi=tuple(max(v[j] for v in vs) for j in range(3))
        boxes.append((lo,hi))
    tree,leaves=_simd_tree(boxes)
    sim_id=_new(w,simd_src,tree,len(tree)//128)
    # Instance layout validated against existing reflected hknpShapeInstance.
    if rd.item(instance_src)['stride_bytes']!=64:raise ValueError('Unsupported instance size')
    instance_template=_copy(rd,instance_src)
    inst_raw=bytearray()
    for k,shapeid in enumerate(shapes):
        b=bytearray(instance_template)
        struct.pack_into('<4f',b,0,0.,0.,0.,1.)
        struct.pack_into('<3f',b,16,0.,0.,0.)
        struct.pack_into('<H',b,28,leaves[k])
        struct.pack_into('<B',b,30,64)
        struct.pack_into('<3f',b,32,1.,1.,1.)
        struct.pack_into('<HHI',b,44,65535,65535,shapeid)
        inst_raw.extend(b)
    inst_id=_new(w,instance_src,inst_raw,len(shapes))
    comp_mass_bytes=_comp_mass(solids,float(mass))
    mb=_copy(rd,mass_src);_set(mb,_fields(rd,mass_src),'compressedMassProperties','32s',comp_mass_bytes)
    comp_mass_id=_new(w,mass_src,mb)
    # The template's Destruction properties + UUID are preserved for native
    # WoT root compatibility; only mass/volume are independent.
    props_data=bytearray(b''.join(_copy(rd,props_src,i) for i in range(rd.item(props_src)['count'])))
    pf=_fields(rd,props_src)
    struct.pack_into('<I',props_data,pf['object'],comp_mass_id)
    prop_id=_new(w,props_src,props_data,rd.item(props_src)['count'])
    cb=_copy(rd,compound_src);cf=_fields(rd,compound_src)
    if (cf.get('properties'),cf.get('instances'),cf.get('aabb'),cf.get('boundingRadius'),cf.get('estimatedNumShapeKeys'),cf.get('boundingVolumeData'))!=(20,28,48,80,88,92):raise ValueError('Unexpected compound layout')
    _set(cb,cf,'properties','I',prop_id)
    _set(cb,cf,'instances','I',inst_id)
    struct.pack_into('<iI',cb,32,-1,len(shapes))
    struct.pack_into('<B',cb,4,len(shapes).bit_length())
    lo=tuple(min(x[0][j] for x in boxes) for j in range(3));hi=tuple(max(x[1][j] for x in boxes) for j in range(3))
    struct.pack_into('<4f4f',cb,48,*(lo+(0.,)+hi+(0.,)))
    struct.pack_into('<f',cb,80,math.sqrt(sum((hi[i]-lo[i])**2 for i in range(3)))*.5)
    struct.pack_into('<i',cb,88,len(shapes))
    struct.pack_into('<I',cb,112,sim_id)
    comp_id=_new(w,compound_src,cb)
    name_source=next((it['index'] for it in rd.items[1:] if it['type']=='char' and it['stride_bytes']==1),0)
    if not name_source:raise ValueError('Native char TYPE missing')
    name_raw=name.encode('utf8')+b'\0'
    name_id=_new(w,name_source,name_raw,len(name_raw))
    body_blob=_copy(rd,body_item,seed_index);bf=_fields(rd,body_item)
    for key,fmt,v in [('shape','I',(comp_id,)),('name','I',(name_id,)),('motionType','B',(2,)),
                      ('mass','f',(float(mass),)),('position','4f',position+(1.,)),
                      ('orientation','4f',orientation),('linearVelocity','4f',linear_velocity+(0.,)),
                      ('angularVelocity','4f',angular_velocity+(0.,)),('desiredBodyIndex','I',(16777215,)),
                      ('motionId','I',(2147483647,)),('attachedBody','i',(-1,))]:
        _set(body_blob,bf,key,fmt,*v)
    old_body_raw=raw[rd.item(body_item)['data_offset_absolute']:rd.item(body_item)['data_offset_absolute']+rd.item(body_item)['count']*rd.item(body_item)['stride_bytes']]
    new_index=rd.item(body_item)['count']
    w.relocate(body_item,old_body_raw+body_blob,new_index+1)
    w.modify(rd.item(ds_item)['data_offset_absolute']+root_index*rd.item(ds_item)['stride_bytes']+_fields(rd,ds_item)['rigidBodyIndex'],struct.pack('<i',new_index),'hknd root to new Compound Body')
    out=w.produce()
    chk=MeshReader(out)
    grow=chk.read(body_item);comp=chk.read(comp_id)[0]
    if (len(grow)!=new_index+1 or ref(grow[new_index],'shape')!=comp_id or
        chk.read(ds_item)[root_index]['rigidBodyIndex']!=new_index or
        ref(comp['instances'],'elements')!=inst_id or
        ref(comp['boundingVolumeData']['simdTree'],'nodes')!=sim_id or
        len(chk.read(inst_id))!=len(shapes) or
        [ref(x,'shape') for x in chk.read(inst_id)]!=shapes):
        raise ValueError('Compound/Body/Destruction native references failed roundtrip')
    for i,shape_id in enumerate(shapes):
        x=chk.read(shape_id)[0]
        if chk.item(shape_id)['type']!='hknpConvexShape' or len(chk.read(ref(x['hull'],'vertices')))!=len(solids[i][0]):raise ValueError('New independent convex failed roundtrip')
    if chk.read(ds_item)[root_index]['rigidBodyIndex']==seed_index:raise ValueError('Root was not changed')
    return out,{'root_item':ds_item,'root_element':root_index,'physics_system':system_item,
                'body_item':body_item,'body_index':new_index,'body_name':name,'compound_item':comp_id,
                'instance_item':inst_id,'simd_tree_item':sim_id,'shape_items':shapes,'mass_item':comp_mass_id,
                'part_count':len(shapes),'added_item_count':len(chk.items)-len(rd.items),
                'part_mapping':part_mapping}
