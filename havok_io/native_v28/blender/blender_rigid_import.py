"""V37 automatic migration of supported direct rigid systems from Normal Import.
Uses the existing live UI nodes and surface FACE attributes. No old binary writer.
Unsupported resources remain on the explicitly labelled legacy compatibility path.
"""
import json,copy,math
import numpy as np
from . import blender_topology as top, blender_surface as sf
from .blender_import_model import collect
from .native_modules import inventory, partition_asset, compile_modules, RESOURCE_NAMES
from .blender_data import load_native

KEY='hk_v37_rigid_resources'
ROLES={v:k for k,v in RESOURCE_NAMES.items()}

def values(m,i,e=0):return sf.vals(m,i,e)
def string(m,i):
    if not i:return None
    r=m['records'][i]
    if m['types'][r['type']]['name']!='char':raise ValueError('Expected string')
    b=bytes(values(m,i,j)['$']&255 for j in range(r['count']))
    if not b.endswith(b'\0') or b'\0' in b[:-1]:raise ValueError('Malformed native string')
    return b[:-1].decode('utf-8','surrogateescape')

def interior_values(m,shape,rows,nfaces):
    s=values(m,shape);d=values(m,s['$.data']);si=d['$.meshTree.sections'];count=m['records'][si]['count'];sections=[values(m,si,j) for j in range(count)]
    from .havok_io.havok_shape_keys import section_stride
    stride=section_stride([x['$.numPrimitives'] for x in sections],d['$.meshTree.maxKeyValue'])
    words=s['$.triangleIsInterior.words'];bits=s['$.triangleIsInterior.numBits'];ww=[values(m,words,j)['$'] for j in range(m['records'][words]['count'])] if words else []
    if bits>32*len(ww):raise ValueError('Invalid interior bitmap')
    out={};keys=set();nt=0
    for row in rows:
        sec=row['key'][2]
        for fid,p,f in zip(row['source_face_ids'],row['primitive_positions'],row['original_faces']):
            if len(f) not in (3,4) or not 0<=p<sections[sec]['$.numPrimitives']:raise ValueError('Invalid primitive mapping')
            ks=[sec*stride+2*p+j for j in range(len(f)-2)]
            if any(k in keys or k>=bits for k in ks):raise ValueError('Invalid/duplicate interior key')
            keys.update(ks);nt+=len(ks);flags=[(ww[k//32]>>(k%32))&1 for k in ks]
            out[fid-1]=(flags[-1],flags[0])
    if nt!=s['$.numTriangles'] or any((w>>b)&1 and (i*32+b) not in keys for i,w in enumerate(ww) for b in range(32)):raise ValueError('Incomplete source interior coverage')
    return out

def legacy_convex_template(m,p,sid):
        v=values(m,sid)
        # Existing semantic property writer handles native names/UUIDs without copying ITEM references.
        prop=v['$.properties.properties']
        if prop and v['$.flags'] not in (1,67) and any(m['types'][m['records'][values(m,prop,j)['$.object']]['type']]['name']!='hknpShapeMassProperties' for j in range(m['records'][prop]['count'])):
            from .blender_destruction_live import convex_spec
            return convex_spec(m,sid)
        template=top.imported_convex_template(m,p,density=1.,accepted_flags=(2371,323,259,67,1))
        v=values(m,sid);prop=v['$.properties.properties']
        if v['$.flags']==1 and not v['$.hull.faces']:
            if prop:
                from .blender_destruction_live import convex_spec
                return convex_spec(m,sid)
            template['mode']='points';return template
        if v['$.flags']==67 and not v['$.convexRadius']:
            from .blender_primitive_import import points
            p0=points(m,sid);tol=max(float(np.ptp(p0,axis=0).max())*3e-6,1e-7)
            if len(p0)>=3 and np.linalg.svd(p0-p0.mean(axis=0),compute_uv=False)[-1]<=tol:
                from .blender_destruction_live import convex_spec
                return convex_spec(m,sid)
        if prop:
            refs=[values(m,prop,j)['$.object'] for j in range(m['records'][prop]['count'])]
            if len(refs)!=1 or m['types'][m['records'][refs[0]]['type']]['name']!='hknpShapeMassProperties':raise ValueError('Static Convex non-mass properties not migrated')
            cache=values(m,refs[0]);mass=cache['$.compressedMassProperties.mass'];volume=cache['$.compressedMassProperties.volume']
            if min(mass,volume)<=0 or not math.isfinite(mass/volume):raise ValueError('Invalid source Shape density')
            # Choose only a volume convention which explains the source.
            from .havok_io.havok_polygon_hull import polygon_hull
            from .havok_io.havok_primitive_compiler import mass_from_geometry
            from .havok_io.havok_rounded_convex import rounded_convex
            vref=values(m,sid)['$.hull.vertices'];v=[[values(m,vref,j)['$.'+k] for k in 'xyz'] for j in range(m['records'][vref]['count'])]
            try:
                g=polygon_hull(v);core=mass_from_geometry('Convex',g,1.)['volume'];radius=template['convex_radius']
                policies=[(abs(core/volume-1),'core')]
                if radius:policies.append((abs(rounded_convex(g['vertices'],g['polygons'],radius,1.)['volume']/volume-1),'rounded'))
            except ValueError:
                from .blender_destruction_live import convex_spec
                return convex_spec(m,sid)
            error,policy=min(policies)
            if error>.01:
                from .blender_destruction_live import convex_spec
                return convex_spec(m,sid)
            template.update(density=mass/volume,shape_mass_cache=policy)
            props=rounded_convex(g['vertices'],g['polygons'],radius,mass/volume) if policy=='rounded' else mass_from_geometry('Convex',g,mass/volume)
            source,_=source_cache(m,sid);err,f=min((np.linalg.norm(props['inertia']*f-source['inertia'])/max(np.linalg.norm(source['inertia']),1e-30),f) for f in (1.,1.5))
            if err<=.01:template['cache_multiplier']=f
            else:
                from .blender_destruction_live import convex_spec
                return convex_spec(m,sid)
        return template

def convex_template(m,p,sid):
    from .blender_destruction_live import convex_spec
    return convex_spec(m,sid)

def source_cache(m,sid):
    import struct
    from .havok_io.havok_export_geometry import unpack_vector,decode_axes
    v=values(m,sid);prop=v['$.properties.properties']
    if not prop or m['records'][prop]['count']!=1:raise ValueError('Missing or multiple Shape mass properties')
    ref=values(m,prop)['$.object'];r=m['records'][ref]
    if m['types'][r['type']]['name']!='hknpShapeMassProperties':raise ValueError('Unsupported Shape property')
    c=values(m,ref);pre='$.compressedMassProperties.'
    def packed(k):return struct.pack('<4H',*(int(c[pre+k+'[%d]'%j])&65535 for j in range(4)))
    center,step=unpack_vector(packed('centerOfMass.values'));iv,_=unpack_vector(packed('inertia.values'));R=decode_axes(struct.unpack('<4H',packed('majorAxisSpace')))
    return dict(mass=c[pre+'mass'],volume=c[pre+'volume'],center=center,inertia=R@np.diag(iv)@R.T),step

def legacy_compound_cache_check(m,sid):
    from .native_body_model import world_mass
    from .blender_destruction_live import source_mass
    target,step=source_mass(m,sid);a=values(m,sid)['$.instances.elements'];parts=[]
    for j in range(m['records'][a]['count']):
        v=values(m,a,j);p,_=source_mass(m,v['$.shape'])
        if [v['$.scale.'+k] for k in 'xyz']!=[1,1,1]:raise ValueError('Scaled Compound cache not verified')
        parts.append(dict(properties=p,rotation=[v['$.rotation[%d]'%i] for i in range(4)],translation=[v['$.translation.'+k] for k in 'xyz']))
    if min(target['mass'],target['volume'])<=0:raise ValueError('Invalid Compound mass cache')
    # Some source Compounds carry a normalized total mass instead of the
    # sum of leaf masses. Accept either only after matching volume/COM/inertia.
    for policy,mass,weighting in [('sum_children',None,'mass'),({'fixed_mass':target['mass']},target['mass'],'mass'),({'fixed_mass':target['mass'],'weighting':'volume'},target['mass'],'volume')]:
        q=world_mass(parts,mass=mass,weighting=weighting)
        if abs(q['mass']/target['mass']-1)<=.001 and abs(q['volume']/target['volume']-1)<=.001 and np.linalg.norm(q['inertia']-target['inertia'])/max(np.linalg.norm(target['inertia']),1e-30)<=.01 and np.max(np.abs(q['center']-target['center']))<=max(step*4,1e-4):return policy
    raise ValueError('Unverified Compound mass convention')

def compound_cache_check(m,sid):
    return "geometry"

def legacy_triangle_cache_template(m,sid):
    import struct
    from .havok_io.havok_triangle_mass import triangle_mass
    from .havok_io.havok_export_geometry import unpack_vector,decode_axes
    v=values(m,sid);prop=v['$.properties.properties']
    from .blender_destruction_live import rows,typ,property_spec
    refs=[x['$.object'] for x in rows(m,prop)];masses=[x for x in refs if typ(m,x)=='hknpShapeMassProperties'];props=[property_spec(m,x) for x in refs if typ(m,x)!='hknpShapeMassProperties']
    out=dict(imported_shape_properties=props) if props else {}
    if not masses:return out
    if len(masses)!=1:raise ValueError('Duplicate Triangle mass cache')
    ref=masses[0]
    c=values(m,ref);pre='$.compressedMassProperties.';mass=c[pre+'mass'];volume=c[pre+'volume'];vr=v['$.hull.vertices']
    pts=np.array([[values(m,vr,j)['$.'+k] for k in 'xyz'] for j in range(m['records'][vr]['count'])]);area=np.linalg.norm(np.cross(pts[1]-pts[0],pts[2]-pts[0]))/2
    if len(pts)!=3 or min(mass,volume,area)<=0:raise ValueError('Invalid Triangle cache')
    th=min((.0001,.001,.002,.005,.01),key=lambda x:abs(x*area/volume-1))
    if abs(th*area/volume-1)>.001:raise ValueError('Unverified Triangle thickness')
    rho=mass/volume
    def packed(k):return struct.pack('<4H',*(int(c[pre+k+'[%d]'%j])&65535 for j in range(4)))
    center,step=unpack_vector(packed('centerOfMass.values'));iv,_=unpack_vector(packed('inertia.values'));R=decode_axes(struct.unpack('<4H',packed('majorAxisSpace')));J=R@np.diag(iv)@R.T
    q=triangle_mass(pts,rho,th);err,f=min((np.linalg.norm(q['inertia']*f-J)/max(np.linalg.norm(J),1e-30),f) for f in (1.,1.5))
    if err>.01 or np.max(np.abs(center-q['center']))>max(step*4,1e-5):raise ValueError('Unverified Triangle inertia/center convention')
    out.update(density=rho,shape_mass_cache=dict(thickness=th,multiplier=f));return out

def triangle_cache_template(m,sid):
    from .blender_destruction_live import rows,typ,property_spec
    from .general_mass import imported_density
    refs=[x['$.object'] for x in rows(m,values(m,sid)['$.properties.properties'])];props=[property_spec(m,x) for x in refs if typ(m,x)!='hknpShapeMassProperties']
    out=dict(imported_shape_properties=props) if props else {}
    out['mass_thickness']=.001
    rho=imported_density(m,sid)
    if rho is not None:out.update(density=rho,shape_mass_cache='geometry')
    return out

def shape_plan(m,sid,ob,planned,*,surface_rows,body_key,seen):
    if not sid or sid in seen:raise ValueError('Invalid cyclic source Shape')
    seen=seen|{sid};r=m['records'][sid];t=m['types'][r['type']]['name'];v=values(m,sid)
    if r['count']!=1:raise ValueError('Multiple Shape rows')
    children=list(ob.children)
    if t=='hknpCompoundShape':
        for k,x in {'$.type':12,'$.dispatchType':3,'$.flags':4,'$.shapeTagCodecInfo':4294967295,'$.instances.firstFree':-1,'$.instanceVelocities':0}.items():
            if v[k]!=x:raise ValueError('Unsupported Compound field '+k)
        mode=v['$.boundingVolumeData.type']
        if mode not in (1,2) or v['$.isMutable'] and mode!=1:raise ValueError('Unsupported Compound tree mode')
        ar=v['$.instances.elements'];n=m['records'][ar]['count']
        if n!=len(children) or v['$.instances.numAllocated']!=n or not n:raise ValueError('Incomplete Compound preview')
        for j,node in enumerate(sorted(children,key=lambda o:json.loads(o['hk_editor_record']).get('instance_index',-1))):
            a=values(m,ar,j);rec=json.loads(node['hk_editor_record']);child=a['$.shape']
            if rec.get('instance_index')!=j or rec.get('parent_shape')!=sid:raise ValueError('Missing native instance identity')
            if node.get('hk_editor_kind')!='INSTANCE' or rec['shape']!=child:raise ValueError('Compound instance order or reference mismatch')
            from .native_compound_model import validate_source_rigid_instance
            flags=validate_source_rigid_instance(a)
            c=shape_plan(m,child,node,planned,surface_rows=surface_rows,body_key=body_key,seen=seen)
            planned.append((node,dict(native_instance=True,ordinal=j,source_flags=flags,shapeTag=a['$.shapeTag'],destructionTag=a['$.destructionTag'],**c)))
        from .native_compound_model import source_radius_policy
        opts=dict(dynamic=mode==1,mutable=bool(v['$.isMutable']),user_data=v['$.userData'],radius_policy=source_radius_policy(m,sid),mass_policy='sum_nonoverlapping')
        if v['$.properties.properties']:
            from .blender_destruction_live import rows,typ,property_spec
            refs=[x['$.object'] for x in rows(m,v['$.properties.properties'])]
            if any(typ(m,x)=='hknpShapeMassProperties' for x in refs):
                opts['shape_mass_cache']=compound_cache_check(m,sid)
            props=[property_spec(m,x) for x in refs if typ(m,x)!='hknpShapeMassProperties']
            if props:opts['imported_shape_properties']=props
        return {'compound':opts}
    if t in ('hknpConvexShape','hknpTriangleShape','hknpBoxShape','hknpSphereShape','hknpCylinderShape'):
        if len(children)!=1 or children[0].get('hk_editor_kind')!='CONVEX':raise ValueError('Missing direct Convex/Triangle mesh')
        p=children[0]
        if json.loads(p['hk_editor_record'])['shape']!=sid:raise ValueError('Mismatched Shape preview')
        if t=='hknpConvexShape':template=convex_template(m,p,sid)
        elif t!='hknpTriangleShape':
            from .blender_primitive_import import template as primitive_template
            template=primitive_template(m,sid)
        else:
            for k,x in {'$.type':4,'$.dispatchType':2,'$.numShapeKeyBits':0}.items():
                if v[k]!=x:raise ValueError('Unsupported Triangle field '+k)
            template=dict(kind='Triangle',density=1.,flags=v['$.flags'],user_data=v['$.userData'],convex_radius=v['$.convexRadius'],max_penetration=v['$.maxAllowedPenetration'])
            if v['$.properties.properties']:template.update(triangle_cache_template(m,sid))
        planned.append((p,template));return {}
    if t=='hknpCompressedMeshShape':
        if v['$.numConvexShapes']:
            if len(children)!=1 or children[0].get('hk_v39_section_shape')!=sid:raise ValueError('Missing pure Convex section preview')
            group=children[0];spec=json.loads(group['hk_v39_section_template']);planned.append((group,spec))
            for leaf in group.children:planned.append((leaf,json.loads(leaf['hk_v39_section_template'])))
            return {}
        if children:raise ValueError('Unexpected Surface children')
        if not v['$.numTriangles']:
            d=values(m,v['$.data'])
            if d['$.meshTree.sections'] or v['$.properties.properties'] or v['$.shapeTagCodecInfo']!=4294967295:raise ValueError('Unsupported empty mesh metadata')
            return {'empty_mesh':dict(kind='CompressedMesh',vertices=[],faces=[],convex_radius=v['$.convexRadius'],user_data=v['$.userData'])}
        di=v['$.data'];sf.source_spec(m,ob,(di,0),interior_mapped=True,shape_id=sid)
        if not surface_rows:raise ValueError('Missing Surface object')
        rs=[x for x in surface_rows['rows'] if x['key'][0]==di]
        if not rs or any(not x.get('body') or tuple(x['body'][:2])!=body_key for x in rs):raise ValueError('Ambiguous Surface owner')
        targets=surface_rows.setdefault('targets',{})
        if di in targets:raise ValueError('Shared Surface placement not migrated')
        targets[di]=sid
        return {'surface':True} if ob.get('hk_editor_kind')=='INSTANCE' else {}
    raise ValueError('Unsupported native Shape '+t)

def plan(root,m,*,destruction=False):
    for i,r in m['records'].items():
        typ=m['types'][r['type']]['name']
        if typ=='hkMemoryResourceHandle' and any(values(m,i,j)['$.references'] for j in range(r['count'])):raise ValueError('External resource references not migrated')
        if typ=='hkMemoryResourceContainer' and any(values(m,i,j)['$.children'] for j in range(r['count'])):raise ValueError('Nested resource containers not migrated')
    view=collect(root,m)
    if view['pending'] or view['changes']:raise ValueError('Migration requires initial unedited import')
    obs=top.descendants(root);bodies={};planned=[];modules=[];meta={};surface_rows={}
    for o in obs:
        if o.get('hk_editor_kind')=='BODY':
            r=json.loads(o['hk_editor_record']);bodies[(r['item'],r['element'])]=o
        if o.get('wot_havok_surface_editor'):
            if surface_rows:raise ValueError('Multiple source Surface objects not migrated')
            surface_rows={'object':o,'rows':json.loads(o['hk_editor_section_owners'])}
    if not bodies:raise ValueError('No Body resources')
    used=set();solver=None
    for mod in inventory(m):
        module={'name':mod['name']};mm={};flags=None
        for r in mod['resources']:
            if r['type']=='HKBodyFlagsData':
                if flags is not None:raise ValueError('Duplicate module flags')
                f=values(m,r['item'])['$.flags_'];flags=[dict(name=string(m,v['$.name']),**{k:v['$.'+k] for k in ('collisionFlags','normalMatKind','destroyedMatKind')}) for v in (values(m,f,j) for j in range(m['records'][f]['count']))] if f else []
                continue
            if destruction and r['type']=='hkndIntegrationUtil::MeshInfo':continue
            role='destruction' if destruction and r['type']=='hkndDestructionSystemData' else ROLES.get(r['name'])
            if not role or r['type']!=('hkndDestructionSystemData' if role=='destruction' else 'hknpPhysicsSystemData') or len(r['systems'])!=1 or role in module:raise ValueError('Unsupported resource '+r['name'])
            sy=r['systems'][0];sv=values(m,sy['item']);sol={k:int(v) if isinstance(v,bool) else v for k,v in sv.items() if k.startswith('$.constraintGroupCInfo.')}
            if sv['$.constraintCinfos']:raise ValueError('Constrained system')
            if solver is None:solver=sol
            mm[role]={'solver':sol,'system_name':string(m,sv['$.name'])};module[role]=[]
            for b in sy['bodies']:
                k=(sy['body_array'],b['element']);o=bodies.get(k)
                if o is None or k in used:raise ValueError('Missing or shared Body record')
                used.add(k);sid=b['shape'];typ=m['types'][m['records'][sid]['type']]['name'] if sid else ''
                if b['motion_type'] not in (0,1,2):raise ValueError('Unknown native Body motion type')
                if role=='destruction' and not sid:
                    if any(c.get('hk_editor_kind')!='PIECE' for c in o.children):raise ValueError('Unexpected shapeless Body geometry')
                    options={'imported_shapeless':True}
                else:options=shape_plan(m,sid,o,planned,surface_rows=surface_rows,body_key=k,seen=set())
                source_body=values(m,sy['body_array'],b['element'])
                if source_body['$.dragProperties']:
                    if role=='destruction' and not sid and not any(c.get('hk_editor_kind')=='PIECE' for c in o.children):
                        from .native_drag_import import explicit_profile
                        options['explicit_drag']=explicit_profile(m,source_body['$.dragProperties'])
                    else:options['auto_drag']=True
                bid='body:%d:%d'%k;module[role].append(bid)
                planned.append((o,dict(body_flags={'collisionFlags':0,'normalMatKind':0,'destroyedMatKind':0},mass_policy='fixed',**options)))
            # Unused native profiles are not silently dropped. Their editable rows
            # must be represented by actual logical links in the live editor.
            for kind,field in [('CONTACT','$.materials'),('MOTION','$.motionProperties')]:
                ar=sv[field];expected={f'{kind}_{ar}_{i}' for i in range(m['records'][ar]['count'])} if ar else set()
                actual={view['nodes'][('BODY',sy['body_array'],b['element'])]['links'].get(kind) for b in sy['bodies']}-{None}
                if expected!=actual:raise ValueError('Unused or unresolved native '+kind+' profile')
                mm[role][kind]=[f'{kind}_{ar}_{i}' for i in range(m['records'][ar]['count'])] if ar else []
        if flags is None or not ('collision' in module or 'physics' in module):raise ValueError('Missing module flags or rigid resource')
        mm['flags']=flags;modules.append(module);meta[mod['name']]=mm
    if set(bodies)!=used:raise ValueError('Incomplete resource Body coverage')
    settings=dict(name=modules[0]['name'],solver=solver,allow_imported_duplicate_body_names=True,allow_experimental_auto_drag=any(s.get('auto_drag') for _,s in planned),materials={},motions={},allow_experimental_internal_convex=True,allow_experimental_internal_mass=True,allow_experimental_convex_angles=True,allow_experimental_rounded_mass=True,allow_schema_extension=True,use_polygon_hull=True)
    return settings,planned,modules,meta,surface_rows

def prepare(root,m,*,depsgraph=None,normal_rows=None,set_face_attribute=None,destruction=False,refresh=lambda:None):
    settings,planned,modules,meta,surf=plan(root,m,destruction=destruction)
    saved=[(o,{k:o[k] for k in (top.ID_KEY,top.NODE_KEY,sf.ID,sf.KEY,'hk_v37_interior_mapped') if k in o}) for o,_ in planned]
    rk=(top.ROOT_KEY,'hk_v35_module_layout',KEY,KEY+'_destruction');before={k:root[k] for k in rk if k in root};ob=surf.get('object');added=[]
    try:
        top.configure(root,settings)
        for o,s in planned:
            top.configure_node(o,s)
            if o.get('hk_editor_kind')=='BODY':
                r=json.loads(o['hk_editor_record']);o[top.ID_KEY]='body:%d:%d'%(r['item'],r['element'])
        if ob is not None:
            if normal_rows is None or set_face_attribute is None:raise ValueError('Missing Normal Surface primitive metadata')
            saved.append((ob,{k:ob[k] for k in (sf.ID,sf.KEY,'hk_v37_interior_mapped') if k in ob}))
            mesh=ob.data if hasattr(ob,'data') else ob.mesh;nfaces=len(mesh.polygons);out={}
            for di,sid in surf.get('targets',{}).items():
                part=interior_values(m,sid,[row for row in normal_rows if row['key'][0]==di],nfaces)
                if set(out)&set(part):raise ValueError('Duplicate Surface face mapping')
                out.update(part)
            if set(out)!=set(range(nfaces)):raise ValueError('Incomplete Surface face mapping')
            if any(mesh.attributes.get(k) is not None for k in (sf.INTERIOR,sf.INTERIOR_SECOND)):raise ValueError('Existing interior attribute needs explicit migration')
            for j,k in enumerate((sf.INTERIOR,sf.INTERIOR_SECOND)):
                set_face_attribute(mesh,k,[out[i][j] for i in range(nfaces)]);added.append(k)
            ob['hk_v37_interior_mapped']=True;sf.configure_surface(ob,{})
            # RNA custom data was written after the evaluated mesh existed.
            # Invalidate that mesh before the first native build reads it.
            if hasattr(mesh,'update'):mesh.update()
            if hasattr(ob,'update_tag'):ob.update_tag(refresh={'DATA'})
        root['hk_v35_module_layout']=json.dumps(modules);root[KEY]=json.dumps(meta);
        if destruction:root[KEY+'_destruction']=True
        # Full compile preflight, not just inventory. No file written.
        refresh()
        if depsgraph is not None and hasattr(depsgraph,'update'):depsgraph.update()
        raw,report=compile_tree(root,depsgraph,model=m)
        return report
    except Exception:
        for o,props in saved:
            for k in (top.ID_KEY,top.NODE_KEY,sf.ID,sf.KEY,'hk_v37_interior_mapped'):
                if k in o:del o[k]
            for k,v in props.items():o[k]=v
        for k in rk:
            if k in root:del root[k]
        for k,v in before.items():root[k]=v
        for k in added:
            a=mesh.attributes.get(k)
            if isinstance(mesh.attributes,dict):del mesh.attributes[k]
            elif a is not None:mesh.attributes.remove(a)
        raise

def compile_tree(root,depsgraph,*,model=None):
    m=load_native(root) if model is None else model
    if root.get(KEY+'_destruction'):
        from .blender_full_destruction import build_modules
        modules=build_modules(root,m,depsgraph)
    else:
        a=sf.build_asset(root,depsgraph,model=m);modules=partition_asset(a,json.loads(root['hk_v35_module_layout']))
    meta=json.loads(root[KEY])
    for mod in modules:
        mm=meta[mod['name']];authority='collision' if 'collision' in mod else 'physics'
        for role in set(mod)-{'name'}:
            asset=mod[role];resource=mm[role];asset.update(solver=resource['solver'],system_name=resource['system_name'])
            for kind,field,link in [('CONTACT','materials','material'),('MOTION','motions','motion')]:
                used=list(dict.fromkeys(b[link] for b in asset['bodies'].values() if b[link] is not None));order=[pid for pid in resource[kind] if pid in used]+[pid for pid in used if pid not in resource[kind]]
                asset[field]={pid:asset[field][pid] for pid in order}
        mod[authority]['body_flags_rows']=mm['flags']
    from ..havok_module_editor import imported_rename
    modules=imported_rename(root,modules)
    raw,report=compile_modules(modules);report['export_engine']='V43 migrated destruction compiler' if root.get(KEY+'_destruction') else 'V37 migrated rigid compiler';return raw,report
