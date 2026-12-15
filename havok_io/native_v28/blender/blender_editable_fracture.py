"""Source-independent imported fracture editing (V100).

Native reflection is read only during import. The saved model holds logical
piece/owner/profile templates, while the current Blender mesh, hierarchy and
profile values supply the compiler on every export. Unknown geometry or
property relationships are rejected during the import transaction.
"""
import copy,json,uuid,struct
from collections import defaultdict
import numpy as np
from . import blender_topology as top
from .havok_io.havok_fracture_compiler import rotation_matrix,topology
from .blender_mesh_input import extract_objects
from .blender_fresh import DEFAULTS

OWNER='hk_v100_fracture_owner'
PIECE='hk_v100_piece'
GEOM='hk_v100_piece_geometry'
ORIGIN='hk_v100_piece_origin'
BONE_GROUP='hk_v100_bone_palette'
STATIC_SHAPE=dict(shape_type=0,flags=6,shape_tag=65535,user_data=0)

def read(o,k,default=None):return json.loads(o[k]) if k in o else copy.deepcopy(default)
def put(o,k,v):o[k]=json.dumps(v,allow_nan=False,separators=(',',':'))
def kind(o):return o.get('hk_editor_kind')
def uid(o):return o['hk_author_uuid']
def nearest(o,k):
    while o is not None:
        if kind(o)==k:return o
        o=o.parent
    return None

def source_plan(root,model,deps):
    from .blender_full_destruction import build_modules
    from .blender_destruction_import import inspect
    mods=build_modules(root,model,deps)
    old={'bodies':{},'shapes':{},'materials':{},'motions':{},'drag_profiles':{}}
    plans={};meta={}
    source={m['name']:m for m in inspect(model)}
    for mod in mods:
        for role,a in mod.items():
            if role=='name':continue
            for k in old:
                for n,v in a.get(k,{}).items():
                    if n in old[k] and old[k][n]!=v:raise ValueError('Conflicting semantic ID '+n)
                    old[k][n]=v
        if 'destruction' not in mod:continue
        a=mod['destruction'];d=a['destruction'];sm=source[mod['name']]
        if any(o['body'] is None for o in d['owners'].values()):raise ValueError('Unowned destruction hierarchy needs a separate editor representation')
        old.setdefault('fracture_materials',{}).update(d['materials'])
        meta[mod['name']]={k:copy.deepcopy(v) for k,v in d.items() if k not in ('owners','meshes','debris','materials')}
        meta[mod['name']]['materials']=list(d['materials'])
        source_owners={o['id']:o for o in sm['owners']}
        for oid,o in d['owners'].items():
            bid=o['body']
            if bid in plans:raise ValueError('Multiple fracture owners for one Body')
            plans[bid]=dict(owner=copy.deepcopy(o),source=source_owners[oid],shapes=a['shapes'],
                slots={pid:[mi,i] for mi,mesh in enumerate(d.get('meshes',[])) for i,(oo,pid) in enumerate(mesh) if oo==oid},
                debris=[copy.deepcopy(x) for x in d.get('debris',[]) if x['owner']==oid],shapeless=a['bodies'][bid]['shape'] is None)
    return old,plans,meta

def _bare(s):
    s=copy.deepcopy(s);s.pop('vertices',None);s.pop('faces',None);s.pop('tags',None);s.pop('interior',None)
    if isinstance(s.get('shape_mass_cache'),dict) and s['shape_mass_cache'].get('sum_parts'):
        cache=s['shape_mass_cache'];cache.pop('sum_parts');cache['live_children']=True
    return s

def _relative(a,b):
    R=rotation_matrix(b['rotation']);return R.T@rotation_matrix(a['rotation']),R.T@(np.asarray(a['translation'])-np.asarray(b['translation']))

def _shape_tree(shapes,sid,stack=()):
    if sid in stack:raise ValueError('Recursive source Shape')
    src=shapes[sid];s=_bare(src)
    if s['kind']=='Compound':
        s['instances']=[dict({k:v for k,v in i.items() if k!='shape'},geometry=_shape_tree(shapes,i['shape'],stack+(sid,))) for i in src['instances']]
    elif s['kind'] not in ('Convex','Triangle','Box','Sphere','Cylinder'):
        raise ValueError('Unsupported imported Piece geometry '+s['kind'])
    return s

def _mesh_children(o):return [c for c in o.children if kind(c)=='CONVEX' and c.type=='MESH']
def _piece_children(o):return [c for c in o.children if kind(c)=='PIECE']

def install(root,body,plan,piece_objects,ids,profile_ui,links):
    """Materialize one source owner onto current Blender objects once."""
    from .blender_destruction_import import connection_input
    source=plan['source'];owner=copy.deepcopy(plan['owner']);shapes=plan['shapes']
    source_by={p['id']:p for p in source['parts']}
    objects={p['id']:piece_objects[tuple(source_by[p['id']]['source'])] for p in owner['parts']}
    remap={pid:uid(ob) for pid,ob in objects.items()}
    parts={p['id']:p for p in owner['parts']}
    for pid,p in parts.items():
        ob=objects[pid];q=copy.deepcopy(p);sid=q.pop('shape');q['id']=remap[pid]
        for k in ('parent','proxy','nextDriven'):
            if q.get(k) is not None:q[k]=remap[q[k]]
        if q['material'] is not None:q['material']=ids[q['material']]
        links[profile_ui.selection_key(ob,'DESTRUCTION')]=q['material'] or 'NONE'
        children=[c for c in parts.values() if c['parent']==pid]
        geom=None if sid is None else _shape_tree(shapes,sid)
        if geom and isinstance(geom.get('shape_mass_cache'),dict) and geom['shape_mass_cache'].get('live_children') and not children:raise ValueError('Unmapped leaf mass graph')
        if geom and geom['kind']=='Compound' and children:
            # Native group child order is not necessarily hierarchy order.
            remaining={c['id']:c for c in children};bindings=[]
            for inst in geom['instances']:
                hits=[]
                for cid,c in remaining.items():
                    R,T=_relative(c,p)
                    if np.allclose(R,rotation_matrix(inst.get('rotation',[0,0,0,1])),atol=2e-6) and np.allclose(T,inst.get('translation',[0,0,0]),atol=2e-6):hits.append(cid)
                if len(hits)!=1:
                    # Common baked-root compounds use identity transforms for
                    # all children. Compare their full semantic Shape trees.
                    hits=[cid for cid,c in remaining.items() if c['shape'] is not None and _shape_tree(shapes,c['shape'])==inst['geometry']]
                    if len(hits)!=1:
                        from scipy.spatial.distance import cdist
                        original=shapes[shapes[sid]['instances'][len(bindings)]['shape']].get('vertices')
                        if original is not None:
                            hits=[]
                            for cid,c in remaining.items():
                                v=shapes[c['shape']].get('vertices') if c['shape'] is not None else None
                                if v is not None and len(v) and len(original):
                                    d=cdist(v,original)
                                    if max(d.min(axis=0).max(),d.min(axis=1).max())<2e-5:hits.append(cid)
                if len(hits)!=1:raise ValueError('Ambiguous imported compound Piece child: '+ob.name)
                cid=hits[0];remaining.pop(cid);bindings.append(dict(inst,child=remap[cid]))
            if remaining:raise ValueError('Incomplete compound Piece child coverage')
            geom['instances']=bindings
        if geom and geom['kind']!='Compound' and not children and len(_mesh_children(ob))!=1:
            raise ValueError('Missing single primitive Piece mesh: '+ob.name)
        if geom and geom['kind']=='Compound' and not children:
            # The native leaf may be a compound containing separate instance
            # objects. Their ordering is captured as logical node identities.
            _bind_instance_tree(geom,ob)
        put(ob,PIECE,q);put(ob,GEOM,geom);ob[ORIGIN]=remap[pid]
        ob['hk_author_label']=str(ob.get('hk_author_label') or read(ob,'hk_editor_record',{}).get('name') or ob.name)
        if children:ob['hk_author_fracture_group']=True
        if pid in plan['slots']:
            mi,index=plan['slots'][pid];ob[BONE_GROUP]=mi;ob['hk_fresh_bone_index']=index
        else:ob['hk_fresh_bone_index']=-2
        if geom and geom['kind']!='Compound':
            from ..havok_shape_options import KEY
            for mesh in _mesh_children(ob):
                put(mesh,KEY,{k:geom[k] for k in ('density','convex_radius','max_penetration') if k in geom})
        # Full imported mass policy is retained; 0 means geometry-derived as in Fresh.
        ob['hk_pro_part_mass']=0.
    owner.pop('parts');old_connections=owner.pop('connections');owner.pop('body')
    by_pair={frozenset(c['pieces']):c for c in source['connections']}
    connections=[]
    for c in old_connections:
        # Preserve original local anchor frames, not stale world coordinates.
        src=by_pair.get(frozenset(c['pieces']))
        entry=copy.deepcopy(c)
        if src is not None and 'auto_physics' in c:
            entry={'pieces':list(c['pieces']),'source_plane':copy.deepcopy(src['local_plane']),'auto_physics':copy.deepcopy(c['auto_physics'])}
        entry['pieces']=[remap[x] for x in entry['pieces']];connections.append(entry)
    owner['connections']=connections;owner['shapeless']=plan['shapeless'];owner['has_parts']=bool(objects)
    owner['debris']=[dict(piece=remap[x['piece']],profile=x['profile']) for x in plan['debris']]
    put(body,OWNER,owner);body['hk_author_graph_mode']='CUSTOM';put(body,'hk_v59_graph_pairs',[c['pieces'] for c in connections]);body['hk_author_graph_edges_json']='[]'
    if objects and int(read(body,'hk_editor_record',{}).get('motion_type',0))==2:
        body['hk_author_body_mode']='FRACTURE' if len(objects)>1 or connections else 'RIGID'
    return remap

def _bind_instance_tree(g,o):
    if g['kind']!='Compound':return
    nodes=[c for c in o.children if kind(c)=='INSTANCE'];by={int(read(c,'hk_editor_record',{}).get('instance_index',-1)):c for c in nodes}
    if set(by)!=set(range(len(g['instances']))):raise ValueError('Incomplete leaf Compound instance tree: '+o.name)
    for i,inst in enumerate(g['instances']):
        c=by[i];c[ORIGIN]=uid(c);inst['child']=uid(c);_bind_instance_tree(inst['geometry'],c)

def _points(meshes,frame,deps):
    if not meshes:return np.empty((0,3))
    return np.asarray(extract_objects(meshes,frame,deps,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0)['vertices'],float)

def _fit(g,pts,mesh,frame,deps):
    from ..havok_mesh_edit_policy import adapt_convex,convex_promotion
    from ..havok_shape_options import fresh_options,KEY
    from ..havok_collision_overrides import apply_shape
    s=copy.deepcopy(g)
    if mesh is not None and KEY in mesh:
        opt=fresh_options(mesh)
        for k,v in opt.items():
            if k in s:s[k]=v
    if s['kind'] in ('Box','Sphere','Cylinder'):
        from .blender_primitive_import import fit
        rel=top._matrix(frame.inverted()@mesh.evaluated_get(deps).matrix_world)[:3,:3] if mesh is not None else np.eye(3)
        try:s=fit(s,pts,top.BASIS@rel@top.BASIS.T)
        except ValueError:s=convex_promotion(s,pts)
    elif s['kind']=='Triangle':
        if len(pts)!=3:s=convex_promotion(s,pts)
        else:s['vertices']=pts.tolist()
    else:s=adapt_convex(s,pts.tolist())
    return apply_shape(mesh,s) if mesh is not None else s

def _new_shape():return dict(kind='Convex',mode='solid',flags=DEFAULTS['convex_flags'],density=1.,convex_radius=0.,max_penetration=DEFAULTS['max_penetration'])

def _instance(g,ob,frame,deps,shapes,sid):
    # Editable native compound leaf; current instance children are authoritative.
    if g['kind']!='Compound':
        meshes=_mesh_children(ob)
        if len(meshes)!=1:raise ValueError('Piece primitive requires one editable mesh: '+ob.name)
        pts=_points(meshes,frame,deps);shapes[sid]=_fit(g,pts,meshes[0],frame,deps);return pts
    templates={i['child']:i for i in g['instances']};out=[];pts=[]
    from .native_compound_model import rigid_instance_fields
    for i,c in enumerate(x for x in ob.children if kind(x)=='INSTANCE'):
        t=templates.get(uid(c));cf=c.evaluated_get(deps).matrix_world;pos,rot=top._rigid(top._matrix(frame.inverted()@cf));key=sid+':'+uid(c)
        if t is None:raise ValueError('New compound instance needs editable geometry: '+c.name)
        pp=_instance(t['geometry'],c,cf,deps,shapes,key);pts.append(pp@rotation_matrix(rot).T+np.asarray(pos))
        x={k:copy.deepcopy(v) for k,v in t.items() if k not in ('child','geometry','rotation','translation','flags')};x.update(rigid_instance_fields(rot,pos,t.get('flags',64)),shape=key);out.append(x)
    if not out:raise ValueError('Empty Piece Compound: '+ob.name)
    s=copy.deepcopy(g);s['instances']=out;shapes[sid]=s;return np.concatenate(pts)

def build_owner(root,body,bid,frame,deps,asset,profile,*,skip_mass=False):
    """Use only current Blender objects and semantic properties, not reflection."""
    from ..havok_part_mass import part_mass
    from .native_compound_model import rigid_instance_fields
    from .blender_destruction_import import connection_input
    from .havok_io.havok_polygon_hull import polygon_hull
    from .havok_io.havok_primitive_compiler import mass_from_geometry
    from .havok_manual_connection import virtual_profile
    from .havok_io.havok_contact_geometry import planar_contact
    info=read(body,OWNER,{})
    nodes=top.descendants(body)
    # Native root Pieces are actual hierarchy records, not duplicate geometry.
    parts_obs=[o for o in nodes if kind(o)=='PIECE' or (kind(o)=='CONVEX' and nearest(o.parent,'PIECE') is None) or o.get('wot_havok_surface_editor')]
    by={uid(o):o for o in parts_obs};parts={};children=defaultdict(list);points={};masses={}
    if len(by)!=len(parts_obs):raise ValueError('Duplicate fracture identity')
    for pid,ob in by.items():
        parent=nearest(ob.parent,'PIECE');par=uid(parent) if parent is not None else None
        if par is not None and par not in by:raise ValueError('Invalid Piece parent')
        children[par].append(pid)
        p=read(ob,PIECE,{})
        if ob.type=='MESH' and kind(ob)!='PIECE':
            # New Parts are mesh nodes, as in the existing Fresh UI.
            # Bake object scale into geometry; the Piece itself has a rigid frame.
            from scipy.spatial.transform import Rotation
            rel=top._matrix(frame.inverted()@ob.evaluated_get(deps).matrix_world)
            pos=[0.,0.,0.];rot=[0.,0.,0.,1.]
        else:pos,rot=top._rigid(top._matrix(frame.inverted()@ob.evaluated_get(deps).matrix_world))
        q=dict(proxy=None,nextDriven=None,material=None,static_shape=copy.deepcopy(STATIC_SHAPE),userData=0,lodMask=0,translationW=.5,**{})
        q.update(p,id=pid,parent=par,translation=pos,rotation=rot,shape=None)
        for k in ('proxy','nextDriven'):
            if q.get(k) not in by:q[k]=None
        parts[pid]=q
    if not parts_obs:
        if info.get('connections') or not info:raise ValueError('Fracture Body has no Parts: '+body.name)
        owner={k:v for k,v in info.items() if k not in ('connections','debris','shapeless','has_parts','mass_scale')};owner.update(body=bid,parts=[],connections=[]);return owner,None,{}
    def relative_points(cid,pid):
        R,T=_relative(parts[cid],parts[pid]);return points[cid]@R.T+T
    def walk(pid):
        o=by[pid];p=parts[pid];kids=children[pid];sid='piece:'+pid;g=read(o,GEOM)
        for c in kids:walk(c)
        of=o.evaluated_get(deps).matrix_world if kind(o)=='PIECE' else frame
        meshes=_mesh_children(o) if kind(o)=='PIECE' else [o]
        if o.get('wot_havok_surface_editor'):
            from .blender_scene_export import surface_shapes
            surfaces,_=surface_shapes(root,[o],[body],deps,None,None,frame=of)
            rows=list(surfaces[body.as_pointer()].values())
            if len(rows)!=1:raise ValueError('Fracture Region must have one Region ID')
            g=rows[0];g.update(density=1.,mesh_mass_policy='solid_or_hull');pts=np.asarray(g['vertices']);asset['shapes'][sid]=g
        elif kids and (g is None or g['kind']=='Compound'):
            # Preserve shapeless native groups; newly authored groups get a
            # derived Compound. Each instance follows the live child transform.
            pts=np.concatenate([relative_points(c,pid) for c in kids])
            if g is None and PIECE in o and read(o,PIECE,{}).get('static_shape') is None:
                points[pid]=pts;return
            g=copy.deepcopy(g or {'kind':'Compound','mass_policy':'sum_nonoverlapping','instances':[]})
            templates={i['child']:i for i in g['instances']};instances=[]
            ordered=[i['child'] for i in g['instances'] if i['child'] in kids]+[c for c in kids if c not in templates]
            for cid in ordered:
                if parts[cid]['shape'] is None:raise ValueError('Compound child is shapeless: '+by[cid].name)
                R,T=_relative(parts[cid],p)
                from scipy.spatial.transform import Rotation
                t=templates.get(cid,templates.get(by[cid].get(ORIGIN),{}));x={k:copy.deepcopy(v) for k,v in t.items() if k not in ('child','geometry','rotation','translation','flags')}
                # Group instances can have independent physical properties.
                # Rebuild that shape from the child's *current* local geometry.
                childshape=parts[cid]['shape']
                if t and t.get('geometry') and t['geometry']['kind']!='Compound':
                    childshape=sid+':'+cid;asset['shapes'][childshape]=_fit(t['geometry'],points[cid],None,None,deps)
                x.update(rigid_instance_fields(Rotation.from_matrix(R).as_quat().tolist(),T,t.get('flags',64)),shape=childshape)
                instances.append(x)
            g['instances']=instances;asset['shapes'][sid]=g
        elif g and g['kind']=='Compound':
            pts=_instance(g,o,of,deps,asset['shapes'],sid)
        else:
            if meshes:pts=_points(meshes,of,deps)
            elif kids:pts=np.concatenate([relative_points(c,pid) for c in kids])
            else:raise ValueError('Part has no geometry: '+o.name)
            g=_fit(g or _new_shape(),pts,meshes[0] if len(meshes)==1 else None,of,deps);asset['shapes'][sid]=g
        points[pid]=pts;p['shape']=sid
        cache=asset['shapes'][sid].get('shape_mass_cache')
        if isinstance(cache,dict) and cache.pop('live_children',False):
            from scipy.spatial.transform import Rotation
            cache['sum_parts']=[]
            for cid in kids:
                if parts[cid]['shape'] is None:raise ValueError('Shapeless child mass contribution')
                R,T=_relative(parts[cid],p);cache['sum_parts'].append(dict(shape=parts[cid]['shape'],rotation=Rotation.from_matrix(R).as_quat().tolist(),translation=T.tolist()))
            if not cache['sum_parts']:asset['shapes'][sid]['shape_mass_cache']='geometry'
        if p.get('static_shape') is None:p['static_shape']=copy.deepcopy(STATIC_SHAPE)
        rid=int(o.get('hk_v93_region_id',-1));pk,mat=profile(root,o,'DESTRUCTION',2,rid)
        if mat is None and not kids and PIECE not in o:pk='default:destruction';mat=copy.deepcopy(DEFAULTS['fracture'])
        p['material']=pk
        if mat is not None:asset.setdefault('_fracture_materials',{})[pk]=mat
        if not kids:
            spec=asset['shapes'][sid];mass=part_mass(o,rid)
            if mass:spec['pro_fixed_mass']=mass
            if mat is not None and PIECE not in o:spec['density']=float(mat['$.density'])
            if not skip_mass and (not info or info.get('mass_scale') is not None):
                from .general_mass import geometry_mass,mesh_mass
                if mass:masses[pid]=mass
                elif spec['kind']=='CompressedMesh':masses[pid]=mesh_mass(spec['vertices'],spec['faces'],spec.get('density',1.),policy='solid_or_hull')['mass']
                elif spec['kind'] in ('Box','Sphere','Cylinder'):
                    from .blender_primitive_import import geometry
                    masses[pid]=geometry_mass(spec['kind'],geometry(spec),spec.get('density',1.))['mass']
                else:masses[pid]=geometry_mass('Convex',{'vertices':pts},spec.get('density',1.),spec.get('convex_radius',0.))['mass']
    for pid in children[None]:walk(pid)
    roots=children[None]
    if len(roots)>1:
        # A new logical root is generated when Parts are added/reparented.
        pid='root:'+bid;sid='piece:'+pid;inst=[]
        for c in roots:
            parts[c]['parent']=pid
            if parts[c]['shape'] is not None:inst.append(dict(shape=parts[c]['shape'],**rigid_instance_fields(parts[c]['rotation'],parts[c]['translation'])))
        if not inst:raise ValueError('No physical root geometry')
        asset['shapes'][sid]=dict(kind='Compound',instances=inst,mass_policy='sum_nonoverlapping')
        parts[pid]=dict(id=pid,parent=None,proxy=None,nextDriven=None,shape=sid,material=None,static_shape=copy.deepcopy(STATIC_SHAPE),userData=0,lodMask=0,translationW=.5,translation=[0,0,0],rotation=[0,0,0,1]);roots=[pid]
    old={frozenset(c['pieces']):c for c in info.get('connections',[])};connections=[];leaves=[p for p in by if not children[p]]
    pairs=read(body,'hk_v59_graph_pairs',[]) if body.get('hk_author_graph_mode','AUTO')!='AUTO' else [[a,b] for i,a in enumerate(leaves) for b in leaves[i+1:] if parts[a]['parent']==parts[b]['parent']]
    def worldpts(k):return points[k]@rotation_matrix(parts[k]['rotation']).T+np.asarray(parts[k]['translation'])
    seen=set()
    for pair in pairs:
        if len(pair)!=2 or pair[0]==pair[1] or any(k not in by for k in pair):continue
        key=frozenset(pair)
        if key in seen:continue
        seen.add(key)
        a,b=pair
        if key in old:
            c=copy.deepcopy(old[key]);src=c.pop('source_plane',None)
            if src is not None:c=connection_input(dict(c,local_plane=src),parts,policy='auto')
            connections.append(c);continue
        if parts[a]['parent']!=parts[b]['parent']:continue
        if a not in leaves or b not in leaves:continue
        pa,pb=worldpts(a),worldpts(b);contact=planar_contact(pa,pb,distance_tolerance=.002)
        if contact is not None:
            connections.append(dict(pieces=pair,auto_contact=True,distance_tolerance=.002,auto_physics=dict(half_width=.001,flags=DEFAULTS['connection_flags'])))
        elif body.get('hk_author_graph_mode','AUTO')!='AUTO':
            mat=asset.get('_fracture_materials',{});da=mat.get(parts[a]['material'],DEFAULTS['fracture']);db=mat.get(parts[b]['material'],DEFAULTS['fracture'])
            connections.append(dict(pieces=pair,**virtual_profile(pa,pb,elasticity_a=da['$.elasticity'],elasticity_b=db['$.elasticity'],flags=DEFAULTS['connection_flags'])))
    topology(list(parts.values()),connections)
    owner={k:copy.deepcopy(v) for k,v in info.items() if k not in ('connections','debris','shapeless','has_parts','mass_scale')}
    owner.setdefault('name',str(body.get('hk_author_label') or body.name));owner.setdefault('uuid',list(struct.unpack('<4I',uuid.uuid5(uuid.NAMESPACE_URL,'editable-owner:'+bid).bytes)));owner.setdefault('flags',0);owner.setdefault('userData',0);owner.setdefault('controller',0)
    owner.update(body=bid,parts=list(parts.values()),connections=connections)
    if not skip_mass and masses:asset.setdefault('_fracture_mass',{})[bid]=float(sum(masses.values()))*float(info.get('mass_scale',1.))
    return owner,parts[roots[0]]['shape'],by


def palette(owners,objects,shapes):
    """Build module-local palettes from live slot selectors. Preserve imported
    identity properties; fresh Parts receive new semantic identity properties."""
    import struct
    from .native_bone_binding import words
    groups=defaultdict(list);by={(oid,p['id']):p for oid,o in owners.items() for p in o['parts']}
    for key,p in by.items():
        ob=objects.get(key[1]);index=int(ob.get('hk_fresh_bone_index',-2)) if ob is not None else -2
        if index==-2:
            if p.get('imported_piece_properties'):
                p['imported_piece_properties']=[v for v in p['imported_piece_properties'] if v['type']!='hkndDestructibleMeshBinding']
            continue
        if index<-2:raise ValueError('Invalid Bone Index')
        groups[int(ob.get(BONE_GROUP,0))].append((index,key,ob))
    meshes=[]
    for _,entries in sorted(groups.items()):
        n=len(entries);explicit={};auto=[]
        for idx,key,ob in entries:
            if idx<0:auto.append((key,ob));continue
            if idx in explicit:raise ValueError('Duplicate Bone Index %s in one mesh'%idx)
            explicit[idx]=(key,ob)
        if set(explicit)-set(range(n)):raise ValueError('Bone slots must be dense 0..%d; adjust missing slots or choose Auto'%(n-1))
        for idx,x in zip(sorted(set(range(n))-set(explicit)),auto):explicit[idx]=x
        mesh=[]
        for idx,(key,ob) in sorted(explicit.items()):
            p=by[key];props=p.setdefault('imported_piece_properties',[]);bindings=[v for v in props if v['type']=='hkndDestructibleMeshBinding']
            if bindings:
                if len(bindings)!=1 or len(bindings[0]['bindings'])!=1:raise ValueError('Unsupported multi-binding Piece')
                bind=bindings[0];old=bind['bindings'][0]['$.drivenBoneIndex'];bind['bindings'][0]['$.drivenBoneIndex']=idx
                if old!=idx and p['userData']==0x04002001+old:p['userData']=0x04002001+idx
            else:
                label=str(ob.get('hk_fresh_bone_name') or 'b%d_BlendBone'%idx)
                physical=words(*key,'physics');driving=words(*key,'binding')
                def up(v):return {'$.propertyKey':61954,**{'$.uuid.data[%d]'%i:x for i,x in enumerate(v)}}
                named=dict(type='hknpDestructionShapeName',key=1,fields={'$.propertyKey':61953},name=label)
                ident=dict(type='hknpDestructionShapeUuid',key=3,fields=up(physical));drive=dict(type='hknpDestructionShapeUuid',key=6,fields=up(driving))
                props.extend([named,ident,drive,dict(type='hkndDestructibleMeshBinding',key=5,fields={'$.partId':n},bindings=[{'$.drivenBoneIndex':idx,**{'$.drivingPieceIdentity.data[%d]'%i:x for i,x in enumerate(driving)}}])]);p['userData']=0x04002001+idx
                if p['shape'] is not None:
                    sh=shapes[p['shape']];sh.setdefault('imported_shape_properties',[]).extend([{k:v for k,v in x.items() if k!='key'} for x in (named,ident)])
            mesh.append(key)
        meshes.append(mesh)
    return meshes


def validate_conversion(plans,remaps,body_ids,modules,ids):
    from .blender_editable_import import _near
    owners={o['body']:(o,a) for m in modules if 'destruction' in m for a in [m['destruction']] for o in a['destruction']['owners'].values()}
    for oldid,plan in plans.items():
        new,a=owners[body_ids[oldid]];old=copy.deepcopy(plan['owner']);remap=remaps[oldid]
        old['body']=body_ids[oldid]
        def canonical(o,shapes,source=False):
            o=copy.deepcopy(o)
            def walk(sid):
                if sid is None:return None
                v=copy.deepcopy(shapes[sid])
                for i in v.get('instances',[]):i['shape']=walk(i['shape'])
                if isinstance(v.get('shape_mass_cache'),dict):
                    for i in v['shape_mass_cache'].get('sum_parts',[]):i['shape']=walk(i['shape'])
                return v
            for p in o['parts']:
                if source:
                    for key in ('id','parent','proxy','nextDriven'):
                        if p.get(key) is not None:p[key]=remap[p[key]]
                    if p.get('material') is not None:p['material']=ids[p['material']]
                p['shape']=walk(p['shape'])
            if source:
                for c in o['connections']:c['pieces']=[remap[k] for k in c['pieces']]
            o['parts'].sort(key=lambda p:p['id']);o['connections'].sort(key=lambda c:tuple(sorted(c['pieces'])))
            return o
        _near(canonical(old,plan['shapes'],True),canonical(new,a['shapes']),'Destruction '+str(oldid))
        meshes=a['destruction'].get('meshes',[])
        for pid,(mi,index) in plan['slots'].items():
            if mi>=len(meshes) or index>=len(meshes[mi]) or meshes[mi][index]!=(body_ids[oldid],remap[pid]):
                raise ValueError('Imported bone target changed during conversion')
        debris=sorted((remap[x['piece']],x['profile']) for x in plan['debris'])
        got=sorted((x['piece'],x['profile']) for x in a['destruction'].get('debris',[]) if x['owner']==body_ids[oldid])
        _near(debris,got,'Debris '+str(oldid))


def repair_connections(root):
    # A duplicated Blender subtree contains copied logical references. Resolve
    # only within that live Body; never attach references across copied owners.
    for body in (o for o in top.descendants(root) if kind(o)=='BODY'):
        if OWNER not in body:continue
        obs=[o for o in top.descendants(body) if o.get('hk_author_uuid')]
        live={uid(o):o for o in obs};orig=defaultdict(list)
        for o in obs:orig[o.get(ORIGIN,uid(o))].append(uid(o))
        def resolve(k):
            if k in live:return k
            v=orig.get(k,[])
            return v[0] if len(v)==1 else None
        info=read(body,OWNER,{})
        def pairs(rows):
            return [dict(c,pieces=p) for c in rows if all(p:=[resolve(k) for k in c['pieces']]) and len(set(p))==2]
        info['connections']=pairs(info.get('connections',[]))
        info['debris']=[dict(c,piece=k) for c in info.get('debris',[]) if (k:=resolve(c['piece']))]
        put(body,OWNER,info)
        put(body,'hk_v59_graph_pairs',[c['pieces'] for c in pairs([{'pieces':p} for p in read(body,'hk_v59_graph_pairs',[])])])
        for ob in obs:
            if PIECE in ob:
                q=read(ob,PIECE);q['id']=uid(ob)
                for k in ('proxy','nextDriven'):
                    if q.get(k) is not None:q[k]=resolve(q[k])
                put(ob,PIECE,q)
            if GEOM in ob:
                g=read(ob,GEOM)
                def walk(g):
                    if not g:return
                    if 'instances' in g:
                        g['instances']=[dict(i,child=k) for i in g['instances'] if (k:=resolve(i['child']))]
                        for i in g['instances']:walk(i.get('geometry'))
                walk(g);put(ob,GEOM,g)
