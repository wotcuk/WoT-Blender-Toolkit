"""V41: live Convex Piece geometry -> semantic compiler inputs.
Only source-supported convex hull groups or shapeless groups. Unsupported cases
fail closed. No raw DATA copied; this is an owner adapter, not full file routing.
"""
import copy,json
import numpy as np
from scipy.spatial import ConvexHull
from . import blender_topology as top, blender_destruction_import as di, blender_rigid_import as ri
from .blender_mesh_input import extract_objects
from .native_motion_model import row_values as val
from .havok_io.havok_fracture_compiler import rotation_matrix,topology
from .native_imported_piece import KINDS

def rows(m,i):return [val(m,i,j) for j in range(m['records'][i]['count'])] if i else []
def typ(m,i):return m['types'][m['records'][i]['type']]['name']
def vertices(m,sid):return [[v['$.'+k] for k in 'xyz'] for v in rows(m,val(m,sid)['$.hull.vertices'])]
def property_spec(m,i):
    t=typ(m,i);v=val(m,i)
    if t not in KINDS:raise ValueError('Unsupported property '+t)
    p=dict(type=t,fields=v)
    if t=='hknpDestructionShapeName':p['name']=ri.string(m,v.pop('$.string'))
    if t=='hkndDestructibleMeshBinding':p['bindings']=rows(m,v.pop('$.boneBindings'))
    return p

def hull_equal(a,b,tol=2e-5):
    a,b=np.asarray(a),np.asarray(b);ha,hb=ConvexHull(a),ConvexHull(b)
    return max(np.max(a@hb.equations[:,:3].T+hb.equations[:,3]),np.max(b@ha.equations[:,:3].T+ha.equations[:,3]))<=tol

def independent_group(model,owner,pid):
    """An authored group hull is independent when child geometry cannot explain it.
    Materialize the actual native hull as an editable mesh, not cached vertices."""
    source={p['id']:p for p in owner['parts']};p=source[pid];children=[k for k,x in source.items() if x['parent']==pid]
    if not children or p['shape_type']!='hknpConvexShape':return False
    def points_in(k,parent):
        a,b=source[k],source[parent]
        if a['shape_source'] and a['shape_type'] in ('hknpConvexShape','hknpBoxShape','hknpSphereShape','hknpCylinderShape','hknpTriangleShape'):
            pts=np.asarray(vertices(model,a['shape_source']))
        elif a['shape_source']:raise ValueError('Nonprimitive group child')
        else:
            pts=np.concatenate([points_in(j,k) for j,x in source.items() if x['parent']==k])
        return (pts@rotation_matrix(a['rotation']).T+np.asarray(a['translation'])-np.asarray(b['translation']))@rotation_matrix(b['rotation'])
    try:return not hull_equal(np.concatenate([points_in(k,pid) for k in children]),vertices(model,p['shape_source']))
    except (ValueError,RuntimeError):return True


def legacy_convex_spec(m,sid,group_policy=None):
    v=val(m,sid);props=[];cache=None
    if [v[k] for k in ('$.type','$.dispatchType','$.numShapeKeyBits')]!=[0,2,0]:raise ValueError('Unsupported imported Convex variant')
    spec=dict(kind='Convex',mode='solid',density=1.,flags=v['$.flags'],user_data=v['$.userData'],convex_radius=v['$.convexRadius'],max_penetration=v['$.maxAllowedPenetration'])
    for x in rows(m,v['$.properties.properties']):
        ref=x['$.object'];t=typ(m,ref)
        if t=='hknpShapeMassProperties':
            if cache is not None:raise ValueError('Duplicate mass cache')
            cache=val(m,ref)
        else:props.append(property_spec(m,ref))
    if props:spec['imported_shape_properties']=props
    pts=np.asarray(vertices(m,sid));tol=max(np.ptp(pts,axis=0).max()*3e-6,1e-7)
    sv=np.linalg.svd(pts-pts.mean(axis=0),compute_uv=False)
    if v['$.flags']==1 and not v['$.hull.faces']:
        spec['mode']='points'
    elif v['$.flags']==67 and not spec['convex_radius'] and len(sv)==3 and sv[-1]<=tol:
        spec.update(mode='planar',distance_tolerance=tol)
    if cache and group_policy is not None:
        if spec['mode']!='solid':raise ValueError('Group sum cache requires solid hull')
        spec['shape_mass_cache']=group_policy;return spec
    if cache and spec['mode']=='planar':
        from .havok_io.havok_planar_mass import planar_mass,planar_fan_mass
        from .native_external_model import external_aabb_mass
        target,step=source_mass(m,sid);rho=target['mass']/target['volume']
        def matches(q):
            return abs(q['volume']/target['volume']-1)<=.01 and np.linalg.norm(q['inertia']-target['inertia'])/max(np.linalg.norm(target['inertia']),1e-30)<=.015 and np.max(abs(q['center']-target['center']))<=max(step*4,1e-4)
        q=planar_mass(pts,rho,.0075,7/6)
        if matches(q):
            spec.update(density=rho,shape_mass_cache={'planar_thickness':.0075,'multiplier':7/6});return spec
        for thickness in (.0075,.001,.002,.005,.01,.0001):
            q=planar_fan_mass(pts,rho,thickness)
            if matches(q):
                spec.update(density=rho,shape_mass_cache={'planar_fan_thickness':thickness});return spec
        try:
            q=external_aabb_mass([dict(vertices=pts,radius=0)],rho)
            for f in (1.,2/3):
                if matches(dict(q,inertia=q['inertia']*f)):
                    spec.update(density=rho,shape_mass_cache='aabb',cache_multiplier=f);return spec
        except ValueError:pass
        raise ValueError('Unverified planar Convex mass convention')
    if cache and spec['mode']=='points':
        from .havok_io.havok_point_mass import select_policy
        target,step=source_mass(m,sid)
        if min(target['mass'],target['volume'])<=0:raise ValueError('Invalid point Convex cache')
        rho=target['mass']/target['volume'];policy,f,_=select_policy(pts,rho,spec['convex_radius'],target,step)
        spec.update(density=rho,shape_mass_cache=policy,cache_multiplier=f);return spec
    if cache:
        from .havok_io.havok_polygon_hull import polygon_hull
        from .havok_io.havok_primitive_compiler import mass_from_geometry
        from .havok_io.havok_rounded_convex import rounded_convex
        from .havok_io.havok_export_geometry import unpack_vector,decode_axes
        import struct
        pre='$.compressedMassProperties.';mass=cache[pre+'mass'];volume=cache[pre+'volume'];rho=mass/volume
        if min(mass,volume)<=0 or not np.isfinite(rho):raise ValueError('Invalid Convex cache')
        from .native_external_model import external_aabb_mass
        try:aabb=external_aabb_mass([dict(vertices=pts,radius=spec['convex_radius'])],rho)
        except ValueError:aabb=None
        target,step=source_mass(m,sid)
        if aabb is not None and abs(aabb['volume']/volume-1)<=.01 and np.linalg.norm(aabb['inertia']-target['inertia'])/max(np.linalg.norm(target['inertia']),1e-30)<=.015 and np.max(abs(aabb['center']-target['center']))<=max(step*4,1e-4):
            spec.update(density=rho,shape_mass_cache='aabb');return spec
        # A subset of imported Convex caches use ordinary homogeneous AABB
        # inertia rather than the 1.5x external-shape convention.
        if aabb is not None and abs(aabb['volume']/volume-1)<=.01 and np.linalg.norm(aabb['inertia']*(2/3)-target['inertia'])/max(np.linalg.norm(target['inertia']),1e-30)<=.015 and np.max(abs(aabb['center']-target['center']))<=max(step*4,1e-4):
            spec.update(density=rho,shape_mass_cache='aabb',cache_multiplier=2/3);return spec
        g=polygon_hull(vertices(m,sid));q=mass_from_geometry('Convex',g,rho);candidates=[('core',q)]
        if spec['convex_radius']:
            try:candidates.append(('rounded',rounded_convex(g['vertices'],g['polygons'],spec['convex_radius'],rho,expected_volume=volume)))
            except ValueError:pass
            from .havok_io.havok_offset_mass import offset_mass
            try:
                off=offset_mass(pts,spec['convex_radius'],rho)
                if np.max(abs(off['center']-target['center']))<=max(step*4,1e-4):candidates.append(('offset',off))
            except ValueError:pass
        def packed(k):return struct.pack('<4H',*(int(cache[pre+k+'[%d]'%j])&65535 for j in range(4)))
        iv,_=unpack_vector(packed('inertia.values'));R=decode_axes(struct.unpack('<4H',packed('majorAxisSpace')));J=R@np.diag(iv)@R.T
        error,policy,f=min((max(abs(q['volume']/volume-1),np.linalg.norm(q['inertia']*f-J)/max(np.linalg.norm(J),1e-30)),policy,f) for policy,q in candidates for f in (1.,1.5))
        if error>.015:raise ValueError('Unverified Piece mass convention')
        spec.update(density=rho,shape_mass_cache=policy,cache_multiplier=f)
    return spec

def convex_spec(m,sid,group_policy=None):
    from .general_mass import imported_density
    v=val(m,sid)
    if [v[k] for k in ('$.type','$.dispatchType','$.numShapeKeyBits')]!=[0,2,0]:raise ValueError('Unsupported imported Convex variant')
    spec=dict(kind='Convex',mode='solid',density=1.,flags=v['$.flags'],user_data=v['$.userData'],convex_radius=v['$.convexRadius'],max_penetration=v['$.maxAllowedPenetration'])
    pts=np.asarray(vertices(m,sid));tol=max(np.ptp(pts,axis=0).max()*3e-6,1e-7)
    rank=np.linalg.matrix_rank(pts-pts.mean(0),tol=tol)
    if not v['$.hull.faces']:spec['mode']='points'
    elif rank==2:spec.update(mode='planar',distance_tolerance=tol)
    elif rank<2:
        exact_rank=np.linalg.matrix_rank(pts-pts.mean(0))
        if exact_rank==3:spec['mode']='solid'
        elif exact_rank==2:spec.update(mode='planar',distance_tolerance=tol)
        else:raise ValueError('Degenerate faced Convex')
    props=[property_spec(m,x['$.object']) for x in rows(m,v['$.properties.properties']) if typ(m,x['$.object'])!='hknpShapeMassProperties']
    if props:spec['imported_shape_properties']=props
    rho=imported_density(m,sid)
    if spec['mode']!='solid':spec['mass_thickness']=.001
    if rho is not None:spec.update(density=rho,shape_mass_cache=group_policy if group_policy is not None else 'geometry')
    return spec

def source_mass(m,sid):
    import struct
    from .havok_io.havok_export_geometry import unpack_vector,decode_axes
    v=val(m,sid);cc=[val(m,x['$.object']) for x in rows(m,v['$.properties.properties']) if typ(m,x['$.object'])=='hknpShapeMassProperties']
    if len(cc)!=1:raise ValueError('Missing or duplicate Piece mass cache')
    c=cc[0];pre='$.compressedMassProperties.'
    def packed(k):return struct.pack('<4H',*(int(c[pre+k+'[%d]'%j])&65535 for j in range(4)))
    center,step=unpack_vector(packed('centerOfMass.values'));iv,_=unpack_vector(packed('inertia.values'));R=decode_axes(struct.unpack('<4H',packed('majorAxisSpace')))
    return dict(mass=c[pre+'mass'],volume=c[pre+'volume'],center=center,inertia=R@np.diag(iv)@R.T),step


def group_cache_policy(model,pid,source,parts,children):
    """Select sum-of-child mass cache only when validated against original group."""
    from scipy.spatial.transform import Rotation
    from .native_body_model import world_mass
    def relative(a,b):
        R=rotation_matrix(b['rotation']);return Rotation.from_matrix(R.T@rotation_matrix(a['rotation'])).as_quat().tolist(),(R.T@(np.asarray(a['translation'])-np.asarray(b['translation']))).tolist()
    # The logical fracture hierarchy is the authority for group mass.
    if not children or any(not parts[k].get('shape') for k in children):return None
    live=[]
    for k in children:
        rot,tr=relative(parts[k],parts[pid]);live.append(dict(shape=parts[k]['shape'],rotation=rot,translation=tr))
    return {'sum_parts':live}


def compound_group(m,pid,source,parts,children,shapes,livepoints):
    from scipy.spatial.transform import Rotation
    from .native_body_model import world_mass
    p=source[pid];sid=p['shape_source'];v=val(m,sid)
    for k,x in {'$.type':12,'$.dispatchType':3,'$.flags':4,'$.shapeTagCodecInfo':4294967295,'$.instances.firstFree':-1,'$.instanceVelocities':0}.items():
        if v[k]!=x:raise ValueError('Unsupported group Compound field '+k)
    mode=v['$.boundingVolumeData.type'];aa=rows(m,v['$.instances.elements'])
    if mode not in (1,2) or v['$.isMutable'] and mode!=1 or len(aa)!=v['$.instances.numAllocated'] or len(aa)!=len(children):raise ValueError('Unsupported group Compound layout')
    available=set(children);instances=[];mass_parts=[]
    def relative(a,b):
        R=rotation_matrix(b['rotation']);return R.T@rotation_matrix(a['rotation']),R.T@(np.asarray(a['translation'])-np.asarray(b['translation']))
    for j,a in enumerate(aa):
        ref=a['$.shape'];rot=[a['$.rotation[%d]'%i] for i in range(4)];tr=[a['$.translation.'+k] for k in 'xyz'];scale=[a['$.scale.'+k] for k in 'xyz']
        if typ(m,ref) not in ('hknpConvexShape','hknpTriangleShape') or scale!=[1,1,1] or a['$.flags'] not in (64,66,70):raise ValueError('Unsupported group Compound instance')
        vv=np.asarray(vertices(m,ref));matches=[]
        for k in sorted(available):
            ch=source[k]
            if ch['shape_type']!=typ(m,ref):continue
            R,T=relative(ch,p)
            if not np.allclose(R,rotation_matrix(rot),atol=1e-6) or not np.allclose(T,tr,atol=1e-6):continue
            if not np.isclose(val(m,ch['shape_source'])['$.convexRadius'],val(m,ref)['$.convexRadius'],atol=1e-8):continue
            if typ(m,ref)=='hknpTriangleShape':
                other=np.asarray(vertices(m,ch['shape_source']));equal=vv.shape==other.shape and np.max(np.min(np.linalg.norm(vv[:,None,:]-other[None,:,:],axis=2),axis=1))<=2e-5 and np.max(np.min(np.linalg.norm(other[:,None,:]-vv[None,:,:],axis=2),axis=1))<=2e-5
            else:equal=hull_equal(vv,vertices(m,ch['shape_source']))
            if equal:matches.append(k)
        if len(matches)!=1:raise ValueError('Unresolved group Compound instance geometry')
        k=matches[0];available.remove(k);key='group_instance:'+pid+':'+str(j)
        if typ(m,ref)=='hknpTriangleShape':
            v2=val(m,ref);spec=dict(kind='Triangle',density=1.,flags=v2['$.flags'],user_data=v2['$.userData'],convex_radius=v2['$.convexRadius'],max_penetration=v2['$.maxAllowedPenetration']);spec.update(ri.triangle_cache_template(m,ref))
        else:spec=convex_spec(m,ref)
        spec['vertices']=livepoints[k].tolist();shapes[key]=spec
        R,T=relative(parts[k],parts[pid]);newrot=Rotation.from_matrix(R).as_quat().tolist();newtr=T.tolist()
        if spec.get('imported_shape_properties') and (not np.allclose(R,rotation_matrix(rot),atol=1e-6) or not np.allclose(T,tr,atol=1e-6)):raise ValueError('Edited group instance placement not migrated')
        if np.allclose(R,np.eye(3),atol=1e-10) and np.allclose(T,0,atol=1e-10):newrot=[0,0,0,1];newtr=[0,0,0]
        from .native_compound_model import rigid_instance_fields,validate_source_rigid_instance
        fields=rigid_instance_fields(newrot,newtr,validate_source_rigid_instance(a))
        instances.append(dict(shape=key,scale=scale,shapeTag=a['$.shapeTag'],destructionTag=a['$.destructionTag'],**fields))

    policy=group_cache_policy(m,pid,source,parts,children) or 'geometry'
    props=[property_spec(m,x['$.object']) for x in rows(m,v['$.properties.properties']) if typ(m,x['$.object'])!='hknpShapeMassProperties']
    from .native_compound_model import source_radius_policy
    return dict(kind='Compound',instances=instances,dynamic=mode==1,mutable=bool(v['$.isMutable']),user_data=v['$.userData'],radius_policy=source_radius_policy(m,sid),shape_mass_cache=policy,imported_shape_properties=props)


def leaf_shape(model,sid,node,frame,key,shapes,depsgraph):
    """Rebuild an independently authored Compound Piece from its existing INSTANCE tree.
    Rigid local transforms and explicit native instance tags; no cached geometry.
    """
    t=typ(model,sid);v=val(model,sid)
    if t=='hknpCompoundShape':
        for k,x in {'$.type':12,'$.dispatchType':3,'$.flags':4,'$.shapeTagCodecInfo':4294967295,'$.instances.firstFree':-1,'$.instanceVelocities':0}.items():
            if v[k]!=x:raise ValueError('Unsupported leaf Compound field '+k)
        mode=v['$.boundingVolumeData.type'];aa=rows(model,v['$.instances.elements']);children=list(node.children)
        if mode not in (1,2) or v['$.isMutable'] and mode!=1 or len(aa)!=v['$.instances.numAllocated'] or len(aa)!=len(children) or not aa:raise ValueError('Unsupported leaf Compound layout')
        by={json.loads(c['hk_editor_record'])['instance_index']:c for c in children if c.get('hk_editor_kind')=='INSTANCE'}
        if set(by)!=set(range(len(aa))):raise ValueError('Missing leaf Compound instances')
        instances=[];pp=[];source_mass_parts=[]
        for j,a in enumerate(aa):
            c=by[j];cr=json.loads(c['hk_editor_record']);child=a['$.shape'];childkey=key+':instance:'+str(j)
            if cr['parent_shape']!=sid or cr['shape']!=child or a['$.flags'] not in (64,66,70) or [a['$.scale.'+k] for k in 'xyz']!=[1,1,1]:raise ValueError('Unsupported leaf Compound instance')
            cf=c.evaluated_get(depsgraph).matrix_world;pos,rot=top._rigid(top._matrix(frame.inverted()@cf));pos=np.asarray(pos);rot=np.asarray(rot)
            pv=leaf_shape(model,child,c,cf,childkey,shapes,depsgraph);pp.append(pv@rotation_matrix(rot).T+pos)
            oldr=[a['$.rotation[%d]'%i] for i in range(4)];oldt=[a['$.translation.'+k] for k in 'xyz']
            if shapes[childkey].get('imported_shape_properties') and (not np.allclose(pos,oldt,atol=1e-6) or not np.allclose(rotation_matrix(rot),rotation_matrix(oldr),atol=1e-6)):raise ValueError('Edited leaf instance property placement')
            if np.allclose(rotation_matrix(rot),np.eye(3),atol=1e-10) and np.allclose(pos,0,atol=1e-10):rot=np.array([0,0,0,1]);pos=np.zeros(3)
            from .native_compound_model import rigid_instance_fields,validate_source_rigid_instance
            fields=rigid_instance_fields(rot,pos,validate_source_rigid_instance(a))
            instances.append(dict(shape=childkey,shapeTag=a['$.shapeTag'],destructionTag=a['$.destructionTag'],**fields))
        from .native_compound_model import source_radius_policy
        spec=dict(kind='Compound',instances=instances,dynamic=mode==1,mutable=bool(v['$.isMutable']),user_data=v['$.userData'],radius_policy=source_radius_policy(model,sid))
        refs=[x['$.object'] for x in rows(model,v['$.properties.properties'])];props=[property_spec(model,x) for x in refs if typ(model,x)!='hknpShapeMassProperties']
        if props:spec['imported_shape_properties']=props
        if any(typ(model,x)=='hknpShapeMassProperties' for x in refs):
            try:spec['shape_mass_cache']=ri.compound_cache_check(model,sid)
            except ValueError:
                from .native_body_model import world_mass
                target,step=source_mass(model,sid)
                for a in aa:
                    source_mass_parts.append(dict(properties=source_mass(model,a['$.shape'])[0],rotation=[a['$.rotation[%d]'%i] for i in range(4)],translation=[a['$.translation.'+k] for k in 'xyz']))
                q=world_mass(source_mass_parts,mass=target['mass'])
                if abs(q['volume']/target['volume']-1)>.01 or np.linalg.norm(q['inertia']-target['inertia'])/max(np.linalg.norm(target['inertia']),1e-30)>.015 or np.max(abs(q['center']-target['center']))>max(step*4,1e-4):raise
                spec['shape_mass_cache']={'fixed_mass':target['mass']}
        shapes[key]=spec;return np.concatenate(pp)
    children=list(node.children)
    if len(children)!=1 or children[0].get('hk_editor_kind')!='CONVEX':raise ValueError('Missing leaf Compound primitive preview')
    ob=children[0]
    if ob.mode!='OBJECT' or ob.children or json.loads(ob['hk_editor_record'])['shape']!=sid:raise ValueError('Invalid leaf Compound primitive preview')
    geo=extract_objects([ob],frame,depsgraph,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0);pts=np.asarray(geo['vertices'])
    if ob.get('hk_v63_edit_as_convex') and t in ('hknpBoxShape','hknpCylinderShape','hknpTriangleShape','hknpConvexShape'):
        from ..havok_mesh_edit_policy import convex_promotion
        if t=='hknpTriangleShape':
            base=dict(kind='Triangle',density=1.,convex_radius=v['$.convexRadius'],max_penetration=v['$.maxAllowedPenetration'],user_data=v['$.userData']);base.update(ri.triangle_cache_template(model,sid))
        elif t=='hknpConvexShape':base=convex_spec(model,sid)
        else:
            from .blender_primitive_import import template
            base=template(model,sid)
        spec=convex_promotion(base,pts)
    elif t=='hknpConvexShape':
        from ..havok_mesh_edit_policy import adapt_convex
        spec=adapt_convex(convex_spec(model,sid),pts.tolist())
    elif t=='hknpTriangleShape':
        if len(pts)!=3 or len(geo['faces'])!=1:raise ValueError('Invalid leaf Triangle')
        spec=dict(kind='Triangle',vertices=pts[list(geo['faces'][0])].tolist(),density=1.,flags=v['$.flags'],user_data=v['$.userData'],convex_radius=v['$.convexRadius'],max_penetration=v['$.maxAllowedPenetration']);spec.update(ri.triangle_cache_template(model,sid))
    else:
        from .blender_primitive_import import KINDS,template,fit
        if t not in KINDS:raise ValueError('Unsupported leaf Compound child '+t)
        L=top._matrix(frame.inverted()@ob.evaluated_get(depsgraph).matrix_world)[:3,:3];spec=fit(template(model,sid),pts,top.BASIS@L@top.BASIS.T)
    from ..havok_collision_overrides import apply_shape
    shapes[key]=apply_shape(ob,spec);return pts

def source_connection_options(model, connection, parts):
    """Use explicit geometric settings only, never fit source physics caches.

    Source shapes supply collision margins (geometry metadata), not target
    area, stiffness or inertia. The band is an authoring tolerance, independent
    of reference file identity or the source coefficients.
    """
    base=float(connection['auto_physics']['half_width'])
    radii=[]
    for pid in connection['pieces']:
        p=parts[pid]
        if p['shape_type'] not in ('hknpBoxShape','hknpConvexShape','hknpCylinderShape','hknpCompoundShape'):
            raise ValueError('Connection needs supported solid convex endpoints')
        r=float(val(model,p['shape_source'])['$.convexRadius'])
        if not np.isfinite(r) or r<0:raise ValueError('Invalid collision radius')
        radii.append(r)
    return {'half_width':base,'radius_band':any(r>0 for r in radii) or any(parts[p]['shape_type']=='hknpCompoundShape' for p in connection['pieces'])}


def source_connection_band(model, connection, parts):
    return 'radius' if source_connection_options(model,connection,parts).get('radius_band') else 'core'


def owner_asset(root,model,owner,*,depsgraph=None,palette=None,defer_palette=False):
    """Read actual evaluated meshes and current ownership; return fresh shape specs
    and a logical owner ready for compile_asset. Existing imported nodes only.
    """
    obs=top.descendants(root);bykey={};parents={c.as_pointer():p for p in [root]+obs for c in p.children}
    for ob in obs:
        if ob.get('hk_editor_kind') in ('BODY','PIECE'):
            r=json.loads(ob['hk_editor_record']);k=(ob['hk_editor_kind'],r['item'],r['element'])
            if k in bykey:raise ValueError('Duplicate source node')
            bykey[k]=ob
    if owner['body_source'] is None:raise ValueError('Unowned hierarchy not migrated')
    body=bykey['BODY',*owner['body_source']];bodyframe=body.evaluated_get(depsgraph).matrix_world;source={p['id']:p for p in owner['parts']}
    objects={p['id']:bykey['PIECE',*p['source']] for p in owner['parts']};objids={ob.as_pointer():k for k,ob in objects.items()};parts={};shapes={};sourcepoints={};livepoints={}
    for pid,p in source.items():
        ob=objects[pid];parent=parents.get(ob.as_pointer());parentid=objids.get(parent.as_pointer()) if parent is not None else None
        if parentid is None and parent is not body:raise ValueError('Piece moved outside owner')
        frame=ob.evaluated_get(depsgraph).matrix_world;pos,rot=top._rigid(top._matrix(bodyframe.inverted()@frame))
        q={k:copy.deepcopy(p[k]) for k in ('id','proxy','nextDriven','material','static_shape','userData','lodMask','translationW')};q.update(parent=parentid,rotation=rot,translation=pos,shape='piece:'+pid if p['shape_source'] else None)
        pp=val(model,*p['source']);q['imported_piece_properties']=[dict(property_spec(model,x['$.object']),key=x['$.key']) for x in rows(model,pp['$.properties.entries']) if typ(model,x['$.object'])!='hkndDynamicFractureContext']
        parts[pid]=q
    topology(list(parts.values()),owner['connections'])
    def walk(pid):
        p=source[pid];q=parts[pid];ob=objects[pid];frame=ob.evaluated_get(depsgraph).matrix_world;children=[k for k,x in parts.items() if x['parent']==pid]
        child_obs=[c for c in ob.children if c.get('hk_editor_kind')=='PIECE'];meshes=[c for c in ob.children if c.get('hk_editor_kind')=='CONVEX']
        if not children and p['shape_type']=='hknpCompoundShape':
            pts=leaf_shape(model,p['shape_source'],ob,frame,q['shape'],shapes,depsgraph);livepoints[pid]=pts;return pts
        if len(child_obs)+len(meshes)!=len(ob.children) or {c.as_pointer() for c in child_obs}!={objects[k].as_pointer() for k in children}:raise ValueError('Unsupported or unmigrated Piece preview subtree')
        def to_parent(points,child,parent):
            a,b=parts[child],parts[parent];return (np.asarray(points)@rotation_matrix(a['rotation']).T+np.asarray(a['translation'])-np.asarray(b['translation']))@rotation_matrix(b['rotation'])
        if children:
            own=independent_group(model,owner,pid)
            if meshes and not own:raise ValueError('Duplicate group geometry')
            pts=np.concatenate([to_parent(walk(k),k,pid) for k in children]);livepoints[pid]=pts
            if p['shape_source']:
                if p['shape_type']=='hknpCompoundShape':
                    spec=compound_group(model,pid,source,parts,children,shapes,livepoints)
                    if spec.get('imported_shape_properties') and (not np.allclose(q['translation'],p['translation'],atol=1e-6) or not np.allclose(rotation_matrix(q['rotation']),rotation_matrix(p['rotation']),atol=1e-6)):
                        raise ValueError('Edited group transform requires ShapeProperties placement migration')
                    shapes[q['shape']]=spec
                    return pts
                if p['shape_type']!='hknpConvexShape':raise ValueError('Unsupported group Shape '+str(p['shape_type']))
                if own:
                    if len(meshes)!=1:raise ValueError('Missing independent group Shape mesh')
                    preview=meshes[0]
                    if preview.mode!='OBJECT' or preview.children or json.loads(preview['hk_editor_record'])['shape']!=p['shape_source']:raise ValueError('Invalid independent group preview')
                    pts=np.asarray(extract_objects([preview],frame,depsgraph,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0)['vertices']);livepoints[pid]=pts

        else:
            from .blender_primitive_import import KINDS
            if p['shape_type'] not in ('hknpConvexShape','hknpTriangleShape',*KINDS) or len(meshes)!=1:raise ValueError('Unsupported or missing leaf Shape')
            preview=meshes[0]
            if preview.mode!='OBJECT' or preview.children or json.loads(preview['hk_editor_record'])['shape']!=p['shape_source']:raise ValueError('Invalid Piece mesh preview')
            pts=np.asarray(extract_objects([preview],frame,depsgraph,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0)['vertices']);livepoints[pid]=pts
        if q['shape'] is not None:
            if not children and preview.get('hk_v63_edit_as_convex') and p['shape_type'] in ('hknpBoxShape','hknpCylinderShape','hknpTriangleShape','hknpConvexShape'):
                from ..havok_mesh_edit_policy import convex_promotion
                sid=p['shape_source'];v=val(model,sid)
                if p['shape_type']=='hknpTriangleShape':
                    base=dict(kind='Triangle',density=1.,convex_radius=v['$.convexRadius'],max_penetration=v['$.maxAllowedPenetration'],user_data=v['$.userData']);base.update(ri.triangle_cache_template(model,sid))
                elif p['shape_type']=='hknpConvexShape':base=convex_spec(model,sid)
                else:
                    from .blender_primitive_import import template
                    base=template(model,sid)
                spec=convex_promotion(base,pts)
            elif p['shape_type'] in ('hknpBoxShape','hknpSphereShape','hknpCylinderShape'):
                from .blender_primitive_import import template,fit
                spec=template(model,p['shape_source']);rel=top._matrix(frame.inverted()@preview.evaluated_get(depsgraph).matrix_world)[:3,:3];spec=fit(spec,pts,top.BASIS@rel@top.BASIS.T)
            elif p['shape_type']=='hknpTriangleShape':
                v=val(model,p['shape_source']);spec=dict(kind='Triangle',vertices=pts.tolist(),density=1.,flags=v['$.flags'],user_data=v['$.userData'],convex_radius=v['$.convexRadius'],max_penetration=v['$.maxAllowedPenetration'])
                if v['$.properties.properties']:spec.update(ri.triangle_cache_template(model,p['shape_source']))
            else:
                policy=group_cache_policy(model,pid,source,parts,children) if children else None
                from ..havok_mesh_edit_policy import adapt_convex
                spec=adapt_convex(convex_spec(model,p['shape_source'],policy),pts.tolist())
            if meshes:
                from ..havok_collision_overrides import apply_shape
                spec=apply_shape(meshes[0],spec)
            shapes[q['shape']]=spec
            if spec.get('imported_shape_properties') and (not np.allclose(q['translation'],p['translation'],atol=1e-6) or not np.allclose(rotation_matrix(q['rotation']),rotation_matrix(p['rotation']),atol=1e-6)):
                raise ValueError('Edited Piece transform requires ShapeProperties placement migration')
        return pts
    walk(next(k for k,p in parts.items() if p['parent'] is None))
    result={k:copy.deepcopy(owner[k]) for k in ('name','flags','userData','uuid')};result.update(body='body',controller=owner.get('controller',0),parts=list(parts.values()),connections=[])
    for c in owner['connections']:
        from ..havok_editor_v61_state import connection_override
        c,policy=connection_override(root,owner['id'],c)
        if c is None:continue
        j=di.connection_input(c,parts,policy=policy)
        if policy=='auto':
            if any(parts[k]['shape'] is None for k in c['pieces']):raise ValueError('Shapeless automatic Connection endpoint')
            j['auto_physics']['use_core_hull']=True
            # Automatic mode uses the current geometry and explicit user settings only.
        result['connections'].append(j)
    overrides={pid:ob.get('hk_fresh_bone_index',-1) for pid,ob in objects.items() if 'hk_fresh_bone_index' in ob}
    if palette is not None:
        result['mesh_slots']=rebuild_palette(owner,result['parts'],palette,overrides)
    elif not defer_palette and any(i!=-1 for i in overrides.values()):raise ValueError('Bone Index edit requires explicit palette migration')
    return shapes,result


def rebuild_palette(owner,parts,slots,overrides):
    """One complete, unchained, one-to-one imported palette. Keep identities;
    change only the driven indices, corresponding userData and MeshInfo slots.
    Sparse, shared, chained, cross-owner or multi-binding edits fail closed.
    """
    if not slots or any(x['owner']!=owner['id'] or not x['piece'] or x['next_bone']!=[65535]*3 for x in slots):raise ValueError('Unsupported imported Bone palette')
    original=[x['piece'] for x in slots];n=len(original)
    if len(set(original))!=n:raise ValueError('Nonunique imported Bone target')
    by={p['id']:p for p in parts};target=[None]*n
    if any(pid not in original and i!=-1 for pid,i in overrides.items()):raise ValueError('Bone Index assigned to unbound Piece')
    for old,pid in enumerate(original):
        p=by[pid];props=[x for x in p['imported_piece_properties'] if x['type']=='hkndDestructibleMeshBinding']
        if len(props)!=1 or len(props[0]['bindings'])!=1 or props[0]['bindings'][0]['$.drivenBoneIndex']!=old:raise ValueError('Unsupported original BoneBinding')
        new=overrides.get(pid,-1)
        if type(new)!=int or not -1<=new<n:raise ValueError('Invalid imported Bone Index')
        if new==-1:new=old
        if target[new] is not None:raise ValueError('Duplicate imported Bone Index')
        target[new]=pid
        if new!=old:
            if p['userData']!=0x04002001+old:raise ValueError('Unverified imported Bone userData convention')
            p['userData']=0x04002001+new;props[0]['bindings'][0]['$.drivenBoneIndex']=new
    return target


def build_owner_from_root(root,module_name,owner_id,*,model=None,depsgraph=None):
    """Bridge existing Normal Import profile widgets and live Piece meshes.
    Returns owner-level semantic inputs, not a complete file export.
    """
    if model is None:model=di.load_native(root)
    modules=di.live(root,model);module=next(x for x in modules if x['name']==module_name)
    if set(module['blockers'])-{'live Bone Index palette rebuild'}:raise ValueError('Unmigrated destruction resources: '+', '.join(module['blockers']))
    owner=next(x for x in module['owners'] if x['id']==owner_id)
    palettes=[s for s in module['palettes'] if any(x['owner']==owner_id for x in s)]
    if len(palettes)>1:raise ValueError('Multiple imported palettes per owner not migrated')
    shapes,result=owner_asset(root,model,owner,depsgraph=depsgraph,palette=palettes[0] if palettes else None)
    mesh=result.pop('mesh_slots',None)
    from .native_world_filter import extract_world
    world,filter_spec=extract_world(model,module['world'])
    return dict(shapes=shapes,owner=result,materials=module['materials'],mesh=mesh,world=world,world_filter=filter_spec)
