"""V69: non-baked viewport-only initial-motion preview.

Blender's playback handlers own the session. No keymaps, actions, pose channels,
rigid-body world, frame range or Havok properties are written. Temporary world
space Copy Transforms constraints are muted before evaluating each next frame,
then applied over the evaluated animation pose. Remove them on stop/save/render.
"""
import math
import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty
from mathutils import Matrix, Quaternion, Vector

MARK='hk_v69_timeline_helper'
PREFIX='HK V69 Timeline | '
_sessions={}
_purge_pending=True


def displacement(v,g,t):
    return tuple(float(x)*t+.5*float(a)*t*t for x,a in zip(v,g))


def motion_delta(p,v,w,g,t):
    d=Vector(displacement(v,g,t));w=Vector(w);angle=w.length*t
    r=Quaternion(w.normalized(),angle).to_matrix().to_4x4() if abs(angle)>1e-12 else Matrix.Identity(4)
    return Matrix.Translation(p+d) @ r @ Matrix.Translation(-p)


def elapsed(frame,start,fps):
    return max(0.,(frame-start)/max(float(fps),1e-6))


def active(scene=None):
    if scene is None:return bool(_sessions)
    return scene.as_pointer() in _sessions


def _modules():
    from . import havok_editor_ui as u, havok_easy_ui as e, havok_motion_handles as h
    return u,e,h


def _owner(ob,u,e,h):
    if h.is_handle(ob):return h.owner_for(ob)
    return u.body_of(ob) or e.collision_of(ob)


def _visual_arm(root,e):
    # Only explicit binding or an actual visual ancestor. Never guess by names.
    if root is None:return None
    arm=getattr(root,'hk_easy_visual_owner',None)
    if arm and e.is_visual(arm):return arm
    for p in e.ancestors(root.parent):
        if e.is_visual(p):return p
    return None


def _palette(arm,e):
    from .havok_easy_model import exported_palette
    meshes=[o for o in arm.children if o.type=='MESH' and not o.get('hk_easy_box') and not o.get('wot_havok_editor_node')]
    return exported_palette([[g.name for g in o.vertex_groups] for o in meshes])


def _bone_names(body,arm,u,e):
    palette=_palette(arm,e);names=set()
    for node in [body]+list(u.hk_safe_descendants(body)):
        if u.body_of(node)!=body:continue
        name=str(node.get('hk_fresh_bone_name',''))
        if name in arm.pose.bones:names.add(name);continue
        # The editor's getter reads actual drivenBoneIndex, not tree order.
        idx=u._fresh_bone_get(node)
        if 0<=idx<len(palette) and palette[idx] in arm.pose.bones:names.add(palette[idx])
    if not names and u.root_of(body).get('hk_easy_promoted'):
        # Easy emits one moving native owner per visual bone; match exact emitted name.
        label=u.record(body).get('name','')
        if label in arm.pose.bones:names.add(label)
        elif len(palette)==1 and palette[0] in arm.pose.bones:names.add(palette[0])
    return names


def _motion(owner,scene,u,e):
    if owner.get('hk_easy_box'):
        arm=e.armature(owner)
        if arm is None or e.linked_pro(arm) or owner.parent_type!='BONE' or owner.parent_bone not in arm.pose.bones:return None
        p=owner.hk_easy;typ=int(p.motion_type);v=Vector(p.linear);w=Vector(p.angular);factor=float(p.gravity);root=arm
        names={owner.parent_bone}
    else:
        root=u.root_of(owner)
        if not root or root.get('wot_havok_import_mode') not in ('NORMAL','PRO'):return None
        typ=u.motion_type(owner);v=u.velocity(owner,'linearVelocity');w=u.velocity(owner,'angularVelocity')
        v=Vector(v if v is not None else (0,0,0));w=Vector(w if w is not None else (0,0,0))
        if typ==1 and v.length==0:
            v=Vector(u.blender_xyz(u._hk_key_speed_get(owner)))
        from .havok_fresh_profile_bridge import resolved
        factor=float((resolved(root,owner,'MOTION') or {}).get('gravityFactor',1.)) if typ==2 else 0.
        arm=_visual_arm(root,e);names=_bone_names(owner,arm,u,e) if arm else set()
    basis=root.matrix_world.to_3x3()
    v=basis@v;w=basis.normalized()@w
    # Keyframed motion is prescribed, not accelerated by gravity in Havok.
    g=Vector(scene.gravity)*factor if typ==2 and scene.use_gravity else Vector((0,0,0))
    if not all(math.isfinite(x) for x in (*v,*w,*g)):raise ValueError('Non-finite preview motion: '+owner.name)
    return dict(owner=owner,type=typ,v=v,w=w,g=g,arm=arm,bones=names,root=root)


def _all_owners(scene,u,e):
    for ob in scene.objects:
        if ob.get('hk_editor_kind')=='BODY' and u.root_of(ob):yield ob
        elif ob.get('hk_easy_box'):
            arm=e.armature(ob)
            if arm and not e.linked_pro(arm):yield ob


def _selection(context,owners,u,e,h):
    sel=list(context.selected_objects);chosen=set();related=False
    for ob in sel:
        owner=_owner(ob,u,e,h)
        if owner is not None:chosen.add(owner);related=True;continue
        if u.roots_of(ob):related=True;continue
        arm=e.armature(ob)
        if arm and (e.boxes(arm) or e.linked_pro(arm)):related=True
    if context.mode=='POSE':
        arm=context.object
        names={p.name for p in (context.selected_pose_bones or [])}
        if arm and names:
            chosen.update(o for o in owners if o.get('hk_easy_box') and o.parent==arm and o.parent_bone in names)
            if e.linked_pro(arm):
                chosen.update(o for o in owners if u.root_of(o)==e.linked_pro(arm) and _bone_names(o,arm,u,e)&names and u.motion_type(o) in (1,2))
    # An unrelated visual animation should not silently start a Havok session.
    if sel and not related:return set()
    return chosen if len(chosen)==1 else set(owners)


def _frame(scene):return float(scene.frame_current)+float(scene.frame_subframe)


def _eval_matrix(ob,dg):return ob.evaluated_get(dg).matrix_world.copy()


def _bone_world(arm,name,dg):
    ev=arm.evaluated_get(dg)
    return ev.matrix_world @ ev.pose.bones[name].matrix


def _entry(s,ob,bone,motion):
    # Object-level or pose-bone constraint; helper has no parent and no geometry.
    channel=ob.pose.bones[bone] if bone else ob
    helper=bpy.data.objects.new(PREFIX+(bone or ob.name),None)
    helper[MARK]=True;s['helpers'].append(helper)
    s['scene'].collection.objects.link(helper)
    helper.hide_render=True;helper.hide_select=True;helper.hide_set(True)
    c=channel.constraints.new('COPY_TRANSFORMS')
    ent=dict(ob=ob,bone=bone,channel=channel,constraint=c,helper=helper,motion=motion)
    s['entries'].append(ent)
    c.name=PREFIX+'Preview';c.mute=True;c.target=helper;c.target_space='WORLD';c.owner_space='WORLD';c.mix_mode='REPLACE'


def _surface_entries(s,motions,u):
    # A single-owner independent surface can follow the Body. Shared meshes
    # remain untouched; preview does not rewrite vertices or ownership metadata.
    roots={m['root'] for m in motions if not m['owner'].get('hk_easy_box')}
    for root in roots:
        by={m['owner']:m for m in motions if m['root']==root}
        for ob in u.hk_safe_descendants(root):
            if not ob.get('wot_havok_surface_editor') or u.body_of(ob):continue
            try:owners=u.surface_owners(root,ob)
            except (ValueError,KeyError,RuntimeError,TypeError):continue
            if len(owners)==1 and owners[0] in by:_entry(s,ob,None,by[owners[0]])
            elif any(o in by for o in owners):s['shared_surfaces']+=1


def _mute(s):
    for ent in s['entries']:
        ent['constraint'].mute=True


def _apply(s,dg):
    scene=s['scene'];frame=_frame(scene)
    if frame<s['start']:s['start']=float(scene.frame_start) # timeline loop
    fps=float(scene.render.fps)/float(scene.render.fps_base)
    t=elapsed(frame,s['start'],fps)
    # Constraints are muted before the dependency graph evaluates this frame.
    # Snapshot *all* matrices before enabling any constraint (nested bones).
    bases=[];deltas={}
    for ent in s['entries']:
        m=ent['motion'];ob=ent['ob'];bone=ent['bone']
        base=_bone_world(ob,bone,dg) if bone else _eval_matrix(ob,dg)
        if m is not None:
            key=m['owner'].as_pointer()
            if key not in deltas:
                p=_eval_matrix(m['owner'],dg).translation
                deltas[key]=motion_delta(p,m['v'],m['w'],m['g'],t)
            base=deltas[key]@base
        bases.append(base)
    for ent,base in zip(s['entries'],bases):ent['helper'].matrix_world=base
    for ent in s['entries']:ent['constraint'].mute=False


def stop(scene=None):
    """No frame_set: do not rewind or alter someone else's animation."""
    keys=list(_sessions) if scene is None else [scene.as_pointer()]
    for key in keys:
        s=_sessions.pop(key,None)
        if not s:continue
        for ent in reversed(s['entries']):
            try:ent['channel'].constraints.remove(ent['constraint'])
            except (ReferenceError,RuntimeError,TypeError):pass
        for ob in s['helpers']:
            try:bpy.data.objects.remove(ob,do_unlink=True)
            except (ReferenceError,RuntimeError):pass
    if not keys:return
    try:
        layer=getattr(bpy.context,'view_layer',None)
        if layer is not None:layer.update()
    except (AttributeError,ReferenceError,RuntimeError):pass


def _purge_stale():
    # Only our constraints targeting our marked helpers, never user constraints.
    objects=getattr(bpy.data,'objects',None)
    if objects is None:return False  # _RestrictData during addon registration
    for ob in list(objects):
        channels=[ob]+(list(ob.pose.bones) if ob.type=='ARMATURE' and ob.pose else [])
        for channel in channels:
            for c in list(channel.constraints):
                if c.type=='COPY_TRANSFORMS' and c.name.startswith(PREFIX) and c.target and c.target.get(MARK):channel.constraints.remove(c)
    for ob in list(objects):
        if ob.get(MARK):objects.remove(ob,do_unlink=True)
    return True


def _prepare():
    global _purge_pending
    if _purge_pending:
        if active():return False
        if not _purge_stale():return False
        _purge_pending=False
    return True


def require_stopped():
    if active():raise ValueError('Stop Timeline playback before validating or exporting Havok.')


@persistent
def playback_pre(scene,depsgraph=None):
    if not getattr(scene,'hk_timeline_motion',True) or active() or bpy.app.background:return
    context=bpy.context
    if context.scene!=scene or context.mode not in ('OBJECT','POSE'):return
    if any(o.get('hk_preview_20261123')==scene.name for o in scene.objects):
        print('[Havok Timeline] Remove old Bullet preview before playing.');return
    s=None
    try:
        if not _prepare():return
        u,e,h=_modules()
        h.flush()
        owners=[o for o in _all_owners(scene,u,e) if context.view_layer.objects.get(o.name)==o];chosen=_selection(context,owners,u,e,h)
        if not chosen:return
        # Freeze scope for the duration of playback. Selection changes are not edits.
        records=[]
        for owner in owners:
            if owner not in chosen and not (owner.get('hk_easy_box') or _visual_arm(u.root_of(owner),e)):continue
            try:
                m=_motion(owner,scene,u,e)
                if m is not None:records.append(m)
            except (ValueError,KeyError,RuntimeError,TypeError,AttributeError) as exc:print('[Havok Timeline] Skipped',owner.name,exc)
        moving=[m for m in records if m['owner'] in chosen and m['type'] in (1,2)]
        if not moving:return
        h._clear(context,restore=True)
        s=dict(scene=scene,start=_frame(scene),entries=[],helpers=[],shared_surfaces=0,screen=context.screen)
        _sessions[scene.as_pointer()]=s
        moving_ids={m['owner'] for m in moving};bone_map={};arm_set={m['arm'] for m in moving if m['arm']}
        for m in moving:
            if not m['owner'].get('hk_easy_box'):_entry(s,m['owner'],None,m)
        for m in records:
            arm=m['arm']
            if not arm or arm not in arm_set:continue
            for bone in m['bones']:
                bone_map.setdefault((arm,bone),[]).append(m)
        for (arm,bone),rows in bone_map.items():
            chosen_rows=[m for m in rows if m['owner'] in moving_ids]
            if len(chosen_rows)>1:
                print('[Havok Timeline] Ambiguous moving owners for bone:',arm.name,bone);continue
            # Hold unselected bound bones at their evaluated animation pose so a
            # moving parent does not accidentally move another selected-out Body.
            _entry(s,arm,bone,chosen_rows[0] if chosen_rows else None)
        _surface_entries(s,moving,u)
        if not s['entries']:stop(scene);return
        context.view_layer.update();_apply(s,context.evaluated_depsgraph_get())
        print('[Havok Timeline] Started %d moving bodies; %d shared surfaces left unchanged'%(len(moving),s['shared_surfaces']))
    except Exception as exc:
        print('[Havok Timeline] Start failed:',exc);stop(scene)


@persistent
def frame_pre(scene,depsgraph=None):
    s=_sessions.get(scene.as_pointer())
    if s:
        try:_mute(s)
        except (ReferenceError,RuntimeError):stop(scene)


@persistent
def frame_post(scene,depsgraph=None):
    s=_sessions.get(scene.as_pointer())
    if not s:return
    try:
        dg=depsgraph if depsgraph is not None else bpy.context.evaluated_depsgraph_get()
        _apply(s,dg)
    except Exception as exc:
        print('[Havok Timeline] Frame failed:',exc);stop(scene)


@persistent
def playback_post(scene,depsgraph=None):stop(scene)


@persistent
def cleanup(*args):stop()


@persistent
def loaded(*args):
    global _purge_pending
    _sessions.clear();_purge_pending=True


def _timer():
    # Timers run after registration, when bpy.data is accessible.
    try:
        if not _prepare():return .15
    except (AttributeError,ReferenceError,RuntimeError):return .15
    for s in list(_sessions.values()):
        try:
            screen=s['screen']
            if screen is None or not screen.is_animation_playing or not s['scene'].hk_timeline_motion or bpy.context.mode not in ('OBJECT','POSE'):stop(s['scene'])
        except (ReferenceError,RuntimeError):stop()
    return .15


def draw(layout,scene):
    layout.prop(scene,'hk_timeline_motion',text='Timeline Motion Preview')
    if scene.hk_timeline_motion:layout.label(text='Space: preview initial motion (no collisions)',icon='PLAY')


def _handlers():
    h=bpy.app.handlers
    return [(h.animation_playback_pre,playback_pre),(h.animation_playback_post,playback_post),
            (h.frame_change_pre,frame_pre),(h.frame_change_post,frame_post),
            (h.save_pre,cleanup),(h.load_pre,cleanup),(h.load_post,loaded),
            (h.undo_pre,cleanup),(h.redo_pre,cleanup),(h.render_init,cleanup)]


def register():
    global _purge_pending
    bpy.types.Scene.hk_timeline_motion=BoolProperty(name='Timeline Motion Preview',default=True,description='Viewport-only initial velocity, gravity and spin during normal Timeline playback; no collision simulation')
    _purge_pending=True  # Never inspect scene data in register().
    for arr,fn in _handlers():
        if fn not in arr:arr.append(fn)
    if not bpy.app.timers.is_registered(_timer):bpy.app.timers.register(_timer,first_interval=.15,persistent=True)


def unregister():
    global _purge_pending
    if bpy.app.timers.is_registered(_timer):bpy.app.timers.unregister(_timer)
    for arr,fn in _handlers():
        if fn in arr:arr.remove(fn)
    stop()
    _purge_pending=not _purge_stale()
    if hasattr(bpy.types.Scene,'hk_timeline_motion'):del bpy.types.Scene.hk_timeline_motion
