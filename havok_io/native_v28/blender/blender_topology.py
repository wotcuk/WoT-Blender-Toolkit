"""V30 opt-in live rigid-body tree compiler. No UI registration.

Only explicitly configured solid Convex leaves, ordinary Body nodes and
Compound/Instance groups. Body-local meshes are rebuilt on every invocation.
Native imported profiles/Body scalars may be supplied by V29's live view;
other semantic inputs must be explicitly configured, not guessed from ITEMs.
"""
import copy
import json
import uuid
import numpy as np
from scipy.spatial.transform import Rotation
from .blender_authoring import descendants
from .blender_mesh_input import extract_objects
from .blender_data import NATIVE_KEY, load_native, write_atomic
from .blender_import_model import collect, compiler_profile, native_row

ROOT_KEY='hk_v30_rigid_settings'
NODE_KEY='hk_v30_rigid_node'
ID_KEY='hk_v30_rigid_uuid'
from ..havok_axis import BASIS3
BASIS=np.array(BASIS3,dtype=float) # Blender -> Havok
GROUPS={'INSTANCE','COMPOUND_GROUP'}
BODY_FIELDS=('flags','collisionCntrl','collisionFilterInfo','qualityId','activationPriority','extraFlags','userData','collisionLookAheadDistance')
PENDING_OK={'transform_pending','name_pending','node_count_changed','shape_count_changed','draft_pending','profile_assignment_pending','new_profile_pending','untemplated_profile_pending'}


def configure(root, settings):
    """Explicit resource/solver/profile settings (no shapes/bodies)."""
    if 'shapes' in settings or 'bodies' in settings or settings.get('destruction'):
        raise ValueError('V30 settings may not contain Shapes, Bodies or Destruction')
    root[ROOT_KEY]=json.dumps(settings,allow_nan=False)


def configure_node(ob, settings):
    """Attach a semantic template to a Body or convex leaf; groups need none.
    Object ID survives renames and reparenting; duplicate IDs fail closed.
    For a draft, configure it once after creation (no UI change yet).
    """
    if ob.get('hk_editor_kind') not in {'BODY','CONVEX'}|GROUPS:
        raise ValueError('Unsupported V30 node kind')
    ob[NODE_KEY]=json.dumps(settings,allow_nan=False)
    if not ob.get(ID_KEY):ob[ID_KEY]=uuid.uuid4().hex


def _matrix(m):
    a=np.array([list(r) for r in m],dtype=float)
    if a.shape!=(4,4) or not np.isfinite(a).all() or not np.allclose(a[3],[0,0,0,1],atol=1e-7):
        raise ValueError('Invalid affine object matrix')
    return a


def _rigid(m):
    r=m[:3,:3]
    if not np.allclose(r.T@r,np.eye(3),atol=2e-6,rtol=0) or not np.isclose(np.linalg.det(r),1,atol=2e-6):
        raise ValueError('Body frame must be rigid (no scale, reflection or shear)')
    return (BASIS@m[:3,3]).tolist(),Rotation.from_matrix(BASIS@r@BASIS.T).as_quat().tolist()


def _live_value(row,path):
    d=row['$.'+path];return d.get('current_value',d['value'])


def _import_body(ob,spec,view,a,model=None):
    rec=json.loads(ob['hk_editor_record']);n=view['nodes'][('BODY',rec['item'],rec['element'])];r=n['row']
    for key in BODY_FIELDS:spec[key]=_live_value(r,key)
    spec['motionType']=_live_value(r,'motionType')
    for key in ('linearVelocity','angularVelocity'):
        spec[key]=[_live_value(r,key+'[%d]'%i) for i in range(3)]
    spec['positionW']=_live_value(r,'position[3]')
    # A fixed mass is an explicit authoring policy, not a stale derived cache.
    policy=spec.pop('mass_policy','fixed')
    if policy not in ('fixed','density'):raise ValueError('Unknown Body mass policy')
    if policy=='fixed' or spec['motionType']!=2:spec['mass']=_live_value(r,'mass')
    else:spec.pop('mass',None)
    for k,p in [('CONTACT','material'),('MOTION','motion')]:
        pid=n['links'].get(k);spec[p]=pid
        if pid is not None:a['materials' if k=='CONTACT' else 'motions'][pid]=compiler_profile(view,pid,model=model)
    if ob.get('hk_v61_motion_edit'):
        if spec['motionType']==0:
            spec['mass']=-1.;spec['motion']=None
            spec['linearVelocity']=[0.,0.,0.];spec['angularVelocity']=[0.,0.,0.]
        elif spec['motion'] is None:
            from .blender_fresh import DEFAULTS
            import copy
            spec['motion']='v61:default_motion';a['motions'][spec['motion']]=copy.deepcopy(DEFAULTS['motion'])
    # Preserve explicitly absent motion profile only if the imported native
    # dynamic Body originally had no profile and retains its motion type.
    if spec['motionType']==2 and spec['motion'] is None and rec.get('motion_type', rec.get('motionType'))==2 and _live_value(r,'motionPropertiesId')==65535:
        spec['allow_imported_null_motion']=True
    if _live_value(r,'dragProperties'):
        if 'explicit_drag' in spec:
            key='drag:'+str(rec['item'])+':'+str(rec['element']);a.setdefault('drag_profiles',{})[key]=spec.pop('explicit_drag');spec['drag']=key
        elif not spec.get('auto_drag'):raise ValueError('Imported Drag requires explicit or automatic Drag policy')
    for key,expected in [('massDistribution',0),('localFrame',0),('attachedBody',-1),('desiredBodyIndex.serialAndIndex',16777215),('motionId',2147483647),('linearVelocity[3]',0),('angularVelocity[3]',0)]:
        if _live_value(r,key)!=expected:raise ValueError('Unsupported imported Body field '+key)
    spec['name']=str(ob.get('hk_author_label',rec['name']))
    return spec


def imported_convex_template(model,ob,*,density,accepted_flags=(2371,)):
    """Extract non-derived scalar inputs for a solid native Convex preview.
    Does not transfer hull/plane/index data. No source binary needed.
    """
    rec=json.loads(ob['hk_editor_record']);r=native_row(model,(rec['shape'],0),'hknpConvexShape')
    val=lambda k:_live_value(r,k)
    if val('flags') not in accepted_flags or val('type')!=0 or val('dispatchType')!=2 or val('numShapeKeyBits')!=0:
        raise ValueError('Unsupported native Convex variant')
    prop=val('properties.properties')
    if prop:
        for i in range(model['records'][prop]['count']):
            row=native_row(model,(prop,i));ref=_live_value(row,'object')
            if not ref or model['types'][model['records'][ref]['type']]['name']!='hknpShapeMassProperties':
                raise ValueError('Unsupported Convex property')
    return dict(kind='Convex',mode='solid',density=float(density),flags=val('flags'),user_data=val('userData'),convex_radius=val('convexRadius'),max_penetration=val('maxAllowedPenetration'))


def build_asset(root,depsgraph,*,model=None,surface_adapter=None,fracture_adapter=None,scene_adapter=None):
    """Walk CURRENT parent/children tree. Explicit draft templates required.
    Imported ordinary Body profile assignment and UI scalar changes are live.
    Compounds use identity instances with all leaf transforms baked into body
    space; no shape-sharing or native instance metadata transfer is implied.
    """
    if scene_adapter is None and ROOT_KEY not in root:raise ValueError('Missing V30 resource settings')
    a=scene_adapter.settings(root) if scene_adapter is not None else json.loads(root[ROOT_KEY]);a.update(shapes={},bodies={});a.setdefault('materials',{});a.setdefault('motions',{})
    obs=descendants(root);seen=set();used=set();rootframe=root.evaluated_get(depsgraph).matrix_world
    imported=any(o.get('hk_editor_kind')=='BODY' and not o.get('hk_author_draft') for o in obs)
    view=None
    if scene_adapter is None and (imported or NATIVE_KEY in root):
        model=load_native(root) if model is None else model
        # Reject any unsupported resource even if its Blender nodes were deleted.
        types={model['types'][r['type']]['name'] for r in model['records'].values()}
        if any((t.startswith('hknd') and fracture_adapter is None) or (t.startswith('hknp') and t.endswith('Shape') and t not in ({'hknpConvexShape','hknpCompoundShape','hknpTriangleShape','hknpBoxShape','hknpSphereShape','hknpCylinderShape'} | ({'hknpCompressedMeshShape'} if surface_adapter else set()))) for t in types):
            raise ValueError('V30 imported rigid path cannot represent this source geometry or destruction resource')
        view=collect(root,model,resolve_region_contacts=surface_adapter is not None)
        if any(p['code'] not in PENDING_OK for p in view['pending']):raise ValueError('Unresolved imported editor edits: '+str(view['pending']))
    surface_shapes, surface_nodes = surface_adapter(root,depsgraph,model) if surface_adapter else ({},set())
    def role(o):return o.get('hk_editor_kind')
    def spec(o,required=True):
        if scene_adapter is not None:return scene_adapter.node_spec(o,required)
        if NODE_KEY not in o:
            if required:raise ValueError('Missing explicit semantic template: '+o.name)
            return {}
        return json.loads(o[NODE_KEY])
    def ident(o):
        k=o.get(ID_KEY) if scene_adapter is None else scene_adapter.node_id(o)
        if not isinstance(k,str) or not k or k in seen:raise ValueError('Missing or duplicate V30 node identity: '+o.name)
        seen.add(k);return k
    def check(o):
        if o.get('wot_havok_import_group')!=root.get('wot_havok_import_group'):raise ValueError('Foreign editor object: '+o.name)
        if o.get('wot_havok_surface_editor') and o.as_pointer() not in surface_nodes:raise ValueError('Surface geometry not supported by V30 rigid path')
        used.add(o.as_pointer())
    def valid_tags(tag,dtag):
        if type(tag)!=int or not 0<=tag<=65535 or type(dtag)!=int or not 0<=dtag<=65535:raise ValueError('Invalid instance tags')
    def compound(sid,children,options):
        if not children:raise ValueError('Empty Compound')
        if set(options)-{'dynamic','mutable','mass_policy','user_data','shape_mass_cache','imported_shape_properties','radius_policy'}:raise ValueError('Unsupported Compound template')
        a['shapes'][sid]=dict(kind='Compound',instances=children,**options);return sid
    def ordered(children):
        children=list(children)
        if scene_adapter is not None:
            children=[o for o in children if not scene_adapter.skip_node(o,surface_shapes,used)]
        return sorted(children,key=lambda o:spec(o,False).get('ordinal',2**31))
    def geometry(o,bodyframe):
        check(o);kind=role(o)
        if kind=='CONVEX':
            if o.type!='MESH' or o.mode!='OBJECT' or o.children:raise ValueError('Convex must be a leaf mesh in Object Mode')
            sid=ident(o);s=spec(o)
            tag=s.pop('shapeTag',65535);dtag=s.pop('destructionTag',65535)
            valid_tags(tag,dtag)
            if s.get('kind') not in ('Convex','Triangle','Box','Sphere','Cylinder') or s.get('mode','solid') not in ('solid','points','planar') or 'density' not in s or 'max_penetration' not in s or set(s)-{'kind','mode','density','max_penetration','convex_radius','flags','user_data','shape_mass_cache','cache_multiplier','axes','center','half_extents','a','b','radius','distance_tolerance','imported_shape_properties','mass_thickness'}:
                raise ValueError('Only explicit solid Convex templates supported')
            rel=_matrix(bodyframe.inverted() @ o.evaluated_get(depsgraph).matrix_world)[:3,:3]
            if s.get('convex_radius',0) and not np.allclose(rel.T@rel,np.eye(3),atol=2e-6,rtol=0):raise ValueError('Scaled rounded Convex unsupported')
            g=extract_objects([o],bodyframe,depsgraph,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0)
            if not g['vertices']:raise ValueError('Empty Convex mesh')
            if o.get('hk_v63_edit_as_convex') and s['kind'] in ('Box','Cylinder','Triangle','Convex'):
                from ..havok_mesh_edit_policy import convex_promotion
                s=convex_promotion(s,g['vertices'])
            elif s['kind'] in ('Box','Sphere','Cylinder'):
                from .blender_primitive_import import fit
                try:s=fit(s,g['vertices'],BASIS@rel@BASIS.T)
                except ValueError:
                    if scene_adapter is None or s['kind']=='Sphere':raise
                    from ..havok_mesh_edit_policy import convex_promotion
                    s=convex_promotion(s,g['vertices'])
            elif s['kind']=='Convex':
                from ..havok_mesh_edit_policy import adapt_convex
                s=adapt_convex(s,g['vertices'])
            else:s['vertices']=g['vertices']
            if s['kind']=='Triangle':
                if len(g['vertices'])!=3 or len(g['faces'])!=1:raise ValueError('Triangle requires exactly three vertices and one face')
                s['vertices']=[g['vertices'][j] for j in g['faces'][0]]
            from ..havok_collision_overrides import apply_shape
            a['shapes'][sid]=apply_shape(o,s)
            return dict(shape=sid,shapeTag=tag,destructionTag=dtag)
        if kind in GROUPS:
            options=spec(o,False);
            if options.pop('native_instance',False):
                options.pop('ordinal',None)
                if kind!='INSTANCE':raise ValueError('Native edge must be INSTANCE')
                sid=ident(o);frame=o.evaluated_get(depsgraph).matrix_world
                pos,rot=_rigid(_matrix(bodyframe.inverted()@frame))
                from .native_compound_model import rigid_instance_fields
                fields=rigid_instance_fields(rot,pos,options.pop('source_flags',64))
                tag=options.pop('shapeTag',65535);dtag=options.pop('destructionTag',65535);valid_tags(tag,dtag)
                opts=options.pop('compound',None);surface=options.pop('surface',False);empty=options.pop('empty_mesh',None)
                if options:raise ValueError('Unknown native instance settings')
                if empty is not None:
                    if o.children:raise ValueError('Empty mesh instance has geometry')
                    child=sid;a['shapes'][child]=empty
                elif surface:
                    if any(c.as_pointer() not in surface_nodes for c in o.children):raise ValueError('Surface instance must be a leaf')
                    rows=surface_shapes.pop(o.as_pointer(),[])
                    if len(rows)!=1:
                        if scene_adapter is None or not rows:raise ValueError('Missing or split native Surface instance')
                        children=[]
                        for cid,g in rows:
                            a['shapes'][cid]=g;children.append(dict(shape=cid,shapeTag=65535,destructionTag=65535))
                        child=compound(sid,children,{'mass_policy':'sum_nonoverlapping'})
                    else:child,g=rows[0];a['shapes'][child]=g
                else:
                    children=[geometry(c,frame) for c in ordered(o.children)]
                    if opts is not None:child=compound(sid,children,opts)
                    elif len(children)==1 and all(children[0][k]==65535 for k in ('shapeTag','destructionTag')) and set(children[0])=={'shape','shapeTag','destructionTag'}:child=children[0]['shape']
                    else:raise ValueError('Native instance requires exactly one Shape')
                result=dict(shape=child,shapeTag=tag,destructionTag=dtag)
                result.update(fields)
                return result
            if not o.children:raise ValueError('Empty group: '+o.name)
            tag=options.pop('shapeTag',65535);dtag=options.pop('destructionTag',65535);valid_tags(tag,dtag)
            section_kind=options.get('kind')
            if section_kind in ('InternalConvex','ExternalConvex'):
                if kind!='COMPOUND_GROUP':raise ValueError('Convex sections require COMPOUND_GROUP')
                options.pop('kind');sid=ident(o)
                from .blender_convex_sections import group_shape
                a['shapes'][sid]=group_shape(section_kind,options,o.children,bodyframe,depsgraph,check=check,ident=ident,spec=spec,geometry=geometry,asset=a)
                return dict(shape=sid,shapeTag=tag,destructionTag=dtag)
            children=[geometry(c,bodyframe) for c in ordered(o.children)] if scene_adapter is not None else [geometry(c,bodyframe) for c in o.children]
            # INSTANCE is one edge in the editor, not necessarily a compound.
            if kind=='INSTANCE' and len(children)==1 and not options:
                ch=children[0]
                for k,v in [('shapeTag',tag),('destructionTag',dtag)]:
                    if v!=65535 and ch[k]!=65535 and v!=ch[k]:raise ValueError('Conflicting nested instance tags')
                    if v!=65535:ch[k]=v
                return ch
            sid=ident(o);compound(sid,children,options);return dict(shape=sid,shapeTag=tag,destructionTag=dtag)
        raise ValueError('Unexpected geometry node: '+str(kind))
    def body(o):
        check(o);bid=ident(o);s=spec(o);opts=s.pop('compound',{});shapeless=s.pop('imported_shapeless',False);empty=s.pop('empty_mesh',None);frame=o.evaluated_get(depsgraph).matrix_world
        pos,rot=_rigid(_matrix(rootframe.inverted() @ frame));s['position']=pos;s['rotation']=rot
        if scene_adapter is not None:
            s=scene_adapter.body_spec(root,o,s,a)
        elif o.get('hk_author_draft'):
            s.setdefault('name',str(o.get('hk_author_label',o.name)))
            policy=s.pop('mass_policy','fixed')
            if policy not in ('fixed','density'):raise ValueError('Unknown Body mass policy')
            if s['motionType']==2:
                if policy=='density':s.pop('mass',None)
                else:
                    from ..havok_body_mass_input import body_mass
                    s['mass']=body_mass(o,default=s.get('mass',10.))
        else:
            s=_import_body(o,s,view,a,model=model)
        allowed=set(BODY_FIELDS)|{'name','motionType','material','motion','body_flags','mass','position','rotation','positionW','linearVelocity','angularVelocity','inertia_multiplier','auto_drag','drag','allow_imported_null_motion'}
        if set(s)-allowed:raise ValueError('Unsupported Body template keys: '+str(sorted(set(s)-allowed)))
        fracture_children=[c for c in o.children if role(c)=='PIECE']
        if fracture_adapter is not None and (fracture_children or (scene_adapter is not None and scene_adapter.needs_fracture(o))):
            if scene_adapter is None and (len(fracture_children)!=1 or len(o.children)!=1 or o.as_pointer() in surface_shapes):
                raise ValueError('Fracture Body requires one root Piece and no duplicate Body geometry')
            children=fracture_adapter(o,bid,s,frame,a,used,seen,view)
        else:
            children=[geometry(c,frame) for c in ordered(o.children) if c.as_pointer() not in surface_nodes]
        for sid,surface in surface_shapes.pop(o.as_pointer(),[]):
            if sid in a['shapes']:raise ValueError('Duplicate surface shape identity')
            if s['motionType']!=0:
                if scene_adapter is None:raise ValueError('V31 Surface requires Static Body')
                surface.setdefault('density',1.);surface.setdefault('mesh_mass_policy','solid_or_hull')
            a['shapes'][sid]=surface;children.append(dict(shape=sid,shapeTag=65535,destructionTag=65535))
        if empty is not None:
            if children or s['motionType']!=0:raise ValueError('Empty mesh must be static without geometry')
            a['shapes']['empty:'+bid]=empty;children=[dict(shape='empty:'+bid,shapeTag=65535,destructionTag=65535)]
        if not children and not (fracture_adapter is not None and (shapeless or (scene_adapter is not None and scene_adapter.allows_shapeless(o)))):raise ValueError('Body has no supported geometry: '+o.name)
        if not children:s['shape']=None
        elif len(children)==1 and not opts and set(children[0])=={'shape','shapeTag','destructionTag'} and all(children[0][k]==65535 for k in ('shapeTag','destructionTag')):s['shape']=children[0]['shape']
        else:
            if any(c.get('hk_author_draft') for c in o.children) and (scene_adapter is None or not opts):opts.setdefault('mass_policy','sum_nonoverlapping')
            s['shape']=compound('compound:'+bid,children,opts)
        a['bodies'][bid]=s
    def auxiliary(o):
        check(o)
        if role(o)=='GROUP':
            for c in o.children:auxiliary(c)
        elif role(o) not in ('MOTION','MATERIAL') or o.children:raise ValueError('Unexpected nongeometry node: '+o.name)
    for o in root.children:
        if role(o)=='MODULE':
            check(o)
            for child in o.children:
                if role(child)!='BODY':raise ValueError('Module children must be Bodies')
                body(child)
        elif role(o)=='BODY':body(o)
        elif o.as_pointer() not in surface_nodes:auxiliary(o)
    used.update(surface_nodes)
    if surface_shapes:raise ValueError('Surface owner not exported')
    if len(used)!=len(obs) or not a['bodies']:raise ValueError('Incomplete tree or no bodies')
    return a


def compile_tree(root,depsgraph,*,model=None):
    from .native_asset_compiler import compile_asset
    return compile_asset(build_asset(root,depsgraph,model=model))


def export_tree(root,depsgraph,path,*,model=None):
    raw,info=compile_tree(root,depsgraph,model=model);write_atomic(path,raw);return info


def prepare_simple_import(root, *, name, density, mass_policy, experimental_angles=False,
                          experimental_drag=False, experimental_rounded_mass=False,
                          nonoverlapping_compounds=False, model=None, depsgraph=None):
    """Explicit opt-in bootstrap for a single normal system of direct solid Convex bodies.

    Extract solver + BodyFlags from reflected records, link profiles using V29,
    and attach semantic templates to the existing editor hierarchy. No UI or
    geometry modification. Reject other resource/shape configurations. Future
    Body/leaf additions can be configured with configure_node.
    """
    if mass_policy not in ('fixed','density') or not np.isfinite(density) or density<=0:raise ValueError('Explicit valid mass policy and density required')
    model=load_native(root) if model is None else model
    view=collect(root,model)
    if view['pending'] or view['changes']:raise ValueError('Prepare requires unchanged initial editor import')
    def items(typ):return [i for i,r in model['records'].items() if model['types'][r['type']]['name']==typ]
    def one(typ):
        ids=items(typ)
        if len(ids)!=1 or model['records'][ids[0]]['count']!=1:raise ValueError('Expected one '+typ)
        return ids[0]
    def values(i,e=0):return {k:d['value'] for k,d in native_row(model,(i,e)).items()}
    def string(i):
        if not i or model['types'][model['records'][i]['type']]['name']!='char':raise ValueError('Missing native string')
        raw=bytes(values(i,j)['$']&255 for j in range(model['records'][i]['count']))
        if not raw.endswith(b'\0') or b'\0' in raw[:-1]:raise ValueError('Invalid native string')
        return raw[:-1].decode('utf-8','surrogateescape')
    sysid=one('hknpPhysicsSystemData');flid=one('HKBodyFlagsData');system=values(sysid)
    handles=items('hkMemoryResourceHandle')
    if len(handles)!=2 or {values(i)['$.variant'] for i in handles}!={sysid,flid} or any(values(i)['$.references'] for i in handles):raise ValueError('Unsupported resource set')
    if system['$.constraintCinfos'] or system['$.name']:raise ValueError('Named or constrained system unsupported')
    solver={k:int(v) if isinstance(v,bool) else v for k,v in system.items() if k.startswith('$.constraintGroupCInfo.')}
    f=values(flid)['$.flags_'];byname={}
    for j in range(model['records'][f]['count']):
        row=values(f,j);n=string(row['$.name'])
        if n in byname:raise ValueError('Duplicate BodyFlags name')
        byname[n]={k:row['$.'+k] for k in ('collisionFlags','normalMatKind','destroyedMatKind')}
    obs=descendants(root);bodies=[o for o in obs if o.get('hk_editor_kind')=='BODY'];bodyid=system['$.bodyCinfos']
    if len(bodies)!=model['records'][bodyid]['count'] or len(bodies)!=len(byname):raise ValueError('Incomplete Body/BodyFlags inventory')
    planned=[];names=set()
    for ob in bodies:
        rec=json.loads(ob['hk_editor_record']);n=rec['name']
        if rec['item']!=bodyid or n not in byname or n in names or len(ob.children)!=1:raise ValueError('Expected direct Convex body and matching BodyFlags')
        names.add(n);p=ob.children[0]
        if p.get('hk_editor_kind')!='CONVEX' or json.loads(p['hk_editor_record'])['shape']!=rec['shape']:raise ValueError('Expected direct native Convex preview')
        s=imported_convex_template(model,p,density=density)
        t=dict(body_flags=byname[n],mass_policy=mass_policy)
        if nonoverlapping_compounds:t['compound']={'mass_policy':'sum_nonoverlapping'}
        if values(bodyid,rec['element'])['$.dragProperties']:
            if not experimental_drag:raise ValueError('Automatic Drag opt-in required')
            t['auto_drag']=True
        planned.extend([(ob,t),(p,s)])
    settings=dict(name=name,solver=solver,materials={},motions={},allow_experimental_convex_angles=experimental_angles,
                  allow_experimental_auto_drag=experimental_drag,allow_experimental_rounded_mass=experimental_rounded_mass,
                  allow_schema_extension=True,use_polygon_hull=True)
    # Transactional setup: even a failed profile/geometry check leaves no V30 data.
    saved=[(o,{k:o[k] for k in (ID_KEY,NODE_KEY) if k in o}) for o,_ in planned];old=root.get(ROOT_KEY)
    try:
        configure(root,settings)
        for o,s in planned:configure_node(o,s)
        # Validate live mapping (not a runtime test).
        build_asset(root,depsgraph,model=model)
    except Exception:
        for o,oldprops in saved:
            for k in (ID_KEY,NODE_KEY):
                if k in o:del o[k]
            for k,v in oldprops.items():o[k]=v
        if old is None:del root[ROOT_KEY]
        else:root[ROOT_KEY]=old
        raise
    return len(bodies)
