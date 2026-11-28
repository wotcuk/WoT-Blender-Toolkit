# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass, replace
import math
import os
import numpy as np


def _txt(node, tag, default=""):
    try:
        v = node.findtext(tag)
        return v.strip() if v and v.strip() else default
    except Exception:
        return default


def _f(node, tag, default=0.0):
    try:
        return float(_txt(node, tag, str(default)))
    except Exception:
        return float(default)


def _i(node, tag, default=0):
    try:
        return int(float(_txt(node, tag, str(default))))
    except Exception:
        return int(default)


def _flag(node, container, name, default=False):
    try:
        c = node.find(container)
        if c is None:
            return default
        v = c.findtext(name)
        return str(v or "").strip().lower() in {"1", "true", "yes", "on"}
    except Exception:
        return default


def _color_curve(node):
    c = node.find("tl_Color_key")
    if c is None:
        return ()
    times, vals = [], []
    for ch in c:
        if ch.tag == "time" and ch.text:
            try:
                times.append(float(ch.text.strip()))
            except Exception:
                pass
        elif ch.tag == "value_RGBA" and ch.text:
            try:
                p = [float(x) for x in ch.text.split()]
                if len(p) >= 4:
                    vals.append((p[0] / 255.0, p[1] / 255.0, p[2] / 255.0, p[3]))
            except Exception:
                pass
    n = min(len(times), len(vals))
    return tuple(sorted((float(times[k]), tuple(float(x) for x in vals[k])) for k in range(n)))


def _scalar_curve(node, tag):
    c = node.find(tag)
    if c is None:
        return ()
    times, vals = [], []
    for ch in c:
        if ch.tag == "time" and ch.text:
            try:
                times.append(float(ch.text.strip()))
            except Exception:
                pass
        elif ch.tag == "value" and ch.text:
            try:
                vals.append(float(ch.text.strip()))
            except Exception:
                pass
    n = min(len(times), len(vals))
    return tuple(sorted((float(times[k]), float(vals[k])) for k in range(n)))


def _v3_text(text, default=(0.0, 0.0, 0.0)):
    try:
        p = [float(x) for x in str(text or "").split()]
        if len(p) >= 3:
            # WoT is Y-up; Blender is Z-up.
            return (p[0], p[2], p[1])
    except Exception:
        pass
    return tuple(default)


@dataclass(frozen=True)
class RendererSpec:
    renderer_kind: str = "SPRITE"
    renderer_kind_override: str = "AUTO"
    type_label: str = "Sprites"
    orientation: str = "CAMERA"
    orientation_override: str = "AUTO"
    blend: str = "ALPHA"
    blend_override: str = "AUTO"
    texture_path: str = ""
    shader_path: str = ""
    rt_shader_num: int = -1
    particle_type: int = 0
    external_filename: str = ""
    renderer_shader_path: bool = False
    renderer_dx_path: bool = False
    not_render: bool = False
    uv_rect: tuple = (0.0, 0.0, 1.0, 1.0)  # left, down, right, up
    frame_div_u: int = 1
    frame_div_v: int = 1
    fps: float = 0.0
    use_frames: bool = False
    random_frame: bool = False
    stop_on_last_frame: bool = False
    do_not_blend: bool = False
    soft_particle: bool = False
    horizontal: bool = False
    directional: bool = False
    speed_oriented: bool = False
    use_direction_for_angle: bool = False
    dir_length: float = 0.0
    dir_length_max: float = 0.0
    z_offset: float = 0.0
    solid_threshold: float = 0.0
    soft_factor: float = 0.0
    deferred_color_mult: float = 1.0
    self_illum: float = 0.0
    diffuse_light: float = 0.0
    indirect_light: float = 0.0
    scattered_light: float = 0.0
    constant_scattered: float = 0.0
    self_shadow_power: float = 0.0
    halo_alpha_threshold: float = 0.0
    halo_multiplier: float = 0.0
    halo_shadow_power: float = 0.0
    halo_fade_power: float = 0.0
    normal_generation_offset: float = 0.0
    tessellation_factor: float = 0.0
    fade_in_from: float = 0.0
    fade_in_to: float = 0.0
    slope_fade_coeff: float = 0.0
    length_depends_on_size: bool = False
    color_curve: tuple = ()
    color_op_curve: tuple = ()
    ypr_start: tuple = (0.0, 0.0, 0.0)
    ypr_spread: tuple = (0.0, 0.0, 0.0)
    sort_type: int = 0
    line_width: float = 0.10
    trail_steps: int = 8
    blur_time: float = 0.10
    amp_steps: int = 6
    amp_variation: float = 0.15
    amp_texture_length: float = 1.0
    amp_circular: bool = False
    mesh_scale: float = 1.0
    mesh_particle_limit: int = 4096
    distortion_strength: float = 0.02


def _auto_renderer_kind(type_label, shader_path, external_filename):
    t = str(type_label or "").strip().lower()
    s = str(shader_path or "").strip().lower()
    ex = str(external_filename or "").strip().lower()
    if "trail" in t:
        return "TRAIL"
    if "blur" in t:
        return "BLUR"
    if "amp" in t:
        return "AMP"
    if "visual" in t:
        return "VISUAL"
    if "mesh" in t or ex.endswith((".visual", ".visual_processed", ".model")):
        return "MESH"
    if "distortion" in t or "shimmer" in t or "shimmer" in s:
        return "DISTORTION"
    return "SPRITE"


def _auto_orientation(horizontal, directional, speed_oriented, use_direction_for_angle):
    if horizontal:
        return "HORIZONTAL"
    if speed_oriented:
        return "SPEED"
    if directional or use_direction_for_angle:
        return "DIRECTIONAL"
    return "CAMERA"


def _auto_blend(shader_path, rt_shader_num, do_not_blend):
    if do_not_blend:
        return "SOLID"
    s = str(shader_path or "").lower()
    if "ps_solid" in s or "solid" in os.path.basename(s):
        return "SOLID"
    if "addalpha" in s or "add_alpha" in s or "additivealpha" in s:
        return "ADDITIVE_ALPHA"
    if "add" in s or "glow" in s or "flare" in s:
        return "ADDITIVE"
    if "multiply" in s or "modulate" in s:
        return "MULTIPLY"
    # i_RT_shader_num mappings are game-build specific. Preserve the number,
    # but do not invent a hard mapping when the shader path does not identify it.
    return "ALPHA"


def from_xml(emitter_node) -> RendererSpec:
    horizontal = _flag(emitter_node, "particle.dw_mode", "ps_particle_horizont", False)
    directional = _flag(emitter_node, "particle.dw_mode", "ps_element_directional", False)
    speed_oriented = _flag(emitter_node, "particle.dw_mode", "ps_element_speed_oriented", False)
    use_direction_for_angle = _flag(emitter_node, "particle.dw_mode", "ps_particle_use_direction_for_angle", False)
    do_not_blend = _flag(emitter_node, "particle.dw_mode", "ps_particle_do_not_blend", False)
    shader_path = _txt(emitter_node, "particle.ch_fn_Shader", "")
    type_label = _txt(emitter_node, "type", "Sprites")
    external_filename = _txt(emitter_node, "Ex_Filename", "")
    renderer_kind = _auto_renderer_kind(type_label, shader_path, external_filename)
    rt = _i(emitter_node, "i_RT_shader_num", -1)
    auto_orientation = _auto_orientation(horizontal, directional, speed_oriented, use_direction_for_angle)
    if auto_orientation == "CAMERA" and "directional" in type_label.lower():
        auto_orientation = "DIRECTIONAL"
    if renderer_kind in {"MESH", "VISUAL"} and auto_orientation == "CAMERA":
        auto_orientation = "FIXED"
    return RendererSpec(
        renderer_kind=renderer_kind,
        type_label=type_label,
        orientation=auto_orientation,
        blend=_auto_blend(shader_path, rt, do_not_blend),
        texture_path=_txt(emitter_node, "particle.ch_fn_texture", ""),
        shader_path=shader_path,
        rt_shader_num=rt,
        particle_type=_i(emitter_node, "particle.ui_particle_Type", 0),
        external_filename=external_filename,
        renderer_shader_path=_flag(emitter_node, "dw_mode", "ps_element_r_type_shader", False),
        renderer_dx_path=_flag(emitter_node, "dw_mode", "ps_element_r_type_dx", False),
        not_render=_flag(emitter_node, "dw_mode", "ps_element_not_render", False),
        uv_rect=(
            _f(emitter_node, "particle.UV_set.left", 0.0),
            _f(emitter_node, "particle.UV_set.down", 0.0),
            _f(emitter_node, "particle.UV_set.right", 1.0),
            _f(emitter_node, "particle.UV_set.up", 1.0),
        ),
        frame_div_u=max(1, abs(_i(emitter_node, "particle.i_frame_div_U", 1))),
        frame_div_v=max(1, abs(_i(emitter_node, "particle.i_frame_div_V", 1))),
        fps=max(0.0, _f(emitter_node, "particle.f_fps", 0.0)),
        use_frames=_flag(emitter_node, "particle.dw_mode", "ps_particle_use_frames", False),
        random_frame=_flag(emitter_node, "particle.dw_mode", "ps_particle_random_frame", False),
        stop_on_last_frame=_flag(emitter_node, "particle.dw_mode", "ps_particle_stop_on_last_frame", False),
        do_not_blend=do_not_blend,
        soft_particle=_flag(emitter_node, "particle.dw_mode", "ps_particle_soft", False),
        horizontal=horizontal,
        directional=directional,
        speed_oriented=speed_oriented,
        use_direction_for_angle=use_direction_for_angle,
        dir_length=_f(emitter_node, "particle.f_dir_length", 0.0),
        dir_length_max=max(0.0, _f(emitter_node, "f_dir_length_max", 0.0)),
        z_offset=_f(emitter_node, "particle.f_z_offset", 0.0),
        solid_threshold=max(0.0, min(1.0, _f(emitter_node, "f_solidThreshold", 0.0))),
        soft_factor=max(0.0, _f(emitter_node, "particle_ex.f_soft_factor", 0.0)),
        deferred_color_mult=_f(emitter_node, "particle_ex.deffered_color_mult", 1.0),
        self_illum=_f(emitter_node, "lighting_params.f_self_illum", 0.0),
        diffuse_light=_f(emitter_node, "lighting_params.f_diffuse_light_multiplier", 0.0),
        indirect_light=_f(emitter_node, "lighting_params.f_indirect_light_multiplier", 0.0),
        scattered_light=_f(emitter_node, "lighting_params.f_scattered_light_multiplier", 0.0),
        constant_scattered=_f(emitter_node, "lighting_params.f_constant_scattered_light_ammount", 0.0),
        self_shadow_power=_f(emitter_node, "lighting_params.f_self_shadow_power", 0.0),
        halo_alpha_threshold=_f(emitter_node, "lighting_params.f_halo_alpha_threshold", 0.0),
        halo_multiplier=_f(emitter_node, "lighting_params.f_halo_multiplier", 0.0),
        halo_shadow_power=_f(emitter_node, "lighting_params.f_halo_shadow_power", 0.0),
        halo_fade_power=_f(emitter_node, "lighting_params.f_halo_fade_power", 0.0),
        normal_generation_offset=_f(emitter_node, "lighting_params.f_normal_generation_offset", 0.0),
        tessellation_factor=_f(emitter_node, "lighting_params.f_tessellation_factor", 0.0),
        fade_in_from=_f(emitter_node, "f_fadeInOffsetFrom", 0.0),
        fade_in_to=_f(emitter_node, "f_fadeInOffsetTo", 0.0),
        slope_fade_coeff=_f(emitter_node, "f_slopeFadeCoeff", 0.0),
        length_depends_on_size=_flag(emitter_node, "dw_ext_mode", "ps_emitter_ext_mode_length_depends_on_size", False),
        color_curve=_color_curve(emitter_node),
        color_op_curve=_scalar_curve(emitter_node, "tl_color_op_key"),
        ypr_start=_v3_text(_txt(emitter_node, "particle_ex.YPR_start", "")),
        ypr_spread=_v3_text(_txt(emitter_node, "particle_ex.YPR_start_spread", "")),
        sort_type=_i(emitter_node, "m_sortType", 0),
    )


RENDER_FLOAT_KEYS = (
    "particle.UV_set.left", "particle.UV_set.down", "particle.UV_set.right", "particle.UV_set.up",
    "particle.f_fps", "particle.f_dir_length", "particle.f_z_offset", "f_dir_length_max", "f_solidThreshold",
    "particle_ex.f_soft_factor", "particle_ex.deffered_color_mult",
    "lighting_params.f_diffuse_light_multiplier", "lighting_params.f_indirect_light_multiplier",
    "lighting_params.f_scattered_light_multiplier", "lighting_params.f_constant_scattered_light_ammount",
    "lighting_params.f_self_illum", "lighting_params.f_self_shadow_power",
    "lighting_params.f_halo_alpha_threshold", "lighting_params.f_halo_multiplier",
    "lighting_params.f_halo_shadow_power", "lighting_params.f_halo_fade_power",
    "lighting_params.f_normal_generation_offset", "lighting_params.f_tessellation_factor",
    "f_fadeInOffsetFrom", "f_fadeInOffsetTo", "f_slopeFadeCoeff",
)
RENDER_INT_KEYS = ("particle.i_frame_div_U", "particle.i_frame_div_V", "particle.ui_particle_Type", "i_RT_shader_num", "m_sortType")
RENDER_FLAG_KEYS = (
    "ps_particle_use_frames", "ps_particle_random_frame", "ps_particle_stop_on_last_frame", "ps_particle_do_not_blend",
    "ps_particle_soft", "ps_particle_horizont", "ps_element_directional", "ps_element_speed_oriented",
    "ps_particle_use_direction_for_angle", "ps_emitter_ext_mode_length_depends_on_size",
    "ps_element_r_type_shader", "ps_element_r_type_dx", "ps_element_not_render",
)


def install_editor_state(emitter_node, instance_obj, settings_obj=None):
    """Mirror renderer/shader inputs onto Blender objects; runtime reads these instead of evaluating material/GN."""
    if instance_obj is None:
        return
    spec = from_xml(emitter_node)
    props = {
        "wot_renderer_external": True,
        "wot_renderer_kind": "AUTO",
        "wot_renderer_orientation_mode": "AUTO",
        "wot_renderer_blend_mode": "AUTO",
        "particle.ch_fn_texture": spec.texture_path,
        "particle.ch_fn_Shader": spec.shader_path,
        "particle.ui_particle_Type": spec.particle_type,
        "Ex_Filename": spec.external_filename,
        "ps_element_r_type_shader": spec.renderer_shader_path,
        "ps_element_r_type_dx": spec.renderer_dx_path,
        "ps_element_not_render": spec.not_render,
        "particle.UV_set.left": spec.uv_rect[0], "particle.UV_set.down": spec.uv_rect[1],
        "particle.UV_set.right": spec.uv_rect[2], "particle.UV_set.up": spec.uv_rect[3],
        "particle.i_frame_div_U": spec.frame_div_u, "particle.i_frame_div_V": spec.frame_div_v,
        "particle.f_fps": spec.fps, "particle.f_dir_length": spec.dir_length,
        "particle.f_z_offset": spec.z_offset, "f_dir_length_max": spec.dir_length_max,
        "f_solidThreshold": spec.solid_threshold, "particle_ex.f_soft_factor": spec.soft_factor,
        "particle_ex.deffered_color_mult": spec.deferred_color_mult,
        "lighting_params.f_diffuse_light_multiplier": spec.diffuse_light,
        "lighting_params.f_indirect_light_multiplier": spec.indirect_light,
        "lighting_params.f_scattered_light_multiplier": spec.scattered_light,
        "lighting_params.f_constant_scattered_light_ammount": spec.constant_scattered,
        "lighting_params.f_self_illum": spec.self_illum,
        "lighting_params.f_self_shadow_power": spec.self_shadow_power,
        "lighting_params.f_halo_alpha_threshold": spec.halo_alpha_threshold,
        "lighting_params.f_halo_multiplier": spec.halo_multiplier,
        "lighting_params.f_halo_shadow_power": spec.halo_shadow_power,
        "lighting_params.f_halo_fade_power": spec.halo_fade_power,
        "lighting_params.f_normal_generation_offset": spec.normal_generation_offset,
        "lighting_params.f_tessellation_factor": spec.tessellation_factor,
        "f_fadeInOffsetFrom": spec.fade_in_from, "f_fadeInOffsetTo": spec.fade_in_to,
        "f_slopeFadeCoeff": spec.slope_fade_coeff,
        "i_RT_shader_num": spec.rt_shader_num, "m_sortType": spec.sort_type,
        "ps_particle_use_frames": spec.use_frames, "ps_particle_random_frame": spec.random_frame,
        "ps_particle_stop_on_last_frame": spec.stop_on_last_frame, "ps_particle_do_not_blend": spec.do_not_blend,
        "ps_particle_soft": spec.soft_particle, "ps_particle_horizont": spec.horizontal,
        "ps_element_directional": spec.directional, "ps_element_speed_oriented": spec.speed_oriented,
        "ps_particle_use_direction_for_angle": spec.use_direction_for_angle,
        "ps_emitter_ext_mode_length_depends_on_size": spec.length_depends_on_size,
        "particle_ex.YPR_start": spec.ypr_start,
        "particle_ex.YPR_start_spread": spec.ypr_spread,
        # The modern VFXBIN decoder does not yet expose the old BigWorld
        # renderer-only width/step/time block.  Keep these as preview inputs in
        # Blender so the external runtime can still reproduce Amp/Trail/Blur
        # behavior without inventing export fields.
        "wot_renderer_line_width": spec.line_width,
        "wot_renderer_trail_steps": spec.trail_steps,
        "wot_renderer_blur_time": spec.blur_time,
        "wot_renderer_amp_steps": spec.amp_steps,
        "wot_renderer_amp_variation": spec.amp_variation,
        "wot_renderer_amp_texture_length": spec.amp_texture_length,
        "wot_renderer_amp_circular": spec.amp_circular,
        "wot_renderer_mesh_scale": spec.mesh_scale,
        "wot_renderer_mesh_particle_limit": spec.mesh_particle_limit,
        "wot_renderer_distortion_strength": spec.distortion_strength,
    }
    for k, v in props.items():
        try:
            instance_obj[k] = v
        except Exception:
            pass

    # Mirror numeric renderer values into the disconnected Shading control
    # group. The external runtime reads these sockets directly, so editing in
    # Shading and editing through the N-panel are the same input surface.
    try:
        if instance_obj.type == 'MESH' and instance_obj.data.materials:
            mat=instance_obj.data.materials[0]
            node=mat.node_tree.nodes.get('VFX External Renderer Inputs') if mat and mat.use_nodes else None
            if node is not None:
                for k in _EXTERNAL_SHADING_KEYS:
                    if k in props:
                        sock=node.inputs.get(k)
                        if sock is not None and hasattr(sock,'default_value'):
                            try: sock.default_value=float(props[k])
                            except Exception: pass
    except Exception:
        pass
    # Keep flag compatibility with the physics/settings object and old exporter.
    if settings_obj is not None:
        for k in RENDER_FLAG_KEYS:
            try:
                settings_obj[k] = props[k]
            except Exception:
                pass


def _prop(obj, key, default):
    if obj is None:
        return default
    try:
        return obj.get(key, default)
    except Exception:
        return default


def _curve_from_material(instance_obj, name, fallback):
    try:
        if instance_obj is None or not instance_obj.data.materials:
            return fallback
        mat = instance_obj.data.materials[0]
        if not mat or not mat.use_nodes:
            return fallback
        node = mat.node_tree.nodes.get(name)
        if node is None or not hasattr(node, "mapping"):
            return fallback
        pts = node.mapping.curves[0].points
        out = tuple((float(p.location[0]), float(p.location[1])) for p in pts)
        return out or fallback
    except Exception:
        return fallback


def _rgba_curve_from_material(instance_obj, fallback):
    names = ("R Curve", "G Curve", "B Curve", "Alpha Curve")
    curves = [_curve_from_material(instance_obj, n, ()) for n in names]
    if not all(curves):
        return fallback
    # Nodes imported from the source share the same x coordinates. If users edit
    # them differently, merge all x positions and evaluate each curve there.
    xs = sorted(set(x for c in curves for x, _ in c))
    if not xs:
        return fallback
    def eval_curve(c, x):
        if x <= c[0][0]: return c[0][1]
        if x >= c[-1][0]: return c[-1][1]
        for j in range(1, len(c)):
            if x <= c[j][0]:
                x0,y0=c[j-1]; x1,y1=c[j]
                return y1 if abs(x1-x0)<1e-9 else y0+(y1-y0)*(x-x0)/(x1-x0)
        return c[-1][1]
    return tuple((x, tuple(eval_curve(c, x) for c in curves)) for x in xs)



_EXTERNAL_SHADING_KEYS = {
    "particle.ui_particle_Type", "i_RT_shader_num",
    "particle.f_dir_length", "f_dir_length_max", "particle.f_z_offset",
    "f_solidThreshold", "particle_ex.f_soft_factor", "particle_ex.deffered_color_mult",
    "f_fadeInOffsetFrom", "f_fadeInOffsetTo", "f_slopeFadeCoeff",
    "wot_renderer_line_width", "wot_renderer_trail_steps", "wot_renderer_blur_time",
    "wot_renderer_amp_steps", "wot_renderer_amp_variation", "wot_renderer_amp_texture_length",
    "wot_renderer_mesh_scale", "wot_renderer_mesh_particle_limit",
    "wot_renderer_distortion_strength",
}

def _material_socket_value(instance_obj, node_name, aliases, default):
    try:
        if instance_obj is None or instance_obj.type != 'MESH' or not instance_obj.data.materials:
            return default
        mat=instance_obj.data.materials[0]
        if not mat or not mat.use_nodes:
            return default
        node=mat.node_tree.nodes.get(node_name)
        if node is None:
            return default
        for alias in aliases:
            sock=node.inputs.get(alias)
            if sock is not None and hasattr(sock,'default_value'):
                v=sock.default_value
                try: return float(v)
                except Exception: return v
    except Exception:
        pass
    return default

def _shader_input(instance_obj, key, default):
    if key in _EXTERNAL_SHADING_KEYS:
        try:
            if instance_obj is not None and instance_obj.type=='MESH' and instance_obj.data.materials:
                mat=instance_obj.data.materials[0]
                node=mat.node_tree.nodes.get('VFX External Renderer Inputs') if mat and mat.use_nodes else None
                sock=node.inputs.get(key) if node is not None else None
                if sock is not None and hasattr(sock,'default_value'):
                    return float(sock.default_value)
        except Exception:
            pass
    anim_map={
        'particle.i_frame_div_U':('particle.i_frame_div_U','Cols','Columns'),
        'particle.i_frame_div_V':('particle.i_frame_div_V','Rows'),
        'particle.f_fps':('particle.f_fps','Rate','FPS'),
        'particle.UV_set.left':('particle.UV_set.left','U_Min','U Min'),
        'particle.UV_set.right':('particle.UV_set.right','U_Max','U Max'),
        'particle.UV_set.down':('particle.UV_set.down','V_Min','V Min'),
        'particle.UV_set.up':('particle.UV_set.up','V_Max','V Max'),
    }
    if key in anim_map:
        return _material_socket_value(instance_obj,'VFX_WoT_Animation',anim_map[key],default)
    if key.startswith('lighting_params.'):
        return _material_socket_value(instance_obj,'Lighting calculator',(key,),default)
    return default

def from_blender(system, fallback: RendererSpec) -> RendererSpec:
    iobj = system.instance_obj
    sobj = system.settings_obj
    if iobj is None:
        return fallback
    def pf(k, d):
        try:
            base=_prop(iobj,k,d)
            return float(_shader_input(iobj,k,base) if k in _EXTERNAL_SHADING_KEYS else base)
        except Exception: return float(d)
    def pi(k, d):
        try:
            base=_prop(iobj,k,d)
            return int(round(float(_shader_input(iobj,k,base) if k in _EXTERNAL_SHADING_KEYS else base)))
        except Exception: return int(d)
    def sf(k, d):
        try: return float(_shader_input(iobj, k, _prop(iobj, k, d)))
        except Exception: return float(d)
    def si(k, d):
        try: return int(round(float(_shader_input(iobj, k, _prop(iobj, k, d)))))
        except Exception: return int(d)
    def pb(k, d):
        v = _prop(iobj, k, _prop(sobj, k, d))
        if isinstance(v, str): return v.strip().lower() in {"1","true","yes","on"}
        return bool(v)
    horizontal=pb("ps_particle_horizont", fallback.horizontal)
    directional=pb("ps_element_directional", fallback.directional)
    speed=pb("ps_element_speed_oriented", fallback.speed_oriented)
    use_dir=pb("ps_particle_use_direction_for_angle", fallback.use_direction_for_angle)
    kind_override=str(_prop(iobj,"wot_renderer_kind","AUTO") or "AUTO").upper()
    auto_kind=_auto_renderer_kind(
        str(_prop(sobj,"wot_particle_type_label",fallback.type_label) or fallback.type_label),
        str(_prop(iobj,"particle.ch_fn_Shader",fallback.shader_path) or ""),
        str(_prop(iobj,"Ex_Filename",fallback.external_filename) or ""),
    )
    renderer_kind=auto_kind if kind_override=="AUTO" else kind_override
    orient_override=str(_prop(iobj,"wot_renderer_orientation_mode","AUTO") or "AUTO").upper()
    auto_orient=_auto_orientation(horizontal,directional,speed,use_dir)
    _type_label=str(_prop(sobj,"wot_particle_type_label",fallback.type_label) or fallback.type_label)
    if auto_orient=="CAMERA" and "directional" in _type_label.lower(): auto_orient="DIRECTIONAL"
    if renderer_kind in {"MESH","VISUAL"} and auto_orient=="CAMERA": auto_orient="FIXED"
    orientation=auto_orient if orient_override=="AUTO" else orient_override
    shader_path=str(_prop(iobj,"particle.ch_fn_Shader",fallback.shader_path) or "")
    rt=pi("i_RT_shader_num",fallback.rt_shader_num)
    no_blend=pb("ps_particle_do_not_blend",fallback.do_not_blend)
    blend_override=str(_prop(iobj,"wot_renderer_blend_mode","AUTO") or "AUTO").upper()
    blend=_auto_blend(shader_path,rt,no_blend) if blend_override=="AUTO" else blend_override
    try:
        ypr=tuple(float(x) for x in _prop(iobj,"particle_ex.YPR_start",fallback.ypr_start))
        if len(ypr)!=3: ypr=fallback.ypr_start
    except Exception: ypr=fallback.ypr_start
    try:
        yprs=tuple(float(x) for x in _prop(iobj,"particle_ex.YPR_start_spread",fallback.ypr_spread))
        if len(yprs)!=3: yprs=fallback.ypr_spread
    except Exception: yprs=fallback.ypr_spread
    return replace(
        fallback,
        renderer_kind=renderer_kind, renderer_kind_override=kind_override,
        type_label=str(_prop(sobj,"wot_particle_type_label",fallback.type_label) or fallback.type_label),
        orientation=orientation, orientation_override=orient_override,
        blend=blend, blend_override=blend_override,
        texture_path=str(_prop(iobj,"particle.ch_fn_texture",fallback.texture_path) or ""),
        shader_path=shader_path, rt_shader_num=rt,
        particle_type=pi("particle.ui_particle_Type",fallback.particle_type),
        external_filename=str(_prop(iobj,"Ex_Filename",fallback.external_filename) or ""),
        renderer_shader_path=pb("ps_element_r_type_shader",fallback.renderer_shader_path),
        renderer_dx_path=pb("ps_element_r_type_dx",fallback.renderer_dx_path),
        not_render=pb("ps_element_not_render",fallback.not_render),
        uv_rect=(sf("particle.UV_set.left",fallback.uv_rect[0]),sf("particle.UV_set.down",fallback.uv_rect[1]),sf("particle.UV_set.right",fallback.uv_rect[2]),sf("particle.UV_set.up",fallback.uv_rect[3])),
        frame_div_u=max(1,abs(si("particle.i_frame_div_U",fallback.frame_div_u))),
        frame_div_v=max(1,abs(si("particle.i_frame_div_V",fallback.frame_div_v))),
        fps=max(0.0,sf("particle.f_fps",fallback.fps)),
        use_frames=pb("ps_particle_use_frames",fallback.use_frames), random_frame=pb("ps_particle_random_frame",fallback.random_frame),
        stop_on_last_frame=pb("ps_particle_stop_on_last_frame",fallback.stop_on_last_frame), do_not_blend=no_blend,
        soft_particle=pb("ps_particle_soft",fallback.soft_particle), horizontal=horizontal, directional=directional,
        speed_oriented=speed, use_direction_for_angle=use_dir,
        dir_length=pf("particle.f_dir_length",fallback.dir_length), dir_length_max=max(0.0,pf("f_dir_length_max",fallback.dir_length_max)),
        z_offset=pf("particle.f_z_offset",fallback.z_offset), solid_threshold=max(0.0,min(1.0,pf("f_solidThreshold",fallback.solid_threshold))),
        soft_factor=max(0.0,pf("particle_ex.f_soft_factor",fallback.soft_factor)), deferred_color_mult=pf("particle_ex.deffered_color_mult",fallback.deferred_color_mult),
        self_illum=sf("lighting_params.f_self_illum",fallback.self_illum), diffuse_light=sf("lighting_params.f_diffuse_light_multiplier",fallback.diffuse_light),
        indirect_light=sf("lighting_params.f_indirect_light_multiplier",fallback.indirect_light), scattered_light=sf("lighting_params.f_scattered_light_multiplier",fallback.scattered_light),
        constant_scattered=sf("lighting_params.f_constant_scattered_light_ammount",fallback.constant_scattered),
        self_shadow_power=sf("lighting_params.f_self_shadow_power",fallback.self_shadow_power),
        halo_alpha_threshold=sf("lighting_params.f_halo_alpha_threshold",fallback.halo_alpha_threshold),
        halo_multiplier=sf("lighting_params.f_halo_multiplier",fallback.halo_multiplier),
        halo_shadow_power=sf("lighting_params.f_halo_shadow_power",fallback.halo_shadow_power),
        halo_fade_power=sf("lighting_params.f_halo_fade_power",fallback.halo_fade_power),
        normal_generation_offset=sf("lighting_params.f_normal_generation_offset",fallback.normal_generation_offset),
        tessellation_factor=sf("lighting_params.f_tessellation_factor",fallback.tessellation_factor),
        fade_in_from=pf("f_fadeInOffsetFrom",fallback.fade_in_from), fade_in_to=pf("f_fadeInOffsetTo",fallback.fade_in_to),
        slope_fade_coeff=pf("f_slopeFadeCoeff",fallback.slope_fade_coeff),
        length_depends_on_size=pb("ps_emitter_ext_mode_length_depends_on_size",fallback.length_depends_on_size),
        color_curve=_rgba_curve_from_material(iobj,fallback.color_curve), color_op_curve=_curve_from_material(iobj,"tl_color_op_key",fallback.color_op_curve),
        ypr_start=ypr, ypr_spread=yprs, sort_type=pi("m_sortType",fallback.sort_type),
        line_width=max(0.0001,pf("wot_renderer_line_width",fallback.line_width)),
        trail_steps=max(1,min(32,pi("wot_renderer_trail_steps",fallback.trail_steps))),
        blur_time=max(0.0,pf("wot_renderer_blur_time",fallback.blur_time)),
        amp_steps=max(1,min(32,pi("wot_renderer_amp_steps",fallback.amp_steps))),
        amp_variation=max(0.0,pf("wot_renderer_amp_variation",fallback.amp_variation)),
        amp_texture_length=max(0.001,pf("wot_renderer_amp_texture_length",fallback.amp_texture_length)),
        amp_circular=pb("wot_renderer_amp_circular",fallback.amp_circular),
        mesh_scale=max(0.0001,pf("wot_renderer_mesh_scale",fallback.mesh_scale)),
        mesh_particle_limit=max(1,min(50000,pi("wot_renderer_mesh_particle_limit",fallback.mesh_particle_limit))),
        distortion_strength=max(0.0,pf("wot_renderer_distortion_strength",fallback.distortion_strength)),
    )


def _interp_scalar(curve, x, default=1.0):
    if not curve:
        return np.full(len(x), default, np.float32)
    xp=np.asarray([p[0] for p in curve],np.float32); fp=np.asarray([p[1] for p in curve],np.float32)
    return np.interp(x,xp,fp).astype(np.float32)


def _interp_color(curve, x):
    if not curve:
        return np.ones((len(x),4),np.float32)
    xp=np.asarray([p[0] for p in curve],np.float32)
    out=np.empty((len(x),4),np.float32)
    for c in range(4):
        fp=np.asarray([p[1][c] for p in curve],np.float32)
        out[:,c]=np.interp(x,xp,fp)
    return out


def _normalize_rows(v, fallback=(1.0,0.0,0.0)):
    v=np.asarray(v,np.float32)
    n=np.linalg.norm(v,axis=1)
    out=v.copy(); good=n>1e-8
    if np.any(good): out[good]/=n[good,None]
    if np.any(~good): out[~good]=np.asarray(fallback,np.float32)
    return out


# Mesh/Visual renderer source geometry is decoded once during VFX import.  It
# is intentionally not loaded from inside the viewport draw callback because
# Blender forbids many datablock writes in draw contexts and because model I/O
# is far too expensive for a per-frame code path.
_MESH_ASSET_CACHE = {}
_SPRITE_TEMPLATE_CACHE = {}


def _instance_cache_key(instance_obj):
    try:
        return int(instance_obj.as_pointer())
    except Exception:
        return id(instance_obj)


def _mesh_arrays_from_object(obj):
    try:
        mesh = obj.data
        mesh.calc_loop_triangles()
        tris = mesh.loop_triangles
        if not tris:
            return None
        uv_layer = mesh.uv_layers.active.data if mesh.uv_layers.active else None
        n = len(tris) * 3
        pos = np.empty((n, 3), np.float32)
        uv = np.zeros((n, 2), np.float32)
        normal = np.empty((n, 3), np.float32)
        k = 0
        for tri in tris:
            try:
                fn = np.asarray(tri.normal[:], np.float32)
            except Exception:
                a = np.asarray(mesh.vertices[tri.vertices[0]].co[:], np.float32)
                b = np.asarray(mesh.vertices[tri.vertices[1]].co[:], np.float32)
                c = np.asarray(mesh.vertices[tri.vertices[2]].co[:], np.float32)
                fn = np.cross(b-a, c-a).astype(np.float32)
                ln = float(np.linalg.norm(fn))
                if ln > 1e-8: fn /= ln
            for li, vi in zip(tri.loops, tri.vertices):
                pos[k] = mesh.vertices[vi].co[:]
                normal[k] = fn
                if uv_layer is not None:
                    uv[k] = uv_layer[li].uv[:]
                k += 1
        return pos, uv, normal
    except Exception:
        return None


def _first_material_image(obj):
    try:
        if obj is None or getattr(obj,'type','')!='MESH':
            return None
        for mat in getattr(obj.data,'materials',()):
            if mat is None or not getattr(mat,'use_nodes',False) or mat.node_tree is None:
                continue
            for node in mat.node_tree.nodes:
                if getattr(node,'type','')=='TEX_IMAGE' and getattr(node,'image',None) is not None:
                    return node.image
    except Exception:
        pass
    return None


def _apply_asset_image_to_instance(instance_obj, image):
    if instance_obj is None or image is None:
        return
    try:
        if not instance_obj.data.materials:
            return
        mat=instance_obj.data.materials[0]
        if mat is None or not mat.use_nodes:
            return
        tex=next((n for n in mat.node_tree.nodes if n.type=='TEX_IMAGE'),None)
        if tex is not None and tex.image is None:
            tex.image=image
    except Exception:
        pass


def _visual_texture_candidates(visual_path):
    """Read candidate material textures without instancing/shading the visual."""
    try:
        from ...common.XmlUnpacker import XmlUnpacker
        with open(visual_path,'rb') as fh:
            visual=XmlUnpacker().read(fh)
    except Exception:
        return []
    scored=[]
    order=0
    try:
        groups=visual.findall('renderSet/geometry/primitiveGroup')
    except Exception:
        groups=[]
    for pg in groups:
        try: props=pg.findall('material/property')
        except Exception: props=[]
        for prop in props:
            tex=prop.findtext('Texture')
            if not tex or not tex.strip():
                continue
            path=tex.strip().replace('\\','/').lstrip('/')
            if '.' not in os.path.basename(path):
                path += '.dds'
            name=str(prop.text or '').strip().lower()
            low=path.lower()
            score=0
            if any(k in name for k in ('diffuse','albedo','basecolor','base_color','color map','colour map')):
                score+=100
            if low.endswith('_d.dds') or low.endswith('_am.dds'):
                score+=80
            if any(k in name for k in ('normal','metal','gloss','gmm','mask','distortion','noise')):
                score-=80
            scored.append((score,-order,path)); order+=1
    scored.sort(reverse=True)
    result=[]
    for _score,_ord,path in scored:
        if path not in result:
            result.append(path)
    return result


def _load_visual_asset_image(visual_path, finder):
    if finder is None:
        return None
    try:
        from ..blender_vfx_node_connections import load_vfx_texture_image
    except Exception:
        return None
    base=os.path.dirname(str(visual_path))
    package=getattr(finder,'last_found_pkg',None) or 'particles.pkg'
    for tex_path in _visual_texture_candidates(visual_path):
        try:
            image=load_vfx_texture_image(tex_path,base,finder,context_pkg=package,is_data=False)
            if image is not None:
                return image
        except Exception:
            continue
    return None


def _instance_sprite_template(instance_obj, spec, apply_object_scale=True):
    """Return edited template triangles as local XYZ + normalized source UV.

    Live particles treat Instance.scale as an artistic per-particle template
    scale. Editor preview instead applies the complete matrix_world, so it asks
    for the unscaled mesh to avoid applying object scale twice.
    """
    if instance_obj is None or getattr(instance_obj,'type','')!='MESH':
        return None
    key=_instance_cache_key(instance_obj)
    cached=_SPRITE_TEMPLATE_CACHE.get(key)
    if cached is None:
        arrays=_mesh_arrays_from_object(instance_obj)
        if arrays is None:
            return None
        pos,uv,_normal=arrays
        if len(pos)<3:
            return None
        try:
            base=tuple(float(x) for x in instance_obj.get('wot_billboard_source_uv_rect',spec.uv_rect))
            if len(base)!=4: base=spec.uv_rect
        except Exception:
            base=spec.uv_rect
        u0,v0,u1,v1=[float(x) for x in base]
        du=u1-u0; dv=v1-v0
        if abs(du)<1e-8: du=1.0
        if abs(dv)<1e-8: dv=1.0
        nuv=np.empty_like(uv,dtype=np.float32)
        nuv[:,0]=(uv[:,0]-u0)/du
        nuv[:,1]=(uv[:,1]-v0)/dv
        try: mesh_ptr=int(instance_obj.data.as_pointer())
        except Exception: mesh_ptr=0
        cached=(pos.astype(np.float32,copy=True),nuv,mesh_ptr)
        _SPRITE_TEMPLATE_CACHE[key]=cached
    pos,nuv,_mesh_ptr=cached
    if apply_object_scale:
        try:
            scale=np.asarray(instance_obj.scale[:],dtype=np.float32)
            pos_out=pos*scale[None,:]
        except Exception:
            pos_out=pos
    else:
        pos_out=pos
    return pos_out,nuv


def invalidate_editor_cache(data=None):
    """Invalidate only editor-derived geometry; external WoT mesh assets stay cached."""
    if data is None:
        _SPRITE_TEMPLATE_CACHE.clear()
        return
    try: ptr=int(data.as_pointer())
    except Exception: ptr=0
    if not ptr:
        return
    for key,value in tuple(_SPRITE_TEMPLATE_CACHE.items()):
        try:
            if int(value[2])==ptr:
                _SPRITE_TEMPLATE_CACHE.pop(key,None)
        except Exception:
            _SPRITE_TEMPLATE_CACHE.pop(key,None)


def set_mesh_source_from_object(instance_obj, source_obj):
    """Use an already loaded Blender mesh as the external Mesh/Visual source."""
    if instance_obj is None or source_obj is None or getattr(source_obj, 'type', '') != 'MESH':
        return False
    arrays = _mesh_arrays_from_object(source_obj)
    if arrays is None:
        return False
    _MESH_ASSET_CACHE[_instance_cache_key(instance_obj)] = {
        'asset': 'BLENDER:' + source_obj.name_full,
        'parts': (arrays,),
        'image': _first_material_image(source_obj),
    }
    _apply_asset_image_to_instance(instance_obj,_first_material_image(source_obj))
    try:
        instance_obj['wot_renderer_mesh_source_object'] = source_obj.name_full
        instance_obj['wot_renderer_asset_status'] = 'Ready: ' + source_obj.name_full
    except Exception:
        pass
    return True


def prepare_external_asset(emitter_node, instance_obj, finder=None, dir_path=''):
    """Decode a WoT .visual mesh once for Mesh/Visual particle rendering.

    The normal BigWorld model importer is reused only as an import-time decoder;
    the temporary Blender objects are deleted immediately after their vertex/UV
    data is copied to the external renderer cache.
    """
    if instance_obj is None:
        return False
    spec = from_xml(emitter_node)
    if spec.renderer_kind not in {'MESH', 'VISUAL'} or not spec.external_filename:
        return False
    try:
        instance_obj['wot_renderer_asset_status'] = 'Resolving...'
    except Exception:
        pass
    if finder is None:
        try:
            from ...file_finder import WoTFileFinder
            finder = WoTFileFinder()
        except Exception:
            finder = None
    if finder is None:
        return False

    raw = str(spec.external_filename).replace('\\', '/').strip().lstrip('/')
    low = raw.lower()
    for ext in ('.visual_processed', '.visual', '.model'):
        if low.endswith(ext):
            raw = raw[:-len(ext)]
            break

    pair = None
    for processed in (True, False):
        vex = '.visual_processed' if processed else '.visual'
        pex = '.primitives_processed' if processed else '.primitives'
        vr = raw + vex; pr = raw + pex
        try:
            # Reuse FileFinder's one-package cache directly. A missing particle
            # mesh must not trigger a 100+ package walk during VFX import.
            from ..blender_vfx_node_connections import resolve_vfx_asset_exact
            _pkg = getattr(finder, 'last_found_pkg', None) or 'particles.pkg'
            vpath, _vpkg = resolve_vfx_asset_exact(vr, dir_path, finder, context_pkg=_pkg)
            ppath, _ppkg = resolve_vfx_asset_exact(pr, dir_path, finder, context_pkg=_vpkg or _pkg)
        except Exception:
            vpath = ppath = None
        if vpath and ppath:
            pair = (vpath, ppath)
            break
    if pair is None:
        try:
            instance_obj['wot_renderer_asset_status'] = 'Missing: ' + spec.external_filename
        except Exception:
            pass
        return False

    asset_image=_load_visual_asset_image(pair[0],finder)

    # The finder extracts both files to the same resource-relative temp folder,
    # which is exactly what load_bw_primitive_from_file expects.
    import bpy
    from pathlib import Path
    try:
        from ...import_bw_primitives import load_bw_primitive_from_file
    except Exception:
        return False
    tmp = bpy.data.collections.new('__WOT_VFX_MESH_DECODE__')
    bpy.context.scene.collection.children.link(tmp)
    before = set(bpy.data.objects.keys())
    before_meshes = set(bpy.data.meshes.keys())
    parts = []
    try:
        load_bw_primitive_from_file(tmp, Path(pair[0]), import_empty=False)
        created = [o for o in bpy.data.objects if o.name not in before and o.type == 'MESH']
        for obj in created:
            arr = _mesh_arrays_from_object(obj)
            if arr is not None:
                parts.append(arr)
        if not parts:
            raise RuntimeError('visual contains no renderable triangles')
        _MESH_ASSET_CACHE[_instance_cache_key(instance_obj)] = {
            'asset': spec.external_filename,
            'parts': tuple(parts),
            'image': asset_image,
        }
        _apply_asset_image_to_instance(instance_obj,asset_image)
        try:
            instance_obj['wot_renderer_asset_status'] = f'Ready: {spec.external_filename} ({len(parts)} part)'
        except Exception:
            pass
        return True
    except Exception as exc:
        try:
            instance_obj['wot_renderer_asset_status'] = 'Decode failed: ' + str(exc)[:160]
        except Exception:
            pass
        return False
    finally:
        created = [o for o in bpy.data.objects if o.name not in before]
        for obj in created:
            data = getattr(obj, 'data', None)
            try: bpy.data.objects.remove(obj, do_unlink=True)
            except Exception: pass
            try:
                if data is not None and getattr(data, 'users', 1) == 0 and data.name not in before_meshes:
                    bpy.data.meshes.remove(data)
            except Exception:
                pass
        try: bpy.data.collections.remove(tmp)
        except Exception: pass


def mesh_asset_for_system(system):
    obj = getattr(system, 'instance_obj', None)
    if obj is None:
        return None
    key = _instance_cache_key(obj)
    cached = _MESH_ASSET_CACHE.get(key)
    if cached is not None:
        return cached
    # A user may deliberately point the renderer at an existing scene mesh.
    try:
        name = str(obj.get('wot_renderer_mesh_source_object', '') or '')
        if name:
            import bpy
            src = bpy.data.objects.get(name)
            if src is not None and set_mesh_source_from_object(obj, src):
                return _MESH_ASSET_CACHE.get(key)
    except Exception:
        pass
    return None


def mesh_asset_image_for_system(system):
    asset=mesh_asset_for_system(system)
    return asset.get('image') if asset else None


def _camera_basis(scene, view_matrix=None):
    # Billboard orientation must match the viewport that is actually drawing
    # the packet. Using scene.camera while the user was in User Perspective
    # made camera-facing sprites turn edge-on or face an unrelated preview
    # camera. The runtime passes RegionView3D.view_matrix when available.
    if view_matrix is not None:
        try:
            vm=np.asarray(view_matrix,dtype=np.float64)
            m=np.linalg.inv(vm).astype(np.float32)
            right=m[:3,0]; up=m[:3,1]; forward=-m[:3,2]; pos=m[:3,3]
            right=right/max(np.linalg.norm(right),1e-8)
            up=up/max(np.linalg.norm(up),1e-8)
            forward=forward/max(np.linalg.norm(forward),1e-8)
            return right,up,forward,pos
        except Exception:
            pass
    cam=getattr(scene,"camera",None)
    if cam is None:
        return np.array([1,0,0],np.float32),np.array([0,1,0],np.float32),np.array([0,0,-1],np.float32),np.array([0,0,0],np.float32)
    try:
        m=np.asarray(cam.matrix_world,dtype=np.float32)
        right=m[:3,0]; up=m[:3,1]; forward=-m[:3,2]; pos=m[:3,3]
        right=right/max(np.linalg.norm(right),1e-8); up=up/max(np.linalg.norm(up),1e-8); forward=forward/max(np.linalg.norm(forward),1e-8)
        return right,up,forward,pos
    except Exception:
        return np.array([1,0,0],np.float32),np.array([0,1,0],np.float32),np.array([0,0,-1],np.float32),np.array([0,0,0],np.float32)


def _rotate_screen_axes(right,up,angles):
    ca=np.cos(angles)[:,None]; sa=np.sin(angles)[:,None]
    r=right[None,:]*ca-up[None,:]*sa
    u=right[None,:]*sa+up[None,:]*ca
    return r.astype(np.float32),u.astype(np.float32)


def _fixed_axes(system, idx, angles):
    # Per-particle mesh/YPR orientation without Blender object instancing.
    spec=getattr(system,'current_render_spec',getattr(system,'render_spec',RendererSpec()))
    rot=system.rot_xyz[idx].astype(np.float64).copy()
    try:
        base=np.asarray(spec.ypr_start,dtype=np.float64)[None,:]
        spread=np.asarray(spec.ypr_spread,dtype=np.float64)[None,:]
        serial=system.birth_serial[idx].astype(np.uint64)
        # Deterministic renderer-only random spread; does not consume physics RNG.
        u=np.empty((len(idx),3),np.float64)
        for c,mul in enumerate((0x9E3779B1,0x85EBCA77,0xC2B2AE3D)):
            h=(serial*np.uint64(mul)+np.uint64(0x27D4EB2D*(c+1))) & np.uint64(0xffffffff)
            u[:,c]=h.astype(np.float64)/4294967295.0
        rot += base + (u*2.0-1.0)*spread
    except Exception:
        pass
    rot=np.radians(rot)
    rot[:,2]+=angles
    rx=rot[:,0]; ry=rot[:,1]; rz=rot[:,2]
    cx=np.cos(rx); sx=np.sin(rx); cy=np.cos(ry); sy=np.sin(ry); cz=np.cos(rz); sz=np.sin(rz)
    # Rz * Ry * Rx, only the local X/Y columns are needed.
    r=np.stack((cz*cy,sz*cy,-sy),axis=1).astype(np.float32,copy=False)
    u=np.stack((cz*sy*sx-sz*cx,sz*sy*sx+cz*cx,cy*sx),axis=1).astype(np.float32,copy=False)
    if system.spec.local_particles:
        try:
            m=np.asarray(system.emitter_matrix(),dtype=np.float32)[:3,:3]
            r=r@m.T; u=u@m.T
        except Exception:
            pass
    return _normalize_rows(r),_normalize_rows(u)


def _frame_rects(spec, system, idx):
    left,down,right,up=spec.uv_rect; du=(right-left)/spec.frame_div_u; dv=(up-down)/spec.frame_div_v
    count=max(1,spec.frame_div_u*spec.frame_div_v)
    if not spec.use_frames or count<=1:
        frames=np.zeros(len(idx),np.int32)
    elif spec.random_frame:
        frames=(system.birth_serial[idx].astype(np.uint64)%count).astype(np.int32)
    else:
        elapsed=np.maximum(0.0,system.age[idx]-system.delay[idx])
        frames=np.floor(elapsed*max(spec.fps,0.0)).astype(np.int64)
        if spec.stop_on_last_frame: frames=np.minimum(frames,count-1)
        else: frames=np.mod(frames,count)
        frames=frames.astype(np.int32)
    col=frames%spec.frame_div_u; row=frames//spec.frame_div_u
    u0=left+col*du; u1=u0+du; v0=down+row*dv; v1=v0+dv
    return np.stack((u0,v0,u1,v1),axis=1).astype(np.float32)


def _frame_uvs(spec, system, idx, age_norm):
    rect=_frame_rects(spec,system,idx)
    u0,v0,u1,v1=(rect[:,0],rect[:,1],rect[:,2],rect[:,3])
    # 6 vertices / particle in triangle order.
    uv=np.empty((len(idx),6,2),np.float32)
    uv[:,0,:]=np.stack((u0,v0),axis=1); uv[:,1,:]=np.stack((u1,v0),axis=1); uv[:,2,:]=np.stack((u1,v1),axis=1)
    uv[:,3,:]=np.stack((u0,v0),axis=1); uv[:,4,:]=np.stack((u1,v1),axis=1); uv[:,5,:]=np.stack((u0,v1),axis=1)
    return uv



def _scene_seconds(scene):
    try:
        fps=float(scene.render.fps)/max(float(scene.render.fps_base),1e-8)
        return max(0.0,(float(scene.frame_current)-float(scene.frame_start))/max(fps,1e-8))
    except Exception:
        return 0.0


def _frame_rect_at_time(spec, time_seconds=0.0, serial=0):
    """Single atlas rectangle using exactly the same grid rules as particles."""
    left,down,right,up=[float(x) for x in spec.uv_rect]
    cols=max(1,int(abs(spec.frame_div_u)))
    rows=max(1,int(abs(spec.frame_div_v)))
    count=max(1,cols*rows)
    du=(right-left)/float(cols); dv=(up-down)/float(rows)
    if not spec.use_frames or count<=1:
        frame=0
    elif spec.random_frame:
        frame=int(serial)%count
    else:
        frame=int(math.floor(max(0.0,float(time_seconds))*max(0.0,float(spec.fps))))
        if spec.stop_on_last_frame:
            frame=min(frame,count-1)
        else:
            frame%=count
    col=frame%cols; row=frame//cols
    u0=left+col*du; v0=down+row*dv
    return np.asarray((u0,v0,u0+du,v0+dv),dtype=np.float32)


def _transform_template_points(local_pos, matrix_world):
    p=np.asarray(local_pos,dtype=np.float32)
    if not len(p):
        return p.reshape((-1,3))
    try:
        m=np.asarray(matrix_world,dtype=np.float32)
        return (p@m[:3,:3].T+m[:3,3][None,:]).astype(np.float32,copy=False)
    except Exception:
        return p.astype(np.float32,copy=False)


def _editor_instance_preview_geometry(system, scene):
    """Render the visible Instance template with our external GPU renderer.

    Blender's material is intentionally transparent.  When the user explicitly
    reveals an Instance object, this path draws its mesh + the resolved atlas
    frame using the exact texture/shader data consumed by live particles.  No
    Blender particle objects or material evaluation are involved.
    """
    obj=getattr(system,'instance_obj',None)
    if obj is None or getattr(obj,'type','')!='MESH':
        return None
    try:
        if bool(obj.hide_get()) or bool(getattr(obj,'hide_viewport',False)):
            return None
    except Exception:
        pass
    try:
        spec=from_blender(system,system.render_spec)
    except Exception:
        spec=system.render_spec
    # A physics-only emitter has no source image by design; do not invent one.
    if bool(getattr(spec,'not_render',False)):
        return None

    kind=str(spec.renderer_kind or 'SPRITE').upper()
    out_v=[]; out_uv=[]; out_c=[]
    color=np.ones((4,),dtype=np.float32)

    if kind in {'MESH','VISUAL'}:
        asset=mesh_asset_for_system(system)
        if asset and asset.get('parts'):
            for tpl_pos,tpl_uv,_tpl_n in asset['parts']:
                lp=np.asarray(tpl_pos,dtype=np.float32)*float(spec.mesh_scale)
                out_v.append(_transform_template_points(lp,obj.matrix_world))
                out_uv.append(np.asarray(tpl_uv,dtype=np.float32))
                out_c.append(np.repeat(color[None,:],len(lp),axis=0))
    else:
        tpl=_instance_sprite_template(obj,spec,apply_object_scale=False)
        if tpl is not None:
            lp,nuv=tpl
            rect=_frame_rect_at_time(spec,_scene_seconds(scene),serial=0)
            u0,v0,u1,v1=[float(x) for x in rect]
            uv=np.empty_like(nuv,dtype=np.float32)
            uv[:,0]=u0+nuv[:,0]*(u1-u0)
            uv[:,1]=v0+nuv[:,1]*(v1-v0)
            out_v.append(_transform_template_points(lp,obj.matrix_world))
            out_uv.append(uv)
            out_c.append(np.repeat(color[None,:],len(lp),axis=0))

    if not out_v:
        return None
    return (
        out_v[0] if len(out_v)==1 else np.concatenate(out_v,axis=0),
        out_uv[0] if len(out_uv)==1 else np.concatenate(out_uv,axis=0),
        out_c[0] if len(out_c)==1 else np.concatenate(out_c,axis=0),
        spec,
    )


def make_editor_preview_packets(systems, scene):
    """GPU packets for explicitly revealed Instance templates."""
    try:
        from gpu_extras.batch import batch_for_shader
    except Exception:
        return []
    packets=[]
    for system in systems:
        try:
            geo=_editor_instance_preview_geometry(system,scene)
        except Exception:
            geo=None
        if geo is None:
            continue
        verts,uv,color,spec=geo
        image=image_for_system(system)
        tex=texture_for_image(image)
        if tex is not None:
            try:
                profile=_shader_profile(spec)
                sh=_shader(profile)
                batch=batch_for_shader(sh,'TRIS',{'position':verts,'uv':uv,'color':color})
                packets.append(('TEXTURE',batch,sh,tex,spec))
                continue
            except Exception:
                pass
        try:
            sh=_color_shader()
            batch=batch_for_shader(sh,'TRIS',{'pos':verts,'color':color})
            packets.append(('COLOR',batch,sh,None,spec))
        except Exception:
            pass
    return packets


def _particle_colors(spec, system, idx, norm, pos, cam_pos):
    colors=_interp_color(spec.color_curve,norm)
    cop=_interp_scalar(spec.color_op_curve,norm,1.0)
    colors[:,:3]*=cop[:,None]
    # Renderer lighting stays outside Blender's material evaluator.  These are
    # decoded WoT inputs; until the exact game BRDF is recovered they are used
    # as a stable scalar preview rather than invoking Eevee/Cycles per particle.
    light=max(0.0, spec.self_illum + spec.indirect_light + spec.constant_scattered + 0.5*(spec.diffuse_light+spec.scattered_light) + spec.halo_multiplier)
    # These source terms are not a direct final-light scalar. Treat values above
    # one as authored amplification, but never darken the base texture/curve
    # below its own colour until the exact WoT lighting equation is reproduced.
    if light>1.0: colors[:,:3]*=light
    try:
        cur=system.emitter_obj or system.settings_obj or system.instance_obj; branch=""
        while cur is not None:
            branch=str(cur.get("wot_eff_branch","") or "")
            if branch: break
            cur=cur.parent
        # deffered_color_mult is a game-lighting input, not an opacity/off switch.
        # A large number of source VFX store 0 here; multiplying the whole base
        # colour by zero made otherwise valid deferred sprites disappear. Until
        # the exact WoT deferred-light term is reproduced, zero is neutral and
        # only a positive authored multiplier is applied.
        if branch=="deferred" and float(spec.deferred_color_mult)>1e-6:
            colors[:,:3]*=float(spec.deferred_color_mult)
    except Exception:
        pass
    if abs(spec.fade_in_to-spec.fade_in_from)>1e-6:
        d=np.sqrt(np.sum((pos-cam_pos[None,:])**2,axis=1))
        lo=min(spec.fade_in_from,spec.fade_in_to); hi=max(spec.fade_in_from,spec.fade_in_to)
        fade=np.clip((d-lo)/max(hi-lo,1e-6),0.0,1.0)
        if spec.fade_in_from>spec.fade_in_to: fade=1.0-fade
        colors[:,3]*=fade.astype(np.float32)
    # halo_alpha_threshold belongs to the halo-light contribution. It must not
    # discard the particle's base alpha. The previous approximation used it as
    # a global alpha test and could hide almost every smoke/dust sprite.
    return np.clip(colors,0.0,64.0).astype(np.float32)


def _ribbon_geometry(paths, widths, colors, rects, cam_pos, texture_repeat=1.0):
    """Camera-facing ribbons for Trail/Blur/Amp without Blender curve objects."""
    verts=[]; uvs=[]; rgba=[]
    cam_pos=np.asarray(cam_pos,np.float32)
    for i,path in enumerate(paths):
        p=np.asarray(path,np.float32)
        if len(p)<2: continue
        seg=p[1:]-p[:-1]
        lens=np.linalg.norm(seg,axis=1)
        good=lens>1e-8
        if not np.any(good): continue
        seg_dir=seg/np.maximum(lens[:,None],1e-8)
        mid=(p[1:]+p[:-1])*0.5
        view=cam_pos[None,:]-mid
        view=_normalize_rows(view,fallback=(0,0,1))
        side=np.cross(view,seg_dir)
        side=_normalize_rows(side,fallback=(1,0,0))*float(widths[i])*0.5
        a0=p[:-1]-side; a1=p[:-1]+side; b0=p[1:]-side; b1=p[1:]+side
        v=np.empty((len(seg),6,3),np.float32)
        v[:,0]=a0; v[:,1]=a1; v[:,2]=b1; v[:,3]=a0; v[:,4]=b1; v[:,5]=b0
        u0,v0,u1,v1=[float(x) for x in rects[i]]
        cumulative=np.concatenate(([0.0],np.cumsum(lens,dtype=np.float64)))
        total=max(float(cumulative[-1]),1e-8)
        t=(cumulative/total)*float(texture_repeat)
        # Texture runs along V.  Values beyond the atlas rectangle intentionally
        # repeat only when the source texture's sampler permits it.
        vv0=v0+(v1-v0)*t[:-1]; vv1=v0+(v1-v0)*t[1:]
        q=np.empty((len(seg),6,2),np.float32)
        q[:,0]=np.stack((np.full(len(seg),u0),vv0),axis=1)
        q[:,1]=np.stack((np.full(len(seg),u1),vv0),axis=1)
        q[:,2]=np.stack((np.full(len(seg),u1),vv1),axis=1)
        q[:,3]=q[:,0]; q[:,4]=q[:,2]
        q[:,5]=np.stack((np.full(len(seg),u0),vv1),axis=1)
        c=np.repeat(np.asarray(colors[i],np.float32)[None,None,:],len(seg)*6,axis=1).reshape((len(seg),6,4))
        verts.append(v.reshape((-1,3))); uvs.append(q.reshape((-1,2))); rgba.append(c.reshape((-1,4)))
    if not verts: return None
    return np.concatenate(verts),np.concatenate(uvs),np.concatenate(rgba)


def _build_blur_geometry(system,scene,spec,idx,pos,norm,colors,cam_pos):
    steps=max(2,min(32,int(spec.trail_steps)))
    vel=system.total_velocity(idx,norm)
    if system.spec.local_particles:
        try:
            m=np.asarray(system.emitter_matrix(),dtype=np.float32)[:3,:3]; vel=vel@m.T
        except Exception: pass
    times=np.linspace(float(spec.blur_time),0.0,steps,dtype=np.float32)
    paths=[pos[i][None,:]-vel[i][None,:]*times[:,None] for i in range(len(idx))]
    rects=_frame_rects(spec,system,idx)
    widths=np.maximum(float(spec.line_width),system.render_size[idx]*0.15).astype(np.float32)
    return _ribbon_geometry(paths,widths,colors,rects,cam_pos)


def _build_trail_geometry(system,scene,spec,idx,pos,norm,colors,cam_pos):
    system.ensure_trail_history(spec.trail_steps)
    paths=system.trail_paths(idx,spec.trail_steps)
    rects=_frame_rects(spec,system,idx)
    widths=np.maximum(float(spec.line_width),system.render_size[idx]*0.15).astype(np.float32)
    return _ribbon_geometry(paths,widths,colors,rects,cam_pos)


def _amp_path(origin,end,steps,variation,serial):
    steps=max(1,int(steps)); t=np.linspace(0.0,1.0,steps+2,dtype=np.float32)
    path=origin[None,:]*(1.0-t[:,None])+end[None,:]*t[:,None]
    if steps>0 and variation>0.0:
        d=end-origin; ln=float(np.linalg.norm(d))
        if ln>1e-8:
            dn=d/ln; helper=np.array([0,0,1],np.float32) if abs(float(dn[2]))<0.9 else np.array([1,0,0],np.float32)
            a=np.cross(dn,helper); a/=max(float(np.linalg.norm(a)),1e-8); b=np.cross(dn,a)
            j=np.arange(1,len(t)-1,dtype=np.uint64)
            h=(np.uint64(serial)*np.uint64(0x9E3779B1)+j*np.uint64(0x85EBCA77))&np.uint64(0xffffffff)
            h2=(np.uint64(serial)*np.uint64(0xC2B2AE3D)+j*np.uint64(0x27D4EB2D))&np.uint64(0xffffffff)
            ra=h.astype(np.float64)/4294967295.0*2.0-1.0; rb=h2.astype(np.float64)/4294967295.0*2.0-1.0
            envelope=np.sin(np.pi*t[1:-1])
            path[1:-1]+=(a[None,:]*ra[:,None]+b[None,:]*rb[:,None])*(float(variation)*envelope[:,None])
    return path.astype(np.float32)


def _build_amp_geometry(system,scene,spec,idx,pos,norm,colors,cam_pos):
    try: origin=system.emitter_origin()
    except Exception: origin=np.zeros(3,np.float32)
    paths=[]
    if spec.amp_circular and len(idx)>1:
        order=np.argsort(system.birth_serial[idx]); ordered=pos[order]
        serials=system.birth_serial[idx][order]
        for i in range(len(ordered)):
            paths.append(_amp_path(ordered[i],ordered[(i+1)%len(ordered)],spec.amp_steps,spec.amp_variation,int(serials[i])))
        colors=colors[order]; idx=idx[order]
    else:
        for i,pi in enumerate(idx): paths.append(_amp_path(origin,pos[i],spec.amp_steps,spec.amp_variation,int(system.birth_serial[pi])))
    rects=_frame_rects(spec,system,idx)
    widths=np.full(len(paths),float(spec.line_width),np.float32)
    return _ribbon_geometry(paths,widths,colors,rects,cam_pos,texture_repeat=max(0.001,float(spec.amp_texture_length)))


def _build_mesh_geometry(system,scene,spec,idx,pos,norm,colors,cam_pos):
    asset=mesh_asset_for_system(system)
    if not asset or not asset.get('parts'):
        return None
    limit=min(len(idx),int(spec.mesh_particle_limit))
    if limit<=0: return None
    idx=idx[:limit]; pos=pos[:limit]; colors=colors[:limit]
    angle=np.radians(system.angle[idx]).astype(np.float32)
    rr,uu=_fixed_axes(system,idx,angle); ff=_normalize_rows(np.cross(rr,uu),fallback=(0,0,1))
    scales=(system.render_size[idx]*float(spec.mesh_scale)).astype(np.float32)
    out_v=[]; out_uv=[]; out_c=[]
    for tpl_pos,tpl_uv,_tpl_n in asset['parts']:
        # Expand in bounded particle chunks so a pathological mesh emitter does
        # not create a giant temporary 4-D array in one allocation.
        tv=np.asarray(tpl_pos,np.float32); tuv=np.asarray(tpl_uv,np.float32); nv=len(tv)
        for start in range(0,limit,256):
            end=min(limit,start+256)
            x=tv[:,0][None,:,None]*rr[start:end,None,:]
            y=tv[:,1][None,:,None]*uu[start:end,None,:]
            z=tv[:,2][None,:,None]*ff[start:end,None,:]
            vv=pos[start:end,None,:]+(x+y+z)*scales[start:end,None,None]
            out_v.append(vv.reshape((-1,3)).astype(np.float32,copy=False))
            out_uv.append(np.tile(tuv,(end-start,1)).astype(np.float32,copy=False))
            out_c.append(np.repeat(colors[start:end],nv,axis=0).astype(np.float32,copy=False))
    if not out_v: return None
    return np.concatenate(out_v),np.concatenate(out_uv),np.concatenate(out_c)


def _live_render_spec(system):
    if getattr(system,'render_inputs_dirty',True):
        try:
            system.current_render_spec=from_blender(system,system.render_spec)
        except Exception:
            system.current_render_spec=system.render_spec
        system.render_inputs_dirty=False
    return getattr(system,'current_render_spec',system.render_spec)


def _build_sprite_geometry(system, scene, spec=None, idx=None, pos=None, norm=None, colors=None, cam_basis=None):
    idx=system.visible_indices() if idx is None else idx
    if not len(idx):
        return None
    spec=_live_render_spec(system) if spec is None else spec
    system.current_render_spec=spec
    if spec.not_render:
        return None
    pos=system.world_positions().astype(np.float32,copy=False) if pos is None else pos
    norm=np.clip((system.age[idx]-system.delay[idx])/np.maximum(system.life[idx],1e-6),0.0,1.0).astype(np.float32) if norm is None else norm
    size=np.maximum(0.0,system.render_size[idx]).astype(np.float32)
    angle=np.radians(system.angle[idx]).astype(np.float32)
    right,up,forward,cam_pos=_camera_basis(scene) if cam_basis is None else cam_basis
    mode=spec.orientation.upper()
    vel=system.total_velocity(idx,norm)
    if system.spec.local_particles:
        try:
            m=np.asarray(system.emitter_matrix(),dtype=np.float32)[:3,:3]
            vel=vel@m.T
        except Exception:
            pass
    half_w=size*0.5; half_h=size*0.5
    if mode=="HORIZONTAL":
        base_r=np.array([1,0,0],np.float32); base_u=np.array([0,1,0],np.float32)
        rr,uu=_rotate_screen_axes(base_r,base_u,angle)
        normal=np.tile(np.array([0,0,1],np.float32),(len(idx),1))
    elif mode=="FIXED":
        rr,uu=_fixed_axes(system,idx,angle); normal=_normalize_rows(np.cross(rr,uu),fallback=(0,0,1))
    elif mode in {"SPEED","DIRECTIONAL"}:
        sx=np.sum(vel*right[None,:],axis=1); sy=np.sum(vel*up[None,:],axis=1)
        screen=np.stack((sx,sy),axis=1); sl=np.linalg.norm(screen,axis=1); bad=sl<1e-8
        screen[~bad]/=sl[~bad,None]; screen[bad]=np.array([0,1],np.float32)
        long_axis=right[None,:]*screen[:,0,None]+up[None,:]*screen[:,1,None]
        short_axis=right[None,:]*(-screen[:,1,None])+up[None,:]*screen[:,0,None]
        # Sprite spin rotates around camera normal after direction alignment.
        ca=np.cos(angle)[:,None]; sa=np.sin(angle)[:,None]
        rr=short_axis*ca-long_axis*sa; uu=short_axis*sa+long_axis*ca
        normal=np.tile(-forward[None,:],(len(idx),1))
        if mode=="SPEED":
            speed_mag=np.linalg.norm(vel,axis=1)
            stretch=np.abs(spec.dir_length)*speed_mag
            if spec.length_depends_on_size: stretch*=np.maximum(size,1e-6)
            if spec.dir_length_max>0: stretch=np.minimum(stretch,spec.dir_length_max)
            half_h=0.5*np.maximum(size,size+stretch)
    else: # CAMERA
        rr,uu=_rotate_screen_axes(right,up,angle); normal=np.tile(-forward[None,:],(len(idx),1))
    if spec.z_offset:
        pos=pos+normal*np.float32(spec.z_offset)
    colors=_particle_colors(spec,system,idx,norm,pos,cam_pos) if colors is None else colors

    # Use the editable instance mesh as a compact external billboard template.
    # No Blender objects are instantiated per particle: its triangles/UVs are
    # copied into NumPy once per dirty GPU rebuild and expanded in one array op.
    template=_instance_sprite_template(system.instance_obj,spec)
    if template is not None:
        tv,tuv=template
        nv=len(tv)
        width=(half_w*2.0).astype(np.float32)
        height=(half_h*2.0).astype(np.float32)
        depth=np.maximum(width,height)
        verts=(pos[:,None,:]
               +rr[:,None,:]*(tv[None,:,0,None]*width[:,None,None])
               +uu[:,None,:]*(tv[None,:,1,None]*height[:,None,None])
               +normal[:,None,:]*(tv[None,:,2,None]*depth[:,None,None]))
        rects=_frame_rects(spec,system,idx)
        u0=rects[:,0,None]; v0=rects[:,1,None]
        du=(rects[:,2]-rects[:,0])[:,None]; dv=(rects[:,3]-rects[:,1])[:,None]
        uv=np.empty((len(idx),nv,2),np.float32)
        uv[:,:,0]=u0+tuv[None,:,0]*du
        uv[:,:,1]=v0+tuv[None,:,1]*dv
        rgba=np.repeat(colors[:,None,:],nv,axis=1)
        if spec.blend in {"ALPHA","ADDITIVE_ALPHA","MULTIPLY"}:
            dist2=np.sum((pos-cam_pos[None,:])**2,axis=1); order=np.argsort(dist2)[::-1]
            verts=verts[order]; uv=uv[order]; rgba=rgba[order]
        return verts.reshape((-1,3)).astype(np.float32,copy=False),uv.reshape((-1,2)),rgba.reshape((-1,4)),spec

    # Robust quad fallback for damaged/missing template mesh.
    rx=rr*half_w[:,None]; uy=uu*half_h[:,None]
    corners=np.empty((len(idx),4,3),np.float32)
    corners[:,0]=pos-rx-uy; corners[:,1]=pos+rx-uy; corners[:,2]=pos+rx+uy; corners[:,3]=pos-rx+uy
    verts=np.empty((len(idx),6,3),np.float32)
    verts[:,0]=corners[:,0]; verts[:,1]=corners[:,1]; verts[:,2]=corners[:,2]; verts[:,3]=corners[:,0]; verts[:,4]=corners[:,2]; verts[:,5]=corners[:,3]
    uv=_frame_uvs(spec,system,idx,norm)
    rgba=np.repeat(colors[:,None,:],6,axis=1)
    if spec.blend in {"ALPHA","ADDITIVE_ALPHA","MULTIPLY"}:
        dist2=np.sum((pos-cam_pos[None,:])**2,axis=1); order=np.argsort(dist2)[::-1]
        verts=verts[order]; uv=uv[order]; rgba=rgba[order]
    return verts.reshape((-1,3)),uv.reshape((-1,2)),rgba.reshape((-1,4)),spec


def build_geometry(system, scene, view_matrix=None):
    idx=system.visible_indices()
    if not len(idx): return None
    spec=_live_render_spec(system); system.current_render_spec=spec
    if spec.not_render: return None
    pos=system.world_positions().astype(np.float32,copy=False)
    norm=np.clip((system.age[idx]-system.delay[idx])/np.maximum(system.life[idx],1e-6),0.0,1.0).astype(np.float32)
    cam_basis=_camera_basis(scene,view_matrix); cam_pos=cam_basis[3]
    colors=_particle_colors(spec,system,idx,norm,pos,cam_pos)
    kind=spec.renderer_kind.upper()
    geo=None
    if kind=='BLUR': geo=_build_blur_geometry(system,scene,spec,idx,pos,norm,colors,cam_pos)
    elif kind=='TRAIL': geo=_build_trail_geometry(system,scene,spec,idx,pos,norm,colors,cam_pos)
    elif kind=='AMP': geo=_build_amp_geometry(system,scene,spec,idx,pos,norm,colors,cam_pos)
    elif kind in {'MESH','VISUAL'}: geo=_build_mesh_geometry(system,scene,spec,idx,pos,norm,colors,cam_pos)
    if geo is not None:
        verts,uv,rgba=geo
        return verts,uv,rgba,spec
    # Sprite and unsupported/missing external assets use the robust quad path.
    return _build_sprite_geometry(system,scene,spec=spec,idx=idx,pos=pos,norm=norm,colors=colors,cam_basis=cam_basis)


def image_for_system(system):
    # User-edited instance material always wins. Mesh/Visual source image is a
    # fallback captured during import so external mesh particles are not white.
    try:
        obj=system.instance_obj
        if obj is not None and obj.data.materials:
            mat=obj.data.materials[0]
            if mat and mat.use_nodes:
                for n in mat.node_tree.nodes:
                    if n.type=='TEX_IMAGE' and n.image is not None:
                        return n.image
    except Exception:
        pass
    try:
        return mesh_asset_image_for_system(system)
    except Exception:
        return None


_SHADERS={}
_COLOR_SHADER=None
_TEXTURE_CACHE={}


def _shader(profile="TEXTURE"):
    """Return a compact external GPU particle shader.

    PROFILE TEXTURE is the fast normal particle path. DISTORTION performs the
    particle-local shimmer/UV deformation that can be evaluated without asking
    Blender's material engine to shade every particle. True screen refraction
    is intentionally not faked here: Blender's Python framebuffer API does not
    expose the active viewport color attachment as a bindable GPUTexture.
    """
    profile=str(profile or 'TEXTURE').upper()
    cached=_SHADERS.get(profile)
    if cached is not None:
        return cached
    import gpu
    info=gpu.types.GPUShaderCreateInfo()
    iface=gpu.types.GPUStageInterfaceInfo("wot_vfx_iface_"+profile.lower())
    iface.smooth('VEC2','uvInterp'); iface.smooth('VEC4','colorInterp')
    info.push_constant('MAT4','viewProjectionMatrix')
    info.push_constant('FLOAT','alphaCutoff')
    info.push_constant('FLOAT','animTime')
    info.push_constant('FLOAT','distortionStrength')
    info.sampler(0,'FLOAT_2D','img_input')
    info.vertex_in(0,'VEC3','position'); info.vertex_in(1,'VEC2','uv'); info.vertex_in(2,'VEC4','color')
    info.vertex_out(iface); info.fragment_out(0,'VEC4','FragColor')
    info.vertex_source("void main(){ uvInterp=uv; colorInterp=color; gl_Position=viewProjectionMatrix*vec4(position,1.0); }")
    if profile=='DISTORTION':
        info.fragment_source('''
void main(){
    vec4 mask=texture(img_input,uvInterp);
    float a=max(mask.a,0.05);
    vec2 wave=vec2(
        sin((uvInterp.y + animTime*0.37)*31.4159 + mask.r*6.2831),
        cos((uvInterp.x - animTime*0.29)*27.1828 + mask.g*6.2831)
    );
    vec2 warped=uvInterp + wave * distortionStrength * a;
    vec4 c=texture(img_input,warped)*colorInterp;
    if(alphaCutoff>0.0 && c.a<alphaCutoff) discard;
    FragColor=c;
}
''')
    else:
        info.fragment_source("void main(){ vec4 c=texture(img_input,uvInterp)*colorInterp; if(alphaCutoff>0.0 && c.a<alphaCutoff) discard; FragColor=c; }")
    sh=gpu.shader.create_from_info(info)
    _SHADERS[profile]=sh
    return sh


def _color_shader():
    global _COLOR_SHADER
    if _COLOR_SHADER is None:
        import gpu
        _COLOR_SHADER=gpu.shader.from_builtin('SMOOTH_COLOR')
    return _COLOR_SHADER


def _shader_profile(spec):
    try:
        return 'DISTORTION' if str(spec.renderer_kind).upper()=='DISTORTION' else 'TEXTURE'
    except Exception:
        return 'TEXTURE'


def texture_for_image(image):
    if image is None: return None
    try:
        key=(image.name_full,int(image.as_pointer()),int(image.bindcode) if hasattr(image,'bindcode') else 0)
    except Exception:
        key=(getattr(image,'name',''),id(image),0)
    tex=_TEXTURE_CACHE.get(key)
    if tex is not None: return tex
    try:
        import gpu
        tex=gpu.texture.from_image(image); _TEXTURE_CACHE[key]=tex; return tex
    except Exception:
        return None


def make_packet(system,scene,view_matrix=None):
    geo=build_geometry(system,scene,view_matrix=view_matrix)
    if geo is None: return None
    verts,uv,color,spec=geo
    try:
        from gpu_extras.batch import batch_for_shader
    except Exception:
        return None
    image=image_for_system(system); tex=texture_for_image(image)
    if tex is not None:
        try:
            profile=_shader_profile(spec)
            sh=_shader(profile)
            # numpy arrays are accepted as attribute sequences; avoid gigantic
            # Python list construction every frame.
            batch=batch_for_shader(sh,'TRIS',{'position':verts,'uv':uv,'color':color})
            return ('TEXTURE',batch,sh,tex,spec)
        except Exception:
            # A custom shader can fail on a specific Blender/GPU backend. Keep
            # the particle system visible with per-vertex colour rather than
            # dropping the whole effect.
            pass
    try:
        sh=_color_shader(); batch=batch_for_shader(sh,'TRIS',{'pos':verts,'color':color})
        return ('COLOR',batch,sh,None,spec)
    except Exception:
        return None



def make_packets(systems, scene, view_matrix=None):
    """Build a small number of GPU batches by grouping compatible systems.

    Physics stays one ParticleSystem per emitter, while systems with compatible
    shader/texture/blend state share one GPU upload/draw call. Renderer profile
    and profile uniforms are part of the key so a shimmer/distortion emitter
    can never accidentally inherit a normal sprite's shader state.
    """
    try:
        from gpu_extras.batch import batch_for_shader
    except Exception:
        return []

    groups = {}
    for system in systems:
        try:
            geo = build_geometry(system, scene, view_matrix=view_matrix)
        except Exception:
            geo = None
        if geo is None:
            continue
        verts, uv, color, spec = geo
        image = image_for_system(system)
        tex = texture_for_image(image)
        mode = 'TEXTURE' if tex is not None else 'COLOR'
        tex_key = id(tex) if tex is not None else 0
        cutoff = float(spec.solid_threshold if spec.blend.upper() == 'SOLID' else 0.0)
        profile = _shader_profile(spec) if mode=='TEXTURE' else 'COLOR'
        # Values below are shader uniforms. Group only systems that can share
        # those uniforms, otherwise one emitter could alter another's look.
        distortion = round(float(spec.distortion_strength if profile=='DISTORTION' else 0.0), 6)
        key = (mode, tex_key, spec.blend.upper(), round(cutoff, 6), profile, distortion)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {'verts': [], 'uv': [], 'color': [], 'spec': spec, 'tex': tex, 'profile': profile}
        g['verts'].append(verts); g['uv'].append(uv); g['color'].append(color)

    packets = []
    for (_mode, _tex_key, _blend, _cutoff, profile, _distortion), g in groups.items():
        try:
            verts = g['verts'][0] if len(g['verts']) == 1 else np.concatenate(g['verts'], axis=0)
            color = g['color'][0] if len(g['color']) == 1 else np.concatenate(g['color'], axis=0)
            spec = g['spec']; tex = g['tex']
            if _mode == 'TEXTURE':
                uv = g['uv'][0] if len(g['uv']) == 1 else np.concatenate(g['uv'], axis=0)
                try:
                    sh = _shader(profile)
                    batch = batch_for_shader(sh, 'TRIS', {'position': verts, 'uv': uv, 'color': color})
                    packets.append(('TEXTURE', batch, sh, tex, spec))
                    continue
                except Exception:
                    # Fall through to colour-only preview on unsupported GPU backends.
                    pass
            sh = _color_shader()
            batch = batch_for_shader(sh, 'TRIS', {'pos': verts, 'color': color})
            packets.append(('COLOR', batch, sh, None, spec))
        except Exception:
            continue
    return packets

def blend_state(spec):
    m=spec.blend.upper()
    if m=='SOLID': return 'NONE'
    if m=='ADDITIVE': return 'ADDITIVE'
    if m=='ADDITIVE_ALPHA': return 'ADDITIVE_PREMULT'
    if m=='MULTIPLY': return 'MULTIPLY'
    return 'ALPHA'


def clear_gpu_cache():
    global _COLOR_SHADER
    _TEXTURE_CACHE.clear(); _SHADERS.clear(); _SPRITE_TEMPLATE_CACHE.clear(); _COLOR_SHADER=None


def state_signature(system, scene):
    """Cheap immutable signature used to rebuild only when renderer inputs/camera change."""
    try:
        spec = from_blender(system, system.render_spec)
    except Exception:
        spec = system.render_spec
    try:
        cam = getattr(scene, 'camera', None)
        if cam is not None:
            m = tuple(round(float(v), 6) for row in cam.matrix_world for v in row)
        else:
            m = ()
    except Exception:
        m = ()
    img = image_for_system(system)
    try:
        imsig = (img.name_full, int(img.as_pointer()), int(getattr(img, 'is_dirty', False))) if img is not None else ()
    except Exception:
        imsig = (getattr(img, 'name', ''),) if img is not None else ()
    return (spec, m, imsig)
