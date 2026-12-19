# -*- coding: utf-8 -*-
"""WoT Havok collisions integrated into the BigWorld tank importer.

Each Havok file owns one ARMATURE root. Sections are child Mesh objects.
Source bytes, ITEM identities, Material bindings and export stay inside the
private `core` module. Do not mingle physical and visual material IDs.
"""

# HAVOK_LAYOUT_BEGIN
# Keep legacy qualified module names; only extend this package search path.
# Group folders deliberately have no __init__.py and are not subpackages.
from pathlib import Path as _HavokLayoutPath
_havok_layout_root = _HavokLayoutPath(__file__).resolve().parent
for _havok_layout_group in ('editor', 'easy', 'fresh', 'geometry', 'physics', 'profiles', 'codec', 'integration'):
    _havok_layout_dir = str(_havok_layout_root / _havok_layout_group)
    if _havok_layout_dir not in __path__:
        __path__.append(_havok_layout_dir)
del _HavokLayoutPath, _havok_layout_root, _havok_layout_group, _havok_layout_dir
# HAVOK_LAYOUT_END

import base64
import json
import os
import re
import traceback
import time
import uuid
import zlib
from pathlib import Path
from xml.etree import ElementTree as ET
from io import BytesIO

import bpy
from bpy.props import BoolProperty, StringProperty, EnumProperty
from bpy_extras.io_utils import ImportHelper, ExportHelper
from mathutils import Vector

from . import havok_dependencies
havok_dependencies.configure()

from . import core
from . import havok_normal
from . import havok_primitives
from . import havok_editor_ui
from .havok_blender_bridge import extract_scene, sha, blender_xyz
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import export_model
from .vehicle_resources import descriptor_offsets, discovered_track_paths, selected_tank_parts, TANK_PARTS, chassis_candidates


def is_havok_armature(ob):
    return ob is not None and ob.type == 'ARMATURE' and bool(ob.get('wot_havok_root'))


def is_editable_havok_armature(ob):
    return is_havok_armature(ob) and ob.get('wot_havok_import_mode',
        'SIMPLE' if ob.get('wot_havok_simple_import') else 'PRO') != 'SIMPLE'


def export_owner(ob):
    if is_havok_armature(ob):return ob
    if ob is not None and ob.get('wot_havok_editor_node'):
        root=havok_editor_ui.root_of(ob)
        return root if is_havok_armature(root) else None
    if ob is not None and ob.type == 'MESH' and (ob.get('wot_havok_normal_mesh') or ob.get('wot_havok_data_item') is not None):
        parent=ob.parent
        return parent if is_havok_armature(parent) else None
    return None

def scene_havok_exports(context):
    return [o for o in context.scene.objects if is_editable_havok_armature(o)]


def _selected_armature(context):
    ob=getattr(context, 'active_object', None)
    arm=export_owner(ob) if ob is not None and ob.select_get() else None
    roots=scene_havok_exports(context)
    if arm in roots:return arm
    # A single resource is unambiguous even when a non-Havok object is selected.
    return roots[0] if len(roots)==1 else None


def can_export_scene(context):
    from .havok_visual_bundle import linked_armature
    return linked_armature(getattr(context,'active_object',None)) is not None or _selected_armature(context) is not None


def _game_preferences(context):
    addon = context.preferences.addons.get('io_bigworld_model')
    return str(getattr(getattr(addon, 'preferences', None), 'wot_game_path', '') or '')


def _output_for_resource(context, logical):
    from ..wot_vfs.index import normal_path, game_version
    logical = normal_path(logical)
    if not logical.lower().endswith('.havok'):
        raise ValueError('Not a Havok resource path: '+logical)
    game = _game_preferences(context)
    version = game_version(game)
    if not game or not version:
        raise ValueError('WoT game path or version.xml is not configured')
    root = os.path.abspath(os.path.join(game, 'res_mods', version))
    output = os.path.abspath(os.path.join(root, *logical.split('/')))
    if os.path.commonpath((root, output)) != root:
        raise ValueError('Refusing to export outside res_mods')
    return output


def import_bytes(context, raw, source_path, *, logical_path='', collection=None,
                 parent=None, part_name=None, simple=False, mode=None, location=None):
    """Import already-resolved .havok bytes without invoking file operators.

    VFS may supply a temporary physical path. Raw bytes are embedded inside
    Blender Text, while the *logical* game resource path is used by quick export.
    """
    mode = str(mode or ('SIMPLE' if simple else 'PRO')).upper()
    if mode == 'NORMAL':mode = 'PRO'  # Saved project / Python API compatibility.
    if mode not in ('SIMPLE', 'PRO'):
        raise ValueError('Unknown Havok import mode: '+mode)
    simple = mode == 'SIMPLE'
    if mode == 'PRO':
        havok_dependencies.require()
    import_started = time.perf_counter()
    data = extract_scene(raw)
    geometry_decode_elapsed = time.perf_counter() - import_started
    digest = data['source_sha256']
    filename = Path(source_path).stem
    target_collection = collection or context.view_layer.active_layer_collection.collection
    skeleton = bpy.data.armatures.new('Havok '+filename+' Armature')
    root = bpy.data.objects.new((part_name or filename)+' | Havok', skeleton)
    target_collection.objects.link(root)
    root.show_in_front = True
    root['wot_havok_root'] = True
    from .havok_axis import mark
    mark(root)
    root['wot_havok_simple_import'] = bool(simple)
    root['wot_havok_import_mode'] = mode
    root['hk_editor_version'] = '4.2'
    root['wot_havok_source_file'] = str(source_path)
    root['wot_havok_resource_path'] = str(logical_path or '').replace('\\','/')
    root['wot_havok_source_sha256'] = digest
    root['wot_part'] = part_name or filename
    root['wot_havok_graph_root'] = True
    root['wot_havok_fields_json'] = '[]'
    if parent is not None:
        root.parent = parent
    if location is not None:
        root.location = location
    group_id = uuid.uuid4().hex
    root['wot_havok_import_group'] = group_id
    root['bw_export_filename'] = filename  # visual exporter ignores Havok-tagged armatures

    text_name = 'WOT_HK_BASE_'+digest[:40]
    if mode != 'SIMPLE':
        txt = bpy.data.texts.get(text_name)
        if txt is None:
            txt = bpy.data.texts.new(text_name)
            txt.from_string('WOT_HAVOK_ZLIB_BASE64\n'+base64.b64encode(zlib.compress(raw,1)).decode('ascii'))
        root['wot_havok_stored_source_text'] = text_name
        inventory = {'count': 0}
    else:
        inventory = {'count': 0}

    made=[]
    try:
        if simple:
            vertices=[]; faces=[]
            for entry in data['objects']:
                start=len(vertices)
                vertices.extend(entry['vertices'])
                faces.extend(tuple(start+i for i in poly) for poly in entry['faces'])
            if vertices and faces:
                mesh=bpy.data.meshes.new(filename+' - simple collision')
                mesh.from_pydata(vertices, [], faces)
                mesh.update()
                ob=bpy.data.objects.new(filename+' - merged collision (not exportable)',mesh)
                target_collection.objects.link(ob)
                ob.parent=root
                made.append(ob)
        elif mode == 'PRO':
            from .havok_editor_graph import inspect
            from .havok_editor_transforms import placements
            rd,graph=inspect(raw)
            matrices,ambiguous,owners=placements(rd,graph)
            root['hk_editor_ambiguous_placements']=len(ambiguous)
            if data['objects']:
                ob=havok_normal.create_normal_mesh(context,data,source_path,root,target_collection,raw,group_id,matrices)
                made.append(ob)
                havok_editor_ui.install_surface(ob,raw,graph)
            havok_editor_ui.build_graph(root,target_collection,raw,made,graph_data=(rd,graph),compressed_owners=owners)
            havok_editor_ui.prepare_view(context,root)
            if not made:raise ValueError('No supported Havok graph records or geometry')
            # Normal mode uses the embedded material presets. An import must
            # never rebuild/scan the game material catalogue; only this file's
            # body bindings are decoded by create_normal_mesh.
    except Exception:
        # A partial import MUST NOT leave loose collision objects in the scene.
        for ob in made:
            mesh=ob.data if ob.type=='MESH' else None
            bpy.data.objects.remove(ob,do_unlink=True)
            if mesh and mesh.users==0:bpy.data.meshes.remove(mesh)
        bpy.data.objects.remove(root,do_unlink=True)
        if skeleton.users==0:bpy.data.armatures.remove(skeleton)
        raise
    # V28 reflection capture is opt-in and never changes the active export path.
    # Simple stays geometry-only; older source-backed workflows remain intact.
    direct_candidate = False
    if mode == 'PRO':
        # Cheap structural gate using the existing Normal Import reader.
        types = [str(it.get('type') or '') for it in rd.items[1:]]
        direct_candidate = (types.count('hknpPhysicsSystemData') == 1 and
                            types.count('HKBodyFlagsData') == 1 and
                            types.count('hkMemoryResourceHandle') == 2 and
                            not any(t.startswith('hknd') or
                                    (t.startswith('hknp') and t.endswith('Shape') and t != 'hknpConvexShape')
                                    for t in types))
    rigid_candidate = mode == 'PRO' and not ambiguous and not any(t.startswith('hknd') for t in types)
    destruction_candidate = mode == 'PRO' and 'hkndDestructionSystemData' in types
    if mode == 'PRO' and (direct_candidate or rigid_candidate or destruction_candidate or bool(context.scene.get('hk_v28_capture_native', False))):
        try:
            from .native_v28.blender_data import capture_native
            capture_native(root, raw)
            root['hk_v28_capture_status'] = 'OK'
            if direct_candidate:
                try:
                    from .native_v28.blender_topology import prepare_simple_import
                    prepare_simple_import(root,name=filename,density=1.,mass_policy='fixed',
                                          experimental_angles=True,experimental_drag=True,
                                          depsgraph=context.evaluated_depsgraph_get())
                    root['hk_v34_migration_status']='V34 direct Convex'
                except Exception as exc:
                    root['hk_v34_migration_status']='Not migrated: '+str(exc)
                    print('[Havok V34] Direct import migration skipped:',exc)
            if rigid_candidate and 'hk_v30_rigid_settings' not in root:
                try:
                    from .native_v28.blender_section_import import prepare
                    from .native_v28.blender_data import load_native
                    surface = next((o for o in made if o.get('wot_havok_surface_editor')), None)
                    from .native_v28.blender_section_import import blender_callbacks
                    create, remove, update = blender_callbacks(context,root,target_collection)
                    update()
                    prepare(root, load_native(root), raw, create=create, remove=remove, update=update, errors=data['errors'], depsgraph=context.evaluated_depsgraph_get(), normal_rows=havok_normal._read_meta(surface)['rows'] if surface is not None else None, set_face_attribute=core._face_int_attribute)
                    root['hk_v34_migration_status']='V39 rigid resources migrated'
                except Exception as exc:
                    root['hk_v34_migration_status']='Not migrated: '+str(exc)
                    print('[Havok V37] Rigid import migration skipped:',exc)
            if destruction_candidate:
                try:
                    from .native_v28.blender_destruction_import import prepare as prepare_destruction
                    info = prepare_destruction(root)
                    root['hk_v40_destruction_status'] = 'Prepared: ' + str(info)
                    if ambiguous:
                        raise ValueError('Ambiguous original Surface placements')
                    from .native_v28.blender_section_import import prepare, blender_callbacks
                    from .native_v28.blender_data import load_native
                    surface = next((o for o in made if o.get('wot_havok_surface_editor')), None)
                    create, remove, update = blender_callbacks(context,root,target_collection)
                    update()
                    prepare(root, load_native(root), raw, create=create, remove=remove, update=update, errors=data['errors'], depsgraph=context.evaluated_depsgraph_get(), normal_rows=havok_normal._read_meta(surface)['rows'] if surface is not None else None, set_face_attribute=core._face_int_attribute, destruction=True)
                    root['hk_v40_destruction_status'] = 'V43 full destruction migrated'
                    root['hk_v34_migration_status'] = 'V43 full destruction migrated'
                except Exception as exc:
                    root['hk_v40_destruction_status'] = 'Not migrated: ' + str(exc)
                    root['hk_v34_migration_status'] = 'Not migrated: ' + str(exc)
                    print('[Havok V40] Destruction plan skipped:', exc)
            # V29: inspect the live editor binding, not a second saved profile copy.
            # Failure here does not invalidate the reflected snapshot or legacy UI.
            try:
                from .native_v28.blender_import_model import collect
                view = collect(root)
                root['hk_v29_binding_status'] = 'OK: %d nodes, %d profiles, %d pending' % (len(view['nodes']), len(view['profiles']), len(view['pending']))
            except Exception as exc:
                root['hk_v29_binding_status'] = 'UNSUPPORTED: ' + str(exc)
                print('[Havok V29] Binding inspection skipped:', exc)
        except Exception as exc:
            root['hk_v28_capture_status'] = 'UNSUPPORTED: ' + str(exc)
            print('[Havok V28] Reflection capture skipped:', exc)
    if mode == 'PRO' and 'hk_v30_rigid_settings' in root:
        from . import havok_editor_v61_live
        havok_editor_v61_live.unlock(root)
    # Record resource membership independently of editable Body labels. The
    # existing importer already decoded the root; do not rescan game packages.
    if mode == 'PRO':
        try:
            from .native_v28.native_modules import inventory_reader
            root['hk_v35_resource_layout'] = json.dumps(inventory_reader(rd), separators=(',', ':'))
            from .havok_module_editor import ensure_modules
            context.view_layer.update();ensure_modules(root);context.view_layer.update()
            if root.get('hk_v37_rigid_resources'):
                from .havok_region_migration import migrate
                try:migrate(root,context)
                except Exception as exc:print('[Havok V93] Region source retained:',exc)
        except Exception as exc:
            root['hk_v35_resource_layout_error'] = str(exc)
    if mode == 'PRO' and 'hk_v30_rigid_settings' in root:
        try:
            from .native_v28.blender_editable_import import convert
            convert(root,context)
        except Exception as exc:
            # Unsupported resource types remain on their original importer.
            # Never enable Fresh controls over a partially converted graph.
            root['hk_v99_validation']='NOT CONVERTED: '+str(exc)
            print('[Havok V100] Native import conversion incomplete:',exc)
    root['wot_havok_mesh_count']=data['meshes_total']
    root['wot_havok_section_count']=len(data['objects'])
    for x in context.selected_objects:x.select_set(False)
    root.select_set(True);context.view_layer.objects.active=root
    if data['errors']:
        print('[WoT Havok] Opaque sections preserved:',data['errors'][:5])
    print('[WoT Havok Integrated]',filename,'sections',len(made),'items',inventory['count'],
          'mode',mode,'resource',logical_path,
          '| decode %.3fs | build %.3fs | total %.3fs' % (
              geometry_decode_elapsed,
              time.perf_counter()-import_started-geometry_decode_elapsed,
              time.perf_counter()-import_started))
    return root


def _file_from_finder(finder, logical):
    logical=str(logical or '').replace('\\','/').lstrip('/')
    if not logical or not logical.lower().endswith('.havok') or '..' in logical.split('/'):
        return None
    path=finder.find(target_file=os.path.basename(logical),base_dir='',internal_path=logical)
    return str(path) if path and os.path.isfile(path) else None


def _basename_from_model(models):
    d=(models or {}).get('default',{})
    path=d.get('undamaged','') or d.get('destroyed','') or ''
    return os.path.basename(path.replace('\\','/')).split('.')[0]


def _point(value):
    text=str(value or '').replace(',', ' ').strip()
    vals=re.findall(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?',text)
    if len(vals) < 3:return None
    return blender_xyz(tuple(float(x) for x in vals[:3]))


def _xml_point(root, path, fallback=None):
    node=root.find(path) if root is not None else None
    if node is None:return fallback
    direct=_point(' '.join(node.itertext()))
    return direct if direct is not None else fallback


def _descriptor_offsets(finder, resource, chassis_name, turret_name, gun_name, turret_slot=0):
    """Read actual gunPosition from the selected turret's descriptor.

    XML's coordinates are part-local; scene armatures get the cumulative
    transform. No offset is ever baked into the underlying collision mesh.
    """
    zero=(0.0,0.0,0.0)
    filepath=finder.find(target_file=os.path.basename(resource),base_dir='',internal_path=resource,
                         context_pkg='scripts.pkg') if resource else None
    if not filepath:
        print('[WoT Havok] Warning: vehicle descriptor missing; cannot align collision armatures:',resource)
        return zero,zero,zero
    try:
        raw=Path(filepath).read_bytes()
        if b'<root' in raw[:128]:
            xml=ET.fromstring(raw)
        else:
            from ..common.XmlUnpacker import XmlUnpacker
            xml=XmlUnpacker().read(BytesIO(raw))
        if xml is None:
            raise ValueError('XML decoder returned no root')
        points=descriptor_offsets(xml,chassis_name,turret_name,gun_name,turret_slot)
        return tuple(blender_xyz(point) for point in points)
    except Exception as exc:
        print('[WoT Havok] Warning: cannot decode descriptor offsets:',resource,exc)
        return zero,zero,zero


def _extra_track_files(finder, prefix, existing_logical):
    """Discover extra tracked/wheel collisions using the existing VFS overlay.

    Work from virtual paths so loose res_mods / .wotmod override game packages.
    Do not import every Turret_XX / Gun_XX variant as a second tank part.
    """
    known={x.casefold() for x in existing_logical}
    paths=[]
    pkg_directory_indexed=False
    try:
        from .. import wot_vfs
        index=wot_vfs._index(bpy.context)
        # A mod may have appeared since the last VFS browser refresh.
        index.scan_res_mods()
        roots=[prefix.rstrip('/')]
        roots.extend(prefix.rstrip('/')+'/'+d for d in ('tracks','track'))
        for folder in roots:
            rows=index.list_dir(folder,extensions=('.havok',))
            if folder==roots[0]:
                print('[WoT Havok] Virtual collision files:',
                      [r['name'] for r in rows if not r.get('is_dir')])
            paths.extend(discovered_track_paths(rows,prefix,known))
        pkg_directory_indexed=bool(index.db.execute(
            'SELECT 1 FROM files WHERE parent_key=? AND source=? LIMIT 1',
            (prefix.rstrip('/').casefold(),'PKG')).fetchone())
    except Exception as exc:
        print('[WoT Havok] Track discovery from VFS index unavailable:',exc)
    if not pkg_directory_indexed:
        # A half-built VFS index may miss package contents. Probe the most
        # common filenames as a compatibility fallback, but only then: each
        # lookup can be expensive in old unindexed game installations.
        probes=('Tracks','Track','Track_L','Track_R','Track_Left','Track_Right',
                'LeftTrack','RightTrack','Chassis_Track_L','Chassis_Track_R',
                'Wheel_L','Wheel_R','Track_01','Track_02',
                'tracks/Track_L','tracks/Track_R','tracks/Track_01','tracks/Track_02')
        paths.extend(prefix+p+'.havok' for p in probes)
    found=[];seen=set(known)
    for logical in paths:
        key=logical.casefold()
        if key in seen:continue
        seen.add(key)
        physical=_file_from_finder(finder,logical)
        if physical:
            found.append((logical,physical))
    return found


def _chassis_paths(context,finder,prefix,model,variant):
    rows=[];indexed=False
    try:
        from .. import wot_vfs
        index=wot_vfs._index(context);index.scan_res_mods()
        rows=index.list_dir(prefix,extensions=('.havok',))
        indexed=bool(index.db.execute('SELECT 1 FROM files WHERE parent_key=? AND source=? LIMIT 1',
            (prefix.rstrip('/').casefold(),'PKG')).fetchone())
    except Exception as exc:
        print('[WoT Havok] Chassis VFS discovery unavailable:',exc)
    variant=int(variant) if str(variant).isdigit() else 0
    # Fallback only for an incomplete index. Indexed split groups have no
    # fixed count limit; the fallback probes known conventional names.
    if not indexed:
        existing={str(r.get('path','')).casefold() for r in rows}
        for stem in dict.fromkeys(x for x in (model,'Chassis') if x):
            for name in (stem,stem+'_0',stem+'_1',stem+'_%02d'%(variant+1)):
                logical=prefix+name+'.havok'
                if logical.casefold() not in existing and _file_from_finder(finder,logical):
                    rows.append({'path':logical});existing.add(logical.casefold())
    found=[]
    for logical in chassis_candidates(rows,prefix,model,variant):
        physical=_file_from_finder(finder,logical)
        if not physical:raise ValueError('Cannot resolve discovered chassis resource '+logical)
        found.append((logical,physical))
    return found


def import_tank(context, scn, cache, tank_id, nation, finder):
    """Import tank collision parts with the same variants and same tank EMPTY."""
    enabled=selected_tank_parts(scn)
    if not enabled:raise ValueError('Select at least one Havok part')
    col=context.view_layer.active_layer_collection.collection
    mode=str(getattr(scn,'wot_havok_import_mode','PRO'))
    if mode=='NORMAL':mode='PRO'
    if mode=='PRO':
        havok_dependencies.require()
    prefix='vehicles/%s/%s/collision_client/'%(nation,tank_id)
    choices=[]
    def picked(options, value):
        index=int(value) if str(value).isdigit() else 0
        return options[index] if 0<=index<len(options) else None
    chassis=picked(cache.get('chassis',[]),scn.wot_chassis_index)
    turret=picked(cache.get('turrets',[]),scn.wot_turret_index)
    gun=picked((turret or {}).get('guns',[]),scn.wot_gun_index)
    hull=cache.get('hull',{})
    chname=(chassis or {}).get('name','')
    turname=(turret or {}).get('name','')
    gunname=(gun or {}).get('name','')
    placements=_descriptor_offsets(finder,cache.get('xml_resource',''),chname,turname,gunname,scn.wot_turret_index)
    for part,record,offset in (
        ('Chassis',chassis,(0,0,0)),('Hull',hull,placements[0]),
        ('Turret',turret,placements[1]),('Gun',gun,placements[2])):
        if part not in enabled or not record:continue
        model=_basename_from_model(record.get('models',record))
        if part=='Chassis':
            paths=_chassis_paths(context,finder,prefix,model,scn.wot_chassis_index)
            if paths:
                for logical,physical in paths:
                    choices.append((Path(logical).stem,logical,physical,offset))
                continue
        candidates=[model, part+'_'+('0'+str(int(scn.wot_turret_index)+1))[-2:] if part=='Turret' else '',
                    part+'_'+('0'+str(int(scn.wot_gun_index)+1))[-2:] if part=='Gun' else '',part]
        found=None
        for name in dict.fromkeys(x for x in candidates if x):
            logical=prefix+name+'.havok'
            physical=_file_from_finder(finder,logical)
            if physical:
                found=(logical,physical)
                break
        if found:choices.append((part,found[0],found[1],offset))
        else:print('[WoT Havok] Missing collision file:',part,candidates)
    # A chassis may ship with additional independent track/wheel collision
    # resources. The previous importer hardcoded exactly FOUR parts and
    # silently skipped all of these files (including reserve tracks).
    extras=_extra_track_files(finder,prefix,[entry[1] for entry in choices]) if 'Chassis' in enabled else []
    for logical,physical in extras:
        stem=Path(logical).stem
        choices.append(('Tracks - '+stem,logical,physical,(0.0,0.0,0.0)))
    print('[WoT Havok] Collision discovery:',len(choices),'resources;',
          len(extras),'extra track/wheel resources')
    if not choices:
        raise ValueError('No selected collision_client Havok files found in res_mods/wotmod/pkg')
    master=bpy.data.objects.new(tank_id+' | Havok',None)
    col.objects.link(master)
    master['bw_export_base_path']='vehicles/%s/%s/collision_client/'%(nation,tank_id)
    master['wot_havok_tank_root']=True
    master['wot_havok_simple_import']=(mode=='SIMPLE')
    master['wot_havok_import_mode']=mode
    master['wot_vehicle_id']=tank_id
    master['wot_vehicle_nation']=nation
    master['wot_vehicle_xml_resource']=str(cache.get('xml_resource',''))
    imported=[]
    try:
        for part,logical,physical,offset in choices:
            imported.append(import_bytes(context,Path(physical).read_bytes(),physical,
                logical_path=logical,collection=col,parent=master,part_name=part,
                mode=mode,location=offset))
    except Exception:
        for arm in imported:
            for child in reversed(list(arm.children_recursive)):
                mesh=child.data if child.type=='MESH' else None
                bpy.data.objects.remove(child,do_unlink=True)
                if mesh and mesh.users==0:bpy.data.meshes.remove(mesh)
            data=arm.data
            bpy.data.objects.remove(arm,do_unlink=True)
            if data and data.users==0:bpy.data.armatures.remove(data)
        bpy.data.objects.remove(master,do_unlink=True)
        raise
    for ob in context.selected_objects:ob.select_set(False)
    master.select_set(True)
    context.view_layer.objects.active=master
    return master,imported


def export_armature(context, arm, *, file_path=None):
    from .havok_motion_handles import flush
    flush()
    if not is_editable_havok_armature(arm):
        raise ValueError('Select an editable Havok armature. Simple imports cannot export.')
    if arm.get('wot_havok_import_mode') in ('NORMAL','PRO') or arm.get('wot_havok_procedural_no_source'):
        havok_dependencies.require()
    target=file_path or _output_for_resource(context,arm.get('wot_havok_resource_path',''))
    from .havok_unified_export import export
    return export(arm,context,target)


def quick_export_tank(context, master):
    if not master or not master.get('wot_havok_tank_root'):
        raise ValueError('Select a Havok tank root')
    arms=[c for c in master.children if is_havok_armature(c)]
    if not arms:raise ValueError('No Havok armatures under selected tank')
    if any(a.get('wot_havok_simple_import') for a in arms):
        raise ValueError('Simple Import is not exportable; reimport with Simple Import disabled')
    paths=[_output_for_resource(context,a.get('wot_havok_resource_path','')) for a in arms]
    if len(set(os.path.normcase(x) for x in paths))!=len(paths):
        raise ValueError('Duplicate Havok destination; refusing ambiguous quick export')
    result=[]
    for arm,path in zip(arms,paths):
        result.append((path,export_armature(context,arm,file_path=path)))
    return result


class IMPORT_OT_bigworld_havok(bpy.types.Operator,ImportHelper):
    bl_idname='import_scene.bigworld_havok'
    bl_label='WoT Havok (.havok)'
    filename_ext='.havok'
    filter_glob: StringProperty(default='*.havok',options={'HIDDEN'})
    import_mode: EnumProperty(name='Havok Import Mode',items=(
        ('SIMPLE','Simple Import','Original merged preview (not exportable)'),
        ('PRO','Pro Import','Native Body, Part, Surface and physics editor')),default='PRO')
    def draw(self, context):
        col=self.layout.column(align=True)
        col.label(text='Havok Import Mode:')
        col.prop(self,'import_mode',expand=True)
    def execute(self,context):
        try:
            raw=Path(self.filepath).read_bytes()
            import_bytes(context,raw,self.filepath,mode=self.import_mode)
            self.report({'INFO'},'Havok imported in '+self.import_mode+' mode')
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'},str(exc)[:230]);return {'CANCELLED'}


class EXPORT_OT_bigworld_havok(bpy.types.Operator,ExportHelper):
    bl_idname='export_scene.bigworld_havok'
    bl_label='Export Havok (.havok)'
    filename_ext='.havok'
    filter_glob:StringProperty(default='*.havok',options={'HIDDEN'})
    @classmethod
    def poll(cls,context):return can_export_scene(context)
    def draw(self,context):
        pass  # File path and standard Export button only.
    def execute(self,context):
        from .havok_visual_bundle import linked_armature, export_physics
        arm=linked_armature(getattr(context,'active_object',None))
        root=_selected_armature(context) if arm is None else None
        if arm is None and root is None:return {'CANCELLED'}
        try:
            report=export_physics(context,arm,self.filepath) if arm is not None else export_armature(context,root,file_path=self.filepath)
            if report.get('compatibility_warning'):
                self.report({'WARNING'},report['compatibility_warning'])
            else:self.report({'INFO'},'Havok exported: '+report.get('export_engine','Native'))
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'},str(exc)[:230]);return {'CANCELLED'}


class IMPORT_OT_havok_template(bpy.types.Operator,ImportHelper):
    bl_idname='import_scene.hk_template'
    bl_label='New Havok from Source Template'
    bl_options={'UNDO','REGISTER'}
    filename_ext='.havok'
    filter_glob: StringProperty(default='*.havok',options={'HIDDEN'})
    asset_name: StringProperty(name='Asset Name',default='New Havok')
    use_selected_mesh: BoolProperty(name='Use Active Mesh as Collision',default=False,
        description='Replace geometry only for a verified single-section static compressed-mesh template')
    def draw(self,context):
        self.layout.prop(self,'asset_name');self.layout.prop(self,'use_selected_mesh')
        self.layout.label(text='Choose a local .havok template. No game scan.',icon='INFO')
    def execute(self,context):
        root=None
        try:
            raw=Path(self.filepath).read_bytes();geometry=None
            if self.use_selected_mesh:
                geometry=havok_primitives.prepare_template_mesh(context,raw)
            root=import_bytes(context,raw,self.filepath,mode='PRO',part_name=self.asset_name or 'New Havok',location=context.scene.cursor.location.copy())
            root['wot_havok_template_asset']=True
            root['wot_havok_resource_path']=''
            if geometry is not None:havok_primitives.replace_template_mesh(root,geometry)
            self.report({'INFO'},'New source-backed Havok asset. Export to a new filename.')
            return {'FINISHED'}
        except Exception as exc:
            if root is not None:
                for child in reversed(list(root.children_recursive)):
                    mesh=child.data if child.type=='MESH' else None
                    bpy.data.objects.remove(child,do_unlink=True)
                    if mesh and mesh.users==0:bpy.data.meshes.remove(mesh)
                arm=root.data;bpy.data.objects.remove(root,do_unlink=True)
                if arm.users==0:bpy.data.armatures.remove(arm)
            traceback.print_exc();self.report({'ERROR'},str(exc)[:230]);return {'CANCELLED'}


class MESH_OT_add_wot_havok_cube(bpy.types.Operator):
    bl_idname = 'mesh.add_wot_havok_cube'  # Keep existing identifier for compatibility.
    bl_label = 'WoT Havok'
    bl_description = 'Create an empty Havok asset; add objects through the N panel'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    # No invoke dialog: Shift+A executes immediately.
    def execute(self, context):
        try:
            havok_primitives.add_empty_asset(context)
            self.report({'INFO'}, 'Havok asset created. Use + in Bodies, Parts or Surfaces.')
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, str(exc)[:230])
            return {'CANCELLED'}


def _wot_havok_add_menu(self,context):
    if context.mode != 'OBJECT':return
    self.layout.operator('mesh.add_wot_havok_cube',text='WoT Havok',icon='MESH_CUBE')

_CLASSES=(IMPORT_OT_bigworld_havok,EXPORT_OT_bigworld_havok,IMPORT_OT_havok_template,MESH_OT_add_wot_havok_cube)
def register():
    print("[WoT Havok V67] Register start:", __file__)
    for part in TANK_PARTS:
        setattr(bpy.types.Scene,'wot_havok_import_'+part.lower(),BoolProperty(name=part,default=True,description='Import '+part+' collision resources'))
    from . import havok_easy_ui
    core.register()
    havok_normal.register()
    # Register file operators BEFORE the optional viewport editor: an RNA
    # property or GPU draw-handler error must not remove the File menu.
    havok_dependencies.register()
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.VIEW3D_MT_add.append(_wot_havok_add_menu)
    print("[WoT Havok V4.4] IMPORT/EXPORT REGISTERED")
    try:
        havok_easy_ui.register()
    except Exception:
        traceback.print_exc()
        havok_easy_ui.unregister()
        print("[WoT Havok Easy] UI registration failed; Pro import/export retained")
    try:
        havok_editor_ui.register()
    except Exception:
        print("[WoT Havok V4.4] UI REGISTER FAILED (import/export retained)")
        traceback.print_exc()
        try:
            havok_editor_ui.unregister()
        except Exception:
            traceback.print_exc()
    else:
        print("[WoT Havok V4.4] N PANEL REGISTERED")
        # ARES UI V1: optional export workspace
        try:
            from . import havok_ares_ui
            havok_ares_ui.register()
        except Exception:
            print("[ARES UI V1] Workspace failed to register; native exports retained")
            traceback.print_exc()

def unregister():
    havok_dependencies.unregister()
    for part in TANK_PARTS:
        key='wot_havok_import_'+part.lower()
        if hasattr(bpy.types.Scene,key):delattr(bpy.types.Scene,key)
    bpy.types.VIEW3D_MT_add.remove(_wot_havok_add_menu)
    for cls in reversed(_CLASSES):
        if getattr(cls, 'is_registered', False):
            bpy.utils.unregister_class(cls)
    # ARES UI V1: optional export workspace cleanup
    try:
        from . import havok_ares_ui
        havok_ares_ui.unregister()
    except Exception:
        traceback.print_exc()
    from . import havok_easy_ui
    havok_easy_ui.unregister()
    havok_editor_ui.unregister()
    havok_normal.unregister()
    core.unregister()
