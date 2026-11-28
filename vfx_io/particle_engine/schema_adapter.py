# -*- coding: utf-8 -*-
from __future__ import annotations
from dataclasses import dataclass, field, replace


def _text(node, tag, default=""):
    x = node.findtext(tag)
    return x.strip() if x and x.strip() else default


def _float(node, tag, default=0.0):
    try:
        return float(_text(node, tag, str(default)))
    except Exception:
        return float(default)


def _int(node, tag, default=0):
    try:
        return int(float(_text(node, tag, str(default))))
    except Exception:
        return int(default)


def _v3(node, tag, default=(0.0, 0.0, 0.0), swap_yz=False):
    raw = _text(node, tag, "")
    try:
        p = [float(x) for x in raw.split()]
        if len(p) != 3:
            return tuple(default)
        if swap_yz:
            return (p[0], p[2], p[1])
        return tuple(p)
    except Exception:
        return tuple(default)


def _flag(node, container, name, default=False):
    c = node.find(container)
    if c is None:
        return default
    n = c.find(name)
    if n is None or n.text is None:
        return default
    return n.text.strip().lower() in ("1", "true", "yes", "on")


def _curve(node, tag):
    c = node.find(tag)
    if c is None:
        return ()
    times, values = [], []
    for child in c:
        if child.tag == "time" and child.text:
            try: times.append(float(child.text.strip()))
            except Exception: pass
        elif child.tag == "value" and child.text:
            try: values.append(float(child.text.strip()))
            except Exception: pass
    n = min(len(times), len(values))
    if not n:
        return ()
    return tuple(sorted((float(times[i]), float(values[i])) for i in range(n)))


@dataclass(frozen=True)
class EmitterSpec:
    name: str
    rate: float
    emitter_life_min: float
    emitter_life_max: float
    emitter_delay_min: float
    emitter_delay_max: float
    particle_life_min: float
    particle_life_max: float
    particle_delay_min: float
    particle_delay_max: float
    particle_size_min: float
    particle_size_max: float
    speed_min: float
    speed_max: float
    gravity_min: float
    gravity_max: float
    tangent_speed_min: float
    tangent_speed_max: float
    start_angle_min: float
    start_angle_max: float
    angle_speed_min: float
    angle_speed_max: float
    volume_dims: tuple
    particle_start: tuple
    epicenter_pos: tuple
    epicenter_box: tuple
    one_time: bool
    no_gravity: bool
    emitter_off: bool
    element_off: bool
    local_particles: bool
    volume_type: int
    emit_x: bool = False
    emit_y: bool = False
    emit_from_epicenter: bool = False
    world_offset: bool = False
    wind_weight_min: float = 0.0
    wind_weight_max: float = 0.0
    particle_type: int = 0
    emitter_type: str = "Sprites"
    yaw_min: float = 0.0
    yaw_max: float = 0.0
    pitch_min: float = 0.0
    pitch_max: float = 0.0
    roll_min: float = 0.0
    roll_max: float = 0.0
    directional: bool = False
    speed_oriented: bool = False
    use_direction_for_angle: bool = False
    horizontal: bool = False
    water_level: bool = False
    ground_height_offset: float = 0.0
    rate_curve: tuple = field(default_factory=tuple)
    gravity_curve: tuple = field(default_factory=tuple)
    speed_curve: tuple = field(default_factory=tuple)
    tangent_curve: tuple = field(default_factory=tuple)
    angle_speed_curve: tuple = field(default_factory=tuple)
    size_curve: tuple = field(default_factory=tuple)


PAIR_DEFS = {
    "emitter_life": ("emitter.f_life_min", "emitter.f_life_max", 0.0),
    "emitter_delay": ("emitter.f_delay_min", "emitter.f_delay_max", 0.0),
    "particle_life": ("particle.base.f_life_min", "particle.base.f_life_max", 1.0),
    "particle_delay": ("particle.base.f_delay_min", "particle.base.f_delay_max", 0.0),
    "size": ("particle.f_particle_size", "particle.f_particle_size_max", 0.1),
    "speed": ("particle.f_part_speed_module", "particle.f_part_speed_module_max", 0.0),
    "gravity": ("particle.f_K_gravity", "particle.f_K_gravity_max", 0.0),
    "tangent": ("f_tangent_speed_min", "f_tangent_speed_max", 0.0),
    "start_angle": ("f_strt_angle_min", "f_strt_angle_max", 0.0),
    "angle_speed": ("f_strt_angle_speed_min", "f_strt_angle_speed_max", 0.0),
    "wind": ("f_wind_weight", "f_wind_weight_max", 0.0),
    "yaw": ("particle.f_YAW_min", "particle.f_YAW_max", 0.0),
    "pitch": ("particle.f_PITCH_min", "particle.f_PITCH_max", 0.0),
    "roll": ("particle.f_ROLL_min", "particle.f_ROLL_max", 0.0),
}

SCALAR_TAGS = (
    "f_rate", "vt.ui_volume_type", "f_part_tangenta", "f_Espeed_time",
    "f_Espeed_mult", "f_minDistanceBeforeEmission", "f_fire_smoke",
    "particle.f_speed_sensor", "particle.f_z_offset",
    "particle_ex.f_ground_height_offset",
)

VECTOR_TAGS = (
    "particle.base.fa_start_pos", "fa_epicenter_pos", "fa_epicenter_box",
)

DW_FLAGS = (
    "ps_emitter_mode_onetime_emission", "ps_element_no_gravity",
    "ps_element_off", "ps_emitter_off",
    "ps_element_use_size_timeline", "ps_emitter_use_rate_timeline",
    "ps_emitter_use_gravity_timeline", "ps_emitter_use_tangent_speed_timeline",
    "ps_emitter_use_angle_speed_timeline", "ps_emitter_use_speed_timeline",
    "ps_element_use_tangent_speed", "ps_element_x_emission",
    "ps_element_y_emission", "ps_element_epicentr_emission",
    "ps_element_world_offset", "ps_element_not_render",
    "ps_element_r_type_dx", "ps_element_r_type_shader",
)

PARTICLE_FLAGS = (
    "ps_particle_use_frames", "ps_particle_random_frame",
    "ps_particle_local", "ps_particle_horizont", "ps_particle_soft", "ps_particle_water_level",
    "ps_particle_stop_on_last_frame", "ps_particle_do_not_blend",
    "ps_particle_use_direction_for_angle", "ps_element_directional",
    "ps_element_speed_oriented",
)


def from_xml(emitter_node) -> EmitterSpec:
    name = _text(emitter_node, "s_emitter_name", "Emitter")
    life_min = max(0.001, _float(emitter_node, "particle.base.f_life_min", 1.0))
    life_max = max(life_min, _float(emitter_node, "particle.base.f_life_max", life_min))
    size_min = max(0.0, _float(emitter_node, "particle.f_particle_size", 0.1))
    size_max = max(size_min, _float(emitter_node, "particle.f_particle_size_max", size_min))
    speed_min = _float(emitter_node, "particle.f_part_speed_module", 0.0)
    speed_max = _float(emitter_node, "particle.f_part_speed_module_max", speed_min)
    if speed_max < speed_min: speed_min, speed_max = speed_max, speed_min
    grav_min = _float(emitter_node, "particle.f_K_gravity", 0.0)
    grav_max = _float(emitter_node, "particle.f_K_gravity_max", grav_min)
    if grav_max < grav_min: grav_min, grav_max = grav_max, grav_min
    return EmitterSpec(
        name=name,
        rate=max(0.0, _float(emitter_node, "f_rate", 1.0)),
        emitter_life_min=max(0.0, _float(emitter_node, "emitter.f_life_min", 0.0)),
        emitter_life_max=max(0.0, _float(emitter_node, "emitter.f_life_max", 0.0)),
        emitter_delay_min=max(0.0, _float(emitter_node, "emitter.f_delay_min", 0.0)),
        emitter_delay_max=max(0.0, _float(emitter_node, "emitter.f_delay_max", 0.0)),
        particle_life_min=life_min,
        particle_life_max=life_max,
        particle_delay_min=max(0.0, _float(emitter_node, "particle.base.f_delay_min", 0.0)),
        particle_delay_max=max(0.0, _float(emitter_node, "particle.base.f_delay_max", 0.0)),
        particle_size_min=size_min,
        particle_size_max=size_max,
        speed_min=speed_min,
        speed_max=speed_max,
        gravity_min=grav_min,
        gravity_max=grav_max,
        tangent_speed_min=_float(emitter_node, "f_tangent_speed_min", 0.0),
        tangent_speed_max=_float(emitter_node, "f_tangent_speed_max", _float(emitter_node, "f_tangent_speed_min", 0.0)),
        start_angle_min=_float(emitter_node, "f_strt_angle_min", 0.0),
        start_angle_max=_float(emitter_node, "f_strt_angle_max", _float(emitter_node, "f_strt_angle_min", 0.0)),
        angle_speed_min=_float(emitter_node, "f_strt_angle_speed_min", 0.0),
        angle_speed_max=_float(emitter_node, "f_strt_angle_speed_max", _float(emitter_node, "f_strt_angle_speed_min", 0.0)),
        volume_dims=(
            max(0.0, _float(emitter_node, "f_X_dim_volume", 0.0)),
            max(0.0, _float(emitter_node, "f_Z_dim_volume", 0.0)),
            max(0.0, _float(emitter_node, "f_Y_dim_volume", 0.0)),
        ),
        # emitter.fa_start_pos is represented by emitter_obj.location in Blender,
        # so it MUST NOT also be added to local particle positions.
        particle_start=_v3(emitter_node, "particle.base.fa_start_pos", swap_yz=True),
        epicenter_pos=_v3(emitter_node, "fa_epicenter_pos", swap_yz=True),
        epicenter_box=_v3(emitter_node, "fa_epicenter_box", swap_yz=True),
        one_time=_flag(emitter_node, "dw_mode", "ps_emitter_mode_onetime_emission", False),
        no_gravity=_flag(emitter_node, "dw_mode", "ps_element_no_gravity", False),
        emitter_off=_flag(emitter_node, "dw_mode", "ps_emitter_off", False),
        element_off=_flag(emitter_node, "dw_mode", "ps_element_off", False),
        local_particles=_flag(emitter_node, "particle.dw_mode", "ps_particle_local", False) or _text(emitter_node, "coordinate_system", "").lower() == "local",
        volume_type=_int(emitter_node, "vt.ui_volume_type", 0),
        emit_x=_flag(emitter_node, "dw_mode", "ps_element_x_emission", False),
        emit_y=_flag(emitter_node, "dw_mode", "ps_element_y_emission", False),
        emit_from_epicenter=_flag(emitter_node, "dw_mode", "ps_element_epicentr_emission", False),
        world_offset=_flag(emitter_node, "dw_mode", "ps_element_world_offset", False),
        wind_weight_min=_float(emitter_node, "f_wind_weight", 0.0),
        wind_weight_max=_float(emitter_node, "f_wind_weight_max", _float(emitter_node, "f_wind_weight", 0.0)),
        particle_type=_int(emitter_node, "particle.ui_particle_Type", 0),
        emitter_type=_text(emitter_node, "type", "Sprites"),
        yaw_min=_float(emitter_node, "particle.f_YAW_min", 0.0),
        yaw_max=_float(emitter_node, "particle.f_YAW_max", 0.0),
        pitch_min=_float(emitter_node, "particle.f_PITCH_min", 0.0),
        pitch_max=_float(emitter_node, "particle.f_PITCH_max", 0.0),
        roll_min=_float(emitter_node, "particle.f_ROLL_min", 0.0),
        roll_max=_float(emitter_node, "particle.f_ROLL_max", 0.0),
        directional=_flag(emitter_node, "particle.dw_mode", "ps_element_directional", False),
        speed_oriented=_flag(emitter_node, "particle.dw_mode", "ps_element_speed_oriented", False),
        use_direction_for_angle=_flag(emitter_node, "particle.dw_mode", "ps_particle_use_direction_for_angle", False),
        horizontal=_flag(emitter_node, "particle.dw_mode", "ps_particle_horizont", False),
        water_level=_flag(emitter_node, "particle.dw_mode", "ps_particle_water_level", False),
        ground_height_offset=_float(emitter_node, "particle_ex.f_ground_height_offset", 0.0),
        rate_curve=_curve(emitter_node, "tl_rate_key"),
        gravity_curve=_curve(emitter_node, "tl_gravity_key"),
        speed_curve=_curve(emitter_node, "tl_speed_key"),
        tangent_curve=_curve(emitter_node, "tl_tangent_speed_key"),
        angle_speed_curve=_curve(emitter_node, "tl_angle_speed_key"),
        size_curve=_curve(emitter_node, "tl_size_key"),
    )


def _set_prop(obj, key, value):
    if obj is None:
        return
    try:
        obj[key] = value
    except Exception:
        pass


def _parse_leaf_value(text):
    s = (text or "").strip()
    if not s:
        return None
    if s.lower() in ("true", "false"):
        return s.lower() == "true"
    parts = s.split()
    if len(parts) == 3:
        try:
            # All spatial vectors are stored in Blender XZY convention.
            return (float(parts[0]), float(parts[2]), float(parts[1]))
        except Exception:
            return s
    try:
        if any(c in s.lower() for c in (".", "e")):
            return float(s)
        return int(s)
    except Exception:
        return s


def _mean_spread(a, b):
    lo, hi = sorted((float(a), float(b)))
    return (lo + hi) * 0.5, (hi - lo) * 0.5


def install_editor_state(emitter_node, emitter_obj, settings_obj, instance_obj):
    """Copy physics-relevant source data out of disabled GN sockets into editable ID props."""
    if settings_obj is None:
        return
    _set_prop(settings_obj, "wot_particle_settings", True)
    _set_prop(settings_obj, "wot_particle_emitter_obj", emitter_obj.name if emitter_obj else "")
    _set_prop(settings_obj, "wot_particle_instance_obj", instance_obj.name if instance_obj else "")
    _set_prop(settings_obj, "wot_particle_type_label", _text(emitter_node, "type", "Sprites"))
    _set_prop(settings_obj, "wot_particle_type_id", _int(emitter_node, "particle.ui_particle_Type", 0))

    if emitter_obj is not None:
        _set_prop(emitter_obj, "wot_particle_emitter", True)
        _set_prop(emitter_obj, "wot_particle_settings_obj", settings_obj.name)
        _set_prop(emitter_obj, "wot_particle_instance_obj", instance_obj.name if instance_obj else "")
    if instance_obj is not None:
        _set_prop(instance_obj, "wot_particle_instance", True)
        _set_prop(instance_obj, "wot_particle_settings_obj", settings_obj.name)
        _set_prop(instance_obj, "wot_particle_emitter_obj", emitter_obj.name if emitter_obj else "")

    for key, (_min_tag, _max_tag, default) in PAIR_DEFS.items():
        a = _float(emitter_node, _min_tag, default)
        b = _float(emitter_node, _max_tag, a)
        mean, spread = _mean_spread(a, b)
        _set_prop(settings_obj, "wot_phys_" + key + "_mean", mean)
        _set_prop(settings_obj, "wot_phys_" + key + "_spread", spread)
        _set_prop(settings_obj, _min_tag, min(a, b))
        _set_prop(settings_obj, _max_tag, max(a, b))

    for tag in SCALAR_TAGS:
        val = emitter_node.findtext(tag)
        if val is not None:
            parsed = _parse_leaf_value(val)
            if parsed is not None:
                _set_prop(settings_obj, tag, parsed)

    for tag in VECTOR_TAGS:
        val = emitter_node.findtext(tag)
        if val is not None:
            parsed = _parse_leaf_value(val)
            if parsed is not None:
                _set_prop(settings_obj, tag, parsed)

    for flag in DW_FLAGS:
        _set_prop(settings_obj, flag, _flag(emitter_node, "dw_mode", flag, False))
    for flag in PARTICLE_FLAGS:
        _set_prop(settings_obj, flag, _flag(emitter_node, "particle.dw_mode", flag, False))

    _set_prop(settings_obj, "wot_preview_collision", False)
    _set_prop(settings_obj, "wot_preview_collision_elasticity", 0.35)
    _set_prop(settings_obj, "wot_preview_collision_ground_offset",
              _float(emitter_node, "particle_ex.f_ground_height_offset", 0.0))
    _set_prop(settings_obj, "wot_preview_collision_collection", "VFX_Collision")
    _set_prop(settings_obj, "wot_preview_collision_ground_plane", False)
    _set_prop(settings_obj, "wot_preview_inherit_emitter_velocity", 0.0)
    _set_prop(settings_obj, "wot_preview_dispersion_scale", 1.0)

    # Helpful tooltip metadata where Blender supports IDProperty UI metadata.
    try:
        settings_obj.id_properties_ui("wot_preview_collision_elasticity").update(
            min=0.0, max=1.0, description="Blender preview bounce coefficient; not exported until the modern VFX collision field is decoded.")
    except Exception:
        pass

    # Renderer/shader data is editable in Blender but evaluated by the external
    # viewport renderer, not by the material/Geometry Nodes graphs.
    if instance_obj is not None:
        try:
            from .renderer import install_editor_state as install_renderer_editor_state
            install_renderer_editor_state(emitter_node, instance_obj, settings_obj)
        except Exception:
            pass


def sync_editor_to_canonical(settings_obj):
    if settings_obj is None:
        return
    for key, (min_tag, max_tag, default) in PAIR_DEFS.items():
        mk = "wot_phys_" + key + "_mean"
        sk = "wot_phys_" + key + "_spread"
        if mk not in settings_obj:
            continue
        try:
            mean = float(settings_obj.get(mk, default))
            spread = abs(float(settings_obj.get(sk, 0.0)))
        except Exception:
            continue
        lo, hi = mean - spread, mean + spread
        if key in ("emitter_life", "emitter_delay", "particle_life", "particle_delay", "size"):
            lo, hi = max(0.0, lo), max(0.0, hi)
        settings_obj[min_tag] = lo
        settings_obj[max_tag] = hi


def _pf(obj, key, default=0.0):
    try: return float(obj.get(key, default))
    except Exception: return float(default)


def _pi(obj, key, default=0):
    try: return int(obj.get(key, default))
    except Exception: return int(default)


def _pb(obj, key, default=False):
    try: return bool(obj.get(key, default))
    except Exception: return bool(default)


def _pv3(obj, key, default=(0.0, 0.0, 0.0)):
    try:
        v = obj.get(key, default)
        return (float(v[0]), float(v[1]), float(v[2]))
    except Exception:
        return tuple(default)


def from_blender(settings_obj, emitter_obj, instance_obj, fallback: EmitterSpec) -> EmitterSpec:
    """Build a live simulation spec. Curves remain sourced from the imported VFX graph."""
    if settings_obj is None:
        return fallback
    sync_editor_to_canonical(settings_obj)
    try:
        dims = tuple(float(x) for x in emitter_obj.dimensions) if emitter_obj is not None else fallback.volume_dims
    except Exception:
        dims = fallback.volume_dims

    def pair(key, fallback_lo, fallback_hi):
        min_tag, max_tag, _d = PAIR_DEFS[key]
        a = _pf(settings_obj, min_tag, fallback_lo)
        b = _pf(settings_obj, max_tag, fallback_hi)
        return (a, b) if a <= b else (b, a)

    el0, el1 = pair("emitter_life", fallback.emitter_life_min, fallback.emitter_life_max)
    ed0, ed1 = pair("emitter_delay", fallback.emitter_delay_min, fallback.emitter_delay_max)
    pl0, pl1 = pair("particle_life", fallback.particle_life_min, fallback.particle_life_max)
    pd0, pd1 = pair("particle_delay", fallback.particle_delay_min, fallback.particle_delay_max)
    sz0, sz1 = pair("size", fallback.particle_size_min, fallback.particle_size_max)
    sp0, sp1 = pair("speed", fallback.speed_min, fallback.speed_max)
    gr0, gr1 = pair("gravity", fallback.gravity_min, fallback.gravity_max)
    tg0, tg1 = pair("tangent", fallback.tangent_speed_min, fallback.tangent_speed_max)
    sa0, sa1 = pair("start_angle", fallback.start_angle_min, fallback.start_angle_max)
    as0, as1 = pair("angle_speed", fallback.angle_speed_min, fallback.angle_speed_max)
    wi0, wi1 = pair("wind", fallback.wind_weight_min, fallback.wind_weight_max)
    ya0, ya1 = pair("yaw", fallback.yaw_min, fallback.yaw_max)
    pi0, pi1 = pair("pitch", fallback.pitch_min, fallback.pitch_max)
    ro0, ro1 = pair("roll", fallback.roll_min, fallback.roll_max)

    return replace(
        fallback,
        rate=max(0.0, _pf(settings_obj, "f_rate", fallback.rate)),
        emitter_life_min=max(0.0, el0), emitter_life_max=max(0.0, el1),
        emitter_delay_min=max(0.0, ed0), emitter_delay_max=max(0.0, ed1),
        particle_life_min=max(0.001, pl0), particle_life_max=max(0.001, pl1),
        particle_delay_min=max(0.0, pd0), particle_delay_max=max(0.0, pd1),
        particle_size_min=max(0.0, sz0), particle_size_max=max(0.0, sz1),
        speed_min=sp0, speed_max=sp1,
        gravity_min=gr0, gravity_max=gr1,
        tangent_speed_min=tg0, tangent_speed_max=tg1,
        start_angle_min=sa0, start_angle_max=sa1,
        angle_speed_min=as0, angle_speed_max=as1,
        volume_dims=dims,
        particle_start=_pv3(settings_obj, "particle.base.fa_start_pos", fallback.particle_start),
        epicenter_pos=_pv3(settings_obj, "fa_epicenter_pos", fallback.epicenter_pos),
        epicenter_box=_pv3(settings_obj, "fa_epicenter_box", fallback.epicenter_box),
        one_time=_pb(settings_obj, "ps_emitter_mode_onetime_emission", fallback.one_time),
        no_gravity=_pb(settings_obj, "ps_element_no_gravity", fallback.no_gravity),
        emitter_off=_pb(settings_obj, "ps_emitter_off", fallback.emitter_off),
        element_off=_pb(settings_obj, "ps_element_off", fallback.element_off),
        local_particles=_pb(settings_obj, "ps_particle_local", fallback.local_particles),
        volume_type=_pi(settings_obj, "vt.ui_volume_type", fallback.volume_type),
        emit_x=_pb(settings_obj, "ps_element_x_emission", fallback.emit_x),
        emit_y=_pb(settings_obj, "ps_element_y_emission", fallback.emit_y),
        emit_from_epicenter=_pb(settings_obj, "ps_element_epicentr_emission", fallback.emit_from_epicenter),
        world_offset=_pb(settings_obj, "ps_element_world_offset", fallback.world_offset),
        wind_weight_min=wi0, wind_weight_max=wi1,
        particle_type=_pi(settings_obj, "wot_particle_type_id", fallback.particle_type),
        emitter_type=str(settings_obj.get("wot_particle_type_label", fallback.emitter_type)),
        yaw_min=ya0, yaw_max=ya1, pitch_min=pi0, pitch_max=pi1, roll_min=ro0, roll_max=ro1,
        directional=_pb(settings_obj, "ps_element_directional", fallback.directional),
        speed_oriented=_pb(settings_obj, "ps_element_speed_oriented", fallback.speed_oriented),
        use_direction_for_angle=_pb(settings_obj, "ps_particle_use_direction_for_angle", fallback.use_direction_for_angle),
        horizontal=_pb(settings_obj, "ps_particle_horizont", fallback.horizontal),
        water_level=_pb(settings_obj, "ps_particle_water_level", fallback.water_level),
        ground_height_offset=_pf(settings_obj, "particle_ex.f_ground_height_offset", fallback.ground_height_offset),
    )
