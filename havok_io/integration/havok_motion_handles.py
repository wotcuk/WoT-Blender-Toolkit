"""V68: transient viewport endpoints for initial velocities, shared by Easy/Pro.

Only the existing velocity properties are written. Helpers are unparented Empty
objects, never Havok graph nodes, and are removed before saving a blend file.
"""
import math
import bpy
from bpy.app.handlers import persistent
from bpy.props import EnumProperty, BoolProperty
from mathutils import Vector

MARK = 'hk_v68_motion_handle'
KINDS = ('LINEAR', 'ANGULAR')
COLORS = {'LINEAR': (.15,.9,1,1), 'ANGULAR': (1,.5,.1,1)}
EPS = 1e-7
_session = None
_reset_pending = True


def modules():
    from . import havok_editor_ui as u, havok_easy_ui as e
    return u,e


def is_handle(ob):
    return bool(ob is not None and ob.get(MARK) in KINDS)


def owner_for(ob):
    """Resolve a selectable, editable Body or Easy mesh (not any arbitrary object)."""
    u,e=modules()
    if is_handle(ob):
        if not _session or ob not in _session['handles'].values():return None
        ob=_session['owner']
    if ob is None:return None
    body=u.body_of(ob)
    if body is not None:
        if not (body.get('hk_author_draft') or u.v61.is_live_body(body)):return None
        if u.motion_type(body)==0:return None
        if any(u.velocity(body,k) is None for k in ('linearVelocity','angularVelocity')):return None
        return body
    box=e.collision_of(ob)
    if box is not None and box.hk_easy.motion_type!='0' and not e.linked_pro(e.armature(box)):
        return box
    return None


def value(owner,kind):
    u,_=modules()
    if owner.get('hk_easy_box'):
        return Vector(owner.hk_easy.linear if kind=='LINEAR' else owner.hk_easy.angular)
    return u.velocity(owner,'linearVelocity' if kind=='LINEAR' else 'angularVelocity')


def set_value(owner,kind,v):
    if not all(math.isfinite(x) for x in v):raise ValueError('Motion vector must be finite')
    u,_=modules()
    if owner.get('hk_easy_box'):
        setattr(owner.hk_easy,'linear' if kind=='LINEAR' else 'angular',tuple(v))
    else:u.set_velocity(owner,'linearVelocity' if kind=='LINEAR' else 'angularVelocity',v)


def frame(owner,kind):
    u,e=modules()
    root=e.armature(owner) if owner.get('hk_easy_box') else u.root_of(owner)
    if root is None:raise ValueError('Motion owner has no asset root')
    basis=root.matrix_world.to_3x3()
    return basis.normalized() if kind=='ANGULAR' else basis


def endpoint(origin,basis,v,scale):
    return origin + (basis @ v)*scale


def from_endpoint(origin,basis,p,scale):
    if scale<=0 or abs(basis.determinant())<1e-12:raise ValueError('Motion frame is singular')
    return basis.inverted() @ ((p-origin)/scale)


def close(a,b):
    return (a-b).length<=EPS*max(1.,a.length,b.length)


def selected_owner(context):
    return owner_for(context.object) if is_handle(context.object) else None


def _in_layer(context,ob):
    return ob is not None and context.view_layer.objects.get(ob.name)==ob


def _select(context,ob):
    if not _in_layer(context,ob):return
    for other in list(context.selected_objects):other.select_set(False)
    ob.hide_set(False);ob.select_set(True);context.view_layer.objects.active=ob


def _clear(context=None,restore=False):
    global _session
    old=_session;_session=None
    if restore and old and context and getattr(context,'view_layer',None) is not None and is_handle(getattr(context,'object',None)):
        try:
            dest=old['return'] if _in_layer(context,old['return']) else old['owner']
            _select(context,dest)
        except (ReferenceError,RuntimeError):pass
    # Remove only our explicit, tagged helpers, including stale undo/load copies.
    objects=getattr(bpy.data,'objects',None)
    if objects is None:return False  # registration/rollback: _RestrictData
    for ob in list(objects):
        if is_handle(ob):objects.remove(ob,do_unlink=True)
    return True


def _new(context,owner):
    global _session
    origin=owner.matrix_world.translation.copy()
    s={'owner':owner,'return':context.object,'scene':context.scene,'handles':{},'last':{}}
    _session=s
    try:
        size=max(.035,min(.25,float(owner.dimensions.length)*.045))
        for kind in KINDS:
            ob=bpy.data.objects.new('HK | '+('Velocity Point' if kind=='LINEAR' else 'Spin Point'),None)
            ob[MARK]=kind
            context.scene.collection.objects.link(ob)
            s['handles'][kind]=ob
            ob.empty_display_type='SPHERE';ob.empty_display_size=size
            ob.show_in_front=True;ob.hide_render=True;ob.color=COLORS[kind]
            ob.lock_rotation=(True,True,True);ob.lock_scale=(True,True,True)
            v=value(owner,kind);basis=frame(owner,kind);scale=context.scene.hk_velocity_scale
            p=endpoint(origin,basis,v,scale);ob.location=p
            s['last'][kind]=(v.copy(),p.copy(),origin.copy(),basis.copy(),scale)
    except Exception:
        _clear(context);raise
    return s


def _sync(context):
    """Numeric edits win over proxy edits if both change at once.

    Compare actual helper location against the last *written* position, not
    against an evaluated transform that can be a frame behind. No geometry edit.
    """
    s=_session
    if not s:return
    owner=s['owner'];origin=owner.matrix_world.translation.copy();scale=s['scene'].hk_velocity_scale
    for kind,ob in s['handles'].items():
        oldv,oldp,oldo,oldb,olds=s['last'][kind]
        v=value(owner,kind);b=frame(owner,kind);p=ob.location.copy()
        changed_frame=not close(origin,oldo) or abs(scale-olds)>EPS or any(not close(Vector(a),Vector(z)) for a,z in zip(b,oldb))
        if not close(v,oldv) or changed_frame:
            p=endpoint(origin,b,v,scale)
            if not close(ob.location,p):ob.location=p
        elif not close(p,oldp):
            v=from_endpoint(origin,b,p,scale);set_value(owner,kind,v)
            # Read back RNA precision / native mapping instead of accumulating drift.
            v=value(owner,kind)
        s['last'][kind]=(v.copy(),p.copy(),origin.copy(),b.copy(),scale)


def flush():
    if _session:
        try:
            if owner_for(_session['owner']) is not None:_sync(bpy.context)
        except (ReferenceError,RuntimeError,ValueError,KeyError,AttributeError):pass


def draw_points(context,draw):
    # Draw coloured dots over Blender's selectable wire-sphere Empties.
    if not _session or _session['scene']!=context.scene:return
    if not context.scene.hk_show_velocity or not context.scene.hk_v68_motion_points:return
    if owner_for(context.object)!=_session['owner']:return
    import gpu
    gpu.state.depth_test_set('NONE');gpu.state.point_size_set(9.)
    try:
        for kind,ob in _session['handles'].items():
            draw('POINTS',[ob.location],COLORS[kind])
    finally:gpu.state.point_size_set(1.)


@persistent
def _reset(*args):
    global _reset_pending
    _reset_pending=True


@persistent
def _save(*args):
    global _reset_pending
    flush();_clear(bpy.context,restore=True);_reset_pending=True


def _tick():
    global _reset_pending
    try:
        context=bpy.context
        if _reset_pending:
            if not _clear(context,restore=True):return .12
            _reset_pending=False
        sc=getattr(context,'scene',None)
        if sc is None:return .12
        from . import havok_timeline_motion as timeline
        if timeline.active(sc):
            if _session:_clear(context,restore=True)
            return .12
        ob=context.object
        if _session:
            s=_session
            if s['scene']!=sc or not _in_layer(context,s['owner']) or any(not _in_layer(context,h) for h in s['handles'].values()):
                _clear(context,restore=True)
            elif owner_for(s['owner']) is None:
                _clear(context,restore=True)
            else:
                _sync(context)
        ob=context.object
        if (context.mode!='OBJECT' or not sc.hk_show_velocity or not sc.hk_v68_motion_points or not ob or not ob.select_get()):
            if _session:_clear(context,restore=True)
            return .12
        owner=owner_for(ob)
        if owner is None:
            if _session:_clear(context,restore=True)
            return .12
        if not _session or _session['owner']!=owner:
            if _session:_clear(context)
            _new(context,owner)
        elif not is_handle(ob):_session['return']=ob
    except (ReferenceError,RuntimeError,ValueError,KeyError,AttributeError):
        # Object deletion, scene change and undo can invalidate RNA references.
        # Reconstruct on next tick; do not retain invalid IDs.
        _reset_pending=True
    return .05


class HK_OT_v68_motion_point(bpy.types.Operator):
    bl_idname='object.hk_v68_motion_point';bl_label='Select Motion Point'
    kind:EnumProperty(items=[('LINEAR','Velocity',''),('ANGULAR','Spin',''),('RETURN','Return to Body','')])
    @classmethod
    def poll(cls,context):return context.mode=='OBJECT' and owner_for(context.object) is not None
    def execute(self,context):
        owner=owner_for(context.object)
        try:
            if self.kind=='RETURN':
                flush();_clear(context,restore=True);return {'FINISHED'}
            context.scene.hk_show_velocity=True;context.scene.hk_v68_motion_points=True
            if not _session or _session['owner']!=owner:
                _clear(context);_new(context,owner)
            _select(context,_session['handles'][self.kind]);return {'FINISHED'}
        except (ValueError,RuntimeError,ReferenceError,KeyError) as exc:
            self.report({'ERROR'},str(exc));return {'CANCELLED'}


class HK_OT_v68_reverse_spin(bpy.types.Operator):
    bl_idname='object.hk_v68_reverse_spin';bl_label='Reverse Spin';bl_options={'UNDO'}
    @classmethod
    def poll(cls,context):return owner_for(context.object) is not None
    def execute(self,context):
        flush();owner=owner_for(context.object)
        set_value(owner,'ANGULAR',-value(owner,'ANGULAR'))
        return {'FINISHED'}


def draw_controls(layout,context):
    sc=context.scene
    if not sc.hk_show_velocity:return
    layout.prop(sc,'hk_v68_motion_points',text='Editable Motion Points')
    if sc.hk_v68_motion_points:
        row=layout.row(align=True);row.enabled=context.mode=='OBJECT'
        row.operator('object.hk_v68_motion_point',text='Velocity Point').kind='LINEAR'
        row.operator('object.hk_v68_motion_point',text='Spin Point').kind='ANGULAR'
        layout.label(text='Select a point, then G / G X Y Z.',icon='INFO')
        layout.label(text='If points overlap, use the buttons.')


class HK_PT_v68_motion_point(bpy.types.Panel):
    bl_idname='VIEW3D_PT_hk_v68_motion_point';bl_label='Havok Motion Point';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Havok'
    @classmethod
    def poll(cls,context):return is_handle(context.object) and selected_owner(context) is not None
    def draw(self,context):
        l=self.layout;owner=selected_owner(context);sc=context.scene
        l.label(text=owner.name,icon='OBJECT_DATA')
        l.label(text='Select point and G to change vector.',icon='INFO')
        if owner.get('hk_easy_box'):
            l.prop(owner.hk_easy,'linear');l.prop(owner.hk_easy,'angular')
        else:
            l.prop(owner,'hk_linear_velocity',text='Velocity');l.prop(owner,'hk_angular_velocity',text='Spin')
        l.operator('object.hk_v68_reverse_spin',icon='ARROW_LEFTRIGHT')
        l.prop(sc,'hk_show_velocity',text='Show Velocity / Spin (global)')
        l.prop(sc,'hk_velocity_scale',text='Display Scale')
        draw_controls(l,context)
        l.operator('object.hk_v68_motion_point',text='Return to Body / Mesh',icon='BACK').kind='RETURN'


CLASSES=(HK_OT_v68_motion_point,HK_OT_v68_reverse_spin,HK_PT_v68_motion_point)


def register():
    global _reset_pending
    bpy.types.Scene.hk_v68_motion_points=BoolProperty(name='Editable Motion Points',default=True)
    for cls in CLASSES:bpy.utils.register_class(cls)
    for handlers in (bpy.app.handlers.load_post,bpy.app.handlers.undo_post,bpy.app.handlers.redo_post):
        if _reset not in handlers:handlers.append(_reset)
    if _save not in bpy.app.handlers.save_pre:bpy.app.handlers.save_pre.append(_save)
    _reset_pending=True
    if not bpy.app.timers.is_registered(_tick):bpy.app.timers.register(_tick,first_interval=.1,persistent=True)


def unregister():
    if bpy.app.timers.is_registered(_tick):bpy.app.timers.unregister(_tick)
    for handlers in (bpy.app.handlers.load_post,bpy.app.handlers.undo_post,bpy.app.handlers.redo_post):
        if _reset in handlers:handlers.remove(_reset)
    if _save in bpy.app.handlers.save_pre:bpy.app.handlers.save_pre.remove(_save)
    _clear(bpy.context,restore=True)
    for cls in reversed(CLASSES):
        if getattr(cls,'is_registered',False):bpy.utils.unregister_class(cls)
    if hasattr(bpy.types.Scene,'hk_v68_motion_points'):del bpy.types.Scene.hk_v68_motion_points
