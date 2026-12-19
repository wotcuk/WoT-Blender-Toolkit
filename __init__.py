# -*- coding: utf-8 -*-
"""SkepticalFox 2015-2024 & Wotcuk (03.07.2026)"""

bl_info = {
    "name": "BigWorld Model + Prefab + VFX/EFF Editor",
    "author": "SkepticalFox & Wotcuk",
    "version": (3,0,0),
    "blender": (4, 3, 0),
    "location": "File > Import-Export",
    "description": "BigWorld Model and Effect Import/Export plugin",
    "warning": "Test version",
    "wiki_url": "https://kr.cm/f/t/28240/",
    "category": "Import-Export",
}

import logging
import os
import traceback
import tempfile
import re
import zipfile
import glob
import bpy
import bpy.utils.previews

from itertools import groupby
from pathlib import Path
from io import BytesIO
from xml.etree import ElementTree as ET
from bpy.app.handlers import persistent
from bpy_extras.io_utils import ExportHelper, ImportHelper
from mathutils import Vector, Matrix

try:
    from .common.consts import visual_property_descr_dict
    from .common.XmlUnpacker import XmlUnpacker
    from .common.blender_compat import keymap_by_space_type
    from .export_bw_primitives import BigWorldModelExporter
    from .export_bw_primitives_processed import BigWorldModelExporterProcessed
    from .export_bw_primitives_skinned import BigWorldModelExporterSkinned
    from .export_bw_primitives_skinned_processed import BigWorldModelExporterSkinnedProcessed
    from .import_bw_primitives import load_bw_primitive_from_file 
    from .import_bw_primitives_textured import load_bw_primitive_textured 
    from .loadctree import ctree_load
    from .file_finder import WoTFileFinder
    from .material_catalog import property_names as wot_catalog_property_names
    from .material_catalog import normalize_shader as wot_catalog_normalize_shader
    from .wot_material_state import (
        WOTMaterialVisualProperty,
        PROP_TYPES as WOT_MATERIAL_PROP_TYPES,
        add_property_nodes as wot_add_property_nodes,
        remove_property_nodes as wot_remove_property_nodes,
        find_property_nodes as wot_find_property_nodes,
        find_item as wot_find_material_item,
        image_name_to_dds as wot_image_name_to_dds,
        migrate_legacy_material as wot_migrate_legacy_material,
        resource_dir_from_selected_directory as wot_resource_dir_from_selected_directory,
        sync_material_schema as wot_sync_material_schema,
        texture_node as wot_texture_node,
    )

except ImportError as e:
    print(f"[BigWorld Import] Module Import Error: {e}")
    
try:
    from . import prefab as wot_prefab
except Exception as e:
    wot_prefab = None
    print(f"[WoT Prefab] Module Import Error: {e}")


try:
    from . import sound_io as wot_sound_io
except Exception as e:
    wot_sound_io = None
    print(f"[WoT Sound IO] Module Import Error: {e}")

try:
    from . import vfx_io as wot_vfx_io
except Exception as e:
    wot_vfx_io = None
    print(f"[WoT VFX/EFF] Module Import Error: {e}")

try:
    from . import seq_io as wot_seq_io
except Exception as e:
    wot_seq_io = None
    print(f"[WoT Sequence IO] Module Import Error: {e}")

try:
    from . import animation_io as wot_animation_io
except Exception as e:
    wot_animation_io = None
    print(f"[WoT Animation IO] Module Import Error: {e}")

try:
    from . import wot_vfs
except Exception as e:
    wot_vfs = None
    print(f'[WoT VFS] Import error: {e}')

try:
    from . import havok_io as wot_havok
except Exception as e:
    wot_havok = None
    print('[WoT Havok] Integration import error:', e)

try:
    from . import segmented_chassis as wot_segmented_chassis
except Exception as e:
    wot_segmented_chassis = None
    print(f"[WoT Segmented Chassis] Module Import Error: {e}")

try:
    from .wot_display_localization import (
        clear_cache as clear_wot_display_localization_cache,
        resolve_skin_label as resolve_wot_skin_label,
        resolve_skin_labels as resolve_wot_skin_labels,
        resolve_vehicle_label as resolve_wot_vehicle_label,
        vehicle_localization_key as wot_vehicle_localization_key,
    )
except Exception as e:
    print(f"[WoT UI Localization] Module Import Error: {e}")

    def clear_wot_display_localization_cache():
        pass

    def wot_vehicle_localization_key(nation, internal_name):
        domain = 'gb_vehicles' if str(nation).lower() == 'uk' else f'{nation}_vehicles'
        return f'#{domain}:{internal_name}'

    def resolve_wot_vehicle_label(game_path, nation, internal_name, localization_key=''):
        return str(internal_name or '')

    def resolve_wot_skin_label(game_path, skin_id, nation='', tank_id=''):
        return str(skin_id or '')

    def resolve_wot_skin_labels(game_path, nation, skin_ids, tank_id=''):
        return {str(s or ''): str(s or '') for s in skin_ids}

logging.basicConfig()
logger = logging.getLogger(__name__)

# --- GLOBAL FINDER ---
_global_finder = WoTFileFinder()

# WOT_VFX_EFF_REORG_V1: VFX/EFF file flow lives in ./vfx_io

# --- MENU FUNCTIONS ---
def menu_func_import_ctree(self, context):
    self.layout.operator(Import_From_CtreeFile.bl_idname, text="BigWorld (.ctree)")

def menu_func_import(self, context):
    self.layout.operator(Import_From_ModelFile.bl_idname, text="BigWorld (.model)")
    if wot_havok is not None:
        self.layout.operator('import_scene.bigworld_havok', text='WoT Havok (.havok)')



def menu_func_export(self, context):
    """Always expose both model exporters; context only controls availability."""
    obj = context.active_object
    quick_ok = bool(
        (obj is not None and obj.type == 'EMPTY'
         and "bw_export_base_path" in obj
         and not (obj.get("wot_havok_tank_root") and obj.get("wot_havok_simple_import")))
        or (wot_havok is not None and wot_havok.is_editable_havok_armature(wot_havok.export_owner(obj)))
    )

    linked = None
    if wot_havok is not None:
        from .havok_io.havok_visual_bundle import linked_armature
        linked = linked_armature(obj)
    # Preserve the old mutually-exclusive behavior for unlinked assets:
    # tank-root EMPTY -> quick LOD exporter
    # normal EMPTY/ARMATURE -> manual exporter
    manual_ok = bool(
        obj is not None
        and obj.type in {'EMPTY', 'ARMATURE'}
        and not obj.get('hk_easy_box')
        and not quick_ok
        and not (wot_havok is not None and wot_havok.is_havok_armature(obj))
    )

    manual_ok = manual_ok or linked is not None

    row = self.layout.row()
    row.enabled = quick_ok
    op = row.operator(
        Export_WoT_Tank_Quick.bl_idname,
        text=("WoT Havok Quick Export (res_mods)" if obj is not None and (obj.get("wot_havok_tank_root") or (wot_havok is not None and wot_havok.export_owner(obj) is not None)) else "BigWorld Tank Export / LOD (.model)"),
    )
    op.show_dialog = True

    row = self.layout.row()
    row.enabled = manual_ok
    row.operator(
        Export_ModelFile.bl_idname,
        text="BigWorld Manual Export (.model)",
    )
    if wot_havok is not None:
        row = self.layout.row()
        row.enabled = wot_havok.can_export_scene(context)
        row.operator('export_scene.bigworld_havok', text='WoT Havok (.havok)')
        row = self.layout.row()
        row.enabled = linked is not None
        row.operator(Export_DynamicVisual.bl_idname, text='BigWorld Dynamic Visual (.havok)')

# --- TANK DATABASE & ICONS ---
custom_icons = None
tank_db = {}
cached_tiers = []
cached_nations = set()
ROMAN_NUMERALS = {"01": "I", "02": "II", "03": "III", "04": "IV", "05": "V", 
                  "06": "VI", "07": "VII", "08": "VIII", "09": "IX", "10": "X", "11": "XI"}

def scan_wot_packages(game_path):
    global tank_db, cached_tiers, cached_nations
    tank_db.clear()
    cached_tiers.clear()
    
    packages_dir = os.path.join(game_path, "res", "packages")
    scripts_pkg = os.path.join(packages_dir, "scripts.pkg")
    if not os.path.exists(scripts_pkg): 
        return False

    unpacker = XmlUnpacker()
    found_tiers = set()

    try:
        with zipfile.ZipFile(scripts_pkg, 'r') as z:
            list_files = [f for f in z.namelist() if f.startswith('scripts/item_defs/vehicles/') and f.endswith('/list.xml')]
            for xml_file in list_files:
                nation = xml_file.split('/')[3] 
                with z.open(xml_file) as f:
                    raw_data = f.read()
                    if b"<root" in raw_data[:100]: 
                        root = ET.fromstring(raw_data)
                    else: 
                        root = unpacker.read(BytesIO(raw_data))

                    if root is None: continue

                    for vehicle_node in root:
                        if vehicle_node.tag in ('xmlns:xmlref', 'userString'): continue
                        
                        tank_id = vehicle_node.tag 
                        tags_node = vehicle_node.find("tags")
                        level_node = vehicle_node.find("level")

                        if tags_node is not None and level_node is not None and tags_node.text:
                            level = int(level_node.text.strip())
                            lvl_str = f"{level:02d}"
                            tags_text = tags_node.text
                            v_type = "unknown"
                            for tc in ["lightTank", "mediumTank", "heavyTank", "AT-SPG", "SPG"]:
                                if tc in tags_text:
                                    v_type = tc
                                    break

                            is_locked = False
                            not_in_shop = vehicle_node.find("notInShop")
                            if not_in_shop is not None and not_in_shop.text and "true" in not_in_shop.text.lower():
                                is_locked = True

                            # Keep WoT's native localization key.  Translation is
                            # intentionally deferred until the UI row is drawn.
                            user_string = (vehicle_node.findtext("userString") or "").strip()
                            localization_key = user_string or wot_vehicle_localization_key(nation, tank_id)

                            if lvl_str not in tank_db: tank_db[lvl_str] = {}
                            if nation not in tank_db[lvl_str]: tank_db[lvl_str][nation] = {}
                            if v_type not in tank_db[lvl_str][nation]: tank_db[lvl_str][nation][v_type] = []

                            tank_db[lvl_str][nation][v_type].append((tank_id, localization_key, is_locked))
                            found_tiers.add(lvl_str)
                            
    except Exception as e:
        logger.error(f"[WoT Scanner] Error: {e}")

    for lvl in sorted(found_tiers):
        roman = ROMAN_NUMERALS.get(lvl, str(int(lvl)))
        cached_tiers.append((lvl, roman, f"Tier {roman}"))
    return True
    
# --- DYNAMIC SKIN & PART SCANNER  ---
tank_xml_cache = {
    "hull": {},
    "chassis": [],
    "turrets": [],
    "skins": ["default"],
    "lods": ["lod0"],
    "xml_resource": "",
    "xml_source_path": "",
}

def _wot_ui_game_path(context=None):
    try:
        ctx = context or bpy.context
        return ctx.preferences.addons[__package__].preferences.wot_game_path
    except Exception:
        return ""

# Blender's dynamic EnumProperty retains pointers to callback strings.
# Keep every returned string alive even after tank/catalog caches are rebuilt.
# Retain the pool on importlib.reload as well; never clear it on tank changes.
if "_wot_enum_strings" not in globals():
    _wot_enum_strings = {}


def _wot_stable_enum(items):
    return [tuple(_wot_enum_strings.setdefault(value, value)
                  if isinstance(value, str) else value for value in item)
            for item in items]


def get_chassis_items(self, context):
    context = context or bpy.context
    items = []
    game_path = _wot_ui_game_path(context)
    nation = getattr(getattr(context, "scene", None), "wot_selected_nation", "")
    for i, ch in enumerate(tank_xml_cache.get("chassis", [])):
        internal = ch.get('name', 'Unknown')
        visible = resolve_wot_vehicle_label(game_path, nation, internal, ch.get('loc_key', ''))
        items.append((str(i), f"Part {i} ({visible})", ""))
    return _wot_stable_enum(items or [("0", "None", "")])

def get_turret_items(self, context):
    context = context or bpy.context
    items = []
    game_path = _wot_ui_game_path(context)
    nation = getattr(getattr(context, "scene", None), "wot_selected_nation", "")
    for i, tur in enumerate(tank_xml_cache.get("turrets", [])):
        internal = tur.get('name', 'Unknown')
        visible = resolve_wot_vehicle_label(game_path, nation, internal, tur.get('loc_key', ''))
        items.append((str(i), f"Part {i} ({visible})", ""))
    return _wot_stable_enum(items or [("0", "None", "")])

def get_gun_items(self, context):
    context = context or bpy.context
    scn = context.scene
    selected = str(getattr(scn, "wot_turret_index", "0") or "0")
    turret_idx = int(selected) if selected.isdecimal() else 0
    items = []
    game_path = _wot_ui_game_path(context)
    nation = getattr(scn, "wot_selected_nation", "")
    turrets = tank_xml_cache.get("turrets", [])
    if turrets:
        if not 0 <= turret_idx < len(turrets):
            turret_idx = 0
        guns = turrets[turret_idx].get("guns", [])
        for i, gun in enumerate(guns):
            internal = gun.get('name', 'Unknown')
            visible = resolve_wot_vehicle_label(game_path, nation, internal, gun.get('loc_key', ''))
            items.append((str(i), f"Part {i} ({visible})", ""))
    return _wot_stable_enum(items or [("0", "None", "")])

def get_dynamic_skins(self, context):
    context = context or bpy.context
    game_path = _wot_ui_game_path(context)
    scn = context.scene
    nation = getattr(scn, "wot_selected_nation", "")
    tank_id = ""
    try:
        if scn.wot_tank_list and 0 <= scn.wot_tank_list_index < len(scn.wot_tank_list):
            tank_id = scn.wot_tank_list[scn.wot_tank_list_index].tank_id
    except Exception:
        pass
    skins = tank_xml_cache.get("skins", ["default"])
    labels = resolve_wot_skin_labels(game_path, nation, skins, tank_id)
    return _wot_stable_enum([(s, labels.get(s, s), "") for s in skins])

def get_dynamic_lods(self, context):
    lods = tank_xml_cache.get("lods", ["lod0"])
    return _wot_stable_enum([(l, l, "") for l in lods])

def update_tank_parts(self, context):
    scn = context.scene
    try:
        turret_idx = int(scn.wot_turret_index) if scn.wot_turret_index.isdigit() else 0
        turrets = tank_xml_cache.get("turrets", [])
        if turrets and turret_idx < len(turrets):
            guns = turrets[turret_idx].get("guns", [])
            current_gun_idx = int(scn.wot_gun_index) if scn.wot_gun_index.isdigit() else 0
            if current_gun_idx >= len(guns):
                scn.wot_gun_index = "0"
    except:
        pass

def analyze_tank_structure(self, context):
    global tank_xml_cache
    tank_xml_cache = {"hull": {}, "chassis": [], "turrets": [], "skins": set(["default"]), "lods": set(["lod0"]), "xml_resource": "", "xml_source_path": ""}
    
    scn = context.scene
    if not scn.wot_tank_list or scn.wot_tank_list_index < 0: return

    tank_id = scn.wot_tank_list[scn.wot_tank_list_index].tank_id
    nation = scn.wot_selected_nation 
    
    internal_xml_path = f"scripts/item_defs/vehicles/{nation}/{tank_id}.xml"
    xml_file_path = _global_finder.find(target_file=f"{tank_id}.xml", base_dir="", internal_path=internal_xml_path, context_pkg="scripts.pkg")
    
    if not xml_file_path: 
        print(f"[WoT XML Error] XML Dosyası Bulunamadı: {internal_xml_path}")
        return

    tank_xml_cache["xml_resource"] = internal_xml_path.replace("\\", "/")
    tank_xml_cache["xml_source_path"] = os.path.abspath(str(xml_file_path))

    try:
        with open(xml_file_path, "rb") as f:
            raw_data = f.read()
            if b"<root" in raw_data[:100]:
                root = ET.fromstring(raw_data)
            else:
                unpacker = XmlUnpacker()
                root = unpacker.read(BytesIO(raw_data))
                
        if root is None: return

        def extract_models(node):
            models_node = node.find("models")
            if models_node is None: return {}
            
            data = {
                "default": {
                    "undamaged": models_node.findtext("undamaged", "").strip(),
                    "destroyed": models_node.findtext("destroyed", "").strip(),
                    "exploded": models_node.findtext("exploded", "").strip()
                },
                "sets": {}
            }
            sets_node = models_node.find("sets")
            if sets_node is not None:
                for skin_node in sets_node:
                    skin_name = skin_node.tag
                    tank_xml_cache["skins"].add(skin_name)
                    data["sets"][skin_name] = {
                        "undamaged": skin_node.findtext("undamaged", "").strip(),
                        "destroyed": skin_node.findtext("destroyed", "").strip(),
                        "exploded": skin_node.findtext("exploded", "").strip()
                    }
            return data

        # 1. Hull 
        hull_node = root.find("hull")
        if hull_node is not None:
            tank_xml_cache["hull"] = extract_models(hull_node)

        # 2. Chassis 
        chassis_root = root.find("chassis")
        if chassis_root is not None:
            for ch_node in chassis_root:
                if ch_node.tag in ('xmlns:xmlref', 'userString', 'shared'): continue
                try:
                    from .segmented_chassis import parse_chassis_spline_desc
                    spline_desc = parse_chassis_spline_desc(ch_node)
                except Exception as spline_exc:
                    print(f"[WoT Segmented Chassis] splineDesc parse warning ({ch_node.tag}): {spline_exc}")
                    spline_desc = []

                tank_xml_cache["chassis"].append({
                    "name": ch_node.tag,
                    "loc_key": (ch_node.findtext("userString") or "").strip() or wot_vehicle_localization_key(nation, ch_node.tag),
                    "models": extract_models(ch_node),
                    "spline_desc": spline_desc,
                })

        # 3. Turrets & Guns 
        turrets_root = root.find("turrets0")
        if turrets_root is not None:
            for tur_node in turrets_root:
                if tur_node.tag in ('xmlns:xmlref', 'userString', 'shared'): continue
                
                turret_data = {
                    "name": tur_node.tag,
                    "loc_key": (tur_node.findtext("userString") or "").strip() or wot_vehicle_localization_key(nation, tur_node.tag),
                    "models": extract_models(tur_node),
                    "guns": []
                }
                
                guns_root = tur_node.find("guns")
                if guns_root is not None:
                    for gun_node in guns_root:
                        if gun_node.tag in ('xmlns:xmlref', 'userString', 'shared'): continue
                        turret_data["guns"].append({
                            "name": gun_node.tag,
                            "loc_key": (gun_node.findtext("userString") or "").strip() or wot_vehicle_localization_key(nation, gun_node.tag),
                            "models": extract_models(gun_node)
                        })
                
                tank_xml_cache["turrets"].append(turret_data)

        # 4. LOD
        hull_undamaged = tank_xml_cache["hull"].get("default", {}).get("undamaged", "")
        if hull_undamaged:
            lod_base_dir = os.path.dirname(hull_undamaged) 
            state_dir_path = lod_base_dir.replace("lod0", "").rstrip("/")
            
            prefs = bpy.context.preferences.addons[__package__].preferences
            packages_dir = os.path.join(prefs.wot_game_path, "res", "packages")
            tier = context.scene.wot_selected_tier
            pkgs_to_check = glob.glob(os.path.join(packages_dir, f"vehicles_level_{tier}*.pkg"))
            
            found_lods = set(["lod0"])
            for pkg in pkgs_to_check:
                try:
                    with zipfile.ZipFile(pkg, 'r') as z:
                        for name in z.namelist():
                            if name.startswith(state_dir_path) and "/lod" in name:
                                parts = name.split('/')
                                for part in parts:
                                    if part.startswith("lod"): found_lods.add(part)
                except: pass
            
            tank_xml_cache["lods"] = sorted(list(found_lods))

    except Exception as e:
        import traceback
        print(f"[WoT XML Parser Error] {e}")
        traceback.print_exc()
        
    tank_xml_cache["skins"] = sorted(list(tank_xml_cache["skins"]))

    # Reset only after all variant lists have been constructed. Tanks without
    # 3D skins must also get valid Chassis/Turret/Gun indices.
    for prop, value in (("wot_chassis_index", "0"), ("wot_turret_index", "0"),
                        ("wot_gun_index", "0"), ("wot_selected_skin", "default"),
                        ("wot_selected_lod", "lod0")):
        try:
            setattr(scn, prop, value)
        except (AttributeError, TypeError, ValueError):
            pass

def update_tank_list(self, context):
    scn = context.scene
    scn.wot_tank_list.clear() 
    t, n, v = scn.wot_selected_tier, scn.wot_selected_nation, scn.wot_selected_type
    
    if not tank_db or t not in tank_db or n not in tank_db[t] or v not in tank_db[t][n]: return
        
    for tank_id, localization_key, is_locked in sorted(tank_db[t][n][v], key=lambda x: x[0]):
        item = scn.wot_tank_list.add()
        item.tank_id = tank_id
        item.display_name = tank_id
        item.localization_key = localization_key
        item.is_locked = is_locked
        
    scn.wot_tank_list_index = 0 
    analyze_tank_structure(None, context)

def update_tank_list(self, context):
    scn = context.scene
    scn.wot_tank_list.clear() 
    t, n, v = scn.wot_selected_tier, scn.wot_selected_nation, scn.wot_selected_type
    
    if not tank_db or t not in tank_db or n not in tank_db[t] or v not in tank_db[t][n]: return
        
    for tank_id, localization_key, is_locked in sorted(tank_db[t][n][v], key=lambda x: x[0]):
        item = scn.wot_tank_list.add()
        item.tank_id = tank_id
        item.display_name = tank_id
        item.localization_key = localization_key
        item.is_locked = is_locked
        
    scn.wot_tank_list_index = 0 
    analyze_tank_structure(None, context)

def get_dynamic_tiers(self, context):
    return _wot_stable_enum(cached_tiers or [("NONE", "None", "")])

FIXED_NATIONS = ['china', 'czech', 'france', 'germany', 'italy', 'japan', 'poland', 'sweden', 'uk', 'usa', 'ussr']

NATION_ICON_MAP = {
    'usa': 'american', 'ussr': 'russian', 'uk': 'british', 'germany': 'german',
    'france': 'french', 'china': 'chinese', 'czech': 'czech', 'italy': 'italy',
    'japan': 'japan', 'poland': 'poland', 'sweden': 'sweden'
}

def get_static_nations(self, context):
    global custom_icons
    items = []
    for i, nat in enumerate(FIXED_NATIONS): 
        icon_name = NATION_ICON_MAP.get(nat, nat)
        if custom_icons and icon_name in custom_icons:
            icon_id = custom_icons[icon_name].icon_id
            name_display = "" 
        else:
            icon_id = 0
            name_display = nat.capitalize() 
        items.append((nat, name_display, f"{nat.capitalize()}", icon_id, i))
    return _wot_stable_enum(items)

def get_static_types(self, context):
    global custom_icons
    base_types = [
        ("lightTank", "Light Tank"), 
        ("mediumTank", "Medium Tank"), 
        ("heavyTank", "Heavy Tank"), 
        ("AT-SPG", "Tank Destroyer"), 
        ("SPG", "SPG")
    ]
    items = []
    for i, (v_id, v_desc) in enumerate(base_types):
        if custom_icons and v_id in custom_icons:
            icon_id = custom_icons[v_id].icon_id
            name_display = ""
        else:
            icon_id = 0
            name_display = v_desc
        items.append((v_id, name_display, v_desc, icon_id, i))
    return _wot_stable_enum(items)

# --- PATH VALIDATION & PREFERENCES ---
def update_game_path_pref(self, context):
    clear_wot_display_localization_cache()
    packages_dir = os.path.join(self.wot_game_path, "res", "packages")
    if os.path.exists(packages_dir):
        bpy.context.scene.wot_is_path_valid = True
        scan_wot_packages(self.wot_game_path)
    else:
        bpy.context.scene.wot_is_path_valid = False

class WoT_AddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    wot_use_jit_compiler: bpy.props.BoolProperty(
        name="Use Jit Compiler (WG's Unified editor)",
        description="Açık: WG'nin aracı ile derler. Kapalı: Dahili yeni Python Packer kullanır.",
        default=False
    )
    wot_game_path: bpy.props.StringProperty(
        name="Game Path",
        subtype='DIR_PATH',
        default=r"C:\Games\World_of_Tanks_EU",
        update=update_game_path_pref
    )
    wot_asset_pipeline_path: bpy.props.StringProperty(
        name="Asset Pipeline Path",
        subtype='DIR_PATH',
        default=r"C:\BigWorld\asset_pipeline",
        description="batch_compiler.exe'nin bulunduğu asset_pipeline klasörü"
    )
    wot_mem_target_file: bpy.props.StringProperty(
        name="Target .vfxbin (Memory Inject)",
        subtype='FILE_PATH',
        description="Bellekte aranacak orijinal .vfxbin dosyası"
    )
    
    def draw(self, context):
        layout = self.layout
        layout.prop(self, "wot_game_path")
        layout.prop(self, "wot_use_jit_compiler")
        
        if self.wot_use_jit_compiler:
            layout.prop(self, "wot_asset_pipeline_path")
            
        layout.prop(self, "wot_mem_target_file")
        
        if wot_havok is not None:
            wot_havok.havok_dependencies.draw_preferences(layout)

        # --- SHORTCUT CONFIGURATION MENU ---
        layout.separator()
        layout.label(text="Shortcut Configuration:", icon='KEYINGSET')
        if wot_vfs is not None:
            wot_vfs.draw_explorer_shortcut_preferences(layout, context)
        wm = context.window_manager
        kc = wm.keyconfigs.user
        if kc:
            km = keymap_by_space_type(kc.keymaps, 'VIEW_3D', '3D View')
            if km:
                import rna_keymap_ui
                layout.context_pointer_set("keymap", km)
                
                kmi_tank = None
                for item in km.keymap_items:
                    if item.idname == Export_WoT_Tank_Quick.bl_idname:
                        kmi_tank = item
                        break
                        
                if kmi_tank:
                    rna_keymap_ui.draw_kmi([], kc, km, kmi_tank, layout, 0)
                else:
                    layout.label(text="Tank Shortcut deleted!", icon='ERROR')

                kmi_vfx = None
                for item in km.keymap_items:
                    if item.idname == "export_model.wot_vfx_memory_quick": 
                        kmi_vfx = item
                        break
                        
                if kmi_vfx:
                    rna_keymap_ui.draw_kmi([], kc, km, kmi_vfx, layout, 0)
                else:
                    layout.label(text="VFX Shortcut deleted!", icon='ERROR')

                if not kmi_tank or not kmi_vfx:
                    row = layout.row()
                    row.operator("preferences.wot_restore_keymap", text="Restore Default Shortcuts (Alt+\")", icon='RECOVER_LAST')

class PREFERENCES_OT_wot_restore_keymap(bpy.types.Operator):
    """Restores the deleted WoT Auto-Export shortcuts"""
    bl_idname = "preferences.wot_restore_keymap"
    bl_label = "Restore Keymap"
    
    def execute(self, context):
        wm = context.window_manager
        kc = wm.keyconfigs.user
        if not kc: return {'CANCELLED'}
            
        km = keymap_by_space_type(kc.keymaps, 'VIEW_3D', '3D View')
        if not km:
            km = kc.keymaps.new(name='3D View', space_type='VIEW_3D')
            
        items_to_remove = [item for item in km.keymap_items if item.idname in {Export_WoT_Tank_Quick.bl_idname, "export_model.wot_vfx_memory_quick"}]
        for item in items_to_remove:
            km.keymap_items.remove(item)
                
        kmi_tank = km.keymap_items.new(Export_WoT_Tank_Quick.bl_idname, 'QUOTE', 'PRESS', alt=True)
        kmi_tank.properties.show_dialog = False
        
        kmi_vfx = km.keymap_items.new("export_model.wot_vfx_memory_quick", 'QUOTE', 'PRESS', alt=True)
        
        self.report({'INFO'}, "Shortcuts restored successfully!")
        return {'FINISHED'}

# --- UI PANELS ---
class WoT_TankItem(bpy.types.PropertyGroup):
    tank_id: bpy.props.StringProperty()
    display_name: bpy.props.StringProperty()
    localization_key: bpy.props.StringProperty()
    is_locked: bpy.props.BoolProperty()

class WOT_UL_TankList(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        # Presentation-only localization: ids/database/import behavior stay native.
        # Blender calls this only for rows it is actually drawing; resolver results
        # are cached after the first lookup.
        visible_name = resolve_wot_vehicle_label(
            _wot_ui_game_path(context),
            getattr(context.scene, "wot_selected_nation", ""),
            item.display_name or item.tank_id,
            item.localization_key,
        )
        if item.is_locked: layout.label(text=visible_name, icon='LOCKED')
        else: layout.label(text=visible_name)

class VIEW3D_PT_wot_import_panel(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "WoT Import"
    bl_label = "Tank Import By wotcuk"

    def draw(self, context):
        layout = self.layout
        scn = context.scene
        prefs = context.preferences.addons[__package__].preferences

        if not scn.wot_is_path_valid:
            layout.alert = True
            layout.label(text="! Games Folder Can't be found", icon='ERROR')
            layout.alert = False
            layout.prop(prefs, "wot_game_path", text="")
            return

        layout.prop(prefs, "wot_game_path", text="Path")
        layout.separator()

        layout.label(text="Tier:")
        layout.row().prop(scn, "wot_selected_tier", expand=True)

        layout.label(text="Nation:")
        layout.row(align=True).prop(scn, "wot_selected_nation", expand=True)

        layout.label(text="Vehicle Type:")
        layout.row(align=True).prop(scn, "wot_selected_type", expand=True)

        box = layout.box()
        box.label(text="Tank List:")
        box.template_list("WOT_UL_TankList", "", scn, "wot_tank_list", scn, "wot_tank_list_index", rows=6)

        box = layout.box()
        box.label(text="Part Variations:")
        box.prop(scn, "wot_chassis_index", text="Chassis")
        box.prop(scn, "wot_turret_index", text="Turret")
        box.prop(scn, "wot_gun_index", text="Gun")
        
        box = layout.box()
        box.label(text="Model State:" if scn.wot_model_state == 'HAVOK' else "Model State & Skin:")
        box.row().prop(scn, "wot_model_state", expand=True)
        if scn.wot_model_state == 'HAVOK':
            mode_box=box.column(align=True)
            mode_box.label(text='Havok Import Mode:')
            mode_box.prop(scn, 'wot_havok_import_mode', expand=True)
            if wot_havok is not None:
                parts_box=box.column(align=True)
                parts_box.label(text='Havok Parts:')
                for names in (('Chassis','Hull'),('Turret','Gun')):
                    part_row=parts_box.row(align=True)
                    for name in names:
                        part_row.prop(scn, 'wot_havok_import_'+name.lower(), text=name)
                if not wot_havok.selected_tank_parts(scn):
                    parts_box.label(text='Select at least one part', icon='INFO')
        else:
            box.prop(scn, "wot_selected_skin", text="Skin")
            box.label(text="Available LODs:")
            box.row().prop(scn, "wot_selected_lod", expand=True)
        layout.separator()
        if scn.wot_model_state != 'HAVOK':
            layout.prop(scn, "wot_segmented_chassis", text="Segmented Chassis")
        row = layout.row()
        row.scale_y = 1.5
        if scn.wot_model_state == 'HAVOK' and wot_havok is not None:
            row.enabled=bool(wot_havok.selected_tank_parts(scn))
        row.operator("import_model.dummy_load", text="LOAD", icon='IMPORT')

def extract_tank_files(game_path, tier, pkg_nation, tank_id, state, lod, skin, temp_dir):
    packages_dir = os.path.join(game_path, "res", "packages")
    pkgs = glob.glob(os.path.join(packages_dir, f"vehicles_level_{tier}*.pkg"))
    pkgs += glob.glob(os.path.join(packages_dir, "vehicles_customization*.pkg"))
    pkgs += glob.glob(os.path.join(packages_dir, "shared_content*.pkg"))

    track_prefix = f"vehicles/{pkg_nation}/tracks/"
    base_prefix = f"vehicles/{pkg_nation}/{tank_id}/"
    
    if skin == "default":
        lod_prefix = f"{base_prefix}{state}/{lod}/"
        skin_prefix = None
    else:
        skin_prefix = f"vehicles/{pkg_nation}/{tank_id}/_skins/{skin}/"
        lod_prefix = f"{skin_prefix}{state}/{lod}/"

    extracted = False
    for pkg in pkgs:
        try:
            with zipfile.ZipFile(pkg, 'r') as z:
                for item in z.namelist():
                    # Skip empty directory entries in ZIP
                    if item.endswith('/'): continue
                    
                    should_extract = False
                    if item.startswith(track_prefix) and item.endswith('.dds'): should_extract = True
                    elif item.startswith(lod_prefix): should_extract = True
                    elif item.endswith('.dds'):
                        if skin == "default":
                            if item.startswith(base_prefix) and "/_skins/" not in item: should_extract = True
                        else:
                            if item.startswith(skin_prefix): should_extract = True
                            elif item.startswith(base_prefix) and "/_skins/" not in item: should_extract = True

                    if should_extract:
                        try:
                            dest = os.path.join(temp_dir, item)
                            os.makedirs(os.path.dirname(dest), exist_ok=True)
                            with z.open(item) as source, open(dest, "wb") as target: 
                                target.write(source.read())
                            extracted = True
                        except Exception: pass
        except Exception: pass

    return extracted, lod_prefix


# --- REFACTORED IMPORT LOGIC (USING FILEFINDER) ---
def get_bone_matrix_world(armature_obj, bone_name_substring):
    if not armature_obj or armature_obj.type != 'ARMATURE': return None
    for bone in armature_obj.pose.bones:
        if bone_name_substring in bone.name: 
            return armature_obj.matrix_world @ bone.matrix
    return None

def import_and_get_root(col, internal_path, finder, context):
    """Lojistik Merkezi üzerinden modeli bulur ve yükler."""
    found_path = finder.find(target_file=internal_path, base_dir="", internal_path=internal_path, context_pkg=context.get('last_pkg'))
    if not found_path: return None
    
    old_objs = set(col.objects)
    load_bw_primitive_textured(col, Path(found_path), import_empty=True, finder=finder, context=context)
    new_objs = set(col.objects) - old_objs
    
    for obj in new_objs:
        if obj.type == 'ARMATURE': 
            obj.hide_set(False) 
            obj["bw_export_filename"] = os.path.splitext(os.path.basename(found_path))[0]
            # Exact model source/resource metadata is also used by standalone
            # .anim_processed export. It does not change normal model export.
            obj["bw_model_source_path"] = str(internal_path).replace("\\", "/")
            obj["bw_model_resource_path"] = str(internal_path).replace("\\", "/")
            if finder.last_found_pkg: context['last_pkg'] = finder.last_found_pkg
            return obj
    return None

class Import_WoT_Dummy_Load(bpy.types.Operator):
    bl_idname = "import_model.dummy_load"
    bl_label = "Load Tank"
    bl_options = {'REGISTER', 'UNDO'}
    
    def execute(self, context):
        scn = context.scene
        if not scn.wot_tank_list or scn.wot_tank_list_index < 0:
            self.report({'WARNING'}, "Select a tank from the list!")
            return {'CANCELLED'}

        if scn.wot_model_state == 'HAVOK':
            if wot_havok is None:
                self.report({'ERROR'}, 'Havok integration unavailable; see Blender console')
                return {'CANCELLED'}
            if not wot_havok.selected_tank_parts(scn):
                self.report({'INFO'}, 'Select at least one Havok part')
                return {'CANCELLED'}
            tank_id = scn.wot_tank_list[scn.wot_tank_list_index].tank_id
            pkg_nation = NATION_ICON_MAP.get(scn.wot_selected_nation, scn.wot_selected_nation)
            try:
                _, parts = wot_havok.import_tank(context, scn, tank_xml_cache,
                    tank_id, pkg_nation, _global_finder)
                self.report({'INFO'}, 'Imported %d Havok armatures' % len(parts))
                return {'FINISHED'}
            except Exception as exc:
                traceback.print_exc()
                self.report({'ERROR'}, str(exc)[:230])
                return {'CANCELLED'}
        finder = _global_finder
        import_ctx = {'last_pkg': None}
        col = context.view_layer.active_layer_collection.collection
        
        tank_id = scn.wot_tank_list[scn.wot_tank_list_index].tank_id
        state = "destroyed" if scn.wot_model_state == "CRASHED" else "undamaged"
        skin = scn.wot_selected_skin if scn.wot_selected_skin else "default"
        selected_lod = scn.wot_selected_lod

        tank_master = bpy.data.objects.new(tank_id, None)
        col.objects.link(tank_master)
        pkg_nation = NATION_ICON_MAP.get(scn.wot_selected_nation, scn.wot_selected_nation)
        state_folder = "crash" if scn.wot_model_state == "CRASHED" else "normal"
        
        if skin == "default":
            tank_master["bw_export_base_path"] = f"vehicles/{pkg_nation}/{tank_id}/{state_folder}/"
        else:
            tank_master["bw_export_base_path"] = f"vehicles/{pkg_nation}/{tank_id}/_skins/{skin}/{state_folder}/"
        # Exact descriptor metadata is required by segmented-track XML export.
        tank_master["wot_vehicle_xml_resource"] = str(tank_xml_cache.get("xml_resource", "") or "")
        tank_master["wot_vehicle_xml_source_path"] = str(tank_xml_cache.get("xml_resource", "") or "")
        tank_master["wot_vehicle_id"] = tank_id
        tank_master["wot_vehicle_nation"] = scn.wot_selected_nation
        tank_master["wot_segment_skin"] = skin
        tank_master["wot_imported_lod"] = selected_lod
        # Path Resolver Helper
        def get_model_path(part_models_dict):
            if not part_models_dict: return None
            
            if skin != "default" and skin in part_models_dict.get("sets", {}):
                base_path = part_models_dict["sets"][skin].get(state, "")
            else:
                base_path = part_models_dict.get("default", {}).get(state, "")
                
            if not base_path: return None
            
            if selected_lod != "lod0":
                base_path = base_path.replace("lod0", selected_lod)
            return base_path

        wm = context.window_manager
        wm.progress_begin(0, 100)
        
        def load_part(int_path, part_name, parent_obj, align_target_obj=None, align_bone=None):
            if not int_path: return None
            
            obj = import_and_get_root(col, int_path, finder, import_ctx)
            if obj:
                obj["wot_part"] = part_name
                obj["bw_export_filename"] = os.path.splitext(os.path.basename(int_path))[0]
                obj.parent = parent_obj 
                
                if align_target_obj and align_bone:
                    context.view_layer.update()
                    target_mtx = get_bone_matrix_world(align_target_obj, align_bone)
                    if target_mtx: obj.matrix_world = target_mtx.copy()
            return obj

        ch_idx = int(scn.wot_chassis_index) if scn.wot_chassis_index.isdigit() else 0
        tur_idx = int(scn.wot_turret_index) if scn.wot_turret_index.isdigit() else 0
        gun_idx = int(scn.wot_gun_index) if scn.wot_gun_index.isdigit() else 0

        wm.progress_update(20)
        chassis_list = tank_xml_cache.get("chassis", [])
        chassis_obj = None
        if chassis_list and ch_idx < len(chassis_list):
            chassis_data = chassis_list[ch_idx]
            ch_path = get_model_path(chassis_data.get("models", {}))
            chassis_obj = load_part(ch_path, "Chassis", tank_master)
            if chassis_obj is not None:
                chassis_obj["wot_chassis_name"] = str(chassis_data.get("name", "") or "")
                chassis_obj["wot_vehicle_xml_resource"] = str(tank_master.get("wot_vehicle_xml_resource", "") or "")
                chassis_obj["wot_vehicle_xml_source_path"] = str(tank_master.get("wot_vehicle_xml_source_path", "") or "")
                chassis_obj["wot_vehicle_id"] = tank_id
                chassis_obj["wot_vehicle_nation"] = scn.wot_selected_nation
                chassis_obj["wot_segment_skin"] = skin
                chassis_obj["wot_imported_lod"] = selected_lod

            if bool(getattr(scn, "wot_segmented_chassis", True)):
                if scn.wot_model_state != "NORMAL":
                    # The WoT client itself creates spline tracks only for the
                    # undamaged appearance. Crashed chassis stays on its normal
                    # damaged/broken-track model.
                    print("[WoT Segmented Chassis] Crashed model selected; using the normal crashed chassis mesh.")
                elif chassis_obj is not None and chassis_data.get("spline_desc"):
                    try:
                        from .segmented_chassis import build_segmented_chassis_tracks
                        seg_ok, seg_message = build_segmented_chassis_tracks(
                            collection=col,
                            chassis_obj=chassis_obj,
                            spline_pairs=chassis_data.get("spline_desc", []),
                            skin=skin,
                            finder=finder,
                            import_context=import_ctx,
                        )
                        if seg_ok:
                            print(f"[WoT Segmented Chassis] {seg_message}")
                        else:
                            print(f"[WoT Segmented Chassis] fallback to normal chassis: {seg_message}")
                    except Exception as seg_exc:
                        print(f"[WoT Segmented Chassis] fallback to normal chassis: {seg_exc}")

        wm.progress_update(50)
        hull_path = get_model_path(tank_xml_cache.get("hull", {}))
        hull_obj = load_part(hull_path, "Hull", tank_master, chassis_obj, "V")

        wm.progress_update(75)
        turret_list = tank_xml_cache.get("turrets", [])
        turret_obj = None
        if turret_list and tur_idx < len(turret_list):
            tur_path = get_model_path(turret_list[tur_idx].get("models", {}))
            turret_obj = load_part(tur_path, "Turret", tank_master, hull_obj, "HP_turretJoint")
            
            guns_list = turret_list[tur_idx].get("guns", [])
            if guns_list and gun_idx < len(guns_list):
                gun_path = get_model_path(guns_list[gun_idx].get("models", {}))
                load_part(gun_path, "Gun", tank_master, turret_obj, "HP_gunJoint")

        wm.progress_update(100)
        wm.progress_end()
        
        self.report({'INFO'}, f"{tank_id} successfully loaded!")
        return {'FINISHED'}

class WOT_OT_LiveSandbox(bpy.types.Operator):
    bl_idname = "wot.live_sandbox"
    bl_label = "WoT Live Sandbox"
    bl_description = "Blender sahnesini oyun içi ImGui penceresine bağlar"

    def execute(self, context):
        try:
            from . import live_sandbox 
            live_sandbox.start_sync()
            self.report({'INFO'}, "WoT Live Sandbox bağlantısı başlatıldı!")
        except ImportError:
            self.report({'ERROR'}, "live_sandbox.py dosyası bulunamadı! Lütfen oluşturun.")
        except Exception as e:
            self.report({'ERROR'}, f"Bağlantı Hatası: {e}")
        return {'FINISHED'}

def menu_func_window_sandbox(self, context):
    self.layout.separator()
    self.layout.operator(WOT_OT_LiveSandbox.bl_idname, icon='PLAY')
# --- WOT MODEL MATERIAL EDITOR HELPERS ---

_WOT_MATERIAL_SLOT_STATE = {}
_WOT_MATERIAL_POPUP_PENDING = False
_WOT_MATERIAL_POPUP_MODE = 'EMPTY'
_WOT_MATERIAL_SYNC_PENDING = {}
_WOT_MATERIAL_SYNC_TIMER_RUNNING = False
_WOT_NODETREE_MATERIAL_CACHE = {}
_WOT_MATERIAL_RECENT = {}
_WOT_MATERIAL_RECENT_LIMIT = 6
_WOT_MATERIAL_MSGBUS_OWNER = object()
_WOT_MATERIAL_SOCKET_MSGBUS_OWNERS = {}
_WOT_NODETREE_NODE_COUNTS = {}

_WOT_SHADER_PRESETS = (
    ('PBS_TANK_SKINNED', 'PBS Tank Skinned', 'shaders/std_effects/PBS_tank_skinned.fx'),
    ('PBS_TANK', 'PBS Tank', 'shaders/std_effects/PBS_tank.fx'),
    ('LIGHTONLY_SKINNED', 'LightOnly Skinned', 'shaders/std_effects/lightonly_skinned.fx'),
    ('LIGHTONLY', 'LightOnly', 'shaders/std_effects/lightonly.fx'),
    ('CUSTOM', 'Custom FX Path', ''),
)


def _shader_path_for_preset(preset, custom_path=''):
    for ident, _label, path in _WOT_SHADER_PRESETS:
        if ident == preset:
            return (custom_path if ident == 'CUSTOM' else path) or 'shaders/std_effects/PBS_tank_skinned.fx'
    return custom_path or 'shaders/std_effects/PBS_tank_skinned.fx'


def _wot_material_has_vertex_color(obj):
    try:
        return bool(obj and obj.type == 'MESH' and len(obj.data.color_attributes) > 0)
    except Exception:
        return False


def _wot_material_default_props(shader_path):
    """Return editor defaults that match the existing shader scripts/exporter."""
    path = str(shader_path or '').lower()
    if 'lightonly' in path or 'vector_animation' in path:
        return {
            'textures': {
                'diffuseMap': '',
                'rampFreshnelMap': '',
            },
            'bools': {
                'alphaFreshnelEnable': False,
                'alphaTestEnable': False,
            },
            'ints': {
                'destBlend': 1,
            },
            'floats': {
                'alphaFadeAmountSoft': 1.0,
            },
            'vectors': {
                'lightMultipliers': (1.0, 1.0, 1.0, 1.0),
                'diffuseUVSpeedAlphaOffset': (0.0, 0.0, 0.0, 0.0),
                'TintlColor': (1.0, 1.0, 1.0, 1.0),
                'FreshnelColor': (1.0, 1.0, 1.0, 1.0),
            },
        }
    try:
        from .shaders import pbs_tank
        defaults = pbs_tank.DEFAULTS
        uv = tuple(float(v) for v in pbs_tank.DEFAULT_DETAIL_UV_TILING)
        ratio = tuple(float(v) for v in pbs_tank.DEFAULT_TILING_RATIO) + (0.0, 0.0)
    except Exception:
        defaults = {}
        uv = (8.416438, 4.208219, 0.0, 0.0)
        ratio = (1.0, 0.5, 0.0, 0.0)
    return {
        'textures': {
            'diffuseMap': '',
            'normalMap': '',
            'metallicGlossMap': '',
            'excludeMaskAndAOMap': '',
            'metallicDetailMap': '',
            'DetailsMaps': '',
        },
        'bools': {
            'alphaTestEnable': bool(defaults.get('alphaTestEnable', 0.0)),
            'g_useDetailMetallic': bool(defaults.get('g_useDetailMetallic', 1.0)),
        },
        'ints': {
            'alphaReference': int(round(float(defaults.get('alphaReference', 128.0)))),
        },
        'floats': {
            'g_detailPowerGloss': float(defaults.get('g_detailPowerGloss', 0.35)),
            'g_detailPowerAlbedo': float(defaults.get('g_detailPowerAlbedo', 0.11)),
            'g_maskBias': float(defaults.get('g_maskBias', 0.18)),
            'g_detailPower': float(defaults.get('g_detailPower', 5.0)),
            'g_defaultDetail': float(defaults.get('g_defaultDetail', 0.0)),
            'g_dirtLevel': float(defaults.get('g_dirtLevel', 0.46)),
            'g_glossMin': float(defaults.get('g_glossMin', 0.22)),
            'g_glossMax': float(defaults.get('g_glossMax', 0.75)),
            'pbs_tank_detail_rb_swap': float(defaults.get('pbs_tank_detail_rb_swap', 1.0)),
            'pbs_tank_micro_normal_strength': float(defaults.get('pbs_tank_micro_normal_strength', 0.12)),
            'pbs_tank_t2da_overlay_strength': float(defaults.get('pbs_tank_t2da_overlay_strength', 0.55)),
            'pbs_tank_t2da_second_sample_blend': float(defaults.get('pbs_tank_t2da_second_sample_blend', 0.35)),
        },
        'vectors': {
            'g_detailUVTiling': uv,
            'g_tilingRatio': ratio[:4],
        },
    }


def _set_node_custom_color(node, color):
    try:
        node.use_custom_color = True
        node.color = color
    except Exception:
        pass


def _build_wot_material_nodes(mat, obj=None, *, shader_path='', texture_overrides=None, include_defaults=True, vertex_color='AUTO'):
    """Build a real editable WoT shader graph using the same shader scripts as import.

    This is deliberately a constructor, not a second shading system.  The node
    names and typed material state are the exact names consumed by the current
    model exporter and by pbs_tank/lightonly setup_nodes().
    """
    if mat is None:
        return
    shader_path = str(shader_path or 'shaders/std_effects/PBS_tank_skinned.fx')
    mat.use_nodes = True
    try:
        mat.wot_material_initialized = True
        mat.BigWorld_Shader_Path = shader_path
    except Exception:
        pass

    schema = _wot_material_default_props(shader_path) if include_defaults else {
        'textures': {}, 'bools': {}, 'ints': {}, 'floats': {}, 'vectors': {}
    }
    texture_overrides = dict(texture_overrides or {})
    for key, value in texture_overrides.items():
        if key:
            schema.setdefault('textures', {})[key] = str(value or '').replace('\\', '/')

    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    nodes.clear()

    out = nodes.new('ShaderNodeOutputMaterial')
    out.name = 'Material Output'
    out.location = (700, 80)
    bsdf = nodes.new('ShaderNodeBsdfPrincipled')
    bsdf.name = 'Principled BSDF'
    bsdf.location = (380, 80)
    try:
        links.new(bsdf.outputs.get('BSDF') or bsdf.outputs[0], out.inputs.get('Surface') or out.inputs[0])
    except Exception:
        pass

    frame_tex = nodes.new('NodeFrame'); frame_tex.name = 'BW_FRAME_Textures'; frame_tex.label = 'BW TEXTURE PARAMETERS'; frame_tex.location = (-2600, 1000); _set_node_custom_color(frame_tex, (0.55, 0.24, 0.85))
    frame_bool = nodes.new('NodeFrame'); frame_bool.name = 'BW_FRAME_Bools'; frame_bool.label = 'BW BOOL PARAMETERS'; frame_bool.location = (-2600, 2200); _set_node_custom_color(frame_bool, (0.18, 0.32, 0.95))
    frame_vec = nodes.new('NodeFrame'); frame_vec.name = 'BW_FRAME_Vector4'; frame_vec.label = 'BW VECTOR4 PARAMETERS'; frame_vec.location = (-2600, -1200); _set_node_custom_color(frame_vec, (0.14, 0.62, 0.36))
    frame_float = nodes.new('NodeFrame'); frame_float.name = 'BW_FRAME_Floats'; frame_float.label = 'BW FLOAT PARAMETERS'; frame_float.location = (-2600, -2500); _set_node_custom_color(frame_float, (0.95, 0.55, 0.18))
    frame_int = nodes.new('NodeFrame'); frame_int.name = 'BW_FRAME_Ints'; frame_int.label = 'BW INT PARAMETERS'; frame_int.location = (-2600, -3600); _set_node_custom_color(frame_int, (0.85, 0.25, 0.20))

    y = 0
    for name, resource in sorted(schema.get('textures', {}).items()):
        node = nodes.new('ShaderNodeTexImage')
        node.name = name; node.label = name; node.parent = frame_tex; node.location = (40, y)
        _set_node_custom_color(node, (0.55, 0.24, 0.85))
        try: node.extension = 'REPEAT'
        except Exception: pass
        # If the user deliberately supplied a local Blender-readable file, use
        # it immediately. WoT resource directories remain in the typed material state only.
        path = str(resource or '')
        if path:
            try:
                abs_path = bpy.path.abspath(path)
                if os.path.isfile(abs_path):
                    node.image = bpy.data.images.load(abs_path, check_existing=True)
            except Exception:
                pass
        y -= 320

    y = 0
    for name, value in sorted(schema.get('bools', {}).items()):
        node = nodes.new('ShaderNodeValue'); node.name = name; node.label = name; node.parent = frame_bool; node.location = (40, y)
        node.outputs[0].default_value = 1.0 if value else 0.0; _set_node_custom_color(node, (0.18, 0.32, 0.95)); y -= 120

    y = 0
    for name, value in sorted(schema.get('vectors', {}).items()):
        vals = list(value)[:4]
        while len(vals) < 4: vals.append(0.0)
        xyz = nodes.new('ShaderNodeCombineXYZ'); xyz.name = name + '.xyz'; xyz.label = name + '.xyz'; xyz.parent = frame_vec; xyz.location = (40, y)
        xyz.inputs[0].default_value = float(vals[0]); xyz.inputs[1].default_value = float(vals[1]); xyz.inputs[2].default_value = float(vals[2]); _set_node_custom_color(xyz, (0.14, 0.62, 0.36))
        w = nodes.new('ShaderNodeValue'); w.name = name + '.w'; w.label = name + '.w'; w.parent = frame_vec; w.location = (340, y); w.outputs[0].default_value = float(vals[3]); _set_node_custom_color(w, (0.14, 0.62, 0.36))
        y -= 210

    y = 0
    for name, value in sorted(schema.get('ints', {}).items()):
        node = nodes.new('ShaderNodeValue'); node.name = name; node.label = name; node.parent = frame_int; node.location = (40, y)
        node.outputs[0].default_value = float(int(value)); _set_node_custom_color(node, (0.85, 0.25, 0.20)); y -= 120

    y = 0
    for name, value in sorted(schema.get('floats', {}).items()):
        node = nodes.new('ShaderNodeValue'); node.name = name; node.label = name; node.parent = frame_float; node.location = (40, y)
        node.outputs[0].default_value = float(value); _set_node_custom_color(node, (0.95, 0.55, 0.18)); y -= 120

    want_vcol = vertex_color == 'ON' or (vertex_color == 'AUTO' and _wot_material_has_vertex_color(obj))
    if want_vcol:
        node = nodes.new('ShaderNodeAttribute')
        node.name = 'VertexColor'; node.label = 'VertexColor'; node.location = (-1650, -3100)
        try:
            attrs = obj.data.color_attributes if obj and obj.type == 'MESH' else None
            node.attribute_name = attrs.active_color.name if attrs and attrs.active_color else 'BPVScolour'
        except Exception:
            node.attribute_name = 'BPVScolour'
        _set_node_custom_color(node, (0.25, 0.55, 1.0))

    # Use the exact same shader registry that imported materials use.
    try:
        from .shaders.shader_registry import SHADER_SCRIPT_MAP
        lower = shader_path.lower()
        script = None
        for key, candidate in SHADER_SCRIPT_MAP.items():
            if key.lower() in lower:
                script = candidate
                break
        if script is None:
            script = SHADER_SCRIPT_MAP.get('pbs_tank')
        if script is not None:
            script.setup_nodes(mat, nodes, links)
    except Exception as exc:
        print('[WoT Material] shader graph setup failed:', exc)

    # Build the typed WoT Model Material state from the graph.  Texture paths
    # are directories only; Image datablock names remain authoritative.
    try:
        for prop_name, resource in schema.get('textures', {}).items():
            item = wot_find_material_item(mat, prop_name, 'TEXTURE')
            if item is None:
                item = wot_add_property_nodes(mat, 'TEXTURE', prop_name)
            if item is not None and resource:
                from .wot_material_state import set_texture_metadata
                set_texture_metadata(mat, prop_name, resource)
        wot_sync_material_schema(mat, cleanup_orphans=False)
        _refresh_wot_material_socket_msgbus(mat)
    except Exception as exc:
        print('[WoT Material] typed-state sync failed:', exc)


def _wot_active_material_slot_is_empty(obj):
    try:
        if obj is None or obj.type != 'MESH' or len(obj.material_slots) <= 0:
            return False
        idx = int(obj.active_material_index)
        return 0 <= idx < len(obj.material_slots) and obj.material_slots[idx].material is None
    except Exception:
        return False


def _invoke_wot_material_popup():
    global _WOT_MATERIAL_POPUP_PENDING, _WOT_MATERIAL_POPUP_MODE
    try:
        obj = bpy.context.active_object
        if _is_wot_model_mesh_object(obj):
            if _WOT_MATERIAL_POPUP_MODE == 'EXISTING':
                mat = obj.active_material
                if mat is not None and not bool(getattr(mat, 'wot_material_initialized', False)):
                    bpy.ops.material.wot_add_bigworld(
                        'INVOKE_DEFAULT', reuse_active_material=True,
                        material_name=str(mat.name or 'WoT_Material')
                    )
            elif _wot_active_material_slot_is_empty(obj):
                bpy.ops.material.wot_add_bigworld('INVOKE_DEFAULT', fill_active_empty_slot=True)
    except Exception as exc:
        print('[WoT Material] creation dialog failed:', exc)
    _WOT_MATERIAL_POPUP_PENDING = False
    _WOT_MATERIAL_POPUP_MODE = 'EMPTY'
    return None


def _wot_material_slot_state(obj):
    if not _is_wot_model_mesh_object(obj):
        return None
    count = len(obj.material_slots)
    active_index = int(obj.active_material_index) if count else -1
    active_mat = obj.active_material
    mat_ptr = int(active_mat.as_pointer()) if active_mat is not None else 0
    return (count, active_index, mat_ptr)


def _remember_wot_material_slot_state(obj):
    try:
        state = _wot_material_slot_state(obj)
        if state is not None:
            _WOT_MATERIAL_SLOT_STATE[int(obj.as_pointer())] = state
    except Exception:
        pass


def _wot_material_slot_changed(obj):
    """React to Blender's native material-slot '+' only when the object changes."""
    global _WOT_MATERIAL_POPUP_PENDING, _WOT_MATERIAL_POPUP_MODE
    if obj is None or obj != getattr(bpy.context, 'active_object', None):
        return
    try:
        state = _wot_material_slot_state(obj)
        if state is None:
            return
        ptr = int(obj.as_pointer())
        previous = _WOT_MATERIAL_SLOT_STATE.get(ptr)
        _WOT_MATERIAL_SLOT_STATE[ptr] = state
        if previous is None:
            return
        count, _active_index, _mat_ptr = state
        old_count, _old_index, _old_mat_ptr = previous
        if count <= old_count or _WOT_MATERIAL_POPUP_PENDING:
            return
        try:
            newest = count - 1
            obj.active_material_index = newest
            newest_mat = obj.material_slots[newest].material if newest >= 0 else None
        except Exception:
            newest_mat = obj.active_material
        if newest_mat is None and _wot_active_material_slot_is_empty(obj):
            _WOT_MATERIAL_POPUP_MODE = 'EMPTY'
            _WOT_MATERIAL_POPUP_PENDING = True
            bpy.app.timers.register(_invoke_wot_material_popup, first_interval=0.01)
        elif newest_mat is not None and not bool(getattr(newest_mat, 'wot_material_initialized', False)):
            _WOT_MATERIAL_POPUP_MODE = 'EXISTING'
            _WOT_MATERIAL_POPUP_PENDING = True
            bpy.app.timers.register(_invoke_wot_material_popup, first_interval=0.01)
    except Exception:
        pass

def _is_wot_model_mesh_object(obj):
    if obj is None or obj.type != 'MESH' or obj.get('hk_easy_box') or obj.get('wot_havok_editor_node'):
        return False
    if bool(obj.get("wot_model_mesh", False)):
        return True
    cur = obj.parent
    while cur is not None:
        if cur.type == 'ARMATURE' and (bool(cur.get("wot_model_root", False)) or "bw_model_source_path" in cur):
            return True
        cur = cur.parent
    return False


def _update_bigworld_shader_path(mat, context):
    try:
        mat.wot_material_initialized = True
    except Exception:
        pass


def _ensure_wot_material_defaults(mat):
    if mat is None:
        return
    try:
        wot_migrate_legacy_material(mat)
    except Exception:
        pass
    try:
        if not str(mat.BigWorld_Shader_Path or ''):
            mat.BigWorld_Shader_Path = "shaders/std_effects/PBS_tank_skinned.fx"
    except Exception:
        pass


def _wot_shader_menu_items(_op, _context):
    # Reuse the exact export shader choices, preserving full resource paths.
    return SHADER_ITEMS


class WOT_OT_AddBigWorldMaterial(bpy.types.Operator):
    bl_idname = "material.wot_add_bigworld"
    bl_label = "New WoT Model Material"
    bl_description = "Create a BigWorld material and build its initial WoT shader node graph"
    bl_options = {'REGISTER', 'UNDO'}

    material_name: bpy.props.StringProperty(name="Material Name", default="WoT_Material")
    shader_preset: bpy.props.EnumProperty(
        name="Shader Preset",
        items=[(ident, label, path) for ident, label, path in _WOT_SHADER_PRESETS],
        default='PBS_TANK_SKINNED',
    )
    custom_shader_path: bpy.props.StringProperty(name="Custom FX Shader", default="shaders/std_effects/PBS_tank_skinned.fx")
    custom_shader_mode: bpy.props.EnumProperty(
        name='Custom Shader Input',
        items=(('LIST', 'From Game List', ''), ('MANUAL', 'Manual', '')),
        default='MANUAL',
    )
    custom_shader_choice: bpy.props.EnumProperty(name='Shader', items=_wot_shader_menu_items)
    create_default_properties: bpy.props.BoolProperty(name="Create Default WoT Properties", default=True)
    build_shader_nodes: bpy.props.BoolProperty(name="Build Shader Node Connections", default=True)
    vertex_color_mode: bpy.props.EnumProperty(
        name="Vertex Color",
        items=(('AUTO', 'Auto', 'Use the mesh color attribute when present'),
               ('ON', 'Enabled', 'Create VertexColor input even if the mesh currently has none'),
               ('OFF', 'Disabled', 'Do not create a VertexColor input')),
        default='AUTO',
    )
    diffuse_map: bpy.props.StringProperty(name="diffuseMap", default="")
    normal_map: bpy.props.StringProperty(name="normalMap", default="")
    gmm_map: bpy.props.StringProperty(name="metallicGlossMap", default="")
    ao_map: bpy.props.StringProperty(name="excludeMaskAndAOMap", default="")
    metallic_detail_map: bpy.props.StringProperty(name="metallicDetailMap", default="")
    details_map: bpy.props.StringProperty(name="DetailsMaps", default="")
    fill_active_empty_slot: bpy.props.BoolProperty(default=False, options={'HIDDEN'})
    reuse_active_material: bpy.props.BoolProperty(default=False, options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return _is_wot_model_mesh_object(context.active_object)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=560)

    def draw(self, context):
        layout = self.layout
        main = layout.box()
        main.label(text="WoT Model Material", icon='MATERIAL')
        main.prop(self, "material_name")
        main.prop(self, "shader_preset")
        if self.shader_preset == 'CUSTOM':
            main.prop(self, 'custom_shader_mode', expand=True)
            if self.custom_shader_mode == 'LIST':
                main.prop(self, 'custom_shader_choice', text='FX')
            else:
                from .wot_vfs.path_picker import draw_operator_path
                draw_operator_path(main, self, 'custom_shader_path', kind='SHADER')

        setup = layout.box()
        setup.label(text="Initial Shader Setup", icon='NODETREE')
        setup.prop(self, "build_shader_nodes")
        setup.prop(self, "create_default_properties")
        setup.prop(self, "vertex_color_mode", expand=True)

        shader_path = _shader_path_for_preset(
            self.shader_preset,
            self.custom_shader_choice if self.shader_preset == 'CUSTOM' and self.custom_shader_mode == 'LIST' else self.custom_shader_path,
        )
        if 'pbs_tank' in shader_path.lower():
            tex = layout.box()
            tex.label(text="Initial Texture Resources", icon='TEXTURE')
            from .wot_vfs.path_picker import draw_operator_path
            draw_operator_path(tex, self, 'diffuse_map', kind='TEXTURE')
            from .wot_vfs.path_picker import draw_operator_path
            draw_operator_path(tex, self, 'normal_map', kind='TEXTURE')
            from .wot_vfs.path_picker import draw_operator_path
            draw_operator_path(tex, self, 'gmm_map', kind='TEXTURE')
            from .wot_vfs.path_picker import draw_operator_path
            draw_operator_path(tex, self, 'ao_map', kind='TEXTURE')
            from .wot_vfs.path_picker import draw_operator_path
            draw_operator_path(tex, self, 'metallic_detail_map', kind='TEXTURE')
            from .wot_vfs.path_picker import draw_operator_path
            draw_operator_path(tex, self, 'details_map', kind='TEXTURE')
        elif 'lightonly' in shader_path.lower():
            tex = layout.box()
            tex.label(text="Initial Texture Resource", icon='TEXTURE')
            from .wot_vfs.path_picker import draw_operator_path
            draw_operator_path(tex, self, 'diffuse_map', kind='TEXTURE')

        layout.label(text="The same node/property schema used by imported WoT materials will be created.", icon='INFO')
        layout.label(text="All values have valid defaults; press OK to create immediately.", icon='INFO')

    def execute(self, context):
        obj = context.active_object
        if not _is_wot_model_mesh_object(obj):
            return {'CANCELLED'}
        name = self.material_name.strip() or "WoT_Material"
        shader_path = _shader_path_for_preset(
            self.shader_preset,
            self.custom_shader_choice if self.shader_preset == 'CUSTOM' and self.custom_shader_mode == 'LIST' else self.custom_shader_path,
        )
        if self.reuse_active_material and obj.active_material is not None:
            mat = obj.active_material
            try:
                mat.name = name
            except Exception:
                pass
        else:
            mat = bpy.data.materials.new(name)
        mat.use_nodes = True
        try:
            mat.wot_material_initialized = True
            mat.BigWorld_Shader_Path = shader_path
        except Exception:
            pass

        texture_overrides = {}
        if self.diffuse_map.strip(): texture_overrides['diffuseMap'] = self.diffuse_map.strip()
        if self.normal_map.strip(): texture_overrides['normalMap'] = self.normal_map.strip()
        if self.gmm_map.strip(): texture_overrides['metallicGlossMap'] = self.gmm_map.strip()
        if self.ao_map.strip(): texture_overrides['excludeMaskAndAOMap'] = self.ao_map.strip()
        if self.metallic_detail_map.strip(): texture_overrides['metallicDetailMap'] = self.metallic_detail_map.strip()
        if self.details_map.strip(): texture_overrides['DetailsMaps'] = self.details_map.strip()

        # Initial texture fields accept either a WoT/Windows directory or a
        # selected DDS. A DDS resolves to its containing directory for the WoT
        # exporter; the packed Image and source format are applied after the
        # node graph exists. Never write a temporary Windows path to a material.
        from .wot_vfs.material_texture import resource_location, assign_texture
        dds_overrides = {name: value for name, value in texture_overrides.items()
                         if str(value).strip().lower().endswith('.dds')}
        for prop_name, source in list(texture_overrides.items()):
            directory, _dds = resource_location(source, context)
            texture_overrides[prop_name] = directory

        if self.build_shader_nodes:
            _build_wot_material_nodes(
                mat, obj,
                shader_path=shader_path,
                texture_overrides=texture_overrides,
                include_defaults=bool(self.create_default_properties),
                vertex_color=self.vertex_color_mode,
            )
        else:
            mat.wot_material_initialized = True
            if self.create_default_properties:
                schema = _wot_material_default_props(shader_path)
                schema['textures'].update(texture_overrides)
                for prop, value in schema.get('textures', {}).items():
                    wot_add_property_nodes(mat, 'TEXTURE', prop, imported_path=value)
                for prop, value in schema.get('bools', {}).items():
                    wot_add_property_nodes(mat, 'BOOL', prop, bool_value=bool(value))
                for prop, value in schema.get('ints', {}).items():
                    wot_add_property_nodes(mat, 'INT', prop, int_value=int(value))
                for prop, value in schema.get('floats', {}).items():
                    wot_add_property_nodes(mat, 'FLOAT', prop, float_value=float(value))
                for prop, value in schema.get('vectors', {}).items():
                    wot_add_property_nodes(mat, 'VECTOR4', prop, vector_value=value)

        # Assign packed DDS images after creation (both graph and no-graph
        # modes). Do not change the chosen export directory when only a folder
        # was selected. Format is read from the DDS header, not inferred.
        for prop_name, dds_path in dds_overrides.items():
            try:
                assign_texture(mat, prop_name, dds_path, context)
            except Exception as exc:
                self.report({'WARNING'}, 'DDS %s: %s' % (prop_name, exc))

        # If this dialog was opened by Blender's native material-slot '+' button,
        # fill that exact empty slot. Otherwise create a normal new slot.
        if self.reuse_active_material and obj.active_material == mat:
            pass
        elif self.fill_active_empty_slot and _wot_active_material_slot_is_empty(obj):
            try:
                obj.data.materials[obj.active_material_index] = mat
            except Exception:
                obj.data.materials.append(mat)
                obj.active_material_index = len(obj.data.materials) - 1
        else:
            obj.data.materials.append(mat)
            obj.active_material_index = len(obj.data.materials) - 1

        obj["wot_model_mesh"] = True
        if "bw_renderSet_tawso" not in obj:
            obj["bw_renderSet_tawso"] = True
        try:
            _WOT_MATERIAL_SLOT_STATE[int(obj.as_pointer())] = (
                len(obj.material_slots), int(obj.active_material_index), int(mat.as_pointer())
            )
        except Exception:
            pass
        return {'FINISHED'}


def _context_wot_material(context):
    mat = getattr(context, "material", None)
    if mat is not None:
        return mat
    obj = getattr(context, "active_object", None)
    if obj is not None:
        try:
            return obj.active_material
        except Exception:
            pass
    space = getattr(context, "space_data", None)
    if space is not None:
        try:
            if getattr(space, "tree_type", "") == 'ShaderNodeTree':
                return getattr(space, "id", None)
        except Exception:
            pass
    return None


# Add Property chooser: lists are precomputed from the embedded catalogue.
# Shader AND type must match (never include properties used only by other shaders).
# No file access, scanning, polling or shader rebuilds in UI draw callbacks.
_WOT_PROPERTY_ENUM_CACHE = {}


def _wot_property_dialog_material(context):
    """Use the pinned Shader Editor material when relevant; otherwise the panel material.

    This is limited to the new Add Property dialog, leaving all other editor
    and material synchronization behavior unchanged.
    """
    if context is None:
        return None
    space = getattr(context, 'space_data', None)
    if space is not None and getattr(space, 'tree_type', '') == 'ShaderNodeTree':
        editor_mat = getattr(space, 'id', None)
        if isinstance(editor_mat, bpy.types.Material):
            return editor_mat
    return _context_wot_material(context)


def _wot_current_material_shader(context):
    mat = _wot_property_dialog_material(context)
    return str(getattr(mat, 'BigWorld_Shader_Path', '') or '')


def _wot_property_menu_items(op, context):
    ptype = str(getattr(op, 'prop_type', 'TEXTURE') or 'TEXTURE').upper()
    shader_path = _wot_current_material_shader(context)
    key = (ptype, wot_catalog_normalize_shader(shader_path))
    items = _WOT_PROPERTY_ENUM_CACHE.get(key)
    if items is None:
        items = [('__SELECT__', 'Select property...',
                  'Select a property confirmed in the scan for this exact shader and type')]
        for name in wot_catalog_property_names(ptype, shader_path):
            items.append((name, name, 'Observed in game visuals using this shader and type'))
        # Keep callback strings alive: Blender's EnumProperty stores string pointers.
        _WOT_PROPERTY_ENUM_CACHE[key] = items
    return items


def _wot_property_type_changed(op, context):
    try:
        op.property_choice = '__SELECT__'
    except Exception:
        pass


class WOT_OT_SelectMaterialShader(bpy.types.Operator):
    bl_idname = 'material.wot_select_shader_from_list'
    bl_label = 'Choose WoT FX Shader'
    bl_description = 'Select a known WoT shader without typing the resource path'
    bl_options = {'REGISTER', 'UNDO'}

    shader_choice: bpy.props.EnumProperty(name='Shader', items=_wot_shader_menu_items)

    @classmethod
    def poll(cls, context):
        return _context_wot_material(context) is not None

    def execute(self, context):
        mat = _context_wot_material(context)
        if mat is None:
            return {'CANCELLED'}
        mat.BigWorld_Shader_Path = self.shader_choice
        return {'FINISHED'}


class WOT_OT_AddBigWorldMaterialProperty(bpy.types.Operator):
    bl_idname = "material.wot_add_bigworld_property"
    bl_label = "Add WoT Material Property"
    bl_description = "Add a typed WoT visual property and its matching Shader Editor parameter node(s)"
    bl_options = {'REGISTER', 'UNDO'}

    prop_type: bpy.props.EnumProperty(name="Type", items=WOT_MATERIAL_PROP_TYPES,
                                      default='TEXTURE', update=_wot_property_type_changed)
    selection_mode: bpy.props.EnumProperty(
        name='Property Input',
        items=(('LIST', 'From Game List', 'Select a property found in .visual resources'),
               ('MANUAL', 'Manual', 'Type any custom/new property name')),
        default='LIST',
    )
    property_choice: bpy.props.EnumProperty(
        name='Property', items=_wot_property_menu_items,
    )
    prop_name: bpy.props.StringProperty(name="Property", default="")
    string_value: bpy.props.StringProperty(
        name="Imported Path",
        description="WoT resource/output directory only. Texture filename comes from the Blender Image name.",
        default="",
    )
    float_value: bpy.props.FloatProperty(name="Value", default=0.0)
    int_value: bpy.props.IntProperty(name="Value", default=0)
    bool_value: bpy.props.BoolProperty(name="Value", default=False)
    vector_value: bpy.props.FloatVectorProperty(name="Value", size=4, default=(0.0, 0.0, 0.0, 0.0))

    @classmethod
    def poll(cls, context):
        mat = _wot_property_dialog_material(context)
        obj = getattr(context, 'active_object', None)
        space = getattr(context, 'space_data', None)
        shader_editor = getattr(space, 'tree_type', '') == 'ShaderNodeTree'
        return bool(mat and (shader_editor or obj is None or _is_wot_model_mesh_object(obj)))

    def invoke(self, context, event):
        # Never keep a previously selected enum item when changing materials.
        self.property_choice = '__SELECT__'
        return context.window_manager.invoke_props_dialog(self, width=520)

    def draw(self, context):
        layout = self.layout
        shader_path = _wot_current_material_shader(context)
        shader_name = shader_path.replace('\\', '/').rsplit('/', 1)[-1] if shader_path else '(none)'
        shader_box = layout.box()
        shader_box.label(text='Current FX Shader: ' + shader_name, icon='MATERIAL')
        # Shader itself is edited on the Material Properties panel, not by this operator.
        layout.prop(self, 'prop_type')
        layout.prop(self, 'selection_mode', expand=True)
        if self.selection_mode == 'LIST':
            matches = wot_catalog_property_names(self.prop_type, shader_path)
            if matches:
                layout.prop(self, 'property_choice', text='Property')
                layout.label(text='%d properties observed for this Shader + Type' % len(matches), icon='INFO')
            else:
                layout.label(text='No catalog properties for this Shader + Type.', icon='INFO')
                layout.label(text='Switch to Manual to enter a new/unsupported property.')
        else:
            layout.prop(self, 'prop_name', text='Property')
            layout.label(text='Manual entries are not validated against the game shader.', icon='INFO')
        if self.prop_type == 'TEXTURE':
            from .wot_vfs.path_picker import draw_operator_path
            draw_operator_path(layout, self, 'string_value', kind='TEXTURE', directory=False, purpose='RESOURCE', text='Imported Path / DDS')
            layout.label(text="Folder: output directory. DDS: loads Image + original DDS export format.", icon='INFO')
        elif self.prop_type == 'VECTOR4':
            layout.prop(self, "vector_value")
        elif self.prop_type == 'BOOL':
            layout.prop(self, "bool_value")
        elif self.prop_type == 'INT':
            layout.prop(self, "int_value")
        else:
            layout.prop(self, "float_value")

    def execute(self, context):
        mat = _wot_property_dialog_material(context)
        if mat is None:
            return {'CANCELLED'}
        name = (self.property_choice if self.selection_mode == 'LIST' else self.prop_name).strip()
        if not name or name == '__SELECT__':
            self.report({'ERROR'}, 'Choose a property or switch to Manual')
            return {'CANCELLED'}
        if self.selection_mode == 'LIST':
            shader_path = str(getattr(mat, 'BigWorld_Shader_Path', '') or '')
            # Re-check when applying: a shader or type may have changed while
            # Blender's add-property popup was open.
            if name not in wot_catalog_property_names(self.prop_type, shader_path):
                self.report({'ERROR'}, 'Property not observed for current FX shader and type')
                return {'CANCELLED'}
        if wot_find_property_nodes(mat, name, self.prop_type):
            self.report({'WARNING'}, f"{name} already exists in the {self.prop_type} parameter frame")
            return {'CANCELLED'}
        from .wot_vfs.material_texture import resource_location, assign_texture
        texture_dir = (resource_location(self.string_value, context)[0]
                       if self.prop_type == 'TEXTURE' else self.string_value)
        item = wot_add_property_nodes(
            mat, self.prop_type, name,
            imported_path=texture_dir,
            bool_value=self.bool_value,
            int_value=self.int_value,
            float_value=self.float_value,
            vector_value=self.vector_value,
        )
        if item is None:
            self.report({'ERROR'}, "Could not create WoT material property")
            return {'CANCELLED'}
        wot_sync_material_schema(mat, cleanup_orphans=False)
        if self.prop_type == 'TEXTURE' and str(self.string_value or '').lower().endswith('.dds'):
            try:
                assign_texture(mat, name, self.string_value, context)
            except Exception as exc:
                self.report({'WARNING'}, 'Could not load DDS: %s' % exc)
        _refresh_wot_material_socket_msgbus(mat)
        return {'FINISHED'}


class WOT_OT_RemoveBigWorldMaterialProperty(bpy.types.Operator):
    bl_idname = "material.wot_remove_bigworld_property"
    bl_label = "Remove WoT Material Property"
    bl_description = "Remove the WoT property and its matching Shader Editor node(s)"
    bl_options = {'REGISTER', 'UNDO'}

    prop_name: bpy.props.StringProperty(options={'HIDDEN'})
    prop_type: bpy.props.StringProperty(options={'HIDDEN'})
    prop_key: bpy.props.StringProperty(options={'HIDDEN'})  # legacy operator compatibility

    @classmethod
    def poll(cls, context):
        return bool(_context_wot_material(context))

    def execute(self, context):
        mat = _context_wot_material(context)
        if mat is None:
            return {'CANCELLED'}
        name = self.prop_name.strip()
        typ = self.prop_type.strip().upper()
        if not name and self.prop_key:
            legacy = self.prop_key
            for prefix, ptype in (("bw_tex_", "TEXTURE"), ("bw_vector4_", "VECTOR4"), ("bw_vector_", "VECTOR4"), ("bw_bool_", "BOOL"), ("bw_int_", "INT"), ("bw_float_", "FLOAT")):
                if legacy.startswith(prefix):
                    name = legacy[len(prefix):]
                    typ = ptype
                    break
        if name:
            wot_remove_property_nodes(mat, name, typ or None)
        return {'FINISHED'}



_WOT_DDS_FORMAT_VALUES = (
    'BC1_UNORM', 'BC1_UNORM_SRGB',
    'BC2_UNORM', 'BC2_UNORM_SRGB',
    'BC3_UNORM', 'BC3_UNORM_SRGB',
    'BC4_UNORM', 'BC4_SNORM',
    'BC5_UNORM', 'BC5_SNORM',
    'BC7_UNORM', 'BC7_UNORM_SRGB',
    'R8_UNORM',
    'R8G8B8A8_UNORM', 'R8G8B8A8_UNORM_SRGB',
    'R16_FLOAT', 'R32_FLOAT',
    'R16G16B16A16_UNORM', 'R16G16B16A16_FLOAT',
    'R32G32B32A32_FLOAT',
    'B8G8R8A8_UNORM', 'B8G8R8A8_UNORM_SRGB', 'B8G8R8X8_UNORM',
    'A8_UNORM',
)
_WOT_DDS_ENUM_CACHE = {}


def _wot_recommended_dds_format(item, node=None):
    """UI recommendation only; exporter fallback remains unchanged."""
    if item is not None:
        original = str(getattr(item, 'dds_auto_format', '') or '').strip()
        if original:
            return original
        current = str(getattr(item, 'dds_format', '') or '').strip()
        if current:
            return current
    image = getattr(node, 'image', None) if node is not None else None
    name = str(getattr(image, 'name', '') or '').lower()
    # Match the exporter's long-standing fallback exactly.
    return 'BC7_UNORM' if '_anm' in name else 'BC1_UNORM'


def _wot_dds_format_items(self, context):
    mat = _context_wot_material(context)
    item = wot_find_material_item(mat, self.prop_name, 'TEXTURE') if mat else None
    node = wot_texture_node(mat, self.prop_name) if mat else None
    recommended = _wot_recommended_dds_format(item, node)
    current = str(getattr(item, 'dds_format', '') or '').strip() if item is not None else ''
    effective = current or recommended

    values = list(_WOT_DDS_FORMAT_VALUES)
    for value in (recommended, effective):
        if value and value not in values:
            values.insert(0, value)

    cache_key = (recommended, effective, tuple(values))
    cached = _WOT_DDS_ENUM_CACHE.get(cache_key)
    if cached is not None:
        return cached

    items = []
    for index, value in enumerate(values):
        marks = ''
        if value == recommended:
            marks += '★ '
        if value == effective:
            marks += '✓ '
        label = marks + value
        desc = 'Recommended/original format' if value == recommended else 'DDS export format'
        items.append((value, label, desc, index))
    _WOT_DDS_ENUM_CACHE[cache_key] = items
    return items


class WOT_OT_SetTextureDDSFormat(bpy.types.Operator):
    bl_idname = 'material.wot_set_texture_dds_format'
    bl_label = 'Set DDS Export Format'
    bl_description = 'Choose the DDS format used by texconv for this texture'
    bl_options = {'REGISTER', 'UNDO'}

    prop_name: bpy.props.StringProperty(options={'HIDDEN'})
    dds_format: bpy.props.EnumProperty(name='DDS Format', items=_wot_dds_format_items)

    @classmethod
    def poll(cls, context):
        return bool(_context_wot_material(context))

    def execute(self, context):
        mat = _context_wot_material(context)
        item = wot_find_material_item(mat, self.prop_name, 'TEXTURE') if mat else None
        if item is None:
            return {'CANCELLED'}
        node = wot_texture_node(mat, self.prop_name)
        if not str(getattr(item, 'dds_auto_format', '') or '').strip():
            item.dds_auto_format = _wot_recommended_dds_format(item, node)
        item.dds_format = str(self.dds_format or '')
        return {'FINISHED'}


class WOT_OT_SelectTextureImportedPath(bpy.types.Operator):
    bl_idname = "material.wot_select_texture_imported_path"
    bl_label = "Select Texture Export Folder"
    bl_description = "Select an export directory or DDS; DDS also loads the node Image and source format"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty(name="Path", subtype='FILE_PATH')
    prop_name: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return bool(_context_wot_material(context))

    def invoke(self, context, event):
        mat = _context_wot_material(context)
        item = wot_find_material_item(mat, self.prop_name, 'TEXTURE') if mat else None
        base = str(item.imported_path if item is not None else '')
        if base and (os.path.isabs(base) or re.match(r'^[A-Za-z]:[\\/]', base)):
            folder = bpy.path.abspath(base)
        else:
            folder = bpy.path.abspath('//')
        self.filepath = os.path.join(folder, 'SET FROM BLENDER')
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        mat = _context_wot_material(context)
        item = wot_find_material_item(mat, self.prop_name, 'TEXTURE') if mat else None
        if item is None:
            return {'CANCELLED'}
        from .wot_vfs import import_session
        from .wot_vfs.material_texture import assign_texture
        selected = bpy.path.abspath(self.filepath)
        try:
            staged = import_session.stage_for_path(selected)
            virtual = import_session.virtual_folder_picker_path(selected)
            if staged is not None and staged[1] and staged[1].lower().endswith('.dds'):
                assign_texture(mat, self.prop_name, staged[1], context)
            elif os.path.isfile(selected) and selected.lower().endswith('.dds'):
                assign_texture(mat, self.prop_name, selected, context)
            elif virtual is not None:
                item.imported_path = virtual
            else:
                folder = selected if os.path.isdir(selected) else os.path.dirname(selected)
                item.imported_path = wot_resource_dir_from_selected_directory(folder)
        except Exception as exc:
            self.report({'ERROR'}, 'Texture selection failed: %s' % exc)
            return {'CANCELLED'}
        finally:
            import_session.cleanup_folder_pickers()
            # This picker is not an ImportHelper (which has automatic stage
            # completion hooks), so consume its staged DDS immediately.
            if staged is not None:
                import_session.discard_stage(selected)
        return {'FINISHED'}

    def cancel(self, context):
        if wot_vfs is not None:
            wot_vfs.import_session.cleanup_folder_pickers()
            wot_vfs.import_session.discard_other_stages(None)


# --- MATERIAL PANEL ---
class BigWorld_Material_Panel(bpy.types.Panel):
    bl_label = "WoT Model Material"
    bl_idname = "MATERIAL_PT_bigworld_material"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "material"

    @classmethod
    def poll(cls, context):
        return _is_wot_model_mesh_object(context.active_object)

    def draw(self, context):
        obj = context.active_object
        layout = self.layout
        if obj is None:
            return

        if "bw_renderSet_tawso" not in obj:
            obj["bw_renderSet_tawso"] = True
        model_box = layout.box()
        model_box.label(text="RenderSet", icon='MESH_DATA')
        model_box.prop(obj, '["bw_renderSet_tawso"]', text="Treat As World Space Object")

        try:
            _slot_ptr = int(obj.as_pointer())
        except Exception:
            _slot_ptr = 0
        if _slot_ptr and _slot_ptr not in _WOT_MATERIAL_SLOT_STATE:
            _remember_wot_material_slot_state(obj)
        mat = context.material or obj.active_material
        if mat is None:
            layout.operator(WOT_OT_AddBigWorldMaterial.bl_idname, text="Add WoT Material", icon='ADD')
            layout.label(text="This panel is used instead of material Custom Properties.", icon='INFO')
            return

        _ensure_wot_material_defaults(mat)
        # Normal panel redraws must stay cheap.  Live Shader Editor changes are
        # synchronized by the depsgraph event handler below; only bootstrap an
        # old/uninitialized material here once.
        if not bool(getattr(mat, 'wot_material_initialized', False)):
            try:
                wot_sync_material_schema(mat, cleanup_orphans=False)
                _refresh_wot_material_socket_msgbus(mat)
                mat.wot_material_initialized = True
            except Exception:
                pass

        shader = layout.box()
        shader.label(text="BigWorld Material", icon='MATERIAL')
        shader.prop(mat, 'wot_shader_ui_mode', expand=True)
        if mat.wot_shader_ui_mode == 'LIST':
            shader_row = shader.row(align=True)
            shader_row.label(text='fx: ' + os.path.basename(str(mat.BigWorld_Shader_Path or '')))
            shader_row.operator_menu_enum(WOT_OT_SelectMaterialShader.bl_idname, 'shader_choice',
                                          text='Select Shader', icon='DOWNARROW_HLT')
            shader.label(text=str(mat.BigWorld_Shader_Path or ''), icon='FILE')
        else:
            shader_path_row = shader.row(align=True)
            shader_path_row.prop(mat, "BigWorld_Shader_Path", text="fx")
            if wot_vfs is not None:
                pick = shader_path_row.operator('wot_vfs.pick_path', text='', icon='FILE_FOLDER')
                pick.owner_type = 'MATERIAL'
                pick.owner_name = mat.name
                pick.property_name = 'BigWorld_Shader_Path'
                pick.filter_kind = 'SHADER' 

        props_box = layout.box()
        head = props_box.row(align=True)
        head.label(text="Visual Properties", icon='PROPERTIES')
        head.operator(WOT_OT_AddBigWorldMaterialProperty.bl_idname, text="", icon='ADD')

        items = list(getattr(mat, 'wot_visual_properties', ()))
        order = {'TEXTURE': 0, 'BOOL': 1, 'VECTOR4': 2, 'FLOAT': 3, 'INT': 4}
        items.sort(key=lambda item: (order.get(item.prop_type, 99), item.property_name.lower()))

        if not items:
            props_box.label(text="No WoT visual properties in the Shader Editor frames.", icon='INFO')

        last_type = None
        for item in items:
            if item.prop_type != last_type:
                labels = {'TEXTURE': 'Textures', 'BOOL': 'Booleans', 'VECTOR4': 'Vector4', 'FLOAT': 'Floats', 'INT': 'Integers'}
                props_box.label(text=labels.get(item.prop_type, item.prop_type), icon='NODETREE')
                last_type = item.prop_type

            if item.prop_type == 'TEXTURE':
                box = props_box.box()
                title = box.row(align=True)
                title.label(text=item.property_name, icon='TEXTURE')
                op = title.operator(WOT_OT_RemoveBigWorldMaterialProperty.bl_idname, text="", icon='X')
                op.prop_name = item.property_name; op.prop_type = item.prop_type
                node = wot_texture_node(mat, item.property_name)
                if node is not None:
                    try:
                        box.prop(node, 'image', text='Blender Texture')
                    except Exception:
                        pass
                export_name = wot_image_name_to_dds(getattr(node, 'image', None) if node is not None else None)
                box.label(text="DDS Name: " + (export_name or "SET FROM BLENDER"), icon='IMAGE_DATA')
                recommended_fmt = _wot_recommended_dds_format(item, node)
                current_fmt = str(getattr(item, 'dds_format', '') or '').strip() or recommended_fmt
                fmt_row = box.row(align=True)
                fmt_op = fmt_row.operator_menu_enum(
                    WOT_OT_SetTextureDDSFormat.bl_idname,
                    'dds_format',
                    text='Export Format: ' + current_fmt + (' ★' if current_fmt == recommended_fmt else ''),
                    icon='DOWNARROW_HLT',
                )
                fmt_op.prop_name = item.property_name
                path_row = box.row(align=True)
                path_row.prop(item, 'imported_path', text='Imported Path')
                op = path_row.operator(WOT_OT_SelectTextureImportedPath.bl_idname, text="", icon='FILE_FOLDER')
                op.prop_name = item.property_name
            else:
                row = props_box.row(align=True)
                if item.prop_type == 'BOOL':
                    row.prop(item, 'bool_value', text=item.property_name)
                elif item.prop_type == 'INT':
                    row.prop(item, 'int_value', text=item.property_name)
                elif item.prop_type == 'FLOAT':
                    row.prop(item, 'float_value', text=item.property_name)
                elif item.prop_type == 'VECTOR4':
                    row.prop(item, 'vector_value', text=item.property_name)
                op = row.operator(WOT_OT_RemoveBigWorldMaterialProperty.bl_idname, text="", icon='X')
                op.prop_name = item.property_name; op.prop_type = item.prop_type

        if mat.use_nodes:
            tools = layout.box()
            tools.label(text="Material / UV Tools", icon='NODETREE')
            tools.operator(MATERIAL_OT_read_uv_bounds.bl_idname, icon='UV')


# --- OPERATORS ---
class Import_From_CtreeFile(bpy.types.Operator, ImportHelper):
    bl_idname = "import_model.ctree_model"
    bl_label = "Import Ctree Model"
    bl_options = {"UNDO"}
    filename_ext = ".ctree"
    filter_glob: bpy.props.StringProperty(default="*.ctree", options={"HIDDEN"})
    def execute(self, context):
        ctree_load(bpy.context.view_layer.active_layer_collection.collection, Path(self.filepath))
        return {"FINISHED"}


class Import_From_ModelFile(bpy.types.Operator, ImportHelper):
    bl_idname = "import_model.bwmodel"
    bl_label = "Import Model"
    bl_options = {"UNDO"}
    filename_ext = ".model;.visual*;.primitives*"
    filter_glob: bpy.props.StringProperty(default="*.temp_model;*.model;*.visual*;*.primitives*", options={"HIDDEN"})
    import_empty: bpy.props.BoolProperty(name="Import Empty", default=True)
    import_textures: bpy.props.BoolProperty(name="Import Textures", default=True)

    def execute(self, context):
        try:
            col = bpy.context.view_layer.active_layer_collection.collection
            before = set(bpy.data.objects.keys())
            if self.import_textures: load_bw_primitive_textured(col, Path(self.filepath), self.import_empty, finder=_global_finder, context={'last_pkg': None})
            else: load_bw_primitive_from_file(col, Path(self.filepath), self.import_empty)

            # Preserve where a directly imported model came from. Standalone
            # animation export can then infer the embedded model reference from
            # the selected armature without changing the model export pipeline.
            try:
                from .animation_io.metadata import model_resource_path_from_filesystem, mark_armature_model_source
                logical, _origin = model_resource_path_from_filesystem(self.filepath)
                for name in set(bpy.data.objects.keys()) - before:
                    obj = bpy.data.objects.get(name)
                    if obj is not None and obj.type == 'ARMATURE':
                        mark_armature_model_source(obj, source_path=self.filepath, resource_path=logical)
            except Exception:
                pass
        except Exception: return {"CANCELLED"}
        return {"FINISHED"}

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "import_empty")
        layout.prop(self, "import_textures")


class NODE_OT_add_wot_vfx_node(bpy.types.Operator):
    """Add VFX Node from Library"""
    bl_idname = "node.add_wot_vfx_node"
    bl_label = "VFX WoT Animation Node"
    bl_options = {'REGISTER', 'UNDO'}
    def execute(self, context):
        return {'FINISHED'}

def menu_func_add_wot_node(self, context):
    layout = self.layout
    layout.separator()
    try:
        if getattr(context.space_data, 'tree_type', '') == 'ShaderNodeTree' and _context_wot_material(context) is not None:
            layout.menu("NODE_MT_wot_material_submenu", icon='MATERIAL')
    except Exception:
        pass
    layout.menu("NODE_MT_wot_vfx_submenu", icon='PARTICLES')

class NODE_MT_wot_material_submenu(bpy.types.Menu):
    bl_label = "WoT Material"
    bl_idname = "NODE_MT_wot_material_submenu"
    def draw(self, context):
        layout = self.layout
        layout.operator(WOT_OT_AddBigWorldMaterialProperty.bl_idname, text="Add WoT Material Property...", icon='ADD')

class NODE_MT_wot_vfx_submenu(bpy.types.Menu):
    bl_label = "WoT VFX Tools"
    bl_idname = "NODE_MT_wot_vfx_submenu"
    def draw(self, context):
        layout = self.layout
        layout.operator(NODE_OT_add_wot_vfx_node.bl_idname, text="Add WoT VFX System", icon='NODE_COMPOSITING')

class MATERIAL_OT_read_uv_bounds(bpy.types.Operator):
    """Calculate UV bounds and write to VFX Node"""
    bl_idname = "material.read_bw_uv_bounds"
    bl_label = "Extract Values from UV"
    bl_options = {'REGISTER', 'UNDO'}
    
    @classmethod
    def poll(cls, context):
        obj = context.active_object
        # Only poll True if the object is a MESH and has an active material.
        return obj and obj.type == 'MESH' and obj.active_material

    def execute(self, context):
        obj = context.active_object
        mat = obj.active_material
        
        if not mat.use_nodes:
            self.report({'WARNING'}, "Material does not use nodes!")
            return {'CANCELLED'}
            
        mesh = obj.data
        if not mesh.uv_layers.active:
            self.report({'WARNING'}, "No active UV map found on object!")
            return {'CANCELLED'}
            
        # Get all UV coordinates from the active UV layer
        uv_layer = mesh.uv_layers.active.data
        uvs = [loop_uv.uv for loop_uv in uv_layer]
        
        if not uvs:
            return {'CANCELLED'}
            
        # Calculate bounding box
        min_u = min([uv[0] for uv in uvs])
        max_u = max([uv[0] for uv in uvs])
        min_v = min([uv[1] for uv in uvs])
        max_v = max([uv[1] for uv in uvs])
        
        # Find the VFX Animation Node
        anim_node = None
        for node in mat.node_tree.nodes:
            if node.type == 'GROUP' and node.node_tree and "VFX_WoT_Animation_Node" in node.node_tree.name:
                anim_node = node
                break
            elif node.name == "VFX_WoT_Animation_Node":
                anim_node = node
                break
                
        if not anim_node:
            self.report({'WARNING'}, "VFX_WoT_Animation_Node not found in material!")
            return {'CANCELLED'}
            
        # Apply values to the specific inputs shown in the image
        try:
            anim_node.inputs["particle.UV_set.left"].default_value = min_u
            anim_node.inputs["particle.UV_set.right"].default_value = max_u
            anim_node.inputs["particle.UV_set.down"].default_value = min_v
            anim_node.inputs["particle.UV_set.up"].default_value = max_v
            
            self.report({'INFO'}, f"UV bounds extracted: L:{min_u:.3f} R:{max_u:.3f} D:{min_v:.3f} U:{max_v:.3f}")
        except KeyError as e:
            self.report({'ERROR'}, f"Input socket not found on node: {e}")
            return {'CANCELLED'}

        return {'FINISHED'}


# --- EXPORT HELPERS ---
def get_nodes_by_empty(obj, export_info, bone=None, is_root=True):
    from mathutils import Matrix
    
    if is_root:
        node_name = "Scene Root"
        matrix_to_write = [list(row) for row in Matrix()]
        export_info[node_name] = {"matrix": matrix_to_write, "children": {}}
        
        if obj and obj.type == 'ARMATURE':
            for root_bone in obj.data.bones:
                if not root_bone.parent:
                    if root_bone.name == "Scene Root":
                        for child_bone in root_bone.children:
                            get_nodes_by_empty(obj, export_info[node_name]["children"], child_bone, False)
                    else:
                        get_nodes_by_empty(obj, export_info[node_name]["children"], root_bone, False)
        obj_models = [c for c in obj.children if c.type == 'MESH' and not c.get('hk_easy_box') and not c.get('wot_havok_editor_node')]
        return obj_models
    
    else:
        node_name = bone.name
        if node_name == "Scene Root":
             for child_bone in bone.children:
                 get_nodes_by_empty(obj, export_info, child_bone, False)
             return

        if bone.parent:
            local_mat = bone.parent.matrix_local.inverted() @ bone.matrix_local
        else:
            local_mat = bone.matrix_local
            
        matrix_to_write = [list(row) for row in local_mat]
        export_info[node_name] = {"matrix": matrix_to_write, "children": {}}
        
        for child_bone in bone.children:
            get_nodes_by_empty(obj, export_info[node_name]["children"], child_bone, False)
VF_ITEMS = [
    ("set3/xyznuviiiwwtbpc", "40-byte (Skinned/Standard)", ""),
    ("set3/xyznuvitbpc", "36-byte (xyznuvitbpc)", ""),
    ("set3/xyznuvtbpc", "32-byte (xyznuvtbpc)", ""),
    ("set3/xyznuviiiwwpc", "32-byte (xyznuviiiwwpc)", ""),
    ("set3/xyznuvpc", "24-byte (xyznuvpc)", ""),
    ("xyz", "12-byte (xyz)", "")
]

SHADER_ITEMS = [
    ("shaders/controlPoint/wg_controlPointRadius.fx", "wg_controlPointRadius.fx", ""),
    ("shaders/custom/coloronly_alpha.fx", "coloronly_alpha.fx", ""),
    ("shaders/custom/emissive.fx", "emissive.fx", ""),
    ("shaders/custom/emissive_angle_falloff.fx", "emissive_angle_falloff.fx", ""),
    ("shaders/custom/emissive_playground.fx", "emissive_playground.fx", ""),
    ("shaders/custom/env_color_mask.fx", "env_color_mask.fx", ""),
    ("shaders/custom/hw_volumetric_effect_vtx.fx", "hw_volumetric_effect_vtx.fx", ""),
    ("shaders/custom/interior_mapping.fx", "interior_mapping.fx", ""),
    ("shaders/custom/intersection_sphere.fx", "intersection_sphere.fx", ""),
    ("shaders/custom/shield_shimmer.fx", "shield_shimmer.fx", ""),
    ("shaders/custom/ui_3D.fx", "ui_3D.fx", ""),
    ("shaders/custom/VAT.fx", "VAT.fx", ""),
    ("shaders/custom/vector_animation.fx", "vector_animation.fx", ""),
    ("shaders/custom/vector_animation_2.fx", "vector_animation_2.fx", ""),
    ("shaders/custom/volumetric_effect.fx", "volumetric_effect.fx", ""),
    ("shaders/custom/volumetric_effect_freshnel_invert.fx", "volumetric_effect_freshnel_invert.fx", ""),
    ("shaders/custom/volumetric_effect_layer_vtx.fx", "volumetric_effect_layer_vtx.fx", ""),
    ("shaders/custom/volumetric_effect_vtx.fx", "volumetric_effect_vtx.fx", ""),
    ("shaders/custom/volumetric_effect_vtx_skinned.fx", "volumetric_effect_vtx_skinned.fx", ""),
    ("shaders/decals/PBS_mesh_decal.fx", "PBS_mesh_decal.fx", ""),
    ("shaders/environment/light_flare.fx", "light_flare.fx", ""),
    ("shaders/environment/sky_box.fx", "sky_box.fx", ""),
    ("shaders/environment/sky_box_HDR.fx", "sky_box_HDR.fx", ""),
    ("shaders/gpu_particles/gpu_particle_pbs_ext.fx", "gpu_particle_pbs_ext.fx", ""),
    ("shaders/particles/wg_particles.fx", "wg_particles.fx", ""),
    ("shaders/std_effects/fur_skinned.fx", "fur_skinned.fx", ""),
    ("shaders/std_effects/glow.fx", "glow.fx", ""),
    ("shaders/std_effects/glow_tone_mapping_compensation.fx", "glow_tone_mapping_compensation.fx", ""),
    ("shaders/std_effects/lightonly.fx", "lightonly.fx", ""),
    ("shaders/std_effects/lightonly_add.fx", "lightonly_add.fx", ""),
    ("shaders/std_effects/lightonly_alpha.fx", "lightonly_alpha.fx", ""),
    ("shaders/std_effects/lightonly_alpha_modalpha.fx", "lightonly_alpha_modalpha.fx", ""),
    ("shaders/std_effects/lightonly_skinned.fx", "lightonly_skinned.fx", ""),
    ("shaders/std_effects/lightonly_specmap.fx", "lightonly_specmap.fx", ""),
    ("shaders/std_effects/normalmap_specmap.fx", "normalmap_specmap.fx", ""),
    ("shaders/std_effects/PBS_ext.fx", "PBS_ext.fx", ""),
    ("shaders/std_effects/PBS_ext_detail.fx", "PBS_ext_detail.fx", ""),
    ("shaders/std_effects/PBS_ext_detail_dual.fx", "PBS_ext_detail_dual.fx", ""),
    ("shaders/std_effects/PBS_ext_detail_repaint.fx", "PBS_ext_detail_repaint.fx", ""),
    ("shaders/std_effects/PBS_ext_detail_repaint_rigid_skinned.fx", "PBS_ext_detail_repaint_rigid_skinned.fx", ""),
    ("shaders/std_effects/PBS_ext_detail_rigid_skinned.fx", "PBS_ext_detail_rigid_skinned.fx", ""),
    ("shaders/std_effects/PBS_ext_dissolve_skinned_dual.fx", "PBS_ext_dissolve_skinned_dual.fx", ""),
    ("shaders/std_effects/PBS_ext_dual.fx", "PBS_ext_dual.fx", ""),
    ("shaders/std_effects/PBS_ext_dual_skinned.fx", "PBS_ext_dual_skinned.fx", ""),
    ("shaders/std_effects/PBS_ext_repaint.fx", "PBS_ext_repaint.fx", ""),
    ("shaders/std_effects/PBS_ext_repaint_rigid_skinned.fx", "PBS_ext_repaint_rigid_skinned.fx", ""),
    ("shaders/std_effects/PBS_ext_repaint_skinned.fx", "PBS_ext_repaint_skinned.fx", ""),
    ("shaders/std_effects/PBS_ext_rigid_skinned.fx", "PBS_ext_rigid_skinned.fx", ""),
    ("shaders/std_effects/PBS_ext_rigid_skinned_dual.fx", "PBS_ext_rigid_skinned_dual.fx", ""),
    ("shaders/std_effects/PBS_ext_skinned.fx", "PBS_ext_skinned.fx", ""),
    ("shaders/std_effects/PBS_ext_skinned_dual.fx", "PBS_ext_skinned_dual.fx", ""),
    ("shaders/std_effects/PBS_ext_skinned_repaint.fx", "PBS_ext_skinned_repaint.fx", ""),
    ("shaders/std_effects/PBS_flag.fx", "PBS_flag.fx", ""),
    ("shaders/std_effects/PBS_flag_skinned.fx", "PBS_flag_skinned.fx", ""),
    ("shaders/std_effects/PBS_glass.fx", "PBS_glass.fx", ""),
    ("shaders/std_effects/PBS_glass_rigid_skinned.fx", "PBS_glass_rigid_skinned.fx", ""),
    ("shaders/std_effects/PBS_glass_skinned.fx", "PBS_glass_skinned.fx", ""),
    ("shaders/std_effects/PBS_sss_skinned.fx", "PBS_sss_skinned.fx", ""),
    ("shaders/std_effects/PBS_tank.fx", "PBS_tank.fx", ""),
    ("shaders/std_effects/PBS_tank_crash.fx", "PBS_tank_crash.fx", ""),
    ("shaders/std_effects/PBS_tank_damage.fx", "PBS_tank_damage.fx", ""),
    ("shaders/std_effects/PBS_tank_fade.fx", "PBS_tank_fade.fx", ""),
    ("shaders/std_effects/PBS_tank_precise_edge.fx", "PBS_tank_precise_edge.fx", ""),
    ("shaders/std_effects/PBS_tank_skinned.fx", "PBS_tank_skinned.fx", ""),
    ("shaders/std_effects/PBS_tank_skinned_ao.fx", "PBS_tank_skinned_ao.fx", ""),
    ("shaders/std_effects/PBS_tank_skinned_crash.fx", "PBS_tank_skinned_crash.fx", ""),
    ("shaders/std_effects/PBS_tank_tracks.fx", "PBS_tank_tracks.fx", ""),
    ("shaders/std_effects/PBS_tank_uvtransform_skinned_ao.fx", "PBS_tank_uvtransform_skinned_ao.fx", ""),
    ("shaders/std_effects/pbs_tank_skinned.fx", "pbs_tank_skinned.fx (Lowercase)", ""),
    ("shaders/std_effects/PBS_tiled.fx", "PBS_tiled.fx", ""),
    ("shaders/std_effects/PBS_tiled_atlas_global.fx", "PBS_tiled_atlas_global.fx", ""),
    ("shaders/std_effects/PBS_tiled_global.fx", "PBS_tiled_global.fx", ""),
    ("shaders/std_effects/PBS_tiled_global_skinned.fx", "PBS_tiled_global_skinned.fx", ""),
    ("shaders/std_effects/PBS_tiled_rigid_skinned.fx", "PBS_tiled_rigid_skinned.fx", ""),
    ("shaders/std_effects/PBS_tiled_skinned.fx", "PBS_tiled_skinned.fx", ""),
    ("shaders/std_effects/PBS_wheel_skinned.fx", "PBS_wheel_skinned.fx", ""),
    ("shaders/std_effects/PBS_wheel_skinned_crash.fx", "PBS_wheel_skinned_crash.fx", ""),
    ("shaders/std_effects/red_wall_alpha.fx", "red_wall_alpha.fx", ""),
    ("shaders/wg_particles/pbs_mesh_particles.fx", "pbs_mesh_particles.fx", "")
]

SPACE_ITEMS = [
    ("LOCAL", "Local (Bone/Skinned)", ""),
    ("GLOBAL", "Global (Scene Root)", "")
]

class Export_ModelFile(bpy.types.Operator, ExportHelper):
    bl_idname = "export_model.bwmodel"
    bl_label = "Export Model"
    filename_ext = ".temp_model"
    filter_glob: bpy.props.StringProperty(default="*.temp_model", options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if wot_havok is not None:
            from .havok_io.havok_visual_bundle import linked_armature
            if linked_armature(obj) is not None:return True
        return bool(obj and obj.type in {'EMPTY', 'ARMATURE'} and not obj.get('hk_easy_box') and not (wot_havok is not None and wot_havok.is_havok_armature(obj)))
        
    export_template: bpy.props.EnumProperty(
        name="Export Templates",
        items=(("STANDARD", "Standard Tank", ""), ("SIMPLE", "Simple / Light", ""), ("MANUAL", "Manual (Advanced)", "")),
        default="STANDARD"
    )
    
    export_models: bpy.props.BoolProperty(name="Export Models (.model, .visual, .prim)", default=True)
    export_textures: bpy.props.BoolProperty(name="Export Textures (.dds)", default=True)
    exp_manual_tawso: bpy.props.BoolProperty(name="Manual TreatAsWorldSpace", default=False)
    exp_tawso: bpy.props.BoolProperty(name="Treat As World Space Object", default=True)
    exp_vcolors: bpy.props.BoolProperty(name="Export Vertex Colors", default=True)
    exp_manual_vf: bpy.props.BoolProperty(name="Manual Vertex Format", default=False)
    exp_vf: bpy.props.EnumProperty(items=VF_ITEMS)
    exp_manual_space: bpy.props.BoolProperty(name="Manual Coordinate Space", default=False)
    exp_space: bpy.props.EnumProperty(items=SPACE_ITEMS)
    exp_manual_shader: bpy.props.BoolProperty(name="Manual Shader", default=False)
    exp_shader: bpy.props.EnumProperty(items=SHADER_ITEMS)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "export_models")
        layout.prop(self, "export_textures")
        layout.separator()
        layout.prop(self, "export_template")
        if self.export_template == "MANUAL":
            box = layout.box()
            box.prop(self, "exp_vcolors")
            
            box.prop(self, "exp_manual_vf")
            if self.exp_manual_vf: box.prop(self, "exp_vf", text="")
                
            box.prop(self, "exp_manual_space")
            if self.exp_manual_space: box.prop(self, "exp_space", text="")
                
            box.prop(self, "exp_manual_shader")
            if self.exp_manual_shader: box.prop(self, "exp_shader", text="")
            
            box.prop(self, "exp_manual_tawso")
            if self.exp_manual_tawso: box.prop(self, "exp_tawso")

        if wot_segmented_chassis is not None and context.active_object and context.active_object.get("wot_segmented_chassis", False):
            try:
                from .segmented_chassis.exporter import draw_manual_export_sections
                draw_manual_export_sections(self, context, layout)
            except Exception as exc:
                layout.label(text=f"Segmented export UI error: {exc}", icon='ERROR')

    def execute(self, context):
        obj = context.active_object
        if not obj: return {'CANCELLED'}
        if wot_havok is not None:
            from .havok_io.havok_visual_bundle import linked_armature
            arm=linked_armature(obj)
            if arm is not None:
                from .havok_io.havok_timeline_motion import require_stopped
                try:require_stopped()
                except ValueError as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
                obj=arm
            
        export_info = {"nodes": {}}
        export_info["export_models"] = self.export_models
        export_info["export_textures"] = self.export_textures
        export_info["root_matrix"] = obj.matrix_world.copy()
        export_info["original_filename"] = obj.get("bw_export_filename", "")
        export_info["export_vcolors"] = True # Varsayılan
        
        if self.export_template == "STANDARD":
            export_info["use_manual_shader"] = False
            
        elif self.export_template == "SIMPLE":
            export_info["use_manual_shader"] = True
            export_info["manual_shader"] = "shaders/custom/vector_animation_2.fx"
            
        elif self.export_template == "MANUAL":
            export_info["export_vcolors"] = self.exp_vcolors
            export_info["use_manual_vf"] = self.exp_manual_vf
            export_info["manual_vf"] = self.exp_vf
            export_info["use_manual_space"] = self.exp_manual_space
            export_info["manual_space"] = self.exp_space
            export_info["use_manual_shader"] = self.exp_manual_shader
            export_info["manual_shader"] = self.exp_shader
            export_info["use_manual_tawso"] = self.exp_manual_tawso
            export_info["manual_tawso"] = self.exp_tawso

        if wot_segmented_chassis is not None and obj.get("wot_segmented_chassis", False):
            try:
                from .segmented_chassis.exporter import manual_export_segmented_chassis
                result = manual_export_segmented_chassis(obj, self.filepath, export_info, context)
                self.report({'INFO'}, f"Segmented chassis export: {result['models']} model(s), {result['tracks']} track(s), XML={result['xml']}")
                return {"FINISHED"}
            except Exception as exc:
                traceback.print_exc()
                self.report({'ERROR'}, f"Segmented chassis export failed: {exc}")
                return {'CANCELLED'}

        obj_models = get_nodes_by_empty(obj, export_info["nodes"])
        if not len(obj_models): return {'CANCELLED'}

        from .export_bw_primitives import BigWorldModelExporter
        bw_exporter = BigWorldModelExporter()
        bw_exporter.export(obj_models, self.filepath, export_info)

        return {"FINISHED"}

class Export_DynamicVisual(bpy.types.Operator, ExportHelper):
    """One destination and one name. The native module determines the HKT name."""
    bl_idname = 'export_model.bw_dynamic_visual'
    bl_label = 'Export Dynamic Visual'
    filename_ext = '.havok'
    filter_glob: bpy.props.StringProperty(default='*.havok', options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        if wot_havok is None:return False
        from .havok_io.havok_visual_bundle import linked_armature
        return bool(linked_armature(context.active_object) is not None)

    def invoke(self, context, event):
        from .havok_io.havok_visual_bundle import linked_armature
        arm=linked_armature(context.active_object)
        if arm is None:return {'CANCELLED'}
        if not self.filepath:
            name=str(arm.get('bw_export_filename','') or arm.get('bw_model_source_path','') or arm.name)
            name=name.replace(chr(92),'/').split('/')[-1]
            name=re.sub(r'\.(model|visual_processed|primitives_processed|havok)$','',name,flags=re.I)
            name=re.sub(r'[^A-Za-z0-9_.-]','_',name).strip('._') or 'model'
            self.filepath=name+'.havok'
        return ExportHelper.invoke(self,context,event)

    def draw(self, context):
        pass  # Standard file browser: destination folder and Havok filename only.

    def execute(self, context):
        from .havok_io import havok_visual_bundle as bundle
        try:
            arm=bundle.linked_armature(context.active_object)
            if arm is None:raise ValueError('Select a visual model with linked Havok')
            if arm.get('wot_segmented_chassis',False):raise ValueError('Dynamic Visual export does not support segmented chassis')
            info=dict(nodes={},root_matrix=arm.matrix_world.copy(),original_filename=arm.get('bw_export_filename',''),export_vcolors=True,use_manual_shader=False)
            meshes=get_nodes_by_empty(arm,info['nodes'])
            paths=bundle.export_dynamic_visual(context,arm,meshes,bpy.path.abspath(self.filepath),info)
            warnings=info.get('wot_hkt_warnings',[])
            if warnings:self.report({'WARNING'},'Dynamic Visual exported; %d binding warning(s). See system console.'%len(warnings))
            else:self.report({'INFO'},'Exported Dynamic Visual (%d files)'%len(paths))
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc();self.report({'ERROR'},str(exc)[:250]);return {'CANCELLED'}

class Export_WoT_Tank_Quick(bpy.types.Operator):
    bl_idname = "export_model.wot_tank_quick"
    bl_label = "Auto-Export Tank to res_mods"
    bl_options = {'REGISTER', 'UNDO'}
    show_dialog: bpy.props.BoolProperty(default=False, options={'HIDDEN'})
    
    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return bool((obj and obj.type == 'EMPTY' and "bw_export_base_path" in obj and
                not (obj.get('wot_havok_tank_root') and obj.get('wot_havok_simple_import')))
                or (wot_havok is not None and wot_havok.is_editable_havok_armature(wot_havok.export_owner(obj))))
        
    def invoke(self, context, event):
        if self.show_dialog: return context.window_manager.invoke_props_dialog(self, width=400)
        else: return self.execute(context)
            
    def draw(self, context):
        layout = self.layout
        scn = context.scene
        
        layout.label(text="Auto-Export Settings", icon='EXPORT')
        active=context.active_object
        hk_owner=(wot_havok.export_owner(active) if wot_havok is not None else None)
        if active is not None and (active.get('wot_havok_tank_root') or hk_owner is not None):
            mode=(hk_owner or active).get('wot_havok_import_mode','PRO')
            layout.label(text='Export collision_client Havok to res_mods')
            if mode in ('NORMAL','PRO'):
                layout.label(text='Pro: Native Havok editor', icon='OUTLINER_OB_MESH')
            else:
                layout.label(text='Simple preview cannot export', icon='ERROR')
            layout.label(text='Original game files are never overwritten', icon='INFO')
            return
        layout.prop(scn, "wot_export_with_lods")
        
        if scn.wot_export_with_lods:
            layout.row().prop(scn, "wot_export_lod", expand=True)
            layout.prop(scn, "wot_export_has_parent")
            if scn.wot_export_has_parent:
                layout.prop(scn, "wot_export_extent")
                
        layout.separator()
        layout.label(text="Advanced Overrides", icon='MODIFIER')
        box = layout.box()
        box.prop(scn, "wot_exp_vcolors")
        
        box.prop(scn, "wot_exp_manual_vf")
        if scn.wot_exp_manual_vf: box.prop(scn, "wot_exp_vf", text="")
            
        box.prop(scn, "wot_exp_manual_space")
        if scn.wot_exp_manual_space: box.prop(scn, "wot_exp_space", text="")
            
        box.prop(scn, "wot_exp_manual_shader")
        if scn.wot_exp_manual_shader: box.prop(scn, "wot_exp_shader", text="")
        box.prop(scn, "wot_exp_manual_tawso")
        if scn.wot_exp_manual_tawso: box.prop(scn, "wot_exp_tawso")
    def execute(self, context):
        scn = context.scene
        target_tank = context.active_object
        if wot_havok is not None and wot_havok.is_editable_havok_armature(wot_havok.export_owner(target_tank)):
            try:
                wot_havok.export_armature(context, wot_havok.export_owner(target_tank))
                self.report({'INFO'}, 'Havok armature exported to res_mods')
                return {'FINISHED'}
            except Exception as exc:
                traceback.print_exc()
                self.report({'ERROR'}, str(exc)[:230])
                return {'CANCELLED'}
        if target_tank is not None and target_tank.get('wot_havok_tank_root'):
            if wot_havok is None:
                self.report({'ERROR'}, 'Havok integration unavailable')
                return {'CANCELLED'}
            try:
                result = wot_havok.quick_export_tank(context, target_tank)
                self.report({'INFO'}, 'Exported %d Havok files to res_mods' % len(result))
                return {'FINISHED'}
            except Exception as exc:
                traceback.print_exc()
                self.report({'ERROR'}, str(exc)[:230])
                return {'CANCELLED'}

        if not target_tank or "bw_export_base_path" not in target_tank:
            self.report({'ERROR'}, "Selected object is not a valid Tank Root!")
            return {'CANCELLED'}
            
        prefs = context.preferences.addons[__package__].preferences
        base_path = target_tank["bw_export_base_path"]
        
        # --- AUTO-VERSION READER (version.xml) ---
        version_str = "1.24.0.0" 
        version_file = os.path.join(prefs.wot_game_path, "version.xml")
        if os.path.exists(version_file):
            try:
                with open(version_file, "r", encoding="utf-8", errors="ignore") as f:
                    match = re.search(r'<version>\s*v\.([0-9\.]+)\s*#', f.read())
                    if match: version_str = match.group(1)
            except: pass
            
        res_mods_dir = os.path.join(prefs.wot_game_path, "res_mods", version_str)
        
        # Force lod0 if LODs are disabled
        lod_folder = scn.wot_export_lod if scn.wot_export_with_lods else "lod0"
        export_dir = os.path.normpath(os.path.join(res_mods_dir, base_path, lod_folder))
        os.makedirs(export_dir, exist_ok=True)
        
        export_info = {
            "export_models": True, "export_textures": True,
            "wot_export_with_lods": scn.wot_export_with_lods,
            "wot_export_lod": scn.wot_export_lod,
            "wot_export_has_parent": scn.wot_export_has_parent,
            "wot_export_extent": scn.wot_export_extent,
            "wot_base_path": base_path,
            "export_vcolors": scn.wot_exp_vcolors,
            "use_manual_vf": scn.wot_exp_manual_vf,
            "manual_vf": scn.wot_exp_vf,
            "use_manual_space": scn.wot_exp_manual_space,
            "manual_space": scn.wot_exp_space,
            "use_manual_shader": scn.wot_exp_manual_shader,
            "manual_shader": scn.wot_exp_shader,
            "use_manual_tawso": scn.wot_exp_manual_tawso,
            "manual_tawso": scn.wot_exp_tawso
        }
        
        from .export_bw_primitives import BigWorldModelExporter
        exporter = BigWorldModelExporter()
        
        valid_children = [c for c in target_tank.children if c.type == 'ARMATURE' and "bw_export_filename" in c]
        total_parts = len(valid_children)
        
        wm = context.window_manager
        wm.progress_begin(0, 100) 
        
        exported_count = 0
        for idx, child in enumerate(valid_children):
            
            progress_pct = int((idx / max(total_parts, 1)) * 100)
            wm.progress_update(progress_pct)
            context.workspace.status_text_set(f"WoT Export: processing {child['bw_export_filename']} ({progress_pct}%)...")
            bpy.ops.wm.redraw_timer(type='DRAW_WIN_SWAP', iterations=1)
            
            part_nodes = {}
            if wot_segmented_chassis is not None and child.get("wot_segmented_chassis", False):
                from .segmented_chassis.exporter import chassis_model_meshes_and_nodes
                meshes, part_nodes = chassis_model_meshes_and_nodes(child)
            else:
                meshes = get_nodes_by_empty(child, part_nodes) 
            
            if meshes:
                filename = child["bw_export_filename"]
                filepath = os.path.join(export_dir, filename + ".temp_model")
                
                export_info["original_filename"] = filename
                export_info["root_matrix"] = child.matrix_world.copy()
                export_info["nodes"] = part_nodes
                
                exporter.export(meshes, filepath, export_info)
                exported_count += 1

        if wot_segmented_chassis is not None:
            try:
                from .segmented_chassis.exporter import auto_export_segmented_for_tank
                seg_result = auto_export_segmented_for_tank(target_tank, res_mods_dir, export_info, context)
                print(f"[WoT Segmented Chassis] auto export: {seg_result}")
            except Exception as seg_exc:
                traceback.print_exc()
                self.report({'WARNING'}, f"Segmented track resources: {seg_exc}")
                
        wm.progress_end()
        context.workspace.status_text_set(None)
        
        self.report({'INFO'}, f"Tank ({version_str}) exported to res_mods folder!")
        return {'FINISHED'}

class Export_WoT_VFX_Memory_Quick(bpy.types.Operator):
    bl_idname = "export_model.wot_vfx_memory_quick"
    bl_label = "Auto-Export VFX to Game Memory"
    bl_options = {'REGISTER', 'UNDO'}
    
    @classmethod
    def poll(cls, context):
        return True
        
    def execute(self, context):
        prefs = context.preferences.addons[__package__].preferences
        
        if prefs.wot_use_jit_compiler:
            self.report({'INFO'}, "JIT Compiler kullanılarak belleğe yazılıyor... (WIP)")
        else:
            self.report({'INFO'}, "Dahili Python Packer kullanılarak belleğe yazılıyor... (WIP)")
            
        return {'FINISHED'}

class VIEW3D_PT_wot_vfx_panel(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "WoT Import"
    bl_label = "VFX & Effect Explorer"

    def draw(self, context):
        layout = self.layout
        scn = context.scene

        layout.label(text="Oyun Paketlerinden Ara:", icon='VIEWZOOM')
        layout.row().prop(scn, "wot_vfx_search_type", expand=True)
        
        box = layout.box()
        box.label(text="İleride burası dolacak...", icon='INFO')
        box.label(text="Dosya listesi burada yer alacak.")
        
        layout.separator()
        row = layout.row()
        row.scale_y = 1.2
        row.operator("import_model.dummy_load", text="Import Seçileni", icon='IMPORT') # Şimdilik dummy butonu bağladım
def _wot_material_is_managed(mat):
    if mat is None:
        return False
    try:
        if bool(getattr(mat, 'wot_material_initialized', False)):
            return True
        if len(getattr(mat, 'wot_visual_properties', ())) > 0:
            return True
        tree = getattr(mat, 'node_tree', None)
        if tree is None:
            return False
        nodes = tree.nodes
        return any(nodes.get(name) is not None for name in (
            'BW_FRAME_Textures', 'BW_FRAME_Bools', 'BW_FRAME_Vector4',
            'BW_FRAME_Floats', 'BW_FRAME_Ints',
        ))
    except Exception:
        return False


def _touch_wot_material(mat):
    """Keep only a tiny LRU of materials that were actually edited/observed."""
    if mat is None:
        return
    try:
        name = str(mat.name_full)
    except Exception:
        return
    _WOT_MATERIAL_RECENT.pop(name, None)
    _WOT_MATERIAL_RECENT[name] = None
    while len(_WOT_MATERIAL_RECENT) > _WOT_MATERIAL_RECENT_LIMIT:
        try:
            del _WOT_MATERIAL_RECENT[next(iter(_WOT_MATERIAL_RECENT))]
        except Exception:
            break


def _cache_wot_material_tree(mat):
    try:
        tree = getattr(mat, 'node_tree', None)
        if tree is not None:
            ptr = int(tree.as_pointer())
            _WOT_NODETREE_MATERIAL_CACHE[ptr] = str(mat.name_full)
            # O(1) structural sentinel used by depsgraph: ordinary socket-value
            # updates do not change node count and therefore do not trigger a
            # material schema scan.
            _WOT_NODETREE_NODE_COUNTS[ptr] = len(tree.nodes)
    except Exception:
        pass


def _material_for_updated_tree(tree):
    if tree is None:
        return None
    try:
        ptr = int(tree.as_pointer())
    except Exception:
        return None
    cached_name = _WOT_NODETREE_MATERIAL_CACHE.get(ptr)
    if cached_name:
        mat = bpy.data.materials.get(cached_name)
        try:
            if mat is not None and mat.node_tree == tree:
                return mat
        except Exception:
            pass
        _WOT_NODETREE_MATERIAL_CACHE.pop(ptr, None)
    # Do not scan Material datablocks for unrelated compositor/geometry trees.
    try:
        tree_nodes = tree.nodes
        if not any(tree_nodes.get(name) is not None for name in (
            'BW_FRAME_Textures', 'BW_FRAME_Bools', 'BW_FRAME_Vector4',
            'BW_FRAME_Floats', 'BW_FRAME_Ints',
        )):
            return None
    except Exception:
        return None
    # Cache miss is uncommon (first edit after import/load). Resolve once and
    # remember it instead of scanning every material on every event.
    for mat in bpy.data.materials:
        try:
            if mat.node_tree == tree and _wot_material_is_managed(mat):
                _WOT_NODETREE_MATERIAL_CACHE[ptr] = str(mat.name_full)
                return mat
        except Exception:
            continue
    return None


def _wot_material_event_targets(include_recent_fallback=False):
    """Return only materials that are currently visible/active.

    This deliberately does *not* iterate bpy.data.materials.  It is used by
    RNA message-bus callbacks and Undo/Redo so those operations stay O(number
    of open editors), not O(number of materials in the .blend).
    """
    result = {}

    def add_mat(mat):
        if mat is None or not isinstance(mat, bpy.types.Material):
            return
        if not _wot_material_is_managed(mat):
            return
        try:
            result[int(mat.as_pointer())] = mat
        except Exception:
            result[id(mat)] = mat

    def add_id(value):
        if isinstance(value, bpy.types.Material):
            add_mat(value)
        elif isinstance(value, bpy.types.NodeTree):
            add_mat(_material_for_updated_tree(value))

    wm = getattr(bpy.context, 'window_manager', None)
    windows = list(getattr(wm, 'windows', ())) if wm is not None else []
    for window in windows:
        # Active object's material covers edits made from Material Properties.
        try:
            obj = window.view_layer.objects.active
            if obj is not None:
                add_mat(getattr(obj, 'active_material', None))
        except Exception:
            pass
        try:
            screen = window.screen
        except Exception:
            screen = None
        if screen is None:
            continue
        for area in getattr(screen, 'areas', ()):
            if getattr(area, 'type', '') != 'NODE_EDITOR':
                continue
            try:
                space = area.spaces.active
            except Exception:
                continue
            if getattr(space, 'tree_type', '') != 'ShaderNodeTree':
                continue
            for attr in ('id', 'pin'):
                try:
                    add_id(getattr(space, attr, None))
                except Exception:
                    pass
            for attr in ('edit_tree', 'node_tree'):
                try:
                    add_id(getattr(space, attr, None))
                except Exception:
                    pass

    # Context fallback is useful when Blender has not populated window areas yet.
    try:
        obj = bpy.context.active_object
        if obj is not None:
            add_mat(getattr(obj, 'active_material', None))
    except Exception:
        pass

    # Pending materials are already known to have changed; preserve them.
    for name in tuple(_WOT_MATERIAL_SYNC_PENDING.keys()):
        add_mat(bpy.data.materials.get(name))

    if not result and include_recent_fallback:
        # Undo/Redo may transiently have no active editor.  Only use the two most
        # recently touched materials rather than scanning the whole file.
        for name in list(_WOT_MATERIAL_RECENT.keys())[-2:]:
            add_mat(bpy.data.materials.get(name))
    return tuple(result.values())


def _tag_wot_material_ui_redraw():
    try:
        wm = bpy.context.window_manager
        for window in wm.windows:
            screen = window.screen
            if screen is None:
                continue
            for area in screen.areas:
                if area.type in {'PROPERTIES', 'NODE_EDITOR'}:
                    area.tag_redraw()
    except Exception:
        pass


def _flush_wot_material_sync():
    global _WOT_MATERIAL_SYNC_TIMER_RUNNING
    pending = dict(_WOT_MATERIAL_SYNC_PENDING)
    _WOT_MATERIAL_SYNC_PENDING.clear()
    _WOT_MATERIAL_SYNC_TIMER_RUNNING = False
    did_sync = False
    for mat_name, flags in pending.items():
        mat = bpy.data.materials.get(mat_name)
        if mat is None or not _wot_material_is_managed(mat):
            continue
        try:
            cleanup_orphans, after_undo, rebind_msgbus = flags
        except Exception:
            try:
                cleanup_orphans, after_undo = flags
            except Exception:
                cleanup_orphans, after_undo = bool(flags), False
            rebind_msgbus = bool(cleanup_orphans or after_undo)
        try:
            wot_sync_material_schema(
                mat,
                cleanup_orphans=bool(cleanup_orphans),
                after_undo=bool(after_undo),
            )
            _cache_wot_material_tree(mat)
            _touch_wot_material(mat)
            # Rebuilding RNA subscriptions is only needed after a structural
            # change/context switch/Undo, never for every slider tick.
            if rebind_msgbus:
                _refresh_wot_material_socket_msgbus(mat)
            did_sync = True
        except Exception:
            pass
    if did_sync:
        _tag_wot_material_ui_redraw()
    return None


def _queue_wot_material_sync(mat, cleanup_orphans=True, after_undo=False, rebind_msgbus=False):
    global _WOT_MATERIAL_SYNC_TIMER_RUNNING
    if mat is None or not _wot_material_is_managed(mat):
        return
    name = str(mat.name_full)
    old = _WOT_MATERIAL_SYNC_PENDING.get(name, (False, False, False))
    try:
        old_cleanup, old_after_undo, old_rebind = old
    except Exception:
        try:
            old_cleanup, old_after_undo = old
        except Exception:
            old_cleanup, old_after_undo = bool(old), False
        old_rebind = False
    _WOT_MATERIAL_SYNC_PENDING[name] = (
        bool(cleanup_orphans or old_cleanup),
        bool(after_undo or old_after_undo),
        bool(rebind_msgbus or old_rebind),
    )
    _touch_wot_material(mat)
    if _WOT_MATERIAL_SYNC_TIMER_RUNNING:
        return
    _WOT_MATERIAL_SYNC_TIMER_RUNNING = True
    try:
        # One-shot/coalescing timer only. There is no periodic material polling.
        # 20 ms folds slider drags / multi-node edits into one small sync pass.
        bpy.app.timers.register(_flush_wot_material_sync, first_interval=0.02)
    except Exception:
        _WOT_MATERIAL_SYNC_TIMER_RUNNING = False


def _queue_visible_wot_materials(cleanup_orphans=True):
    for mat in _wot_material_event_targets(include_recent_fallback=False):
        _queue_wot_material_sync(mat, cleanup_orphans=cleanup_orphans)


def _wot_material_bound_value_changed(mat_name):
    """RNA callback bound to one managed WoT material only.

    IMPORTANT: do not subscribe to NodeSocketFloat/Node globally here.  A class-wide
    subscription fires for practically every shader socket in the UI and can turn
    the Shader Editor into a redraw/sync storm.
    """
    try:
        mat = bpy.data.materials.get(str(mat_name))
    except Exception:
        mat = None
    if mat is not None and _wot_material_is_managed(mat):
        _queue_wot_material_sync(mat, cleanup_orphans=False, rebind_msgbus=False)


def _wot_material_bound_structure_changed(mat_name):
    try:
        mat = bpy.data.materials.get(str(mat_name))
    except Exception:
        mat = None
    if mat is not None and _wot_material_is_managed(mat):
        _queue_wot_material_sync(mat, cleanup_orphans=True, rebind_msgbus=True)


def _wot_material_context_changed():
    # Low-frequency context event (e.g. entering the Shading workspace).  This is
    # only used to bind per-socket subscriptions for the currently visible WoT
    # material; it never scans every material or every node in the file.
    for mat in _wot_material_event_targets(include_recent_fallback=False):
        _queue_wot_material_sync(mat, cleanup_orphans=False, rebind_msgbus=True)


def _clear_wot_material_socket_msgbus(mat_name=None):
    if mat_name is None:
        names = tuple(_WOT_MATERIAL_SOCKET_MSGBUS_OWNERS.keys())
    else:
        names = (str(mat_name),)
    for name in names:
        owner = _WOT_MATERIAL_SOCKET_MSGBUS_OWNERS.pop(name, None)
        if owner is not None:
            try:
                bpy.msgbus.clear_by_owner(owner)
            except Exception:
                pass


def _refresh_wot_material_socket_msgbus(mat):
    """Subscribe only to sockets/nodes that belong to this WoT material."""
    if mat is None or not _wot_material_is_managed(mat):
        return
    name = str(mat.name_full)
    _clear_wot_material_socket_msgbus(name)
    owner = object()
    _WOT_MATERIAL_SOCKET_MSGBUS_OWNERS[name] = owner

    def subscribe(struct, prop_name, callback=_wot_material_bound_value_changed):
        try:
            # path_resolve(..., False) returns the RNA property itself instead
            # of its Python value.  This is the documented instance-specific
            # msgbus form and avoids any type-wide NodeSocket subscription.
            key = struct.path_resolve(prop_name, False)
        except Exception:
            try:
                key = (struct, prop_name)
            except Exception:
                return
        try:
            bpy.msgbus.subscribe_rna(
                key=key,
                owner=owner,
                args=(name,),
                notify=callback,
                options={'PERSISTENT'},
            )
        except Exception:
            pass

    # The typed panel already contains the logical WoT property list, so this
    # touches only those few parameter nodes instead of the whole node tree.
    try:
        items = tuple(getattr(mat, 'wot_visual_properties', ()))
    except Exception:
        items = ()
    for item in items:
        prop_type = str(getattr(item, 'prop_type', '') or '')
        prop_name = str(getattr(item, 'property_name', '') or '')
        if not prop_name:
            continue
        try:
            nodes = wot_find_property_nodes(mat, prop_name, prop_type)
        except Exception:
            nodes = ()
        if not nodes:
            continue

        # Instance-bound structure fields are cheap and let rename/re-parent
        # edits reach the panel without subscribing to bpy.types.Node globally.
        for node in nodes:
            subscribe(node, 'name', _wot_material_bound_structure_changed)
            subscribe(node, 'parent', _wot_material_bound_structure_changed)

        try:
            if prop_type in {'BOOL', 'INT', 'FLOAT'}:
                subscribe(nodes[0].outputs[0], 'default_value')
            elif prop_type == 'VECTOR4':
                if len(nodes) >= 1:
                    xyz = nodes[0]
                    for i in range(min(3, len(xyz.inputs))):
                        subscribe(xyz.inputs[i], 'default_value')
                if len(nodes) >= 2:
                    subscribe(nodes[1].outputs[0], 'default_value')
            elif prop_type == 'TEXTURE':
                subscribe(nodes[0], 'image')
        except Exception:
            pass


def _register_wot_material_msgbus():
    # Clear the previous broad subscriptions first (important when upgrading the
    # addon without restarting Blender).
    try:
        bpy.msgbus.clear_by_owner(_WOT_MATERIAL_MSGBUS_OWNER)
    except Exception:
        pass
    _clear_wot_material_socket_msgbus()

    # Only low-frequency context changes are global.  Actual shader values are
    # subscribed per concrete socket by _refresh_wot_material_socket_msgbus().
    for key in (
        (bpy.types.Window, 'workspace'),
        (bpy.types.SpaceNodeEditor, 'shader_type'),
    ):
        try:
            bpy.msgbus.subscribe_rna(
                key=key,
                owner=_WOT_MATERIAL_MSGBUS_OWNER,
                args=(),
                notify=_wot_material_context_changed,
                options={'PERSISTENT'},
            )
        except Exception:
            pass


@persistent
def _wot_material_load_post(_dummy):
    # bpy.msgbus subscriptions are cleared when a .blend is loaded.
    _WOT_MATERIAL_SYNC_PENDING.clear()
    _WOT_NODETREE_MATERIAL_CACHE.clear()
    _WOT_NODETREE_NODE_COUNTS.clear()
    _WOT_MATERIAL_RECENT.clear()
    # Keep load_post cheap; tree->material cache is rebuilt lazily from the
    # currently edited material instead of scanning the whole .blend here.
    _register_wot_material_msgbus()


@persistent
def _wot_material_depsgraph_update_post(_scene, depsgraph):
    try:
        for update in getattr(depsgraph, 'updates', ()):
            datablock = getattr(update, 'id', None)
            if isinstance(datablock, bpy.types.Material):
                # Material datablocks are commonly tagged by ordinary socket/UI
                # edits.  Values are handled by per-socket msgbus; doing nothing
                # here also preserves the previous node-count sentinel so a later
                # NodeTree add/delete event cannot be accidentally masked.
                pass
            elif isinstance(datablock, bpy.types.NodeTree):
                mat = _material_for_updated_tree(datablock)
                if mat is not None:
                    try:
                        ptr = int(datablock.as_pointer())
                        count = len(datablock.nodes)
                    except Exception:
                        ptr, count = None, None
                    old_count = _WOT_NODETREE_NODE_COUNTS.get(ptr) if ptr is not None else None
                    if ptr is not None and old_count is None:
                        _WOT_NODETREE_NODE_COUNTS[ptr] = count
                        _queue_wot_material_sync(mat, cleanup_orphans=False, rebind_msgbus=True)
                    elif count != old_count:
                        # Add/delete is the structural event that must rescan the
                        # WoT frames (including atomic Vector4 partner cleanup).
                        _queue_wot_material_sync(mat, cleanup_orphans=True, rebind_msgbus=True)
            elif isinstance(datablock, bpy.types.Object):
                _wot_material_slot_changed(datablock)
    except Exception:
        pass


@persistent
def _wot_material_undo_post(_dummy):
    # Never walk every material on Ctrl+Z.  Undo only needs the material that is
    # visible/active (or, as a fallback, the last two touched materials).
    for mat in _wot_material_event_targets(include_recent_fallback=True):
        _queue_wot_material_sync(mat, cleanup_orphans=False, after_undo=True, rebind_msgbus=True)


@persistent
def _wot_material_redo_post(_dummy):
    for mat in _wot_material_event_targets(include_recent_fallback=True):
        _queue_wot_material_sync(mat, cleanup_orphans=True, after_undo=False, rebind_msgbus=True)


# --- REGISTRATION ---
addon_keymaps = []
classes = (
    WOTMaterialVisualProperty,
    WoT_AddonPreferences,
    PREFERENCES_OT_wot_restore_keymap,
    BigWorld_Material_Panel,
    WOT_OT_AddBigWorldMaterial,
    WOT_OT_AddBigWorldMaterialProperty,
    WOT_OT_SelectMaterialShader,
    WOT_OT_RemoveBigWorldMaterialProperty,
    WOT_OT_SetTextureDDSFormat,
    WOT_OT_SelectTextureImportedPath,
    Import_From_CtreeFile,
    Import_From_ModelFile,
    Import_WoT_Dummy_Load,
    Export_ModelFile,
    Export_DynamicVisual,
    NODE_OT_add_wot_vfx_node,
    NODE_MT_wot_material_submenu,
    NODE_MT_wot_vfx_submenu,
    MATERIAL_OT_read_uv_bounds,
    WoT_TankItem,                
    WOT_UL_TankList,
    VIEW3D_PT_wot_import_panel,
    VIEW3D_PT_wot_vfx_panel,
    Export_WoT_Tank_Quick,
    WOT_OT_LiveSandbox,
    Export_WoT_VFX_Memory_Quick
)

def register():
    if wot_vfs is not None:
        # Install import completion handlers BEFORE Blender registers these
        # operator classes (native File Browser still handles advanced options).
        wot_vfs.install_import_hooks(__package__)
    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.types.TOPBAR_MT_file_import.append(menu_func_import)
    bpy.types.TOPBAR_MT_file_import.append(menu_func_import_ctree)
    bpy.types.TOPBAR_MT_file_export.append(menu_func_export)
    bpy.types.NODE_MT_add.append(menu_func_add_wot_node)
    bpy.types.TOPBAR_MT_window.append(menu_func_window_sandbox)
    if wot_sound_io is not None:
        wot_sound_io.register()
    if wot_vfx_io is not None:
        wot_vfx_io.register()
    # Prefab registers its Shift+A entry first. SEQ/editor resources are then
    # appended immediately beneath it in the same Add menu.
    if wot_prefab is not None:
        wot_prefab.register()
    if wot_seq_io is not None:
        wot_seq_io.register()
    if wot_animation_io is not None:
        wot_animation_io.register()
    if wot_segmented_chassis is not None:
        wot_segmented_chassis.register()
    if wot_vfs is not None:
        wot_vfs.register()
    if wot_havok is not None:
        wot_havok.register()
    
    
    bpy.types.Material.wot_shader_ui_mode = bpy.props.EnumProperty(
        name='Shader Input',
        items=(('LIST', 'From Game List', 'Choose from all known FX shaders'),
               ('MANUAL', 'Manual', 'Edit the shader resource path directly')),
        default='LIST',
    )
    bpy.types.Material.BigWorld_Shader_Path = bpy.props.StringProperty(
        name="fx",
        default="shaders/std_effects/PBS_tank_skinned.fx",
        update=_update_bigworld_shader_path,
    )

    bpy.types.Material.wot_visual_properties = bpy.props.CollectionProperty(type=WOTMaterialVisualProperty)
    bpy.types.Material.wot_material_initialized = bpy.props.BoolProperty(default=False, options={'HIDDEN'})
    bpy.types.Material.wot_material_identifier = bpy.props.StringProperty(default="", options={'HIDDEN'})

    if 'visual_property_descr_dict' in globals():
        for name, desc in visual_property_descr_dict.items():
            setattr(bpy.types.Material, f"BigWorld_{name}", bpy.props.StringProperty(name=name, description=desc.description))

    bpy.types.Material.BigWorld_groupOrigin = bpy.props.StringProperty(name="groupOrigin")
    global custom_icons
    custom_icons = bpy.utils.previews.new()
    icons_dir = os.path.join(os.path.dirname(__file__), "icons")
    if os.path.exists(icons_dir):
        for img in os.listdir(icons_dir):
            if img.endswith(".png"):
                name = os.path.splitext(img)[0]
                custom_icons.load(name, os.path.join(icons_dir, img), 'IMAGE')
    bpy.types.Scene.wot_mem_target_file = bpy.props.StringProperty(
        name="Hedef .vfxbin",
        description="Bellekte aranacak orijinal dosya",
        subtype='FILE_PATH'
    )
    bpy.types.Scene.wot_is_path_valid = bpy.props.BoolProperty(default=False)
    bpy.types.Scene.wot_vfx_search_type = bpy.props.EnumProperty(
        items=[("VFXBIN", ".vfxbin (Particle)", ""), ("EFFBIN", ".effbin (Effect)", "")],
        name="Dosya Türü"
    )
    bpy.types.Scene.wot_exp_manual_tawso = bpy.props.BoolProperty(name="Manual TreatAsWorldSpace", default=False)
    bpy.types.Scene.wot_exp_tawso = bpy.props.BoolProperty(name="Treat As World Space Object", default=True)
    bpy.types.Scene.wot_exp_vcolors = bpy.props.BoolProperty(name="Export Vertex Colors", default=True)
    bpy.types.Scene.wot_exp_manual_vf = bpy.props.BoolProperty(name="Manual Vertex Format", default=False)
    bpy.types.Scene.wot_exp_vf = bpy.props.EnumProperty(items=VF_ITEMS)
    bpy.types.Scene.wot_exp_manual_space = bpy.props.BoolProperty(name="Manual Space", default=False)
    bpy.types.Scene.wot_exp_space = bpy.props.EnumProperty(items=SPACE_ITEMS)
    bpy.types.Scene.wot_exp_manual_shader = bpy.props.BoolProperty(name="Manual Shader", default=False)
    bpy.types.Scene.wot_exp_shader = bpy.props.EnumProperty(items=SHADER_ITEMS)
    bpy.types.Scene.wot_selected_tier = bpy.props.EnumProperty(items=get_dynamic_tiers, update=update_tank_list)
    bpy.types.Scene.wot_selected_nation = bpy.props.EnumProperty(items=get_static_nations, update=update_tank_list) 
    bpy.types.Scene.wot_selected_type = bpy.props.EnumProperty(items=get_static_types, update=update_tank_list) 
    bpy.types.Scene.wot_tank_list = bpy.props.CollectionProperty(type=WoT_TankItem)
    bpy.types.Scene.wot_tank_list_index = bpy.props.IntProperty(update=analyze_tank_structure)
    
    bpy.types.Scene.wot_chassis_index = bpy.props.EnumProperty(items=get_chassis_items, update=update_tank_parts)
    bpy.types.Scene.wot_turret_index = bpy.props.EnumProperty(items=get_turret_items, update=update_tank_parts)
    bpy.types.Scene.wot_gun_index = bpy.props.EnumProperty(items=get_gun_items, update=update_tank_parts)

    bpy.types.Scene.wot_model_state = bpy.props.EnumProperty(
        items=[('NORMAL', 'Normal Model', ''), ('CRASHED', 'Crashed Model', ''),
               ('HAVOK', 'Havok Model', 'Import physical collision meshes')]
    )
    bpy.types.Scene.wot_havok_import_mode = bpy.props.EnumProperty(
        name='Havok Import Mode', items=(
            ('SIMPLE','Simple Import','Original non-exportable merged preview'),
            ('PRO','Pro Import','Native Havok editor (default)')),
        default='PRO')
    bpy.types.Scene.wot_selected_skin = bpy.props.EnumProperty(
        items=get_dynamic_skins, update=update_tank_parts
    )
    bpy.types.Scene.wot_selected_lod = bpy.props.EnumProperty(
        items=get_dynamic_lods
    )
    
    bpy.types.Scene.wot_segmented_chassis = bpy.props.BoolProperty(
        name="Segmentli chassis",
        description="WoT splineDesc/.track verisini kullanarak palet bandını gerçek segment modellerinden oluştur",
        default=True,
    )
    bpy.types.Scene.wot_export_with_lods = bpy.props.BoolProperty(name="Export With LODs", default=False)
    bpy.types.Scene.wot_export_lod = bpy.props.EnumProperty(
        name="LOD",
        items=[(f"lod{i}", f"lod{i}", "") for i in range(8)],
        default="lod0"
    )
    bpy.types.Scene.wot_export_has_parent = bpy.props.BoolProperty(name="There Is a Parent Lod", default=False)
    bpy.types.Scene.wot_export_extent = bpy.props.FloatProperty(name="Extent", default=20.0)

    # --- KEYMAP REGISTRATION ---
    wm = bpy.context.window_manager
    kc = wm.keyconfigs.addon
    if kc:
        km = kc.keymaps.new(name='3D View', space_type='VIEW_3D')
        
        kmi_tank = km.keymap_items.new(Export_WoT_Tank_Quick.bl_idname, 'QUOTE', 'PRESS', alt=True)
        kmi_tank.properties.show_dialog = False 
        addon_keymaps.append((km, kmi_tank))
        
        kmi_vfx = km.keymap_items.new(Export_WoT_VFX_Memory_Quick.bl_idname, 'QUOTE', 'PRESS', alt=True)
        addon_keymaps.append((km, kmi_vfx))

    def safe_init_path():
        if bpy.context and hasattr(bpy.context, "preferences"):
            prefs = bpy.context.preferences.addons[__package__].preferences
            update_game_path_pref(prefs, bpy.context)
        return None 
        
    bpy.app.timers.register(safe_init_path, first_interval=1.0)
    # Do not touch bpy.data here. During add-on registration Blender can expose
    # bpy.data as _RestrictData, where .objects/.materials are intentionally
    # unavailable. Material-slot state and node-tree caches are populated lazily
    # by the panel/depsgraph event paths once Blender is fully initialized.
    if _wot_material_depsgraph_update_post not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_wot_material_depsgraph_update_post)
    if _wot_material_undo_post not in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.append(_wot_material_undo_post)
    if _wot_material_redo_post not in bpy.app.handlers.redo_post:
        bpy.app.handlers.redo_post.append(_wot_material_redo_post)
    if _wot_material_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_wot_material_load_post)
    _register_wot_material_msgbus()


def unregister():
    global _WOT_MATERIAL_POPUP_PENDING, _WOT_MATERIAL_POPUP_MODE, _WOT_MATERIAL_SYNC_TIMER_RUNNING
    _WOT_MATERIAL_POPUP_PENDING = False
    _WOT_MATERIAL_POPUP_MODE = 'EMPTY'
    _WOT_MATERIAL_SLOT_STATE.clear()
    _WOT_MATERIAL_SYNC_PENDING.clear()
    _WOT_NODETREE_MATERIAL_CACHE.clear()
    _WOT_NODETREE_NODE_COUNTS.clear()
    _WOT_MATERIAL_RECENT.clear()
    try:
        bpy.msgbus.clear_by_owner(_WOT_MATERIAL_MSGBUS_OWNER)
    except Exception:
        pass
    _clear_wot_material_socket_msgbus()
    try:
        if bpy.app.timers.is_registered(_invoke_wot_material_popup):
            bpy.app.timers.unregister(_invoke_wot_material_popup)
        if bpy.app.timers.is_registered(_flush_wot_material_sync):
            bpy.app.timers.unregister(_flush_wot_material_sync)
    except Exception:
        pass
    _WOT_MATERIAL_SYNC_TIMER_RUNNING = False
    for _handler_list, _handler in (
        (bpy.app.handlers.depsgraph_update_post, _wot_material_depsgraph_update_post),
        (bpy.app.handlers.undo_post, _wot_material_undo_post),
        (bpy.app.handlers.redo_post, _wot_material_redo_post),
        (bpy.app.handlers.load_post, _wot_material_load_post),
    ):
        try:
            if _handler in _handler_list:
                _handler_list.remove(_handler)
        except Exception:
            pass
    if wot_havok is not None:
        wot_havok.unregister()
    if wot_vfs is not None:
        wot_vfs.unregister()
    if wot_segmented_chassis is not None:
        wot_segmented_chassis.unregister()
    if wot_animation_io is not None:
        wot_animation_io.unregister()
    if wot_seq_io is not None:
        wot_seq_io.unregister()
    if wot_prefab is not None:
        wot_prefab.unregister()
    if wot_vfx_io is not None:
        wot_vfx_io.unregister()
    if wot_sound_io is not None:
        wot_sound_io.unregister()
    bpy.types.TOPBAR_MT_file_import.remove(menu_func_import)
    bpy.types.TOPBAR_MT_file_import.remove(menu_func_import_ctree)
    bpy.types.TOPBAR_MT_file_export.remove(menu_func_export)
    bpy.types.NODE_MT_add.remove(menu_func_add_wot_node)
    bpy.types.TOPBAR_MT_window.remove(menu_func_window_sandbox)
    
    for km, kmi in addon_keymaps:
        km.keymap_items.remove(kmi)
    addon_keymaps.clear()
    
        
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
        
    global custom_icons
    if custom_icons is not None:
        bpy.utils.previews.remove(custom_icons)
        
    del bpy.types.Scene.wot_vfx_search_type
    del bpy.types.Scene.wot_is_path_valid
    del bpy.types.Scene.wot_selected_tier
    del bpy.types.Scene.wot_selected_nation
    del bpy.types.Scene.wot_selected_type
    del bpy.types.Scene.wot_model_state
    del bpy.types.Scene.wot_havok_import_mode
    del bpy.types.Scene.wot_selected_skin
    del bpy.types.Scene.wot_selected_lod
    del bpy.types.Scene.wot_segmented_chassis
    del bpy.types.Scene.wot_tank_list
    del bpy.types.Scene.wot_tank_list_index
    del bpy.types.Scene.wot_export_with_lods
    del bpy.types.Scene.wot_export_lod
    del bpy.types.Scene.wot_export_has_parent
    del bpy.types.Scene.wot_export_extent
    del bpy.types.Scene.wot_mem_target_file
    del bpy.types.Scene.wot_chassis_index
    del bpy.types.Scene.wot_turret_index
    del bpy.types.Scene.wot_gun_index
    for _mat_prop in ("BigWorld_Shader_Path", "wot_shader_ui_mode", "BigWorld_groupOrigin", "wot_visual_properties", "wot_material_initialized", "wot_material_identifier"):
        try:
            delattr(bpy.types.Material, _mat_prop)
        except Exception:
            pass
    if 'visual_property_descr_dict' in globals():
        for _name in visual_property_descr_dict:
            try:
                delattr(bpy.types.Material, f"BigWorld_{_name}")
            except Exception:
                pass

if __name__ == "__main__":
    register()