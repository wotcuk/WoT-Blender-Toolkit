"""Easy bone collision mesh workspace; live geometry, shared native compiler."""
import json,math
from pathlib import Path
import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty,FloatProperty,FloatVectorProperty,EnumProperty,StringProperty,PointerProperty,IntProperty
from bpy_extras.io_utils import ExportHelper
from mathutils import Matrix,Vector
from .havok_material_names import FRIENDLY_NAMES
from .havok_material_templates import TEMPLATES
CONTACT_IDS={x['id'] for x in TEMPLATES if x['type']=='CONTACT'}
from .havok_blender_bridge import havok_xyz, havok_angular

MATERIALS=[('DEFAULT','Default','Standard native contact profile')]+[(k,v['name'],v['sample']) for k,v in sorted(FRIENDLY_NAMES.items(),key=lambda kv:kv[1]['name']) if k in CONTACT_IDS]

DESTRUCTION_IDS={x['id'] for x in TEMPLATES if x['type']=='DESTRUCTION'}
BREAK_MATERIALS=[('DEFAULT','Default','Native destruction material')]+[(k,v['name'],v['sample']) for k,v in sorted(FRIENDLY_NAMES.items(),key=lambda kv:kv[1]['name']) if k in DESTRUCTION_IDS]

def ancestors(ob):
    while ob is not None:
        yield ob;ob=ob.parent

def is_visual(o):
    return bool(o and o.type=='ARMATURE' and not o.get('wot_havok_root') and (o.get('wot_model_root') or o.get('bw_model_source_path') or any(c.get('wot_model_mesh') for c in o.children)))

def visual_owner(ob):
    if not ob or any(o.get('wot_havok_root') or o.get('wot_havok_tank_root') for o in ancestors(ob)):return None
    for o in ancestors(ob):
        if is_visual(o) or o.get('wot_model_root') or o.get('wot_model_mesh') or o.get('bw_model_source_path'):return o
    for mod in getattr(ob,'modifiers',[]):
        if mod.type=='ARMATURE' and is_visual(mod.object):return mod.object
    return None

def armature(o):
    owner=visual_owner(o)
    if owner is None:return None
    for a in ancestors(o):
        if is_visual(a):return a
    # A visual mesh may use an Armature modifier rather than parenting.
    candidates=[m.object for m in getattr(o,'modifiers',[]) if m.type=='ARMATURE' and is_visual(m.object)]
    if not candidates:
        candidates=[a for a in getattr(owner,'children_recursive',[]) if is_visual(a)]
    unique=list(dict.fromkeys(candidates));return unique[0] if len(unique)==1 else None

def selection_visible(context):
    o=context.object
    return bool(o and (context.mode!='OBJECT' or o.select_get()) and visual_owner(o))

def collision_of(ob):
    return next((o for o in ancestors(ob) if o.get('hk_easy_box')),None)

def boxes(arm):return [o for o in arm.children if o.get('hk_easy_box')]
def linked_pro(arm):
    root=getattr(arm,'hk_easy_pro_root',None) if arm else None
    return root if root and root.get('wot_havok_root') and root.get('hk_easy_promoted') else None

def native_easy_root(ob):
    return next((a for a in ancestors(ob) if a.get('wot_havok_root') and a.get('hk_easy_promoted')),None)

def bone_name(context,arm):
    ob=collision_of(context.object)
    if ob:return ob.parent_bone
    bone=getattr(context,'active_pose_bone',None) or arm.data.bones.active
    return bone.name if bone else ''
def select_box(context,ob):
    if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
    for o in context.selected_objects:o.select_set(False)
    ob.hide_set(False);ob.select_set(True);context.view_layer.objects.active=ob
    if ob.get('hk_easy_box'):
        ob.show_in_front=False;sync_collision_color(ob)

def redraw(self,context):
    from .havok_editor_ui import redraw as r
    r()

# Easy is one uniformly coloured collision object, not a per-face region mesh.
# Blender's native Edit Mesh add/subdivide operators can initialise CORNER colour
# data to zero. Repair only the display layer, never geometry or bone binding.
_EASY_COLOR = 'HK Convex Color'
_EASY_COLOR_EPS = 1e-5
_easy_scan_pending = True
_easy_previous_edit = set()
_easy_previous_active = None


def _color_differs(value, rgba):
    return any(abs(float(a)-float(b)) > _EASY_COLOR_EPS for a,b in zip(value,rgba))


def sync_collision_color(ob):
    if ob is None or ob.type!='MESH' or not ob.get('hk_easy_box'):
        return False
    mesh=ob.data;rgba=tuple(ob.color)
    if ob.mode=='EDIT':
        import bmesh
        bm=bmesh.from_edit_mesh(mesh)
        layer=bm.loops.layers.float_color.get(_EASY_COLOR)
        changed=layer is None
        if layer is None:layer=bm.loops.layers.float_color.new(_EASY_COLOR)
        for face in bm.faces:
            for loop in face.loops:
                if _color_differs(loop[layer],rgba):
                    loop[layer]=rgba;changed=True
        if changed:bmesh.update_edit_mesh(mesh,loop_triangles=False,destructive=False)
        return changed
    if ob.mode!='OBJECT':return False
    attrs=mesh.color_attributes;ca=attrs.get(_EASY_COLOR)
    changed=ca is None
    if ca is None:ca=attrs.new(name=_EASY_COLOR,type='FLOAT_COLOR',domain='CORNER')
    if ca.domain!='CORNER' or ca.data_type!='FLOAT_COLOR':
        # Don't delete a user-created incompatible layer or silently recolour it.
        return False
    for item in ca.data:
        if _color_differs(item.color,rgba):
            item.color=rgba;changed=True
    for i,attr in enumerate(attrs):
        if attr.name==ca.name:
            if attrs.active_color_index!=i:attrs.active_color_index=i;changed=True
            break
    if changed:mesh.update()
    return changed


@persistent
def _easy_scene_changed(*args):
    # Defer writes until the main-thread timer; not during load/undo callbacks.
    global _easy_scan_pending,_easy_previous_edit,_easy_previous_active
    _easy_scan_pending=True;_easy_previous_edit=set();_easy_previous_active=None


def _easy_display_tick():
    global _easy_scan_pending,_easy_previous_edit,_easy_previous_active
    try:
        ctx=bpy.context
        if _easy_scan_pending:
            for ob in bpy.data.objects:
                if ob.get('hk_easy_box'):
                    if ob.show_in_front:ob.show_in_front=False
                    if ob.type=='MESH' and ob.mode=='OBJECT':sync_collision_color(ob)
            _easy_scan_pending=False
        active=getattr(ctx,'object',None)
        editing={o.name for o in getattr(ctx,'objects_in_mode_unique_data',())
                 if o.type=='MESH' and o.mode=='EDIT' and o.get('hk_easy_box')}
        if active is not None and active.type=='MESH' and active.mode=='EDIT' and active.get('hk_easy_box'):
            editing.add(active.name)
        names=editing | (_easy_previous_edit-editing)
        active_name=active.name if active is not None and active.get('hk_easy_box') else None
        if active_name and active_name!=_easy_previous_active:names.add(active_name)
        for name in names:
            ob=bpy.data.objects.get(name)
            if ob is not None and ob.get('hk_easy_box'):
                if ob.show_in_front:ob.show_in_front=False
                sync_collision_color(ob)
        _easy_previous_edit=editing;_easy_previous_active=active_name
    except (ReferenceError,RuntimeError):
        # Blender can invalidate the active BMesh during a mode switch/undo.
        # Retry on the next tick instead of retaining any BMesh references.
        pass
    return .25


def _register_easy_display():
    _easy_scene_changed()
    for handlers in (bpy.app.handlers.load_post,bpy.app.handlers.undo_post,bpy.app.handlers.redo_post):
        if _easy_scene_changed not in handlers:handlers.append(_easy_scene_changed)
    if not bpy.app.timers.is_registered(_easy_display_tick):
        bpy.app.timers.register(_easy_display_tick,first_interval=.1,persistent=True)


def _unregister_easy_display():
    if bpy.app.timers.is_registered(_easy_display_tick):bpy.app.timers.unregister(_easy_display_tick)
    for handlers in (bpy.app.handlers.load_post,bpy.app.handlers.undo_post,bpy.app.handlers.redo_post):
        if _easy_scene_changed in handlers:handlers.remove(_easy_scene_changed)


# Six quads, eight shared vertices: ordinary Blender topology, including loop cut.
QUADS=((0,3,2,1),(4,5,6,7),(0,1,5,4),(1,2,6,5),(2,3,7,6),(3,0,4,7))
def new_mesh(context,arm,name,old=None):
    from .havok_primitives import CUBE_VERTICES
    from .havok_editor_ui import color
    verts=[tuple(2*x for x in v) for v in CUBE_VERTICES]
    mesh=bpy.data.meshes.new('HK Collision | '+name);mesh.from_pydata(verts,[],QUADS);mesh.update()
    ob=bpy.data.objects.new('Collision | '+name,mesh);context.collection.objects.link(ob)
    ob['hk_easy_box']=True;ob.parent=arm;ob.parent_type='BONE';ob.parent_bone=name
    ob.show_in_front=False;ob.color=color(list(arm.data.bones.keys()).index(name)+1)
    sync_collision_color(ob)
    mat=bpy.data.materials.new('HK Easy | '+name);mat.diffuse_color=ob.color;mesh.materials.append(mat)
    context.view_layer.update()
    if old is not None:
        ob.matrix_world=old.matrix_world.copy()
        for field in old.hk_easy.bl_rna.properties:
            if field.identifier=='rna_type' or field.is_readonly:continue
            try:setattr(ob.hk_easy,field.identifier,getattr(old.hk_easy,field.identifier))
            except (AttributeError,TypeError,ValueError):pass
        bpy.data.objects.remove(old,do_unlink=True)
    else:
        pose=arm.pose.bones[name];length=max(float(arm.data.bones[name].length),.01)
        ob.matrix_world=arm.matrix_world @ pose.matrix @ Matrix.Translation((0,length/2,0)) @ Matrix.Diagonal((length*.2,length*.5,length*.2,1.))
    return ob

from .havok_profile_fields import impulse_ui,impulse_native
def _impulse_get(p):return impulse_ui(p.get('max_contact_impulse',-1.0))
def _impulse_set(p,v):p['max_contact_impulse']=float(v)

class HK_PG_easy_box(bpy.types.PropertyGroup):
    motion_type: EnumProperty(name='Motion',items=[('2','Dynamic','Simulated rigid body'),('0','Static','Fixed collision'),('1','Keyframed','Velocity controlled')],default='2',update=redraw)
    mass: FloatProperty(name='Mass (kg)',default=1,min=.000001)
    linear: FloatVectorProperty(name='Initial velocity (m/s)',size=3,default=(0,0,0),update=redraw)
    angular: FloatVectorProperty(name='Initial spin (rad/s)',size=3,default=(0,0,0),update=redraw)
    material: EnumProperty(name='Havok Material',items=MATERIALS,default='DEFAULT')
    custom_contact: BoolProperty(name='Custom contact',default=False)
    friction: FloatProperty(name='Friction',default=.5,min=0)
    restitution: FloatProperty(name='Restitution',default=.0,min=0,max=1)
    gravity: FloatProperty(name='Gravity factor',default=1)
    linear_damping: FloatProperty(name='Linear damping',default=0,min=0)
    angular_damping: FloatProperty(name='Angular damping',default=0,min=0)
    destruction_material: EnumProperty(name='Destruction Material',items=BREAK_MATERIALS,default='DEFAULT')
    custom_destruction: BoolProperty(name='Custom break properties',default=False)
    density: FloatProperty(name='Density',default=249.259613,min=.000001)
    destruction_radius: FloatProperty(name='Destruction Radius',default=0,min=0)
    elasticity: FloatProperty(name='Elasticity',default=200,min=.000001)
    breaking_strength: FloatProperty(name='Breaking Strength',default=1.11637568,min=0)
    yield_strength: FloatProperty(name='Yield Strength',default=0,min=0)
    radius: FloatProperty(name='Collision Radius',default=0,min=0)
    penetration: FloatProperty(name='Maximum Penetration',default=.007537841796875,min=0)
    time_factor: FloatProperty(name='Time Factor',default=1,min=.000001)
    max_linear: FloatProperty(name='Max Linear Speed',default=200,min=.000001)
    max_angular: FloatProperty(name='Max Angular Speed',default=100,min=.000001)
    custom_impulse: BoolProperty(name='Override contact impulse',default=False)
    max_contact_impulse: FloatProperty(name='Max Contact Impulse (-1 Unlimited)',default=-1.,min=-1.,max=3.4028234663852886e38,soft_max=100000.,get=_impulse_get,set=_impulse_set)
    clipped_impulse_fraction: FloatProperty(name='Clipped Impulse Fraction',default=1.,min=0.,max=1.)
    custom_body_collision: BoolProperty(name='Override Body collision',default=False)
    collision_control: IntProperty(name='Collision Control (native flags)',default=0,min=0,max=65535)
    collision_look_ahead: FloatProperty(name='Collision Look-ahead Distance',default=0.,min=0.)
    advanced_motion: BoolProperty(name='Override motion limits',default=False)


class HK_OT_easy_add(bpy.types.Operator):
    bl_idname='object.hk_easy_add';bl_label='Add Collision Mesh';bl_options={'REGISTER','UNDO'}
    def execute(self,context):
        arm=armature(context.object);name=bone_name(context,arm) if arm else ''
        if linked_pro(arm):self.report({'ERROR'},'This asset is now edited in linked Pro Havok');return {'CANCELLED'}
        if not arm or not name or name not in arm.data.bones:self.report({'ERROR'},'Select a visual armature bone');return {'CANCELLED'}
        existing=next((o for o in boxes(arm) if o.parent_bone==name),None)
        if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
        if existing and existing.type=='MESH':ob=existing
        else:ob=new_mesh(context,arm,name,existing)
        select_box(context,ob);return {'FINISHED'}

class HK_OT_easy_edit(bpy.types.Operator):
    bl_idname='object.hk_easy_edit';bl_label='Edit Collision Mesh';bl_options={'REGISTER','UNDO'}
    def execute(self,context):
        arm=armature(context.object);ob=collision_of(context.object)
        if not arm or not ob or linked_pro(arm):return {'CANCELLED'}
        if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
        if ob.type!='MESH':ob=new_mesh(context,arm,ob.parent_bone,ob)
        select_box(context,ob);bpy.ops.object.mode_set(mode='EDIT');return {'FINISHED'}


class HK_OT_easy_select(bpy.types.Operator):
    bl_idname='object.hk_easy_select';bl_label='Select Collision Mesh'
    object_name: StringProperty()
    def execute(self,context):
        arm=armature(context.object);ob=bpy.data.objects.get(self.object_name)
        if not arm or linked_pro(arm) or ob not in boxes(arm):return {'CANCELLED'}
        select_box(context,ob);return {'FINISHED'}

class HK_OT_easy_delete(bpy.types.Operator):
    bl_idname='object.hk_easy_delete';bl_label='Delete Collision Mesh?';bl_options={'REGISTER','UNDO'}
    def invoke(self,context,event):return context.window_manager.invoke_confirm(self,event)
    def draw(self,context):self.layout.label(text='Are you sure you want to delete this collision mesh?')
    def execute(self,context):
        ob=collision_of(context.object);arm=armature(ob)
        if not arm or linked_pro(arm) or ob not in boxes(arm):return {'CANCELLED'}
        bpy.data.objects.remove(ob,do_unlink=True);select_box(context,arm);return {'FINISHED'}

class HK_OT_easy_armature(bpy.types.Operator):
    bl_idname='object.hk_easy_armature';bl_label='Select Visual Armature'
    def execute(self,context):
        arm=armature(context.object)
        if not arm:return {'CANCELLED'}
        select_box(context,arm);return {'FINISHED'}

def spec(context,arm):
    from .havok_timeline_motion import require_stopped
    require_stopped()
    from .havok_easy_model import resolve_palette
    from .havok_motion_handles import flush
    flush()
    context.view_layer.update();obs=boxes(arm)
    if linked_pro(arm):raise ValueError('Export the linked native Havok from File > Export')
    if not obs:raise ValueError('Add a collision mesh to a visual bone first')
    if context.mode!='OBJECT':raise ValueError('Exit Edit Mode before export or opening Pro')
    visual_meshes=[o for o in arm.children if o.type=='MESH' and not o.get('hk_easy_box') and not o.get('wot_havok_editor_node')]
    palette=resolve_palette([[g.name for g in o.vertex_groups] for o in visual_meshes],arm.data.bones.keys(),[o.parent_bone for o in obs])
    items=[]
    for ob in obs:
        bn=ob.parent_bone
        if bn not in arm.data.bones or ob.parent_type!='BONE':raise ValueError('Broken bone attachment: '+ob.name)
        pose=arm.pose.bones[bn].matrix;rest=arm.data.bones[bn].matrix_local
        local=rest @ pose.inverted() @ arm.matrix_world.inverted() @ ob.matrix_world
        if ob.type=='MESH':
            evaluated=ob.evaluated_get(context.evaluated_depsgraph_get());mesh=evaluated.to_mesh()
            try:
                vertices=[havok_xyz(local@v.co) for v in mesh.vertices]
                mesh.calc_loop_triangles()
                flip=local.to_3x3().determinant()>0
                faces=[list(t.vertices) for t in mesh.loop_triangles]
                if flip:faces=[f[::-1] for f in faces]
            finally:evaluated.to_mesh_clear()
        else:
            # Old V65 Empty can export unchanged or be converted with Edit Mesh.
            from .havok_primitives import CUBE_VERTICES,CUBE_FACES
            vertices=[havok_xyz(local@Vector(tuple(2*x for x in v))) for v in CUBE_VERTICES]
            faces=[list(f[::-1] if local.to_3x3().determinant()>0 else f) for f in CUBE_FACES]
        if len(vertices)<3 or not faces:raise ValueError('Collision needs mesh faces: '+ob.name)
        p=ob.hk_easy;mt=int(p.motion_type)
        motion=dict(gravityFactor=p.gravity,linearDamping=p.linear_damping,angularDamping=p.angular_damping)
        if p.advanced_motion:motion.update(timeFactor=p.time_factor,maxLinearSpeed=p.max_linear,maxAngularSpeed=p.max_angular)
        destruction=dict(density=p.density,destructionRadius=p.destruction_radius,elasticity=p.elasticity,breakingStrength=p.breaking_strength,yieldStrength=p.yield_strength) if p.custom_destruction else {}
        contact=dict(dynamicFriction=p.friction,staticFriction=p.friction,restitution=p.restitution) if p.custom_contact else {}
        if p.custom_impulse:contact.update(maxContactImpulse=impulse_native(p.max_contact_impulse),fractionOfClippedImpulseToApply=p.clipped_impulse_fraction)
        body_collision=dict(collisionCntrl=p.collision_control,collisionLookAheadDistance=p.collision_look_ahead) if p.custom_body_collision else {}
        items.append(dict(body_collision=body_collision,bone=bn,vertices=vertices,faces=faces,radius=p.radius,max_penetration=p.penetration,motion_type=mt,mass=p.mass,linear=havok_xyz(p.linear),angular=havok_angular(p.angular),material=p.material,contact=contact,motion=motion,destruction_material=p.destruction_material,destruction=destruction))
    return items,palette

def build(context,arm):
    from .havok_dependencies import require
    require()
    from .havok_easy_model import compile_easy
    items,palette=spec(context,arm);raw,report,_=compile_easy(arm.hk_easy_module,items,palette)
    from .havok_unified_export import _report_primitives
    return raw,_report_primitives(report),len(items)

class HK_OT_easy_pro(bpy.types.Operator):
    bl_idname='object.hk_easy_pro';bl_label='Open Full Pro Editor';bl_options={'REGISTER','UNDO'}
    def invoke(self,context,event):
        if linked_pro(armature(context.object)):return self.execute(context)
        return context.window_manager.invoke_confirm(self,event)
    def draw(self,context):
        self.layout.label(text='Open current Easy Havok in full Pro editor?')
        self.layout.label(text='The linked native resource becomes authoritative.')
        self.layout.label(text='Easy meshes are retained as hidden backups.')
    def execute(self,context):
        try:
            arm=armature(context.object)
            if not arm:raise ValueError('Select a visual armature or collision mesh')
            linked=linked_pro(arm)
            if linked:select_box(context,linked);return {'FINISHED'}
            raw,_,_=build(context,arm)
            from . import import_bytes
            root=import_bytes(context,raw,arm.hk_easy_module+'.havok',mode='PRO')
            from .havok_editor_v61_live import is_live
            if not is_live(root):
                # Do not switch authority to a legacy, locked adapter.
                why=str(root.get('hk_v34_migration_status','Native migration unavailable'))
                for child in list(root.children_recursive)[::-1]:bpy.data.objects.remove(child,do_unlink=True)
                bpy.data.objects.remove(root,do_unlink=True);select_box(context,arm)
                raise ValueError('Full Pro migration blocked: '+why)
            root.parent=arm;root.matrix_world=arm.matrix_world.copy();root['hk_easy_promoted']=True
            arm.hk_easy_pro_root=root;root.hk_easy_visual_owner=arm
            for ob in boxes(arm):ob.hide_set(True)
            self.report({'INFO'},'Linked Easy and Pro native editing. Use File > Export.');return {'FINISHED'}
        except Exception as e:self.report({'ERROR'},str(e)[:230]);return {'CANCELLED'}

class HK_OT_easy_export(bpy.types.Operator,ExportHelper):
    bl_idname='export_scene.hk_easy';bl_label='Export Easy Havok';filename_ext='.havok'
    filter_glob: StringProperty(default='*.havok',options={'HIDDEN'})
    def execute(self,context):
        try:
            arm=armature(context.object)
            if not arm:raise ValueError('Select a visual armature or its Easy collision box')
            raw,report,count=build(context,arm)
            from .native_v28.blender_data import write_atomic
            path=Path(self.filepath);write_atomic(path,raw)
            self.report({'INFO'},'Exported %d bone collision meshes'%count);return {'FINISHED'}
        except Exception as e:self.report({'ERROR'},str(e)[:230]);return {'CANCELLED'}

class HK_PT_easy(bpy.types.Panel):
    bl_idname='VIEW3D_PT_havok_easy';bl_label='Havok Easy';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Havok'
    @classmethod
    def poll(cls,context):return selection_visible(context)
    def draw(self,context):
        l=self.layout;arm=armature(context.object);ob=collision_of(context.object)
        if not arm:
            l.label(text='Visual model needs one armature for bone collision.',icon='INFO');return
        linked=linked_pro(arm)
        if linked:
            l.label(text='Linked Havok: '+linked.name,icon='LINKED');l.label(text='Edit in linked Easy / Pro panels.')
            l.operator('object.hk_easy_pro',text='Select Linked Havok',icon='MOD_PHYSICS')
            return
        name=bone_name(context,arm)
        l.label(text=arm.name,icon='ARMATURE_DATA');l.label(text='Bone: '+(name or 'Select a bone in Pose Mode'),icon='BONE_DATA')
        row=l.row();row.enabled=bool(name) and context.mode in {'OBJECT','POSE'};row.operator('object.hk_easy_add',icon='ADD')
        if context.object!=arm:l.operator('object.hk_easy_armature',icon='ARMATURE_DATA')
        for b in sorted(boxes(arm),key=lambda x:x.parent_bone):
            row=l.row();op=row.operator('object.hk_easy_select',text=b.parent_bone,icon='MESH_CUBE',depress=b==ob);op.object_name=b.name
        if ob:
            p=ob.hk_easy;box=l.box();box.label(text='Convex Collision Mesh',icon='MESH_CUBE')
            if ob.type!='MESH':box.label(text='V65 box: Edit Mesh converts to mesh',icon='INFO')
            if context.mode=='EDIT_MESH':box.label(text='Shift+A, Ctrl+R, E, G/R/S, X')
            else:box.operator('object.hk_easy_edit',icon='EDITMODE_HLT')
            box.label(text='Export recognizes native primitives automatically.')
            row=box.row();row.enabled=context.mode=='OBJECT';row.operator('object.hk_easy_delete',icon='TRASH')
            from . import havok_motion_handles as handles
            box=l.box();box.label(text='Initial Motion')
            sc=context.scene;box.prop(sc,'hk_show_velocity',text='Show Velocity / Spin (global)')
            if sc.hk_show_velocity:box.prop(sc,'hk_velocity_scale',text='Display Scale')
            if p.motion_type!='0':
                box.prop(p,'mass');box.prop(p,'penetration',text='Max Penetration (m)')
                for key in ('linear','angular'):box.prop(p,key)
                box.operator('object.hk_v68_reverse_spin',text='Reverse Spin',icon='ARROW_LEFTRIGHT')
                handles.draw_controls(box,context)
            else:
                box.label(text='Static body; edit motion type in Pro.',icon='INFO');box.prop(p,'penetration',text='Max Penetration (m)')
            box=l.box();box.label(text='Havok Material');box.prop(p,'material');box.prop(p,'custom_contact')
            if p.custom_contact:box.prop(p,'friction');box.prop(p,'restitution')
            box.prop(p,'custom_impulse')
            if p.custom_impulse:
                box.prop(p,'max_contact_impulse');box.prop(p,'clipped_impulse_fraction')
            box=l.box();box.label(text='Collision / Motion Limits')
            box.prop(p,'custom_body_collision')
            if p.custom_body_collision:
                box.prop(p,'collision_control');box.prop(p,'collision_look_ahead')
            box.prop(p,'advanced_motion')
            if p.advanced_motion:
                for field in ('time_factor','max_linear','max_angular'):box.prop(p,field)
            box.label(text='Penetration applies to native convex primitives.',icon='INFO')
            box=l.box();box.label(text='Destruction Material / Break properties');box.prop(p,'custom_destruction')
            fields=box.column();fields.enabled=p.custom_destruction
            for key in ('density','destruction_radius','elasticity','breaking_strength','yield_strength'):fields.prop(p,key)
            box.label(text='Native break properties, not a deletion timer.',icon='INFO')
        from . import havok_timeline_motion as timeline
        timeline.draw(l,context.scene)
        if boxes(arm):l.prop(arm,'hk_easy_module',text='Module Name')

class HK_PT_easy_pro(bpy.types.Panel):
    bl_idname='VIEW3D_PT_havok_easy_pro';bl_label='Havok Pro';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Havok';bl_options={'DEFAULT_CLOSED'};bl_order=20
    @classmethod
    def poll(cls,context):return selection_visible(context) and armature(context.object) is not None and not linked_pro(armature(context.object)) and bool(boxes(armature(context.object)))
    def draw(self,context):
        l=self.layout;ob=collision_of(context.object)
        if ob:
            p=ob.hk_easy;l.label(text='Advanced settings (same live mesh)');l.prop(p,'radius')
            for field in ('motion_type','gravity','linear_damping','angular_damping','advanced_motion'):l.prop(p,field)
            if p.advanced_motion:
                for field in ('time_factor','max_linear','max_angular'):l.prop(p,field)
        row=l.row();row.enabled=context.mode=='OBJECT';row.operator('object.hk_easy_pro',icon='MOD_PHYSICS')
        l.label(text='Full Pro links a native resource; Easy remains available.',icon='INFO')

class HK_PT_easy_native(bpy.types.Panel):
    bl_idname='VIEW3D_PT_havok_easy_native';bl_label='Havok Easy';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Havok';bl_order=0
    @classmethod
    def poll(cls,context):
        from .havok_editor_ui import editor_poll
        return bool(native_easy_root(context.object) and editor_poll(context))
    def draw(self,context):
        from . import havok_editor_ui as u
        root=native_easy_root(context.object);ob=context.object;l=self.layout;sc=context.scene
        l.label(text='Easy / Pro: same native Havok',icon='LINKED')
        if not u.v61.is_live(root):l.label(text='Native editing unavailable',icon='ERROR');return
        body=u.body_of(ob);nodes=list(u.hk_safe_descendants(root))
        bodies=[b for b in nodes if b.get('hk_editor_kind')=='BODY']
        fracture=[b for b in bodies if any(c.get('hk_editor_kind')=='PIECE' for c in b.children_recursive)]
        for b in fracture or bodies:u.related_button(l,b,u.record(b).get('name') or b.name,'OBJECT_DATA')
        if body:
            box=l.box();box.label(text=u.record(body).get('name') or body.name)
            mt=u.motion_type(body);box.label(text={0:'Static',1:'Keyframed',2:'Dynamic'}.get(mt,'Unknown'))
            if mt!=0:
                u.draw_fields(box,body,u.record(body),('mass',))
                box.prop(body,'hk_linear_velocity',text='Initial Velocity (m/s)');box.prop(body,'hk_angular_velocity',text='Initial Spin (rad/s)')
                box.operator('object.hk_v68_reverse_spin',text='Reverse Spin',icon='ARROW_LEFTRIGHT')
            box.prop(sc,'hk_show_velocity',text='Show Velocity / Spin (global)')
            if sc.hk_show_velocity:box.prop(sc,'hk_velocity_scale',text='Display Scale')
            from . import havok_motion_handles as handles
            if mt!=0:handles.draw_controls(box,context)
            u.draw_fields(box,body,u.record(body),('collisionLookAheadDistance','collisionCntrl'))
            if mt!=0:u.profiles.panel(l,root,body,'MOTION','Motion Profile')
            u.profiles.panel(l,root,body,'CONTACT','Contact Material')
            for c in body.children_recursive:
                if c.get('hk_editor_kind')=='CONVEX' and c.type=='MESH':
                    row=l.row();row.operator('object.hk_v63_mesh_edit',text='Edit '+c.name,icon='MESH_CUBE').target=c.name
            piece=u.piece_of(ob)
            if piece:u.piece_material_panel(l,root,ob,piece,body,sc)
            else:
                leaves=[c for c in body.children_recursive if c.get('hk_editor_kind')=='PIECE' and not any(n.get('hk_editor_kind')=='PIECE' for n in c.children)]
                for leaf in leaves:u.related_button(l,leaf,'Edit Break Material | '+leaf.name)
        from . import havok_timeline_motion as timeline
        timeline.draw(l,context.scene)

CLASSES=(HK_PG_easy_box,HK_OT_easy_add,HK_OT_easy_select,HK_OT_easy_edit,HK_OT_easy_delete,HK_OT_easy_armature,HK_OT_easy_pro,HK_OT_easy_export,HK_PT_easy,HK_PT_easy_pro,HK_PT_easy_native)
def register():
    for cls in CLASSES:bpy.utils.register_class(cls)
    bpy.types.Object.hk_easy=PointerProperty(type=HK_PG_easy_box)
    bpy.types.Object.hk_easy_module=StringProperty(name='Module',default='n_wood0_1')
    bpy.types.Object.hk_easy_pro_root=PointerProperty(type=bpy.types.Object)
    bpy.types.Object.hk_easy_visual_owner=PointerProperty(type=bpy.types.Object)
    _register_easy_display()
def unregister():
    _unregister_easy_display()
    for k in ('hk_easy','hk_easy_module','hk_easy_pro_root','hk_easy_visual_owner','hk_easy_visual_path'):
        if hasattr(bpy.types.Object,k):delattr(bpy.types.Object,k)
    for cls in reversed(CLASSES):
        if getattr(cls,'is_registered',False):bpy.utils.unregister_class(cls)
