"""Normal Havok source editor. Visual model exporters are intentionally untouched."""
import colorsys
import json
import hashlib
import math
import bpy
from bpy.props import IntProperty, EnumProperty, BoolProperty, FloatProperty, FloatVectorProperty, StringProperty
from mathutils import Matrix, Quaternion, Vector
from . import core, havok_authoring as author, havok_profile_ui as profiles
from .havok_editor_graph import inspect, ref, convex, all_tags, rewrite_tags
from .havok_blender_bridge import blender_xyz
from .havok_stage6_codec import MeshReader
from .havok_native_bodies import map_collision_bodies

TAG='hk_surface_tag'
COLOR='HK Surface IDs'
REGION='HK Shape Regions'
REGION_ID='hk_shape_region'
BASIS=Matrix(((1,0,0,0),(0,0,-1,0),(0,1,0,0),(0,0,0,1)))


def root_of(ob):
    while ob is not None:
        if ob.get('wot_havok_root'):return ob
        ob=ob.parent
    return None


def tagged(ob,root):
    ob['wot_havok_editor_node']=True
    ob['wot_havok_import_mode']='NORMAL'
    ob['wot_havok_source_sha256']=root['wot_havok_source_sha256']
    ob['wot_havok_import_group']=root['wot_havok_import_group']


def color(t):
    if t<0:return (0.22,0.22,0.22,1)
    if t==65535:return (0.45,0.45,0.45,1)
    return (*colorsys.hsv_to_rgb((t*0.61803398875)%1,0.66,0.85),1)


def face_tags(ob):
    if ob.mode=='EDIT':
        import bmesh
        bm=bmesh.from_edit_mesh(ob.data);bm.faces.ensure_lookup_table();bm.faces.index_update()
        layer=bm.faces.layers.int.get(TAG)
        return [int(f[layer]) for f in bm.faces] if layer is not None else None
    a=ob.data.attributes.get(TAG)
    return [int(x.value) for x in a.data] if a else None


def region_rows(root, mesh):
    """One row per original compressed geometry, never infer owner from color/name."""
    from collections import Counter
    names=json.loads(mesh.get('hk_region_names','{}'))
    keys=list(dict.fromkeys(tuple(r['key'][:2]) for r in json.loads(mesh.get('hk_editor_section_owners','[]')) if r.get('key')))
    rows=json.loads(mesh.get('hk_editor_section_owners','[]'))
    bodies=surface_owners(root,mesh)
    counts=Counter(face_values(mesh,REGION_ID))
    result=[]
    for rid,key in enumerate(keys,1):
        refs={tuple(r['body'][:2]) for r in rows if tuple(r.get('key',[])[:2])==key and r.get('body')}
        owners=[b for b in bodies if (record(b).get('item'),record(b).get('element')) in refs or key[0] in json.loads(b.get('hk_editor_surface_refs','[]'))]
        if counts.get(rid,0):result.append((rid,author.label(mesh,names.get(str(rid),'Region %d'%rid),rid),owners,counts[rid]))
    draft=author.draft_regions(root)
    for rid,n in sorted(counts.items()):
        if str(rid) not in draft or not n:continue
        info=draft[str(rid)];own=[b for b in root.children_recursive if b.get('hk_editor_kind')=='BODY' and b.get('hk_author_uuid',b.name)==info.get('owner')]
        result.append((rid,author.label(mesh,info['name'],rid),own,n))
    return result


def face_values(ob, attr, selected=False):
    if ob.mode=='EDIT':
        import bmesh
        bm=bmesh.from_edit_mesh(ob.data);layer=bm.faces.layers.int.get(attr)
        if layer is None:return []
        predicted=author.resolved_edit_regions(ob,bm) if attr==REGION_ID else {}
        return [int(predicted.get(f,f[layer])) for f in bm.faces if not selected or (f.select and not f.hide)]
    a=ob.data.attributes.get(attr)
    return [int(x.value) for x in a.data] if a is not None and not selected else []


def select_surface_faces(context, ob, region=-1, tag=-1):
    import bmesh
    if context.object!=ob or ob.mode!='EDIT' or len(context.objects_in_mode)>1:
        if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
        old=context.object
        if old and old!=ob and old.get('hk_editor_kind') in {'BODY','PIECE','INSTANCE','GROUP','MATERIAL','MOTION','COMPOUND_GROUP','SURFACE_GROUP'}:old.hide_set(True)
        root=root_of(ob)
        if root.get('hk_editor_view')=='CONVEX':apply_view(context,root,'SURFACE')
        select_obj(context,ob)
        bpy.ops.object.mode_set(mode='EDIT')
    author.reconcile_surface(ob)
    if region>=0:ob['hk_author_last_region']=region
    bm=bmesh.from_edit_mesh(ob.data)
    rl=bm.faces.layers.int.get(REGION_ID);tl=bm.faces.layers.int.get(TAG)
    if (region>=0 and rl is None) or (tag>=0 and tl is None):raise ValueError('Missing face attributes; reimport asset')
    context.tool_settings.mesh_select_mode=(False,False,True);bm.select_mode={'FACE'}
    bm.select_history.clear()
    for f in bm.faces:f.select_set(False)
    for e in bm.edges:e.select_set(False)
    for v in bm.verts:v.select_set(False)
    for f in bm.faces:
        if not f.hide and (region<0 or f[rl]==region) and (tag<0 or f[tl]==tag):f.select_set(True)
    bm.select_flush_mode();bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)
    if tag>=0:ob.hk_surface_choice=tag
    paint_colors(ob);show_surface_colors(context);redraw()


class HK_OT_surface_region(bpy.types.Operator):
    bl_idname='object.hk_surface_region';bl_label='Select collision region faces';bl_options={'UNDO'}
    target: StringProperty()
    region: IntProperty(default=-1)
    tag: IntProperty(default=-1)
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode in {'OBJECT','EDIT_MESH'}
    def execute(self,context):
        ob=context.scene.objects.get(self.target)
        if not ob or not ob.get('wot_havok_surface_editor') or root_of(ob) not in roots_of(context.object):return {'CANCELLED'}
        try:select_surface_faces(context,ob,self.region,self.tag)
        except Exception as e:self.report({'ERROR'},str(e));return {'CANCELLED'}
        return {'FINISHED'}


def paint_colors(ob, mode=None):
    mesh=ob.data
    mode=mode or ob.get('hk_color_mode','TAG')
    ob['hk_color_mode']=mode
    attr_name, color_name = (REGION_ID, REGION) if mode=='REGION' else (TAG, COLOR)
    if ob.mode=='EDIT':
        import bmesh
        bm=bmesh.from_edit_mesh(mesh); layer=bm.faces.layers.int.get(attr_name)
        if layer is None:return
        c=bm.loops.layers.float_color.get(color_name) or bm.loops.layers.float_color.new(color_name)
        for f in bm.faces:
            rgba=color(int(f[layer]))
            for loop in f.loops:loop[c]=rgba
        bmesh.update_edit_mesh(mesh,loop_triangles=False,destructive=False)
    else:
        attr=mesh.attributes.get(attr_name)
        if not attr:return
        ca=mesh.color_attributes.get(color_name) or mesh.color_attributes.new(name=color_name,type='FLOAT_COLOR',domain='CORNER')
        for p in mesh.polygons:
            rgba=color(int(attr.data[p.index].value))
            for lp in p.loop_indices:ca.data[lp].color=rgba
    # Use the attribute for Solid shading. Real native material slots stay intact.
    for i,a in enumerate(mesh.color_attributes):
        if a.name==color_name:mesh.color_attributes.active_color_index=i;break


def install_surface(ob, raw, graph=None):
    from . import havok_normal
    meta=havok_normal._read_meta(ob)
    tags=all_tags(MeshReader(raw))
    owner_map=map_collision_bodies(raw)['bindings']
    from .havok_native_materials import map_collision_materials
    material_map=map_collision_materials(raw)['bindings']
    ob['hk_region_contact_map']=json.dumps({str(k):list(v) for k,v in material_map.items()})
    ob['hk_editor_section_owners']=json.dumps([{'key':row['key'],'body':owner_map.get(row['key'][0],None)} for row in meta['rows']])
    values=[-1]*len(ob.data.polygons)
    regions=[0]*len(ob.data.polygons)
    region_names={}; region_ids={}
    body_names={(b['item'],b['element']):b['name'] for b in (graph or {}).get('bodies',[])}
    for row in meta['rows']:
        data=tags.get(tuple(row['key']))
        key=tuple(row['key'][:2])
        if key not in region_ids:
            rid=len(region_ids)+1;region_ids[key]=rid
            owner=owner_map.get(key[0]);label=body_names.get(tuple(owner[:2])) if owner else None
            region_names[str(rid)]=(label+' | ' if label else '')+'Shape %d:%d'%key
        for fid in row['source_face_ids']:regions[fid-1]=region_ids[key]
        if data is None:continue
        # Face IDs are one-based, primitive positions include reserved slots.
        for fid,idx in zip(row['source_face_ids'],row.get('primitive_positions',[])):
            values[fid-1]=data[idx]
    core._face_int_attribute(ob.data,TAG,values)
    core._face_int_attribute(ob.data,REGION_ID,regions)
    ob['hk_region_names']=json.dumps(region_names)
    ob['wot_havok_surface_editor']=True
    # Default to distinct region colors when all native tags are identical.
    paint_colors(ob,'REGION' if len(set(values))<=1 and len(region_ids)>1 else 'TAG')


def surface_plan(ob, raw, snaps):
    """Do not let topology changes silently transfer heterogeneous tags."""
    from . import havok_normal
    from .havok_stage6_codec import MeshReader
    meta=havok_normal._read_meta(ob); current=face_tags(ob)
    if current is None:
        if ob.get('wot_havok_surface_editor'):raise ValueError('Missing surface tag attribute; reimport')
        return {}  # legacy blend
    verts,polys,ids,sections,face_ids,mat_ids=havok_normal._geometry(ob)
    tags=all_tags(MeshReader(raw)); plan={}
    rows=meta['rows']; snapshots={tuple(s[k] for k in ('data_item','element','section')):s for s in snaps}
    assoc=havok_normal._assign_faces(rows,verts,polys,ids,sections,face_ids,mat_ids,list(ob.data.materials))
    for ri,row in enumerate(rows,1):
        key=tuple(row['key']); old=tags.get(key); snap=snapshots[key]
        source_ids=row['source_face_ids']; positions=row.get('primitive_positions',[])
        entries=sorted(assoc.get(ri,[])); new_ids=[face_ids[i] for i,_ in entries]
        same_topology=(new_ids==source_ids and snap['vertex_orig_ids']==list(range(1,len(row['vertex_ids'])+1)) and [list(f) for f in snap['faces']]==row['original_faces'])
        if old is None:
            if any(current[i]!=-1 for i,_ in entries) or not same_topology:raise ValueError('Unresolved surface tag layout; only original topology can be preserved: '+str(key))
            continue
        if len(positions)!=len(source_ids):raise ValueError('Missing primitive mapping; reimport Havok')
        if not same_topology:
            if len(set(old))!=1 or any(current[i]!=old[0] and not (current[i]==0 and face_ids[i] not in source_ids) for i,_ in entries):
                raise ValueError('Tagged or reassigned faces require unchanged primitive topology: '+str(key))
            continue  # original one-run writer preserves the uniform tag
        new=list(old)
        for (i,_),p in zip(entries,positions):new[p]=current[i]
        if new!=old:plan[key]=new
    return plan


def _transform(pos,rot,scale=(1,1,1)):
    p=Vector(pos[:3]); q=Quaternion((rot[3],rot[0],rot[1],rot[2]))
    if sum(x*x for x in q)<1e-16:raise ValueError('Invalid quaternion')
    q.normalize()
    return BASIS @ Matrix.LocRotScale(p,q,Vector(scale)) @ BASIS.inverted()


def _empty(collection,root,parent,name,kind,record):
    ob=bpy.data.objects.new(name,None);collection.objects.link(ob);ob.parent=parent
    ob.empty_display_type='PLAIN_AXES';ob.empty_display_size=.12
    tagged(ob,root);ob['hk_editor_kind']=kind
    ob['hk_editor_record']=json.dumps(record,separators=(',',':'))
    ob.lock_location=(True,)*3;ob.lock_rotation=(True,)*3;ob.lock_scale=(True,)*3
    fields={}
    for i,(path,value) in enumerate(record.get('values',{}).items()):
        k='hk_value_%02d'%i; ob[k]=value;fields[path]=k
        ob.id_properties_ui(k).update(description=path)
    ob['hk_editor_fields']=json.dumps(fields)
    return ob


def _preview_signature(ob):
    payload=[[[float(x) for x in r] for r in ob.matrix_basis], [list(v.co) for v in ob.data.vertices], [list(p.vertices) for p in ob.data.polygons]]
    return hashlib.sha256(json.dumps(payload,separators=(',',':')).encode()).hexdigest()


def build_graph(root, collection, raw, made, graph_data=None, compressed_owners=None):
    rd,g=graph_data or inspect(raw);body_objs={};piece_objs={};preview_count=0
    compressed_owners=compressed_owners or {}
    def make(parent,label,kind,rec):
        ob=_empty(collection,root,parent,label,kind,rec);made.append(ob);return ob
    def hull(parent,shape_ref,label,depth=0):
        nonlocal preview_count
        if not shape_ref or depth>24:return
        it=rd.item(shape_ref)
        if it['count']!=1:return
        s=rd.read(shape_ref)[0]
        if it['type']=='hknpCompoundShape':
            for i,inst in enumerate(rd.read(ref(s.get('instances',{}),'elements'))):
                child=ref(inst,'shape')
                # Free slots are not live shape instances.
                if not child:continue
                p=inst.get('translation');sc=inst.get('scale');rot=inst.get('rotation')
                if not isinstance(p,dict) or not isinstance(sc,dict) or not rot:continue
                tr=make(parent,'Instance %d'%i,'INSTANCE',{'shape':child,'shape_tag':inst.get('shapeTag')})
                tr.matrix_basis=_transform([p[k] for k in 'xyz'],rot,[sc[k] for k in 'xyz'])
                hull(tr,child,label,depth+1)
        elif it['type'] in ('hknpConvexShape','hknpBoxShape','hknpTriangleShape') and 'hull' in s:
            try: v,f=convex(rd,s)
            except ValueError:return
            mesh=bpy.data.meshes.new(label+' Hull');mesh.from_pydata([blender_xyz(p) for p in v],[],f);mesh.update()
            ob=bpy.data.objects.new(label+' | Convex preview',mesh);collection.objects.link(ob);ob.parent=parent;made.append(ob)
            tagged(ob,root);ob['hk_editor_kind']='CONVEX';tag=record(parent).get('shape_tag')
            from .havok_convex_rebuild import dependency_reason
            reason=dependency_reason(rd,shape_ref,s) if it['type']=='hknpConvexShape' else 'special shape subtype'
            ob['hk_editor_record']=json.dumps({'shape':shape_ref,'shape_type':it['type'],'shape_tag':tag,'rebuild_dependency':reason})
            ob['hk_editor_preview_hash']=_preview_signature(ob);ob['hk_editor_preview_id']='%d'%preview_count
            ob.hide_render=True;ob.display_type='SOLID';ob.color=color(tag) if isinstance(tag,int) and tag!=65535 else (*colorsys.hsv_to_rgb((preview_count*.61803398875)%1,.58,.8),1)
            ca=mesh.color_attributes.new(name='HK Convex Color',type='FLOAT_COLOR',domain='CORNER')
            ca.data.foreach_set('color',list(ob.color)*len(mesh.loops))
            mesh.color_attributes.active_color_index=0
            ob.lock_location=(False,)*3;ob.lock_rotation=(False,)*3;ob.lock_scale=(False,)*3
            preview_count+=1
    for r in g['bodies']:
        # Retain the placeholder record, but do not pretend it is a dynamic body.
        ob=make(root,'Body %s [%d:%d]'%(r['name'] or 'unnamed',r['item'],r['element']),'BODY',r)
        ob['hk_editor_surface_refs']=json.dumps(sorted(compressed_owners.get((r['item'],r['element']),())))
        ob.matrix_basis=_transform(r['position'],r['orientation']);body_objs[(r['item'],r['element'])]=ob
        # Move only dynamic, non-compressed bodies. Compressed geometry is a merged
        # editable mesh with independent placement frames; moving its body alone is unsafe.
        if r.get('motion_switchable') and (r['item'],r['element']) not in compressed_owners and (r['shape'] or any(p.get('body') and tuple(p['body'])==(r['item'],r['element']) for p in g['pieces'])):
            ob['hk_editor_can_move']=True;ob.lock_location=(False,)*3;ob.lock_rotation=(False,)*3
            ob.rotation_mode='QUATERNION'
        ob.empty_display_size=.07
        if r['shape']:hull(ob,r['shape'],r['name'] or 'Body')
    for kind,key in [('MOTION','motions'),('MATERIAL','materials')]:
        if not g[key]:continue
        group=make(root,'Shared '+key,'GROUP',{})
        for r in g[key]:
            ob=make(group,'%s %d:%d'%(kind.title(),r['item'],r['element']),kind,r)
            ob.empty_display_size=.04
    # Hierarchy transforms are explicitly hierarchy-relative, not parent-local.
    for r in g['pieces']:
        parent=body_objs.get(tuple(r['body'] or ()),root)
        if r['parent']!=65535:parent=piece_objs.get((r['item'],r['parent']),parent)
        ob=make(parent,r['name'],'PIECE',r);piece_objs[(r['item'],r['element'])]=ob
        if r['transform']:
            t=r['transform'];mat=_transform(t['translation'],t['rotation'])
            if parent.get('hk_editor_kind')=='PIECE':
                p=json.loads(parent['hk_editor_record']).get('transform')
                if p:mat=_transform(p['translation'],p['rotation']).inverted() @ mat
            ob.matrix_basis=mat
        # Compound root duplicates its children; don't display it a second time.
        if not any(x['item']==r['item'] and x['parent']==r['element'] for x in g['pieces']):hull(ob,r['shape'],r['name'])
    author.init_destruction(root,g)
    try:profiles.init(root,raw)
    except Exception as exc:
        root['hk_profile_catalog_error']=str(exc)
        print('[Havok V4.4] Profile catalog unavailable:',exc)
    root['hk_editor_preview_count']=preview_count
    root['hk_editor_graph_count']=len(g['bodies'])+len(g['motions'])+len(g['materials'])+len(g['pieces'])
    for ob in made:
        if ob.get('wot_havok_editor_node') and ob.type=='EMPTY':
            ob['hk_editor_transform']=json.dumps([list(r) for r in ob.matrix_basis])


def collect_convex_changes(root):
    """Mesh and local Object transforms are baked into native hull coordinates."""
    changes={};all_instances={}
    for ob in root.children_recursive:
        if ob.get('hk_editor_kind')!='CONVEX' or ob.get('hk_author_draft'):continue
        sid=record(ob).get('shape')
        if not sid:continue
        changed=_preview_signature(ob)!=ob.get('hk_editor_preview_hash')
        all_instances.setdefault(sid,[]).append((ob,changed))
    for sid,instances in all_instances.items():
        if not any(hit for _,hit in instances):continue
        if len(instances)!=1:raise ValueError('Convex ITEM %d is shared; instance-specific native cloning is required'%sid)
        ob=instances[0][0]
        if ob.mode=='EDIT':ob.update_from_editmode()
        transform=BASIS.inverted() @ ob.matrix_basis
        verts=[tuple(transform @ v.co) for v in ob.data.vertices]
        faces=[tuple(p.vertices) for p in ob.data.polygons]
        changes[sid]=(verts,faces)
    return changes

def collect_edits(root):
    edits=[];seen=set();preview_ids=set(); record_ids=set(); count=0
    for ob in root.children_recursive:
        if not ob.get('wot_havok_editor_node'):continue
        if ob.get('wot_havok_import_group')!=root.get('wot_havok_import_group'):raise ValueError('Foreign Havok graph object')
        kind=ob.get('hk_editor_kind')
        if kind=='CONVEX':
            if ob.mode=='EDIT':raise ValueError('Exit convex preview Edit Mode before export')
            # Geometry changes are handled by the dedicated native convex writer below.
            ident=ob.get('hk_editor_preview_id')
            if ident in preview_ids:raise ValueError('Duplicated convex preview')
            preview_ids.add(ident);continue
        saved=ob.get('hk_editor_transform')
        rec=json.loads(ob.get('hk_editor_record','{}')); fields=json.loads(ob.get('hk_editor_fields','{}'))
        if saved and any(abs(a-b)>1e-6 for ra,rb in zip(json.loads(saved),ob.matrix_basis) for a,b in zip(ra,rb)):
            old=Matrix(json.loads(saved));new=ob.matrix_basis
            if kind!='BODY' or not ob.get('hk_editor_can_move'):
                raise ValueError('Unsupported physics node transform: '+ob.name)
            # Body transforms are rigid. Shape scale must be rebuilt, not stored in a quaternion.
            m=new.to_3x3(); gram=m.transposed() @ m
            if abs(m.determinant()-1)>1e-5 or any(abs(gram[i][j]-(1 if i==j else 0))>1e-5 for i in range(3) for j in range(3)):
                raise ValueError('Body must have unit scale and no shear: '+ob.name)
            if (new.translation-old.translation).length>1e-6:
                xyz=BASIS.inverted().to_3x3() @ new.translation
                for i,v in enumerate(xyz):
                    if not math.isfinite(v):raise ValueError('Invalid body position')
                    edits.append({'item':rec['item'],'element':rec['element'],'path':'position[%d]'%i,'value':float(v)})
            if any(abs(old[i][j]-new[i][j])>1e-6 for i in range(3) for j in range(3)):
                q=(BASIS.inverted() @ new @ BASIS).to_quaternion();q.normalize()
                src=rec['orientation'];before=Quaternion((src[3],src[0],src[1],src[2]))
                if q.dot(before)<0:q.negate()
                for i,v in enumerate((q.x,q.y,q.z,q.w)):
                    edits.append({'item':rec['item'],'element':rec['element'],'path':'orientation[%d]'%i,'value':float(v)})
        if kind in ('BODY','MOTION','MATERIAL','PIECE'):
            ident=(kind,rec.get('item'),rec.get('element'),rec.get('asset'))
            if ident in record_ids:raise ValueError('Duplicated Havok physics node: '+ob.name)
            record_ids.add(ident);count+=1
        for path,k in fields.items():
            orig=rec['values'][path];val=ob.get(k,orig)
            if val==orig:continue
            if not isinstance(val,(int,float)) or not math.isfinite(val):raise ValueError('Invalid '+path)
            if path=='motionType' and (not rec.get('motion_switchable') or type(val)!=int or val not in (0,2)):
                raise ValueError('Unsupported motion type conversion: '+ob.name)
            if path=='mass' and val<=0 and (motion_type(ob)==2 or val!=orig):raise ValueError('Body mass must be positive')
            if path in ('linearDamping','angularDamping','dynamicFriction','staticFriction') and val<0:raise ValueError('Negative '+path)
            if path=='restitution' and not 0<=val<=1:raise ValueError('Restitution outside [0,1]')
            ident=(rec['item'],rec['element'],path)
            if ident in seen:raise ValueError('Duplicated editor field '+str(ident))
            seen.add(ident);edits.append({'item':ident[0],'element':ident[1],'path':path,'value':val})
    if len(preview_ids)!=root.get('hk_editor_preview_count',0) or count!=root.get('hk_editor_graph_count',0):raise ValueError('Missing or duplicated Havok graph records; reimport')
    return edits


class HK_OT_surface_view(bpy.types.Operator):
    bl_idname='object.hk_surface_view';bl_label='Show Surface ID Colors'
    @classmethod
    def poll(cls,context):
        return bool(context.object and context.object.get('wot_havok_surface_editor'))
    def execute(self,context):
        paint_colors(context.object)
        show_surface_colors(context)
        return {'FINISHED'}


class HK_OT_surface_assign(bpy.types.Operator):
    bl_idname='object.hk_surface_assign';bl_label='Assign Existing Surface Tag';bl_options={'UNDO','REGISTER'}
    def execute(self,context):
        import bmesh
        from . import havok_normal
        from .havok_stage6_codec import MeshReader
        ob=context.object
        try:
            if ob.mode!='EDIT':raise ValueError('Select faces in Edit Mode')
            bm=bmesh.from_edit_mesh(ob.data);a=bm.faces.layers.int.get(TAG);s=bm.faces.layers.int.get('hk_normal_section')
            if a is None or s is None:raise ValueError('Missing source face attributes')
            if ob.get('hk_author_draft'):
                for f in bm.faces:
                    if f.select and not f.hide:f[a]=int(ob.hk_surface_choice)
                paint_colors(ob,'TAG');show_surface_colors(context);return {'FINISHED'}
            rows=havok_normal._read_meta(ob)['rows'];tag=int(ob.hk_surface_choice)
            allsrc=all_tags(MeshReader(core._load_embedded_source(ob)))
            selected=[f for f in bm.faces if f.select and not f.hide]
            if not selected:raise ValueError('No selected faces')
            for f in selected:
                ri=int(f[s])-1
                if not 0<=ri<len(rows):raise ValueError('Face has no source section')
                key=tuple(rows[ri]['key'])
                if allsrc.get(key) is None or tag not in {v for k,vs in allsrc.items() if k[:2]==key[:2] for v in (vs or [])}:raise ValueError('Tag is not an existing tag of this collision mesh')
            for f in selected:f[a]=tag
            paint_colors(ob,'TAG');show_surface_colors(context);return {'FINISHED'}
        except Exception as e:self.report({'ERROR'},str(e));return {'CANCELLED'}


def show_surface_colors(context):
    for area in (context.screen.areas if context.screen else []):
        if area.type=='VIEW_3D':
            shading=area.spaces.active.shading
            shading.type='SOLID';shading.color_type='VERTEX'
            area.spaces.active.overlay.show_relationship_lines=False
            area.tag_redraw()


def roots_of(ob):
    if not ob:return []
    root=root_of(ob)
    if root and root.get('wot_havok_import_mode')=='NORMAL':return [root]
    if ob.get('wot_havok_tank_root'):
        return [o for o in ob.children if o.get('wot_havok_root') and o.get('wot_havok_import_mode')=='NORMAL']
    return []


def editor_poll(context):
    ob=context.object
    return bool(ob and (context.mode!='OBJECT' or ob.select_get()) and roots_of(ob))


def record(ob):return json.loads(ob.get('hk_editor_record','{}'))


def body_of(ob):
    while ob:
        if ob.get('hk_editor_kind')=='BODY':return ob
        ob=ob.parent
    return None


def ancestor_of_kind(ob,kind):
    while ob:
        if ob.get('hk_editor_kind')==kind:return ob
        ob=ob.parent
    return None


def piece_of(ob):return ancestor_of_kind(ob,'PIECE')


def piece_shapes(piece):
    # A child piece has its own binding, not its parent's binding.
    return [o for o in piece.children_recursive if o.get('hk_editor_kind')=='CONVEX' and piece_of(o)==piece]


class HK_OT_related(bpy.types.Operator):
    bl_idname='object.hk_related';bl_label='Select associated Havok object'
    target: StringProperty()
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode=='OBJECT'
    def execute(self,context):
        ob=context.scene.objects.get(self.target)
        if ob is None or root_of(ob) not in roots_of(context.object):return {'CANCELLED'}
        root=root_of(ob)
        if ob.get('hk_editor_kind')=='CONVEX' and root.get('hk_editor_view')!='CONVEX':apply_view(context,root,'CONVEX')
        elif ob.get('hk_editor_kind')=='PIECE' and root.get('hk_editor_view')=='SURFACE':apply_view(context,root,'CONVEX')
        elif ob.get('wot_havok_surface_editor'):apply_view(context,root,'SURFACE')
        if ob.get('hk_editor_kind')=='BODY':context.scene.hk_editor_tab='BODIES'
        elif ob.get('wot_havok_surface_editor'):context.scene.hk_editor_tab='SURFACES'
        elif ob.get('hk_editor_kind') in {'CONVEX','PIECE','INSTANCE'}:context.scene.hk_editor_tab='PARTS'
        old=context.object
        if old!=ob and old and old.get('hk_editor_kind') in {'BODY','PIECE','INSTANCE','GROUP','MATERIAL','MOTION','COMPOUND_GROUP','SURFACE_GROUP'}:old.hide_set(True)
        select_obj(context,ob);return {'FINISHED'}


def related_button(layout,ob,text,icon='OBJECT_DATA'):
    row=layout.row();row.enabled=bpy.context.mode=='OBJECT'
    row.operator('object.hk_related',text=text,icon=icon).target=ob.name


def velocity(ob, key):
    fields=json.loads(ob.get('hk_editor_fields','{}'))
    keys=[fields.get('%s[%d]'%(key,i)) for i in range(3)]
    if not all(keys):return None
    x,y,z=(float(ob[k]) for k in keys)
    return Vector((x,-z,y))


def set_velocity(ob,key,value):
    fields=json.loads(ob.get('hk_editor_fields','{}'))
    v=(value[0],value[2],-value[1])
    for i,x in enumerate(v):
        k=fields.get('%s[%d]'%(key,i))
        if k is not None:ob[k]=float(x)
    redraw()


def angular_spherical(ob):
    w=velocity(ob,'angularVelocity')
    if w is not None and w.length>1e-8:
        return w.length, (math.atan2(w.y,w.x) if math.hypot(w.x,w.y)>1e-8 else float(ob.get('hk_spin_phi_hint',0.))), math.acos(max(-1.,min(1.,w.z/w.length)))
    return 0.,float(ob.get('hk_spin_phi_hint',0.)),float(ob.get('hk_spin_theta_hint',0.))


def set_angular_spherical(ob,index,value):
    vals=list(angular_spherical(ob));vals[index]=float(value)
    speed,phi,theta=vals
    ob['hk_spin_phi_hint']=phi;ob['hk_spin_theta_hint']=theta
    set_velocity(ob,'angularVelocity',(speed*math.sin(theta)*math.cos(phi),speed*math.sin(theta)*math.sin(phi),speed*math.cos(theta)))


def redraw():
    wm=bpy.context.window_manager
    if wm:
        for w in wm.windows:
            for area in w.screen.areas:
                if area.type=='VIEW_3D':area.tag_redraw()


def _redraw_update(self, context):
    redraw()

def _advanced_update(self, context):
    if not self.hk_editor_advanced:
        self.hk_editor_material_open=False
        self.hk_editor_motion_open=False
    redraw()


def view_nodes(root):return list(root.children_recursive)


def apply_view(context,root,mode):
    root['hk_editor_view']=mode
    current=context.object
    for ob in view_nodes(root):
        kind=ob.get('hk_editor_kind')
        if kind=='CONVEX':
            ob.hide_set(mode!='CONVEX')
        elif ob.get('wot_havok_surface_editor') or ob.get('wot_havok_normal_mesh'):
            ob.hide_set(mode=='CONVEX')
        elif kind in {'GROUP','MATERIAL','MOTION','INSTANCE','PIECE','BODY','COMPOUND_GROUP','SURFACE_GROUP'}:
            ob.hide_set(ob!=current)
    redraw()


def prepare_view(context,root):
    has_surface=any(o.get('wot_havok_normal_mesh') for o in root.children_recursive)
    apply_view(context,root,'SURFACE' if has_surface else 'CONVEX')
    show_surface_colors(context)


def select_obj(context,ob):
    if context.mode!='OBJECT':raise ValueError('Exit Edit Mode first')
    for o in list(context.selected_objects):o.select_set(False)
    ob.hide_set(False);ob.select_set(True);context.view_layer.objects.active=ob
    redraw()


class HK_OT_graph_view(bpy.types.Operator):
    bl_idname='object.hk_graph_view';bl_label='Havok View'
    action: EnumProperty(items=[(x,x.title(),'') for x in ('SURFACE','CONVEX','OVERLAY','ROOT','HIDE','SHOW')])
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode=='OBJECT'
    def execute(self,context):
        roots=roots_of(context.object)
        action={'HIDE':'SURFACE','SHOW':'OVERLAY'}.get(self.action,self.action)
        if action=='ROOT':select_obj(context,roots[0]);return {'FINISHED'}
        if action in {'SURFACE','CONVEX'}:context.scene.hk_editor_tab='SURFACES' if action=='SURFACE' else 'PARTS'
        active=context.object
        for r in roots:apply_view(context,r,action)
        if len(roots)==1:
            root=roots[0]
            if action=='SURFACE':
                found=next((o for o in root.children_recursive if o.get('wot_havok_normal_mesh')),None)
                if found:select_obj(context,found)
                else:select_obj(context,root);self.report({'INFO'},'No compressed mesh in this file')
            elif active is None or active.hide_get():select_obj(context,root)
        show_surface_colors(context);return {'FINISHED'}


_SEARCH_ITEMS=[]
def search_nodes(self,context):
    global _SEARCH_ITEMS
    _SEARCH_ITEMS=[]
    for root in roots_of(context.object):
        for ob in root.children_recursive:
            kind=ob.get('hk_editor_kind')
            if kind==self.kind or (self.kind=='PART' and (kind=='PIECE' or (kind=='CONVEX' and piece_of(ob) is None))):
                r=record(ob);label=r.get('name') or ob.name
                if self.kind=='PART':label+='  |  '+('Piece' if kind=='PIECE' else 'Shape')
                if self.kind=='BODY':label+='  |  '+str(r.get('values',{}).get('mass','?'))+' kg'
                _SEARCH_ITEMS.append((ob.name,label,root.name+' / '+ob.name))
    return _SEARCH_ITEMS


class HK_OT_pick(bpy.types.Operator):
    bl_idname='object.hk_pick';bl_label='Find Havok Object';bl_property='target'
    kind: EnumProperty(items=[(k,k.title(),'') for k in ('BODY','CONVEX','PIECE','PART','MATERIAL','MOTION')])
    target: EnumProperty(items=search_nodes)
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode=='OBJECT'
    def invoke(self,context,event):
        if not search_nodes(self,context):self.report({'INFO'},'No records of this type');return {'CANCELLED'}
        context.window_manager.invoke_search_popup(self);return {'RUNNING_MODAL'}
    def execute(self,context):
        ob=bpy.data.objects.get(self.target)
        if ob is None or root_of(ob) not in roots_of(context.object):return {'CANCELLED'}
        root=root_of(ob)
        if ob.get('hk_editor_kind')=='CONVEX':apply_view(context,root,'CONVEX')
        elif context.object!=ob and context.object and context.object.get('hk_editor_kind') not in {None,'CONVEX'}:context.object.hide_set(True)
        select_obj(context,ob);return {'FINISHED'}


# Presentation tree only. Native records and export ownership remain unchanged.
def physics_tree(root):
    surfaces=[o for o in root.children_recursive if o.get('wot_havok_surface_editor') or o.get('wot_havok_normal_mesh')]
    owners=[(mesh,region_rows(root,mesh)) for mesh in surfaces]
    def region_node(mesh,rid,name,ms,n):
        return (mesh,name+' | %d faces'%n,'REGION',[],rid)
    def branch(ob):
        kind=ob.get('hk_editor_kind')
        kids=[]
        for child in ob.children:kids.extend(branch(child))
        rec=record(ob)
        if kind=='COMPOUND_GROUP':return [(ob,author.label(ob,ob.name),'COMPOUND',kids)]
        if kind=='PIECE':
            label=author.label(ob,rec.get('name') or ob.name)
            if len(kids)==1 and kids[0][2]=='GEOMETRY':kids=[]
            if kids and ob.parent and ob.parent.get('hk_editor_kind')=='BODY' and record(ob.parent).get('name')==label:
                label='Destruction root (%d)'%len(kids)
            return [(ob,label,'COMPOUND' if kids else 'PART',kids)]
        if kind=='CONVEX':
            label=author.label(ob,ob.name.rsplit(' | Convex preview',1)[0])
            if ob.parent and ob.parent.get('hk_editor_kind')=='INSTANCE':
                label=ob.parent.name+' | '+label
            return [(ob,label,'GEOMETRY',[])]
        if kind=='INSTANCE':
            if len(kids)==1 and kids[0][2]=='GEOMETRY':return kids
            return [(ob,ob.name,'COMPOUND',kids)] if kids else []
        if kind=='BODY':
            for mesh,regions in owners:
                for rid,name,ms,n in regions:
                    if len(ms)==1 and ms[0]==ob:kids.append(region_node(mesh,rid,name,ms,n))
            label,typ=body_label(ob)
            # Native identifiers are retained to distinguish equal names.
            return [(ob,label,'BODY',kids)]
        return []
    result=[]
    for ob in root.children:result.extend(branch(ob))
    # A combined editor is not a new native shape instance. Never duplicate it
    # under multiple owners and never invent ownership when mapping is absent.
    for mesh,regions in owners:
        unresolved=[region_node(mesh,rid,name,ms,n) for rid,name,ms,n in regions if len(ms)!=1]
        if unresolved or not regions:
            result.append((mesh,'Shared / unresolved mesh regions','SURFACE',unresolved))
    return result


def shared_shape_users(root,ob):
    if ob.get('hk_editor_kind')!='CONVEX':return []
    sid=record(ob).get('shape')
    if not sid:return []
    return [o for o in root.children_recursive if o!=ob and o.get('hk_editor_kind')=='CONVEX' and record(o).get('shape')==sid]


class HK_OT_tree_node(bpy.types.Operator):
    bl_idname='object.hk_tree_node';bl_label='Select or expand Havok part'
    target: StringProperty()
    action: EnumProperty(items=[('EXPAND','Expand',''),('COLLAPSE','Collapse',''),('SELECT','Select part',''),('GROUP','Select and expand group','')])
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode in {'OBJECT','EDIT_MESH'}
    def execute(self,context):
        ob=context.scene.objects.get(self.target)
        if ob is None or root_of(ob) not in roots_of(context.object):return {'CANCELLED'}
        if self.action in {'EXPAND','COLLAPSE'}:
            ob['hk_tree_open']=self.action=='EXPAND';_TREE_OPEN[(root_of(ob).as_pointer(),ob.name)]=self.action=='EXPAND';redraw();return {'FINISHED'}
        if self.action=='GROUP':
            ob['hk_tree_open']=True;_TREE_OPEN[(root_of(ob).as_pointer(),ob.name)]=True
        if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
        root=root_of(ob);old=context.object
        k=ob.get('hk_editor_kind')
        if self.action=='SELECT' and k=='PIECE':
            shapes=piece_shapes(ob)
            if len(shapes)==1:ob=shapes[0]
        if context.scene.hk_editor_tab=='SURFACES' and k in {'BODY','SURFACE_GROUP'} and root.get('hk_editor_view')=='CONVEX':apply_view(context,root,'SURFACE')
        elif ob.get('hk_editor_kind') in {'CONVEX','PIECE','INSTANCE','COMPOUND_GROUP'} and root.get('hk_editor_view')!='CONVEX':apply_view(context,root,'CONVEX')
        elif ob.get('wot_havok_normal_mesh') or ob.get('wot_havok_surface_editor'):
            if root.get('hk_editor_view')=='CONVEX':apply_view(context,root,'SURFACE')
        if old!=ob and old and old.get('hk_editor_kind') in {'BODY','PIECE','INSTANCE','GROUP','MATERIAL','MOTION','COMPOUND_GROUP','SURFACE_GROUP'}:old.hide_set(True)
        select_obj(context,ob);return {'FINISHED'}


_TREE_ACTIVE={}
_TREE_OPEN={}

def display_tree(root, tab):
    nodes=physics_tree(root)
    if tab=='BODIES':
        return [(n[0],n[1],n[2],[]) for n in nodes if n[2]=='BODY']
    if tab=='PARTS':
        def clean(n):
            if n[2] in {'REGION','SURFACE'}:return []
            kids=[c for k in n[3] for c in clean(k)]
            if n[2]=='BODY':return kids
            label=n[1]
            if n[2]=='COMPOUND' and n[0].get('hk_editor_kind')=='PIECE':
                label=author.label(n[0],record(n[0]).get('name') or n[0].name)+' (%d)'%len(kids)
            return [(n[0],label,n[2],kids)]
        return [c for n in nodes for c in clean(n)]
    # Surface groups are presentation/authoring containers. A native owner body
    # can serve as an implicit group; its group label is independent of body name.
    groups={o:[] for o in root.children_recursive if o.get('hk_editor_kind')=='SURFACE_GROUP'}
    standalone=[]
    for mesh in root.children_recursive:
        if not mesh.get('wot_havok_surface_editor'):continue
        for rid,name,owners,n in region_rows(root,mesh):
            node=(mesh,name+' | %d faces'%n,'REGION',[],rid)
            group=author.surface_group_for(root,mesh,rid,owners)
            if group is None:standalone.append(node)
            else:groups.setdefault(group,[]).append(node)
    result=[]
    for group,kids in groups.items():
        label=body_label(group)[0] if group.get('hk_editor_kind')=='BODY' else group.name
        result.append((group,author.surface_group_label(group,label),'SURFACE_GROUP',kids))
    return result+standalone


def draw_physics_tree(layout,root,active,tab):
    key=root.as_pointer()
    current=(tab,active.name,tuple(sorted(set(face_values(active,REGION_ID,True))))) if active and active.get('wot_havok_surface_editor') else (tab,active.name if active else '')
    changed=_TREE_ACTIVE.get(key)!=current
    _TREE_ACTIVE[key]=current
    def matches(ob):
        return ob==active or (ob.get('hk_editor_kind')=='PIECE' and active is not None and active.get('hk_editor_kind')=='CONVEX' and piece_of(active)==ob and len(piece_shapes(ob))==1)
    selected_regions=set(face_values(active,REGION_ID,True)) if active and active.get('wot_havok_surface_editor') else set()
    def contains(node):
        return ((node[0]==active and node[4] in selected_regions) if node[2]=='REGION' else matches(node[0])) or any(contains(c) for c in node[3])
    def draw_node(node,depth):
        ob,label,kind,kids=node[:4]
        row=layout.row(align=True)
        for _ in range(min(depth,6)):row.label(text='',icon='BLANK1')
        # Auto-open on viewport selection unless explicitly closed by the user.
        state=ob.get('hk_tree_open',None)
        expanded=_TREE_OPEN.get((key,ob.name),bool(state) if state is not None else tab in {'PARTS','SURFACES'})
        if changed and any(contains(c) for c in kids):
            expanded=True;_TREE_OPEN[(key,ob.name)]=True
        if kind=='REGION':
            row.label(text='',icon='BLANK1')
            op=row.operator('object.hk_surface_region',text=label,icon='FACESEL',depress=ob==active and node[4] in selected_regions)
            op.target=ob.name;op.region=node[4];author.row_tools(row,ob,node[4]);return
        if kids:
            op=row.operator('object.hk_tree_node',text='',icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT',emboss=False)
            op.target=ob.name;op.action='COLLAPSE' if expanded else 'EXPAND'
        else:row.label(text='',icon='BLANK1')
        icon={'BODY':'OBJECT_DATA','COMPOUND':'OUTLINER_OB_EMPTY','PART':'MESH_DATA','GEOMETRY':'MESH_DATA','SURFACE':'OUTLINER_OB_MESH','SURFACE_GROUP':'OUTLINER_OB_EMPTY'}[kind]
        op=row.operator('object.hk_tree_node',text=label,icon=icon,depress=matches(ob))
        op.target=ob.name;op.action='GROUP' if kids else 'SELECT'
        if (tab=='BODIES' and kind=='BODY') or (tab=='PARTS' and kind in {'PART','COMPOUND','GEOMETRY'}):author.row_tools(row,ob)
        if tab=='SURFACES' and kind=='SURFACE_GROUP':author.row_tools(row,ob,-2)
        if kind=='BODY' and tab=='BODIES':
            sub=layout.row();sub.label(text='',icon='BLANK1')
            label,typ=body_label(ob)
            sub.label(text={0:'Static',2:'Dynamic'}.get(motion_type(ob),'Motion '+str(motion_type(ob)))+' | '+typ)
        if kids and expanded:
            for c in kids:draw_node(c,depth+1)
    nodes=display_tree(root,tab)
    if not nodes:layout.label(text='Empty list',icon='INFO')
    for node in nodes:draw_node(node,0)


def motion_type(ob):
    rec=record(ob);key=json.loads(ob.get('hk_editor_fields','{}')).get('motionType')
    return int(ob.get(key,rec.get('motion_type',-1))) if key else rec.get('motion_type',-1)


def body_label(ob):
    r=record(ob); kind=r.get('shape_type') or ('Destruction' if any(c.get('hk_editor_kind')=='PIECE' for c in ob.children) else 'No direct shape')
    kind={'hknpCompressedMeshShape':'Mesh','hknpCompoundShape':'Compound','hknpConvexShape':'Convex'}.get(kind,kind)
    return (author.label(ob,r.get('name') or 'Unnamed') if ob.get('hk_author_draft') else '%s [%s:%s]'%(author.label(ob,r.get('name') or 'Unnamed'),r.get('item'),r.get('element'))), kind


def surface_owners(root,mesh):
    refs={tuple(row['body'][:2]) for row in json.loads(mesh.get('hk_editor_section_owners','[]')) if row.get('body')}
    # Additional shared references from typed traversal (including ambiguous placements).
    data_ids={row['key'][0] for row in json.loads(mesh.get('hk_editor_section_owners','[]')) if row.get('key')}
    live=set(face_values(mesh,REGION_ID)); dr=author.draft_regions(root); draft_owners={dr[str(r)]['owner'] for r in live if str(r) in dr}
    return [o for o in root.children_recursive if o.get('hk_editor_kind')=='BODY' and ((record(o).get('item'),record(o).get('element')) in refs or data_ids.intersection(json.loads(o.get('hk_editor_surface_refs','[]'))) or o.get('hk_author_uuid',o.name) in draft_owners)]


def draw_body_geometry(layout,root,ob):
    r=record(ob)
    roots=[c for c in ob.children if c.get('hk_editor_kind')=='PIECE']
    hulls=[c for c in ob.children_recursive if c.get('hk_editor_kind')=='CONVEX' and piece_of(c) is None]
    for piece in roots:
        related_button(layout,piece,'Root: '+(record(piece).get('name') or piece.name),'OUTLINER_OB_EMPTY')
    if hulls:
        layout.label(text='%d direct convex instances'%len(hulls))
        if len(hulls)==1:related_button(layout,hulls[0],'Collision geometry','MESH_DATA')
    for mesh in root.children_recursive:
        if mesh.get('wot_havok_surface_editor') and ob in surface_owners(root,mesh):
            related_button(layout,mesh,'Compressed mesh (shared editor)','MESH_DATA')
    if r.get('shape'):
        layout.label(text='Shape ITEM %s'%r['shape'])
        peers=[o for o in root.children_recursive if o!=ob and o.get('hk_editor_kind')=='BODY' and record(o).get('shape')==r['shape']]
        if peers:layout.label(text='Same shape data: %d other bodies'%len(peers),icon='LINKED')
    elif not roots:layout.label(text='No direct shape or resolved pieces',icon='INFO')


class HK_OT_motion_type(bpy.types.Operator):
    bl_idname='object.hk_motion_type';bl_label='Change initial body motion (experimental)';bl_options={'UNDO'}
    mode: EnumProperty(items=[('STATIC','Static','Freeze initial motion'),('DYNAMIC','Dynamic','Enable initial motion')])
    @classmethod
    def poll(cls,context):
        ob=context.object
        return bool(ob and ob.get('hk_editor_kind')=='BODY' and record(ob).get('motion_switchable') and context.mode=='OBJECT')
    def execute(self,context):
        ob=context.object;key=json.loads(ob.get('hk_editor_fields','{}')).get('motionType')
        if not key:return {'CANCELLED'}
        if self.mode=='DYNAMIC':
            if profiles.current(root_of(ob),ob,'MOTION')=='NONE':
                self.report({'WARNING'},'Select a Motion Profile before enabling Dynamic.');return {'CANCELLED'}
            mass_key=json.loads(ob.get('hk_editor_fields','{}')).get('mass')
            if mass_key and float(ob[mass_key])<=0:ob[mass_key]=1.0
        ob[key]=0 if self.mode=='STATIC' else 2
        if self.mode=='STATIC':
            set_velocity(ob,'linearVelocity',(0,0,0));set_velocity(ob,'angularVelocity',(0,0,0))
        redraw();return {'FINISHED'}


class HK_OT_velocity_action(bpy.types.Operator):
    bl_idname='object.hk_velocity_action';bl_label='Initial velocity';bl_options={'UNDO','REGISTER'}
    action: EnumProperty(items=[('CURSOR','Aim Linear Velocity at Cursor',''),('ZERO','Zero Linear Velocity',''),('SPIN_ZERO','Zero Angular Velocity','')])
    def execute(self,context):
        ob=body_of(context.object)
        if ob is None:return {'CANCELLED'}
        if self.action=='CURSOR':
            v=velocity(ob,'linearVelocity');d=context.scene.cursor.location-ob.matrix_world.translation
            if v is None or d.length<1e-8:self.report({'WARNING'},'Move the 3D cursor away from the body');return {'CANCELLED'}
            # Stored vectors are in asset coordinates, not in body-local axes.
            d=root_of(ob).matrix_world.to_3x3().inverted_safe()@d
            set_velocity(ob,'linearVelocity',d.normalized()* (v.length or 1.0))
        else:set_velocity(ob,'angularVelocity' if self.action=='SPIN_ZERO' else 'linearVelocity',(0,0,0))
        return {'FINISHED'}


class HK_OT_color_mode(bpy.types.Operator):
    bl_idname='object.hk_color_mode';bl_label='Surface Colors';bl_options={'UNDO'}
    mode: EnumProperty(items=[('TAG','Raw Surface Tags',''),('REGION','Shape Regions','')])
    def execute(self,context):
        for r in roots_of(context.object):
            for ob in r.children_recursive:
                if ob.get('wot_havok_surface_editor'):paint_colors(ob,self.mode)
        show_surface_colors(context);return {'FINISHED'}


class HK_OT_tag_select(bpy.types.Operator):
    bl_idname='object.hk_tag_select';bl_label='Select Faces with Tag';bl_options={'UNDO'}
    def execute(self,context):
        import bmesh
        ob=context.object
        if not ob or ob.mode!='EDIT':return {'CANCELLED'}
        bm=bmesh.from_edit_mesh(ob.data); layer=bm.faces.layers.int.get(TAG)
        if layer is None:return {'CANCELLED'}
        context.tool_settings.mesh_select_mode=(False,False,True)
        bm.select_mode={'FACE'}
        for f in bm.faces:f.select_set(not f.hide and f[layer]==ob.hk_surface_choice)
        bm.select_flush_mode();bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)
        return {'FINISHED'}


class HK_OT_choose_tag(bpy.types.Operator):
    bl_idname='object.hk_choose_tag';bl_label='Choose surface tag';bl_options={'UNDO'}
    tag: IntProperty(min=0,max=65535)
    region: IntProperty(default=-1)
    @classmethod
    def poll(cls,context):return bool(context.object and context.object.get('wot_havok_surface_editor'))
    def execute(self,context):
        ob=context.object;ob.hk_surface_choice=self.tag
        try:select_surface_faces(context,ob,region=self.region,tag=self.tag)
        except Exception as e:self.report({'ERROR'},str(e));return {'CANCELLED'}
        return {'FINISHED'}


def draw_fields(layout,ob,r,paths=None):
    from .havok_native_bodies import BODY_FIELDS,MOTION_FIELDS
    names=dict(BODY_FIELDS+MOTION_FIELDS)
    names.update(dynamicFriction='Dynamic Friction',staticFriction='Static Friction',restitution='Restitution')
    fields=json.loads(ob.get('hk_editor_fields','{}'))
    for path in (paths if paths is not None else fields):
        if path not in fields:continue
        row=layout.row();row.enabled=not(path=='mass' and r['values'][path]<=0 and not r.get('motion_switchable'))
        row.prop(ob,'["'+fields[path]+'"]',text=names.get(path,path))


def profile_panel(layout, target, root, ident, key, title, scene, note=''):
    kind='MATERIAL' if key=='material' else 'MOTION'
    toggle='hk_body_material_open' if kind=='MATERIAL' else 'hk_body_motion_open'
    box=layout.box(); expanded=getattr(target,toggle)
    box.prop(target,toggle,text=title,icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT',emboss=False)
    if not expanded:return
    if note:box.label(text=note,icon='INFO')
    if not ident:box.label(text='No resolved profile',icon='INFO');return
    candidate=next((o for o in root.children_recursive if o.get('hk_editor_kind')==kind and [record(o).get('item'),record(o).get('element')]==list(ident)),None)
    if not candidate:box.label(text='Profile record unresolved',icon='ERROR');return
    rec=record(candidate)
    users=[node for node in root.children_recursive if node.get('hk_editor_kind')=='BODY' and record(node).get(key)==list(ident)]
    box.label(text='Profile %s:%s | %d body refs'%(ident[0],ident[1],len(users)),icon='LINKED')
    box.label(text='Edits change the shared native record.')
    if len(users)>1:box.label(text='Other linked bodies also change.',icon='INFO')
    main=('dynamicFriction','staticFriction','restitution') if kind=='MATERIAL' else ('gravityFactor','linearDamping','angularDamping','maxLinearSpeed','maxAngularSpeed')
    draw_fields(box,candidate,rec,None if scene.hk_editor_advanced else main)


def linked_profiles(layout,ob,r,scene):
    root=root_of(ob)
    profiles.panel(layout,root,ob,'MOTION','Motion Profile')
    profiles.panel(layout,root,ob,'CONTACT','Default Contact Material')


def surface_contact_panel(layout,root,ob,scope,scoped,scene):
    if scope<0:
        layout.label(text='Select one Surface to assign profiles.',icon='INFO');return
    owners=next((owners for rid,_,owners,_ in region_rows(root,ob) if rid==scope),[])
    body=owners[0] if len(owners)==1 else None
    profiles.panel(layout,root,ob,'CONTACT','Contact Material',scope,body)
    profiles.panel(layout,root,ob,'DESTRUCTION','Destruction Material',scope)


def piece_material_panel(layout,root,ob,piece,body,scene):
    target=piece or ob
    profiles.panel(layout,root,target,'CONTACT','Contact Material',body=body)
    profiles.panel(layout,root,target,'DESTRUCTION','Destruction Material')


def _arrow(points,start,v,head):
    if v.length<1e-7:return
    end=start+v;axis=v.normalized();side=axis.cross(Vector((0,0,1)))
    if side.length<.01:side=axis.cross(Vector((0,1,0)))
    side.normalize();other=axis.cross(side).normalized()
    h=min(head,v.length*.35)
    points.extend((start,end))
    for normal in (side,-side,other,-other):points.extend((end,end-axis*h+normal*h*.45))


def draw_overlay():
    context=bpy.context;scene=context.scene
    if scene is None or not getattr(context,'space_data',None) or not context.space_data.overlay.show_overlays:return
    if not editor_poll(context):return
    roots=roots_of(context.object)
    if not roots:return
    import gpu
    from gpu_extras.batch import batch_for_shader
    shader=gpu.shader.from_builtin('UNIFORM_COLOR')
    def draw(typ,pts,rgba):
        if not pts:return
        shader.bind();shader.uniform_float('color',rgba)
        batch_for_shader(shader,typ,{'pos':pts}).draw(shader)
    try:
        gpu.state.blend_set('ALPHA');gpu.state.depth_test_set('LESS_EQUAL');gpu.state.depth_mask_set(False)
        for root in roots:
            if root.get('hk_editor_view')=='OVERLAY':
                alpha=scene.hk_hull_alpha
                # The underlying convex meshes are hidden in this mode; this is a
                # transparent visual overlay, not a second editable geometry copy.
                gpu.state.depth_test_set('NONE' if scene.hk_overlay_xray else 'LESS_EQUAL')
                triangles=[]
                for ob in root.children_recursive:
                    if ob.get('hk_editor_kind')!='CONVEX':continue
                    mesh=ob.data;mesh.calc_loop_triangles();mat=ob.matrix_world
                    pts=[mat@v.co for v in mesh.vertices]
                    triangles.extend(pts[i] for tri in mesh.loop_triangles for i in tri.vertices)
                draw('TRIS',triangles,(.96,.55,.12,alpha))
                gpu.state.depth_test_set('LESS_EQUAL')
            if not scene.hk_show_velocity:continue
            selected=body_of(context.object)
            bodies=[selected] if selected and root_of(selected)==root else ([] if selected else [o for o in root.children_recursive if o.get('hk_editor_kind')=='BODY' and record(o).get('values',{}).get('mass',0)>0])
            gpu.state.depth_test_set('NONE')
            for body in bodies:
                p=body.matrix_world.translation;basis=root.matrix_world.to_3x3()
                v=velocity(body,'linearVelocity');w=velocity(body,'angularVelocity')
                line=[];spin=[];scale=scene.hk_velocity_scale
                if v is not None:_arrow(line,p,basis@v*scale,.25)
                if w is not None and w.length>1e-7:
                    # Spherical direction in asset axes: phi from +X, theta from +Z.
                    speed,phi,theta=angular_spherical(body)
                    frame=basis.normalized();rad=max(.16,min(2.0,speed*scale))
                    unit=Vector((math.sin(theta)*math.cos(phi),math.sin(theta)*math.sin(phi),math.cos(theta)))
                    axis=(frame@unit).normalized()
                    u=axis.cross(Vector((0,0,1)))
                    if u.length<.01:u=axis.cross(Vector((0,1,0)))
                    u.normalize();v2=axis.cross(u)
                    grid=[];angles=[]
                    def polyline(dst,pts):
                        for a,b in zip(pts,pts[1:]):dst.extend((a,b))
                    for plane in ((0,1),(0,2),(1,2)):
                        pts=[]
                        for j in range(49):
                            t=j*math.tau/48;vec=Vector((0,0,0));vec[plane[0]]=math.cos(t);vec[plane[1]]=math.sin(t);pts.append(p+frame@vec*rad)
                        polyline(grid,pts)
                    polyline(angles,[p+frame@Vector((math.cos(phi*j/24),math.sin(phi*j/24),0))*rad for j in range(25)])
                    polyline(angles,[p+frame@Vector((math.sin(theta*j/24)*math.cos(phi),math.sin(theta*j/24)*math.sin(phi),math.cos(theta*j/24)))*rad for j in range(25)])
                    for latitude in (-.55,0,.55):
                        rr=rad*math.sqrt(1-latitude**2);center=p+axis*rad*latitude
                        for j in range(3):
                            t0=j*math.tau/3
                            pts=[center+(u*math.cos(t0+t*1.6/12)+v2*math.sin(t0+t*1.6/12))*rr for t in range(13)]
                            polyline(spin,pts);_arrow(spin,pts[-2],pts[-1]-pts[-2],rad*.15)
                    _arrow(spin,p,axis*rad,.22)
                    draw('LINES',grid,(.65,.65,.65,.40));draw('LINES',angles,(.88,.84,.3,.9))
                gpu.state.line_width_set(2.5);draw('LINES',line,(.15,.9,1,1));draw('LINES',spin,(1,.5,.1,1))
            gpu.state.depth_test_set('LESS_EQUAL')
    finally:
        gpu.state.line_width_set(1);gpu.state.depth_mask_set(True);gpu.state.depth_test_set('NONE');gpu.state.blend_set('NONE')


class HK_PT_editor(bpy.types.Panel):
    bl_label='Havok Editor V4.4';bl_idname='VIEW3D_PT_hk_source_editor'
    bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Havok'
    @classmethod
    def poll(cls,context):return editor_poll(context)
    def draw(self,context):
        ob=context.object;l=self.layout;sc=context.scene;roots=roots_of(ob)
        if not roots:return
        root=roots[0];kind=ob.get('hk_editor_kind');r=record(ob)
        l.label(text=root.name if len(roots)==1 else '%d Havok resources'%len(roots),icon='FILE_3D')
        view=l.box();view.label(text='Display only (not exported)')
        controls=view.column(align=True);controls.enabled=context.mode=='OBJECT'
        row=controls.row(align=True)
        for a,t in [('SURFACE','Mesh'),('CONVEX','Convex'),('OVERLAY','Overlay')]:
            row.operator('object.hk_graph_view',text=t,depress=all(o.get('hk_editor_view')==a for o in roots)).action=a
        if any(o.get('hk_editor_view')=='OVERLAY' for o in roots):
            row=view.row(align=True);row.prop(sc,'hk_hull_alpha',text='Shape Alpha',slider=True);row.prop(sc,'hk_overlay_xray',text='X-Ray')
        view.prop(sc,'hk_show_velocity',text='Show Velocity / Spin')
        if sc.hk_show_velocity:view.prop(sc,'hk_velocity_scale',text='Display Scale')
        row=controls.row(align=True)
        row.prop(sc,'hk_tree_show',text='Lists',toggle=True)
        row.operator('object.hk_graph_view',text='Root',icon='EMPTY_DATA').action='ROOT'
        if sc.hk_tree_show:
            tree=l.box();tree.row(align=True).prop(sc,'hk_editor_tab',expand=True)
            tree.enabled=context.mode in {'OBJECT','EDIT_MESH'}
            for source in roots:
                if len(roots)>1:tree.label(text=source.name)
                header=tree.row(align=True)
                tab=sc.hk_editor_tab
                if tab in {'PARTS','SURFACES'}:
                    group=header.operator('object.hk_list_edit',text='Compound' if tab=='PARTS' else 'Region',icon='ADD');group.action='ADD_GROUP';group.target=source.name;group.tab=tab
                op=header.operator('object.hk_list_edit',text={'BODIES':'Body','PARTS':'Part','SURFACES':'Surface'}[tab],icon='ADD');op.action='ADD';op.target=source.name;op.tab=tab
                draw_physics_tree(tree,source,ob,sc.hk_editor_tab)
        l.prop(sc,'hk_editor_advanced',text='Advanced',toggle=True)
        if sc.hk_editor_advanced and len(roots)==1:
            shared_box=l.box();shared_box.label(text='Shared native data (this file)',icon='LINKED')
            from collections import Counter
            ids=Counter(record(o).get('shape') for o in root.children_recursive if o.get('hk_editor_kind')=='CONVEX' and record(o).get('shape'))
            repeated={sid:n for sid,n in ids.items() if n>1}
            shared_box.label(text='%d reused convex shape references'%len(repeated))
            for sid,n in sorted(repeated.items())[:12]:shared_box.label(text='Shape %s | %d instances'%(sid,n))
            shared_box.label(text='Edit profiles under their owning Body.')
        if root.get('hk_editor_ambiguous_placements'):l.label(text='Shared shape placements unresolved',icon='ERROR')
        if root.get('wot_havok_procedural_no_source'):
            l.label(text='New asset: graph export not implemented yet',icon='INFO')
        if len(roots)>1:
            l.label(text='Select a body or part to edit an individual file.');return
        if ob.get('wot_havok_surface_editor'):
            box=l.box();box.label(text='Selected mesh: surface tags',icon='MESH_DATA')
            box.label(text='Regions = collision geometry; tags = face labels.')
            row=box.row(align=True)
            row.operator('object.hk_color_mode',text='Tag ID',depress=ob.get('hk_color_mode')=='TAG').mode='TAG'
            row.operator('object.hk_color_mode',text='Shape region',depress=ob.get('hk_color_mode')=='REGION').mode='REGION'
            from collections import Counter
            tags=face_tags(ob) or [];regions=face_values(ob,REGION_ID)
            counts=Counter(tags);box.label(text='%d raw tags, %d regions'%(len(counts),len(set(regions))))
            selected=set(face_values(ob,REGION_ID,True));scope=next(iter(selected)) if len(selected)==1 else -1
            box.label(text='Tags in region %d'%scope if scope>=0 else 'Tags across mesh')
            scoped=Counter(t for t,rid in zip(tags,regions) if rid==scope) if scope>=0 and len(regions)==len(tags) else counts
            entries=sorted(scoped.items());page_size=12
            page=max(0,min(ob.hk_tag_page,(len(entries)-1)//page_size))
            if len(entries)>page_size:
                row=box.row(align=True);row.prop(ob,'hk_tag_page',text='Page (0-based)');row.label(text='/ %d'%((len(entries)-1)//page_size))
            for t,n in entries[page*page_size:(page+1)*page_size]:
                if t<0:box.label(text='Unresolved: %d faces'%n);continue
                op=box.operator('object.hk_choose_tag',text='Tag %d | %d faces'%(t,n),depress=ob.hk_surface_choice==t)
                op.tag=t;op.region=scope
            if len(counts)==1:box.label(text='One tag: one color in Tag ID mode.')
            box.prop(ob,'hk_surface_choice',text='Raw Tag ID')
            row=box.row(align=True)
            op=row.operator('object.hk_surface_region',text='Select tag');op.target=ob.name;op.tag=ob.hk_surface_choice;op.region=scope
            assign=row.row();assign.enabled=ob.mode=='EDIT';assign.operator('object.hk_surface_assign',text='Assign')
            box.label(text='Edit Mode: G / R / S edits vertices.')
            box.label(text='Click a region to select its faces',icon='FACESEL')
            selected=set(face_values(ob,REGION_ID,True))
            surface_contact_panel(l,root,ob,scope,scoped,sc)
            if sc.hk_editor_advanced:box.label(text='Raw tags are not confirmed armor thickness.',icon='INFO')
            return
        if kind in {'COMPOUND_GROUP','SURFACE_GROUP'}:
            box=l.box();box.label(text=author.surface_group_label(ob,ob.name) if kind=='SURFACE_GROUP' else author.label(ob,ob.name),icon='OUTLINER_OB_EMPTY')
            box.label(text='Region group' if kind=='SURFACE_GROUP' else 'Compound group')
            return
        body=body_of(ob);piece=piece_of(ob)
        if piece or kind in {'CONVEX','INSTANCE'}:
            box=l.box();pr=record(piece) if piece else r
            box.label(text=author.label(piece or ob,pr.get('name') or ob.name),icon='MESH_DATA')
            if piece:
                box.label(text='Compound root' if any(c.get('hk_editor_kind')=='PIECE' for c in piece.children) else 'Part / collision geometry')
                for b in pr.get('bindings',[]):box.label(text='Driven bone index: '+str(b.get('drivenBoneIndex')))
                shapes=piece_shapes(piece)
                for sh in shapes:
                    sr=record(sh);box.label(text='Geometry: '+sr.get('shape_type','Convex'))
                if ob==piece and len(shapes)>1:
                    for sh in shapes:related_button(box,sh,sh.name,'MESH_DATA')
            if kind=='CONVEX':
                box.label(text='New collision mesh' if ob.get('hk_author_draft') else 'Convex hull geometry (Edit Mode)',icon='INFO')
                peers=shared_shape_users(root,ob)
                if peers:box.label(text='Native shape shared by %d instances'%(len(peers)+1),icon='LINKED')
                if sc.hk_editor_advanced:
                    box.label(text='Shape ITEM: '+str(r.get('shape','?')))
                    for peer in peers:related_button(box,peer,peer.name,'LINKED')
                if r.get('shape_tag') is not None:box.label(text='Instance tag: '+str(r['shape_tag']))
            box.label(text='Local transform')
            col=box.column();col.enabled=kind=='CONVEX' or bool(ob.get('hk_author_draft'));col.prop(ob,'location',text='');col.prop(ob,'rotation_euler',text='Rotation')
            if kind=='CONVEX' and not ob.get('hk_author_draft'):
                reason=r.get('rebuild_dependency','Native hull dependencies not checked; reimport')
                box.label(text='Hull rebuild available' if not reason else 'Rebuild also needs: '+reason,icon='INFO')
            if body:
                box.label(text='Owner body: '+(record(body).get('name') or body.name))
                related_button(box,body,'Edit owner body (moves all its parts)')
            piece_material_panel(l,root,ob,piece,body,sc)
            return
        if kind=='BODY':
            br=r;box=l.box();box.label(text=author.label(ob,br.get('name') or 'Body'),icon='OBJECT_DATA')
            box.label(text='Body only: all attached parts move together.')
            draw_body_geometry(box,root,ob)
            mt=motion_type(ob)
            if br.get('motion_switchable'):
                row=box.row(align=True)
                for value,label,mode in [(0,'Static','STATIC'),(2,'Dynamic','DYNAMIC')]:
                    row.operator('object.hk_motion_type',text=label,depress=mt==value).mode=mode
                box.label(text='New body (scene draft)' if ob.get('hk_author_draft') else 'Native enum / mass / motion; verify in game',icon='INFO')
            else:
                box.label(text={0:'Static',2:'Dynamic'}.get(mt,'Motion '+str(mt))+ ' (conversion not implemented)',icon='INFO')
                box.label(text=br.get('motion_lock_reason','Unsupported shape conversion'),icon='INFO')
            draw_fields(box,ob,br,('mass',))
            box.label(text='Initial Position (asset XYZ)')
            row=box.column();row.enabled=bool(ob.get('hk_editor_can_move'));row.prop(ob,'location',text='')
            row.prop(ob,'rotation_quaternion' if ob.rotation_mode=='QUATERNION' else 'rotation_euler',text='Rotation')
            box.label(text='G / R: move / rotate body' if ob.get('hk_editor_can_move') else 'Native placement rewrite not implemented',icon='INFO' if ob.get('hk_editor_can_move') else 'LOCKED')
            if mt==0:box.label(text='Static body (no initial velocity)',icon='INFO')
            for key,prop,title,units in [('linearVelocity','hk_linear_velocity','Linear Velocity','m/s'),('angularVelocity','hk_angular_velocity','Angular Velocity','rad/s')]:
                v=velocity(ob,key)
                if v is None or mt==0:continue
                box.label(text=title+' ('+units+')')
                if key=='linearVelocity':box.prop(ob,prop,text='');box.label(text='Speed: %.3f m/s'%v.length)
                else:
                    box.prop(ob,'hk_spin_speed',text='Speed (rad/s)');box.prop(ob,'hk_spin_phi',text='Phi (azimuth)');box.prop(ob,'hk_spin_theta',text='Theta (from +Z)')
                    if sc.hk_editor_advanced:box.prop(ob,prop,text='XYZ')
                row=box.row(align=True)
                if key=='linearVelocity':row.operator('object.hk_velocity_action',text='Aim at Cursor').action='CURSOR'
                row.operator('object.hk_velocity_action',text='Zero').action='ZERO' if key=='linearVelocity' else 'SPIN_ZERO'
            if sc.hk_editor_advanced:
                draw_fields(box,ob,br,('collisionFilterInfo','collisionLookAheadDistance'))
            linked_profiles(l,ob,br,sc)
        elif kind in {'MATERIAL','MOTION'}:
            l.label(text='Shared profile (this Havok file)',icon='LINKED')
            l.label(text='Edit this profile from its Body or Part panel.')
        else:l.label(text='Pick a body, part or surface to edit.')

_CLASSES=author.CLASSES+profiles.CLASSES+(HK_OT_surface_view,HK_OT_surface_assign,HK_OT_graph_view,HK_OT_pick,HK_OT_velocity_action,HK_OT_color_mode,HK_OT_tag_select,HK_OT_related,HK_OT_tree_node,HK_OT_motion_type,HK_OT_choose_tag,HK_OT_surface_region,HK_PT_editor)
_HANDLER=None

def register():
    global _HANDLER
    bpy.types.Object.hk_piece_material_open=BoolProperty(default=False)
    bpy.types.Object.hk_body_material_open=BoolProperty(default=False)
    bpy.types.Object.hk_body_motion_open=BoolProperty(default=False)
    bpy.types.Object.hk_tag_page=IntProperty(name='Tag page',default=0,min=0)
    bpy.types.Object.hk_surface_choice=IntProperty(name='Surface Tag',default=65535,min=0,max=65535)
    bpy.types.Object.hk_linear_velocity=FloatVectorProperty(name='Initial Linear Velocity',size=3,subtype='XYZ',get=lambda ob:tuple(velocity(ob,'linearVelocity') or (0,0,0)),set=lambda ob,v:set_velocity(ob,'linearVelocity',v))
    bpy.types.Object.hk_angular_velocity=FloatVectorProperty(name='Initial Angular Velocity',size=3,subtype='XYZ',get=lambda ob:tuple(velocity(ob,'angularVelocity') or (0,0,0)),set=lambda ob,v:set_velocity(ob,'angularVelocity',v))
    bpy.types.Object.hk_spin_speed=FloatProperty(name='Spin Speed',min=0,get=lambda ob:angular_spherical(ob)[0],set=lambda ob,v:set_angular_spherical(ob,0,v))
    bpy.types.Object.hk_spin_phi=FloatProperty(name='Phi',subtype='ANGLE',get=lambda ob:angular_spherical(ob)[1],set=lambda ob,v:set_angular_spherical(ob,1,v))
    bpy.types.Object.hk_spin_theta=FloatProperty(name='Theta',subtype='ANGLE',min=0,max=math.pi,get=lambda ob:angular_spherical(ob)[2],set=lambda ob,v:set_angular_spherical(ob,2,v))
    bpy.types.Scene.hk_tree_show=BoolProperty(default=True)
    bpy.types.Scene.hk_editor_tab=EnumProperty(items=[('BODIES','Bodies','Physical movement'),('PARTS','Parts','Compound roots and collision pieces'),('SURFACES','Surfaces','Mesh regions and owners')],default='PARTS',update=_redraw_update)
    bpy.types.Scene.hk_editor_material_open=BoolProperty(default=False)
    bpy.types.Scene.hk_editor_motion_open=BoolProperty(default=False)
    bpy.types.Scene.hk_show_velocity=BoolProperty(default=False,update=_redraw_update)
    bpy.types.Scene.hk_velocity_scale=FloatProperty(default=.2,min=.001,max=10,update=_redraw_update)
    bpy.types.Scene.hk_hull_alpha=FloatProperty(default=.22,min=.03,max=.85,subtype='FACTOR',update=_redraw_update)
    bpy.types.Scene.hk_overlay_xray=BoolProperty(default=True,update=_redraw_update)
    bpy.types.Scene.hk_editor_advanced=BoolProperty(default=False,update=_advanced_update)
    for cls in _CLASSES:
        print("[Havok V4.4] Register UI:", cls.__name__)
        bpy.utils.register_class(cls)
    _HANDLER=bpy.types.SpaceView3D.draw_handler_add(draw_overlay,(),'WINDOW','POST_VIEW')

def unregister():
    global _HANDLER
    _TREE_OPEN.clear();_TREE_ACTIVE.clear()
    if _HANDLER is not None:bpy.types.SpaceView3D.draw_handler_remove(_HANDLER,'WINDOW');_HANDLER=None
    for cls in reversed(_CLASSES):
        if getattr(cls, "is_registered", False):
            bpy.utils.unregister_class(cls)
    for owner,keys in [(bpy.types.Object,('hk_piece_material_open','hk_body_material_open','hk_body_motion_open','hk_tag_page','hk_surface_choice','hk_linear_velocity','hk_angular_velocity','hk_spin_speed','hk_spin_phi','hk_spin_theta')),(bpy.types.Scene,('hk_tree_show','hk_editor_tab','hk_show_velocity','hk_velocity_scale','hk_hull_alpha','hk_overlay_xray','hk_editor_advanced','hk_editor_material_open','hk_editor_motion_open'))]:
        for k in keys:
            if hasattr(owner,k):delattr(owner,k)
