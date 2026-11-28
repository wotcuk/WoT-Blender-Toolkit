import bpy
import os
import math
import random
from mathutils import Vector
import xml.etree.ElementTree as ET

try:
    from ..file_finder import WoTFileFinder
    from .blender_vfx_node_connections import setup_vfx_material_nodes, setup_vfx_geometry_nodes, fill_emitter_nodes_from_xml
    from .particle_engine import enabled as particle_engine_enabled, register_emitter_from_xml, disable_legacy_modifier, rebuild_draw_batch
except ImportError as e:
    print(f"[VFX ERROR] Modüller bulunamadı! {e}")
    particle_engine_enabled = lambda: False

def log(msg):
    print(msg)

def _parent_collection(parent=None):
    if parent is not None:
        try:
            if parent.users_collection:
                return parent.users_collection[0]
        except Exception:
            pass
    return bpy.context.collection


def _keep_in_collection(obj, collection):
    if obj is None or collection is None:
        return
    try:
        if collection not in obj.users_collection:
            collection.objects.link(obj)
        for col in tuple(obj.users_collection):
            if col != collection:
                col.objects.unlink(obj)
    except Exception:
        pass


def create_empty(name, parent=None):
    empty = bpy.data.objects.new(name or "Unnamed", None)
    empty.empty_display_type = 'PLAIN_AXES'
    _parent_collection(parent).objects.link(empty)
    if parent:
        empty.parent = parent
    return empty

def create_plane(name, size_x=1.0, size_y=1.0, parent=None):
    """Standart Plane oluşturucu (UV hazırlığı için)"""
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    _parent_collection(parent).objects.link(obj)
    
    hx, hy = size_x / 2.0, size_y / 2.0
    mesh.from_pydata([(-hx, -hy, 0), (hx, -hy, 0), (hx, hy, 0), (-hx, hy, 0)], [], [(0,1,2,3)])
    mesh.uv_layers.new(name="UVMap")
    return obj

def create_primitive(name, p_type='PLANE', parent=None):
    """Belirtilen tipte (PLANE veya CUBE) bir nesne oluşturur."""
    target_collection = _parent_collection(parent)
    if p_type == 'CUBE':
        bpy.ops.mesh.primitive_cube_add(size=1.0)
        obj = bpy.context.active_object
        obj.name = name
        _keep_in_collection(obj, target_collection)
    else:
        obj = create_plane(name, 1.0, 1.0, parent=parent)
    
    if parent:
        obj.parent = parent
    return obj

def setup_global_wind():
    """Rüzgar (Wind) sistemi"""
    wind_col = bpy.data.collections.get("Wind")
    if not wind_col:
        wind_col = bpy.data.collections.new("Wind")
        bpy.context.scene.collection.children.link(wind_col)

    wind_obj = bpy.data.objects.get("Global_Wind_Emitter")
    if not wind_obj:
        wind_obj = create_plane("Global_Wind_Emitter", 2.0, 2.0)
        bpy.context.collection.objects.unlink(wind_obj) 
        wind_col.objects.link(wind_obj)
        
        loc = Vector((random.uniform(-30, 30), random.uniform(-30, 30), random.uniform(5, 15)))
        wind_obj.location = loc
        direction = -loc.normalized()
        wind_obj.rotation_euler = direction.to_track_quat('Z', 'Y').to_euler()
        wind_obj.rotation_euler[0] += math.radians(random.uniform(-15, 15))
    try:
        wind_obj['wot_wind_strength'] = float(wind_obj.get('wot_wind_strength', 1.0))
        wind_obj['wot_wind_variation'] = float(wind_obj.get('wot_wind_variation', 0.0))
    except Exception:
        pass
    return wind_col


def setup_preview_camera():
    """Create one editor camera for future billboard/orientation preview."""
    cam_obj = bpy.data.objects.get("VFX_Preview_Camera")
    if cam_obj is None:
        cam_data = bpy.data.cameras.new("VFX_Preview_Camera")
        cam_obj = bpy.data.objects.new("VFX_Preview_Camera", cam_data)
        bpy.context.scene.collection.objects.link(cam_obj)
        cam_obj.location = (6.0, -6.0, 4.0)
        direction = Vector((0.0, 0.0, 0.0)) - cam_obj.location
        cam_obj.rotation_euler = direction.to_track_quat('-Z', 'Y').to_euler()
    if bpy.context.scene.camera is None:
        bpy.context.scene.camera = cam_obj
    return cam_obj

def sanitize_wot_xml(raw_text):
    cleaned = raw_text.replace("</hybrid_effect>", "<hybrid_effect/>")
    return cleaned

def parse_lod_block(lod_node, parent_empty, finder, dir_path, passive=False):
    """LOD bloğu içindeki isim, maske, klip ve emitter hiyerarşisini işler."""
    # 1. LOD Name
    lod_name = lod_node.findtext("s_effect_name", "LOD_Unnamed").strip()
    lod_empty = create_empty(lod_name, parent=parent_empty)
    lod_empty["wot_vfx_lod"] = True
    lod_empty["wot_vfx_lod_name"] = lod_name

    # 2. i_lod_mask (Custom Properties)
    mask_node = lod_node.find("i_lod_mask")
    if mask_node is not None:
        for bit in mask_node:
            if bit.text:
                lod_empty[bit.tag] = bool(int(bit.text.strip()))

    # 3. General LOD Settings
    for prop in ["f_near_clip", "f_far_clip", "f_Skip_time"]:
        val = lod_node.findtext(prop)
        if val:
            lod_empty[prop] = float(val.strip())

    # 4. dw_mode (LOD)
    dw_mode = lod_node.find("dw_mode")
    if dw_mode is not None:
        off_node = dw_mode.find("ps_element_off")
        if off_node is not None and off_node.text:
            lod_empty["ps_element_off"] = bool(int(off_node.text.strip()))

    # 5. Emitter 
    for em_node in lod_node.findall("emitter"):
        em_name = em_node.findtext("s_emitter_name", "Unnamed_Emitter").strip()
        
        
        emitter_obj = create_primitive(f"{em_name}_Emitter", 'CUBE', parent=lod_empty)
        emitter_obj["wot_vfx_effect_name"] = em_name
        instance_obj = create_primitive(f"{em_name}_Instance", 'PLANE', parent=lod_empty)
        instance_obj["wot_vfx_effect_name"] = em_name
        settings_obj = create_primitive(f"{em_name}_EmitterSettings", 'PLANE', parent=lod_empty)
        settings_obj["wot_vfx_effect_name"] = em_name
        
        
        emitter_obj.location = (0, 0, 0)
        instance_obj.location = (2, 0, 0)
        settings_obj.location = (4, 0, 0)

        setup_vfx_material_nodes(instance_obj)
        setup_vfx_geometry_nodes(settings_obj)
        fill_emitter_nodes_from_xml(em_node, instance_obj, settings_obj, emitter_obj, finder, dir_path)

        if passive:
            # Prefab VFX is imported as an editor representation only.  Keep all
            # parsed node/parameter data, but do not register simulation, build
            # external render assets, create particles, or seek with the Timeline.
            for _obj in (lod_empty, emitter_obj, instance_obj, settings_obj):
                try:
                    _obj['wot_vfx_prefab_passive'] = True
                except Exception:
                    pass
        else:
            # Mesh/Visual particle assets are decoded once during import, never from
            # the viewport draw callback.  The external renderer keeps only compact
            # vertex/UV arrays.
            try:
                from .particle_engine.renderer import prepare_external_asset
                prepare_external_asset(em_node, instance_obj, finder=finder, dir_path=dir_path)
            except Exception as _asset_exc:
                print(f"[WoT Particle Renderer] external asset prepare failed for {em_name}: {_asset_exc}")

            if particle_engine_enabled():
                disable_legacy_modifier(settings_obj)
                register_emitter_from_xml(em_node, emitter_obj, settings_obj, instance_obj)



def _default_editor_emitter_xml(name="Emitter"):
    """Create a small but fully editable VFX emitter using the same schema as imports.

    The point of this helper is not to invent a second editor representation.  A
    newly-created VFX goes through the exact same node/state/particle-engine
    setup path as an imported VFX so the existing WoT VFX N-panel sees it as a
    normal emitter immediately.
    """
    em = ET.Element("emitter")
    defaults = (
        ("s_emitter_name", name or "Emitter"),
        ("type", "Sprites"),
        ("coordinate_system", "world"),
        ("f_rate", "1"),
        ("emitter.f_life_min", "0"),
        ("emitter.f_life_max", "0"),
        ("emitter.f_delay_min", "0"),
        ("emitter.f_delay_max", "0"),
        ("particle.base.f_life_min", "1"),
        ("particle.base.f_life_max", "1"),
        ("particle.base.f_delay_min", "0"),
        ("particle.base.f_delay_max", "0"),
        ("particle.base.fa_start_pos", "0 0 0"),
        ("particle.f_particle_size", "0.1"),
        ("particle.f_particle_size_max", "0.1"),
        ("particle.f_part_speed_module", "0"),
        ("particle.f_part_speed_module_max", "0"),
        ("particle.f_K_gravity", "0"),
        ("particle.f_K_gravity_max", "0"),
        ("f_X_dim_volume", "0.1"),
        ("f_Y_dim_volume", "0.1"),
        ("f_Z_dim_volume", "0.1"),
        ("vt.ui_volume_type", "0"),
        ("particle.ui_particle_Type", "0"),
        ("particle.ch_fn_texture", ""),
        ("particle.ch_fn_Shader", ""),
        ("reserved", ""),
        ("reserved_buffer", ""),
    )
    for tag, value in defaults:
        node = ET.SubElement(em, tag)
        node.text = str(value)

    dw = ET.SubElement(em, "dw_mode")
    for flag in (
        "ps_emitter_mode_onetime_emission", "ps_element_no_gravity",
        "ps_element_off", "ps_emitter_off", "ps_element_use_size_timeline",
        "ps_emitter_use_rate_timeline", "ps_emitter_use_gravity_timeline",
        "ps_emitter_use_tangent_speed_timeline", "ps_emitter_use_angle_speed_timeline",
        "ps_emitter_use_speed_timeline", "ps_element_use_tangent_speed",
        "ps_element_x_emission", "ps_element_y_emission",
        "ps_element_epicentr_emission", "ps_element_world_offset",
        "ps_element_not_render", "ps_element_r_type_dx", "ps_element_r_type_shader",
    ):
        ET.SubElement(dw, flag).text = "0"

    pdw = ET.SubElement(em, "particle.dw_mode")
    for flag in (
        "ps_particle_use_frames", "ps_particle_random_frame", "ps_particle_local",
        "ps_particle_horizont", "ps_particle_soft", "ps_particle_water_level",
        "ps_particle_stop_on_last_frame", "ps_particle_do_not_blend",
        "ps_particle_use_direction_for_angle", "ps_element_directional",
        "ps_element_speed_oriented",
    ):
        ET.SubElement(pdw, flag).text = "0"
    return em


def create_editor_vfx_resource(context, name="NewEffect", resource_path="", parent=None,
                               lod_name="LOD_0", emitter_name="Emitter"):
    """Create a *real* editable VFX resource using the import pipeline's objects.

    Returns ``(root, settings_obj)``.  ``settings_obj`` is useful to make the
    same VFX N-panel controls visible immediately after Shift+A creation.
    """
    # Shift+A can be used immediately after addon registration, before the
    # delayed vfx_lib timer fires. Load the same node library the importer uses
    # so creation never falls into a reduced/parallel representation.
    try:
        from . import auto_load_vfx_lib_handler
        auto_load_vfx_lib_handler(None)
    except Exception:
        pass
    setup_global_wind()
    setup_preview_camera()

    collection = _parent_collection(parent)
    root = create_empty(name or "NewEffect", parent=parent)
    _keep_in_collection(root, collection)
    root["wot_vfx_root"] = True
    root["wot_vfx_source_path"] = ""
    root["wot_vfx_source_format"] = "VFX"
    root["wot_vfx_resource_path"] = str(resource_path or "").replace("\\", "/")
    root["wot_vfx_origin"] = "editor"
    root["wot_vfx_editor_tab"] = "EMITTER"
    root["hybrid_effect"] = False
    root["dw_mode_lodeffect_mutable"] = False

    lod_node = ET.Element("lod")
    ET.SubElement(lod_node, "s_effect_name").text = str(lod_name or "LOD_0")
    lod_node.append(_default_editor_emitter_xml(emitter_name or "Emitter"))
    parse_lod_block(lod_node, root, None, "")

    settings_obj = None
    for child in root.children_recursive:
        try:
            if bool(child.get("wot_particle_settings", False)) or child.name.endswith("_EmitterSettings"):
                settings_obj = child
                break
        except Exception:
            pass

    if particle_engine_enabled():
        try:
            rebuild_draw_batch()
        except Exception:
            pass
    return root, settings_obj

def load_vfx_pipeline(filepath, parent_gn_tree=None, parent_obj=None, display_name=None, source_info=None, passive=False):
    log(f"=== LOD & EMITTER HIERARCHY IMPORT ===")
    
    if parent_gn_tree is None and not passive:
        setup_global_wind()
        setup_preview_camera()

    finder = WoTFileFinder()
    # VFX resources are in particles.pkg. Reuse the existing FileFinder cache
    # with one direct package hint, and bind this finder instance to the same
    # robust game path used by the VFX resolver (classic + bl_ext installs).
    try:
        from .resource_resolver import get_game_path
        _game_path = get_game_path(bpy.context)
        if _game_path:
            finder._get_game_path = lambda _p=_game_path: _p
        finder.last_found_pkg = 'particles.pkg'
    except Exception:
        pass
    dir_path = os.path.dirname(filepath)
    
    xml_path = filepath

    with open(xml_path, 'r', encoding='utf-8', errors='ignore') as f:
        safe_xml_text = sanitize_wot_xml(f.read())

    try:
        root = ET.fromstring(safe_xml_text)
    except Exception as e:
        log(f"XML Parsing Error: {e}")
        return

    base_name = os.path.splitext(os.path.basename(filepath))[0]
    root_empty = create_empty(display_name or f"Root_{base_name}", parent=parent_obj)
    root_empty["wot_vfx_root"] = True
    if passive:
        root_empty["wot_vfx_prefab_passive"] = True
    if source_info:
        for _k, _v in source_info.items():
            if _v is not None:
                try: root_empty["wot_vfx_" + str(_k)] = _v
                except Exception: pass

    has_influx = root.find("influx") is not None
    has_gpu = root.find("gpu") is not None
    is_hybrid = has_influx and has_gpu
    root_empty["hybrid_effect"] = is_hybrid

    if is_hybrid:
        influx_empty = create_empty("influx", parent=root_empty)
        gpu_empty = create_empty("gpu", parent=root_empty)
        
        influx_node = root.find("influx")
        if influx_node is not None:
            dw_mode_lod = influx_node.find("dw_mode_lod_effect")
            if dw_mode_lod is not None:
                mut = dw_mode_lod.findtext("dw_mode_lodeffect_mutable")
                influx_empty["dw_mode_lodeffect_mutable"] = bool(int(mut)) if mut else False
            
            for lod in influx_node.findall("lod"):
                parse_lod_block(lod, influx_empty, finder, dir_path, passive=passive)
    else:
        # Mutable (Non-hybrid)
        dw_mode_lod = root.find("dw_mode_lod_effect")
        if dw_mode_lod is not None:
            mut = dw_mode_lod.findtext("dw_mode_lodeffect_mutable")
            root_empty["dw_mode_lodeffect_mutable"] = bool(int(mut)) if mut else False

        # Process LOD's
        for lod in root.findall("lod"):
            parse_lod_block(lod, root_empty, finder, dir_path, passive=passive)

    if particle_engine_enabled() and not passive:
        try:
            # Registration primes one-shot emitters at exact effect time 0. Do
            # not immediately fast-forward a freshly imported impact effect to
            # whatever arbitrary Blender frame happened to be selected (e.g.
            # frame 22), because short sparks/flashes may already be dead there.
            # The next actual timeline change performs normal deterministic seek.
            rebuild_draw_batch()
        except Exception:
            pass
    log("=== IMPORT COMPLETED ===")
    return root_empty