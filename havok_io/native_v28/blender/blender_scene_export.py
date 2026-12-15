"""V36 source-free scene dispatch, static triangle regions and multi-body modules.
The legacy editor's semantic readers are reused; no legacy binary writer is used.
"""
import copy,json,math,re
from collections import defaultdict
from . import blender_fresh as fresh
from .blender_authoring import descendants
from .blender_mesh_input import extract_objects
from .havok_io.havok_blender_bridge import havok_xyz
from .native_modules import compile_modules
from .blender_data import write_atomic
from .native_piece_export import rigid_binding_slots,bound_rigid_module,common_profile
from .native_module_group import name_of,local_palette,merge_bodies


def ancestor(ob,kind):
    while ob is not None:
        if ob.get('hk_editor_kind')==kind:return ob
        ob=getattr(ob,'parent',None)
    return None


def root_point_reader(frame,deps):
    """Use a single asset-root frame and evaluated geometry for Pro Part input.
    Transform is inverse(root world) @ mesh world, then V77 Havok axes.
    Keep the cache local to this read; never move Blender objects or use cursor.
    """
    cache={}
    def read(ob):
        key=ob.as_pointer()
        if key not in cache:
            if ob.mode!='OBJECT':raise ValueError('Exit Edit Mode before reading Part '+ob.name)
            cache[key]=extract_objects([ob],frame,deps,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0)['vertices']
        return cache[key]
    return read


def surface_shapes(root,objects,bodies,deps,selected,motion_type,*,frame=None):
    """Read evaluated triangles, independent FACE region/tag/interior attributes.
    A draft region's live owner UUID is authoritative, not the mesh parent.
    """
    ids={};result=defaultdict(dict);metadata={};regions=json.loads(root.get('hk_author_regions','{}'))
    for b in bodies:
        if b is None:continue
        uid=b.get('hk_author_uuid')
        if uid:
            if uid in ids:raise ValueError('Duplicate Body author UUID')
            ids[uid]=b
    if frame is None:frame=root.evaluated_get(deps).matrix_world
    def attr(me,name,optional=False):
        a=me.attributes.get(name)
        if a is None and optional:return None
        if a is None or a.domain!='FACE' or a.data_type!='INT' or len(a.data)!=len(me.polygons):raise ValueError('Missing or invalid Surface FACE attribute '+name)
        return [int(x.value) for x in a.data]
    for n,ob in enumerate(objects):
        if ob.mode!='OBJECT':raise ValueError('Exit Edit Mode before Surface export')
        ev=ob.evaluated_get(deps);me=ev.to_mesh(preserve_all_data_layers=True,depsgraph=deps)
        if me is None:raise ValueError('Cannot evaluate Surface '+ob.name)
        try:
            fixed=ob.get('hk_v93_region_id')
            if fixed is not None:
                rr=[int(fixed)]*len(me.polygons)
                from ..havok_region_values import decode
                codes=attr(me,'hk_v93_face_group',True) or [0]*len(rr)
                vals=[decode(c) for c in codes];tags=[v[0] for v in vals];inter=[v[1] for v in vals]
            else:rr=attr(me,'hk_shape_region');tags=attr(me,'hk_surface_tag');inter=attr(me,'hk_triangle_interior',True)
            if not rr:raise ValueError('Empty Surface '+ob.name)
            transform=frame.inverted() @ ev.matrix_world;det=transform.to_3x3().determinant()
            if not math.isfinite(det) or det==0:raise ValueError('Singular Surface transform')
            local={};lookup={}
            for rid in sorted(set(rr)):
                if rid<=0:raise ValueError('Unresolved Surface region')
                entry=regions.get(str(rid),{});uid=entry.get('owner')
                if fixed is not None:
                    b=ancestor(ob,'BODY')
                    if b is None:raise ValueError('Unassigned Region: '+ob.name)
                    if uid and ids.get(uid)!=b:raise ValueError('Region ownership mismatch: '+ob.name)
                elif uid:
                    if uid not in ids:raise ValueError('Unknown Surface Body owner '+str(uid))
                    b=ids[uid]
                else:
                    b=ancestor(ob,'BODY')
                    if b is None:
                        if len(bodies)!=1:raise ValueError('Unassigned Surface region '+str(rid))
                        b=bodies[0]
                if b is None or b not in bodies:raise ValueError('Surface needs an explicit Static Body')
                if getattr(me,'materials',()):raise ValueError('Surface Blender material slots require native profile mapping')
                key='region:%d:%d'%(n,rid);g=dict(kind='CompressedMesh',vertices=[],faces=[],tags=[],interior=[],max_vertex_error=.001,convex_radius=0,user_data=0)
                from ..havok_collision_overrides import region_value
                g.update(region_value(ob,rid))
                result[b.as_pointer()][key]=g;metadata[key]=(ob,rid);local[rid]=g;lookup[rid]={}
            me.calc_loop_triangles()
            for tri in me.loop_triangles:
                i=tri.polygon_index;rid=rr[i];g=local[rid];index=lookup[rid];flag=inter[i] if inter is not None else 0
                if not 0<=tags[i]<=65535 or flag not in (0,1):raise ValueError('Invalid Surface tag or interior bit')
                f=[]
                for j in tri.vertices:
                    if j not in index:index[j]=len(g['vertices']);g['vertices'].append(list(havok_xyz(transform @ me.vertices[j].co)))
                    f.append(index[j])
                if det>0:f[1],f[2]=f[2],f[1]
                g['faces'].append(f);g['tags'].append(tags[i]);g['interior'].append([flag])
            if any(not g['faces'] for g in local.values()):raise ValueError('Empty triangulated region')
        finally:ev.to_mesh_clear()
    return result,metadata


def closed_convex(g):
    """Do not silently fill open or concave Surface geometry with a hull."""
    import numpy as np
    from scipy.spatial import ConvexHull,QhullError
    v,inv=np.unique(np.asarray(g['vertices'],float),axis=0,return_inverse=True);f=inv[np.asarray(g['faces'],int)]
    if len(v)<4 or not np.isfinite(v).all():raise ValueError('Dynamic Surface region must be a closed solid convex mesh')
    try:h=ConvexHull(v)
    except QhullError as e:raise ValueError('Dynamic Surface region must be a closed solid convex mesh') from e
    edges=defaultdict(list);tol=max(1e-8,float(np.ptp(v,axis=0).max())*1e-6);vv=v-v.mean(axis=0)
    volume=0.
    for a,b,c in f:
        if len({a,b,c})!=3 or np.linalg.norm(np.cross(v[b]-v[a],v[c]-v[a]))<=tol*tol:raise ValueError('Degenerate dynamic Surface triangle')
        for i,j in ((a,b),(b,c),(c,a)):edges[tuple(sorted((i,j)))].append((i,j))
        if not np.any(np.max(np.abs(v[[a,b,c]]@h.equations[:,:3].T+h.equations[:,3]),axis=0)<=tol):raise ValueError('Concave dynamic Surface region cannot become Convex')
        volume+=float(np.dot(vv[a],np.cross(vv[b],vv[c])))/6
    if any(len(e)!=2 or e[0]!=e[1][::-1] for e in edges.values()) or not np.isclose(abs(volume),h.volume,rtol=1e-5,atol=tol**3):raise ValueError('Dynamic Surface region must be a closed solid convex mesh')
    return v.tolist()


def static_asset(module,name,shapes,material=None):
    """Static geometry can mix real triangle meshes and solid convex leaves."""
    d=fresh.DEFAULTS
    if not shapes:raise ValueError('Static Body has no geometry: '+name)
    shapes=copy.deepcopy(shapes);sid=next(iter(shapes))
    if len(shapes)>1:
        sid='root'
        while sid in shapes:sid='_'+sid
        shapes[sid]=dict(kind='Compound',instances=[dict(shape=k) for k in shapes],mass_policy='sum_nonoverlapping')
    return dict(name=module,shapes=shapes,bodies={'static':dict(d['static_body'],name=name,shape=sid,motionType=0,material='contact',motion=None,mass=-1,body_flags=d['body_flags'])},materials={'contact':fresh.profile(d['static_contact'],material)},motions={},solver=d['solver'],allow_schema_extension=True,allow_experimental_convex_angles=True,use_polygon_hull=True)


def rigid_asset(module,name,shapes,*,motion_type, mass=10.,material=None,motion=None,
                position=(0,0,0),linear=(0,0,0),angular=(0,0,0)):
    """Source-free ordinary Body; no fracture/bone graph or imported ITEMs.

    Shapes are expressed in the Body's local axes. Moving bodies require
    solid shapes; their independent compound children are never hull-merged.
    Keyframed uses the documented positive-mass + motion profile convention.
    """
    d=fresh.DEFAULTS
    if motion_type not in (0,1,2):raise ValueError('Invalid Body motion type')
    if not shapes:raise ValueError('Body has no geometry: '+name)
    if motion_type==0:
        if motion or any(linear) or any(angular):raise ValueError('Static Body cannot use Motion or velocity')
    elif not math.isfinite(float(mass)) or float(mass)<=0:raise ValueError('Moving Body mass must be positive and finite')
    if motion_type:
        from .general_mass import mesh_mass
        for g in shapes.values():
            if g['kind']=='CompressedMesh':
                g.setdefault('density',1.);g.setdefault('mesh_mass_policy','solid_or_hull')
                mesh_mass(g['vertices'],g['faces'],g['density'],policy=g['mesh_mass_policy'])
    a=static_asset(module,name,shapes,material if motion_type==0 else None)
    b=a['bodies'].pop('static');a['bodies']['body']=b
    if any(g.get('convex_radius',0)>0 for g in shapes.values()):a['allow_experimental_rounded_mass']=True
    b['position']=list(position)
    if motion_type:
        b.update(d['dynamic_body']);b.update(motionType=motion_type,mass=float(mass),motion='motion',positionW=1,linearVelocity=list(linear),angularVelocity=list(angular))
        a['materials']['contact']=fresh.profile(d['dynamic_contact'],material)
        a['motions']['motion']=fresh.profile(d['motion'],motion)
    return a


def append_rigid(target,source,prefix):
    """Merge disjoint semantic Body graphs, keeping individual profiles."""
    if target['solver']!=source['solver']:raise ValueError('Incompatible solver settings')
    src=copy.deepcopy(source)
    if src.get('allow_experimental_rounded_mass'):target['allow_experimental_rounded_mass']=True
    for field in ('shapes','materials','motions','bodies'):
        if any(prefix+k in target[field] for k in src[field]):raise ValueError('Duplicate semantic IDs')
    if {b['name'] for b in target['bodies'].values()} & {b['name'] for b in src['bodies'].values()}:raise ValueError('Duplicate native Body name')
    for k,s in src['shapes'].items():
        for i in s.get('instances',[]):i['shape']=prefix+i['shape']
        cache=s.get('shape_mass_cache')
        if isinstance(cache,dict):
            for child in cache.get('sum_parts',[]):child['shape']=prefix+child['shape']
        target['shapes'][prefix+k]=s
    for field in ('materials','motions'):
        target[field].update({prefix+k:v for k,v in src[field].items()})
    for k,b in src['bodies'].items():
        b['shape']=prefix+b['shape'];b['material']=prefix+b['material']
        if b['motion'] is not None:b['motion']=prefix+b['motion']
        target['bodies'][prefix+k]=b


def rigid_body_mode(body,motion_type):
    # Preserve the previous Dynamic Fracture default; keyframed is ordinary.
    mode=str(body.get('hk_author_body_mode','FRACTURE' if motion_type==2 else 'RIGID')).upper()
    if mode not in ('RIGID','FRACTURE') or (mode=='FRACTURE' and motion_type!=2):raise ValueError('Invalid Body authoring mode')
    return mode


def live_vector(body,key):
    fields=json.loads(body.get('hk_editor_fields','{}'));values=json.loads(body.get('hk_editor_record','{}')).get('values',{})
    return tuple(float(body.get(fields.get('%s[%d]'%(key,i),''),values.get('%s[%d]'%(key,i),0.))) for i in range(3))


def rigid_geometry(root,body,own,regions,frame,deps,selected,motion_type,region_meta=None):
    """Keep all independent solid leaves in the Havok asset root frame.
    WoT visual bindings use root-local vertices. A nonzero Body origin shifts
    the bound visual a second time; use the root origin for all draft Bodies.
    Shape-local mass centers and inertia are rebuilt from root-local geometry.
    """
    from ..havok_body_mass_input import body_mass
    import numpy as np
    # Former fracture groups are containers only in rigid mode. The caller
    # resolves canonical leaf hulls; fracture links and group settings are unused.
    # V98: never subtract the editor Body Empty origin from root-local mesh data.
    # Keep the center of mass independent of the native Body origin.
    pos=np.zeros(3,dtype=float)
    shapes={}
    def local(points):return (np.asarray(points,float)-pos).tolist()
    for k,g in regions.items():
        g=copy.deepcopy(g)
        if motion_type:g.update(density=1.,mesh_mass_policy='solid_or_hull')
        g['vertices']=local(g['vertices']);shapes[k]=g
    for j,o in enumerate(own):
        if o.mode!='OBJECT':raise ValueError('Exit Edit Mode before Convex export')
        pts=extract_objects([o],frame,deps,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0)['vertices']
        from ..havok_shape_options import fresh_options
        shapes['convex:'+str(j)]=dict(kind='Convex',vertices=local(pts),flags=fresh.DEFAULTS['convex_flags'],**fresh_options(o))
    # Explicit rigid Body profile wins, including over invalid/stale Part links.
    # The Part settings stay in Blender so switching back to Fracture restores them.
    mat={k:float(body['hk_fresh_'+k]) for k in ('dynamicFriction','staticFriction','restitution') if 'hk_fresh_'+k in body}
    body_contact=selected(root,body,'CONTACT')
    if body_contact is not None:
        mat.update(body_contact)
    elif not mat:
        targets=[(o.name,o,-1) for o in own]
        for k in regions:
            if region_meta is None or k not in region_meta:raise ValueError('Missing Surface profile owner '+k)
            ob,rid=region_meta[k];targets.append(('%s:region:%d'%(ob.name,rid),ob,rid))
        contact=[(label,selected(root,o,'CONTACT',rid)) for label,o,rid in targets]
        mat=common_profile({},fresh.DEFAULTS['dynamic_contact' if motion_type else 'static_contact'],contact,'Contact',body.name)
    # Rigid Bodies do not consume any leaf destruction profile. The V82
    # visual binding compatibility Piece uses the writer's native default.
    piece_material={}
    if motion_type==0:
        # Static has no active motion/mass/velocity inputs. Do not even resolve
        # retained (possibly deleted) moving-mode profiles or parse their values.
        mot={};mass=-1.;linear=angular=(0.,0.,0.)
    else:
        mot={k:float(body['hk_fresh_'+k]) for k in ('gravityFactor','timeFactor','linearDamping','angularDamping','maxLinearSpeed','maxAngularSpeed') if 'hk_fresh_'+k in body};mot.update(selected(root,body,'MOTION') or {})
        mass=body_mass(body);linear=live_vector(body,'linearVelocity');angular=live_vector(body,'angularVelocity')
    return shapes,dict(motion_type=motion_type,mass=mass,material=mat,motion=mot,position=pos.tolist(),linear=linear,angular=angular),piece_material


def append_static(target,source,prefix,*,helper=False,motion_type=0,linear=(0,0,0),angular=(0,0,0),motion=None):
    """Disjoint semantic IDs; no native ITEM references or old binary graft."""
    if target['solver']!=source['solver']:raise ValueError('Incompatible solver settings')
    src=copy.deepcopy(source)
    for k,s in src['shapes'].items():
        for i in s.get('instances',[]):i['shape']=prefix+i['shape']
        target['shapes'][prefix+k]=s
    for k,v in src['materials'].items():target['materials'][prefix+k]=v
    for k,b in src['bodies'].items():
        b['shape']=prefix+b['shape'];b['material']=prefix+b['material']
        if helper:
            b.update(name='d_stone',qualityId=255,collisionFilterInfo=0,positionW=1)
            if motion_type==1:
                mk=prefix+'motion';target['motions'][mk]=fresh.profile(fresh.DEFAULTS['motion'],motion);b.update(motionType=1,motion=mk,mass=1,linearVelocity=list(linear),angularVelocity=list(angular))
            elif motion_type!=0 or any(linear) or any(angular):raise ValueError('Invalid Static helper velocities')
        if any(x['name']==b['name'] for x in target['bodies'].values()):raise ValueError('Duplicate native Body name '+b['name'])
        target['bodies'][prefix+k]=b


def fracture_inputs(root,body,regions,region_meta,read_points):
    from ..havok_fresh_export import _convex_groups
    parts=_convex_groups(root,body,point_reader=read_points)
    seen=set()
    for k,g in regions.items():
        ob,rid=region_meta[k]
        if ob in seen:raise ValueError('Split legacy shared Surface into individual Regions before Fracture export')
        seen.add(ob)
        parts.append(dict(name=str(ob.get('hk_author_label') or ob.get('hk_fresh_surface_name_%d'%rid) or ob.name),points=g['vertices'],surface_geometry=g,bone_index=ob.get('hk_fresh_surface_bone_%d'%rid),bone_name=str(ob.get('hk_fresh_surface_bonename_%d'%rid,'') or ''),source=ob.name,profile_object=ob,profile_region=rid))
    return parts


def build_modules(root,context):
    from .. import havok_editor_ui as ui
    from ..havok_fresh_export import blender_spec,_convex_groups
    from ..havok_fresh_profile_bridge import resolved as selected
    if root.mode!='OBJECT':raise ValueError('Exit Edit Mode before export')
    obs=descendants(root);bodies=[o for o in obs if o.get('hk_editor_kind')=='BODY'];deps=context.evaluated_depsgraph_get();frame=root.evaluated_get(deps).matrix_world
    # All geometry and Body pivots refer to this selected Havok root, never scene origin.
    frame.inverted()  # Reject singular root before building a partial asset.
    read_points=root_point_reader(frame,deps)
    if not bodies:bodies=[None]
    mt=lambda b:ui.motion_type(b) if b is not None else 2
    surfaces=[o for o in obs if o.get('wot_havok_surface_editor')]
    convex=[o for o in obs if o.type=='MESH' and not o.get('wot_havok_surface_editor') and (o.get('hk_editor_kind')=='CONVEX' or o.get('wot_havok_normal_mesh'))]
    if any(o.type=='MESH' and o not in surfaces and o not in convex for o in obs):raise ValueError('Unrecognized Havok mesh')
    for o in convex:
        if ancestor(o,'BODY') not in bodies:raise ValueError('Unassigned Convex: '+o.name)
    surf,region_meta=surface_shapes(root,surfaces,bodies,deps,selected,mt,frame=frame)
    aux=[b for b in bodies if b is not None and b.get('hk_fresh_auxiliary_body')]
    active=str(root.get('hk_fresh_auxiliary_mode','')).upper()=='ACTIVE'
    if any(o.get('hk_editor_kind')=='MODULE' for o in obs):active=False;aux=[]
    # The legacy UI auto-flags a helper whenever one Dynamic plus one other Body exists.
    # Explicit rigid authoring must not accidentally become an ACTIVE Fracture graph.
    if active and any(mt(b)==2 and rigid_body_mode(b,2)=='RIGID' for b in bodies if b is not None):
        active=False;aux=[]
    invalid_active=active and (len(aux)!=1 or len(bodies)!=2 or sum(mt(b)==2 for b in bodies)!=1 or mt(aux[0]) not in (0,1))
    # Explicit Pro mode changes can invalidate the old auto-inferred helper
    # layout. Treat stale flags as inactive without altering scene settings.
    # A still-valid ACTIVE helper retains its original export semantics.
    explicit=all(b is not None and b.get('hk_v59_explicit_motion') for b in bodies)
    if explicit and (invalid_active or (aux and not active)):
        active=False;aux=[];invalid_active=False
    if invalid_active:raise ValueError('Invalid ACTIVE helper layout')
    if aux and not active:raise ValueError('Helper flag without ACTIVE layout')
    # Explicit module objects replace legacy ACTIVE-helper interpretation.
    explicit_modules=[o for o in obs if o.get('hk_editor_kind')=='MODULE']
    groups={}
    if explicit_modules:
        names=[str(o.get('hk_module_name','')) for o in explicit_modules]
        if len(names)!=len(set(names)):raise ValueError('Duplicate module names')
        active=False;aux=[]
        for b in bodies:
            if b is None or name_of(b) is None:raise ValueError('Body must belong to a Module')
            groups.setdefault(name_of(b),[]).append(b)
        if set(names)-set(groups):raise ValueError('Empty Module: '+', '.join(sorted(set(names)-set(groups))))
    by={};helpers=[];report=[];pending=defaultdict(list)
    before={k:root[k] for k in ('hk_fresh_export_mode','hk_fresh_geometry_mode') if k in root}
    try:
        root['hk_fresh_export_mode']='AUTO';root['hk_fresh_geometry_mode']='CONVEX'
        for i,b in enumerate(bodies):
            owner=b if b is not None else root;ishelper=active and b is aux[0];motion_type=mt(b)
            bone_warning_count=0
            label=str(owner.get('hk_author_label') or owner.name);module=str(name_of(owner) or owner.get('hk_fresh_module') or owner.get('hk_author_module') or '').strip()
            if not module:
                module=fresh.DEFAULTS['module'] if len(bodies)==1 or active else (label if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_]{0,119}',label) else 'ares_module_%02d'%(i+1))
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_]{0,119}',module):raise ValueError('Invalid module name '+module)
            multi=len(groups.get(module,[]))>1
            requested_slots=[]
            own=[o for o in convex if ancestor(o,'BODY') is b]
            body_mode=rigid_body_mode(owner,motion_type)
            if body_mode=='RIGID' and not ishelper and b is not None and (motion_type!=0 or 'hk_author_body_mode' in b):
                # Exclude preview hulls of non-leaf fracture group Pieces;
                # preserve each actual Convex shape independently in Compound.
                piece_leaves=[];ordinary=[];preview=[]
                for ob in own:
                    pc=ancestor(ob,'PIECE')
                    if pc is None:ordinary.append(ob)
                    elif any(x.get('hk_editor_kind')=='PIECE' for x in descendants(pc)):preview.append(ob)
                    else:piece_leaves.append(ob)
                if preview and not piece_leaves:raise ValueError('Rigid Body has fracture group previews but no leaf collision geometry')
                own=ordinary+piece_leaves if preview else own
                shapes,kwargs,piece_material=rigid_geometry(root,b,own,surf.get(b.as_pointer(),{}),frame,deps,selected,motion_type,region_meta)
                a=rigid_asset(module,label,shapes,**kwargs)
                from ..havok_collision_overrides import body_values
                for row in a['bodies'].values():row.update(body_values(owner))
                # Pro Part/region bone mapping is existing UI state. Native
                # collision-only Surface exports without explicit binding stay unchanged.
                regions=surf.get(b.as_pointer(),{})
                bound=bool(own) or any('hk_fresh_surface_bone_%d'%region_meta[k][1] in region_meta[k][0] for k in regions)
                if bound:
                    if module in by and not multi:raise ValueError('Duplicate module '+module)
                    slot=rigid_binding_slots(own,regions,region_meta,bone_policy=(lambda entries:local_palette(entries,requested_slots,True)) if multi else None)
                    if slot is None:
                        # No visual slot: use the existing collision-only resource
                        # route. Mixed module assembly keeps this Body in the actual
                        # destruction physics scene, without an hknd visual owner.
                        built=dict(name=module,collision=a,physics=copy.deepcopy(a))
                    else:
                        bone_warning_count=len(slot.get('bone_indices',[]))
                        built=bound_rigid_module(a,slot,destruction_material=piece_material)
                    if multi:pending[module].append((built,requested_slots,label))
                    else:by[module]=built
                elif piece_material:
                    raise ValueError('Surface Destruction profile requires a bone binding: '+label)
                elif multi:pending[module].append((dict(name=module,collision=a,physics=copy.deepcopy(a)),[],label))
                elif module in by:
                    m=by[module]
                    if 'destruction' in m:raise ValueError('Mixed Rigid/Fracture module requires explicit resource layout')
                    for role in ('collision','physics'):append_rigid(m[role],a,'body%d:'%i)
                else:by[module]=dict(name=module,collision=a,physics=copy.deepcopy(a))
            elif motion_type==2:
                regions=surf.get(b.as_pointer(),{}) if b is not None else {}
                if regions:
                    parts=fracture_inputs(root,b,regions,region_meta,read_points)
                    spec,scene=blender_spec(root,body_override=b,parts_override=parts,native_authoring=True,point_reader=read_points,bone_policy=(lambda entries:local_palette(entries,requested_slots)) if multi else None)
                else:spec,scene=blender_spec(root,body_override=b,native_authoring=True,point_reader=read_points,bone_policy=(lambda entries:local_palette(entries,requested_slots)) if multi else None)
                spec['module']=module
                byname={o.name:o for o in obs};used=set()
                for p,entry in zip(spec['parts'],scene['parts']):
                    if p.get('surface_geometry') is not None or entry.get('intermediate'):continue
                    ob=byname.get(entry['source'])
                    if ob is None:raise ValueError('Missing live Part '+entry['source'])
                    meshes=[ob] if ob in own else [x for x in own if ancestor(x,'PIECE') is ob]
                    if not meshes or any(x.mode!='OBJECT' for x in meshes):raise ValueError('Missing live Convex or Edit Mode')
                    for x in meshes:
                        if x.as_pointer() in used:raise ValueError('Duplicate Convex input')
                        used.add(x.as_pointer())
                    if len(meshes)>1:raise ValueError('Fracture Piece has multiple Convex leaves; automatic compound contacts are not supported. Do not merge them into an envelope.')
                    # Already read in the exact same root frame during hierarchy construction.
                    # The ownership check above still prevents dropped/duplicated meshes.
                if used!={o.as_pointer() for o in own}:raise ValueError('Unrepresented Convex geometry in dynamic Body')
                from ..havok_collision_overrides import body_values
                spec['body_collision']=body_values(owner)
                mod=fresh.semantic_modules(spec)[0]
                if multi:pending[module].append((mod,requested_slots,label))
                else:
                    if module in by:raise ValueError('Duplicate dynamic/mixed module '+module)
                    by[module]=mod
            elif motion_type==0 or ishelper:
                material={k:float(owner['hk_fresh_'+k]) for k in ('dynamicFriction','staticFriction','restitution') if 'hk_fresh_'+k in owner}
                body_contact=selected(root,b,'CONTACT')
                if body_contact is not None:material.update(body_contact)
                motion=selected(root,b,'MOTION')
                if motion_type==0 and (motion or any('hk_fresh_'+k in owner for k in ('gravityFactor','timeFactor','linearDamping','angularDamping','maxLinearSpeed','maxAngularSpeed'))):raise ValueError('Static Body cannot use Motion profile')
                shapes=dict(surf.get(b.as_pointer(),{}))
                if body_contact is None and not material:
                    targets=[(o.name,o,-1) for o in own]+[(k,*region_meta[k]) for k in shapes]
                    material=common_profile({},fresh.DEFAULTS['static_contact'],[(label,selected(root,o,'CONTACT',rid)) for label,o,rid in targets],'Contact',owner.name)
                for j,o in enumerate(own):
                    if o.mode!='OBJECT':raise ValueError('Exit Edit Mode before Convex export')
                    p=extract_objects([o],frame,deps,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0)['vertices']
                    from ..havok_shape_options import fresh_options
                    shapes['convex:'+str(j)]=dict(kind='Convex',vertices=p,flags=fresh.DEFAULTS['convex_flags'],**fresh_options(o))
                a=static_asset(module,'d_stone' if ishelper else 'n_'+module if len(bodies)==1 else label,shapes,material)
                from ..havok_collision_overrides import body_values
                for row in a['bodies'].values():row.update(body_values(owner))
                if ishelper:
                    if surf.get(b.as_pointer()):raise ValueError('ACTIVE helper requires Convex geometry')
                    helpers.append((b,a,motion));continue
                if multi:pending[module].append((dict(name=module,collision=a,physics=copy.deepcopy(a)),[],label))
                elif module in by:
                    m=by[module]
                    if 'destruction' in m:raise ValueError('Mixed module needs explicit ACTIVE helper')
                    for role in ('collision','physics'):append_static(m[role],a,'body%d:'%i)
                else:by[module]=dict(name=module,collision=a,physics=copy.deepcopy(a))
            else:raise ValueError('Standalone Keyframed Body requires explicit resource policy')
            report.append({'body':label,'module':module,'motion_type':motion_type,'body_mode':body_mode})
            if bone_warning_count>1:
                report[-1]['rigid_visual_bone_count']=bone_warning_count
        for name,items in pending.items():by[name]=merge_bodies(name,items,append_rigid)
        for b,a,motion in helpers:
            if len(by)!=1:raise ValueError('ACTIVE helper requires one main module')
            m=next(iter(by.values()))
            explicit=str(b.get('hk_fresh_module') or b.get('hk_author_module') or '').strip()
            if explicit and explicit!=m['name']:raise ValueError('Helper module does not match main module')
            lin=tuple(b.get('hk_fresh_aux_linear_velocity_havok',(0,0,0)));ang=tuple(b.get('hk_fresh_aux_angular_velocity_havok',(0,0,0)))
            append_static(m['physics'],a,'helper:',helper=True)
            append_static(m['destruction'],a,'helper:',helper=True,motion_type=mt(b),linear=lin,angular=ang,motion=motion)
            report.append({'body':b.name,'module':m['name'],'motion_type':mt(b),'role':'ACTIVE helper'})
        return list(by.values()),report
    finally:
        for k in ('hk_fresh_export_mode','hk_fresh_geometry_mode'):
            if k in before:root[k]=before[k]
            elif k in root:del root[k]


def export(root,context,path):
    modules,scene=build_modules(root,context);raw,report=compile_modules(modules);write_atomic(path,raw)
    report.update(export_engine='V54 source-free scene compiler',blender_bodies=scene)
    warnings=[]
    for b in scene:
        if b.get('rigid_visual_bone_count',0)>1:
            warnings.append('%s (%s): %d visual bones on one rigid Body; WoT may display only Bone 0. All bindings exported unchanged.' % (b['body'],{0:'Static',1:'Keyframed',2:'Dynamic'}.get(b['motion_type'],'Rigid'),b['rigid_visual_bone_count']))
    if warnings:
        report['warnings']=warnings
        report['compatibility_warning']=('Rigid multi-bone: WoT may display only Bone 0. Export completed for %d Body(s); all bindings retained. See console.' % len(warnings))
        for warning in warnings:print('[HAVOK EXPORT WARNING] '+warning)
    return report
