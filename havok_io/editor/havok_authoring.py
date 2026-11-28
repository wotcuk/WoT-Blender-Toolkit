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
    for ob in ui().hk_safe_descendants(root):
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
        return next((o for o in ui().hk_safe_descendants(root) if o.get('hk_editor_kind')=='SURFACE_GROUP' and o.get('hk_author_uuid')==info['group']),None)
    if len(owners)==1:return owners[0]
    return None


def creation_parent(root, active, kind):
    u=ui()
    if not active or u.root_of(active)!=root:return root
    if kind=='SURFACES' and root.get('wot_havok_import_mode')=='PRO':
        return u.body_of(active) or root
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


def add(context,root,kind,group=False,module=None):
    u=ui();from . import core, havok_primitives
    from mathutils import Vector
    active=context.object
    # Pro Regions are independent triangle meshes, not empty grouping nodes.
    if kind=='SURFACES' and root.get('wot_havok_import_mode')=='PRO':group=False
    parent=creation_parent(root,active,kind) if not group else root
    owner=u.body_of(parent)
    if root.get('hk_v30_rigid_settings'):
        from . import havok_editor_v61_live as live
        if not live.can_add(root,owner,kind,group):
            raise ValueError('This imported structure cannot yet accept this new node; select a rigid Body and add a Convex Part')
        parent=owner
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
        from . import havok_module_editor as me
        if root.get('wot_havok_import_mode')=='PRO' and me.editable_tree(root):
            if module is None:
                me.ensure_modules(root);module=me.module_of(active)
            if module is None:module=me.create_module(root,me.unique_name(root))
            if me.module_of(module)!=module or u.root_of(module)!=root:raise ValueError('Invalid module parent')
            parent=module
        r={'name':'Body','item':-1,'element':-1,'shape':0,'motion_type':0,'shape_type':'','values':{'mass':1.0,'motionType':0,**{k+'[%d]'%i:0.0 for k in ('linearVelocity','angularVelocity') for i in range(3)}},'motion_switchable':True,'position':[0,0,0,0],'orientation':[0,0,0,1]}
        ob=u._empty(coll,root,parent,'Body','BODY',r);r['name']=ob.name;ob['hk_editor_record']=json.dumps(r)
        ob['hk_editor_can_move']=True;ob.rotation_mode='QUATERNION'
        if root.get('wot_havok_procedural_no_source'):
            from .havok_editor_v59_state import set_mode
            set_mode(ob,'STATIC')
        # Selected game Body is controlled by the exclusive N-panel checkbox.
        # Legacy hk_author_destruction_root_index is no longer necessary.
    else:
        # Convex authoring uses quads; Surface retains the original triangle IDs.
        faces = ((0,3,2,1),(4,5,6,7),(0,1,5,4),(1,2,6,5),(2,3,7,6),(3,0,4,7)) if kind=='PARTS' or (kind=='SURFACES' and root.get('wot_havok_import_mode')=='PRO') else havok_primitives.CUBE_FACES
        mesh=bpy.data.meshes.new('Collision');mesh.from_pydata(havok_primitives.CUBE_VERTICES,[],faces);mesh.update()
        ob=bpy.data.objects.new('Region' if kind=='SURFACES' and root.get('wot_havok_import_mode')=='PRO' else 'Surface' if kind=='SURFACES' else 'Part',mesh);coll.objects.link(ob);u.tagged(ob,root)
        ob.parent=parent
        if kind=='SURFACES':
            rid=next_region(root);root['hk_author_next_region']=rid+1
            rows=draft_regions(root);rows[str(rid)]={'name':ob.name,'owner':owner.get('hk_author_uuid',owner.name) if owner else '', 'group':parent.get('hk_author_uuid','') if parent.get('hk_editor_kind')=='SURFACE_GROUP' else ''};save_regions(root,rows)
            ob['wot_havok_surface_editor']=True;ob['hk_color_mode']='REGION'
            core._face_int_attribute(mesh,u.REGION_ID,[rid]*len(mesh.polygons));core._face_int_attribute(mesh,u.TAG,[65535]*len(mesh.polygons))
            core._face_int_attribute(mesh,'hk_normal_section',[0]*len(mesh.polygons));core._face_int_attribute(mesh,'hk_normal_face_id',[0]*len(mesh.polygons));core._point_int_attribute(mesh,'wot_havok_origin_id',[0]*len(mesh.vertices))
            if root.get('wot_havok_import_mode')=='PRO':
                from .havok_region_editor import init_region
                init_region(ob,rid);ob['hk_fresh_surface_bone_%d'%rid]=-1;ob['hk_pro_surface_mass_%d'%rid]=0.
                ob.id_properties_ui('hk_fresh_surface_bone_%d'%rid).update(min=-1,max=65534)
                ob.id_properties_ui('hk_pro_surface_mass_%d'%rid).update(min=0.)
            else:u.paint_colors(ob,'REGION')
        else:
            ob['hk_editor_kind']='CONVEX';ob['hk_editor_record']=json.dumps({'name':ob.name,'shape_type':'Draft convex','shape':0})
            ob['hk_author_draft']=True
            from .havok_part_colors import assign_parts
            assign_parts(u.hk_safe_descendants(root))
            ca=mesh.color_attributes.new(name='HK Convex Color',type='FLOAT_COLOR',domain='CORNER');ca.data.foreach_set('color',list(ob.color)*len(mesh.loops));mesh.color_attributes.active_color_index=0
    ob['hk_author_uuid']=ident;ob['hk_author_draft']=True
    if root.get('hk_v30_rigid_settings'):
        from .native_v28.blender_topology import configure_node
        configure_node(ob,dict(kind='Convex',mode='solid',density=1.,max_penetration=.01,convex_radius=0.))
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
        if self.action=='DELETE':
            return context.window_manager.invoke_props_dialog(self,title='Delete Havok item?',width=360)
        return self.execute(context)
    def draw(self,context):
        if self.action=='RENAME':self.layout.prop(self,'new_name',text='Name')
        elif self.action=='DELETE':
            self.layout.label(text='Are you sure you want to delete this item?',icon='ERROR')
            self.layout.label(text=self.target)
            self.layout.label(text='Selected region faces will be deleted.' if self.region>=0 else 'Child objects may also be deleted.')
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
                from . import havok_module_editor as me
                if me.editable_tree(root):
                    if self.region==-2 and ob.get('hk_editor_kind')=='BODY':
                        me.delete_owned_surfaces(context,root,ob)
                    else:me.delete_tree(context,root,ob,self.region if self.region>=0 else -1)
                    return {'FINISHED'}
                if root.get('hk_v30_rigid_settings'):
                    from . import havok_editor_v61_live as live
                    if not live.can_remove(root,ob,self.region):
                        raise ValueError('Removing this node requires ownership or surface remapping; not deleted')
                native=not ob.get('hk_author_draft') and self.region<100000
                if self.region==-2:
                    # A Surface group is not its owner body. Delete its surfaces only.
                    entries=[(mesh,rid) for mesh in ui().hk_safe_descendants(root) if mesh.get('wot_havok_surface_editor') for rid,_,owners,_ in u.region_rows(root,mesh) if surface_group_for(root,mesh,rid,owners)==ob]
                    for mesh,rid in entries:
                        if rid<100000:root['hk_author_native_deleted']=True
                        delete_region(context,mesh,rid)
                    if ob.get('hk_editor_kind')=='SURFACE_GROUP':
                        if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
                        for child in reversed(list(ui().hk_safe_descendants(ob))):bpy.data.objects.remove(child,do_unlink=True)
                        bpy.data.objects.remove(ob,do_unlink=True);u.select_obj(context,root)
                    elif context.mode!='OBJECT':
                        bpy.ops.object.mode_set(mode='OBJECT');u.select_obj(context,ob)
                    native=False
                elif self.region>=0:delete_region(context,ob,self.region)
                else:
                    if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
                    children=list(ui().hk_safe_descendants(ob))
                    native=native or any(not c.get('hk_author_draft') for c in children)
                    for child in reversed(children):bpy.data.objects.remove(child,do_unlink=True)
                    bpy.data.objects.remove(ob,do_unlink=True);u.select_obj(context,root)
                if native:root['hk_author_native_deleted']=True
            u.redraw();return {'FINISHED'}
        except Exception as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}


def row_tools(row,ob,region=-1):
    controls=row.row(align=True);controls.operator_context='INVOKE_DEFAULT'
    for action,icon in (('RENAME','GREASEPENCIL'),('DELETE','REMOVE')):
        op=controls.operator('object.hk_list_edit',text='',icon=icon);op.target=ob.name;op.region=region;op.action=action


def check_export(root):
    """Validate graph additions before touching an output file."""
    return native_convex_specs(root)


def native_name_changes(root):
    u=ui();result={}
    for ob in ui().hk_safe_descendants(root):
        kind=ob.get('hk_editor_kind')
        if ob.get('hk_author_draft') or kind not in {'BODY','PIECE'} or 'hk_author_label' not in ob:continue
        r=u.record(ob);name=ob['hk_author_label']
        if name!=r.get('name'):result[(kind,r['item'],r['element'])]=name
    return result

CLASSES=(HK_OT_list_edit,)


def _surface_face_plan(ob,bm):
    from .havok_mesh_edit import plan
    return [(f,row[:4],True) for f,row in plan(ob,bm)[0]]


def resolved_edit_regions(ob,bm):
    u=ui();layer=bm.faces.layers.int.get(u.REGION_ID)
    if layer is None:return {}
    if not any(f[layer]<=0 for f in bm.faces):return {}
    return {face:attrs[0] for face,attrs,_ in _surface_face_plan(ob,bm)}


def reconcile_surface(ob):
    from .havok_mesh_edit import reconcile
    return reconcile(ob)[0]


def native_convex_specs(root):
    """Compile draft Blender Bodies to native convex/compound export inputs.

    An active game Body with 1..16 convex parts is emitted as a Compound and
    bound to the verified Destruction root[0]. Other single-Part Bodies remain
    ordinary independent physics additions. No hidden native root index input.
    """
    from .havok_editor_transforms import BASIS
    from mathutils import Vector
    from . import havok_editor_ui as editor
    drafts=[o for o in ui().hk_safe_descendants(root) if o.get('hk_author_draft')]
    newbodies=[o for o in drafts if o.get('hk_editor_kind')=='BODY']
    selected=editor.selected_game_body(root)
    if not drafts:return []
    accepted=set();specs=[]
    for body in newbodies:
        direct=[o for o in body.children if o.get('hk_author_draft') and o.get('hk_editor_kind')=='CONVEX']
        if not 1<=len(direct)<=16:
            raise ValueError('New Body "%s" needs 1..16 direct Convex Parts'%body.name)
        for part in direct:
            if part.type!='MESH':raise ValueError('Convex Part must be an editable Blender mesh')
            if part.mode=='EDIT':part.update_from_editmode()
            if len(part.data.vertices)<4:raise ValueError('Convex Part needs at least 4 vertices')
        local_body=body.matrix_local.copy()
        rot=local_body.to_3x3();gram=rot.transposed()@rot
        if abs(rot.determinant()-1)>1e-5 or any(abs(gram[i][j]-(1 if i==j else 0))>1e-5 for i in range(3) for j in range(3)):
            raise ValueError('New Body "%s" has scale/shear. Apply scale on its Parts instead.'%body.name)
        bmat=BASIS.inverted()@local_body@BASIS
        q=bmat.to_quaternion().normalized()
        # Explicit coordinate translation, not a shared instance transform.
        # This supports Blender Edit Mode vertices, G/R/S and separate Parts.
        parts=[]
        for part in direct:
            part_local=body.matrix_world.inverted_safe()@part.matrix_world
            points=[tuple(BASIS.inverted().to_3x3()@(part_local@v.co)) for v in part.data.vertices]
            parts.append(points)
        rec=editor.record(body);mt=editor.motion_type(body)
        if mt not in (0,2):raise ValueError('Unsupported motion type on draft Body')
        value=rec.get('values',{});mass=float(value.get('mass',1.))
        def vect(key):
            x=editor.velocity(body,key)
            if x is None:return [float(value.get('%s[%d]'%(key,i),0.)) for i in range(3)]
            return tuple((-1 if key=='angularVelocity' else 1)*(BASIS.inverted().to_3x3()@x))
        spec=dict(name=body.get('hk_author_label',body.name),position=tuple(bmat.translation),
                  orientation=(q.x,q.y,q.z,q.w),mass=mass,dynamic=(mt==2),
                  linear_velocity=vect('linearVelocity'),angular_velocity=vect('angularVelocity'))
        game_body = (body == selected)
        if len(parts)>=2 and not game_body:
            raise ValueError('Body "%s" has %d Parts: select the Active Destruction Body for this Body before Compound export.' % (body.name,len(parts)))
        if game_body:
            if mt!=2:raise ValueError('Active game Body must be Dynamic')
            # V5.4 destruction connection graph. Existing graph stays untouched
            # unless a *new* active Compound is exported. Explicit custom edges
            # use the visible Part creation order (1-based), then remap to native
            # fracture slots after geometric matching.
            mode=str(body.get('hk_author_graph_mode','AUTO')).upper()
            if mode not in {'AUTO','PRESERVE','CUSTOM'}:
                raise ValueError('hk_author_graph_mode must be AUTO, PRESERVE or CUSTOM')
            graph_edges=None
            if mode=='CUSTOM':
                try:graph_edges=json.loads(body.get('hk_author_graph_edges_json','[]'))
                except (ValueError,TypeError) as e:raise ValueError('Invalid Body graph_edges JSON: '+str(e))
            spec.pop('dynamic');spec.update(parts=parts,root_index=0,
                                             graph_mode=mode,graph_edges=graph_edges)
        else:
            spec['vertices']=parts[0]
        specs.append(spec)
        accepted.update([body.as_pointer()]+[p.as_pointer() for p in direct])
    other=[o.name for o in drafts if o.as_pointer() not in accepted]
    if other:raise ValueError('Unserialized new Havok entries: '+', '.join(other[:7]))
    pending=set(draft_regions(root))
    if any(o.get('wot_havok_surface_editor') and any(str(rid) in pending for rid in ui().face_values(o,ui().REGION_ID)) for o in ui().hk_safe_descendants(root)):
        raise ValueError('Draft Surface regions need compressed-mesh graph generation; none were silently omitted')
    if root.get('hk_author_native_deleted'):
        raise ValueError('Native graph deletion requires graph rebuild; no Havok file written')
    return specs

