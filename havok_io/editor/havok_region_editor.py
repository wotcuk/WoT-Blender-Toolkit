"""Pro Region mesh / face-group editor. No scene scanning in panel draw.
A group is a single encoded tag + two interior bits; 0 is unassigned.
Native default tag 65535 is retained for unassigned faces.
"""
import json,uuid,colorsys
import bpy,bmesh
from bpy.props import IntProperty,BoolProperty,EnumProperty,CollectionProperty
from bpy.app.handlers import persistent
RID='hk_v93_region_id'; KIND='REGION_MESH'; GROUP='hk_v93_face_group'; COLOR='HK Surface Group Color'
TAG='hk_surface_tag'; INTER='hk_triangle_interior'; SECOND='hk_triangle_interior_second'; REGION='hk_shape_region'

from .havok_region_values import encode,decode,color,apply_membership,split_mixed_quad,uniform_face_code

def ui():
    from . import havok_editor_ui
    return havok_editor_ui

def is_region(ob):return bool(ob is not None and ob.type=='MESH' and ob.get(RID) is not None and ob.get('wot_havok_surface_editor'))

def pro_region(ob):
    if not is_region(ob):return False
    root=ui().root_of(ob);return bool(root and root.get('wot_havok_import_mode')=='PRO')

def objects(context):
    if context.mode!='EDIT_MESH':return []
    return list(context.objects_in_mode_unique_data)

def session(context):
    if context.mode!='EDIT_MESH' or not pro_region(context.object):return []
    obs=objects(context)
    return obs if obs and all(pro_region(o) for o in context.objects_in_mode) else []

def face_mode(context):return tuple(context.tool_settings.mesh_select_mode)==(False,False,True)

def label(code):
    t,a,b=decode(code)
    return 'Tag %d'%t+(' | Interior' if a==b==1 else ' | Mixed interior' if a!=b else '')

def add_definition(ob,code):
    if not any(g.code==code for g in ob.hk_v93_groups):
        g=ob.hk_v93_groups.add();g.code=code
    return next(i for i,g in enumerate(ob.hk_v93_groups) if g.code==code)

def attr(mesh,name,values):
    a=mesh.attributes.get(name)
    if a is None:a=mesh.attributes.new(name=name,type='INT',domain='FACE')
    a.data.foreach_set('value',list(values))

def read_attr(mesh,name,default):
    a=mesh.attributes.get(name)
    return [int(v.value) for v in a.data] if a is not None else [default]*len(mesh.polygons)

def activate_color(mesh):
    for i,a in enumerate(mesh.color_attributes):
        if a.name==COLOR:
            mesh.color_attributes.active_color_index=i;break

def init_region(ob,rid,*,imported=False):
    """Called only when a draft Region is made or a source mesh split."""
    me=ob.data;ob[RID]=int(rid);ob['hk_editor_kind']=KIND;ob['hk_color_mode']='GROUP'
    tags=read_attr(me,TAG,65535);ins=read_attr(me,INTER,0);seconds=read_attr(me,SECOND,0) if me.attributes.get(SECOND) is not None else ins
    codes=[encode(t,a,b) if imported or t!=65535 or a or b else 0 for t,a,b in zip(tags,ins,seconds)]
    attr(me,GROUP,codes);attr(me,REGION,[rid]*len(codes));attr(me,TAG,tags);attr(me,INTER,ins);attr(me,SECOND,seconds)
    for c in sorted(set(codes)-{0}):add_definition(ob,c)
    ca=me.color_attributes.get(COLOR) or me.color_attributes.new(name=COLOR,type='FLOAT_COLOR',domain='CORNER')
    vals=[0.]*(len(me.loops)*4)
    for p,c in zip(me.polygons,codes):
        rgba=color(c)
        for j in p.loop_indices:vals[4*j:4*j+4]=rgba
    ca.data.foreach_set('color',vals);activate_color(me);me.update()

def materialize_mixed_interiors(ob):
    """New semantic import only: make native mixed quads ordinary editable
    triangles before the user can change topology. Do not use a beauty
    diagonal: the two bits belong to the original 0--2 split. All other faces
    and the mesh's custom data remain in place. Verify the face inventory.
    """
    from collections import Counter
    me=ob.data;codes=read_attr(me,GROUP,0)
    mixed=[p.index for p,c in zip(me.polygons,codes) if decode(c)[1]!=decode(c)[2]]
    if not mixed:return 0
    def cycle(v):
        v=tuple(v);return min(v[i:]+v[:i] for i in range(len(v)))
    before=Counter();plans={}
    for p,c in zip(me.polygons,codes):
        v=tuple(p.vertices);tag,a,b=decode(c)
        if a!=b and len(v)==4:
            rows=split_mixed_quad(v,c);plans[p.index]=(v,rows)
        else:
            rows=((v,uniform_face_code(c)),)
            if a!=b:plans[p.index]=(v,rows)
        for face,code in rows:before[(cycle(face),code)]+=1
    bm=bmesh.new()
    try:
        bm.from_mesh(me);bm.faces.ensure_lookup_table();bm.verts.index_update()
        faces={i:bm.faces[i] for i in plans};layer=bm.faces.layers.int.get(GROUP)
        if layer is None:raise ValueError('Missing Region face group: '+ob.name)
        for i,(v,rows) in plans.items():
            f=faces[i]
            if len(rows)==1:
                f[layer]=rows[0][1];continue
            verts={w.index:w for w in f.verts}
            if set(verts)!=set(v):raise ValueError('Region face mapping changed: '+ob.name)
            other,_=bmesh.utils.face_split(f,verts[v[0]],verts[v[2]],use_exist=True)
            expected={cycle(t):code for t,code in rows}
            for child in (f,other):
                key=cycle(tuple(w.index for w in child.verts))
                if key not in expected:raise ValueError('Mixed interior diagonal changed: '+ob.name)
                child[layer]=expected[key]
        after=Counter((cycle(tuple(w.index for w in f.verts)),int(f[layer])) for f in bm.faces)
        if after!=before:raise ValueError('Region split changed geometry or face flags: '+ob.name)
        bm.to_mesh(me);me.update()
    finally:bm.free()
    # Only decoded group codes are authoritative. Refresh all derived values.
    sync_object(ob,register_groups=False)
    return len(mixed)


def finish_mixed_import(ob):
    # Update UI group definitions only after the second native compile passes.
    for code in sorted(set(read_attr(ob.data,GROUP,0))-{0}):add_definition(ob,code)
    for i in reversed(range(len(ob.hk_v93_groups))):
        _,a,b=decode(ob.hk_v93_groups[i].code)
        if a!=b:ob.hk_v93_groups.remove(i)
    ob.hk_v93_group_index=min(ob.hk_v93_group_index,max(0,len(ob.hk_v93_groups)-1))


def group_values(mesh):
    codes=read_attr(mesh,GROUP,0);v=[decode(c) for c in codes]
    return [x[0] for x in v],[x[1] for x in v],[x[2] for x in v]


def layers(bm):
    ints=bm.faces.layers.int
    return [ints.get(k) or ints.new(k) for k in (GROUP,REGION,TAG,INTER,SECOND)]

def set_face(f,ls,cl,rid,code):
    tag,i,j=decode(code);f[ls[0]]=code;f[ls[1]]=rid;f[ls[2]]=tag;f[ls[3]]=i;f[ls[4]]=j
    c=color(code)
    for lp in f.loops:lp[cl]=c

def edit_action(ob,code,action):
    bm=bmesh.from_edit_mesh(ob.data);ls=layers(bm);cl=bm.loops.layers.float_color.get(COLOR) or bm.loops.layers.float_color.new(COLOR)
    if action=='ASSIGN':add_definition(ob,code)
    if action=='DELETE':
        for k in reversed(range(len(ob.hk_v93_groups))):
            if ob.hk_v93_groups[k].code==code:ob.hk_v93_groups.remove(k)
        ob.hk_v93_group_index=min(ob.hk_v93_group_index,max(0,len(ob.hk_v93_groups)-1))
    changed=0
    for f in bm.faces:
        old=int(f[ls[0]])
        if action=='DELETE':new=0 if old==code else old;sel=f.select
        else:new,sel=apply_membership(old,f.select,f.hide,code,action)
        if new!=old:set_face(f,ls,cl,int(ob[RID]),new);changed+=1
        if sel!=f.select:f.select_set(sel);changed+=1
    if action in {'SELECT','DESELECT'}:bm.select_flush_mode()
    if changed:bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)
    return changed

def sync_edit(ob):
    bm=bmesh.from_edit_mesh(ob.data);ls=layers(bm);cl=bm.loops.layers.float_color.get(COLOR) or bm.loops.layers.float_color.new(COLOR);changed=False
    rid=int(ob[RID]);codes=set()
    for f in bm.faces:
        code=int(f[ls[0]]);codes.add(code);tag,i,j=decode(code);c=color(code)
        if (f[ls[1]],f[ls[2]],f[ls[3]],f[ls[4]])!=(rid,tag,i,j) or any(any(abs(a-b)>1e-5 for a,b in zip(lp[cl],c)) for lp in f.loops):
            set_face(f,ls,cl,rid,code);changed=True
    for code in sorted(codes-{0}):add_definition(ob,code)
    if changed:bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)

class HK_PG_v93_group(bpy.types.PropertyGroup):
    code:IntProperty(default=1,min=1,max=262144)

class HK_UL_v93_groups(bpy.types.UIList):
    def draw_item(self,context,layout,data,item,icon,active_data,active_propname,index=0,flt_flag=0):
        layout.label(text=label(item.code),icon='FACESEL')

class HK_OT_v93_group_add(bpy.types.Operator):
    bl_idname='mesh.hk_v93_group_add';bl_label='Add Surface Group';bl_options={'UNDO'}
    tag:IntProperty(name='Surface Tag',min=0,max=65535,default=0)
    interior:BoolProperty(name='Interior',default=False)
    @classmethod
    def poll(cls,context):return bool(session(context))
    def invoke(self,context,event):
        used={decode(g.code)[0] for o in session(context) for g in o.hk_v93_groups}
        self.tag=next((i for i in range(65536) if i not in used),65535);self.interior=False
        return context.window_manager.invoke_props_dialog(self,width=260)
    def execute(self,context):
        code=encode(self.tag,int(self.interior))
        for ob in session(context):ob.hk_v93_group_index=add_definition(ob,code)
        return {'FINISHED'}

class HK_OT_v93_group_action(bpy.types.Operator):
    bl_idname='mesh.hk_v93_group_action';bl_label='Surface Group';bl_options={'UNDO'}
    action:EnumProperty(items=[(a,a.title(),'') for a in ('ASSIGN','REMOVE','SELECT','DESELECT','DELETE')])
    @classmethod
    def poll(cls,context):return bool(session(context))
    def execute(self,context):
        obs=session(context);active=context.object;idx=active.hk_v93_group_index
        if not 0<=idx<len(active.hk_v93_groups):return {'CANCELLED'}
        if not face_mode(context):return {'CANCELLED'}
        code=active.hk_v93_groups[idx].code
        for ob in obs:edit_action(ob,code,self.action)
        return {'FINISHED'}

class HK_OT_v93_exit(bpy.types.Operator):
    bl_idname='mesh.hk_v93_exit';bl_label='Back to Havok Editor'
    @classmethod
    def poll(cls,context):return bool(session(context))
    def execute(self,context):
        for ob in session(context):sync_edit(ob)
        bpy.ops.object.mode_set(mode='OBJECT');return {'FINISHED'}

class HK_OT_v93_deselect_region(bpy.types.Operator):
    bl_idname='object.hk_v93_deselect_region';bl_label='Deselect Region'
    @classmethod
    def poll(cls,context):return context.mode=='OBJECT' and pro_region(context.object)
    def execute(self,context):
        root=ui().root_of(context.object);ui().select_obj(context,root);return {'FINISHED'}

def draw(layout,context):
    ob=context.object
    layout.label(text='Region Editor',icon='MESH_DATA')
    row=layout.row();row.template_list('HK_UL_v93_groups','',ob,'hk_v93_groups',ob,'hk_v93_group_index',rows=5)
    col=row.column(align=True);col.operator('mesh.hk_v93_group_add',text='',icon='ADD');sub=col.column(align=True);sub.enabled=face_mode(context) and bool(ob.hk_v93_groups);sub.operator('mesh.hk_v93_group_action',text='',icon='REMOVE').action='DELETE'
    row=layout.row(align=True);row.enabled=face_mode(context) and bool(ob.hk_v93_groups)
    for a in ('ASSIGN','REMOVE','SELECT','DESELECT'):row.operator('mesh.hk_v93_group_action',text=a.title()).action=a
    layout.operator('mesh.hk_v93_exit',icon='OBJECT_DATAMODE')

# Only inspect mode membership at a transition; no geometry scan in unrelated
# Blender sessions, no global keymap or replacement of Blender operators.
_state=None;_pending=False;_dirty=set();_signatures={};_edited=[]
@persistent
def mode_event(scene,depsgraph):
    global _state,_pending,_edited
    c=bpy.context;ob=c.object
    state=(ob.as_pointer() if ob else 0,c.mode)
    if state!=_state:
        _state=state
        if c.mode=='EDIT_MESH':
            obs=list(c.objects_in_mode)
            if any(pro_region(o) for o in obs):
                if not all(pro_region(o) for o in obs):
                    if not _pending:_pending=True;bpy.app.timers.register(reject_mixed,first_interval=0.)
                else:
                    _edited=[o.name for o in obs]
                    # The active object's list is the union of group definitions
                    # in the edited Regions; assignment works across all meshes.
                    if not bpy.app.timers.is_registered(enter_session):bpy.app.timers.register(enter_session,first_interval=0.)
        else:
            _signatures.clear();_dirty.clear()
            if _edited and not bpy.app.timers.is_registered(finish_session):bpy.app.timers.register(finish_session,first_interval=0.)

def enter_session():
    c=bpy.context;obs=session(c)
    if not obs:return None
    active=c.object
    for code in sorted({g.code for o in obs for g in o.hk_v93_groups}):add_definition(active,code)
    for o in obs:sync_edit(o)
    if not bpy.app.timers.is_registered(tick):bpy.app.timers.register(tick,first_interval=.35)
    for area in c.screen.areas if c.screen else []:
        if area.type=='VIEW_3D' and area.spaces.active.shading.type=='SOLID':area.spaces.active.shading.color_type='VERTEX'
    return None

def sync_object(ob,*,register_groups=True):
    me=ob.data;codes=read_attr(me,GROUP,0);tags=[decode(c) for c in codes]
    attr(me,REGION,[int(ob[RID])]*len(codes));attr(me,TAG,[v[0] for v in tags]);attr(me,INTER,[v[1] for v in tags]);attr(me,SECOND,[v[2] for v in tags])
    ca=me.color_attributes.get(COLOR) or me.color_attributes.new(name=COLOR,type='FLOAT_COLOR',domain='CORNER')
    vals=[0.]*(len(me.loops)*4)
    for p,c in zip(me.polygons,codes):
        rgba=color(c)
        for j in p.loop_indices:vals[4*j:4*j+4]=rgba
    ca.data.foreach_set('color',vals);activate_color(me);me.update()
    if register_groups:
        for code in sorted(set(codes)-{0}):add_definition(ob,code)

def finish_session():
    global _edited
    if bpy.context.mode!='OBJECT':return None
    names=_edited;_edited=[]
    for name in names:
        ob=bpy.data.objects.get(name)
        if not pro_region(ob) or ob.mode!='OBJECT':continue
        sync_object(ob)
    return None

def reject_mixed():
    global _pending
    _pending=False;c=bpy.context;obs=list(c.objects_in_mode) if c.mode=='EDIT_MESH' else []
    if obs and any(pro_region(o) for o in obs) and not all(pro_region(o) for o in obs):
        try:
            bpy.ops.object.mode_set(mode='OBJECT')
            def msg(self,context):self.layout.label(text='Regions must be edited separately from Parts / other meshes.')
            c.window_manager.popup_menu(msg,title='Havok Region Editor',icon='ERROR')
        except RuntimeError as e:print('[Havok Region]',e)
    return None

def tick():
    c=bpy.context
    if c.mode!='EDIT_MESH' or not pro_region(c.object):return None
    # No per-face scans during transforms or every redraw. Only when the
    # edited BMesh topology counts change, or on explicit group operations.
    for ob in session(c):
        bm=bmesh.from_edit_mesh(ob.data);key=ob.as_pointer();sig=(len(bm.verts),len(bm.edges),len(bm.faces))
        if _signatures.get(key)!=sig:
            _signatures[key]=sig;sync_edit(ob)
    _dirty.clear();return .35

class HK_OT_v93_migrate(bpy.types.Operator):
    bl_idname='object.hk_v93_migrate_regions';bl_label='Convert Legacy Regions';bl_options={'UNDO'}
    target:bpy.props.StringProperty()
    def execute(self,context):
        from .havok_region_migration import migrate
        root=bpy.data.objects.get(self.target)
        if root is None:return {'CANCELLED'}
        try:n=migrate(root,context)
        except Exception as exc:self.report({'WARNING'},str(exc));return {'CANCELLED'}
        ui().select_obj(context,root);self.report({'INFO'},'Converted %d Regions'%n);return {'FINISHED'}

CLASSES=(HK_OT_v93_migrate,HK_PG_v93_group,HK_UL_v93_groups,HK_OT_v93_group_add,HK_OT_v93_group_action,HK_OT_v93_exit,HK_OT_v93_deselect_region)
def register():
    for c in CLASSES:bpy.utils.register_class(c)
    bpy.types.Object.hk_v93_groups=CollectionProperty(type=HK_PG_v93_group)
    bpy.types.Object.hk_v93_group_index=IntProperty(default=0,min=0)
    if mode_event not in bpy.app.handlers.depsgraph_update_post:bpy.app.handlers.depsgraph_update_post.append(mode_event)

def unregister():
    global _state,_pending
    if mode_event in bpy.app.handlers.depsgraph_update_post:bpy.app.handlers.depsgraph_update_post.remove(mode_event)
    for fn in (tick,enter_session,reject_mixed,finish_session):
        if bpy.app.timers.is_registered(fn):bpy.app.timers.unregister(fn)
    _state=None;_pending=False;_dirty.clear();_signatures.clear()
    for key in ('hk_v93_groups','hk_v93_group_index'):
        if hasattr(bpy.types.Object,key):delattr(bpy.types.Object,key)
    for c in reversed(CLASSES):
        if getattr(c,'is_registered',False):bpy.utils.unregister_class(c)
