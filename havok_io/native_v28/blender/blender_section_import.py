"""V39 pure Convex section import; live preview materialization is transactional.
Mixed triangle/convex meshes, unsupported properties and shared placements fail closed.
"""
import json
import numpy as np
from scipy.spatial import ConvexHull
from . import blender_rigid_import as ri, blender_topology as top
from .blender_convex_sections import source_sections

def source_plan(raw,m):
    out={}
    for s in source_sections(raw):
        sid=s['shape_item'];v=ri.values(m,sid)
        for k,x in {'$.type':9,'$.dispatchType':3,'$.flags':4,'$.convexRadius':0.,'$.shapeTagCodecInfo':4294967295,'$.numTriangles':0}.items():
            if v[k]!=x:raise ValueError('Unsupported pure section field '+k)
        d=ri.values(m,v['$.data']);sec=d['$.meshTree.sections']
        if any(d[k] for k in ('$.connectivity.headers','$.connectivity.localLinks','$.connectivity.globalLinks')):raise ValueError('Pure section connectivity not migrated')
        if any(ri.values(m,sec,j)['$.flags']!=1 for j in range(m['records'][sec]['count'])):raise ValueError('Mixed section flags')
        if len(s['parts'])!=v['$.numConvexShapes']:raise ValueError('Incomplete pure section coverage')
        opts=dict(kind=s['kind'],user_data=s['user_data']);parts=[]
        from .general_mass import imported_density
        rho=imported_density(m,sid)
        opts['mass_policy']='sum_nonoverlapping'
        if s['kind']=='InternalConvex':
            opts.update(max_vertex_error=.001,density=rho or 1.,precision_policy='external')
        if rho is not None:opts['shape_mass_cache']='geometry'
        from .blender_destruction_live import rows,typ,property_spec
        props=[property_spec(m,x['$.object']) for x in rows(m,v['$.properties.properties']) if typ(m,x['$.object'])!='hknpShapeMassProperties']
        if props:opts['imported_shape_properties']=props
        for part in s['parts']:
            p=np.array(part['vertices'],dtype=float);rank=np.linalg.matrix_rank(p-p[0]);pos=[0.,0.,0.];rotation=[0.,0.,0.,1.];child=sid
            if s['kind']=='InternalConvex':
                t=dict(kind='InternalConvexPart',radius=part['radius'],tag=part['tag'],grid_domain=part['grid_domain'])
            else:
                if part['tag']!=part['shapeTag'] or part['flags'] not in (64,66,70) or part['scale']!=[1,1,1]:raise ValueError('Unsupported External instance transform/tag')
                from .native_compound_model import validate_source_rigid_instance
                validate_source_rigid_instance(ri.values(m,v['$.externShapes'],part['instance']))
                rotation=part['rotation']
                pos=part['translation'];ar=v['$.externShapes'];child=ri.values(m,ar,part['instance'])['$.shape'];cv=ri.values(m,child)
                if part['child_type']=='hknpTriangleShape':
                    t=dict(kind='Triangle',density=1.,flags=cv['$.flags'],user_data=cv['$.userData'],convex_radius=cv['$.convexRadius'],max_penetration=cv['$.maxAllowedPenetration'])
                    if cv['$.properties.properties']:t.update(ri.triangle_cache_template(m,child))
                elif part['child_type'] in ('hknpBoxShape','hknpSphereShape','hknpCylinderShape'):
                    from .blender_primitive_import import template
                    t=template(m,child)
                else:
                    # Same static cache policy as ordinary Convex. Synthetic record adapter only.
                    t=ri.convex_template(m,{'hk_editor_record':json.dumps({'shape':child})},child)
                t.update(shapeTag=part['shapeTag'],destructionTag=part['destructionTag'])
            if rank==3:
                from ..havok_mesh_edit_policy import preview_faces
                try:faces=preview_faces(p)
                except (ValueError,KeyError):faces=ConvexHull(p).simplices.tolist()
            elif rank==2 and len(p)==3:faces=[[0,1,2]]
            elif rank==2 and t['kind'] in ('Convex','InternalConvexPart'):
                from .havok_io.havok_convex_rebuild import planar_convex
                g=planar_convex(p,distance_tolerance=max(np.ptp(p,axis=0).max()*3e-6,1e-7));p=np.asarray(g['vertices']);faces=[list(range(len(p)))]
            elif rank<2 and t['kind']=='Convex' and t.get('mode')=='points':faces=[]
            elif t['kind']=='Sphere' and len(p)==1:faces=[]
            else:raise ValueError('Unsupported pure Convex dimension')
            parts.append(dict(child=child,vertices=p.tolist(),faces=faces,position=pos,rotation=rotation,template=t))
        out[sid]=dict(template=opts,parts=parts,data=v['$.data'])
    return out

def prepare(root,m,raw,*,create,remove,update=lambda:None,errors=(),**kw):
    plans=source_plan(raw,m);made=[];before=root.get('hk_editor_preview_count',0)
    try:
        covered={p['data'] for p in plans.values()}
        if any(e['data_item'] not in covered or e['element']!=0 or 'Opaque section flags=1' not in e['error'] for e in errors):raise ValueError('Unmapped Normal Import geometry error')
        found=set()
        for ob in top.descendants(root):
            if ob.get('hk_editor_kind') not in ('BODY','INSTANCE'):continue
            sid=json.loads(ob['hk_editor_record']).get('shape')
            if sid not in plans:continue
            if sid in found or ob.children:raise ValueError('Shared or occupied pure section placement')
            found.add(sid);s=plans[sid]
            group=create(ob,'Convex Section','COMPOUND_GROUP',sid,None,None,[0,0,0]);made.append(group)
            group['hk_v39_section_shape']=sid;group['hk_v39_section_template']=json.dumps(s['template'])
            for j,p in enumerate(s['parts']):
                leaf=create(group,'Convex Part %d'%j,'CONVEX',p['child'],p['vertices'],p['faces'],p['position'],p['rotation']);made.append(leaf);leaf['hk_v39_section_template']=json.dumps(p['template']);root['hk_editor_preview_count']=root.get('hk_editor_preview_count',0)+1
        if found!=set(plans):raise ValueError('Unmapped pure section placement')
        if kw.get('destruction'):
            from . import blender_destruction_import as di, blender_destruction_live as live
            from .blender_primitive_import import preview
            by={}
            for ob in top.descendants(root):
                if ob.get('hk_editor_kind')=='PIECE':
                    rec=json.loads(ob['hk_editor_record']);by[rec['item'],rec['element']]=ob
            for mod in di.inspect(m):
                for owner in mod['owners']:
                    for part in owner['parts']:
                        if not live.independent_group(m,owner,part['id']):continue
                        ob=by[tuple(part['source'])]
                        if any(c.get('hk_editor_kind')=='CONVEX' for c in ob.children):raise ValueError('Independent group preview already present')
                        vv,ff=preview(m,part['shape_source']);leaf=create(ob,'Independent Group Shape','CONVEX',part['shape_source'],vv,ff,[0,0,0]);made.append(leaf);leaf['hk_v45_independent_group']=True;root['hk_editor_preview_count']=root.get('hk_editor_preview_count',0)+1
        update();report=ri.prepare(root,m,refresh=update,**kw);return report
    except Exception:
        for ob in reversed(made):remove(ob)
        root['hk_editor_preview_count']=before;update();raise

def blender_callbacks(context,root,collection):
    import bpy
    from mathutils import Vector, Matrix
    from ..havok_editor_ui import tagged,_preview_signature
    from .havok_io.havok_blender_bridge import blender_xyz, reverse_face as face
    def create(parent,label,kind,sid,verts,faces,pos,rotation=None):
        mesh=None;ob=None
        try:
            if verts is not None:
                mesh=bpy.data.meshes.new(label);mesh.from_pydata([blender_xyz(p) for p in verts],[],[face(row) for row in faces]);mesh.update()
            ob=bpy.data.objects.new(label,mesh);collection.objects.link(ob);ob.parent=parent;ob.location=Vector(blender_xyz(pos));tagged(ob,root);ob['hk_editor_kind']=kind;ob['hk_editor_record']=json.dumps({'shape':sid});ob.hide_render=True
            if rotation is not None:
                from .havok_io.havok_fracture_compiler import rotation_matrix
                ob.rotation_mode='QUATERNION';ob.rotation_quaternion=Matrix((top.BASIS.T@rotation_matrix(rotation)@top.BASIS).tolist()).to_quaternion()
            if mesh is None:ob.empty_display_size=.05
            else:
                ob['hk_editor_preview_id']='v39:%s'%ob.name
                ob.color=(.4,.7,.5,1.);ob['hk_editor_preview_hash']=_preview_signature(ob)
            return ob
        except Exception:
            if ob is not None:bpy.data.objects.remove(ob,do_unlink=True)
            if mesh is not None and mesh.users==0:bpy.data.meshes.remove(mesh)
            raise
    def remove(ob):
        mesh=ob.data if ob.type=='MESH' else None;bpy.data.objects.remove(ob,do_unlink=True)
        if mesh is not None and mesh.users==0:bpy.data.meshes.remove(mesh)
    return create,remove,context.view_layer.update
