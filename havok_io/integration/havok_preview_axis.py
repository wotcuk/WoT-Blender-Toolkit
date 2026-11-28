# -*- coding: utf-8 -*-
"""Blender 4.3 opt-in Bullet preview and opt-in legacy-Z-up correction.

Does not mutate native TAG0 source. Preview objects are separate, disposable,
and never collected by the Havok exporter. Blender Bullet != Havok.
"""
import math
import xml.etree.ElementTree as ET
from pathlib import Path

import bpy
from bpy.props import StringProperty
from mathutils import Matrix, Vector, Quaternion

_PREVIEW_KEY = 'hk_preview_20261123'


def _root_of(o):
    seen=set()
    while o is not None:
        ptr=o.as_pointer()
        if ptr in seen:
            return None
        seen.add(ptr)
        if o.get('wot_havok_root'):
            return o
        o=o.parent
    return None


def _desc(root):
    result=[]
    pending=list(root.children)
    seen=set()
    while pending and len(result)<10000:
        o=pending.pop()
        p=o.as_pointer()
        if p in seen: continue
        seen.add(p);result.append(o)
        pending.extend(o.children)
    return result


def _remove_preview(scene):
    removed=0
    for ob in list(bpy.data.objects):
        if ob.get(_PREVIEW_KEY)==scene.name:
            bpy.data.objects.remove(ob,do_unlink=True);removed+=1
    coll=bpy.data.collections.get('Havok Physics Preview')
    if coll and not coll.objects:
        bpy.data.collections.remove(coll)
    for ob in scene.objects:
        if 'hk_preview_orig_hide' in ob:
            try:ob.hide_set(bool(ob['hk_preview_orig_hide']))
            except RuntimeError:pass
            del ob['hk_preview_orig_hide']
    scene.frame_set(scene.frame_start)
    return removed


def _kind(body):
    # Read stored native/draft record, do not invent a Havok state.
    from . import havok_editor_ui as ui
    return int(ui.motion_type(body))


def _velocity(body,key):
    from . import havok_editor_ui as ui
    v=ui.velocity(body,key)
    return Vector(v) if v is not None else Vector((0,0,0))


def _geometry(root):
    """Canonical preview meshes. Source PIECE leaf hulls take precedence over
    duplicate top-level compound previews for the same Body.
    """
    from . import havok_editor_ui as ui
    nodes=_desc(root)
    result=[]
    bodies=[ob for ob in nodes if ob.get('hk_editor_kind')=='BODY']
    for body in bodies:
        child_nodes=[ob for ob in nodes if ob.get('hk_editor_kind')=='CONVEX' and ob.type=='MESH'
                     and ui.body_of(ob)==body]
        if not child_nodes:continue
        with_piece=[ob for ob in child_nodes if ui.piece_of(ob) is not None
                    and not any(c.get('hk_editor_kind')=='PIECE' for c in ui.piece_of(ob).children)]
        if with_piece:child_nodes=with_piece
        for ob in child_nodes:
            result.append((body,ob))
    return result


def _add_rb(context,ob,typ):
    with context.temp_override(active_object=ob,object=ob,selected_objects=[ob]):
        bpy.ops.rigidbody.object_add(type=typ)
    rb=ob.rigid_body
    rb.collision_shape='CONVEX_HULL' if typ=='ACTIVE' else 'MESH'
    rb.use_margin=True
    rb.collision_margin=.005
    rb.friction=.55
    rb.restitution=.08
    if typ=='ACTIVE':
        rb.use_deactivation=False
    return rb


def _keyframe_pose(ob,frame,loc,q):
    ob.location=loc
    ob.rotation_mode='QUATERNION'
    ob.rotation_quaternion=q
    ob.keyframe_insert(data_path='location',frame=frame)
    ob.keyframe_insert(data_path='rotation_quaternion',frame=frame)
    action=ob.animation_data.action if ob.animation_data else None
    if action:
        # Frame-end velocity previews must not ease in/out (Bezier default).
        # Quaternion rotation is only an approximation of Havok integration.
        for fc in getattr(action,'fcurves',[]):
            if fc.data_path in {'location','rotation_quaternion'}:
                for kp in fc.keyframe_points:kp.interpolation='LINEAR'


class HK_OT_preview_physics(bpy.types.Operator):
    bl_idname='object.hk_preview_physics'
    bl_label='Build Physics Preview'
    bl_description='Create temporary Bullet convex collision bodies; use Spacebar/Timeline and rewind to frame 1'
    bl_options={'REGISTER','UNDO'}

    @classmethod
    def poll(cls,context):
        return context.mode=='OBJECT' and _root_of(context.object) is not None

    def execute(self,context):
        scene=context.scene
        root=_root_of(context.object)
        pairs=_geometry(root)
        if not pairs:
            self.report({'ERROR'},'No collision convex meshes under Bodies');return {'CANCELLED'}
        if len(pairs)>256:
            self.report({'ERROR'},'Preview limit 256 convex meshes');return {'CANCELLED'}
        _remove_preview(scene)
        coll=bpy.data.collections.new('Havok Physics Preview')
        scene.collection.children.link(coll)
        start=scene.frame_start
        end=scene.frame_end
        fps=scene.render.fps/scene.render.fps_base
        if fps<1:fps=24.
        created=[]
        try:
            for i,(body,src) in enumerate(pairs):
                cp=src.copy()
                cp.data=src.data.copy()
                cp.name='Preview | '+body.name+' | '+str(i)
                coll.objects.link(cp)
                cp.parent=None
                cp.matrix_world=src.matrix_world.copy()
                cp.animation_data_clear()
                cp[_PREVIEW_KEY]=scene.name
                cp['hk_preview_body_name']=body.name
                cp.hide_render=True
                cp.hide_set(False)
                created.append(cp)
                typ=_kind(body)
                rb=_add_rb(context,cp,'PASSIVE' if typ==0 else 'ACTIVE')
                if typ==2:
                    from .havok_body_mass_input import body_mass
                    mass=body_mass(body,default=1.0)
                    rb.mass=max(.001,mass/max(1,len([p for b,p in pairs if b==body])))
                if typ in (1,2):
                    v=_velocity(body,'linearVelocity')
                    w=_velocity(body,'angularVelocity')
                    if typ==1:
                        # A separate keyframed motion visualizer: constant velocity,
                        # NOT a WoT TAG0 timeline or authoritative Havok motion.
                        rb.kinematic=True
                        base_loc=cp.location.copy()
                        base_q=cp.rotation_quaternion.copy()
                        _keyframe_pose(cp,start,base_loc,base_q)
                        dt=(end-start)/fps
                        angle=w.length*dt
                        q=(Quaternion(w.normalized(),angle)@base_q) if angle>1e-9 else base_q
                        _keyframe_pose(cp,end,base_loc+v*dt,q)
                    else:
                        # Blender RigidBody has no programmable initial velocity
                        # exposed in the 4.3 RNA. Prime with 2 kinematic frames,
                        # then release; collision response can differ from Havok.
                        if v.length>1e-8 or w.length>1e-8:
                            rb.kinematic=True
                            rb.keyframe_insert(data_path='kinematic',frame=start)
                            base_loc=cp.location.copy()
                            base_q=cp.rotation_quaternion.copy()
                            _keyframe_pose(cp,start,base_loc,base_q)
                            angle=w.length/fps
                            q=Quaternion(w.normalized(),angle)@base_q if angle>1e-9 else base_q
                            _keyframe_pose(cp,start+1,base_loc+v/fps,q)
                            rb.kinematic=True
                            rb.keyframe_insert(data_path='kinematic',frame=start+1)
                            rb.kinematic=False
                            rb.keyframe_insert(data_path='kinematic',frame=start+2)
                if 'hk_preview_orig_hide' not in src:
                    src['hk_preview_orig_hide']=bool(src.hide_get())
                    src.hide_set(True)
            if scene.rigidbody_world:
                scene.rigidbody_world.substeps_per_frame=max(scene.rigidbody_world.substeps_per_frame,60)
                scene.rigidbody_world.solver_iterations=max(scene.rigidbody_world.solver_iterations,20)
                pc=scene.rigidbody_world.point_cache
                pc.frame_start=start
                pc.frame_end=end
            scene.frame_set(start)
        except Exception as exc:
            _remove_preview(scene)
            self.report({'ERROR'},'Preview failed: '+str(exc));return {'CANCELLED'}
        self.report({'INFO'},'%d temporary Bullet bodies ready. Space = play; Timeline frame 1 = rewind.'%len(created))
        return {'FINISHED'}


class HK_OT_clear_preview(bpy.types.Operator):
    bl_idname='object.hk_clear_preview'
    bl_label='Clear Physics Preview'
    bl_options={'REGISTER','UNDO'}
    @classmethod
    def poll(cls,context):return context.mode=='OBJECT'
    def execute(self,context):
        n=_remove_preview(context.scene)
        self.report({'INFO'},'%d preview bodies removed. Original meshes restored.'%n)
        return {'FINISHED'}


def _visual_bbox(path):
    tree=ET.parse(path)
    def triple(tag):
        node=tree.find('.//boundingBox/'+tag)
        if node is None or not node.text:raise ValueError('Visual processed boundingBox/'+tag+' missing')
        vals=tuple(float(v) for v in node.text.split())
        if len(vals)!=3:raise ValueError('Visual bounds require XYZ triple')
        return vals
    return triple('min'),triple('max')


def _source_bbox(root):
    from . import core
    from .havok_editor_graph import inspect,ref,convex
    rd,g=inspect(core._load_embedded_source(root))
    # Collision source may include many shapes; use first ordinary Body root,
    # not destruction helper or editor generated mesh.
    candidates=[b for b in g['bodies'] if b['shape_type']=='hknpCompoundShape']
    if not candidates:raise ValueError('No ordinary compound collision to compare')
    b=candidates[0]
    sh=rd.read(b['shape'])[0]
    inst=rd.read(ref(sh['instances'],'elements'))
    points=[]
    for item in inst:
        i=ref(item,'shape')
        if i and rd.item(i)['type']=='hknpConvexShape':
            v,_=convex(rd,rd.read(i)[0]);points.extend(v)
    if not points:raise ValueError('No convex hull points to compare')
    return tuple(min(p[i] for p in points) for i in range(3)),tuple(max(p[i] for p in points) for i in range(3))


class HK_OT_legacy_axis_correct(bpy.types.Operator):
    bl_idname='object.hk_legacy_axis_correct'
    bl_label='Normalize Legacy Z-up Collision'
    bl_description='Fix a source mistakenly authored in Visual Z-up axes; requires visual bounds confirmation; Fresh rebuild only'
    bl_options={'REGISTER','UNDO'}
    filepath:StringProperty(name='Visual processed XML',subtype='FILE_PATH')
    @classmethod
    def poll(cls,context):
        root=_root_of(context.object)
        return bool(root and context.mode=='OBJECT' and not root.get('hk_legacy_axis_corrected') and not root.get('hk_axis_convention'))
    def invoke(self,context,event):
        root=_root_of(context.object)
        self.filepath=str(root.get('hk_fresh_visual_path',''))
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}
    def execute(self,context):
        root=_root_of(context.object)
        if not root:return {'CANCELLED'}
        if root.get('hk_axis_convention'):
            self.report({'ERROR'},'Legacy axis correction does not apply to V77 imports');return {'CANCELLED'}
        try:
            path=Path(bpy.path.abspath(self.filepath))
            if not path.is_file():raise ValueError('Select the matching visual_processed XML')
            vm,vM=_visual_bbox(path)
            hm,hM=_source_bbox(root)
            ext=[hM[i]-hm[i] for i in range(3)]
            if ext[2]<=1.2*ext[1]:raise ValueError('Source does not look like legacy visual-Z-up collision. Refusing correction.')
            # The user's kovan convex bbox is within ~0.02 m of visual bbox.
            max_err=max(abs(vm[i]-hm[i]) for i in range(3))
            max_err=max(max_err,max(abs(vM[i]-hM[i]) for i in range(3)))
            if max_err>.10:
                raise ValueError('Visual/physics bounds differ %.3f m; cannot assert a legacy Z-up mismatch'%max_err)
            from . import havok_editor_ui as ui
            rot=Matrix(((1,0,0,0),(0,0,1,0),(0,-1,0,0),(0,0,0,1)))
            if context.scene.frame_current!=context.scene.frame_start:
                context.scene.frame_set(context.scene.frame_start)
            for ob in list(root.children):
                ob.matrix_basis=rot @ ob.matrix_basis
            root['hk_legacy_axis_corrected']=True
            root['hk_legacy_axis_visual_file']=str(path)
            root['hk_legacy_axis_original_fresh_mode']=str(root.get('hk_fresh_physics_mode','AUTO'))
            root['hk_fresh_physics_mode']='FRESH_DEFAULT'
            root['hk_source_extended_native']=False
            root['hk_fresh_visual_path']=str(path)
            self.report({'INFO'},'Matched Visual/Convex bounds within %.3f m. View normalized. Fresh rebuild required.'%max_err)
            return {'FINISHED'}
        except Exception as ex:
            self.report({'ERROR'},str(ex));return {'CANCELLED'}


class HK_OT_legacy_axis_revert(bpy.types.Operator):
    bl_idname='object.hk_legacy_axis_revert'
    bl_label='Revert Axis Normalization'
    bl_options={'REGISTER','UNDO'}
    @classmethod
    def poll(cls,context):
        root=_root_of(context.object)
        return bool(root and context.mode=='OBJECT' and root.get('hk_legacy_axis_corrected'))
    def execute(self,context):
        root=_root_of(context.object)
        from . import havok_editor_ui as ui
        for ob in list(root.children):
            ob.matrix_basis=Matrix(((1,0,0,0),(0,0,-1,0),(0,1,0,0),(0,0,0,1))) @ ob.matrix_basis
        root['hk_legacy_axis_corrected']=False
        root['hk_fresh_physics_mode']=root.get('hk_legacy_axis_original_fresh_mode','AUTO')
        self.report({'INFO'},'Axis normalization reverted')
        return {'FINISHED'}
