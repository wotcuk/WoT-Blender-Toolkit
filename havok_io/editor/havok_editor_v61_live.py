"""Direct editing of the migrated native graph; never convert geometry silently."""
import json, math
import bpy
from bpy.props import EnumProperty,StringProperty,FloatProperty,FloatVectorProperty
from . import havok_editor_v61_state as state

def ui():
    from . import havok_editor_ui
    return havok_editor_ui

def is_live(root):return state.is_live(root)

def is_live_body(ob):return ob is not None and ob.get('hk_editor_kind')=='BODY' and state.NODE in ob and is_live(ui().root_of(ob)) and not ob.get('hk_author_draft')

def _read_spec(ob):return json.loads(ob.get(state.NODE,'{}'))

def spec(ob):return ui()._draw_value(_read_spec,ob)

def rigid_root(root):return is_live(root) and not root.get('hk_v37_rigid_resources_destruction') and 'hk_v40_destruction_plan' not in root

def has_surface(ob):return ui()._draw_value(_has_surface,ob)

def _has_surface(ob):
    return bool(json.loads(ob.get('hk_editor_surface_refs','[]'))) or any(c.get('wot_havok_surface_editor') or spec(c).get('surface') for c in ui()._ui_all_children(ob))

def can_switch(ob):
    return is_live_body(ob) and rigid_root(ui().root_of(ob)) and not has_surface(ob) and bool(ui()._ui_children(ob)) and not any(c.get('hk_editor_kind')=='PIECE' or spec(c).get('empty_mesh') is not None for c in ui()._ui_all_children(ob)) and spec(ob).get('empty_mesh') is None

def can_add(root,body,kind,group):
    return kind=='PARTS' and not group and rigid_root(root) and is_live_body(body) and spec(body).get('empty_mesh') is None and not has_surface(body) and not any(c.get('hk_editor_kind')=='PIECE' for c in ui()._ui_all_children(body))

def can_remove(root,ob,region):
    if region!=-1 or not rigid_root(root) or ob.get('hk_editor_kind') not in ('CONVEX','INSTANCE','COMPOUND_GROUP'):return False
    body=ui().body_of(ob)
    if not is_live_body(body) or has_surface(body) or ob.parent!=body or len(ui()._ui_children(body))<2:return False
    # Removing a compressed section requires source inventory/region migration.
    if any(n.get('hk_v39_section_shape') is not None or spec(n).get('surface') or spec(n).get('empty_mesh') is not None or n.get('wot_havok_surface_editor') for n in [ob]+list(ui()._ui_all_children(ob))):return False
    return state.NODE in ob

def move_targets(root,ob):
    if not can_remove(root,ob,-1):return []
    current=ui().body_of(ob)
    return [b for b in ui().hk_safe_descendants(root) if b!=current and can_add(root,b,'PARTS',False)]

def _targets(self,context):
    ob=bpy.data.objects.get(self.part);root=ui().root_of(ob)
    return [(b.name,b.name,'Preserve world transform') for b in move_targets(root,ob)] if root and ob and move_targets(root,ob) else [('NONE','No compatible Body','')]

class HK_OT_v61_move(bpy.types.Operator):
    bl_idname='object.hk_v61_move';bl_label='Move Part to Body';bl_options={'UNDO'}
    part:StringProperty(options={'HIDDEN'})
    target:EnumProperty(name='Target Body',items=_targets)
    def invoke(self,context,event):
        context.window_manager.invoke_search_popup(self);return {'RUNNING_MODAL'}
    def execute(self,context):
        ob=bpy.data.objects.get(self.part);root=ui().root_of(ob)
        dest=bpy.data.objects.get(self.target)
        if ob is None or root is None or dest not in move_targets(root,ob):return {'CANCELLED'}
        pose=ob.matrix_world.copy();old=ob.parent;ob.parent=dest;ob.matrix_world=pose
        for b in (old,dest):
            t=spec(b)
            if len(b.children)>1:t.setdefault('compound',{}).setdefault('mass_policy','sum_nonoverlapping')
            b[state.NODE]=json.dumps(t)
        context.view_layer.update();ui().redraw();return {'FINISHED'}

def can_transform(ob):
    root=ui().root_of(ob)
    if not is_live(root):return False
    kind=ob.get('hk_editor_kind')
    if kind=='BODY':return is_live_body(ob) and not has_surface(ob)
    if kind in ('INSTANCE','COMPOUND_GROUP'):return state.NODE in ob and not spec(ob).get('surface') and not any(spec(c).get('surface') for c in ui()._ui_all_children(ob))
    if kind=='CONVEX':return state.NODE in ob or ui().body_of(ob) is not None
    if kind=='PIECE':return bool(ob.get('hk_v61_piece_transform'))
    return False

def unlock(root):
    nodes=list(ui().hk_safe_descendants(root))
    pieces=[o for o in nodes if o.get('hk_editor_kind')=='PIECE']
    if pieces:
        # Verify all affected descendant shapes carry only geometry-derived mass.
        # Shape names / UUID / binding transforms need separate migration.
        try:
            from .native_v28.blender_data import load_native
            from .native_v28.blender_destruction_live import val,rows,typ
            model=load_native(root)
            def safe(sid):
                if not sid:return True
                r=val(model,sid)
                props=rows(model,r.get('$.properties.properties',0))
                return all(typ(model,p['$.object'])=='hknpShapeMassProperties' for p in props)
            for ob in pieces:
                descendants=[ob]+[n for n in ob.children_recursive if n.get('hk_editor_kind')=='PIECE']
                ob['hk_v61_piece_transform']=all(safe(ui().record(n).get('shape')) for n in descendants)
        except Exception as exc:
            print('[Havok V61] Piece transforms remain protected:',exc)
            for ob in pieces:ob['hk_v61_piece_transform']=False
    for ob in nodes:
        if can_transform(ob):
            ob.lock_location=(False,)*3;ob.lock_rotation=(False,)*3
            ob.lock_scale=(ob.get('hk_editor_kind')!='CONVEX',)*3
            if ob.get('hk_editor_kind')=='BODY':ob['hk_editor_can_move']=True

class HK_OT_v61_unlock(bpy.types.Operator):
    bl_idname='object.hk_v61_unlock';bl_label='Enable supported viewport transforms';bl_options={'UNDO'}
    @classmethod
    def poll(cls,context):return context.mode=='OBJECT' and is_live(ui().root_of(context.object))
    def execute(self,context):unlock(ui().root_of(context.object));ui().redraw();return {'FINISHED'}

class HK_OT_v61_motion(bpy.types.Operator):
    bl_idname='object.hk_v61_motion';bl_label='Change imported rigid Body type';bl_options={'UNDO'}
    mode:EnumProperty(items=[('STATIC','Static',''),('KEYFRAMED','Keyframed',''),('DYNAMIC','Dynamic','')])
    @classmethod
    def poll(cls,context):return context.mode=='OBJECT' and can_switch(context.object)
    def execute(self,context):
        try:state.set_motion(context.object,self.mode)
        except Exception as e:self.report({'ERROR'},str(e));return {'CANCELLED'}
        ui().redraw();return {'FINISHED'}

def connections(root,body):
    if not root or not body:return []
    r=ui().record(body);rows=[]
    for mod in json.loads(root.get('hk_v40_destruction_plan','[]')):
        for owner in mod['owners']:
            if owner['body_source']!=[r.get('item'),r.get('element')]:continue
            labels={p['id']:str(p['source'][1]) for p in owner['parts']}
            for i,c in enumerate(owner['connections']):
                c=dict(c,source_index=i)
                key=state.joint_key(owner['id'],c);current,mode=state.connection_override(root,owner['id'],c)
                rows.append((key,owner['id'],c,current,mode,'Part '+labels[c['pieces'][0]]+' / Part '+labels[c['pieces'][1]]))
    return rows

def draw_connections(layout,root,body):
    box=layout.box();box.label(text='Imported Connections',icon='LINKED')
    try:rows=connections(root,body)
    except Exception as e:box.label(text=str(e)[:70],icon='ERROR');return
    box.label(text='%d links'%len(rows))
    for key,_,_,_,mode,label in rows:
        op=box.operator('object.hk_v61_joint',text=label+' | '+mode.title(),icon='LINKED');op.key=key

class HK_OT_v61_joint(bpy.types.Operator):
    bl_idname='object.hk_v61_joint';bl_label='Connection properties';bl_options={'UNDO'}
    key:StringProperty(options={'HIDDEN'})
    mode:EnumProperty(items=[('explicit','Explicit','Use local anchors and coefficients'),('auto','Automatic','Calculate from current geometry'),('delete','Disabled','Do not export this connection')])
    pivot_a:FloatVectorProperty(name='Local pivot A (Havok XYZ)',size=3,precision=5)
    pivot_b:FloatVectorProperty(name='Local pivot B (Havok XYZ)',size=3,precision=5)
    angular_a:FloatVectorProperty(name='Angular elasticity A',size=3,min=0,precision=5)
    angular_b:FloatVectorProperty(name='Angular elasticity B',size=3,min=0,precision=5)
    inertia_xx:FloatProperty(name='Section moment XX',min=0,precision=6)
    inertia_yy:FloatProperty(name='Section moment YY',min=0,precision=6)
    half_width:FloatProperty(name='Contact half width (m)',min=0.000001,default=.001,precision=6)
    def invoke(self,context,event):
        root=ui().root_of(context.object);body=ui().body_of(context.object)
        try:
            _,_,original,current,mode,_=next(x for x in connections(root,body) if x[0]==self.key)
            c=current or original;self.mode=mode;self.pivot_a,self.pivot_b=c['local_plane']['pivots'];p=c['explicit_profile'];self.angular_a,self.angular_b=p['angular_elasticities'];self.inertia_xx=p['inertia_xx'];self.inertia_yy=p['inertia_yy'];self.half_width=c['auto_physics']['half_width']
        except Exception as e:self.report({'ERROR'},str(e));return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self,width=430)
    def draw(self,context):
        l=self.layout;l.prop(self,'mode')
        if self.mode=='explicit':
            for k in ('pivot_a','pivot_b','angular_a','angular_b','inertia_xx','inertia_yy'):l.prop(self,k)
            l.label(text='Original local frames and other coefficients retained')
        elif self.mode=='auto':l.prop(self,'half_width');l.label(text='Requires valid geometric contact')
        else:l.label(text='Link omitted on next export')
    def execute(self,context):
        root=ui().root_of(context.object);body=ui().body_of(context.object)
        if self.key not in {x[0] for x in connections(root,body)}:return {'CANCELLED'}
        d=dict(mode=self.mode)
        if self.mode=='explicit':d.update(pivots=[list(self.pivot_a),list(self.pivot_b)],angular_elasticities=[list(self.angular_a),list(self.angular_b)],inertia_xx=self.inertia_xx,inertia_yy=self.inertia_yy)
        if self.mode=='auto':d['half_width']=self.half_width
        edits=json.loads(root.get(state.JOINTS,'{}'));edits[self.key]=d
        try:root[state.JOINTS]=json.dumps(edits,allow_nan=False)
        except ValueError as e:self.report({'ERROR'},str(e));return {'CANCELLED'}
        ui().redraw();return {'FINISHED'}

CLASSES=(HK_OT_v61_unlock,HK_OT_v61_motion,HK_OT_v61_joint,HK_OT_v61_move)
