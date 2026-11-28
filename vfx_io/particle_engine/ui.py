# -*- coding: utf-8 -*-
from __future__ import annotations
import os
import bpy

from ...common.blender_compat import workspace_by_name

_CLASSES = []


def _idprop(layout, obj, key, label=None):
    if obj is None or key not in obj:
        return False
    try:
        layout.prop(obj, f'["{key}"]', text=label or key)
        return True
    except Exception:
        return False


_RENDER_NODE_INPUTS = {
    'particle.i_frame_div_U': ('VFX_WoT_Animation', ('particle.i_frame_div_U','Cols','Columns')),
    'particle.i_frame_div_V': ('VFX_WoT_Animation', ('particle.i_frame_div_V','Rows')),
    'particle.f_fps': ('VFX_WoT_Animation', ('particle.f_fps','Rate','FPS')),
    'particle.UV_set.left': ('VFX_WoT_Animation', ('particle.UV_set.left','U_Min','U Min')),
    'particle.UV_set.right': ('VFX_WoT_Animation', ('particle.UV_set.right','U_Max','U Max')),
    'particle.UV_set.down': ('VFX_WoT_Animation', ('particle.UV_set.down','V_Min','V Min')),
    'particle.UV_set.up': ('VFX_WoT_Animation', ('particle.UV_set.up','V_Max','V Max')),
}
for _k in (
    'lighting_params.f_diffuse_light_multiplier','lighting_params.f_indirect_light_multiplier',
    'lighting_params.f_scattered_light_multiplier','lighting_params.f_constant_scattered_light_ammount',
    'lighting_params.f_self_shadow_power','lighting_params.f_halo_alpha_threshold',
    'lighting_params.f_halo_multiplier','lighting_params.f_halo_shadow_power',
    'lighting_params.f_halo_fade_power','lighting_params.f_self_illum',
    'lighting_params.f_normal_generation_offset','lighting_params.f_tessellation_factor',
):
    _RENDER_NODE_INPUTS[_k] = ('Lighting calculator', (_k,))
for _k in (
    'particle.ui_particle_Type','i_RT_shader_num','particle.f_dir_length','f_dir_length_max',
    'particle.f_z_offset','f_solidThreshold','particle_ex.f_soft_factor','particle_ex.deffered_color_mult',
    'f_fadeInOffsetFrom','f_fadeInOffsetTo','f_slopeFadeCoeff',
    'wot_renderer_line_width','wot_renderer_trail_steps','wot_renderer_blur_time',
    'wot_renderer_amp_steps','wot_renderer_amp_variation','wot_renderer_amp_texture_length',
    'wot_renderer_mesh_scale','wot_renderer_mesh_particle_limit','wot_renderer_distortion_strength',
):
    _RENDER_NODE_INPUTS[_k] = ('VFX External Renderer Inputs', (_k,))

def _renderer_socket(instance, key):
    if instance is None or instance.type != 'MESH':
        return None
    info = _RENDER_NODE_INPUTS.get(key)
    if info is None:
        return None
    try:
        if not instance.data.materials:
            return None
        mat = instance.data.materials[0]
        if not mat or not mat.use_nodes:
            return None
        node = mat.node_tree.nodes.get(info[0])
        if node is None:
            return None
        for name in info[1]:
            sock = node.inputs.get(name)
            if sock is not None and hasattr(sock, 'default_value'):
                return sock
    except Exception:
        pass
    return None

def _renderer_prop(layout, instance, key, label=None):
    """Draw the actual Shading input when available; IDProperty otherwise."""
    sock = _renderer_socket(instance, key)
    if sock is not None:
        try:
            layout.prop(sock, 'default_value', text=label or key)
            return True
        except Exception:
            pass
    return _idprop(layout, instance, key, label)


def _pair(box, s, stem, label):
    mk = f"wot_phys_{stem}_mean"
    sk = f"wot_phys_{stem}_spread"
    if s is None or mk not in s:
        return
    row = box.row(align=True)
    row.prop(s, f'["{mk}"]', text=label)
    row.prop(s, f'["{sk}"]', text="±")


def _related(context):
    from .runtime import get_related_objects
    return get_related_objects(context.active_object)


def _ancestor(obj, key):
    cur = obj
    while cur is not None:
        try:
            if cur.get(key):
                return cur
        except Exception:
            pass
        cur = getattr(cur, 'parent', None)
    return None


def _eff_root(obj):
    return _ancestor(obj, 'wot_eff_root')


def _vfx_root(obj):
    return _ancestor(obj, 'wot_vfx_root')


def _is_vfx_selection(obj):
    return _eff_root(obj) is not None or _vfx_root(obj) is not None


# Objects revealed by the focus-arrow are temporary previews. Only objects that
# were hidden before the operator touched them are tracked here, so user-visible
# objects are never hidden when the next preview target is opened.
_FOCUS_PREVIEW_REVEALED = set()


def _clear_focus_preview(except_obj=None):
    keep = getattr(except_obj, 'name_full', '') if except_obj is not None else ''
    for name in tuple(_FOCUS_PREVIEW_REVEALED):
        if name == keep:
            continue
        obj = bpy.data.objects.get(name)
        if obj is not None:
            try:
                if bool(obj.get('wot_vfx_focus_preview_revealed', False)):
                    obj.hide_set(True)
                    del obj['wot_vfx_focus_preview_revealed']
            except Exception:
                pass
        _FOCUS_PREVIEW_REVEALED.discard(name)


def _reveal_for_focus(obj):
    if obj is None:
        return
    try:
        was_hidden = bool(obj.hide_get())
    except Exception:
        was_hidden = False
    if was_hidden:
        try:
            obj.hide_set(False)
            obj['wot_vfx_focus_preview_revealed'] = True
            _FOCUS_PREVIEW_REVEALED.add(obj.name_full)
        except Exception:
            pass


def _effect_objects(settings):
    if settings is None:
        return []
    try:
        from .runtime import get_related_objects
        emitter, settings_obj, instance = get_related_objects(settings)
    except Exception:
        emitter, settings_obj, instance = None, settings, None
    out = []
    for obj in (emitter, settings_obj, instance):
        if obj is not None and obj not in out:
            out.append(obj)
    return out


def _set_effect_eye_hidden(settings, disabled):
    """Eye toggle hides/restores the three editor objects as one effect."""
    for obj in _effect_objects(settings):
        if disabled:
            try:
                # If this object is only visible because the focus-arrow preview
                # revealed it, restore that temporary state before recording the
                # eye toggle's own visibility snapshot.
                if bool(obj.get('wot_vfx_focus_preview_revealed', False)):
                    obj.hide_set(True)
                    _FOCUS_PREVIEW_REVEALED.discard(obj.name_full)
                    del obj['wot_vfx_focus_preview_revealed']
                if not bool(obj.get('wot_vfx_eye_hidden_managed', False)):
                    obj['wot_vfx_eye_prev_hidden'] = bool(obj.hide_get())
                    obj['wot_vfx_eye_hidden_managed'] = True
                obj.hide_set(True)
            except Exception:
                pass
        else:
            try:
                if bool(obj.get('wot_vfx_eye_hidden_managed', False)):
                    obj.hide_set(bool(obj.get('wot_vfx_eye_prev_hidden', False)))
                    for key in ('wot_vfx_eye_prev_hidden', 'wot_vfx_eye_hidden_managed'):
                        if key in obj:
                            del obj[key]
            except Exception:
                pass


def _content_items(eff, role):
    try:
        from ..eff_io import iter_content_items
        return iter_content_items(eff, role)
    except Exception:
        return []


def _item_link_index(item):
    try:
        return int(item.get('wot_eff_link_index', 0) or 0)
    except Exception:
        return 0


def _item_display_name(item):
    if item is None:
        return 'Missing VFX'
    try:
        path = str(item.get('wot_eff_vfx_resource_path', '') or item.get('wot_vfx_resource_path', '') or '')
    except Exception:
        path = ''
    name = os.path.basename(path.replace('\\', '/')) if path else item.name
    if bool(item.get('wot_vfx_missing', False)) and not name.startswith('[Missing]'):
        name = '[Missing] ' + name
    return name


def _active_link_index(eff, role, *, mutate=False):
    """Return a valid VFX link index for one content branch.

    Panel draw callbacks must be read-only in Blender 4.x.  Callers that run
    from an operator may pass mutate=True to persist the normalized index.
    """
    items = _content_items(eff, role)
    indices = [_item_link_index(x) for x in items if _item_link_index(x) > 0]
    current = int(eff.get('wot_eff_active_link', eff.get('wot_eff_active_influx', 0)) or 0)
    if current in indices:
        return current
    if indices:
        current = indices[0]
        if mutate:
            try:
                eff['wot_eff_active_link'] = current
            except Exception:
                pass
        return current
    return 0


def _active_systems(context, eff, include_disabled=True):
    from . import runtime
    scene = context.scene
    out = []
    for system in tuple(runtime._SYSTEMS.values()):
        emitter = system.emitter_obj
        if emitter is None or _eff_root(emitter) != eff:
            continue
        role = runtime._branch_role(emitter)
        if role and role != str(eff.get('wot_eff_active_content', 'deferred')):
            continue
        link_index = runtime._link_index(emitter)
        selected = int(eff.get('wot_eff_active_link', eff.get('wot_eff_active_influx', 1)) or 1)
        if link_index and selected and link_index != selected:
            continue
        lod = runtime._lod_object(emitter)
        if not runtime._quality_allows(scene, lod):
            continue
        if lod is not None:
            actual = runtime._camera_distance(scene, emitter)
            override = float(getattr(scene, 'wot_vfx_lod_distance_override', 0.0) or 0.0)
            dist = max(0.0, actual + override)
            try: near = float(lod.get('f_near_clip', 0.0) or 0.0)
            except Exception: near = 0.0
            try: far = float(lod.get('f_far_clip', 1e30) or 1e30)
            except Exception: far = 1e30
            if far <= 0.0: far = 1e30
            if not (near <= dist <= far):
                continue
        if not include_disabled:
            try:
                if bool(system.settings_obj.get('ps_element_off', False)):
                    continue
            except Exception:
                pass
        out.append(system)
    return out


def _all_images(instance):
    result = []
    if instance is None:
        return result
    for mat in getattr(instance.data, 'materials', []) if getattr(instance, 'data', None) else []:
        nt = getattr(mat, 'node_tree', None)
        if nt is None:
            continue
        for node in nt.nodes:
            image = getattr(node, 'image', None)
            if image is not None and image not in result:
                result.append(image)
    return result


def _sync_now(context):
    try:
        from .runtime import frame_change_post, mark_renderer_dirty
        mark_renderer_dirty(refresh_specs=True)
        frame_change_post(context.scene)
    except Exception:
        pass


class WOTPARTICLE_OT_resimulate(bpy.types.Operator):
    bl_idname = 'wot_particle.resimulate'
    bl_label = 'Resimulate Particle Preview'
    bl_options = {'REGISTER'}
    all_systems: bpy.props.BoolProperty(default=False)
    def execute(self, context):
        from .runtime import reset_all, reset_system_for_object, frame_change_post
        reset_all() if self.all_systems else reset_system_for_object(context.active_object)
        frame_change_post(context.scene)
        return {'FINISHED'}


class WOTPARTICLE_OT_collision_add_selected(bpy.types.Operator):
    bl_idname = 'wot_particle.collision_add_selected'
    bl_label = 'Add Selected Meshes to VFX Collision'
    def execute(self, context):
        from .collision import add_selected_to_collection, rebuild
        n = add_selected_to_collection()
        try: v, f = rebuild()
        except Exception: v, f = 0, 0
        self.report({'INFO'}, f'{n} selected mesh(es); collision BVH {v} verts / {f} faces')
        return {'FINISHED'}


class WOTPARTICLE_OT_collision_rebuild(bpy.types.Operator):
    bl_idname = 'wot_particle.collision_rebuild'
    bl_label = 'Rebuild VFX Collision BVH'
    def execute(self, context):
        from .collision import rebuild
        v, f = rebuild()
        self.report({'INFO'}, f'Collision BVH rebuilt: {v} verts / {f} faces')
        return {'FINISHED'}


class WOTPARTICLE_OT_set_emitter_shape(bpy.types.Operator):
    bl_idname = 'wot_particle.set_emitter_shape'
    bl_label = 'Set Emitter Guide Shape'
    shape: bpy.props.EnumProperty(items=[
        ('AUTO','Auto','Use source volume type'), ('POINT','Point','Point source'),
        ('BOX','Box','Box volume'), ('SPHERE','Sphere','Sphere/ellipsoid volume'),
        ('CYLINDER','Cylinder','Cylinder volume'), ('CONE','Cone','Cone volume'),
        ('DISC','Disc','Disc volume'), ('LINE','Line','Line volume')])
    def execute(self, context):
        from .guides import set_shape_override
        from .runtime import reset_system_for_object, mark_renderer_dirty
        emitter, _settings, _instance = _related(context)
        if emitter is None: return {'CANCELLED'}
        set_shape_override(emitter, self.shape)
        try: emitter.hide_set(False)
        except Exception: pass
        # Distribution changes require a deterministic re-simulation; renderer
        # batches are external GPU state, not Blender particle objects.
        reset_system_for_object(emitter)
        mark_renderer_dirty()
        _sync_now(context)
        return {'FINISHED'}


class WOTVFX_OT_set_content(bpy.types.Operator):
    bl_idname = 'wot_vfx.set_content'
    bl_label = 'Set EFF Content Branch'
    role: bpy.props.EnumProperty(items=[('deferred','Deferred',''), ('forward','Forward','')])
    def execute(self, context):
        eff = _eff_root(context.active_object)
        if eff is None:
            return {'CANCELLED'}
        eff['wot_eff_active_content'] = self.role
        # End any temporary object reveal before content visibility snapshots are
        # captured, otherwise a preview could accidentally become persistent.
        _clear_focus_preview()
        try:
            from ..eff_io import set_content_visibility
            set_content_visibility(eff, self.role)
        except Exception:
            pass
        _active_link_index(eff, self.role, mutate=True)
        _sync_now(context)
        return {'FINISHED'}


class WOTVFX_OT_set_vfx_file(bpy.types.Operator):
    bl_idname = 'wot_vfx.set_vfx_file'
    bl_label = 'Select EFF VFX File'
    index: bpy.props.IntProperty(min=1)
    def execute(self, context):
        eff = _eff_root(context.active_object)
        if eff is None:
            return {'CANCELLED'}
        eff['wot_eff_active_link'] = self.index
        _clear_focus_preview()
        _sync_now(context)
        return {'FINISHED'}


class WOTVFX_OT_select_effect(bpy.types.Operator):
    bl_idname = 'wot_vfx.select_effect'
    bl_label = 'Select VFX Effect'
    settings_name: bpy.props.StringProperty()
    def execute(self, context):
        settings = bpy.data.objects.get(self.settings_name)
        if settings is None: return {'CANCELLED'}
        eff = _eff_root(settings)
        if eff: eff['wot_eff_selected_effect'] = settings.name
        return {'FINISHED'}


class WOTVFX_OT_toggle_effect(bpy.types.Operator):
    bl_idname = 'wot_vfx.toggle_effect'
    bl_label = 'Enable/Disable VFX Effect'
    settings_name: bpy.props.StringProperty()
    def execute(self, context):
        settings = bpy.data.objects.get(self.settings_name)
        if settings is None:
            return {'CANCELLED'}
        current = bool(settings.get('ps_element_off', False))
        disabled = not current
        settings['ps_element_off'] = disabled
        # The source boolean remains canonical for export/runtime, while the eye
        # also controls the three Blender editor objects as a single effect.
        _set_effect_eye_hidden(settings, disabled)
        _sync_now(context)
        return {'FINISHED'}


class WOTVFX_OT_set_editor_tab(bpy.types.Operator):
    bl_idname = 'wot_vfx.set_editor_tab'
    bl_label = 'Set VFX Editor Part'
    tab: bpy.props.EnumProperty(items=[('EMITTER','Emitter',''), ('INSTANCE','Instance',''), ('PHYSICS','Physics','')])
    def execute(self, context):
        eff = _eff_root(context.active_object)
        if eff is None: return {'CANCELLED'}
        eff['wot_vfx_editor_tab'] = self.tab
        return {'FINISHED'}


class WOTVFX_OT_focus_part(bpy.types.Operator):
    bl_idname = 'wot_vfx.focus_part'
    bl_label = 'Focus VFX Part'
    object_name: bpy.props.StringProperty()
    editor: bpy.props.EnumProperty(items=[('VIEW','Layout',''),('SHADER','Shading Workspace',''),('GEOMETRY','Geometry Nodes Workspace','')], default='VIEW')

    @staticmethod
    def _switch_workspace(context, name):
        try:
            ws = workspace_by_name(bpy.data.workspaces, name)
            if ws is not None and context.window is not None:
                context.window.workspace = ws
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def _focus_view3d(context):
        try:
            screen = context.window.screen if context.window is not None else context.screen
            for area in screen.areas:
                if area.type != 'VIEW_3D':
                    continue
                region = next((r for r in area.regions if r.type == 'WINDOW'), None)
                if region is None:
                    continue
                with context.temp_override(area=area, region=region):
                    bpy.ops.view3d.view_selected(use_all_regions=False)
                break
        except Exception:
            pass

    def execute(self, context):
        obj = bpy.data.objects.get(self.object_name)
        if obj is None:
            return {'CANCELLED'}

        # Remove only the previous temporary reveal. Objects that were already
        # visible before an arrow was pressed are never hidden here.
        _clear_focus_preview(except_obj=obj)
        _reveal_for_focus(obj)
        try:
            bpy.ops.object.select_all(action='DESELECT')
            obj.select_set(True)
            context.view_layer.objects.active = obj
        except Exception:
            pass

        # These buttons switch the top-level Blender workspace; they do not
        # split/replace an arbitrary editor area inside the current workspace.
        if self.editor == 'SHADER':
            self._switch_workspace(context, 'Shading')
        elif self.editor == 'GEOMETRY':
            self._switch_workspace(context, 'Geometry Nodes')
        else:
            self._switch_workspace(context, 'Layout')
            self._focus_view3d(context)
        try:
            from .runtime import mark_renderer_dirty, rebuild_draw_batch
            mark_renderer_dirty(refresh_specs=True)
            rebuild_draw_batch()
        except Exception:
            pass
        return {'FINISHED'}




class WOTVFX_OT_set_orientation_mode(bpy.types.Operator):
    bl_idname = 'wot_vfx.set_orientation_mode'
    bl_label = 'Set Particle Orientation Mode'
    mode: bpy.props.EnumProperty(items=[
        ('AUTO','Auto','Use WoT renderer flags'), ('CAMERA','Camera','Screen-facing billboard'),
        ('HORIZONTAL','Horizontal','World-horizontal quad'), ('DIRECTIONAL','Directional','Align billboard to particle direction'),
        ('SPEED','Speed','Velocity-oriented stretched billboard'), ('FIXED','Fixed','Fixed per-particle YPR orientation')])
    def execute(self, context):
        _emitter, _settings, instance = _related(context)
        if instance is None: return {'CANCELLED'}
        instance['wot_renderer_orientation_mode'] = self.mode
        try:
            from .runtime import mark_renderer_dirty, frame_change_post
            mark_renderer_dirty(refresh_specs=True)
            frame_change_post(context.scene)
        except Exception: pass
        return {'FINISHED'}


class WOTVFX_OT_set_renderer_kind(bpy.types.Operator):
    bl_idname = 'wot_vfx.set_renderer_kind'
    bl_label = 'Set External Particle Renderer'
    kind: bpy.props.EnumProperty(items=[
        ('AUTO','Auto','Infer renderer from WoT type/shader'),
        ('SPRITE','Sprite','Camera/fixed/directional sprite renderer'),
        ('MESH','Mesh','Mesh-particle renderer using a .visual asset'),
        ('VISUAL','Visual','Regular .visual rendered as each particle'),
        ('AMP','Amp','Electrical ribbon from origin/particle chain'),
        ('TRAIL','Trail','Retained particle-position trail'),
        ('BLUR','Blur','Velocity-derived trail without retained history'),
        ('DISTORTION','Distortion','Shimmer/distortion shader profile'),
    ])
    def execute(self, context):
        _emitter, _settings, instance = _related(context)
        if instance is None: return {'CANCELLED'}
        instance['wot_renderer_kind'] = self.kind
        try:
            from . import runtime
            from .renderer import from_blender
            s=runtime.get_system_for_object(instance)
            if s is not None:
                s.render_inputs_dirty=True
                rs=from_blender(s,s.render_spec)
                if rs.renderer_kind.upper()=='TRAIL': s.ensure_trail_history(rs.trail_steps)
                s.reset()
            runtime.mark_renderer_dirty(refresh_specs=True)
            runtime.frame_change_post(context.scene)
        except Exception: pass
        return {'FINISHED'}


class WOTVFX_OT_mesh_source_selected(bpy.types.Operator):
    bl_idname = 'wot_vfx.mesh_source_selected'
    bl_label = 'Use Selected Mesh as Particle Source'
    def execute(self, context):
        _emitter, _settings, instance = _related(context)
        if instance is None: return {'CANCELLED'}
        source=next((o for o in context.selected_objects if o != instance and o.type=='MESH'),None)
        if source is None:
            self.report({'WARNING'}, 'Select a mesh object together with the VFX Instance object.')
            return {'CANCELLED'}
        try:
            from .renderer import set_mesh_source_from_object
            from .runtime import rebuild_draw_batch
            if not set_mesh_source_from_object(instance,source):
                self.report({'ERROR'}, 'Selected mesh could not be converted to renderer data.')
                return {'CANCELLED'}
            rebuild_draw_batch()
        except Exception as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


class WOTVFX_OT_set_blend_mode(bpy.types.Operator):
    bl_idname = 'wot_vfx.set_blend_mode'
    bl_label = 'Set Particle Blend Mode'
    mode: bpy.props.EnumProperty(items=[
        ('AUTO','Auto','Infer from WoT flags/shader'), ('ALPHA','Alpha','Standard alpha blend'),
        ('ADDITIVE','Additive','Additive glow'), ('ADDITIVE_ALPHA','Add Alpha','Alpha-weighted additive'),
        ('MULTIPLY','Multiply','Multiply background'), ('SOLID','Solid','No blending / alpha cutoff')])
    def execute(self, context):
        _emitter, _settings, instance = _related(context)
        if instance is None: return {'CANCELLED'}
        instance['wot_renderer_blend_mode'] = self.mode
        try:
            from .runtime import mark_renderer_dirty, frame_change_post
            mark_renderer_dirty(refresh_specs=True)
            frame_change_post(context.scene)
        except Exception: pass
        return {'FINISHED'}

class WOTVFX_OT_texture_toggle(bpy.types.Operator):
    bl_idname = 'wot_vfx.texture_toggle'
    bl_label = 'Toggle Texture Export'
    image_name: bpy.props.StringProperty()
    def execute(self, context):
        image = bpy.data.images.get(self.image_name)
        if image is None: return {'CANCELLED'}
        image['wot_vfx_export_texture'] = not bool(image.get('wot_vfx_export_texture', False))
        if 'wot_vfx_texture_auto_path' not in image:
            image['wot_vfx_texture_auto_path'] = True
        if 'wot_vfx_texture_export_path' not in image:
            image['wot_vfx_texture_export_path'] = ''
        if 'wot_vfx_texture_format' not in image:
            ext = os.path.splitext(bpy.path.abspath(image.filepath or ''))[1].lower()
            image['wot_vfx_texture_format'] = 'KEEP_DDS' if ext == '.dds' else 'BC3'
        return {'FINISHED'}


class VIEW3D_PT_wot_vfx_editor(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'WoT VFX'
    bl_label = 'VFX / EFF Editor'

    @classmethod
    def poll(cls, context):
        return _is_vfx_selection(context.active_object)

    def draw(self, context):
        layout = self.layout
        obj = context.active_object
        eff = _eff_root(obj)
        if eff is None:
            box = layout.box()
            box.label(text='Standalone VFX', icon='PARTICLES')
            box.label(text=_vfx_root(obj).name if _vfx_root(obj) else obj.name)
            e, s, i = _related(context)
            if s:
                self._draw_part_editor(context, layout, None, e, s, i)
            return

        # Global LOD/quality controls are part of the EFF editor, but affect only
        # selection/simulation; they never move the camera or change render Z.
        global_box = layout.box()
        global_box.label(text='Preview Selection', icon='OPTIONS')
        row = global_box.row(align=True)
        row.prop(context.scene, 'wot_vfx_lod_distance_override', text='Global LOD Distance Override')
        try:
            from . import runtime
            sample = next((s for s in runtime._SYSTEMS.values() if _eff_root(s.emitter_obj) == eff), None)
            if sample:
                actual = runtime._camera_distance(context.scene, sample.emitter_obj)
                effective = max(0.0, actual + context.scene.wot_vfx_lod_distance_override)
                global_box.label(text=f'Camera {actual:.2f} m  →  LOD {effective:.2f} m')
        except Exception: pass
        global_box.prop(context.scene, 'wot_vfx_quality_override', text='Quality')

        content = str(eff.get('wot_eff_active_content', 'deferred') or 'deferred')
        box = layout.box()
        box.label(text='Content Pipeline', icon='NODETREE')
        row = box.row(align=True)
        op = row.operator('wot_vfx.set_content', text='Content Deferred', depress=content == 'deferred')
        op.role = 'deferred'
        op = row.operator('wot_vfx.set_content', text='Content Forward', depress=content == 'forward')
        op.role = 'forward'

        # Do not expose the EFF codec's Actions/Influx terminology in Blender.
        # The selected content branch directly lists the referenced VFX files.
        vfx_items = _content_items(eff, content)
        active_link = _active_link_index(eff, content, mutate=False)
        ib = layout.box(); ib.label(text='VFX Files', icon='FILE')
        if not vfx_items:
            ib.label(text='No VFX file in this content branch.', icon='INFO')
        for item in vfx_items:
            idx = _item_link_index(item)
            row = ib.row(align=True)
            row.enabled = not bool(item.get('wot_vfx_missing', False))
            op = row.operator('wot_vfx.set_vfx_file', text=_item_display_name(item), depress=(idx == active_link))
            op.index = max(1, idx)

        systems = _active_systems(context, eff, include_disabled=True)
        eb = layout.box(); eb.label(text='Effects in active LOD', icon='PARTICLES')
        selected_name = str(eff.get('wot_eff_selected_effect', ''))
        if not systems:
            eb.label(text='No effect in the current Content / VFX / LOD.', icon='INFO')
            return
        for sys in systems:
            settings = sys.settings_obj
            disabled = bool(settings.get('ps_element_off', False)) if settings else False
            row = eb.row(align=True)
            row.enabled = True
            tog = row.operator('wot_vfx.toggle_effect', text='', icon='HIDE_ON' if disabled else 'HIDE_OFF')
            tog.settings_name = settings.name
            sub = row.row(align=True); sub.enabled = not disabled
            name = str(settings.get('wot_vfx_effect_name', sys.spec.name) if settings else sys.spec.name)
            op = sub.operator('wot_vfx.select_effect', text=name, depress=(selected_name == settings.name))
            op.settings_name = settings.name

        chosen = next((s for s in systems if s.settings_obj and s.settings_obj.name == selected_name), None)
        if chosen is None:
            # Read-only fallback for panel drawing.  Do NOT write the fallback
            # selection onto the Object here: Blender 4.3 forbids ID datablock
            # mutation from some UI draw contexts and would raise on every
            # redraw.  Explicit selection is persisted by WOTVFX_OT_select_effect.
            chosen = next((s for s in systems if s.settings_obj and not bool(s.settings_obj.get('ps_element_off', False))), None)
        if chosen is not None and not bool(chosen.settings_obj.get('ps_element_off', False)):
            self._draw_part_editor(context, layout, eff, chosen.emitter_obj, chosen.settings_obj, chosen.instance_obj)

    def _draw_part_editor(self, context, layout, eff, emitter, settings, instance):
        tab = str(eff.get('wot_vfx_editor_tab', 'EMITTER') if eff else 'PHYSICS')
        tabs = layout.row(align=True)
        for key, text, icon in [('EMITTER','Emitter','OUTLINER_OB_EMPTY'),('INSTANCE','Instance','MATERIAL'),('PHYSICS','Physics','PHYSICS')]:
            op = tabs.operator('wot_vfx.set_editor_tab', text=text, icon=icon, depress=tab == key) if eff else None
            if op: op.tab = key
        box = layout.box()
        if tab == 'EMITTER':
            head = box.row(align=True); head.label(text='Emitter')
            op = head.operator('wot_vfx.focus_part', text='', icon='VIEWZOOM'); op.object_name = emitter.name; op.editor='VIEW'
            box.prop(emitter, 'location', text='Position')
            box.prop(emitter, 'rotation_euler', text='Direction')
            box.prop(emitter, 'dimensions', text='Volume Size')
            _idprop(box, emitter, 'vt.ui_volume_type', 'Raw Volume Type')
            from .guides import resolved_shape
            current_shape = resolved_shape(emitter)
            # Auto is a reset action, not a second selected shape. Exactly one
            # concrete volume button remains depressed/blue at all times.
            row=box.row(align=True)
            op=row.operator('wot_particle.set_emitter_shape', text='Use Source / Auto', icon='LOOP_BACK', depress=False); op.shape='AUTO'
            row=box.row(align=True)
            for sh in ('BOX','SPHERE','CONE','CYLINDER'):
                op=row.operator('wot_particle.set_emitter_shape', text=sh.title(), depress=(current_shape == sh)); op.shape=sh
            row=box.row(align=True)
            for sh in ('DISC','LINE','POINT'):
                op=row.operator('wot_particle.set_emitter_shape', text=sh.title(), depress=(current_shape == sh)); op.shape=sh
            _idprop(box, settings, 'f_rate', 'Rate')
            _pair(box, settings, 'emitter_life', 'Emitter Life')
            _pair(box, settings, 'emitter_delay', 'Emitter Delay')
            _idprop(box, settings, 'ps_emitter_mode_onetime_emission', 'One-time emission')
            _idprop(box, settings, 'ps_emitter_off', 'Emitter Off')
        elif tab == 'PHYSICS':
            head=box.row(align=True); head.label(text='Particle Physics')
            op=head.operator('wot_vfx.focus_part', text='Remaining settings', icon='NODETREE'); op.object_name=settings.name; op.editor='GEOMETRY'
            for stem, label in [('particle_life','Lifetime'),('particle_delay','Particle Delay'),('speed','Speed'),('tangent','Tangent Speed'),('gravity','Gravity'),('start_angle','Emission Angle'),('angle_speed','Angular Speed'),('wind','Wind Weight')]:
                _pair(box, settings, stem, label)
            for key, label in [('ps_element_no_gravity','No Gravity'),('ps_element_use_tangent_speed','Use Tangent Speed'),('ps_element_x_emission','X Emission'),('ps_element_y_emission','Y Emission'),('ps_element_epicentr_emission','Epicenter / Radial'),('wot_preview_inherit_emitter_velocity','Emitter Velocity Inherit'),('wot_preview_dispersion_scale','Preview Dispersion')]:
                _idprop(box, settings, key, label)
            _idprop(box, settings, 'particle.base.fa_start_pos', 'Particle Start')
            _idprop(box, settings, 'fa_epicenter_pos', 'Epicenter')
            _idprop(box, settings, 'fa_epicenter_box', 'Epicenter Box')
            box.separator(); box.label(text='Orientation')
            _pair(box, settings, 'yaw', 'Yaw'); _pair(box, settings, 'pitch', 'Pitch'); _pair(box, settings, 'roll', 'Roll')
        else:
            head=box.row(align=True); head.label(text='Instance / External Renderer')
            op=head.operator('wot_vfx.focus_part', text='Open Shading Inputs', icon='NODE_MATERIAL'); op.object_name=instance.name; op.editor='SHADER'
            box.prop(instance, 'location', text='Instance Position')

            rb=box.box(); rb.label(text='Renderer / Orientation', icon='ORIENTATION_VIEW')
            kind_override=str(instance.get('wot_renderer_kind','AUTO') or 'AUTO').upper()
            orient_override=str(instance.get('wot_renderer_orientation_mode','AUTO') or 'AUTO').upper()
            resolved_spec=None
            try:
                from .runtime import get_system_for_object
                from .renderer import from_blender
                _sys=get_system_for_object(instance)
                if _sys is not None:
                    resolved_spec=from_blender(_sys,_sys.render_spec)
            except Exception:
                resolved_spec=None
            resolved_kind=(str(resolved_spec.renderer_kind).upper() if resolved_spec is not None else (kind_override if kind_override!='AUTO' else 'SPRITE'))
            resolved_orient=(str(resolved_spec.orientation).upper() if resolved_spec is not None else (orient_override if orient_override!='AUTO' else 'CAMERA'))

            row=rb.row(align=True)
            op=row.operator('wot_vfx.set_renderer_kind', text='Use Source / Auto', icon='LOOP_BACK', depress=False); op.kind='AUTO'
            row=rb.row(align=True)
            for key,label in [('SPRITE','Sprite'),('MESH','Mesh'),('VISUAL','Visual'),('AMP','Amp')]:
                op=row.operator('wot_vfx.set_renderer_kind', text=label, depress=(resolved_kind==key)); op.kind=key
            row=rb.row(align=True)
            for key,label in [('TRAIL','Trail'),('BLUR','Blur'),('DISTORTION','Distort')]:
                op=row.operator('wot_vfx.set_renderer_kind', text=label, depress=(resolved_kind==key)); op.kind=key

            row=rb.row(align=True)
            op=row.operator('wot_vfx.set_orientation_mode', text='Use Source / Auto', icon='LOOP_BACK', depress=False); op.mode='AUTO'
            row=rb.row(align=True)
            for key,label in [('CAMERA','Camera'),('HORIZONTAL','Horizontal'),('DIRECTIONAL','Directional')]:
                op=row.operator('wot_vfx.set_orientation_mode', text=label, depress=(resolved_orient==key)); op.mode=key
            row=rb.row(align=True)
            for key,label in [('SPEED','Speed'),('FIXED','Fixed YPR')]:
                op=row.operator('wot_vfx.set_orientation_mode', text=label, depress=(resolved_orient==key)); op.mode=key
            _renderer_prop(rb, instance, 'particle.ui_particle_Type', 'Particle Type')
            _idprop(rb, instance, 'Ex_Filename', 'External Renderer Asset')
            _idprop(rb, instance, 'ps_element_not_render', 'Physics Only / Do Not Render')
            _idprop(rb, instance, 'ps_element_r_type_shader', 'Shader Renderer Path')
            _idprop(rb, instance, 'ps_element_r_type_dx', 'DX Renderer Path')
            _idprop(rb, instance, 'ps_particle_horizont', 'Horizontal')
            _idprop(rb, instance, 'ps_element_directional', 'Directional')
            _idprop(rb, instance, 'ps_element_speed_oriented', 'Speed Oriented')
            _idprop(rb, instance, 'ps_particle_use_direction_for_angle', 'Direction Controls Angle')
            _renderer_prop(rb, instance, 'particle.f_dir_length', 'Velocity Stretch')
            _renderer_prop(rb, instance, 'f_dir_length_max', 'Max Stretch')
            _renderer_prop(rb, instance, 'particle.f_z_offset', 'Render Z Offset')
            _idprop(rb, instance, 'particle_ex.YPR_start', 'YPR Start')
            _idprop(rb, instance, 'particle_ex.YPR_start_spread', 'YPR Spread')

            # Renderer-specific geometry inputs are evaluated by the external
            # runtime. They are intentionally not Geometry Nodes controls.
            effective_kind=resolved_kind
            if effective_kind in {'AMP','TRAIL','BLUR'}:
                gb=rb.box(); gb.label(text=f'{effective_kind.title()} Geometry', icon='CURVE_DATA')
                _renderer_prop(gb,instance,'wot_renderer_line_width','Width')
                if effective_kind in {'TRAIL','BLUR'}:
                    _renderer_prop(gb,instance,'wot_renderer_trail_steps','Steps')
                if effective_kind=='BLUR':
                    _renderer_prop(gb,instance,'wot_renderer_blur_time','Velocity Time')
                if effective_kind=='AMP':
                    _renderer_prop(gb,instance,'wot_renderer_amp_steps','Kink Steps')
                    _renderer_prop(gb,instance,'wot_renderer_amp_variation','Variation')
                    _renderer_prop(gb,instance,'wot_renderer_amp_texture_length','Texture Length')
                    _idprop(gb,instance,'wot_renderer_amp_circular','Circular')
                gb.operator('wot_particle.resimulate', text='Resimulate Renderer History', icon='FILE_REFRESH')
            elif effective_kind in {'MESH','VISUAL'}:
                gb=rb.box(); gb.label(text=f'{effective_kind.title()} Source', icon='MESH_DATA')
                _idprop(gb,instance,'Ex_Filename','WoT Visual Resource')
                _renderer_prop(gb,instance,'wot_renderer_mesh_scale','Particle Mesh Scale')
                _renderer_prop(gb,instance,'wot_renderer_mesh_particle_limit','Preview Particle Limit')
                if 'wot_renderer_asset_status' in instance:
                    gb.label(text=str(instance.get('wot_renderer_asset_status','')), icon='INFO')
                gb.operator('wot_vfx.mesh_source_selected', text='Use Selected Scene Mesh', icon='EYEDROPPER')
            elif effective_kind=='DISTORTION':
                gb=rb.box(); gb.label(text='Distortion / Shimmer', icon='MOD_WAVE')
                _renderer_prop(gb,instance,'wot_renderer_distortion_strength','Strength')
                gb.label(text='External GPU texture shimmer is active.', icon='INFO')
                gb.label(text='True scene refraction needs a bindable viewport color buffer.')

            sb=box.box(); sb.label(text='Shader / Blend', icon='SHADING_RENDERED')
            blend_override=str(instance.get('wot_renderer_blend_mode','AUTO') or 'AUTO').upper()
            resolved_blend=(str(resolved_spec.blend).upper() if resolved_spec is not None else (blend_override if blend_override!='AUTO' else 'ALPHA'))
            row=sb.row(align=True)
            op=row.operator('wot_vfx.set_blend_mode', text='Use Source / Auto', icon='LOOP_BACK', depress=False); op.mode='AUTO'
            row=sb.row(align=True)
            for key,label in [('ALPHA','Alpha'),('ADDITIVE','Add'),('ADDITIVE_ALPHA','Add Alpha')]:
                op=row.operator('wot_vfx.set_blend_mode', text=label, depress=(resolved_blend==key)); op.mode=key
            row=sb.row(align=True)
            for key,label in [('MULTIPLY','Multiply'),('SOLID','Solid')]:
                op=row.operator('wot_vfx.set_blend_mode', text=label, depress=(resolved_blend==key)); op.mode=key
            _idprop(sb, instance, 'particle.ch_fn_Shader', 'WoT Shader')
            _renderer_prop(sb, instance, 'i_RT_shader_num', 'RT Shader #')
            _idprop(sb, instance, 'ps_particle_do_not_blend', 'Do Not Blend')
            _renderer_prop(sb, instance, 'f_solidThreshold', 'Alpha Cutoff')
            _idprop(sb, instance, 'ps_particle_soft', 'Soft Particle')
            _renderer_prop(sb, instance, 'particle_ex.f_soft_factor', 'Soft Factor')
            if bool(instance.get('ps_particle_soft', False)):
                info=sb.box()
                info.label(text='Soft flag preserved for export.', icon='INFO')
                info.label(text='Viewport depth fade is not CPU-read back (FPS-safe).')
            _renderer_prop(sb, instance, 'f_fadeInOffsetFrom', 'Distance Fade From')
            _renderer_prop(sb, instance, 'f_fadeInOffsetTo', 'Distance Fade To')
            _renderer_prop(sb, instance, 'f_slopeFadeCoeff', 'Slope Fade Coeff')

            ab=box.box(); ab.label(text='Texture Atlas', icon='UV')
            _renderer_prop(ab, instance, 'particle.UV_set.left', 'U Left'); _renderer_prop(ab, instance, 'particle.UV_set.right', 'U Right')
            _renderer_prop(ab, instance, 'particle.UV_set.down', 'V Down'); _renderer_prop(ab, instance, 'particle.UV_set.up', 'V Up')
            _renderer_prop(ab, instance, 'particle.i_frame_div_U', 'Columns'); _renderer_prop(ab, instance, 'particle.i_frame_div_V', 'Rows')
            _renderer_prop(ab, instance, 'particle.f_fps', 'Atlas FPS')
            _idprop(ab, instance, 'ps_particle_use_frames', 'Use Frames'); _idprop(ab, instance, 'ps_particle_random_frame', 'Random Frame')
            _idprop(ab, instance, 'ps_particle_stop_on_last_frame', 'Stop On Last Frame')

            lb=box.box(); lb.label(text='External Lighting Inputs', icon='LIGHT_SUN')
            for key,label in [('lighting_params.f_diffuse_light_multiplier','Diffuse'),('lighting_params.f_indirect_light_multiplier','Indirect'),('lighting_params.f_scattered_light_multiplier','Scattered'),('lighting_params.f_constant_scattered_light_ammount','Constant Scatter'),('lighting_params.f_self_illum','Self Illum'),('lighting_params.f_self_shadow_power','Self Shadow Power'),('lighting_params.f_halo_alpha_threshold','Halo Alpha Threshold'),('lighting_params.f_halo_multiplier','Halo Multiplier'),('lighting_params.f_halo_shadow_power','Halo Shadow Power'),('lighting_params.f_halo_fade_power','Halo Fade Power'),('lighting_params.f_normal_generation_offset','Normal Generation Offset'),('lighting_params.f_tessellation_factor','Tessellation Factor'),('particle_ex.deffered_color_mult','Deferred Color Mult')]:
                _renderer_prop(lb, instance, key, label)

            images = _all_images(instance)
            if not images:
                box.label(text='No image texture nodes found.', icon='INFO')
            for image in images:
                ib = box.box(); row=ib.row(align=True)
                op=row.operator('wot_vfx.texture_toggle', text='', icon='CHECKBOX_HLT' if image.get('wot_vfx_export_texture', False) else 'CHECKBOX_DEHLT'); op.image_name=image.name
                row.label(text=image.name, icon='IMAGE_DATA')
                try: row.label(text=os.path.basename(bpy.path.abspath(image.filepath or '')))
                except Exception: pass
                if image.get('wot_vfx_export_texture', False):
                    # All editor properties are initialized by the texture
                    # toggle operator.  draw() stays strictly read-only.
                    if 'wot_vfx_texture_auto_path' in image:
                        _idprop(ib, image, 'wot_vfx_texture_auto_path', 'Automatic export location')
                    if not bool(image.get('wot_vfx_texture_auto_path', True)):
                        if 'wot_vfx_texture_export_path' in image:
                            _idprop(ib, image, 'wot_vfx_texture_export_path', 'Export path')
                        else:
                            ib.label(text='Toggle texture export off/on once to initialize path.', icon='INFO')
                    src_ext=os.path.splitext(bpy.path.abspath(image.filepath or ''))[1].lower()
                    if src_ext != '.dds' and 'wot_vfx_texture_format' in image:
                        _idprop(ib, image, 'wot_vfx_texture_format', 'DDS export format')


class VIEW3D_PT_wot_particle_environment(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'WoT VFX'
    bl_label = 'Global VFX Environment'
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 1000
    def draw(self, context):
        layout = self.layout
        wind = bpy.data.objects.get('Global_Wind_Emitter')
        cam = context.scene.camera
        box=layout.box(); box.label(text='Camera', icon='CAMERA_DATA'); box.prop(context.scene,'camera',text='')
        if cam:
            box.prop(cam,'location',text='Position'); box.prop(cam,'rotation_euler',text='Rotation')
        box=layout.box(); box.label(text='Wind', icon='FORCE_WIND')
        if wind:
            box.prop(wind,'rotation_euler',text='Direction'); _idprop(box,wind,'wot_wind_strength','Strength'); _idprop(box,wind,'wot_wind_variation','Variation')
        else: box.label(text='Global_Wind_Emitter not found.')
        box=layout.box(); box.label(text='Collision Preview', icon='MOD_PHYSICS')
        row=box.row(align=True); row.operator('wot_particle.collision_add_selected', text='Add Selected'); row.operator('wot_particle.collision_rebuild', text='Rebuild BVH')


def _distance_override_update(scene, context):
    # Negative override may approach the current distance but never make the
    # effective LOD distance negative. Clamp against the selected EFF sample.
    try:
        from . import runtime
        eff = _eff_root(context.active_object)
        systems = [s for s in runtime._SYSTEMS.values() if eff is None or _eff_root(s.emitter_obj) == eff]
        if systems:
            d = runtime._camera_distance(scene, systems[0].emitter_obj)
            minimum = -max(0.0, d - 0.001)
            if scene.wot_vfx_lod_distance_override < minimum:
                scene.wot_vfx_lod_distance_override = minimum
    except Exception: pass
    _sync_now(context)


def _quality_update(scene, context):
    _sync_now(context)


_CLASSES = [
    WOTPARTICLE_OT_resimulate, WOTPARTICLE_OT_collision_add_selected,
    WOTPARTICLE_OT_collision_rebuild, WOTPARTICLE_OT_set_emitter_shape,
    WOTVFX_OT_set_content, WOTVFX_OT_set_vfx_file, WOTVFX_OT_select_effect,
    WOTVFX_OT_toggle_effect, WOTVFX_OT_set_editor_tab, WOTVFX_OT_focus_part,
    WOTVFX_OT_set_orientation_mode, WOTVFX_OT_set_renderer_kind, WOTVFX_OT_mesh_source_selected,
    WOTVFX_OT_set_blend_mode, WOTVFX_OT_texture_toggle, VIEW3D_PT_wot_vfx_editor,
    VIEW3D_PT_wot_particle_environment,
]


def register():
    bpy.types.Scene.wot_vfx_lod_distance_override = bpy.props.FloatProperty(
        name='Global LOD Distance Override', description='Additive preview-only LOD distance; does not move the camera or affect Z-buffer/billboarding',
        default=0.0, min=-10000.0, max=10000.0, soft_min=-1000.0, soft_max=10000.0, update=_distance_override_update)
    bpy.types.Scene.wot_vfx_quality_override = bpy.props.EnumProperty(
        name='VFX Quality', items=[('AUTO','Auto / Source','Use source quality behavior'),('LOW','Low','Preview low-quality masks'),('MEDIUM','Medium','Preview medium-quality masks'),('HIGH','High','Preview high-quality masks'),('ULTRA','Ultra','Preview maximum-quality masks')], default='AUTO', update=_quality_update)
    for cls in _CLASSES:
        try: bpy.utils.register_class(cls)
        except Exception: pass


def unregister():
    for cls in reversed(_CLASSES):
        try: bpy.utils.unregister_class(cls)
        except Exception: pass
    for name in ('wot_vfx_lod_distance_override','wot_vfx_quality_override'):
        try: delattr(bpy.types.Scene, name)
        except Exception: pass
