# SPDX-License-Identifier: MIT
"""Non-destructive conversion of imported Havok graph geometry to authored Fresh nodes.

The imported source remains untouched. This is a *rebuild* workflow, not a
lossless native TAG0 reparenter or full compressed BVH author.
"""

import json
import math
import uuid

import bpy
from bpy.props import EnumProperty
from mathutils import Matrix, Vector
from . import havok_editor_ui as ui, havok_primitives

MAX_NODES=200000
MAX_DEPTH=512


def walk_safe(root):
    """Non-recursive Blender Object traversal, also defensive of corrupt cycles."""
    stack=[(root,0)]
    seen=set()
    while stack:
        ob,depth=stack.pop()
        ident=ob.as_pointer()
        if ident in seen:continue
        seen.add(ident)
        if len(seen)>MAX_NODES or depth>MAX_DEPTH:
            raise ValueError('Imported Havok graph is too deep/large; no conversion attempted')
        yield ob
        stack.extend((ch,depth+1) for ch in reversed(list(ob.children)))


def chosen_body(context):
    selected=context.object
    root=ui.root_of(selected) if selected else None
    if root is None or root.get('wot_havok_procedural_no_source'):
        raise ValueError('Select a Body from a Normal-imported Havok asset')
    body=ui.body_of(selected) if selected else None
    if body is None and selected and selected.get('hk_editor_kind')=='BODY':
        body=selected
    if body is None:
        candidates=[b for b in walk_safe(root) if b.get('hk_editor_kind')=='BODY']
        active=[b for b in candidates if b.get('hk_game_active_body')]
        if len(active)==1:body=active[0]
        elif len(candidates)==1:body=candidates[0]
        else:raise ValueError('Select the exact Body to rebuild (source contains multiple Bodies)')
    return root,body


def surface_regions(root,body):
    result=[]
    for mesh in walk_safe(root):
        if mesh.type!='MESH' or not (mesh.get('wot_havok_surface_editor') or mesh.get('wot_havok_normal_mesh')):
            continue
        rows=ui.region_rows(root,mesh)
        ids={int(rid) for rid,_,owners,count in rows if count and body in owners}
        if ids:result.append((mesh, ids))
    return result


def plan(root, body, mode):
    mt=int(ui.motion_type(body))
    if mt not in (0,1,2):raise ValueError('Unsupported or placeholder Body motion type')
    convex=[o for o in walk_safe(body) if o.type=='MESH' and o.get('hk_editor_kind')=='CONVEX']
    regions=surface_regions(root,body)
    def leaf_piece_of(mesh):
        p=mesh.parent
        while p is not None and p!=body:
            if p.get('hk_editor_kind')=='PIECE':
                return p if not any(ch.get('hk_editor_kind')=='PIECE' for ch in p.children) else None
            p=p.parent
        return None
    leaves=[o for o in convex if leaf_piece_of(o) is not None]
    fracture=bool(leaves)
    if fracture:convex=leaves  # avoid duplicate Body-level preview
    if mode=='CONVEX':regions=[]
    elif mode=='SURFACES':convex=[];fracture=False
    elif mode!='AUTO':raise ValueError('Unknown geometry selection')
    if regions and mt!=0:
        raise ValueError('Moving Surface conversion is not lossless; select Convex only if that is your intended collision geometry')
    if fracture and mt!=2:raise ValueError('Fresh Fracture authoring requires a Dynamic Body')
    if fracture and regions:raise ValueError('Mixed fracture/Surface rebuild is not supported by this editor')
    pieces={};counts={}
    for ob in convex:
        if len(ob.data.vertices)<4:raise ValueError('Fresh solid Convex needs at least four vertices: '+ob.name)
        if ui.record(ob).get('shape_type') in ('hknpSphereShape','hknpCylinderShape','hknpTriangleShape'):
            raise ValueError('Primitive requires its own editable representation: '+ob.name)
        p=leaf_piece_of(ob)
        if p is not None:
            counts[p.as_pointer()]=counts.get(p.as_pointer(),0)+1
        parent=ob.parent
        while parent is not None and parent!=body:
            if parent.get('hk_editor_kind')=='PIECE' and not ui._hier_native_root(parent):pieces[parent.as_pointer()]=parent
            parent=parent.parent
        if parent!=body:raise ValueError('Invalid Body ownership: '+ob.name)
    if fracture and any(n>1 for n in counts.values()):raise ValueError('A Fracture Piece with several convex leaves needs compound authoring support; no geometry merged')
    for mesh,ids in regions:
        attr=mesh.data.attributes.get(ui.REGION_ID)
        if attr is None or attr.domain!='FACE' or attr.data_type!='INT':raise ValueError('Missing Surface region IDs: '+mesh.name)
        for rid in ids:
            owners=next((owners for i,_,owners,_ in ui.region_rows(root,mesh) if i==rid),[])
            if len(owners)!=1:raise ValueError('Shared Surface placement requires independent instance conversion')
    if not convex and not regions:raise ValueError('Selected Body has no supported visible collision geometry')
    return {'mode':mode,'convexes':convex,'pieces':list(pieces.values()),'leaves':len(convex)+sum(len(r) for _,r in regions),'regions':regions,'body_mode':'FRACTURE' if fracture else {0:'STATIC',1:'KEYFRAMED',2:'DYNAMIC'}[mt]}


def _draft_record(source):
    old=ui.record(source)
    kind=source.get('hk_editor_kind')
    if kind=='BODY':
        fields=json.loads(source.get('hk_editor_fields','{}'))
        vals=dict(old.get('values') or {})
        for key,identifier in fields.items():
            if identifier in source:
                value=source[identifier]
                if isinstance(value,(float,int,bool)):vals[key]=value
        mt=int(ui.motion_type(source))
        if mt not in (0,1,2):
            raise ValueError('Unsupported Body motion type')
        vals['motionType']=mt
        mass=float(vals.get('mass',1.))
        if mt in (1,2) and (not math.isfinite(mass) or mass<=0):
            raise ValueError('Imported Dynamic mass must be positive')
        if mt==0:vals['mass']=1.0
        for field in ('linearVelocity','angularVelocity'):
            for i in range(3):vals.setdefault('%s[%d]'%(field,i),0.)
        return {'name':str(old.get('name') or source.name),'item':-1,'element':-1,
                'shape':0,'shape_type':'','motion_type':mt,'motion_switchable':True,
                'values':vals,'position':[0,0,0,0],'orientation':[0,0,0,1]}
    if kind=='PIECE':
        return {'name':str(old.get('name') or source.name),'item':-1,'element':int(old.get('element',-1)),
                'parent':-1,
                'bindings':list(old.get('bindings') or []),'shape':0}
    return {'name':source.name,'shape':0,'shape_type':'Draft convex'}


def _new_empty(collection,root,parent,source,kind):
    result=ui._empty(collection,root,parent,source.name+' [Editable]',kind,_draft_record(source))
    result['hk_author_draft']=True
    result['hk_author_uuid']=uuid.uuid4().hex
    result['hk_tree_open']=True
    result['hk_author_label']=str(source.get('hk_author_label') or ui.record(source).get('name') or source.name)
    result.lock_location=(False,False,False)
    result.lock_rotation=(False,False,False)
    result.lock_scale=(kind=='BODY',)*3
    return result


def _preserve_pose(destination, source):
    destination.matrix_world=source.matrix_world.copy()


def _copy_convex(collection,root,parent,source):
    # A dedicated copy, never a linked mesh: user edits must not change source.
    ob=bpy.data.objects.new(source.name.replace(' | Convex preview','')+' [Editable]',source.data.copy())
    collection.objects.link(ob)
    ob.parent=parent
    ui.tagged(ob,root)
    ob['hk_editor_kind']='CONVEX'
    ob['hk_editor_record']=json.dumps({'name':ob.name,'shape':0,'shape_type':'Draft convex'})
    ob['hk_author_draft']=True
    ob['hk_author_uuid']=uuid.uuid4().hex
    ob.lock_location=(False,False,False)
    ob.lock_rotation=(False,False,False)
    ob.lock_scale=(False,False,False)
    ob.hide_set(False)
    ob.hide_render=True
    _preserve_pose(ob,source)
    return ob


def _owned_surface_mesh(collection, root, parent, original, region_ids):
    """Extract selected owned regions; remove all native source-only bookkeeping."""
    original.data.update()
    region_attribute=original.data.attributes.get(ui.REGION_ID)
    original.data.calc_loop_triangles()
    tris=[t for t in original.data.loop_triangles if int(region_attribute.data[t.polygon_index].value) in region_ids]
    used=sorted({i for tri in tris for i in tri.vertices})
    lut={v:i for i,v in enumerate(used)}
    verts=[tuple(original.data.vertices[i].co) for i in used]
    faces=[tuple(lut[i] for i in tri.vertices) for tri in tris]
    new_mesh=bpy.data.meshes.new(original.name+' Editable Regions')
    new_mesh.from_pydata(verts,[],faces);new_mesh.update()
    from . import havok_authoring as author
    rows=author.draft_regions(root);remap={};start=author.next_region(root)
    for rid in sorted(region_ids):
        new_id=start+len(remap);remap[rid]=new_id
        rows[str(new_id)]={'name':original.name+' / region '+str(rid),'owner':parent['hk_author_uuid'],'group':''}
    author.save_regions(root,rows);root['hk_author_next_region']=max(remap.values())+1
    tags=original.data.attributes.get(ui.TAG)
    first=original.data.attributes.get('hk_triangle_interior');second=original.data.attributes.get('hk_triangle_interior_second')
    visits={};rr=[];tt=[];ii=[]
    for tri in tris:
        idx=tri.polygon_index;count=visits.get(idx,0);visits[idx]=count+1
        rr.append(remap[int(region_attribute.data[idx].value)])
        tt.append(int(tags.data[idx].value) if tags else 65535)
        attr=second if count and second is not None else first
        ii.append(int(attr.data[idx].value) if attr is not None else 0)
    for key,data in ((ui.REGION_ID,rr),(ui.TAG,tt),('hk_triangle_interior',ii),('hk_normal_section',[0]*len(tris)),('hk_normal_face_id',[0]*len(tris))):
        made=new_mesh.attributes.new(name=key,type='INT',domain='FACE')
        for idx,v in enumerate(data):made.data[idx].value=v
    made=new_mesh.attributes.new(name='wot_havok_origin_id',type='INT',domain='POINT')
    ob=bpy.data.objects.new(original.name+' [Editable Regions]',new_mesh)
    collection.objects.link(ob)
    ob.parent=parent
    ui.tagged(ob,root)
    ob['wot_havok_surface_editor']=True
    ob['hk_author_draft']=True
    ob['hk_color_mode']='REGION'
    ob['hk_author_uuid']=uuid.uuid4().hex
    ob.lock_location=(False,False,False)
    ob.lock_rotation=(False,False,False)
    ob.lock_scale=(False,False,False)
    _preserve_pose(ob,original)
    for rid in region_ids:
        slot='hk_fresh_surface_bone_%d'%rid
        if slot in original:ob['hk_fresh_surface_bone_%d'%remap[rid]]=original[slot]
    return ob


def copy_profile(old_root,old,new_root,new,kind):
    from . import havok_profile_ui as profiles
    from .havok_fresh_profile_bridge import resolved
    vals=resolved(old_root,old,kind)
    if vals is None:return
    rows=profiles.load(new_root);n=max((p['number'] for p in rows.values()),default=-1)+1
    original=profiles.load(old_root).get(profiles.current(old_root,old,kind),{})
    p={'kind':kind,'number':n,'label_index':sum(x['kind']==kind for x in rows.values()),'name':profiles.profile_name(old_root,original) if original else kind.title(),'base':None,'values':vals}
    key='NEW_'+str(n);rows[key]=p;profiles.save(new_root,rows)
    new_root[profiles.name_key(p)]=p['name']
    for field,value in vals.items():new_root[profiles.field_key(p,field)]=value
    links=profiles.assignments(new_root);links[profiles.selection_key(new,kind)]=key
    new_root['hk_profile_links_v43']=json.dumps(links)


def fork(context,root,body,plan_data):
    original_selected=[o for o in context.selected_objects]
    out=None
    try:
        out=havok_primitives.add_empty_asset(context)
        collection=out.users_collection[0]
        out.name=(root.name+' | Editable '+body.name)[:62]
        out.matrix_world=root.matrix_world.copy()
        out['hk_fresh_geometry_mode']='CONVEX' if plan_data['convexes'] else 'SURFACES'
        out['hk_fresh_export_mode']='AUTO'
        out['hk_fresh_physics_mode']='FRESH_DEFAULT'
        out['hk_import_rebuild_source']=root.name
        out['hk_import_rebuild_body']=body.name
        out['hk_import_rebuild_lossless']=False
        out['hk_editor_view']='CONVEX' if plan_data['convexes'] else 'SURFACE'
        new_body=_new_empty(collection,out,out,body,'BODY')
        _preserve_pose(new_body,body)
        new_body['hk_editor_can_move']=True
        new_body['hk_game_active_body']=True
        new_body['hk_author_graph_mode']='AUTO'
        from .havok_editor_v59_state import set_mode
        set_mode(new_body,plan_data['body_mode'])
        copy_profile(root,body,out,new_body,'CONTACT')
        copy_profile(root,body,out,new_body,'MOTION')
        new_body.rotation_mode='QUATERNION'
        for label in ('linearVelocity','angularVelocity'):
            value=ui.velocity(body,label)
            if value is not None:ui.set_velocity(new_body,label,value)
        for key in ('hk_fresh_module','hk_author_module'):
            if key in body:new_body[key]=body[key]
        added=[]
        if plan_data['convexes']:
            all_pieces=plan_data['pieces']
            created={}
            def make_piece(src):
                identifier=src.as_pointer()
                if identifier in created:return created[identifier]
                parent=src.parent
                while parent and parent!=body and parent.get('hk_editor_kind')!='PIECE':parent=parent.parent
                dest_parent=make_piece(parent) if parent and parent!=body and not ui._hier_native_root(parent) else new_body
                dest=_new_empty(collection,out,dest_parent,src,'PIECE')
                _preserve_pose(dest,src)
                dest['hk_author_fracture_group']=bool(any(ch.get('hk_editor_kind')=='PIECE' for ch in src.children))
                if src.get('hk_fresh_bone_index') is not None:dest['hk_fresh_bone_index']=int(src['hk_fresh_bone_index'])
                copy_profile(root,src,out,dest,'DESTRUCTION')
                created[identifier]=dest
                return dest
            for piece in all_pieces:make_piece(piece)
            for source in plan_data['convexes']:
                ancestor=source.parent
                while ancestor and ancestor!=body and ancestor.get('hk_editor_kind')!='PIECE':ancestor=ancestor.parent
                dest_parent=make_piece(ancestor) if ancestor and ancestor!=body and not ui._hier_native_root(ancestor) else new_body
                new_mesh=_copy_convex(collection,out,dest_parent,source)
                if dest_parent==new_body:
                    for key in ('hk_fresh_bone_index','hk_fresh_bone_name'):
                        if key in source:new_mesh[key]=source[key]
                added.append(new_mesh)
        if plan_data['regions']:
            for mesh,ids in plan_data['regions']:
                added.append(_owned_surface_mesh(collection,out,new_body,mesh,ids))
        if not added:raise ValueError('Nothing converted')
        out['hk_import_rebuild_converted_meshes']=len(added)
        # The original source is not deactivated, renamed or mutated.
        ui.select_obj(context,new_body)
        context.view_layer.update()
        ui.apply_view(context,out,out['hk_editor_view'])
        context.scene.hk_editor_tab='BODIES'
        ui.redraw()
        return out
    except BaseException:
        if out is not None:
            for obj in list(walk_safe(out))[::-1]:
                data=obj.data
                bpy.data.objects.remove(obj,do_unlink=True)
                if data and data.users==0:
                    if data.__class__.__name__=='Mesh':bpy.data.meshes.remove(data)
                    elif data.__class__.__name__=='Armature':bpy.data.armatures.remove(data)
        for obj in original_selected:
            if obj.name in bpy.data.objects:obj.select_set(True)
        if original_selected:context.view_layer.objects.active=original_selected[0]
        raise


class HK_OT_import_fork(bpy.types.Operator):
    bl_idname='object.hk_v60_editable_copy'
    bl_label='Make Editable Fresh Copy'
    bl_description='Rebuild one imported Body into independent Blender geometry. Original native file and hierarchy remain untouched.'
    bl_options={'UNDO','REGISTER'}
    geometry:EnumProperty(name='Geometry',items=[
        ('AUTO','All supported geometry','Copy the selected Body collision hulls and owned static mesh regions'),
        ('CONVEX','Convex only','Copy collision hulls and fracture leaf hierarchy; omit Surface regions'),
        ('SURFACES','Static Surfaces only','Keep triangle mesh geometry; omit Convex previews')],default='AUTO')
    @classmethod
    def poll(cls,context):
        root=ui.root_of(context.object) if context.object else None
        return context.mode=='OBJECT' and bool(root and not root.get('wot_havok_procedural_no_source'))
    def invoke(self,context,event):
        try:chosen_body(context)
        except ValueError as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self,width=470)
    def draw(self,context):
        col=self.layout
        col.prop(self,'geometry',expand=True)
        col.label(text='Only the selected Body is copied. Original stays intact.',icon='INFO')
        col.label(text='Fresh rebuild: native radius, special Shape and bond data may differ.')
        col.label(text='Fracture bonds are regenerated; validate and test in WoT.')
    def execute(self,context):
        try:
            root,body=chosen_body(context)
            recipe=plan(root,body,self.geometry)
            out=fork(context,root,body,recipe)
            from tempfile import TemporaryDirectory
            from pathlib import Path
            from .havok_unified_export import export
            from .native_v28 import WoT_Havok_Serializer_V1 as ser
            try:
                with TemporaryDirectory(prefix='ares_editable_') as folder:
                    path=Path(folder)/'editable.havok';export(out,context,str(path));ser.decode(path.read_bytes())
                out['hk_v59_validation']='PASS: editable copy compiled and read back'
                self.report({'INFO'},'Editable copy created and validated: '+out.name)
            except Exception as exc:
                out['hk_v59_validation']='FAIL: '+str(exc)
                self.report({'WARNING'},('Editable copy created; export needs repair: '+str(exc))[:230])
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc));return {'CANCELLED'}


CLASSES=(HK_OT_import_fork,)
