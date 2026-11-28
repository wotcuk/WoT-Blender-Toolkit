# SPDX-License-Identifier: MIT
"""Instant Normal Havok starter mesh for the Blender Shift+A menu.

No game archives are enumerated, imported or tested when creating the mesh.
A procedural starter is not a complete Havok TAGFILE: exporting requires
creation of a compatible Havok physics graph, not merely collision triangles.
"""
import json
import uuid

import bpy

from . import core, havok_normal


# One Blender mesh, eight shared vertices, twelve triangles.
CUBE_VERTICES = (
    (-0.5, -0.5, -0.5), (0.5, -0.5, -0.5),
    (0.5, 0.5, -0.5), (-0.5, 0.5, -0.5),
    (-0.5, -0.5, 0.5), (0.5, -0.5, 0.5),
    (0.5, 0.5, 0.5), (-0.5, 0.5, 0.5),
)
CUBE_FACES = (
    (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
    (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
    (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
)


def add_cube(context, model_name=None, material_id=None):
    """Make a Normal Havok editor starter without any disk or archive search.

    Its collision graph must be built before a WoT-compatible .havok can be
    exported. Store the procedural identity so exporters fail explicitly.

    Backward-compatible optional arguments allow both the old caller
    add_cube(context, model_name, material_id) and the new direct Shift+A
    caller add_cube(context). Neither call scans installed game packages.
    """
    presets = getattr(havok_normal._static_materials, 'TEMPLATES', ())
    if not presets:
        raise ValueError('The built-in Havok material templates are missing.')
    # Shift+A uses the first built-in preset by default. Older operator calls
    # may provide a template ID; honor it if it is still in the built-in list.
    template = next((row for row in presets if row.get('id') == material_id), presets[0])
    name = str(model_name).strip() if model_name is not None and str(model_name).strip() else 'WoT Havok'
    group_id = uuid.uuid4().hex
    source_id = 'PROCEDURAL:' + group_id
    collection = context.view_layer.active_layer_collection.collection

    # Construct Blender data directly, without bpy.ops or time-consuming
    # game-source preflights. A material belongs to polygons, not vertices.
    arm_data = bpy.data.armatures.new(name + ' Armature')
    root = bpy.data.objects.new(name, arm_data)
    collection.objects.link(root)
    root.show_in_front = True
    root['wot_havok_root'] = True
    from .havok_axis import mark
    mark(root)
    root['wot_havok_simple_import'] = False
    root['wot_havok_import_mode'] = 'PRO'
    root['wot_havok_created_primitive'] = 'CUBE'
    root['wot_havok_procedural_no_source'] = True
    root['wot_havok_source_sha256'] = source_id
    root['wot_havok_import_group'] = group_id
    root['wot_havok_resource_path'] = ''
    root['wot_part'] = name
    root['wot_havok_graph_root'] = True
    root['wot_havok_fields_json'] = '[]'
    root['wot_havok_mesh_count'] = 1
    root['wot_havok_section_count'] = 1

    mesh = bpy.data.meshes.new(name + ' Collision')
    mesh.from_pydata(CUBE_VERTICES, [], CUBE_FACES)
    mesh.update()
    ob = bpy.data.objects.new(name + ' Collision', mesh)
    collection.objects.link(ob)
    ob.parent = root
    ob['wot_havok_normal_mesh'] = True
    ob['wot_havok_import_mode'] = 'PRO'
    ob['wot_havok_created_primitive'] = 'CUBE'
    ob['wot_havok_procedural_no_source'] = True
    ob['wot_havok_source_sha256'] = source_id
    ob['wot_havok_import_group'] = group_id
    ob['wot_havok_source_file'] = ''

    core._point_int_attribute(mesh, 'wot_havok_origin_id', range(1, 9))
    core._face_int_attribute(mesh, 'hk_normal_section', [1] * 12)
    core._face_int_attribute(mesh, 'hk_normal_face_id', range(1, 13))

    material = bpy.data.materials.new(havok_normal._friendly_name(template))
    havok_normal._set_material_template(material, template, virtual=True)
    material['wot_havok_source_sha256'] = source_id
    material['wot_havok_import_group'] = group_id
    material.diffuse_color = (0.48, 0.62, 0.75, 1.0)
    mesh.materials.append(material)
    # A single slot is used initially; future user-created slots do not cause
    # faces to be reassigned or duplicate the eight shared vertices.
    for face in mesh.polygons:
        face.material_index = 0

    row = {
        'key': [0, 0, 0], 'local_slots': list(range(8)),
        'vertex_ids': list(range(1, 9)),
        'original_faces': [list(f) for f in CUBE_FACES],
        'source_face_ids': list(range(1, 13)),
        'material_key': None,
    }
    text_name = havok_normal.META_PREFIX + group_id
    txt = bpy.data.texts.new(text_name)
    txt.from_string(json.dumps({
        'schema': 1, 'rows': [row], 'source_points': CUBE_VERTICES,
    }, separators=(',', ':')))
    ob['wot_havok_normal_meta_text'] = text_name
    root['wot_havok_normal_meta_text'] = text_name

    for selected in list(context.selected_objects):
        selected.select_set(False)
    ob.select_set(True)
    context.view_layer.objects.active = ob
    return root, ob


def prepare_template_mesh(context,raw):
    """Preflight exactly one source-backed static mesh. No guessing body/shape layout."""
    from .havok_editor_graph import inspect, all_tags
    from .havok_blender_bridge import extract_scene
    rd,g=inspect(raw);scene=extract_scene(raw)
    active=context.object
    if not active or active.type!='MESH' or active.mode!='OBJECT':
        raise ValueError('Select a collision mesh in Object Mode before opening the template')
    bodies=[b for b in g['bodies'] if b['shape']]
    if scene['meshes_total']!=1 or len(scene['objects'])!=1 or scene['sections_total']!=1 or scene['errors'] or len(bodies)!=1 or g['pieces'] or bodies[0]['motion_type']!=0 or rd.item(bodies[0]['shape'])['type']!='hknpCompressedMeshShape':
        raise ValueError('Mesh replacement needs one static compressed shape, one section, no destruction or additional collision shapes')
    tags=next(iter(all_tags(rd).values()),None)
    if tags is None or len(set(tags))!=1:raise ValueError('Template must have one uniform, decoded surface tag')
    mesh=active.data
    # Collision vertices in selected object's local frame with scale applied;
    # user chooses the origin of the new Havok asset with the cursor.
    from mathutils import Matrix
    sc=active.matrix_world.to_scale();scale=Matrix.Diagonal((sc.x,sc.y,sc.z,1.0))
    verts=[tuple(scale@v.co) for v in mesh.vertices]
    faces=[]
    if all(len(p.vertices) in (3,4) for p in mesh.polygons):faces=[tuple(p.vertices) for p in mesh.polygons]
    else:
        mesh.calc_loop_triangles();faces=[tuple(t.vertices) for t in mesh.loop_triangles]
    if len(verts)<3 or not faces:raise ValueError('Selected collision mesh is empty')
    import math
    if not all(math.isfinite(c) for v in verts for c in v):raise ValueError('Non-finite vertices')
    return verts,faces,tags[0]


def replace_template_mesh(root,geometry):
    from . import havok_editor_ui as ui
    verts,faces,tag=geometry
    ob=next(o for o in root.children if o.get('wot_havok_normal_mesh'))
    old=ob.data;mat=old.materials[0] if old.materials else None
    mesh=bpy.data.meshes.new(root.name+' | Collision');mesh.from_pydata(verts,[],faces);mesh.update()
    if mat:mesh.materials.append(mat)
    core._point_int_attribute(mesh,'wot_havok_origin_id',[0]*len(verts))
    core._face_int_attribute(mesh,'hk_normal_section',[1]*len(faces))
    core._face_int_attribute(mesh,'hk_normal_face_id',[0]*len(faces))
    core._face_int_attribute(mesh,ui.TAG,[tag]*len(faces))
    core._face_int_attribute(mesh,ui.REGION_ID,[1]*len(faces))
    ob.data=mesh;ob['hk_color_mode']='TAG';ui.paint_colors(ob)
    if old.users==0:bpy.data.meshes.remove(old)
    ui.select_obj(bpy.context,ob)


def add_empty_asset(context):
    from . import havok_editor_ui as ui
    name='WoT Havok'; ident=uuid.uuid4().hex
    arm=bpy.data.armatures.new(name+' Armature'); root=bpy.data.objects.new(name,arm)
    context.view_layer.active_layer_collection.collection.objects.link(root)
    from .havok_axis import mark
    mark(root)
    root['wot_havok_root']=True;root['wot_havok_import_mode']='PRO';root['wot_havok_procedural_no_source']=True
    root['wot_havok_source_sha256']='PROCEDURAL:'+ident;root['wot_havok_import_group']=ident;root['wot_havok_graph_root']=True
    root['wot_havok_fields_json']='[]';root['wot_part']=name;root['wot_havok_resource_path']='';root['hk_editor_view']='SURFACE'
    root.location=context.scene.cursor.location;ui.select_obj(context,root)
    return root
