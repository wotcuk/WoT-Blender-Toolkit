"""Pro module tree and geometry-parent operations (Blender 4.3).
Module empties are identity-transform containers; never native physics objects.
Native imported source topology is not silently rebuilt or destructively changed.
"""
import json,re,uuid
import bpy
from bpy.props import StringProperty,IntProperty,EnumProperty
from bpy.app.handlers import persistent

K='hk_editor_kind';MN='hk_module_name';SRC='hk_module_source_name';PICK='hk_v92_parent_pick'

def ui():
    from . import havok_editor_ui
    return havok_editor_ui

def author():
    from . import havok_authoring
    return havok_authoring

def nodes(root):return list(ui().hk_safe_descendants(root))
def modules(root):return [o for o in root.children if o.get(K)=='MODULE']
def module_of(ob):
    while ob is not None:
        if ob.get(K)=='MODULE':return ob
        ob=ob.parent
    return None

def move(ob,parent):
    # Update the dependency graph before changing the parent of a newly created
    # Empty; preserve world transforms, including non-origin Havok roots.
    bpy.context.view_layer.update()
    world=ob.matrix_world.copy();ob.parent=parent;ob.matrix_world=world
    bpy.context.view_layer.update()

def is_pro(root):return root is not None and root.get('wot_havok_root') and root.get('wot_havok_import_mode')=='PRO'
def editable_tree(root):return bool(is_pro(root) and root.get('wot_havok_procedural_no_source') and not root.get('hk_v30_rigid_settings'))

def valid_name(root,name,except_module=None):
    name=str(name).strip()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_]{0,119}',name):raise ValueError('Module name: 1–120 letters, digits or underscores; start with a letter/digit')
    if any(o!=except_module and o.get(MN)==name for o in modules(root)):raise ValueError('Module name already exists: '+name)
    return name

def unique_name(root,base='n_wood0_1'):
    used={o.get(MN) for o in modules(root)}
    if base not in used:return base
    i=2
    while '%s_%d'%(base,i) in used:i+=1
    return '%s_%d'%(base,i)

def create_module(root,name,source=None,validate=True):
    if validate:name=valid_name(root,name)
    ob=ui()._empty(root.users_collection[0],root,root,name,'MODULE',{})
    ob[MN]=name
    if source is not None:ob[SRC]=source
    ob['hk_tree_open']=True;ob['hk_module_uuid']=uuid.uuid4().hex
    # Identity basis relative to asset, not world origin. Lock all axes.
    from mathutils import Matrix
    ob.matrix_parent_inverse=Matrix.Identity(4);ob.matrix_basis=Matrix.Identity(4)
    ob.empty_display_size=.001;ob.hide_render=True;ob.hide_set(True)
    return ob

def import_membership(root):
    """Original source names and Body array identities, not visual display names."""
    layout=json.loads(root.get('hk_v35_resource_layout','[]'));mapping={};names=[]
    for module in layout:
        name=module['name'];names.append(name)
        for resource in module['resources']:
            for system in resource['systems']:
                for body in system['bodies']:
                    key=(system['body_array'],body['element'])
                    if key in mapping and mapping[key]!=name:raise ValueError('Native Body shared across modules; cannot move it silently')
                    mapping[key]=name
    return names,mapping

def ensure_modules(root):
    """Migration for V91 blend files and new Pro imports, outside panel draw."""
    if not is_pro(root):return []
    bodies=[o for o in nodes(root) if o.get(K)=='BODY'];loose=[o for o in bodies if module_of(o) is None]
    existing={o.get(MN):o for o in modules(root)};source_names,mapping=import_membership(root)
    if not loose and (editable_tree(root) or not source_names):return modules(root)
    # Preserve every native module including modules with no displayed Body.
    if not editable_tree(root) and source_names:
        existing={o.get(SRC,o.get(MN)):o for o in modules(root)}
        for name in source_names:
            if name not in existing:existing[name]=create_module(root,name,source=name,validate=False)
        for b in loose:
            r=ui().record(b);name=mapping.get((r.get('item'),r.get('element')))
            if name is None:continue # do not guess imported source membership
            move(b,existing[name])
        return modules(root)
    if not editable_tree(root):return modules(root)
    for i,b in enumerate(bodies):
        if b not in loose:continue
        label=str(b.get('hk_author_label') or b.name)
        name=str(b.get('hk_fresh_module') or b.get('hk_author_module') or '').strip()
        if not name:name='n_wood0_1' if len(bodies)==1 else label if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_]{0,119}',label) else 'ares_module_%02d'%(i+1)
        if name not in existing:existing[name]=create_module(root,name,validate=False)
        move(b,existing[name])
    return modules(root)

def imported_rename(root,compiled):
    """Keep native source lookup names; rename only final semantic modules."""
    aliases={o[SRC]:o[MN] for o in modules(root) if SRC in o}
    for m in compiled:
        if m['name'] in aliases:
            name=aliases[m['name']];m['name']=name
            for role,a in m.items():
                if role!='name':a['name']=name
    return compiled

def active_body_id(body):return body.get('hk_author_uuid',body.name) if body is not None else ''

def region_ids(mesh):return set(ui().face_values(mesh,ui().REGION_ID))

def clear_region_fields(mesh,rid):
    for key in ('hk_fresh_surface_bone_%d','hk_fresh_surface_bonename_%d','hk_fresh_surface_name_%d','hk_pro_surface_mass_%d'):
        k=key%rid
        if k in mesh:del mesh[k]
    for key in ('hk_author_region_labels','hk_region_names'):
        if key in mesh:
            r=json.loads(mesh[key]);r.pop(str(rid),None);mesh[key]=json.dumps(r)
    if mesh.get('hk_author_last_region')==rid:del mesh['hk_author_last_region']

def prune_pairs(root,removed):
    for b in nodes(root):
        if b.get(K)!='BODY' or 'hk_v59_graph_pairs' not in b:continue
        try:pairs=json.loads(b['hk_v59_graph_pairs'])
        except (TypeError,ValueError):continue
        if isinstance(pairs,list):b['hk_v59_graph_pairs']=json.dumps([p for p in pairs if not isinstance(p,list) or not any(x in removed for x in p)])

def remove_object(ob):
    mesh=ob.data if ob.type=='MESH' else None
    bpy.data.objects.remove(ob,do_unlink=True)
    if mesh is not None and mesh.users==0:bpy.data.meshes.remove(mesh)

def erase_faces(mesh,rids):
    """Object-mode BMesh edit, retaining all other region attributes and geometry."""
    import bmesh
    if mesh.data.users>1:mesh.data=mesh.data.copy()
    bm=bmesh.new()
    try:
        bm.from_mesh(mesh.data);layer=bm.faces.layers.int.get(ui().REGION_ID)
        if layer is None:raise ValueError('Surface region attribute missing: '+mesh.name)
        doomed=[f for f in bm.faces if f[layer] in rids]
        bmesh.ops.delete(bm,geom=doomed,context='FACES')
        bm.to_mesh(mesh.data);mesh.data.update()
        for rid in rids:clear_region_fields(mesh,rid)
        return len(bm.faces)==0
    finally:bm.free()

def delete_tree(context,root,target,region=-1):
    """Delete real descendants AND detached shared Surface faces owned by them.
    Draft only: never destroy a native imported source resource by guessing ownership.
    """
    u=ui();a=author()
    if not editable_tree(root):raise ValueError('Imported native topology is protected; rebuild/edit a Pro draft to change ownership')
    if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
    all_nodes=nodes(root);rows=a.draft_regions(root);remove=set()
    if region>=0:dead_ids={region}
    else:
        remove={target,*nodes(target)}
        body_ids={v for x in remove if x.get(K)=='BODY' for v in (active_body_id(x),x.name)}
        group_ids={x.get('hk_author_uuid') for x in remove if x.get(K)=='SURFACE_GROUP'}-{None,''}
        dead_ids={int(k) for k,v in rows.items() if v.get('owner') in body_ids or v.get('group') in group_ids}
        for ob in remove:
            if ob.get('hk_v93_region_id') is not None:
                dead_ids.add(int(ob['hk_v93_region_id']));continue
            if ob.get('wot_havok_surface_editor'):
                for rid in region_ids(ob):
                    data=rows.get(str(rid),{});owner=data.get('owner');group=data.get('group')
                    # Shared mesh may be physically parented to one of the groups,
                    # yet contain another group's live faces. Keep those faces.
                    if owner and owner not in body_ids and group not in group_ids:continue
                    if group and group not in group_ids and owner not in body_ids:continue
                    dead_ids.add(rid)
    # Preflight region mapping; no native source face ID is guessed.
    edits=[]
    for mesh in all_nodes:
        if not mesh.get('wot_havok_surface_editor'):continue
        ids=region_ids(mesh);hit=ids&dead_ids
        if hit:edits.append((mesh,hit,ids-hit))
        if mesh in remove and ids-dead_ids:
            remove.discard(mesh);move(mesh,root) # shared live surface survives parent deletion
    for mesh,hit,remaining in edits:
        if mesh not in remove and erase_faces(mesh,hit):remove.add(mesh)
    for rid in dead_ids:rows.pop(str(rid),None)
    a.save_regions(root,rows)
    prune_pairs(root,{x.get('hk_author_uuid') for x in remove if x.get('hk_author_uuid')})
    # deepest first; keep data of unrelated instances
    def depth(x):
        d=0
        while x.parent is not None:d+=1;x=x.parent
        return d
    for ob in sorted(remove,key=depth,reverse=True):remove_object(ob)
    cancel_pick(root);u.select_obj(context,root);u.redraw()
    return len(remove),len(dead_ids)

def delete_owned_surfaces(context,root,body):
    """The implicit Surface list group is NOT a Body delete action."""
    if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
    a=author();rows=a.draft_regions(root);owner={active_body_id(body),body.name}
    rids={int(k) for k,v in rows.items() if v.get('owner') in owner}
    for mesh in nodes(root):
        if not mesh.get('wot_havok_surface_editor'):continue
        hit=region_ids(mesh)&rids
        if hit and (mesh.get('hk_v93_region_id') is not None or erase_faces(mesh,hit)):remove_object(mesh)
    for rid in rids:rows.pop(str(rid),None)
    a.save_regions(root,rows);cancel_pick(root);ui().select_obj(context,body);ui().redraw()


def pick_state(root):
    try:return json.loads(root.get(PICK,'{}'))
    except (TypeError,ValueError):return {}

def cancel_pick(root):
    for k in (PICK,'hk_v3_pick_target'):
        if k in root:del root[k]

def parent_group(root,ob,rid=-1):
    if rid>=0:
        entry=author().draft_regions(root).get(str(rid),{});uid=entry.get('group')
        return next((g for g in nodes(root) if g.get(K)=='SURFACE_GROUP' and uid and g.get('hk_author_uuid')==uid),None)
    if ob is None:return None
    p=ob.parent
    while p is not None and p!=root and p.get(K) not in {'BODY','MODULE'}:
        if p.get(K) in {'COMPOUND_GROUP','PIECE'}:return p
        p=p.parent
    return None

def source_owner(root,ob,rid):
    if rid<0:return ui().body_of(ob)
    v=author().draft_regions(root).get(str(rid),{}).get('owner')
    return next((b for b in nodes(root) if b.get(K)=='BODY' and v and active_body_id(b)==v),None)

def can_pick_source(root,ob,rid):
    return editable_tree(root) and (str(rid) in author().draft_regions(root) if rid>=0 else bool(ob.get('hk_author_draft')) and ob.get(K) in {'CONVEX','PIECE','COMPOUND_GROUP'})

def can_parent(root,source,rid,target):
    u=ui()
    if source is None or target is None or source==target or u.root_of(source)!=root or u.root_of(target)!=root or not can_pick_source(root,source,rid):return False
    if rid>=0:
        if target.get(K)!='SURFACE_GROUP':return False
    else:
        if target.get(K)!='COMPOUND_GROUP':return False
        if target in nodes(source):return False
        # A native fracture leaf wrapper is a semantic hierarchy node. Its
        # group-parent changes use the existing dedicated fracture editor.
        if source.get(K)=='PIECE' and any(c.get(K)=='PIECE' for c in source.children):return False
    return True

def set_geometry_parent(root,ob,rid,target):
    u=ui();a=author();owner=source_owner(root,ob,rid)
    if target is not None and not can_parent(root,ob,rid,target):raise ValueError('Choose a compatible Compound or Region in the current list')
    if rid>=0:
        rows=a.draft_regions(root);entry=rows.get(str(rid))
        if entry is None:raise ValueError('Native Surface ownership is protected')
        new=u.body_of(target) if target is not None else owner
        entry['group']=target.get('hk_author_uuid','') if target is not None else ''
        entry['owner']=active_body_id(new);a.save_regions(root,rows)
        # Shared meshes keep per-face registry as authority. Move only single-region object.
        if region_ids(ob)=={rid}:move(ob,target or new or root)
        elif ob.parent is not None and ob.parent!=root:move(ob,root)
    else:
        old=parent_group(root,ob);new=target or owner or root
        new_owner=u.body_of(new)
        move(ob,new)
        # Existing manual edges across Fracture parent groups are not valid.
        # Remove only links involving a leaf moved out of a PIECE hierarchy.
        if owner!=new_owner or (old is not None and old.get(K)=='PIECE' and old!=new):
            prune_pairs(root,{x.get('hk_author_uuid') for x in [ob]+nodes(ob) if x.get('hk_author_uuid')})
    u.redraw()

class HK_OT_v92_module(bpy.types.Operator):
    bl_idname='object.hk_v92_module';bl_label='Edit Havok Module';bl_options={'UNDO'}
    action:EnumProperty(items=[('ADD','Add Module',''),('ADD_BODY','Add Body',''),('RENAME','Rename Module',''),('DELETE','Delete Module',''),('MIGRATE','Organize Modules','')])
    target:StringProperty();new_name:StringProperty(name='Module Name')
    @classmethod
    def poll(cls,context):return context.mode=='OBJECT' and ui().editor_poll(context)
    def invoke(self,context,event):
        ob=bpy.data.objects.get(self.target);root=ui().root_of(ob)
        if root is None:return {'CANCELLED'}
        if self.action=='RENAME':self.new_name=ob.get(MN,'');return context.window_manager.invoke_props_dialog(self,width=340)
        if self.action=='ADD':self.new_name=unique_name(root);return context.window_manager.invoke_props_dialog(self,width=340)
        if self.action=='DELETE':return context.window_manager.invoke_confirm(self,event)
        return self.execute(context)
    def draw(self,context):self.layout.prop(self,'new_name')
    def execute(self,context):
        u=ui();ob=bpy.data.objects.get(self.target);root=u.root_of(ob)
        if not is_pro(root):return {'CANCELLED'}
        try:
            if self.action=='MIGRATE':ensure_modules(root)
            elif self.action=='RENAME':
                if ob.get(K)!='MODULE':return {'CANCELLED'}
                if SRC in ob and 'hk_v37_rigid_resources' not in root:raise ValueError('This import has no migrated module export path')
                name=valid_name(root,self.new_name,ob);ob[MN]=name;ob.name=name
            else:
                if not editable_tree(root):raise ValueError('Imported source topology is protected; module structure is editable in a Pro draft')
                if self.action=='ADD':u.select_obj(context,create_module(root,self.new_name))
                elif self.action=='ADD_BODY':
                    if ob.get(K)!='MODULE':return {'CANCELLED'}
                    author().add(context,root,'BODIES',module=ob);ob['hk_tree_open']=True
                elif self.action=='DELETE':
                    if ob.get(K)!='MODULE':return {'CANCELLED'}
                    delete_tree(context,root,ob)
            u.redraw();return {'FINISHED'}
        except Exception as e:self.report({'ERROR'},str(e));return {'CANCELLED'}

class HK_OT_v92_parent_pick(bpy.types.Operator):
    bl_idname='object.hk_v92_parent_pick';bl_label='Havok Geometry Parent';bl_options={'UNDO'}
    action:EnumProperty(items=[('START','Select Parent',''),('DETACH','Clear Parent',''),('COMMIT','Set Parent','')])
    target:StringProperty();region:IntProperty(default=-1)
    @classmethod
    def poll(cls,context):return context.mode=='OBJECT' and ui().editor_poll(context)
    @classmethod
    def description(cls,context,props):return {'START':'Select Compound / Region parent','DETACH':'Remove from Compound / Region; keep Body ownership','COMMIT':'Set selected parent'}[props.action]
    def execute(self,context):
        u=ui();ob=bpy.data.objects.get(self.target);root=u.root_of(ob)
        if not is_pro(root):return {'CANCELLED'}
        try:
            if self.action=='START':
                if not can_pick_source(root,ob,self.region):raise ValueError('Native geometry hierarchy is protected')
                cancel_pick(root);tab='SURFACES' if self.region>=0 else 'PARTS';root[PICK]=json.dumps(dict(source=ob.name,region=self.region,tab=tab));context.scene.hk_editor_tab=tab;u.select_obj(context,ob)
            elif self.action=='DETACH':
                if not can_pick_source(root,ob,self.region):raise ValueError('Native geometry hierarchy is protected')
                set_geometry_parent(root,ob,self.region,None);cancel_pick(root)
            else:
                state=pick_state(root);source=bpy.data.objects.get(state.get('source',''));rid=state.get('region',-1)
                if not can_parent(root,source,rid,ob):raise ValueError('Invalid parent or incompatible Body ownership')
                set_geometry_parent(root,source,rid,ob);cancel_pick(root);ob['hk_tree_open']=True;u.select_obj(context,source)
            u.redraw();return {'FINISHED'}
        except Exception as e:self.report({'ERROR'},str(e));return {'CANCELLED'}

class HK_OT_v92_cancel_pick(bpy.types.Operator):
    bl_idname='object.hk_v92_cancel_pick';bl_label='Cancel Havok Selection';bl_description='Emergency reset: clear all Havok pick states in the current scene'
    def execute(self,context):
        for ob in context.scene.objects:
            if ob.get('wot_havok_root'):cancel_pick(ob)
        ui().redraw();return {'FINISHED'}

CLASSES=(HK_OT_v92_module,HK_OT_v92_parent_pick,HK_OT_v92_cancel_pick)

def migrate_open_scenes():
    # Timer is outside RNA draw callbacks. Never switch modes or modify meshes.
    if bpy.context.mode!='OBJECT':return 1.0
    for root in list(bpy.data.objects):
        if not is_pro(root):continue
        try:cancel_pick(root);ensure_modules(root)
        except Exception as e:print('[Havok V92] Module migration:',root.name,str(e))
    return None

@persistent
def on_load(_):
    if not bpy.app.timers.is_registered(migrate_open_scenes):bpy.app.timers.register(migrate_open_scenes,first_interval=.2)

def register():
    if on_load not in bpy.app.handlers.load_post:bpy.app.handlers.load_post.append(on_load)
    if not bpy.app.timers.is_registered(migrate_open_scenes):bpy.app.timers.register(migrate_open_scenes,first_interval=.2)

def unregister():
    if on_load in bpy.app.handlers.load_post:bpy.app.handlers.load_post.remove(on_load)
    if bpy.app.timers.is_registered(migrate_open_scenes):bpy.app.timers.unregister(migrate_open_scenes)
