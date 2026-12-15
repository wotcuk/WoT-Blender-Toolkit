"""V11 unified authoring-to-TAG0 compiler, standalone R&D (not a Blender addon).
JSON semantic IDs, Havok-space coordinates, no source DATA, no implicit physics profiles.
One compatible reflected TYPE schema per asset; no unverified mixed type layouts.
"""
import json, copy, itertools, math
from pathlib import Path
import numpy as np
from . import WoT_Havok_Serializer_V1 as ser
from .native_mesh_model import Builder, make_model
from .native_primitive_model import append_primitive
from .native_compound_model import append_compound
from .native_external_model import append_external
from .native_body_model import append_system, append_body_flags, wrap_resources, world_mass, string
from .native_motion_model import bind_profiles, append_drag
from .native_fracture_materials import append_named_library, bind_parts
from .native_fracture_model import append_hierarchy, append_static_shape, append_mesh_info
from .native_destruction_model import append_world, append_scene, append_destruction
from .native_debris_model import append_context, attach_context
from .havok_io import havok_primitive_compiler as prim
from .havok_io.havok_convex_rebuild import rebuild_convex, planar_convex
from .havok_io.havok_geometry_compiler import compile_mesh
from .havok_io.havok_compound_compiler import instance_bounds
from .havok_io.havok_mass_compiler import solid,scale_mass
from .havok_io.havok_connection_codec import connection_fields, contact_frame
from .havok_io.havok_contact_geometry import planar_contact
from .havok_io.havok_fracture_compiler import rotation_matrix
from .havok_io.havok_rounded_convex import rounded_convex
from .havok_io.havok_rounded_mass import rounded_box, rounded_polygon_cylinder
BASE=Path(__file__).parent
KINDS={'Box','Cylinder','Sphere','Triangle','Convex','CompressedMesh','Compound','ExternalConvex','InternalConvex'}

def schemas():
    for f in ('physics_type_schema.json','compound_type_schema.json','compressed_mesh_type_schema.json','drag_type_schema.json','debris_type_schema.json'):
        yield f,json.loads((BASE/f).read_text())
    for name,s in json.loads((BASE/'primitive_type_schemas.json').read_text())['schemas'].items():yield name,s

def choose_schema(asset, *, with_report=False):
    required={'hknpPhysicsSystemData','HKBodyFlagsData','hkRootLevelContainer','hkMemoryResourceContainer','hkMemoryResourceHandle','hknpMaterial','hknpMotionProperties','char'}
    for s in asset['shapes'].values():
        k=s['kind']
        if k not in KINDS:raise ValueError('Unsupported Shape kind: '+str(k))
        required.add('hknp'+('CompressedMesh' if k in ('ExternalConvex','InternalConvex') else k)+'Shape')
        if k=='InternalConvex' and s.get('precision_policy')=='external':required.add('hknpConvexShape')
    if asset.get('drag_profiles') or any(x.get('auto_drag',False) for x in asset['bodies'].values()):required.add('hknpRefDragProperties')
    if asset.get('destruction'):
        required.update(('hkndDestructionSystemData','hkndHierarchy','hkndHierarchyInstance','hkndMaterialLibrary','hkndStaticShape','hknpPhysicsSceneData','hknpRefWorldCinfo','hkndTriangleSourceManager'))
        if any(o.get('connections') for o in asset['destruction']['owners'].values()):required.add('hkndConnection')
        if asset['destruction'].get('world_filter'):required.add('hknpConstraintCollisionFilter')
        if asset['destruction'].get('meshes'):required.add('hkndIntegrationUtil::MeshInfo')
        if any('bone_index' in p for o in asset['destruction']['owners'].values() for p in o.get('parts',[])):
            required.update(('hknpDestructionShapeName','hknpDestructionShapeUuid','hkndDestructibleMeshBinding','hkndDestructibleMeshBinding::BoneBinding'))
        if asset['destruction'].get('debris'):required.update(('hkndDynamicFractureContext','hkndDebrisFracture','hkndDebrisFracture::EmissionSource','hkndDebrisFractureInfo::DefaultEmissionInfo'))
    for spec in asset['shapes'].values():
        required.update(p['type'] for p in spec.get('imported_shape_properties',[]))
    for owner in asset.get('destruction',{}).get('owners',{}).values():
        required.update(p['type'] for part in owner.get('parts',[]) for p in part.get('imported_piece_properties',[]))
    if asset.get('pro_piece_metadata'):
        required.update(('hknpDestructionShapeProperties','hknpDestructionShapeName','hknpDestructionShapeUuid','hknpShapeMassProperties'))
    if any(x['motionType']==2 for x in asset['bodies'].values()) or any(s.get('shape_mass_cache') for s in asset['shapes'].values()):required.add('hknpShapeMassProperties')
    dynamic=any(x['kind']=='Compound' and x.get('dynamic',False) for x in asset['shapes'].values())
    if dynamic:required.add('hkcdDynamicTree::Codec32')
    known=list(schemas())
    def compatible(s):
        counts={k:0 for k in required}
        for t in s['types']:
            if t['name'] in counts and t.get('resolved_size'):counts[t['name']]+=1
        if not all(n==1 for n in counts.values()):return False
        if dynamic:
            try:
                b=Builder(s);t=b.type('hknpCompoundShape');b.fields(b.ref_type(t,'$.boundingVolumeData.aabbTree.nodes'))
            except (ValueError,ser.Unsupported,StopIteration):return False
        return True
    def result(name,s,log):return (name,s,log) if with_report else (name,s)
    for name,s in known:
        if asset.get('schema') in (None,name) and compatible(s):return result(name,s,[])
    if asset.get('allow_schema_extension',False):
        from .native_schema_extend import extend_for
        failures=[]
        for name,s in known:
            if asset.get('schema') not in (None,name):continue
            try:
                extended,log=extend_for(s,known,required)
                if not compatible(extended):raise ValueError('Required layout still missing')
                return result(name,extended,log)
            except (ValueError,KeyError,StopIteration) as e:failures.append(name+': '+str(e))
        raise ValueError('TYPE extension rejected: '+'; '.join(failures))
    raise ValueError('No single known compatible TYPE schema for these Shape/resource types; mixed variants not assumed safe')

def corners(box):return list(itertools.product(*zip(*box)))

def null_refs(b,tid,profile):
    for _,_,k,p,_ in b.fields(tid):
        if k.endswith('_ref') and p in profile and profile[p]!=0:raise ValueError('Native reference not allowed in authoring profile: '+p)

def compile_asset(asset, *, _shared_schema=None):
    """Input is JSON-compatible semantic values. Derived fields never read from input.
    Returns bytes + manifest. Failures have no external side effects.
    """
    primitive_report={}
    if _shared_schema is None:
        from .native_auto_primitive import optimize
        candidate,primitive_report=optimize(asset)
        if primitive_report:
            try:choose_schema(candidate,with_report=True)
            except ValueError:primitive_report={}
            else:asset=candidate
    asset=copy.deepcopy(asset);name,schema,schema_changes=(_shared_schema if _shared_schema is not None else choose_schema(asset,with_report=True));b=Builder(schema);m=b.m;specs=asset['shapes'];cache={};visiting=set();mass_cache={};shape_caches={};internal_conversions={}
    if not specs or not asset['bodies']:raise ValueError('Shapes and Bodies required')
    def build(sid):
        if sid in cache:return cache[sid]
        if sid in visiting:raise ValueError('Cyclic Shape instances: '+str(sid))
        if sid not in specs:raise ValueError('Unknown Shape: '+str(sid))
        visiting.add(sid);s=specs[sid];k=s['kind'];r=float(s.get('convex_radius',0));g=None;children=[]
        if not math.isfinite(r) or r<0:raise ValueError('Invalid radius')
        if k=='Box':g=prim.box(s['center'],s['half_extents'],s.get('axes'))
        elif k=='Cylinder':g=prim.cylinder(s['a'],s['b'],s['radius'],convex_radius=r)
        elif k=='Sphere':g=prim.sphere(s['center'],s['radius']);r=g['radius']
        elif k=='Triangle':g=prim.triangle(s['vertices'])
        elif k=='Convex':
            mode=s.get('mode','solid')
            if mode=='solid':
                if asset.get('use_polygon_hull',False):
                    from .havok_io.havok_polygon_hull import polygon_hull
                    g=polygon_hull(s['vertices'])
                else:g=rebuild_convex(s['vertices'])
            elif mode=='planar':g=planar_convex(s['vertices'],distance_tolerance=s['distance_tolerance'])
            elif mode=='points':g=prim.point_convex(s['vertices'])
            else:raise ValueError('Invalid Convex mode')
            if mode=='solid' and not asset.get('allow_experimental_convex_angles',False):raise ValueError('Convex minHalfAngle is experimental: explicit opt-in required')
        if g is not None:
            ref=append_primitive(m,k,g,max_penetration=s['max_penetration'],convex_radius=r,user_data=s.get('user_data',0),flags=s.get('flags'));verts=g['vertices'];keys=1
            if s.get('shape_mass_cache'):
                from .native_compound_model import attach_mass_property
                policy=s['shape_mass_cache']
                if policy=='geometry':
                    from .general_mass import geometry_mass
                    props=geometry_mass(k,g,s.get('density',1.),r,s.get('mass_thickness',.001))
                elif k=='Triangle' and isinstance(policy,dict):
                    from .havok_io.havok_triangle_mass import triangle_mass
                    props=triangle_mass(g['vertices'],s['density'],**policy)
                elif k in ('Box','Sphere','Cylinder'):
                    from .blender_primitive_import import cache_mass
                    if policy=='rounded' and not asset.get('allow_experimental_rounded_mass',False):raise ValueError('Rounded primitive cache requires opt-in')
                    props=cache_mass(k,g,r,s['density'],policy)
                elif k=='Convex' and g.get('point_only') and isinstance(policy,dict) and 'point_mass' in policy:
                    from .havok_io.havok_point_mass import point_mass
                    props=point_mass(g['vertices'],s['density'],r,policy)
                elif k=='Convex' and policy=='aabb':
                    from .native_external_model import external_aabb_mass
                    props=external_aabb_mass([dict(vertices=g['vertices'],radius=r)],s['density'])
                elif k=='Convex' and isinstance(policy,dict) and 'sum_parts' in policy:
                    if set(policy)-{'sum_parts','fixed_mass','weighting'}:raise ValueError('Invalid group cache policy')
                    parts=[]
                    for child in policy['sum_parts']:
                        sid2=child['shape'];build(sid2)
                        parts.append(dict(properties=mass(sid2),rotation=child['rotation'],translation=child['translation']))
                    props=world_mass(parts,mass=policy.get('fixed_mass'),weighting=policy.get('weighting','mass'))
                elif k=='Convex' and isinstance(policy,dict) and g.get('planar'):
                    from .havok_io.havok_planar_mass import planar_mass,planar_fan_mass
                    if set(policy)=={'planar_fan_thickness'}:
                        props=planar_fan_mass(g['vertices'],s['density'],policy['planar_fan_thickness'])
                    elif set(policy)=={'planar_thickness','multiplier'}:
                        props=planar_mass(g['vertices'],s['density'],policy['planar_thickness'],policy['multiplier'])
                    else:raise ValueError('Invalid planar cache policy')
                elif k=='Convex' and policy=='offset':
                    if not asset.get('allow_experimental_rounded_mass',False):raise ValueError('Offset mass cache requires opt-in')
                    from .havok_io.havok_offset_mass import offset_mass
                    props=offset_mass(g['vertices'],r,s['density'])
                elif k!='Convex' or policy not in ('core','rounded'):raise ValueError('Unsupported static Shape mass cache policy')
                elif policy=='rounded':
                    if not asset.get('allow_experimental_rounded_mass',False):raise ValueError('Rounded static cache requires opt-in')
                    props=rounded_convex(g['vertices'],g['polygons'],r,s['density'])
                else:props=prim.mass_from_geometry(k,g,s['density'])
                if s.get('cache_multiplier',1.)!=1.:props=dict(props,inertia=props['inertia']*s['cache_multiplier'])
                attach_mass_property(m,ref,props);shape_caches[sid]=props
        elif k=='CompressedMesh':
            if not s['vertices'] and not s['faces']:
                if s.get('tags') or s.get('interior') or s.get('shape_mass_cache'):raise ValueError('Empty mesh cannot have face metadata or mass')
                from .native_mesh_model import make_empty_mesh
                ref=make_empty_mesh(m,radius=r,user_data=s.get('user_data',0));g=dict(empty=True);verts=[];keys=0
            else:
                g=compile_mesh(s['vertices'],s['faces'],tags=s.get('tags'),interior=s.get('interior'),max_vertex_error=s.get('max_vertex_error',.001),allow_degenerate=s.get('allow_degenerate',False));_,ref,_=make_model(schema,g,model=m,radius=r,user_data=s.get('user_data',0));verts=corners(g['domain']);keys=g['numPrimitiveKeys']
                if s.get('shape_mass_cache')=='geometry':
                    from .general_mass import mesh_mass
                    from .native_compound_model import attach_mass_property
                    props=mesh_mass(s['vertices'],s['faces'],s['density'],s.get('mass_thickness',.001),policy=s.get('mesh_mass_policy','solid_or_surface'))
                    attach_mass_property(m,ref,props);shape_caches[sid]=props
        elif k=='InternalConvex':
            if not asset.get('allow_experimental_internal_convex',False):raise ValueError('Internal Convex codec is experimental: explicit opt-in required')
            if r:raise ValueError('Internal Convex uses per-part radii, not a Shape radius')
            from .havok_io.havok_convex_sections import experimental_internal_mesh,InternalPrecisionError
            parts=s['parts'];points=[p['vertices'] for p in parts];radii=[p.get('radius',0.) for p in parts];tags=[p.get('tag',65535) for p in parts]
            if any(set(p)-{'vertices','radius','tag','density','grid_domain'} for p in parts):raise ValueError('Unsupported Internal Convex part fields')
            policy=s.get('precision_policy','strict')
            if policy not in ('strict','external'):raise ValueError('Invalid Internal Convex precision policy')
            try:
                g=experimental_internal_mesh(points,radii,tags,max_vertex_error=s.get('max_vertex_error',.001),grid_domains=[p.get('grid_domain') for p in parts])
                _,ref,_=make_model(schema,g,model=m,user_data=s.get('user_data',0))
            except InternalPrecisionError:
                if policy!='external':raise
                # Explicit alternative native representation. One child per input
                # convex support set; no triangle approximation or vertex welding.
                # A separate default penetration value is required by external
                # hknpConvexShape; report it, never infer it from a file name.
                penetration=float(s.get('external_max_penetration',json.loads((BASE/'authoring_defaults.json').read_text())['max_penetration']))
                instances=[]
                for pp,rr,tag in zip(points,radii,tags):
                    pg=prim.point_convex(pp)
                    child=append_primitive(m,'Convex',pg,max_penetration=penetration,convex_radius=rr)
                    instances.append(dict(shape=child,vertices=pg['vertices'],radius=rr,shapeTag=tag))
                ref,_,g=append_external(m,instances,user_data=s.get('user_data',0))
                internal_conversions[sid]=dict(parts=len(parts),representation='ExternalConvex',max_penetration=penetration,reason='Internal coordinate precision',runtime_verified=False)
            verts=corners(g['domain']);keys=g['numPrimitiveKeys']
            if s.get('shape_mass_cache')=='geometry':
                from .havok_io.havok_internal_mass import internal_mass
                from .native_compound_model import attach_mass_property
                props=internal_mass(s,allow_rounded=asset.get('allow_experimental_rounded_mass',False));attach_mass_property(m,ref,props);shape_caches[sid]=props
        elif k in ('Compound','ExternalConvex'):
            if r:raise ValueError('Compound/ExternalConvex radius must be zero')
            instances=[];keys=0
            for item in s['instances']:
                if set(item)-{'shape','rotation','translation','scale','flags','shapeTag','destructionTag'}:raise ValueError('Unsupported instance input fields')
                ch=build(item['shape']);q={a:v for a,v in item.items() if a!='shape'};q.update(shape=ch['ref'],vertices=ch['vertices'],radius=ch['radius'],estimated_keys=ch['keys']);instances.append(q);children.append((item,ch));keys+=ch['keys']
            if not instances:raise ValueError('Empty compound/external Shape')
            if k=='Compound':
                ref,g=append_compound(m,instances,dynamic=s.get('dynamic',False),mutable=s.get('mutable',False),user_data=s.get('user_data',0),radius_policy=s.get('radius_policy','zero'));verts=corners(g['aabb'])
                if s.get('shape_mass_cache'):
                    from .native_compound_model import attach_mass_property
                    policy=s['shape_mass_cache']
                    if policy=='geometry':
                        parts=[dict(properties=mass(inst['shape']),rotation=inst.get('rotation',(0,0,0,1)),translation=inst.get('translation',(0,0,0))) for inst in s['instances']]
                        if any(tuple(inst.get('scale',(1,1,1)))!=(1,1,1) for inst in s['instances']):raise ValueError('Scaled Compound cache unsupported')
                    elif isinstance(policy,dict) and 'sum_parts' in policy:
                        # Collision instances and fracture mass topology can differ.
                        # Only logical semantic IDs, never source cache records.
                        if set(policy)-{'sum_parts','fixed_mass','weighting'}:raise ValueError('Invalid Compound group cache policy')
                        parts=[]
                        for inst in policy['sum_parts']:
                            child=inst['shape'];build(child)
                            parts.append(dict(properties=mass(child),rotation=inst['rotation'],translation=inst['translation']))
                    else:
                        if policy!='sum_children' and (not isinstance(policy,dict) or (set(policy) not in ({'fixed_mass'},{'fixed_mass','weighting'}) or policy.get('weighting','mass') not in ('mass','volume')) or not math.isfinite(policy['fixed_mass']) or policy['fixed_mass']<=0):raise ValueError('Invalid Compound cache policy')
                        parts=[]
                        for inst in s['instances']:
                            child=inst['shape']
                            if child not in shape_caches:raise ValueError('Compound cache needs all child mass caches')
                            props=shape_caches[child];scale=tuple(inst.get('scale',(1,1,1)))
                            if scale!=(1,1,1):raise ValueError('Scaled Compound cache unsupported')
                            parts.append(dict(properties=props,rotation=inst.get('rotation',(0,0,0,1)),translation=inst.get('translation',(0,0,0))))
                    props=world_mass(parts,mass=policy.get('fixed_mass') if isinstance(policy,dict) else None,weighting=policy.get('weighting','mass') if isinstance(policy,dict) else 'mass');attach_mass_property(m,ref,props);shape_caches[sid]=props
            else:
                ref,_,g=append_external(m,instances,user_data=s.get('user_data',0));verts=corners(g['domain']);keys=g['numPrimitiveKeys']
                if s.get('shape_mass_cache'):
                    from .native_compound_model import attach_mass_property
                    from .native_external_model import external_aabb_mass
                    policy=s['shape_mass_cache']
                    if policy=='geometry':
                        props=world_mass([dict(properties=mass(inst['shape']),rotation=inst.get('rotation',(0,0,0,1)),translation=inst.get('translation',(0,0,0))) for inst in s['instances']])
                    elif isinstance(policy,dict) and set(policy)=={'aabb_density'}:props=external_aabb_mass(instances,policy['aabb_density'])
                    else:raise ValueError('Invalid External cache policy')
                    attach_mass_property(m,ref,props);shape_caches[sid]=props
        else:raise ValueError('Unknown Shape kind')
        if s.get('imported_shape_properties'):
            from .native_imported_piece import attach_shape_properties
            attach_shape_properties(m,ref,s['imported_shape_properties'])
        out=dict(ref=ref,vertices=verts,radius=r,keys=keys,geometry=g,children=children);cache[sid]=out;visiting.remove(sid);return out
    def has_radius(sid):
        o=build(sid)
        return bool(o['radius']) or any(has_radius(i['shape']) for i,_ in o['children'])
    def mass(sid):
        if sid in mass_cache:return mass_cache[sid]
        s=specs[sid];o=build(sid);k=s['kind'];g=o['geometry'];r=o['radius']
        # An explicitly selected Shape mass convention is freshly computed in
        # build(). Reuse its moments, not the original native cache. Body mass
        # is normalized separately by world_mass/append_system.
        if sid in shape_caches:
            p=shape_caches[sid]
        elif k=='InternalConvex':
            if not asset.get('allow_experimental_internal_mass',False):raise ValueError('Internal Convex Dynamic Body mass policy is not verified; explicit opt-in required')
            from .havok_io.havok_internal_mass import internal_mass
            p=internal_mass(s,allow_rounded=asset.get('allow_experimental_rounded_mass',False))
        elif k in ('Compound','ExternalConvex'):
            if s.get('mass_policy')!='sum_nonoverlapping':raise ValueError('Dynamic compound requires explicit nonoverlapping mass policy')
            parts=[]
            for inst,_ in o['children']:
                scale=tuple(inst.get('scale',(1,1,1)));p=mass(inst['shape'])
                if scale!=(1,1,1):
                    if not asset.get('allow_experimental_scaled_mass',False):raise ValueError('Scaled compound mass experimental; opt in or bake scale into geometry')
                    if len(set(scale))!=1 and has_radius(inst['shape']):raise ValueError('Nonuniform scaling with collision radius is not verified; bake scale into geometry')
                    p=scale_mass(p,scale)
                parts.append(dict(properties=p,rotation=inst.get('rotation',(0,0,0,1)),translation=inst.get('translation',(0,0,0))))
            p=world_mass(parts)
        else:
            rho=s['density']
            if k=='CompressedMesh':
                if r and s.get('mesh_mass_policy')!='solid_or_hull':raise ValueError('Rounded mesh mass not supported')
                from .general_mass import mesh_mass
                p=mesh_mass(s['vertices'],s['faces'],rho,s.get('mass_thickness',.001),policy=s.get('mesh_mass_policy','solid'))
            elif k=='Sphere':p=prim.mass_from_geometry(k,g,rho)
            elif r and not (k=='Triangle' or g.get('point_only') or g.get('planar')):
                if not asset.get('allow_experimental_rounded_mass',False):raise ValueError('Rounded mass policy experimental: explicit opt-in required')
                if k=='Box':a=g['obb'];p=rounded_box([a[3],a[7],a[11]],r,rho,a[12:15],[a[0:3],a[4:7],a[8:11]])
                elif k=='Cylinder':p=rounded_polygon_cylinder(g['a'][:3],g['b'][:3],g['a'][3],r,rho)
                elif k=='Convex' and not g.get('planar') and not g.get('point_only'):p=rounded_convex(g['vertices'],g['polygons'],r,rho)
                else:raise ValueError('Unsupported rounded solid')
            elif k=='Triangle' or g.get('point_only') or g.get('planar'):
                if 'mass_thickness' not in s:raise ValueError('Surface/point mass requires explicit thickness or cache policy')
                from .general_mass import geometry_mass
                p=geometry_mass(k,g,rho,r,s.get('mass_thickness',.001))
            else:p=prim.mass_from_geometry(k,g,rho)
        if 'pro_fixed_mass' in s:
            target=float(s['pro_fixed_mass'])
            if not math.isfinite(target) or target<=0:raise ValueError('Invalid Part mass')
            p=copy.deepcopy(p);factor=target/float(p['mass']);p['mass']=target;p['inertia']=np.asarray(p['inertia'])*factor
        mass_cache[sid]=p;return p
    def drag_parts(sid):
        """Flatten solid convex cores into the Body frame; no source Drag data."""
        s=specs[sid];o=build(sid);kind=s['kind'];g=o['geometry']
        if kind in ('Compound','ExternalConvex'):
            result=[]
            for inst,_ in o['children']:
                scale=np.asarray(inst.get('scale',(1,1,1)),dtype=float)
                if scale.shape!=(3,) or not np.isfinite(scale).all() or np.any(scale<=0):raise ValueError('Automatic Drag requires positive scale')
                R=rotation_matrix(inst.get('rotation',(0,0,0,1)));t=np.asarray(inst.get('translation',(0,0,0)),dtype=float)
                for part in drag_parts(inst['shape']):
                    result.append(dict(vertices=((np.asarray(part['vertices'])*scale)@R.T+t).tolist(),polygons=part['polygons']))
            return result
        if kind=='Triangle' or (kind=='Convex' and g.get('planar')):
            f=list(range(len(g['vertices'])));return [dict(vertices=g['vertices'],polygons=[f,f[::-1]])]
        if kind not in ('Box','Cylinder','Convex') or not g.get('polygons') or g.get('point_only'):
            raise ValueError('Automatic Drag supports polygonal convex cores and surfaces only: '+sid)
        return [dict(vertices=g['vertices'],polygons=g['polygons'])]
    def contact_parts(sid):
        """Individual convex cores and margins, in the endpoint local frame."""
        s=specs[sid];o=build(sid);k=s['kind']
        if k in ('Compound','ExternalConvex'):
            result=[]
            for inst,_ in o['children']:
                R=rotation_matrix(inst.get('rotation',(0,0,0,1)));t=np.asarray(inst.get('translation',(0,0,0)),float)
                scale=np.asarray(inst.get('scale',(1,1,1)),float)
                for v,r in contact_parts(inst['shape']):
                    if r and not np.allclose(scale,scale[0]):raise ValueError('Nonuniform rounded contact instance')
                    result.append(((v*scale)@R.T+t,r*float(scale[0])))
            return result
        source=s.get('auto_primitive_contact_source')
        if source is not None:
            if asset.get('use_polygon_hull',False):
                from .havok_io.havok_polygon_hull import polygon_hull
                original=polygon_hull(source)
            else:original=rebuild_convex(source)
            return [(np.asarray(original['vertices'],float),0.)]
        if k not in ('Box','Cylinder','Convex') or o['geometry'].get('planar') or o['geometry'].get('point_only'):raise ValueError('Connection requires solid convex cores')
        return [(np.asarray(o['vertices'],float),o['radius'])]
    # Generate binding properties before the Body mass-cache clone, so that
    # it cannot lose the generated physical identity on direct shapes.
    bone_records={}
    d0=asset.get('destruction',{})
    if d0:
        from .native_bone_binding import bind_piece
        if asset.get('pro_piece_metadata'):
            from .native_pro_piece_metadata import prepare_mass_caches
            prepare_mass_caches(m,asset,build,mass)
        if d0.get('rigid_multi_bone',False):
            # Explicit experimental multi-slot mapping to the SAME rigid Piece.
            if len(d0['owners'])!=1 or len(asset['bodies'])!=1:raise ValueError('Multi-bone rigid requires one Body owner')
            oid,owner=next(iter(d0['owners'].items()));ps=owner['parts']
            if len(ps)!=1 or owner.get('connections'):raise ValueError('Multi-bone rigid cannot contain fracture links')
            p=ps[0];slots=p.get('bone_indices',[]);pair=(oid,p['id'])
            if len(slots)<2 or slots!=list(range(p['bone_count'])) or p['bone_index']!=0 or d0.get('meshes')!=[[pair]*len(slots)]:
                raise ValueError('Invalid multi-bone rigid palette')
            bone_records[pair]=bind_piece(m,oid,p['id'],build(p['shape'])['ref'],p)
        elif d0.get('shared_bone_palette',False):
            # One mesh palette may drive distinct independent Body owners.
            # Explicit opt-in; preserve existing dense per-owner validation otherwise.
            bones={(oid,p['id']):p for oid,o in d0['owners'].items() for p in o.get('parts',[]) if 'bone_index' in p}
            if len(d0.get('meshes',[]))!=1:raise ValueError('Expected one module bone palette')
            pairs=[tuple(pair) for pair in d0['meshes'][0]]
            if set(pairs)!=set(bones):raise ValueError('Incomplete shared bone palette')
            for pair,p in bones.items():
                slots=[i for i,x in enumerate(pairs) if x==pair]
                if p['bone_index']!=slots[0] or p['bone_count']!=len(pairs) or p.get('bone_indices',[p['bone_index']])!=slots:
                    raise ValueError('Invalid shared Bone Index palette')
                bone_records[pair]=bind_piece(m,pair[0],pair[1],build(p['shape'])['ref'],p)
        else:
            for oid,owner in d0['owners'].items():
                ps=[p for p in owner.get('parts',[]) if 'bone_index' in p]
                if not ps:continue
                n=len(ps)
                if any(p['bone_count']!=n for p in ps) or sorted(p['bone_index'] for p in ps)!=list(range(n)):
                    raise ValueError('Invalid dense Bone Index palette')
                expected=[(oid,p['id']) for p in sorted(ps,key=lambda p:p['bone_index'])]
                if sum([tuple(pair) for pair in mesh]==expected for mesh in d0.get('meshes',[]))!=1:
                    raise ValueError('BoneBinding and MeshInfo disagree')
                for p in ps:
                    bone_records[oid,p['id']]=bind_piece(m,oid,p['id'],build(p['shape'])['ref'],p)
    if d0 and asset.get('pro_piece_metadata'):
        from .native_pro_piece_metadata import complete_metadata
        complete_metadata(m,asset,build,bone_records)
    auto_drag_report={};auto_connection_report={}
    # Reject raw reference values; caller supplies logical profile/Shape IDs only.
    for typ,profiles in [('hknpMaterial',asset['materials']),('hknpMotionProperties',asset['motions'])]:
        for profile in profiles.values():
            # A logical material name is text, never a native ITEM number.
            label=profile.get('$.name') if typ=='hknpMaterial' else None
            if isinstance(label,str):profile['$.name']=0
            null_refs(b,b.type(typ),profile)
            if isinstance(label,str):profile['$.name']=string(b,label)
    drag={k:append_drag(m,v) for k,v in asset.get('drag_profiles',{}).items()};rows=[];flag_rows=[];body_ids=list(asset['bodies']);mass_report={}
    for bid,x in asset['bodies'].items():
        row={k:v for k,v in x.items() if k not in ('shape','drag','auto_drag','body_flags')};sid=x['shape'];row['name']=x.get('name',bid)
        if any(k in x for k in ('vertices','radius','mass_parts','materialId','motionPropertiesId','dragProperties')):raise ValueError('Derived/native Body fields not allowed')
        if sid is None:row.update(shape=0,allow_shapeless=True)
        else:
            o=build(sid);row.update(shape=o['ref'],vertices=o['vertices'],radius=o['radius'])
            if o['geometry'] is not None and o['geometry'].get('empty'):
                if row['motionType']!=0:raise ValueError('Empty mesh requires Static Body')
                row['empty_shape']=True
            if row['motionType']==2:
                p=mass(sid);row['mass_parts']=[dict(properties=p,rotation=[0,0,0,1],translation=[0,0,0])];q=world_mass(row['mass_parts'],mass=row.get('mass'));mass_report[bid]={k:np.asarray(v).tolist() for k,v in q.items()}
        if x.get('auto_drag',False):
            if x.get('drag') is not None:raise ValueError('Choose explicit or automatic Drag, not both')
            if not asset.get('allow_experimental_auto_drag',False):raise ValueError('Automatic Drag requires explicit opt-in')
            if sid is None:
                # Shape-less destruction body: use actual leaf Piece geometry in
                # hierarchy/body coordinates, not the collision proxy or old Drag.
                owners=[o for o in d0.get('owners',{}).values() if o['body']==bid and o.get('parts')]
                if not owners:raise ValueError('Automatic Drag requires an owned fracture hierarchy')
                leaves=[]
                for owner in owners:
                    parts=owner['parts'];parents={p.get('parent') for p in parts}
                    leaves.extend(p for p in parts if p['id'] not in parents and p.get('shape') is not None)
                if not leaves:raise ValueError('No shaped fracture leaves for Drag')
                mp=[];geometry=[]
                for p in leaves:
                    child=p['shape'];R=rotation_matrix(p['rotation']);t=np.asarray(p['translation'],float)
                    mp.append(dict(properties=mass(child),rotation=p['rotation'],translation=p['translation']))
                    for v in drag_parts(child):geometry.append(dict(vertices=(np.asarray(v['vertices'])@R.T+t).tolist(),polygons=v['polygons']))
                q=world_mass(mp,mass=row.get('mass') if row['motionType']==2 else None)
            else:
                if row['motionType']!=2:q=mass(sid)
                geometry=drag_parts(sid)
            import struct
            from .havok_io.havok_mass_compiler import pack_mass
            from .havok_io.havok_export_geometry import unpack_vector,decode_axes
            from .havok_io.havok_drag_profile import drag_profile
            # Use the same decoded mass frame as the native Shape mass cache.
            packed_mass=pack_mass(q,inertia_multiplier=row.get('inertia_multiplier',1.0) if row['motionType']==2 else 1.0)
            center,_=unpack_vector(packed_mass[:8]);axes=decode_axes(struct.unpack('<4H',packed_mass[16:24]))
            profile=drag_profile(geometry,axes,center)
            row['dragProperties']=append_drag(m,{k:profile[k] for k in ('centerAndOffset','angularEffectsAndArea','armUVs')})
            auto_drag_report[bid]=dict(fields=48,experimental=True,profile={k:profile[k] for k in ('centerAndOffset','angularEffectsAndArea','armUVs')})
        elif x.get('drag') is not None:row['dragProperties']=drag[x['drag']]
        rows.append(row);flag_rows.append(dict(x['body_flags'],name=row['name']))
    rows,ma,mo=bind_profiles(m,rows,asset['materials'],asset['motions']);system,bounds=append_system(m,rows,ma,mo,asset['solver'],system_name=asset.get('system_name'),allow_empty_bounds=bool(asset.get('destruction') and asset.get('allow_shapeless_system_bounds')),allow_duplicate_names=bool(asset.get('allow_imported_duplicate_body_names')));flags=append_body_flags(m,asset.get('body_flags_rows',flag_rows),bounds);resources=[('Collision Physics Data',system),('HKBodyFlagsData',flags)]
    d=asset.get('destruction')
    if d:
        library,ids=append_named_library(m,d['materials']);owners=[];owner_ids=[];hierarchies=[];hier_by_id={}
        for oid,o in d['owners'].items():
            owner_ids.append(oid);parts=[];t=None;hi=0
            for p in o.get('parts',[]):
                if 'properties' in p or 'materialId' in p:raise ValueError('Native piece references not allowed')
                q={k:v for k,v in p.items() if k not in ('shape','static_shape','bone_index','bone_count','bone_label','bone_indices','imported_piece_properties')}
                shape_ref=build(p['shape'])['ref'] if p['shape'] is not None else 0
                if 'imported_piece_properties' in p:
                    if 'bone_index' in p:raise ValueError('Conflicting imported and fresh bone properties')
                    from .native_imported_piece import piece_properties
                    q['properties']=piece_properties(m,p['imported_piece_properties'])
                if (oid,p['id']) in bone_records:
                    q['properties']=bone_records[oid,p['id']]
                if 'bone_index' in p:
                    q['userData']=0x04002001+p['bone_index']
                q['shape']=append_static_shape(m,shape_ref,**p['static_shape']) if shape_ref else 0
                if not shape_ref and p['static_shape'] is not None:raise ValueError('Shapeless Piece cannot have a StaticShape')
                parts.append(q)
            if parts:
                parts=bind_parts(parts,ids);by={p['id']:p for p in parts};connections=[]
                for c in o.get('connections',[]):
                    if 'physical_fields' in c:raise ValueError('Use semantic connection profile, not native fields')
                    transforms=[by[k] for k in c['pieces']]
                    auto=c.get('auto_physics')
                    if 'local_link' in c:
                        if auto is not None or c.get('auto_contact') or 'point' in c or 'frame' in c or 'profile' in c:raise ValueError('Choose local explicit link or automatic/common-plane connection')
                        link=c['local_link'];profile=link['profile']
                        fields=connection_fields(None,transforms,local_frames=link['frames'],**profile)
                        connections.append(dict(pieces=c['pieces'],local_pivots=link['pivots'],physical_fields=fields))
                        continue
                    if auto is not None:
                        if not asset.get('allow_experimental_auto_connection',False):raise ValueError('Automatic Connection physics requires explicit opt-in')
                        if not isinstance(auto,dict) or set(auto)-{'half_width','flags','user_data','use_core_hull','radius_band'} or 'flags' not in auto or 'profile' in c:raise ValueError('Invalid automatic Connection options or conflicting explicit profile')
                    pts=[];radii=[];endpoint_parts=[];centers=[];orig={p['id']:p for p in o['parts']}
                    if c.get('auto_contact',False) or auto is not None:
                        for pid,t in zip(c['pieces'],transforms):
                            sid=orig[pid]['shape'];R=rotation_matrix(t['rotation']);T=np.asarray(t['translation']);pieces=contact_parts(sid)
                            if c.get('auto_contact') and (len(pieces)!=1 or pieces[0][1]):raise ValueError('Automatic plane discovery requires one unrounded convex per endpoint; specify connection plane for compound')
                            if any(r for _,r in pieces) and not (auto and auto.get('use_core_hull') and not c.get('auto_contact')):raise ValueError('Rounded contact requires explicit core policy')
                            pts.append(pieces[0][0]@R.T+T);radii.append(pieces[0][1])
                            endpoint_parts.append([(v@R.T+T,r if auto and auto.get('radius_band') else 0.) for v,r in pieces])
                            if auto is not None and not c.get('auto_contact'):centers.append((np.asarray(mass(sid)['center'])@R.T+T).tolist())
                    if c.get('auto_contact',False):
                        if 'point' in c or 'frame' in c:raise ValueError('Choose automatic or explicit contact, not both')
                        contact=planar_contact(*pts,distance_tolerance=c.get('distance_tolerance',1e-5 if auto is None else 2*float(auto.get('half_width',.001))))
                        if contact is None:raise ValueError('No opposing planar contact area')
                        point,frame=contact['point'],contact_frame(contact)
                    else:point,frame=c['point'],c['frame']
                    if auto is not None:
                        from .havok_io.havok_connection_band_profile import band_profile
                        ea,eb=[d['materials'][orig[pid]['material']]['$.elasticity'] for pid in c['pieces']]
                        result=band_profile(*pts,point,frame,half_width=auto.get('half_width',.001),elasticity_a=ea,elasticity_b=eb,flags=auto['flags'],user_data=auto.get('user_data',0),radii=radii if auto.get('radius_band') else None,endpoint_parts=endpoint_parts if any(len(x)>1 for x in endpoint_parts) else None,centers=centers)
                        point,frame,profile=result['point'],result['frame'],result['profile']
                        auto_connection_report.setdefault(oid,[]).append(dict(pieces=c['pieces'],area=result['area'],stiffness=result['stiffness'],stored_area=result['stored_area'],stored_stiffness=result['stored_stiffness'],range_limited=result['range_limited'],half_width=result['half_width'],effective_widths=result['effective_widths'],experimental=True))
                    else:profile=c['profile']
                    fields=connection_fields(frame,transforms,**profile);connections.append(dict(pieces=c['pieces'],point=point,physical_fields=fields))
                hi,_,t=append_hierarchy(m,parts,connections,library)
            controller=o.get('controller',0)
            if type(controller) is not int or not 0<=controller<=255:raise ValueError('Controller must be a uint8 scalar')
            owner={k:v for k,v in o.items() if k not in ('parts','connections')};owner['instance']=hi;owner['controller']=controller;owners.append(owner);hierarchies.append(t);hier_by_id[oid]=t
        wt=b.type('hknpRefWorldCinfo');worldfields={('$.info'+k[1:] if not k.startswith('$.info.') else k):v for k,v in d['world'].items()};null_refs(b,wt,worldfields);
        if d.get('world_filter') is not None:
            from .native_world_filter import append_filter
            worldfields['$.info.collisionFilter']=append_filter(b,d['world_filter'])
        world=append_world(m,worldfields);scene=append_scene(m,system,world);ds=append_destruction(m,scene,library,owners,body_ids);resources=[('hkndDestructionSystemData',ds),('HKBodyFlagsData',flags)]
        if d.get('meshes'):
            meshes=[[(owner_ids.index(oid),pid) for oid,pid in mesh] for mesh in d['meshes']];resources.append(('MeshInfo',append_mesh_info(m,meshes,hierarchies)))
        for ctx in d.get('debris',[]):
            oid=ctx['owner'];ref=append_context(m,ds,owner_ids,oid,ctx['profile']);attach_context(m,ref,ctx['piece'],hier_by_id[oid]['index'])
    packed,mp=wrap_resources(m,[dict(name=asset['name'],resources=resources)]);raw=ser.encode(packed);decoded=ser.decode(raw)
    if ser.encode(decoded)!=raw or ser.audit(decoded)[2]:raise ValueError('Native round-trip validation failed')
    from .native_reference_validate import validate_references
    reference_count=validate_references(decoded)
    internal_audits={}
    for sid,o in cache.items():
        if specs[sid]['kind']!='InternalConvex':continue
        if sid in internal_conversions:
            from .blender_convex_sections import source_sections
            from scipy.spatial import cKDTree
            decoded_sections=list(source_sections(raw,shape_ids={mp[o['ref']]}));parts=specs[sid]['parts']
            if len(decoded_sections)!=1 or decoded_sections[0]['kind']!='ExternalConvex':raise ValueError('Converted section type mismatch')
            result=sorted(decoded_sections[0]['parts'],key=lambda x:x['instance']);err=0.
            if len(result)!=len(parts):raise ValueError('Converted section part count mismatch')
            for part,dst in zip(parts,result):
                if part.get('tag',65535)!=dst['tag'] or not math.isclose(part.get('radius',0.),dst['radius'],rel_tol=1e-6,abs_tol=1e-8) or dst['flags']!=64 or len(part['vertices'])!=len(dst['vertices']):raise ValueError('Converted section metadata mismatch')
                pp=np.asarray(part['vertices']);qq=np.asarray(dst['vertices']);err=max(err,float(cKDTree(pp).query(qq)[0].max()),float(cKDTree(qq).query(pp)[0].max()))
            if err>specs[sid].get('max_vertex_error',.001):raise ValueError('Converted section exceeds vertex error')
            internal_conversions[sid]['max_vertex_error']=err
            continue
        from .havok_io.havok_internal_audit import audit_internal
        from .havok_io.havok_stage6_codec import MeshReader
        reader=MeshReader(raw);rec=m['records'][o['ref']];data_col=next(i for i,f in enumerate(b.fields(rec['type'])) if f[3]=='$.data');data_ref=mp[rec['columns'][data_col][0]];shape=next(a for it in reader.items[1:] if it['type']=='hknpCompressedMeshShape' for a in reader.read(it['index']) if reader.ref(a,'data')==data_ref);mesh=next(v for v in reader.meshes() if v['data_item']==data_ref);g=o['geometry'];s=specs[sid];parts=s['parts'];expected={(i,j):(parts[k]['vertices'],parts[k].get('radius',0.),parts[k].get('tag',65535)) for i,group in enumerate(g['groups']) for j,k in enumerate(group)}
        audit=audit_internal(reader,mesh,shape,strict=True,expected=expected,tolerance=s.get('max_vertex_error',.001));internal_audits[sid]=dict(parts=len(audit),sections=len(g['sections']),max_vertex_error=max(v['vertex_error'] for v in audit),max_radius_error=max(v['radius_error'] for v in audit))
    return raw,dict(auto_primitives=primitive_report,auto_drag=auto_drag_report,auto_connections=auto_connection_report,internal_audits=internal_audits,internal_conversions=internal_conversions,schema=name,schema_changes=schema_changes,reference_count=reference_count,items=len(packed['records']),bytes=len(raw),body_count=len(rows),shape_count=len(cache),mass=mass_report,body_order=body_ids,destruction=bool(d),runtime_verified=False)

if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser();p.add_argument('input');p.add_argument('output');args=p.parse_args();raw,report=compile_asset(json.loads(Path(args.input).read_text()));Path(args.output).write_bytes(raw);print(json.dumps(report,indent=2))
