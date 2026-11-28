# -*- coding: utf-8 -*-
from __future__ import annotations
import time
import traceback
import xml.etree.ElementTree as ET
import numpy as np
import bpy
from bpy.app.handlers import persistent

from .config import get_config, maybe_open_debug_console
from .schema_adapter import from_xml, install_editor_state, sync_editor_to_canonical
from .engine import ParticleSystem
from .renderer import from_xml as renderer_from_xml, make_packets, make_editor_preview_packets, blend_state, clear_gpu_cache
from .collision import make_resolver
from .guides import apply_emitter_guide

_SYSTEMS = {}
_DRAW_HANDLE = None
_DRAW_BATCH = None  # legacy compatibility; external renderer uses _DRAW_PACKETS
_SHADER = None
_DRAW_PACKETS = []
_DRAW_STATE_SIGNATURE = None  # retained for compatibility; no longer sampled every redraw
_RENDER_DIRTY = True
_REPAIRING = False
_LAST_FRAME = None
_LAST_REBUILD_MS = 0.0
_REGISTERED = False
_LAST_EMITTER_SAMPLE = {}
_LAST_VIEW_MATRIX = None
_LAST_VIEW_SIGNATURE = None


def enabled():
    return bool(get_config().enabled)


def _ancestor(obj, key):
    cur = obj
    while cur is not None:
        try:
            if cur.get(key):
                return cur
        except Exception:
            pass
        cur = getattr(cur, "parent", None)
    return None

def _branch_role(obj):
    cur = obj
    while cur is not None:
        try:
            role = cur.get("wot_eff_branch")
            if role:
                return str(role)
        except Exception:
            pass
        cur = getattr(cur, "parent", None)
    return ""

def _link_index(obj):
    """Internal EFF Actions/Influx pair index without exposing an Influx object in Blender."""
    cur = obj
    while cur is not None:
        try:
            if "wot_eff_link_index" in cur:
                return int(cur.get("wot_eff_link_index", 0) or 0)
            # Compatibility with .blend files imported by the older hierarchy.
            if cur.get("wot_eff_influx"):
                return int(cur.get("wot_eff_influx_index", 0) or 0)
        except Exception:
            pass
        cur = getattr(cur, "parent", None)
    return 0


# Compatibility alias for old callers/add-ons.
def _influx_index(obj):
    return _link_index(obj)

def _lod_object(obj):
    cur = obj
    while cur is not None:
        try:
            if cur.get("wot_vfx_lod") or ("f_near_clip" in cur or "f_far_clip" in cur):
                return cur
        except Exception:
            pass
        cur = getattr(cur, "parent", None)
    return None

def _camera_distance_to_system(scene, system):
    cam = getattr(scene, "camera", None)
    if cam is None:
        return 0.0
    try:
        cp=np.asarray(cam.matrix_world.translation[:],dtype=np.float32)
        if system.emitter_obj is not None:
            ep=np.asarray(system.emitter_obj.matrix_world.translation[:],dtype=np.float32)
        else:
            ep=system.emitter_origin()
        return float(np.linalg.norm(cp-ep))
    except Exception:
        return 0.0


def _camera_distance(scene, emitter_obj):
    """Compatibility helper used by the N-panel/LOD UI.

    Runtime systems use _camera_distance_to_system() so deleted emitters can use
    their frozen origin; UI callers still pass a Blender emitter object.
    """
    cam = getattr(scene, "camera", None)
    if cam is None or emitter_obj is None:
        return 0.0
    try:
        return float((cam.matrix_world.translation - emitter_obj.matrix_world.translation).length)
    except Exception:
        return 0.0

def _quality_allows(scene, lod):
    quality = str(getattr(scene, "wot_vfx_quality_override", "AUTO") or "AUTO").upper()
    if quality == "AUTO" or lod is None:
        return True
    # Modern files do not use one universal quality key name. Only filter when
    # the LOD actually contains an explicit quality-labelled mask; otherwise
    # preserve the source instead of guessing.
    matches = []
    try:
        for k in lod.keys():
            lk = str(k).lower()
            if "quality" in lk or any(x in lk for x in ("low", "medium", "high", "ultra")):
                matches.append((lk, bool(lod.get(k))))
    except Exception:
        return True
    if not matches:
        return True
    qmap = {"LOW": ("low",), "MEDIUM": ("medium", "med"), "HIGH": ("high",), "ULTRA": ("ultra", "maximum", "max")}
    needles = qmap.get(quality, ())
    tagged = [v for k, v in matches if any(n in k for n in needles)]
    return True if not tagged else any(tagged)

def _system_enabled_for_scene(scene, system):
    emitter = system.emitter_obj
    settings = system.settings_obj
    anchor = emitter or settings or system.instance_obj
    if anchor is None:
        return bool(system.has_live_particles())
    try:
        if settings is not None and bool(settings.get("ps_element_off", False)):
            return False
    except Exception:
        pass
    eff = _ancestor(anchor, "wot_eff_root")
    if eff is not None:
        active_role = str(eff.get("wot_eff_active_content", "deferred") or "deferred")
        role = _branch_role(anchor)
        if role and role != active_role:
            return False
        selected_link = int(eff.get("wot_eff_active_link", eff.get("wot_eff_active_influx", 1)) or 1)
        link_index = _link_index(anchor)
        if link_index and selected_link and link_index != selected_link:
            return False
    lod = _lod_object(anchor)
    if not _quality_allows(scene, lod):
        return False
    if lod is not None:
        actual = _camera_distance_to_system(scene, system)
        override = float(getattr(scene, "wot_vfx_lod_distance_override", 0.0) or 0.0)
        # Override is additive and can be negative, but effective LOD distance
        # never goes below zero. It does not move the camera or affect render Z.
        dist = max(0.0, actual + override)
        try: near = float(lod.get("f_near_clip", 0.0) or 0.0)
        except Exception: near = 0.0
        try: far = float(lod.get("f_far_clip", 1.0e30) or 1.0e30)
        except Exception: far = 1.0e30
        if far <= 0.0:
            far = 1.0e30
        if dist < near or dist > far:
            return False
    return True


def disable_legacy_modifier(settings_obj):
    cfg = get_config()
    if not cfg.enabled or not cfg.disable_legacy_geometry_nodes or settings_obj is None:
        return
    mod = settings_obj.modifiers.get("VFX_WoT_Controller") if hasattr(settings_obj, "modifiers") else None
    if mod is not None:
        mod.show_viewport = False
        mod.show_render = False
        settings_obj["wot_external_particle_engine"] = True
    try:
        settings_obj.hide_set(True)
    except Exception:
        pass


def register_emitter_from_xml(emitter_node, emitter_obj, settings_obj, instance_obj=None):
    if not enabled() or emitter_obj is None:
        return None
    try:
        install_editor_state(emitter_node, emitter_obj, settings_obj, instance_obj)
        apply_emitter_guide(emitter_obj, hide_default=True)
        spec = from_xml(emitter_node)
        key = f"{emitter_obj.name_full}:{emitter_obj.as_pointer()}"
        render_spec = renderer_from_xml(emitter_node)
        sys = ParticleSystem(spec, emitter_obj, key, settings_obj=settings_obj, instance_obj=instance_obj, seed=get_config().seed, render_spec=render_spec)
        _SYSTEMS[key] = sys
        # Store enough editor metadata on Blender datablocks for Undo/Redo to
        # reattach/rebuild the external NumPy system without Blender particles.
        source_xml = ET.tostring(emitter_node, encoding='unicode')
        for obj in (emitter_obj, settings_obj, instance_obj):
            if obj is None:
                continue
            obj["wot_particle_system_id"] = key
            obj["wot_particle_engine"] = "external_p4"
        settings_obj["wot_particle_source_xml"] = source_xml
        settings_obj["wot_particle_emitter_obj"] = emitter_obj.name
        if instance_obj is not None:
            settings_obj["wot_particle_instance_obj"] = instance_obj.name
        sys.capture_emitter_matrix()
        # Prime the exact effect start immediately. seek(0) now performs only
        # the one-time emission step, so an imported impact VFX has particles
        # before the user touches the timeline.
        try: sys.seek(0.0)
        except Exception: pass
        mark_renderer_dirty()
        if instance_obj is not None:
            # The Blender material/node graph is now an editor input surface,
            # not the live renderer. Hide its template plane by default so
            # Blender does not shade/evaluate it every frame. The focus-preview
            # operator can reveal it temporarily without changing user state.
            try: instance_obj.hide_set(True)
            except Exception: pass
            try: instance_obj.hide_render = True
            except Exception: pass
        if get_config().log_systems:
            print(f"[WoT Particle Engine] + {spec.name}: rate={spec.rate:g}, life={spec.particle_life_min:g}..{spec.particle_life_max:g}, cap={sys.capacity}")
        return sys
    except Exception as exc:
        print(f"[WoT Particle Engine] emitter registration failed: {exc}")
        traceback.print_exc()
        return None


def get_system_for_object(obj):
    if obj is None:
        return None
    key = obj.get("wot_particle_system_id") if hasattr(obj, "get") else None
    if key and key in _SYSTEMS:
        return _SYSTEMS[key]
    settings_name = obj.get("wot_particle_settings_obj", "") if hasattr(obj, "get") else ""
    emitter_name = obj.get("wot_particle_emitter_obj", "") if hasattr(obj, "get") else ""
    for s in _SYSTEMS.values():
        if obj == s.settings_obj or obj == s.instance_obj or obj == s.emitter_obj:
            return s
        if settings_name and s.settings_obj and s.settings_obj.name == settings_name:
            return s
        if emitter_name and s.emitter_obj and s.emitter_obj.name == emitter_name:
            return s
    return None


def get_related_objects(obj):
    s = get_system_for_object(obj)
    if s:
        return s.emitter_obj, s.settings_obj, s.instance_obj
    return None, None, None


def reset_system_for_object(obj):
    s = get_system_for_object(obj)
    if s:
        s.reset()
        mark_renderer_dirty()
        return True
    return False


def reset_all():
    for s in _SYSTEMS.values():
        s.reset()
    mark_renderer_dirty()


def sync_settings_to_canonical(settings_obj):
    sync_editor_to_canonical(settings_obj)


def _object_alive(obj):
    if obj is None:
        return False
    try:
        return bpy.data.objects.get(obj.name) is obj
    except Exception:
        return False


def _prune():
    """Detach deleted emitters but retain live NumPy particles until they expire."""
    dead=[]
    for k, system in tuple(_SYSTEMS.items()):
        if _object_alive(system.emitter_obj):
            system.capture_emitter_matrix()
        elif system.emitter_obj is not None:
            system.note_emitter_removed()
            _LAST_EMITTER_SAMPLE.pop(system.system_id, None)
        # Editor references may become invalid independently; do not touch them
        # unless Blender no longer owns the datablock.
        if system.settings_obj is not None and not _object_alive(system.settings_obj):
            system.settings_obj=None
        if system.instance_obj is not None and not _object_alive(system.instance_obj):
            system.instance_obj=None
        if system.emitter_obj is None and not system.has_live_particles():
            dead.append(k)
    for k in dead:
        _SYSTEMS.pop(k,None)
        _LAST_EMITTER_SAMPLE.pop(k,None)
    if dead:
        mark_renderer_dirty()


def _find_related_by_settings(settings):
    try:
        ename=str(settings.get('wot_particle_emitter_obj','') or '')
        iname=str(settings.get('wot_particle_instance_obj','') or '')
    except Exception:
        return None,None
    return bpy.data.objects.get(ename), bpy.data.objects.get(iname)


def _repair_registry(scene=None, resimulate=False):
    """Repair external systems after Blender Undo/Redo restores editor objects."""
    global _REPAIRING
    if _REPAIRING or not enabled():
        return False
    _REPAIRING=True
    changed=False
    try:
        settings_objects=[]
        for obj in tuple(bpy.data.objects):
            try:
                if obj.get('wot_particle_settings'):
                    settings_objects.append(obj)
            except Exception:
                pass
        for settings in settings_objects:
            emitter,instance=_find_related_by_settings(settings)
            if emitter is None:
                continue
            key=str(settings.get('wot_particle_system_id','') or emitter.get('wot_particle_system_id','') or '')
            system=_SYSTEMS.get(key) if key else None
            if system is not None:
                system.settings_obj=settings
                system.instance_obj=instance
                if system.emitter_obj is None or not _object_alive(system.emitter_obj):
                    system.reattach_emitter(emitter)
                    changed=True
                elif system.emitter_obj is not emitter:
                    system.reattach_emitter(emitter)
                    changed=True
                for obj in (emitter,settings,instance):
                    if obj is not None:
                        obj['wot_particle_system_id']=system.system_id
                continue
            source=str(settings.get('wot_particle_source_xml','') or '')
            if not source:
                continue
            try:
                node=ET.fromstring(source)
                spec=from_xml(node)
                render_spec=renderer_from_xml(node)
                if not key:
                    key=f"{emitter.name_full}:{emitter.as_pointer()}"
                system=ParticleSystem(spec,emitter,key,settings_obj=settings,instance_obj=instance,seed=get_config().seed,render_spec=render_spec)
                _SYSTEMS[key]=system
                for obj in (emitter,settings,instance):
                    if obj is not None:
                        obj['wot_particle_system_id']=key
                        obj['wot_particle_engine']='external_p4'
                disable_legacy_modifier(settings)
                try:
                    if instance is not None:
                        instance.hide_set(True); instance.hide_render=True
                except Exception:
                    pass
                changed=True
            except Exception as exc:
                if get_config().debug_console:
                    print('[WoT Particle Engine] registry repair failed:',exc)
        if changed and resimulate and scene is not None:
            target=_scene_time(scene)
            for system in tuple(_SYSTEMS.values()):
                try:
                    system.reset()
                    _update_wind(system)
                    system.seek(target,collision_resolver=make_resolver(system))
                except Exception:
                    pass
        if changed:
            mark_renderer_dirty()
        return changed
    finally:
        _REPAIRING=False

def _world_positions(system):
    return system.world_positions()


def _update_wind(system):
    wind = bpy.data.objects.get("Global_Wind_Emitter")
    if wind is None:
        system.wind_accel[:] = 0.0
        return
    try:
        strength = float(wind.get("wot_wind_strength", 1.0))
        # Plane normal/local +Z is the wind direction.
        wm = np.asarray(wind.matrix_world, dtype=np.float64)
        world_dir = wm[:3,2]
        n = np.linalg.norm(world_dir)
        if n > 1e-9: world_dir /= n
        em = np.asarray(system.emitter_matrix(), dtype=np.float64)
        R = em[:3,:3]
        if system.spec.local_particles:
            accel = world_dir @ np.linalg.inv(R).T
            ln = np.linalg.norm(accel)
            if ln > 1e-9: accel /= ln
        else:
            accel = world_dir
        system.wind_accel[:] = (accel * strength).astype(np.float32)
    except Exception:
        system.wind_accel[:] = 0.0


def mark_renderer_dirty(refresh_specs=False):
    global _RENDER_DIRTY
    _RENDER_DIRTY=True
    if refresh_specs:
        for system in tuple(_SYSTEMS.values()):
            system.render_inputs_dirty=True

def rebuild_draw_batch(view_matrix=None):
    global _DRAW_BATCH, _DRAW_PACKETS, _DRAW_STATE_SIGNATURE, _LAST_REBUILD_MS, _RENDER_DIRTY, _LAST_VIEW_MATRIX
    if not enabled():
        _DRAW_BATCH = None
        _DRAW_PACKETS = []
        _DRAW_STATE_SIGNATURE = None
        _RENDER_DIRTY = False
        return
    t0 = time.perf_counter()
    _prune()
    scene = bpy.context.scene
    if view_matrix is None:
        view_matrix = _LAST_VIEW_MATRIX
    else:
        try: _LAST_VIEW_MATRIX = view_matrix.copy()
        except Exception: _LAST_VIEW_MATRIX = view_matrix
    all_systems = tuple(_SYSTEMS.values())
    active_systems = [s for s in all_systems if _system_enabled_for_scene(scene, s)]
    try:
        packets = make_packets(active_systems, scene, view_matrix=view_matrix)
        # Instance templates are editor-only Blender meshes. If the user reveals
        # one, draw its texture/atlas frame through the external GPU renderer
        # instead of Blender's BSDF/material preview.
        packets.extend(make_editor_preview_packets(all_systems, scene))
    except Exception as exc:
        packets = []
        if get_config().debug_console:
            print("[WoT Particle Renderer] batch build error:", exc)
            traceback.print_exc()
    _DRAW_PACKETS = packets
    _DRAW_STATE_SIGNATURE = None
    _DRAW_BATCH = None
    _RENDER_DIRTY = False
    _LAST_REBUILD_MS = (time.perf_counter() - t0) * 1000.0


def draw_callback():
    global _RENDER_DIRTY, _LAST_VIEW_MATRIX, _LAST_VIEW_SIGNATURE
    # The optimized redraw path still needs the active scene for animation-time
    # uniforms. Losing this local made every textured packet fail silently.
    try:
        scene = bpy.context.scene
    except Exception:
        return
    region_data = getattr(bpy.context, "region_data", None)
    view_matrix = getattr(region_data, "view_matrix", None)
    vp = getattr(region_data, "perspective_matrix", None)

    # Camera-facing billboards follow the actual RegionView3D, not scene.camera.
    # Rebuild only when the 16-float view transform changes; stationary redraws
    # still reuse the GPU batches and do not re-read material/node inputs.
    if view_matrix is not None:
        try:
            view_sig = tuple(round(float(v), 6) for row in view_matrix for v in row)
        except Exception:
            view_sig = None
        if view_sig is not None and view_sig != _LAST_VIEW_SIGNATURE:
            _LAST_VIEW_SIGNATURE = view_sig
            try: _LAST_VIEW_MATRIX = view_matrix.copy()
            except Exception: _LAST_VIEW_MATRIX = view_matrix
            _RENDER_DIRTY = True

    if _RENDER_DIRTY:
        try:
            rebuild_draw_batch(view_matrix=_LAST_VIEW_MATRIX)
        except Exception:
            pass
    if not _DRAW_PACKETS:
        return
    try:
        import gpu
        gpu.state.depth_test_set('LESS_EQUAL')
        for mode, batch, shader, texture, spec in tuple(_DRAW_PACKETS):
            try:
                gpu.state.blend_set(blend_state(spec))
                gpu.state.depth_mask_set(spec.blend.upper() == 'SOLID')
                if mode == 'TEXTURE':
                    # POST_VIEW normally provides region_data. A missing view
                    # matrix must not leave a stale matrix in the custom shader.
                    if vp is None:
                        continue
                    shader.bind()
                    shader.uniform_float("viewProjectionMatrix", vp)
                    shader.uniform_float("alphaCutoff", float(spec.solid_threshold if spec.blend.upper() == 'SOLID' else 0.0))
                    shader.uniform_float("animTime", float(_scene_time(scene)))
                    shader.uniform_float("distortionStrength", float(spec.distortion_strength if str(spec.renderer_kind).upper() == 'DISTORTION' else 0.0))
                    shader.uniform_sampler("img_input", texture)
                    batch.draw(shader)
                else:
                    batch.draw(shader)
            except Exception as exc:
                if get_config().debug_console:
                    print("[WoT Particle Renderer] draw packet error:", exc)
        gpu.state.depth_mask_set(True)
        gpu.state.blend_set('NONE')
        gpu.state.depth_test_set('NONE')
    except Exception:
        pass

def _scene_time(scene):
    fps = float(scene.render.fps) / max(float(scene.render.fps_base), 1e-8)
    return max(0.0, (float(scene.frame_current) - float(scene.frame_start)) / max(fps, 1e-8))


@persistent
def frame_change_post(scene, depsgraph=None):
    global _LAST_FRAME
    if not enabled():
        return
    target = _scene_time(scene)
    t0 = time.perf_counter()
    fps = float(scene.render.fps) / max(float(scene.render.fps_base), 1e-8)
    _prune()
    _repair_registry(scene, resimulate=False)
    for s in tuple(_SYSTEMS.values()):
        try:
            if not _system_enabled_for_scene(scene, s):
                continue
            # Dynamic emitter transform: non-local particles stay in world space;
            # local particles continue following the emitter.  Optional momentum
            # inheritance is preview-only until a modern Influx field is proven.
            if s.emitter_obj is not None and _object_alive(s.emitter_obj):
                try:
                    s.capture_emitter_matrix()
                    cur = s.emitter_origin()
                    sample = _LAST_EMITTER_SAMPLE.get(s.system_id)
                    if sample is not None and target > sample[0] + 1e-8:
                        s.emitter_velocity_world[:] = (cur - sample[1]) / float(target - sample[0])
                    else:
                        s.emitter_velocity_world[:] = 0.0
                    _LAST_EMITTER_SAMPLE[s.system_id] = (target, cur.copy())
                except Exception:
                    s.emitter_velocity_world[:] = 0.0
            else:
                s.emitter_velocity_world[:] = 0.0
            _update_wind(s)
            resolver = make_resolver(s)
            s.seek(target, collision_resolver=resolver)
        except Exception as exc:
            if get_config().debug_console:
                print("[WoT Particle Engine] seek error:", exc)
                traceback.print_exc()
    rebuild_draw_batch()
    _LAST_FRAME = scene.frame_current
    if get_config().profiling:
        alive = sum(int(np.count_nonzero(s.alive)) for s in _SYSTEMS.values())
        sim_ms = (time.perf_counter() - t0) * 1000.0
        print(f"[WoT Particle Engine] frame={scene.frame_current} systems={len(_SYSTEMS)} alive={alive} sim+upload={sim_ms:.3f} ms upload={_LAST_REBUILD_MS:.3f} ms")


@persistent
def load_post(_dummy):
    clear_all()
    # New .blend files retain source XML on settings objects; reconstruct the
    # external engine after Blender finishes restoring datablocks.
    try:
        _repair_registry(bpy.context.scene, resimulate=True)
        rebuild_draw_batch()
    except Exception:
        pass


@persistent
def undo_post(_dummy):
    try:
        _repair_registry(bpy.context.scene, resimulate=True)
        mark_renderer_dirty()
    except Exception:
        pass


@persistent
def redo_post(_dummy):
    undo_post(_dummy)


@persistent
def depsgraph_update_post(scene, depsgraph):
    if not _SYSTEMS:
        return
    relevant=False
    try:
        for update in depsgraph.updates:
            data=update.id
            if isinstance(data,bpy.types.Mesh):
                try:
                    from .renderer import invalidate_editor_cache
                    invalidate_editor_cache(data)
                except Exception:
                    pass
                relevant=True
            elif isinstance(data,(bpy.types.Object,bpy.types.Material,bpy.types.NodeTree,bpy.types.Image)):
                relevant=True
    except Exception:
        relevant=True
    if relevant:
        _repair_registry(scene,resimulate=False)
        mark_renderer_dirty(refresh_specs=True)


def clear_all():
    global _DRAW_BATCH, _DRAW_PACKETS, _DRAW_STATE_SIGNATURE, _LAST_FRAME, _RENDER_DIRTY, _LAST_VIEW_MATRIX, _LAST_VIEW_SIGNATURE
    _SYSTEMS.clear()
    _LAST_EMITTER_SAMPLE.clear()
    _DRAW_BATCH = None
    _DRAW_PACKETS = []
    _DRAW_STATE_SIGNATURE = None
    _RENDER_DIRTY = True
    _LAST_VIEW_MATRIX = None
    _LAST_VIEW_SIGNATURE = None
    clear_gpu_cache()
    _LAST_FRAME = None


def register():
    global _REGISTERED, _DRAW_HANDLE
    if _REGISTERED:
        return
    maybe_open_debug_console()
    cfg = get_config(refresh=True)
    if not cfg.enabled:
        print("[WoT Particle Engine] disabled by config.ini")
        _REGISTERED = True
        return
    try:
        import bpy.types
        _DRAW_HANDLE = bpy.types.SpaceView3D.draw_handler_add(draw_callback, (), 'WINDOW', 'POST_VIEW')
    except Exception as exc:
        _DRAW_HANDLE = None
        print("[WoT Particle Engine] draw handler unavailable:", exc)
    if frame_change_post not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(frame_change_post)
    if load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(load_post)
    if undo_post not in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.append(undo_post)
    if redo_post not in bpy.app.handlers.redo_post:
        bpy.app.handlers.redo_post.append(redo_post)
    if depsgraph_update_post not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(depsgraph_update_post)

    from . import ui
    ui.register()

    _REGISTERED = True
    print(f"[WoT Particle Engine] P4 registered; physics=numpy_cpu renderer=external_gpu fixed_dt={cfg.fixed_timestep:.6f}s")


def unregister():
    global _REGISTERED, _DRAW_HANDLE
    try:
        from . import ui
        ui.unregister()
    except Exception:
        pass
    try:
        if frame_change_post in bpy.app.handlers.frame_change_post:
            bpy.app.handlers.frame_change_post.remove(frame_change_post)
    except Exception:
        pass
    try:
        if load_post in bpy.app.handlers.load_post:
            bpy.app.handlers.load_post.remove(load_post)
    except Exception:
        pass
    for handler_list, fn in ((bpy.app.handlers.undo_post, undo_post), (bpy.app.handlers.redo_post, redo_post), (bpy.app.handlers.depsgraph_update_post, depsgraph_update_post)):
        try:
            if fn in handler_list:
                handler_list.remove(fn)
        except Exception:
            pass
    if _DRAW_HANDLE is not None:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(_DRAW_HANDLE, 'WINDOW')
        except Exception:
            pass
    _DRAW_HANDLE = None
    clear_all()
    _REGISTERED = False
    print("[WoT Particle Engine] unregistered")
