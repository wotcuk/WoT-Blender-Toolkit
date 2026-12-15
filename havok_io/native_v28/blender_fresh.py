"""Automatic no-source authoring adapter for the existing Parts editor.
Uses semantic input from the current scene and a bundled scalar default profile.
Never loads the imported source or copies seed ITEM records at export.
"""
import copy,json,math,uuid,struct,re
from pathlib import Path
import numpy as np
from collections import defaultdict
from .native_modules import compile_modules
from .blender_data import write_atomic
from .havok_io.havok_contact_geometry import planar_contact
from .blender_mesh_input import extract_objects

DEFAULTS=json.loads(Path(__file__).with_name('authoring_defaults.json').read_text())

def profile(base,overrides):
    p=copy.deepcopy(base)
    for k,v in (overrides or {}).items():
        k='$.'+k
        if k not in p or not math.isfinite(float(v)):raise ValueError('Unsupported physics profile '+k)
        # Native defaults distinguish scalar floats from integer/enum fields.
        # Blender ID properties and old profiles may represent integral values as floats.
        if isinstance(p[k], int):
            if isinstance(v, bool) or not isinstance(v, (int, float, np.integer, np.floating)):
                raise ValueError('Integer required '+k)
            if v != int(v):raise ValueError('Non-integral value for '+k)
            p[k]=int(v)
        else:
            p[k]=float(v)
        if k in ('$.density','$.elasticity') and p[k]<=0:raise ValueError('Positive '+k+' required')
        if k in ('$.dynamicFriction','$.staticFriction','$.friction','$.restitution') and p[k]<0:raise ValueError('Negative '+k)
        if k=='$.restitution' and p[k]>1:raise ValueError('Restitution above one')
    return p

def candidate_pairs(parts, leaves, tolerance=.002):
    """Conservative sweep-and-prune for automatic sibling contacts.
    Only remove pairs whose AABBs are separated by more than tolerance.
    This is independent of reference data and does not truncate the graph.
    """
    groups=defaultdict(list)
    for i in leaves:
        p=parts[i-1];v=np.asarray(p['points'],float)
        if v.ndim!=2 or v.shape[1]!=3 or not len(v) or not np.isfinite(v).all():raise ValueError('Invalid Part vertices')
        groups[p.get('parent',0)].append((i,v.min(axis=0),v.max(axis=0)))
    for group in groups.values():
        if len(group)<2:continue
        axis=int(np.argmax(np.ptp(np.asarray([(lo+hi)/2 for _,lo,hi in group]),axis=0)))
        active=[]
        for i,lo,hi in sorted(group,key=lambda r:(r[1][axis],r[0])):
            active=[r for r in active if r[2][axis]+tolerance>=lo[axis]]
            for j,l,h in active:
                if np.all(lo<=h+tolerance) and np.all(l<=hi+tolerance):yield tuple(sorted((i,j)))
            active.append((i,lo,hi))


def semantic_modules(spec):
    """Adapt the existing editor's semantic part/parent/bone index representation."""
    d=DEFAULTS;module=spec.get('module') or d['module'];name=spec['name'];parts=spec['parts'];mt=spec['export_mode']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_]{0,119}',module):raise ValueError('Invalid module key')
    if mt not in ('STATIC','DESTRUCTIBLE') or not 1<=len(parts)<=65534:raise ValueError('Unsupported empty authoring asset')
    if mt=='STATIC' and (spec.get('edges') or spec.get('motion') or any(x is not None for x in spec.get('destruction_materials',[]))):raise ValueError('Static asset has destruction/motion settings')
    a=dict(name=module,shapes={},bodies={},materials={},motions={},solver=d['solver'],allow_schema_extension=True,allow_experimental_convex_angles=True,use_polygon_hull=True,allow_experimental_auto_connection=True)
    children={i:[] for i in range(len(parts)+1)}
    for i,p in enumerate(parts,1):
        parent=p.get('parent',0)
        if type(parent)!=int or not 0<=parent<i:raise ValueError('Invalid Part parent')
        children[parent].append(i)
    visible_count=sum(p['bone_index']!=-2 for p in parts)
    mats={};ps=[];matlist=spec.get('destruction_materials') or [None]*len(parts)
    if len(matlist)!=len(parts):raise ValueError('Material count mismatch')
    leaves=[i for i in range(1,len(parts)+1) if not children[i]]
    # Geometry for intermediate pieces is derived from the leaf graph, not a duplicate envelope.
    staticshape=dict(shape_type=0,flags=6,shape_tag=65535,user_data=0)
    for i,p in enumerate(parts,1):
        sid='part:'+str(i);pid=str(i);mat=None
        if i in leaves:
            mp=profile(d['fracture'],matlist[i-1]);mat='m:'+pid;mats[mat]=mp
            if 'surface_geometry' in p:
                g=copy.deepcopy(p['surface_geometry']);g.update(density=mp['$.density'],mesh_mass_policy='solid');a['shapes'][sid]=g
            else:a['shapes'][sid]=dict(kind='Convex',vertices=p['points'],density=mp['$.density'],convex_radius=0,max_penetration=d['max_penetration'],flags=d['convex_flags'])
            if p.get('shape_options'):
                a['shapes'][sid].update(p['shape_options'])
                if p['shape_options'].get('convex_radius'):a['allow_experimental_rounded_mass']=True
        else:
            if matlist[i-1] is not None:raise ValueError('Intermediate group cannot use leaf material')
            a['shapes'][sid]=dict(kind='Compound',instances=[{'shape':'part:'+str(j)} for j in children[i]],mass_policy='sum_nonoverlapping')
        ps.append(dict(id=pid,parent=str(p.get('parent',0)),shape=sid,static_shape=staticshape,userData=0,material=mat,lodMask=0,rotation=[0,0,0,1],translation=[0,0,0],translationW=.5,bone_index=p['bone_index'],bone_count=visible_count,bone_label=p.get('bone_name') or p['name']))
        if p['bone_index']==-2:
            for key in ('bone_index','bone_count','bone_label'):ps[-1].pop(key)
    # A one-piece hierarchy has no synthetic Compound parent. This is the
    # structure used by the working single-piece kovan and Easy exporter.
    single=len(parts)==1
    root_shape='part:1' if single else 'root'
    if not single:a['shapes']['root']=dict(kind='Compound',instances=[{'shape':'part:'+str(j)} for j in children[0]],mass_policy='sum_nonoverlapping')
    a['materials']['contact']=profile(d['static_contact'],spec.get('material'))
    a['bodies']['static']=dict(d['static_body'],name='n_'+module,shape=root_shape,motionType=0,material='contact',motion=None,mass=-1,body_flags=d['body_flags'])
    from ..havok_collision_overrides import validate_body
    a['bodies']['static'].update(validate_body(spec.get('body_collision',{})))
    if mt=='STATIC':return [dict(name=module,collision=a,physics=copy.deepcopy(a))]
    # The native resource module may already carry its n_ prefix (e.g. n_wood0_1).
    if module.startswith('n_'):a['bodies']['static']['name']=module
    # AUTO remains contact-only. Explicit Pro pairs may use a virtual breakable link.
    dynamic=copy.deepcopy(a);dynamic['materials']['contact']=profile(d['dynamic_contact'],spec.get('material'));dynamic['motions']['motion']=profile(d['motion'],spec.get('motion'))
    dynamic['bodies']={'dynamic':dict(d['dynamic_body'],name=name,shape=root_shape,motionType=2,material='contact',motion='motion',mass=1.0 if spec.get('pro_piece_mass') else float(spec['mass']),body_flags=d['body_flags'],positionW=1,linearVelocity=list(spec.get('linear_velocity',(0,0,0))),angularVelocity=list(spec.get('angular_velocity',(0,0,0))))}
    dynamic['bodies']['dynamic'].update(validate_body(spec.get('body_collision',{})))
    # Pro Fracture only: leaf mass (kg) or density * solid hull volume.
    # Total Body mass is the sum of physical leaves, never a UI override.
    # Intermediate groups have no independent mass and are not counted twice.
    if spec.get('pro_piece_mass'):
        from .havok_io.havok_polygon_hull import polygon_hull
        from .havok_io.havok_primitive_compiler import mass_from_geometry
        leaf_mass={}
        for i in leaves:
            sh=dynamic['shapes']['part:'+str(i)]
            if sh['kind']=='CompressedMesh':
                from .general_mass import mesh_mass
                props=mesh_mass(sh['vertices'],sh['faces'],sh['density'],policy='solid')
            else:
                g=polygon_hull(sh['vertices']);props=mass_from_geometry('Convex',g,sh['density'])
            explicit=float(parts[i-1].get('mass_kg',0.0))
            if not math.isfinite(explicit) or explicit<0:raise ValueError('Invalid Part mass')
            leaf_mass[i]=explicit or float(props['mass'])
        total=sum(leaf_mass.values())
        if not math.isfinite(total) or total<=0:raise ValueError('Invalid total Part mass')
        for i,value in leaf_mass.items():dynamic['shapes']['part:'+str(i)]['pro_fixed_mass']=value
        dynamic['bodies']['dynamic']['mass']=total
        dynamic['pro_piece_metadata']=True
        for p in ps:p['lodMask']=0 if single else (4 if int(p['id']) in leaves else 0)
    root=dict(id='0',parent=None,shape='root',static_shape=staticshape,userData=0,material=None,lodMask=0,rotation=[0,0,0,1],translation=[0,0,0],translationW=.5)
    explicit=spec.get('edges');pairs=sorted(candidate_pairs(parts,leaves)) if explicit is None else [tuple(e) for e in explicit];seen=set();cs=[]
    for i,j in pairs:
        if i not in leaves or j not in leaves or i==j or tuple(sorted((i,j))) in seen:raise ValueError('Invalid/duplicate custom Connection')
        seen.add(tuple(sorted((i,j))))
        if parts[i-1].get('parent',0)!=parts[j-1].get('parent',0):
            if explicit is not None:raise ValueError('Cross-group Connection unsupported')
            continue
        ct=planar_contact(parts[i-1]['points'],parts[j-1]['points'],distance_tolerance=.002)
        if ct is None:
            if explicit is not None and spec.get('pro_manual_all_pairs'):
                from .havok_manual_connection import virtual_profile
                result=virtual_profile(parts[i-1]['points'],parts[j-1]['points'],
                    elasticity_a=mats['m:'+str(i)]['$.elasticity'],elasticity_b=mats['m:'+str(j)]['$.elasticity'],flags=d['connection_flags'])
                cs.append(dict(pieces=[str(i),str(j)],**result))
                continue
            if explicit is not None:raise ValueError('Custom Connection has no planar contact')
            continue
        if any('surface_geometry' in parts[k-1] for k in (i,j)):
            # Tested native layout: true triangle collision, explicit link from
            # convex core contact proxy. Never replace the collision with hulls.
            from .havok_io.havok_connection_codec import contact_frame
            from .havok_io.havok_connection_band_profile import band_profile
            from .havok_manual_connection import virtual_profile
            try:
                q=band_profile(parts[i-1]['points'],parts[j-1]['points'],ct['point'],contact_frame(ct),half_width=.0001,elasticity_a=mats['m:'+str(i)]['$.elasticity'],elasticity_b=mats['m:'+str(j)]['$.elasticity'],flags=d['connection_flags'])
                link={k:q[k] for k in ('point','frame','profile')}
            except ValueError:
                if explicit is None:continue
                link=virtual_profile(parts[i-1]['points'],parts[j-1]['points'],elasticity_a=mats['m:'+str(i)]['$.elasticity'],elasticity_b=mats['m:'+str(j)]['$.elasticity'],flags=d['connection_flags'])
            cs.append(dict(pieces=[str(i),str(j)],**link))
        else:cs.append(dict(pieces=[str(i),str(j)],auto_contact=True,distance_tolerance=.002,auto_physics=dict(half_width=.001,flags=d['connection_flags'])))
    owner='owner:'+module;words=struct.unpack('<4I',uuid.uuid5(uuid.NAMESPACE_URL,'ares:'+module+':'+name).bytes)
    dynamic['destruction']=dict(world=d['world'],materials=mats,owners={owner:dict(body='dynamic',uuid=list(words),name=name,userData=0,flags=0,controller=0,parts=([dict(ps[0],parent=None)] if single else [root]+ps),connections=cs)},meshes=[[(owner,p['id']) for p in sorted((p for p in ps if 'bone_index' in p),key=lambda x:x['bone_index'])]] if visible_count else [])
    return [dict(name=module,collision=a,physics=copy.deepcopy(a),destruction=dynamic)]

def export_spec(spec,path):
    raw,report=compile_modules(semantic_modules(spec));write_atomic(path,raw);report['export_engine']='V35 new authoring compiler';return report

def export(root,context,path):
    from ..havok_fresh_export import blender_spec
    # Previous UI reader is retained temporarily; its binary writers are NOT called.
    # Surface region handling is not equivalent to convex hulls, so refuse rather
    # than accidentally convert open triangle geometry into a solid.
    if any(o.get('wot_havok_surface_editor') for o in root.children_recursive):raise ValueError('V35 automatic no-source Surface authoring not yet migrated')
    if str(root.get('hk_fresh_auxiliary_mode','')).upper()=='ACTIVE':raise ValueError('V35 auxiliary mode requires migration')
    if sum(o.get('hk_editor_kind')=='BODY' for o in root.children_recursive)>1:raise ValueError('V35 no-source multi-Body authoring requires explicit module configuration')
    # Read the actual current evaluated meshes for ordinary draft Convex leaves.
    # Legacy reader supplies editable physical profiles, labels and parent/bone IDs.
    old={k:root.get(k) for k in ('hk_fresh_export_mode','hk_fresh_geometry_mode')};missing={k for k in old if k not in root}
    try:
        root['hk_fresh_export_mode']='AUTO';root['hk_fresh_geometry_mode']='CONVEX';spec,scene_map=blender_spec(root)
    finally:
        for k,v in old.items():
            if k in missing:del root[k]
            else:root[k]=v
    obs={o.name:o for o in root.children_recursive};deps=context.evaluated_depsgraph_get();frame=root.evaluated_get(deps).matrix_world
    for p,entry in zip(spec['parts'],scene_map['parts']):
        ob=obs.get(entry['source'])
        if entry.get('intermediate'):continue # computed from children
        if ob is None:raise ValueError('Missing live Part: '+entry['source'])
        meshes=[ob] if ob.type=='MESH' else [x for x in ob.children if x.type=='MESH' and x.get('hk_editor_kind')=='CONVEX']
        if not meshes:raise ValueError('V35 authoring expects live Convex mesh: '+entry['source'])
        g=extract_objects(meshes,frame,deps,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0);p['points']=g['vertices']
    return export_spec(spec,path)
