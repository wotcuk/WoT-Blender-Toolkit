"""Scene authoring: native graph rebuild is deliberately not simulated by export."""
import json, uuid
import bpy
from bpy.props import StringProperty, IntProperty, EnumProperty


def ui():
    from . import havok_editor_ui
    return havok_editor_ui


def init_destruction(root,graph):
    for p in graph.get('pieces',[]):
        d=p.get('destruction_material')
        if not d:continue
        for k,v in d['values'].items():
            name=destruction_key(d,k)
            if name not in root:
                root[name]=float(v)
                root.id_properties_ui(name).update(min=0.0,description='Shared destruction material: '+k)


def destruction_key(d,k):return 'hk_dm_%d_%d_%s'%(d['item'],d['element'],k)


def destruction_changes(root,graph):
    result={}
    for p in graph.get('pieces',[]):
        d=p.get('destruction_material')
        if not d:continue
        for k,v in d['values'].items():
            now=root.get(destruction_key(d,k),v)
            if now!=v:result.setdefault((d['item'],d['element']),{})[k]=now
    return result


def next_region(root):
    u=ui(); ids=[0]
    for ob in root.children_recursive:
        if ob.get('wot_havok_surface_editor'):
            ids.extend(u.face_values(ob,u.REGION_ID))
    return max(max(ids)+1, int(root.get('hk_author_next_region',100000)))


def draft_regions(root):return json.loads(root.get('hk_author_regions','{}'))


def save_regions(root,rows):root['hk_author_regions']=json.dumps(rows)


def label(ob,default,region=-1):
    if region>=0:
        import re
        custom=json.loads(ob.get('hk_author_region_labels','{}')).get(str(region))
        if custom is None:return default
        source=json.loads(ob.get('hk_region_names','{}')).get(str(region),'')
        suffix=re.search(r'(?:^| \| )(Shape \d+:\d+)$',source)
        return custom+' | '+suffix.group(1) if suffix else custom
    return ob.get('hk_author_label',default)


def surface_group_label(ob, default):
    label=ob.get('hk_surface_group_label')
    if label is None:return default
    if ob.get('hk_editor_kind')=='BODY' and not ob.get('hk_author_draft'):
        r=ui().record(ob);return '%s [%s:%s]'%(label,r.get('item'),r.get('element'))
    return label


def surface_group_for(root,mesh,rid,owners):
    """Editor grouping does not change the native body reference."""
    info=draft_regions(root).get(str(rid),{})
    if info.get('group'):
        return next((o for o in root.children_recursive if o.get('hk_editor_kind')=='SURFACE_GROUP' and o.get('hk_author_uuid')==info['group']),None)
    if len(owners)==1:return owners[0]
    return None


def creation_parent(root, active, kind):
    u=ui()
    if not active or u.root_of(active)!=root:return root
    if kind=='SURFACES':
        if active.get('hk_editor_kind') in {'SURFACE_GROUP','BODY'}:return active
        if active.get('wot_havok_surface_editor'):
            selected=set(u.face_values(active,u.REGION_ID,True))
            rows=u.region_rows(root,active)
            if not selected and active.mode!='EDIT':
                last=active.get('hk_author_last_region')
                selected={last} if last is not None else ({rows[0][0]} if len(rows)==1 else set())
            groups={surface_group_for(root,active,rid,owners) for rid,_,owners,_ in rows if rid in selected}
            if len(groups)==1:return next(iter(groups)) or root
            return root
        return root
    if kind=='PARTS':
        # Resolve the visible list node, not intermediate native shape objects.
        def search(nodes, parent=None):
            for n in nodes:
                ob,_,typ,kids=n[:4]
                match=ob==active or (ob.get('hk_editor_kind')=='PIECE' and u.piece_of(active)==ob and active.get('hk_editor_kind')=='CONVEX' and len(u.piece_shapes(ob))==1)
                if match:return ob if typ=='COMPOUND' else (parent or u.body_of(ob) or root)
                hit=search(kids,ob if typ=='COMPOUND' else parent)
                if hit is not None:return hit
            return None
        return search(u.display_tree(root,'PARTS')) or (active if active.get('hk_editor_kind')=='BODY' else root)
    return root


def add(context,root,kind,group=False):
    u=ui();from . import core, havok_primitives
    from mathutils import Vector
    active=context.object
    parent=creation_parent(root,active,kind) if not group else root
    owner=u.body_of(parent)
    if owner is not None and not owner.get('hk_author_uuid'):owner['hk_author_uuid']=uuid.uuid4().hex
    if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
    coll=root.users_collection[0];ident=uuid.uuid4().hex
    if group:
        if kind not in {'PARTS','SURFACES'}:raise ValueError('This list has no group type')
        typ='COMPOUND_GROUP' if kind=='PARTS' else 'SURFACE_GROUP'
        ob=u._empty(coll,root,root,'Compound' if kind=='PARTS' else 'Region',typ,{})
        ob['hk_author_uuid']=ident;ob['hk_author_draft']=True;ob['hk_tree_open']=True
        ob.lock_location=(False,)*3;ob.lock_rotation=(False,)*3
        u.apply_view(context,root,'CONVEX' if kind=='PARTS' else 'SURFACE')
        u.select_obj(context,ob);return ob
    if kind=='BODIES':
        r={'name':'Body','item':-1,'element':-1,'shape':0,'motion_type':2,'shape_type':'','values':{'mass':1.0,'motionType':2,**{k+'[%d]'%i:0.0 for k in ('linearVelocity','angularVelocity') for i in range(3)}},'motion_switchable':True,'position':[0,0,0,0],'orientation':[0,0,0,1]}
        ob=u._empty(coll,root,root,'Body','BODY',r);r['name']=ob.name;ob['hk_editor_record']=json.dumps(r)
        ob['hk_editor_can_move']=True;ob.rotation_mode='QUATERNION'
    else:
        mesh=bpy.data.meshes.new('Collision');mesh.from_pydata(havok_primitives.CUBE_VERTICES,[],havok_primitives.CUBE_FACES);mesh.update()
        ob=bpy.data.objects.new('Surface' if kind=='SURFACES' else 'Part',mesh);coll.objects.link(ob);u.tagged(ob,root)
        ob.parent=parent
        if kind=='SURFACES':
            rid=next_region(root);root['hk_author_next_region']=rid+1
            rows=draft_regions(root);rows[str(rid)]={'name':ob.name,'owner':owner.get('hk_author_uuid',owner.name) if owner else '', 'group':parent.get('hk_author_uuid','') if parent.get('hk_editor_kind')=='SURFACE_GROUP' else ''};save_regions(root,rows)
            ob['wot_havok_surface_editor']=True;ob['hk_color_mode']='REGION'
            core._face_int_attribute(mesh,u.REGION_ID,[rid]*len(mesh.polygons));core._face_int_attribute(mesh,u.TAG,[65535]*len(mesh.polygons))
            core._face_int_attribute(mesh,'hk_normal_section',[0]*len(mesh.polygons));core._face_int_attribute(mesh,'hk_normal_face_id',[0]*len(mesh.polygons));core._point_int_attribute(mesh,'wot_havok_origin_id',[0]*len(mesh.vertices))
            u.paint_colors(ob,'REGION')
        else:
            ob['hk_editor_kind']='CONVEX';ob['hk_editor_record']=json.dumps({'name':ob.name,'shape_type':'Draft convex','shape':0})
            ob.color=(.52,.76,.43,1);ca=mesh.color_attributes.new(name='HK Convex Color',type='FLOAT_COLOR',domain='CORNER');ca.data.foreach_set('color',list(ob.color)*len(mesh.loops));mesh.color_attributes.active_color_index=0
    ob['hk_author_uuid']=ident;ob['hk_author_draft']=True
    ob.lock_location=(False,)*3;ob.lock_rotation=(False,)*3;ob.lock_scale=(kind=='BODIES',)*3
    # Existing parent transforms are respected; the cursor is a world coordinate.
    ob.location=ob.parent.matrix_world.inverted_safe() @ context.scene.cursor.location if ob.parent else context.scene.cursor.location
    u.apply_view(context,root,'SURFACE' if kind=='SURFACES' else 'CONVEX' if kind=='PARTS' else root.get('hk_editor_view','SURFACE'))
    u.select_obj(context,ob);u.show_surface_colors(context)
    return ob


def delete_region(context,ob,rid):
    import bmesh
    u=ui();u.select_surface_faces(context,ob,rid)
    bm=bmesh.from_edit_mesh(ob.data);layer=bm.faces.layers.int.get(u.REGION_ID)
    doomed=[f for f in bm.faces if layer is not None and f[layer]==rid]
    bmesh.ops.delete(bm,geom=doomed,context='FACES')
    bmesh.update_edit_mesh(ob.data,loop_triangles=True,destructive=True)
    if not bm.faces:
        bpy.ops.object.mode_set(mode='OBJECT')
        if ob.get('hk_author_draft'):
            root=u.root_of(ob);bpy.data.objects.remove(ob,do_unlink=True);u.select_obj(context,root)


class HK_OT_list_edit(bpy.types.Operator):
    bl_idname='object.hk_list_edit';bl_label='Edit Havok list';bl_options={'UNDO'}
    action:EnumProperty(items=[('ADD','Add',''),('ADD_GROUP','Add group',''),('RENAME','Rename',''),('DELETE','Delete','')],options={'HIDDEN'})
    tab:StringProperty(options={'HIDDEN'});target:StringProperty(options={'HIDDEN'});region:IntProperty(default=-1,options={'HIDDEN'});new_name:StringProperty(name='Name')
    @classmethod
    def description(cls,context,properties):
        return {'ADD':'Add item at selected group or sibling level','ADD_GROUP':'Add a top-level Compound or Region','RENAME':'Rename this item','DELETE':'Delete this item (and its child objects)'}.get(properties.action,'Edit list')
    @classmethod
    def poll(cls,context):return ui().editor_poll(context) and context.mode in {'OBJECT','EDIT_MESH'}
    def invoke(self,context,event):
        ob=context.scene.objects.get(self.target)
        if self.action in {'ADD','ADD_GROUP'}:return self.execute(context)
        if not ob:return {'CANCELLED'}
        if self.action=='RENAME':
            if self.region==-2:
                self.new_name=ob.get('hk_surface_group_label',ui().record(ob).get('name') or ob.name)
            else:self.new_name=label(ob, next((n for i,n,_,_ in ui().region_rows(ui().root_of(ob),ob) if i==self.region),ob.name) if self.region>=0 else ui().record(ob).get('name') or ob.name,self.region)
            if self.region>=0:
                import re
                self.new_name=re.sub(r'(?:^| \| )Shape \d+:\d+$','',self.new_name).strip() or 'Surface'
            return context.window_manager.invoke_props_dialog(self, title="Rename", width=320)
        return context.window_manager.invoke_confirm(self,event)
    def draw(self,context):
        if self.action=='RENAME':self.layout.prop(self,'new_name',text='Name')
    def execute(self,context):
        u=ui();ob=context.scene.objects.get(self.target);root=u.root_of(ob) if ob else None
        if not root or root not in u.roots_of(context.object):return {'CANCELLED'}
        try:
            if self.action in {'ADD','ADD_GROUP'}:add(context,root,self.tab,group=self.action=='ADD_GROUP')
            elif self.action=='RENAME':
                n=self.new_name.strip()
                if not n:raise ValueError('Name cannot be empty')
                if self.region==-2:
                    ob['hk_surface_group_label']=n
                    if ob.get('hk_editor_kind')=='SURFACE_GROUP':ob.name=n
                elif self.region>=0:
                    names=json.loads(ob.get('hk_author_region_labels','{}'));names[str(self.region)]=n;ob['hk_author_region_labels']=json.dumps(names)
                    rows=draft_regions(root)
                    if str(self.region) in rows:rows[str(self.region)]['name']=n;save_regions(root,rows)
                else:
                    ob['hk_author_label']=n;ob.name=n
                if not ob.get('hk_author_draft') and (self.region!=-1 or ob.get('hk_editor_kind') not in {'BODY','PIECE'}):self.report({'INFO'},'Geometry label is editor-only; no native name field')
            elif self.action=='DELETE':
                native=not ob.get('hk_author_draft') and self.region<100000
                if self.region==-2:
                    # A Surface group is not its owner body. Delete its surfaces only.
                    entries=[(mesh,rid) for mesh in root.children_recursive if mesh.get('wot_havok_surface_editor') for rid,_,owners,_ in u.region_rows(root,mesh) if surface_group_for(root,mesh,rid,owners)==ob]
                    for mesh,rid in entries:
                        if rid<100000:root['hk_author_native_deleted']=True
                        delete_region(context,mesh,rid)
                    if ob.get('hk_editor_kind')=='SURFACE_GROUP':
                        if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
                        for child in reversed(list(ob.children_recursive)):bpy.data.objects.remove(child,do_unlink=True)
                        bpy.data.objects.remove(ob,do_unlink=True);u.select_obj(context,root)
                    elif context.mode!='OBJECT':
                        bpy.ops.object.mode_set(mode='OBJECT');u.select_obj(context,ob)
                    native=False
                elif self.region>=0:delete_region(context,ob,self.region)
                else:
                    if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
                    children=list(ob.children_recursive)
                    native=native or any(not c.get('hk_author_draft') for c in children)
                    for child in reversed(children):bpy.data.objects.remove(child,do_unlink=True)
                    bpy.data.objects.remove(ob,do_unlink=True);u.select_obj(context,root)
                if native:root['hk_author_native_deleted']=True
            u.redraw();return {'FINISHED'}
        except Exception as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}


def row_tools(row,ob,region=-1):
    for action,icon in (('RENAME','GREASEPENCIL'),('DELETE','REMOVE')):
        op=row.operator('object.hk_list_edit',text='',icon=icon);op.target=ob.name;op.region=region;op.action=action


def check_export(root):
    # Native graph is not a Blender object graph. Never silently ignore new records.
    u=ui()
    drafts=[o.name for o in root.children_recursive if o.get('hk_author_draft')]
    pending_regions=set(draft_regions(root))
    for ob in root.children_recursive:
        if ob.get('wot_havok_surface_editor') and any(str(i) in pending_regions for i in u.face_values(ob,u.REGION_ID)):
            drafts.append(ob.name+' (new surface region)')
    if drafts:raise ValueError('New native physics records not yet serializable: '+', '.join(drafts[:5]))
    if root.get('hk_author_native_deleted'):raise ValueError('Native graph deletion requires graph rebuild; no Havok file written')


def native_name_changes(root):
    u=ui();result={}
    for ob in root.children_recursive:
        kind=ob.get('hk_editor_kind')
        if ob.get('hk_author_draft') or kind not in {'BODY','PIECE'} or 'hk_author_label' not in ob:continue
        r=u.record(ob);name=ob['hk_author_label']
        if name!=r.get('name'):result[(kind,r['item'],r['element'])]=name
    return result

CLASSES=(HK_OT_list_edit,)


def _surface_face_plan(ob,bm):
    """Resolve missing FACE metadata after ordinary Blender mesh edits.

    Existing source section IDs take precedence over editor-region colors.
    New disconnected geometry uses the last explicitly selected region only
    when that region exists. No face count/connectivity restrictions here.
    Return changes without mutating BMesh, so panel reads are safe.
    """
    from collections import Counter
    u=ui(); root=u.root_of(ob)
    if not root:return []
    layers=bm.faces.layers.int
    r,s,t,f=(layers.get(k) for k in (u.REGION_ID,'hk_normal_section',u.TAG,'hk_normal_face_id'))
    if r is None or s is None or t is None:return []
    rows=json.loads(ob.get('hk_editor_section_owners','[]'))
    keys=list(dict.fromkeys(tuple(row['key'][:2]) for row in rows if row.get('key')))
    section_region={i+1:keys.index(tuple(row['key'][:2]))+1 for i,row in enumerate(rows) if row.get('key')}
    drafts={int(k) for k in draft_regions(root)}
    valid=set(section_region.values())|drafts
    if not valid:return []
    faces=list(bm.faces); values={}; pending=[]
    for face in faces:
        ri,si,tag=int(face[r]),int(face[s]),int(face[t])
        if ri in drafts:values[face]=(ri,0,tag,face.material_index)
        elif si in section_region:values[face]=(section_region[si],si,tag,face.material_index)
        else:pending.append(face)
    # Non-destructive import of Blender's active/last region preference.
    active=bm.faces.active
    preferred=values.get(active)
    region=int(ob.get('hk_author_last_region',-1))
    if preferred is None and region in valid:
        choices=Counter(v for v in values.values() if v[0]==region)
        if choices:preferred=choices.most_common(1)[0][0]
    if preferred is None and len({v[0] for v in values.values()})==1:
        preferred=Counter(values.values()).most_common(1)[0][0] if values else None
    for _ in range(len(pending)+1):
        if not pending:break
        todo=[];n=0
        for face in pending:
            ri=int(face[r]); options=Counter(values[other] for e in face.edges for other in e.link_faces if other in values)
            if ri in valid:
                matching=Counter({v:c for v,c in options.items() if v[0]==ri})
                if not matching:matching=Counter(v for v in values.values() if v[0]==ri)
                options=matching
            if options:
                # At a seam prefer the active region, then a stable single owner.
                best=max(options.values()); choices=[v for v,c in options.items() if c==best]
                chosen=preferred if preferred in choices else min(choices)
            elif preferred is not None and (ri not in valid or preferred[0]==ri):chosen=preferred
            elif ri in drafts:chosen=(ri,0,65535,face.material_index)
            else:
                todo.append(face);continue
            values[face]=chosen;n+=1
        pending=todo
        if not n:break
    changes=[]
    for face,(ri,si,tag,slot) in values.items():
        before=(int(face[r]),int(face[s]),int(face[t]),face.material_index)
        after=(ri,si,tag,slot)
        if before!=after:changes.append((face,after,face[s]!=si or face[r]!=ri))
    return changes


def resolved_edit_regions(ob,bm):
    u=ui();layer=bm.faces.layers.int.get(u.REGION_ID)
    if layer is None:return {}
    if not any(f[layer]<=0 for f in bm.faces):return {}
    return {face:attrs[0] for face,attrs,_ in _surface_face_plan(ob,bm)}


def reconcile_surface(ob):
    """Do not alter unchanged native faces or connectivity. Only fill metadata."""
    import bmesh
    u=ui();edit=ob.mode=='EDIT'
    bm=bmesh.from_edit_mesh(ob.data) if edit else bmesh.new()
    try:
        if not edit:bm.from_mesh(ob.data)
        bm.faces.ensure_lookup_table();bm.faces.index_update()
        changes=_surface_face_plan(ob,bm)
        if not changes:return 0
        names=(u.REGION_ID,'hk_normal_section',u.TAG)
        if edit:
            layers=[bm.faces.layers.int.get(k) for k in names];fid=bm.faces.layers.int.get('hk_normal_face_id')
            for face,attrs,reset in changes:
                for layer,v in zip(layers,attrs):face[layer]=v
                face.material_index=attrs[3]
                if reset and fid is not None:face[fid]=0
            bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)
        else:
            layers=[ob.data.attributes.get(k) for k in names];fid=ob.data.attributes.get('hk_normal_face_id')
            for face,attrs,reset in changes:
                i=face.index
                for layer,v in zip(layers,attrs):layer.data[i].value=v
                ob.data.polygons[i].material_index=attrs[3]
                if reset and fid is not None:fid.data[i].value=0
            ob.data.update()
        return len(changes)
    finally:
        if not edit:bm.free()
