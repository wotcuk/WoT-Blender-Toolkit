"""Pro authoring: native visual binding for an indivisible rigid Body.
The native MeshInfo addresses an hknd owner and its hierarchy piece, not a
hknp Body index. A one-piece, no-connections graph follows the existing Easy
and known working kovan pattern. Never relabel the user's motion mode.
"""
import copy,struct,uuid


def rigid_binding_slots(own, regions, region_meta, bone_policy=None):
    """Dense visual palette for ONE indivisible rigid Piece.
    Explicit duplicate slots refer to the same visual bone; missing slots are
    assigned only at export time. Multiple slots are not fracture children.
    """
    from ..havok_fresh_export import _assign_bone_slots, _index_from_record, _record
    entries=[]; seen=set()
    for ob in own:
        # A converted fracture leaf may own its mapping on a PIECE parent.
        owner=ob; parent=getattr(ob,'parent',None)
        while parent is not None and parent.get('hk_editor_kind')!='BODY':
            if parent.get('hk_editor_kind')=='PIECE':owner=parent;break
            parent=getattr(parent,'parent',None)
        if owner.as_pointer() in seen:continue
        seen.add(owner.as_pointer())
        idx=owner.get('hk_fresh_bone_index')
        if idx is None:idx=ob.get('hk_fresh_bone_index')
        if idx is None:idx=_index_from_record(owner)
        entries.append(dict(name=owner.name,bone_index=idx,bone_name=str(owner.get('hk_fresh_bone_name') or ob.get('hk_fresh_bone_name') or '')))
    # Authored intermediate Fracture Groups may own a visual slot of their own.
    # Preserve those slots when switching to a rigid Body; never add their preview hull.
    for ob in own:
        parent=getattr(ob,'parent',None)
        while parent is not None and parent.get('hk_editor_kind')!='BODY':
            if parent.get('hk_editor_kind')=='PIECE' and parent.as_pointer() not in seen and _record(parent).get('parent')!=65535:
                idx=parent.get('hk_fresh_bone_index')
                if idx is None:idx=_index_from_record(parent)
                label=str(parent.get('hk_fresh_bone_name') or '')
                if parent.get('hk_author_fracture_group') or (idx is not None and int(idx)>=0) or label:
                    seen.add(parent.as_pointer())
                    entries.append(dict(name=parent.name,bone_index=idx,bone_name=label))
            parent=getattr(parent,'parent',None)
    for key in regions:
        ob,rid=region_meta[key]
        entries.append(dict(name='%s:%d'%(ob.name,rid),bone_index=ob.get('hk_fresh_surface_bone_%d'%rid),bone_name=str(ob.get('hk_fresh_surface_bonename_%d'%rid) or '')))
    if not entries:raise ValueError('No live Part/region bone target')
    entries=[p for p in entries if p['bone_index']!=-2]
    if not entries:return None  # geometry stays in the rigid Body; no MeshInfo target
    if bone_policy is not None:bone_policy(entries)
    # Retain the old one-bone output byte-for-byte (also shared slot zero).
    labels={p['bone_name'] for p in entries if p['bone_name']}
    if len(entries)>1 and all(p['bone_index']==0 for p in entries) and len(labels)<=1:
        entries=[dict(entries[0],bone_name=next(iter(labels),''))]
    if len(entries)==1:
        _assign_bone_slots(entries);return entries[0]
    explicit={};automatic=[]
    for p in entries:
        idx=p['bone_index']
        if idx is None or int(idx)<0:automatic.append(p);continue
        if int(idx)!=idx:raise ValueError('Bone Index must be an integer')
        idx=int(idx)
        if idx not in explicit:explicit[idx]=p
        elif not explicit[idx]['bone_name'] and p['bone_name']:explicit[idx]['bone_name']=p['bone_name']
    n=len(explicit)+len(automatic)
    if set(explicit)-set(range(n)):
        raise ValueError('Rigid visual Bone Index must be dense 0..%d; missing visual slots cannot be inferred'%(n-1))
    for idx,p in zip(sorted(set(range(n))-set(explicit)),automatic):explicit[idx]=p
    result=[]
    for idx,p in sorted(explicit.items()):
        result.append(dict(p,bone_index=idx,bone_name=p['bone_name'] or 'b%d_BlendBone'%idx))
    first=dict(result[0])
    if len(result)>1:first['bone_indices']=[p['bone_index'] for p in result]
    return first


def common_profile(base, defaults, assignments, kind, owner):
    """One native Body (or one rigid Piece) can store only one profile.

    Caller must resolve Body priority before calling. This helper only resolves
    explicit leaf selections for a single native Contact slot, e.g. a rigid
    Body without a profile or a Fracture Body with a common Contact profile.
    Distinct effective selections cannot be represented by that one slot.
    This is an export-time resolution only: no Blender IDs are changed.
    """
    from .blender_fresh import profile
    base=dict(base or {})
    chosen=None;first_name=None;normalized=None
    for name,values in assignments:
        if values is None:continue
        candidate=dict(base);candidate.update(values)
        effective=profile(defaults,candidate)
        if chosen is None:
            chosen=candidate;first_name=name;normalized=effective
        elif effective!=normalized:
            raise ValueError('%s: conflicting %s profiles on %s and %s. '
                             'One native Body/Piece needs a shared profile; '
                             'select the same profile or use separate Bodies.'%(owner,kind,first_name,name))
    return base if chosen is None else chosen


def bound_rigid_module(asset, bone, destruction_material=None):
    from .blender_fresh import DEFAULTS,profile
    if len(asset['bodies'])!=1:raise ValueError('Expected one rigid Body per binding owner')
    if bone['bone_index']!=0:raise ValueError('Single-piece rigid Body requires local bone slot 0')
    actual=copy.deepcopy(asset);bid,b=next(iter(actual['bodies'].items()));name=actual['name'];sid=b['shape'];mt=b['motionType']
    if mt not in (0,1,2):raise ValueError('Invalid rigid motion type')
    oid='owner:'+name+':'+bid;mid='binding:'+bid
    p=dict(id='piece',parent=None,shape=sid,static_shape=dict(shape_type=0,flags=6,shape_tag=65535,user_data=0),userData=0,material=mid,lodMask=0,rotation=[0,0,0,1],translation=[0,0,0],translationW=.5,bone_index=0,bone_count=1,bone_label=bone['bone_name'])
    actual['destruction']=dict(world=copy.deepcopy(DEFAULTS['world']),materials={mid:profile(DEFAULTS['fracture'],destruction_material)},owners={oid:dict(body=bid,uuid=list(struct.unpack('<4I',uuid.uuid5(uuid.NAMESPACE_URL,'pro-rigid:'+name+':'+b['name']).bytes)),name=b['name'],userData=0,flags=0,controller=0,parts=[p],connections=[])},meshes=[[(oid,'piece')]])
    if len(bone.get('bone_indices',[]))>1:
        slots=bone['bone_indices'];p.update(bone_indices=slots,bone_count=len(slots))
        actual['destruction']['meshes']=[[(oid,'piece') for _ in slots]]
        actual['destruction']['rigid_multi_bone']=True
    # Follow the working WoT convention: static collision/physics proxy and
    # real motion in the bound scene. Same geometry and Body pivot in all roles.
    collision=copy.deepcopy(asset);cb=collision['bodies'][bid]
    if mt:
        old=cb.copy();cb.clear();cb.update(copy.deepcopy(DEFAULTS['static_body']))
        cb.update(name=old['name'],shape=sid,material=old['material'],body_flags=old['body_flags'],motionType=0,mass=-1,motion=None,position=old.get('position',[0,0,0]))
        # Static material baseline with author's actual contact coefficients.
        collision['materials'][cb['material']]=copy.deepcopy(asset['materials'][old['material']]);collision['motions']={}
    return dict(name=name,collision=collision,physics=copy.deepcopy(collision),destruction=actual)


def validate_generated_bindings(model, modules):
    """Check final serialized owner/piece indices, and binding on the target
    itself; old imported graphs are not subjected to fresh authoring policy."""
    from .native_motion_model import row_values
    from .native_modules import inventory
    def row(i,e=0):return row_values(model,i,e)
    def rows(i):return [row(i,e) for e in range(model['records'][i]['count'])] if i else []
    def typename(i):return model['types'][model['records'][i]['type']]['name']
    def props(p):return {r['$.key']:r['$.object'] for r in rows(p['$.properties.entries'])}
    def words(r,prefix):return tuple(r[prefix+'[%d]'%i] for i in range(4))
    out={};inv={m['name']:m for m in inventory(model)}
    from .havok_io.havok_fracture_compiler import topology
    for mod in modules:
        d=mod.get('destruction',{}).get('destruction',{});owners=d.get('owners',{});meshes=d.get('meshes',[])
        if not meshes or not any('bone_index' in p for o in owners.values() for p in o.get('parts',[])):continue
        rr={r['type']:r for r in inv[mod['name']]['resources']};ds=row(rr['hkndDestructionSystemData']['item']);native=rows(ds['$.bodyCinfos']);mi=row(rr['hkndIntegrationUtil::MeshInfo']['item']);native_meshes=rows(mi['$.meshes'])
        if len(native)!=len(owners) or len(native_meshes)!=len(meshes):raise ValueError('Native owner/mesh count mismatch')
        names=list(owners);count=0;asset=mod['destruction'];bodyids=list(asset['bodies'])
        for mesh,nm in zip(meshes,native_meshes):
            bones=rows(nm['$.boneInfos'])
            if nm['$.numBones']!=len(mesh) or len(bones)!=len(mesh):raise ValueError('Native BoneInfo count mismatch')
            for index,((oid,pid),nb) in enumerate(zip(mesh,bones)):
                oi=names.index(oid);o=owners[oid];p=next(x for x in o['parts'] if x['id']==pid)
                if 'bone_index' not in p:continue
                # Topology reorders pieces in depth-first order. Never use
                # source list position, visual slot or ITEM index as pieceId.
                pi=topology(o['parts'],o.get('connections',[]))['index'][pid]
                if nb['$.assetBodyId']!=oi or nb['$.pieceId']!=pi or index not in p.get('bone_indices',[p['bone_index']]):raise ValueError('Native bone target mismatch')
                owner=native[oi]
                if owner['$.rigidBodyIndex']!=bodyids.index(o['body']):raise ValueError('Native rigid Body index mismatch')
                hierarchy=row(row(owner['$.hInstance'])['$.hierarchy']);pieces=rows(hierarchy['$.fracturePieces']);piece=pieces[pi]
                pr=props(piece);binding=row(pr[5]);bs=rows(binding['$.boneBindings']);u=row(pr[6]);physical=row(pr[3])
                slots=p.get('bone_indices',[p['bone_index']])
                if binding['$.partId']!=p['bone_count'] or [x['$.drivenBoneIndex'] for x in bs]!=slots or any(words(x,'$.drivingPieceIdentity.data')!=words(u,'$.uuid.data') for x in bs) or piece['$.userData']!=0x04002001+p['bone_index']:raise ValueError('Native Piece BoneBinding mismatch')
                static=row(piece['$.shape']);shape=row(static['$.physicsShape']);ids=[row(r['$.object']) for r in rows(shape['$.properties.properties']) if typename(r['$.object'])=='hknpDestructionShapeUuid']
                if not any(words(i,'$.uuid.data')==words(physical,'$.uuid.data') for i in ids):raise ValueError('Missing native Shape identity')
                count+=1
        out[mod['name']]=count
    return out
