# SPDX-License-Identifier: MIT
"""WoT TAG0 2020.2 fresh native graph compiler (experimental).

Input: up to 48 named, closed, three-dimensional convex point sets
(1..16 physical leaves) in Havok asset-local coordinates.
Output: a new TAG0 with fresh DATA/ITEM records,
one dynamic body, an hknd destruction hierarchy, individual hulls, a
compound BVH, per-piece BoneBinding and a connection graph.

The TYPE schema and opaque default fields come from the bundled, game-tested
seven-piece reference manifest. This is NOT an independent implementation of
every undocumented Havok native field and does NOT generate a skinned visual.
Never modify the working imported source or original in-place.
"""
import hashlib
import json
import math
import re
import struct
import uuid
from pathlib import Path

from .havok_tag0_writer import build as write_seed, validate_item_schema
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import GrowingTagfile
from .havok_graph_build import _fields, _copy, _set, _new
from .havok_destruction_compound_export import (_locate_destruction_root,
    _checked_shape_template, _comp_mass, _simd_tree)
from .havok_destruction_graph_export import auto_edges, _pivot, NO_CONNECTION
from .havok_export_geometry import hull, solid_properties, pack_vector
from .havok_convex_rebuild import SCHEMA,build_arrays
from .havok_destruction_geometry_link import _mass_record
from .havok_editor_graph import ref
from .havok_tag0_compact import repack

SEED_PATH = Path(__file__).with_name('havok_tag0_seed.json')
_MAX_PARTS = 48
_MAX_LEAVES = 16

# These native fields and their sizes were verified in WoT Havok 2020.2
# samples including a large six-variant destruction asset and a static-only
# resource. The remaining native fields use conservative existing defaults.
_MOTION_FIELDS = ('gravityFactor', 'timeFactor', 'maxLinearSpeed',
                  'maxAngularSpeed', 'linearDamping', 'angularDamping')
_MATERIAL_FIELDS = ('dynamicFriction', 'staticFriction', 'restitution')

def _valid_parameters(motion, material):
    fields=(_MOTION_FIELDS,_MATERIAL_FIELDS)
    result=[]
    for src,allowed in zip((motion,material),fields):
        src={} if src is None else src
        if not isinstance(src,dict):raise ValueError('Motion/material parameters must be dictionaries')
        extra=set(src)-set(allowed)
        if extra:raise ValueError('Unsupported native physical properties: '+', '.join(sorted(extra)))
        values={}
        for key,val in src.items():
            value=float(val)
            if not math.isfinite(value):raise ValueError(key+' must be finite')
            if value<0.:raise ValueError(key+' must be non-negative')
            if key=='restitution' and value>1.:raise ValueError('Restitution must be 0..1')
            if value>1.e4:raise ValueError(key+' exceeds verified engineering range')
            values[key]=value
        result.append(values)
    return tuple(result)

_DESTRUCTION_FIELDS = ('density','destructionRadius','elasticity','breakingStrength','yieldStrength')

def _valid_destruction_profiles(per_part, count):
    if per_part is None:per_part=[None]*count
    if not isinstance(per_part,(tuple,list)) or len(per_part)!=count:
        raise ValueError('Destruction profiles must match the number of Parts')
    verified=[]
    for index,source in enumerate(per_part):
        if source is None:verified.append(None);continue
        if not isinstance(source,dict):
            raise ValueError('Part %d destruction profile must be a dictionary'%(index+1))
        if set(source)-set(_DESTRUCTION_FIELDS):
            raise ValueError('Unknown destruction material field on Part %d'%(index+1))
        if not source:
            raise ValueError('Part %d has an empty Destruction profile'%(index+1))
        vals={}
        for key,value in source.items():
            v=float(value)
            if not math.isfinite(v) or v<0. or v>1.e9:
                raise ValueError('Invalid destruction material '+key+' on Part %d'%(index+1))
            vals[key]=v
        verified.append(vals)
    return verified


def _destruction_library(rd,wr,ds_id,profiles,count):
    """Create unique hkndMaterial entries for Part profiles.

    Material indices belong to the local hkndMaterialLibrary, NOT the native
    seed ITEM IDs. The root piece intentionally keeps invalid material ID.
    """
    destr_item=next((it['index'] for it in rd.items if it['type']=='hkndDestructionSystemData'),None)
    if destr_item is None:raise ValueError('No destruction material library owner')
    lib_ref=ref(rd.read(destr_item)[0],'mtlLibrary')
    lib=rd.read(lib_ref)[0]
    mat_info=lib['materials']
    old_id=ref(mat_info,'elements')
    it=rd.item(old_id)
    if it['type'] not in ('hkFreeListArrayElement','hkFreeListArrayElement<tVALUE_TYPE=hkndMaterial>'):
        raise ValueError('Unrecognized destruction material array')
    original=rd.read(old_id)
    allocated=int(mat_info['numAllocated'])
    if allocated<2 or it['stride_bytes']<24:
        raise ValueError('Native destruction seed material library changed')
    fields=_fields(rd,old_id)
    if any(k not in fields for k in _DESTRUCTION_FIELDS):
        raise ValueError('Unrecognized native destruction field offsets')
    rows=[bytearray(_copy(rd,old_id,k)) for k in range(allocated)]
    assignments=[];distinct={}
    for v in profiles:
        if v is None:
            assignments.append(1)
            continue
        key=tuple((field,v.get(field)) for field in _DESTRUCTION_FIELDS)
        if key not in distinct:
            new=bytearray(_copy(rd,old_id,1))
            for field,val in v.items():
                _set(new,fields,field,'f',val)
            # Valid rows have no free-list link. Preserve fields not set by
            # the UI from the verified default material record.
            _set(new,fields,'flags','I',2)
            distinct[key]=len(rows)
            rows.append(new)
        assignments.append(distinct[key])
    if len(rows)>65535:
        raise ValueError('Too many destruction materials')
    if distinct:
        wr.relocate(old_id,b''.join(rows),len(rows))
        off=rd.item(lib_ref)['data_offset_absolute']+_fields(rd,lib_ref)['materials']
        # hkFreeListArray: elements reference (unchanged), firstFree=-1, numAllocated=N
        wr.modify(off+4,struct.pack('<i',-1),'fresh destruction firstFree')
        wr.modify(off+8,struct.pack('<i',len(rows)),'fresh destruction numAllocated')
    return assignments


def _bf16(v):
    # WoT hknpMaterial uses bfloat16, not IEEE float16.
    bits=struct.unpack('<I',struct.pack('<f',float(v)))[0]
    rounder=0x7fff+((bits>>16)&1)
    return (bits+rounder>>16)&0xffff

def _write_physics_profile(rd,wr,system,body,motion,material):
    motion_item=ref(system,'motionProperties')
    material_item=ref(system,'materials')
    motion_idx=int(body['motionPropertiesId'])
    material_idx=int(body['materialId'])
    if not motion_item or not material_item:raise ValueError('Selected Dynamic system lacks native material/motion tables')
    mi=rd.item(motion_item);ma=rd.item(material_item)
    if mi['type']!='hknpMotionProperties' or ma['type']!='hknpMaterial':
        raise ValueError('Unexpected native physics property type')
    if not 0<=motion_idx<mi['count'] or not 0<=material_idx<ma['count']:
        raise ValueError('Body physics property index outside native table')
    mm=_fields(rd,motion_item);mat=_fields(rd,material_item)
    if any(f not in mm for f in _MOTION_FIELDS) or any(f not in mat for f in _MATERIAL_FIELDS):
        raise ValueError('Unsupported native motion/material field map')
    for key,value in motion.items():
        off=mi['data_offset_absolute']+motion_idx*mi['stride_bytes']+mm[key]
        wr.modify(off,struct.pack('<f',value),'fresh motion '+key)
    for key,value in material.items():
        off=ma['data_offset_absolute']+material_idx*ma['stride_bytes']+mat[key]
        wr.modify(off,struct.pack('<H',_bf16(value)),'fresh material '+key)



def seed_binary():
    """Compile the frozen schema and known-default ITEM records; no game path needed."""
    doc=json.loads(SEED_PATH.read_text(encoding='utf8'))
    validate_item_schema(doc['items'],doc['schema'])
    raw, _ = write_seed(doc)
    actual=hashlib.sha256(raw).hexdigest()
    if actual!=doc['source_sha256']:
        raise ValueError('Bundled TAG0 2020.2 seed integrity mismatch')
    return raw


def _uuid_words(identity, label):
    identity = str(identity or 'ARESFresh')
    return struct.unpack('<4I',uuid.uuid5(uuid.NAMESPACE_URL,
                'ares:tag0:2020.2:'+identity+':'+label).bytes)


def _new_chars(rd, wr, exemplar, s):
    raw=s.encode('utf8')+b'\0'
    if not s or len(raw)>254 or b'\0' in raw[:-1]:
        raise ValueError('TAG0 name must be 1..253 UTF-8 bytes without NUL')
    return _new(wr,exemplar,raw,len(raw))


def _array_of(rd, ref_id, wanted):
    if not ref_id or rd.item(ref_id)['type']!=wanted:
        raise ValueError('Expected native '+wanted+' ITEM')
    return rd.read(ref_id)


def _prepare(parts, mass, edges):
    if not isinstance(parts, (list,tuple)) or not 1<=len(parts)<=_MAX_PARTS:
        raise ValueError('Fresh Havok needs 1..48 fracture nodes under one Dynamic Body')
    if not math.isfinite(float(mass)) or float(mass)<=0:
        raise ValueError('Dynamic Body needs a positive finite mass')
    ready=[];used=set()
    for i,p in enumerate(parts):
        if not isinstance(p,dict) or 'points' not in p:
            raise ValueError('Part %d must provide name and points'%i)
        name=str(p.get('name') or 'b%d_BlendBone'%i)
        if '\0' in name or not name.strip():raise ValueError('Empty or invalid Part name')
        if name in used:raise ValueError('Repeated Part name '+name)
        used.add(name)
        v,f=hull(p['points'])
        volume,centre,inertia=solid_properties(v,f)
        if not math.isfinite(volume) or volume<=1.e-10:
            raise ValueError('Part %s has zero volume'%name)
        parent=p.get('parent',0)
        if isinstance(parent,bool) or not isinstance(parent,int) or not 0<=parent<=i:
            raise ValueError('Part %s: parent must be 0 (root) or earlier 1-based Part ID'%name)
        ready.append(dict(name=name,parent=parent,bone_index=int(p.get('bone_index',i)),
                          bone_name=str(p.get('bone_name') or 'b%d_BlendBone'%int(p.get('bone_index',i))),
                          points=[tuple(float(x) for x in pt) for pt in v],
                          volume=float(volume), centre=tuple(float(x) for x in centre),
                          bounds=(tuple(min(vv[j] for vv in v) for j in range(3)),
                                  tuple(max(vv[j] for vv in v) for j in range(3)))))
    # A native fracture node may have children; only leaves participate in
    # physical collision instances and breakable adjacency connections.
    childsets={i:[] for i in range(len(ready)+1)}
    for i,p in enumerate(ready,1):childsets[p['parent']].append(i)
    leaf_ids=[i for i in range(1,len(ready)+1) if not childsets[i]]
    if not 1<=len(leaf_ids)<=_MAX_LEAVES:
        raise ValueError('Compound collision supports 1..16 leaf convex Parts, found %d'%len(leaf_ids))
    if edges is not None:
        dedup=set(); out=[]
        for edge in edges:
            if len(edge)!=2:raise ValueError('Every fracture connection has two part IDs')
            a,b=(int(k) for k in edge)
            if a not in leaf_ids or b not in leaf_ids or a==b:
                raise ValueError('Invalid fracture connection '+repr(edge))
            edge=tuple(sorted((a,b)))
            if edge in dedup:raise ValueError('Duplicate fracture connection '+repr(edge))
            dedup.add(edge);out.append(edge)
        # An initially connected tree is mandatory, otherwise "frozen" visual
        # fragments may persist without a physical motion owner.
        visited={leaf_ids[0]};pending=out[:]
        changed=True
        while changed:
            changed=False
            for a,b in pending:
                if (a in visited)!=(b in visited):visited.add(a);visited.add(b);changed=True
        if len(visited)!=len(leaf_ids) and not any(p['parent'] for p in ready):
            raise ValueError('Custom flat fracture graph disconnects some leaf Parts')
        if len(out)>40:raise ValueError('Too many graph connections (max 40)')
        edges=out
    indexes=[r['bone_index'] for r in ready]
    if sorted(indexes)!=list(range(len(ready))):
        raise ValueError('Bone Index must be unique and form 0..N-1 for 2020.2 BoneInfos')
    if len({r['bone_name'] for r in ready})!=len(ready):
        raise ValueError('Visual bone names must be unique')
    return ready,edges,childsets,leaf_ids


def _ancestor_chain(parts, node):
    while node:
        yield node
        node=parts[node-1]['parent']


def build_fresh(parts, *, name='ARES_New', mass=10., edges=None, compact=True, module=None,
                linear_velocity=(0.,0.,0.), angular_velocity=(0.,0.,0.),
                motion=None, material=None, destruction_materials=None):
    """Generate a new native TAG0; return bytes and structural report.

    User-selected Part bone_index determines native drivenBoneIndex.
    A companion visual is OPTIONAL, and is never read to generate physics.
    """
    # Internal graph identity (name) and WoT's externally requested module key
    # are NOT the same thing. Previously the TAG0 NamedVariant stayed at the
    # seed's n_wood0_1 even when we exported a module named n_stone0_1_5.
    if module is not None:
        if not isinstance(module,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_]{0,119}',module):
            raise ValueError('Invalid WoT TAG0 module name: '+repr(module))
    srcparts, edges,childsets,leaf_ids=_prepare(parts,mass,edges)
    motion,material=_valid_parameters(motion,material)
    destruction_materials=_valid_destruction_profiles(destruction_materials,len(srcparts))
    count=len(srcparts); leaf_count=len(leaf_ids)
    total_volume=sum(srcparts[i-1]['volume'] for i in leaf_ids)
    subtree_volume={}
    for node in range(count,0,-1):
        subtree_volume[node]=(sum(subtree_volume[ch] for ch in childsets[node])
                              if childsets[node] else srcparts[node-1]['volume'])
    if destruction_materials is not None:
        for idx in range(1,count+1):
            if childsets[idx] and destruction_materials[idx-1] is not None:
                raise ValueError('Intermediate fracture node %d cannot have a leaf Destruction material'%idx)
    velocity=tuple(float(x) for x in linear_velocity)
    angular=tuple(float(x) for x in angular_velocity)
    if len(velocity)!=3 or len(angular)!=3 or not all(math.isfinite(x) for x in velocity+angular):
        raise ValueError('Body velocity vectors must each contain three finite numbers')
    raw=seed_binary();rd=MeshReader(raw)
    ds_id,root_index,body_item,active_idx,system_id=_locate_destruction_root(rd,0)
    if root_index!=0 or active_idx!=0:raise ValueError('Seed destruction root topology changed')
    src_body=rd.read(body_item)[0]
    if src_body['motionType']!=2:raise ValueError('Seed dynamic Body missing')
    system=rd.read(system_id)[0]
    mot=ref(system,'motionProperties')
    if not mot or rd.item(mot)['type']!='hknpMotionProperties' or not rd.read(mot):
        raise ValueError('Native motion defaults unavailable')
    comp_src,inst_src,simd_src,prop_src,mass_src=_checked_shape_template(rd)
    source_root=rd.read(ds_id)[0]
    instance_id=ref(source_root,'hInstance')
    hierarchy=rd.read(ref(rd.read(instance_id)[0],'hierarchy'))[0]
    pieces_id=ref(hierarchy,'fracturePieces');conn_id=ref(hierarchy,'connections')
    trans_id=ref(rd.read(instance_id)[0],'hierarchyFromPieceTransforms')
    pieces=_array_of(rd,pieces_id,'hkndFracturePiece')
    if len(pieces)<2:raise ValueError('Seed has no fracture child exemplar')
    _array_of(rd,conn_id,'hkndConnection')
    if rd.item(pieces_id)['stride_bytes']!=36 or rd.item(conn_id)['stride_bytes']!=112:
        raise ValueError('Fracture ABI changed')
    mesh_infos=next((it for it in rd.items if it['type']=='hkndIntegrationUtil::MeshInfo' and it['count']==1),None)
    if not mesh_infos:raise ValueError('Seed mesh integration missing')
    mesh_id=ref(rd.read(mesh_infos['index'])[0],'meshes')
    meshobj=rd.read(mesh_id)[0]
    bone_id=ref(meshobj,'boneInfos')
    _array_of(rd,bone_id,'hkndIntegrationUtil::BoneInfo')
    child=pieces[1]
    child_static=ref(child,'shape')
    child_convex=ref(rd.read(child_static)[0],'physicsShape')
    child_shape=rd.read(child_convex)[0]
    # Compact seed has full 4-entry native destruction properties. The legacy
    # one-entry mass-cache template finder cannot be used here. Build the hull
    # arrays directly against the reflected hknpConvexShape ABI instead.
    array_ids={key:ref(child_shape['hull'],key) for key in SCHEMA}
    if any(not v or (rd.item(v)['type'],rd.item(v)['stride_bytes'])!=SCHEMA[k]
           for k,v in array_ids.items()):
        raise ValueError('Bundled convex hull array ABI mismatch')
    shape_prop_id=ref(child_shape['properties'],'properties')
    shape_entries=rd.read(shape_prop_id)
    shape_props=[ref(q,'object') for q in shape_entries]
    if [rd.item(q)['type'] for q in shape_props]!=[
        'hknpShapeMassProperties','hknpDestructionShapeName',
        'hknpDestructionShapeUuid','hknpDestructionShapeProperties']:
        raise ValueError('Native convex shape property ordering changed')
    piece_prop_id=ref(child['properties'],'entries')
    piece_entries=rd.read(piece_prop_id)
    piece_props=[ref(q,'object') for q in piece_entries]
    if [rd.item(q)['type'] for q in piece_props]!=[
        'hknpDestructionShapeName','hknpDestructionShapeUuid',
        'hknpDestructionShapeUuid','hkndDestructibleMeshBinding']:
        raise ValueError('Native fracture piece property ordering changed')
    bone_bind_id=ref(rd.read(piece_props[3])[0],'boneBindings')
    char_src=ref(rd.read(shape_props[1])[0],'string')
    if rd.item(char_src)['type']!='char':raise ValueError('Native char strings missing')
    if rd.item(inst_src)['stride_bytes']!=64 or rd.item(simd_src)['stride_bytes']!=128:
        raise ValueError('Unsupported 2020.2 Compound layout')
    wr=GrowingTagfile(raw)
    assigned_material_ids=_destruction_library(rd,wr,ds_id,destruction_materials,count)
    _write_physics_profile(rd,wr,system,src_body,motion,material)
    native_shapes=[];new_static=[];new_piece_props=[];bounds=[];solids=[];shape_uuids=[]
    shapeprops_row_size=rd.item(shape_prop_id)['stride_bytes']
    pieceprops_row_size=rd.item(piece_prop_id)['stride_bytes']
    for i, part in enumerate(srcparts):
        vertices, faces=hull(part['points'])
        packed_arrays=build_arrays(vertices,faces)
        array_refs={k:_new(wr,array_ids[k],packed_arrays[k],
                    len(packed_arrays[k])//SCHEMA[k][1]) for k in SCHEMA}
        volume,centre,inertia=solid_properties(vertices,faces)
        piece_mass=float(mass)*subtree_volume[i+1]/total_volume
        mbl=_copy(rd,shape_props[0]);_set(mbl,_fields(rd,shape_props[0]),
            'compressedMassProperties','32s',_mass_record(volume,centre,inertia,piece_mass))
        mass_new=_new(wr,shape_props[0],mbl)
        label=_new_chars(rd,wr,char_src,part['name'])
        name_rec=_copy(rd,shape_props[1]);_set(name_rec,_fields(rd,shape_props[1]),'string','I',label)
        shape_name=_new(wr,shape_props[1],name_rec)
        phys_uuid=_uuid_words(name,'physical_shape_'+str(i))
        bind_uuid=_uuid_words(name,'visual_bind_'+str(i))
        ublob=_copy(rd,shape_props[2]);struct.pack_into('<4I',ublob,_fields(rd,shape_props[2])['uuid'],*phys_uuid)
        shape_uuid=_new(wr,shape_props[2],ublob)
        destruction_prop=_new(wr,shape_props[3],_copy(rd,shape_props[3]))
        props=bytearray(b''.join(_copy(rd,shape_prop_id,k) for k in range(4)))
        for k,new_ref in enumerate((mass_new,shape_name,shape_uuid,destruction_prop)):
            struct.pack_into('<I',props,k*shapeprops_row_size+_fields(rd,shape_prop_id)['object'],new_ref)
        prop_new=_new(wr,shape_prop_id,props,4)
        # Rebuild the convex hull with *all six* new native geometry arrays,
        # and attach a separate shape property map for this fracture piece.
        geom_blob=_copy(rd,child_convex)
        cf_convex=_fields(rd,child_convex)
        if cf_convex.get('hull')!=24 or len(geom_blob)!=52:
            raise ValueError('Unknown compact hknpConvexShape field layout')
        _set(geom_blob,cf_convex,'properties','I',prop_new)
        for k,key in enumerate(SCHEMA):
            struct.pack_into('<I',geom_blob,24+4*k,array_refs[key])
        convex_new=_new(wr,child_convex,geom_blob)
        static_blob=_copy(rd,child_static)
        _set(static_blob,_fields(rd,child_static),'physicsShape','I',convex_new)
        static_new=_new(wr,child_static,static_blob)
        f_name_blob=_copy(rd,piece_props[0]);_set(f_name_blob,_fields(rd,piece_props[0]),'string','I',label)
        f_name=_new(wr,piece_props[0],f_name_blob)
        f_uuid_blob=_copy(rd,piece_props[1]);struct.pack_into('<4I',f_uuid_blob,_fields(rd,piece_props[1])['uuid'],*phys_uuid)
        f_uuid=_new(wr,piece_props[1],f_uuid_blob)
        f_uuid2_blob=_copy(rd,piece_props[2]);struct.pack_into('<4I',f_uuid2_blob,_fields(rd,piece_props[2])['uuid'],*bind_uuid)
        f_uuid2=_new(wr,piece_props[2],f_uuid2_blob)
        bone_bind=_copy(rd,bone_bind_id)
        struct.pack_into('<4I',bone_bind,_fields(rd,bone_bind_id)['drivingPieceIdentity'],*bind_uuid)
        _set(bone_bind,_fields(rd,bone_bind_id),'drivenBoneIndex','I',part['bone_index'])
        bone_ref=_new(wr,bone_bind_id,bone_bind)
        mesh_bind=_copy(rd,piece_props[3]);_set(mesh_bind,_fields(rd,piece_props[3]),'boneBindings','I',bone_ref)
        _set(mesh_bind,_fields(rd,piece_props[3]),'partId','I',count)
        mesh_ref=_new(wr,piece_props[3],mesh_bind)
        pprops=bytearray(b''.join(_copy(rd,piece_prop_id,k) for k in range(4)))
        for k,new_ref in enumerate((f_name,f_uuid,f_uuid2,mesh_ref)):
            struct.pack_into('<I',pprops,k*pieceprops_row_size+_fields(rd,piece_prop_id)['object'],new_ref)
        piece_props_new=_new(wr,piece_prop_id,pprops,4)
        new_static.append(static_new);new_piece_props.append(piece_props_new)
        native_shapes.append(convex_new);shape_uuids.append(bind_uuid)
        bounds.append((tuple(min(v[k] for v in vertices) for k in range(3)),
                       tuple(max(v[k] for v in vertices) for k in range(3))))
        solids.append((vertices,faces))
    collision_bounds=[bounds[i-1] for i in leaf_ids]
    collision_solids=[solids[i-1] for i in leaf_ids]
    tree,leaves=_simd_tree(collision_bounds)
    sim_new=_new(wr,simd_src,tree,len(tree)//128)
    inst_bytes=bytearray()
    for i,node in enumerate(leaf_ids):
        sid=native_shapes[node-1]
        inst=_copy(rd,inst_src)
        struct.pack_into('<4f',inst,0,0.,0.,0.,1.)
        struct.pack_into('<3f',inst,16,0.,0.,0.)
        struct.pack_into('<H',inst,28,leaves[i]);struct.pack_into('<B',inst,30,64)
        struct.pack_into('<3f',inst,32,1.,1.,1.)
        struct.pack_into('<HHI',inst,44,65535,65535,sid)
        inst_bytes+=inst
    inst_new=_new(wr,inst_src,inst_bytes,leaf_count)
    cmp_mass_bytes=_comp_mass(collision_solids,float(mass))
    cmass_blob=_copy(rd,mass_src)
    _set(cmass_blob,_fields(rd,mass_src),'compressedMassProperties','32s',cmp_mass_bytes)
    cmp_mass_new=_new(wr,mass_src,cmass_blob)
    cprops=bytearray(b''.join(_copy(rd,prop_src,k) for k in range(3)))
    cprops_fields=_fields(rd,prop_src)
    struct.pack_into('<I',cprops,cprops_fields['object'],cmp_mass_new)
    original_compound_props=rd.read(prop_src)
    orig_comp_uuid=ref(original_compound_props[2],'object')
    c_uuid_blob=_copy(rd,orig_comp_uuid)
    struct.pack_into('<4I',c_uuid_blob,_fields(rd,orig_comp_uuid)['uuid'],*_uuid_words(name,'compound_root'))
    comp_uuid=_new(wr,orig_comp_uuid,c_uuid_blob)
    struct.pack_into('<I',cprops,2*rd.item(prop_src)['stride_bytes']+cprops_fields['object'],comp_uuid)
    prop_new=_new(wr,prop_src,cprops,3)
    cb=_copy(rd,comp_src);cf=_fields(rd,comp_src)
    _set(cb,cf,'properties','I',prop_new)
    _set(cb,cf,'instances','I',inst_new)
    struct.pack_into('<iI',cb,32,-1,leaf_count)
    struct.pack_into('<B',cb,4,leaf_count.bit_length())
    lo=tuple(min(bb[0][j] for bb in collision_bounds) for j in range(3))
    hi=tuple(max(bb[1][j] for bb in collision_bounds) for j in range(3))
    struct.pack_into('<4f4f',cb,48,*(lo+(0.,)+hi+(0.,)))
    struct.pack_into('<f',cb,80,math.sqrt(sum((hi[j]-lo[j])**2 for j in range(3)))*.5)
    struct.pack_into('<i',cb,88,leaf_count)
    struct.pack_into('<I',cb,112,sim_new)
    comp_new=_new(wr,comp_src,cb)
    root_static=ref(pieces[0],'shape')
    root_static_blob=_copy(rd,root_static)
    _set(root_static_blob,_fields(rd,root_static),'physicsShape','I',comp_new)
    new_root_static=_new(wr,root_static,root_static_blob)
    # A fresh dynamic ExtendedBodyCinfo: motion type, shape, mass, COM/momentum
    # are rewritten. Reuse only ABI fields which have no verified editor mapping.
    bblob=_copy(rd,body_item,active_idx);bf=_fields(rd,body_item)
    body_name=_new_chars(rd,wr,ref(src_body,'name'),name+'_Body')
    for key,fmt,val in [
      ('shape','I',(comp_new,)),('name','I',(body_name,)),('motionType','B',(2,)),
      ('mass','f',(float(mass),)),('position','4f',(0.,0.,0.,1.)),
      ('orientation','4f',(0.,0.,0.,1.)),('linearVelocity','4f',velocity+(0.,)),
      ('angularVelocity','4f',angular+(0.,)),('desiredBodyIndex','I',(16777215,)),
      ('motionId','I',(2147483647,)),('attachedBody','i',(-1,)),
      ('materialId','H',(0,)),('motionPropertiesId','H',(0,))]:
        _set(bblob,bf,key,fmt,*val)
    wr.relocate(body_item,bytes(bblob),1)
    # The two additional native resources are static LOD/reference systems.
    # Rebind to the same compound to avoid stale seed collision geometry.
    for it in rd.items:
        if it['type']=='hknpPhysicsSystemData::ExtendedBodyCinfo' and it['index']!=body_item:
            for element,body in enumerate(rd.read(it['index'])):
                if ref(body,'shape'):
                    patch=it['data_offset_absolute']+element*it['stride_bytes']+_fields(rd,it['index'])['shape']
                    wr.modify(patch,struct.pack('<I',comp_new),'static resource shape -> new Compound')
    # Author flat root + child fracture pieces; each child has separate UUID,
    # geometry and BoneBinding. No implicit root+7 piece assumption.
    root_piece=_copy(rd,pieces_id,0);fp=_fields(rd,pieces_id)
    _set(root_piece,fp,'shape','I',new_root_static)
    root_entry_id=ref(pieces[0]['properties'],'entries')
    root_props=rd.read(root_entry_id)
    root_name_src=ref(root_props[0],'object');root_uuid_src=ref(root_props[1],'object')
    root_label=_new_chars(rd,wr,ref(rd.read(root_name_src)[0],'string'),name+'_Root')
    nm_blob=_copy(rd,root_name_src)
    _set(nm_blob,_fields(rd,root_name_src),'string','I',root_label)
    nm_ref=_new(wr,root_name_src,nm_blob)
    ru_blob=_copy(rd,root_uuid_src)
    struct.pack_into('<4I',ru_blob,_fields(rd,root_uuid_src)['uuid'],*_uuid_words(name,'fracture_root'))
    ru_ref=_new(wr,root_uuid_src,ru_blob)
    rp=bytearray(b''.join(_copy(rd,root_entry_id,k) for k in range(2)))
    for k,r in enumerate((nm_ref,ru_ref)):
        struct.pack_into('<I',rp,k*rd.item(root_entry_id)['stride_bytes']+_fields(rd,root_entry_id)['object'],r)
    root_props_new=_new(wr,root_entry_id,rp,2)
    _set(root_piece,fp,'properties','I',root_props_new)
    _set(root_piece,fp,'firstConnectionId','I',NO_CONNECTION)
    _set(root_piece,fp,'firstChildId','H',childsets[0][0])
    if edges is None:
        native_leaf_edges=auto_edges(collision_bounds,max_edges=40)
        edges=[(leaf_ids[a-1],leaf_ids[b-1]) for a,b in native_leaf_edges]
    deg={i:[] for i in range(1,count+1)}
    conn_raw=bytearray();conn_size=rd.item(conn_id)['stride_bytes']
    for a,b in edges:
        joint=_copy(rd,conn_id,0)
        pv=pack_vector(_pivot(bounds[a-1],bounds[b-1]))
        joint[:8]=pv;joint[8:16]=pv
        struct.pack_into('<HH',joint,76,a,b)
        struct.pack_into('<II',joint,88,NO_CONNECTION,NO_CONNECTION)
        ci=len(conn_raw)//conn_size;conn_raw+=joint
        deg[a].append((ci,0));deg[b].append((ci,1))
    for node,incident in deg.items():
        for j,(index,side) in enumerate(incident):
            nxt=incident[j+1][0] if j+1<len(incident) else NO_CONNECTION
            struct.pack_into('<I',conn_raw,index*conn_size+88+4*side,nxt)
    rows=[root_piece]
    for i,(shape,prop) in enumerate(zip(new_static,new_piece_props)):
        fpb=_copy(rd,pieces_id,1)
        _set(fpb,fp,'shape','I',shape)
        _set(fpb,fp,'materialId','I',0xffffffff if childsets[i+1] else assigned_material_ids[i])
        _set(fpb,fp,'properties','I',prop)
        _set(fpb,fp,'firstConnectionId','I',deg[i+1][0][0] if deg[i+1] else NO_CONNECTION)
        parent=srcparts[i]['parent']
        siblings=childsets[parent]
        pos=siblings.index(i+1)
        _set(fpb,fp,'parentId','H',parent)
        _set(fpb,fp,'firstChildId','H',childsets[i+1][0] if childsets[i+1] else 65535)
        _set(fpb,fp,'nextSiblingId','H',siblings[pos+1] if pos+1<len(siblings) else 65535)
        _set(fpb,fp,'lodMask','B',0 if childsets[i+1] else 4)
        _set(fpb,fp,'simulationProxyPieceId','H',65535)
        _set(fpb,fp,'nextDrivenPieceId','H',65535)
        _set(fpb,fp,'userData','I',0x04002001+srcparts[i]['bone_index'])
        rows.append(fpb)
    wr.relocate(pieces_id,b''.join(rows),count+1)
    if edges:
        wr.relocate(conn_id,bytes(conn_raw),len(edges))
    else:
        # The existing compact seed has a nonempty connection record. TAG0
        # empty arrays need count=0; writer relocates a zero byte payload.
        wr.relocate(conn_id,b'',0)
    old_transform=_copy(rd,trans_id,0)
    wr.relocate(trans_id,bytes(old_transform)*(count+1),count+1)
    bone_rows=[];bone_fields=_fields(rd,bone_id)
    # BoneInfo slot is the render palette index, NOT the index of a Body or
    # the serialized Part order. This supports user-swapped bone assignments.
    bone_to_piece={p['bone_index']:i+1 for i,p in enumerate(srcparts)}
    for slot in range(count):
        bi=_copy(rd,bone_id,0)
        _set(bi,bone_fields,'assetBodyId','I',0)
        _set(bi,bone_fields,'pieceId','H',bone_to_piece[slot])
        bone_rows.append(bi)
    wr.relocate(bone_id,b''.join(bone_rows),count)
    wr.modify(rd.item(mesh_id)['data_offset_absolute']+_fields(rd,mesh_id)['numBones'],
              struct.pack('<I',count),'fresh bone count')
    # hknd root BodyCinfo identity + selected native Body index 0.
    root_binfo=ds_id
    rbi=_copy(rd,root_binfo,0)
    struct.pack_into('<4I',rbi,_fields(rd,root_binfo)['uuid'],*_uuid_words(name,'body'))
    _set(rbi,_fields(rd,root_binfo),'rigidBodyIndex','I',0)
    wr.relocate(root_binfo,bytes(rbi),1)
    if module is not None:
        # Replace the single hkRootLevelContainer::NamedVariant name pointer,
        # not only a Python label or body name. Compaction will retain this
        # newly owned char ITEM, leaving no seed module alias reachable.
        variant_id=ref(rd.read(1)[0],'namedVariants')
        if rd.item(variant_id)['type']!='hkRootLevelContainer::NamedVariant' or len(rd.read(variant_id))!=1:
            raise ValueError('Expected one native NamedVariant for single-module export')
        exemplar=ref(rd.read(variant_id)[0],'name')
        fresh_label=_new_chars(rd,wr,exemplar,module)
        wr.modify(rd.item(variant_id)['data_offset_absolute']+_fields(rd,variant_id)['name'],
                  struct.pack('<I',fresh_label),'fresh root NamedVariant module')
    intermediate=wr.produce()
    if compact: output,report=repack(intermediate,expected_parts=count)
    else:output,report=intermediate,{'repacked_bytes':len(intermediate)}
    # Strict verification from the serialized *output*, not from input buffers.
    verify=MeshReader(output)
    if module is not None:
        var_id=ref(verify.read(1)[0],'namedVariants')
        names=verify.read(var_id)
        if len(names)!=1:
            raise ValueError('Exported native TAG0 module table has wrong size')
        chars=verify.read(ref(names[0],'name'))
        actual=bytes(chars).split(b'\0',1)[0].decode('ascii')
        if actual!=module:
            raise ValueError('Exported native TAG0 module mismatch %r != %r'%(actual,module))
    ds,_,bd,ix,sys=_locate_destruction_root(verify,0)
    if ix!=0 or len(verify.read(bd))!=1:
        raise ValueError('Fresh physics System Body ownership incorrect')
    body=verify.read(bd)[0];compound_id=ref(body,'shape')
    if verify.item(compound_id)['type']!='hknpCompoundShape':
        raise ValueError('Fresh physics body shape not compound')
    cv_count=sum(it['count'] for it in verify.items if it['type']=='hknpConvexShape')
    cmp_count=sum(it['count'] for it in verify.items if it['type']=='hknpCompoundShape')
    if cv_count!=count or cmp_count!=1:
        raise ValueError('Stale or duplicated native convex/compound shapes remain')
    if any(it['type']=='hknpCompressedMeshShape' for it in verify.items):
        raise ValueError('Original compressed collision mesh survived fresh compaction')
    compound=verify.read(compound_id)[0]
    instance_ref=ref(compound['instances'],'elements')
    if len(verify.read(instance_ref))!=leaf_count:
        raise ValueError('Compound instance count mismatch')
    hier=ref(verify.read(ds)[0],'hInstance')
    h=ref(verify.read(hier)[0],'hierarchy')
    pi=ref(verify.read(h)[0],'fracturePieces')
    ci=ref(verify.read(h)[0],'connections')
    p_rows=verify.read(pi)
    if len(p_rows)!=count+1 or len(verify.read(ci))!=len(edges):
        raise ValueError('Fracture structure is inconsistent')
    # Validate every native parent/firstChild/nextSibling chain after ITEM
    # compaction (including all intermediate nodes and the root).
    for node in range(count+1):
        actual_parent=int(p_rows[node]['parentId']['value'])
        expected_parent=65535 if node==0 else srcparts[node-1]['parent']
        if actual_parent!=expected_parent:
            raise ValueError('Native fracture parent differs for node %d'%node)
        chain=[];cursor=int(p_rows[node]['firstChildId']['value'])
        while cursor!=65535:
            if cursor<1 or cursor>count or cursor in chain:
                raise ValueError('Invalid or cyclic fracture sibling chain at node %d'%node)
            chain.append(cursor)
            cursor=int(p_rows[cursor]['nextSiblingId']['value'])
        if chain!=childsets[node]:
            raise ValueError('Fracture children differ for node %d: %r != %r'%(node,chain,childsets[node]))
    if any(p_rows[i]['lodMask']!=(0 if childsets[i] else 4) for i in range(1,count+1)):
        raise ValueError('Fracture leaf/group LOD mask mismatch')
    bone_idx=next(it['index'] for it in verify.items if it['type']=='hkndIntegrationUtil::BoneInfo' and it['count']==count)
    bone_items=verify.read(bone_idx)
    if [int(r['pieceId']) for r in bone_items]!=[bone_to_piece[i] for i in range(count)]:
        raise ValueError('Visual bone indices are not one-to-one')
    from .havok_destruction_graph_export import _edges_from_native
    if sorted(_edges_from_native(verify,pi,p_rows,ci))!=sorted(edges):
        raise ValueError('Native graph adjacency test failed')
    for i,p in enumerate(p_rows[1:]):
        if int(p['userData'])!=0x04002001+srcparts[i]['bone_index']:
            raise ValueError('TAG0 fracture userData disagrees with drivenBoneIndex at Part %d'%(i+1))
        sid=ref(p,'shape');physical=ref(verify.read(sid)[0],'physicsShape')
        if verify.item(physical)['type']!='hknpConvexShape':
            raise ValueError('One fracture piece has no physical convex')
        prop_ref=ref(p['properties'],'entries')
        bindings=[ref(v,'object') for v in verify.read(prop_ref) if verify.item(ref(v,'object'))['type']=='hkndDestructibleMeshBinding']
        if len(bindings)!=1:raise ValueError('Piece binding absent or duplicated')
        bone_binding=ref(verify.read(bindings[0])[0],'boneBindings')
        bind=verify.read(bone_binding)[0]
        if bind['drivenBoneIndex']!=srcparts[i]['bone_index'] or tuple(bind['drivingPieceIdentity']['data'])!=shape_uuids[i]:
            raise ValueError('Physical piece and visual bone mismatch: '+srcparts[i]['name'])
    # Verify every Part uses its requested material index and its values.
    check_destr=next(it['index'] for it in verify.items if it['type']=='hkndDestructionSystemData')
    check_lib=verify.read(ref(verify.read(check_destr)[0],'mtlLibrary'))[0]
    check_materials=verify.read(ref(check_lib['materials'],'elements'))
    for i,(p,expected_id,values) in enumerate(zip(p_rows[1:],assigned_material_ids,destruction_materials)):
        material_id=int(p['materialId']['value'])
        if i+1 not in leaf_ids:
            if material_id!=0xffffffff:raise ValueError('Intermediate fracture material must be invalid')
            continue
        if material_id!=expected_id or not 0<=material_id<len(check_materials):
            raise ValueError('Destruction material index mismatch on Part %d'%(i+1))
        if values is not None:
            for key,expected in values.items():
                seen=float(check_materials[material_id][key])
                if abs(seen-expected)>max(1.e-4,abs(expected)*1.e-5):
                    raise ValueError('Destruction material field mismatch on Part %d: %s'%(i+1,key))
    # Check serialized physical parameters, including bfloat16 quantization.
    check_sy=verify.read(sys)[0]
    check_mi=verify.read(ref(check_sy,'motionProperties'))[int(body['motionPropertiesId'])]
    check_ma=verify.read(ref(check_sy,'materials'))[int(body['materialId'])]
    for key,value in motion.items():
        if abs(float(check_mi[key])-value)>max(1.e-4,abs(value)*1.e-5):
            raise ValueError('Native motion property mismatch: '+key)
    for key,value in material.items():
        seen=float(check_ma[key]['float32_truncated'])
        if abs(seen-value)>max(0.008,abs(value)*0.008):
            raise ValueError('Native bfloat16 material quantization mismatch: '+key)
    report.update({'native_motion':motion,'native_material':material,
                   'native_destruction_materials':destruction_materials,
                   'native_destruction_ids':assigned_material_ids,
                   'native_parameters_verified':True})
    report['module']=module if module is not None else 'n_wood0_1'
    report.update({'format':'TAG0/2020.2','fresh_parts':count,'mass':float(mass),
        'part_names':[p['name'] for p in srcparts],
        'bone_mapping':[{'part':p['name'],'index':p['bone_index'],'bone_name':p['bone_name']} for p in srcparts],
        'graph_edges':edges,
        'fracture_nodes':[{'id':i,'name':p['name'],'parent':p['parent'],'children':childsets[i],'leaf':i in leaf_ids} for i,p in enumerate(srcparts,1)],
        'fracture_leaf_ids':leaf_ids,'fracture_group_count':count-leaf_count,'fracture_max_depth':max((len(tuple(_ancestor_chain(srcparts,i))) for i in range(1,count+1)),default=0),
        'generated_bytes':len(output),'sha256':hashlib.sha256(output).hexdigest(),
        'binding_validation':'one-to-one UUID, BoneBinding, pieceId and drivenBoneIndex',
        'game_test':'UNTESTED; reference seed is game-tested, generated topology is not',
        'limits':['2020.2 type dictionary and native-default recipes are embedded',
                  'One dynamic compound body, up to 16 collision leaves and 48 total fracture nodes',
                  'Visual is optional; user-chosen Part/Surface drivenBoneIndex is the authoritative mapping',
                  'No new skinned visual or primitives_processed generated by this module']})
    return output,report
