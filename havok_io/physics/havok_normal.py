# SPDX-License-Identifier: MIT
"""Normal Havok editor: one welded Blender mesh, lossless per-section identity.

This is deliberately separate from the legacy non-exportable Simple and the
full graph/individual-section Pro importers.  The source TAGFILE is retained.
Only an unambiguous whole-body hknpMaterial binding can be reassigned; the
Havok primitive shape-tag material codec is not fabricated.
"""
import base64
import hashlib
import json
import math
import os
import tempfile
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

import bpy
from bpy.props import EnumProperty, StringProperty

from . import core
from .havok_native_materials import material_records, map_collision_materials
from .havok_native_bodies import map_collision_bodies
from .havok_full_graph import patch_scalars
from .havok_material_writer import append_native_materials
from .havok_stage13_batch import batch_export
from .havok_shared_link import reconcile
from .havok_blender_bridge import sha

META_PREFIX='WOT_HK_NORMAL_'
CATALOG_TEXT='WOT_HK_VERIFIED_MATERIAL_TEMPLATES'


# Shared canonical IDs are also used by the standalone (no-bpy) WoT scanner.
from .havok_catalog_core import (
    template_id, classify, catalog_from_raw, merge_catalog as _merge_catalog, compact_catalog,
)
from . import havok_material_templates as _static_materials
from .havok_material_names import FRIENDLY_NAMES as _friendly_material_names


def _get_catalog():
    # Embedded Python presets are persistent across .blend files. Text stores
    # additional imported templates for previously unknown game versions.
    preset = list(getattr(_static_materials, 'TEMPLATES', ()))
    txt = bpy.data.texts.get(CATALOG_TEXT)
    if txt:
        try:
            local = json.loads(txt.as_string()).get('templates', [])
            by_id = {x['id']: x for x in preset}
            # Give the local observed original priority on an ID collision;
            # do not double-count an embedded preset in the UI.
            by_id.update({x['id']: x for x in local})
            return _merge_catalog(by_id.values())
        except (ValueError, TypeError, KeyError):
            pass
    return _merge_catalog(preset)


def _save_catalog(records, game_path=''):
    txt=bpy.data.texts.get(CATALOG_TEXT) or bpy.data.texts.new(CATALOG_TEXT)
    txt.clear()
    txt.write(json.dumps({'format':1,'game_path':game_path,
                          'templates':_merge_catalog(records)},separators=(',',':')))


def add_source_templates(raw,name=''):
    # Static catalogue lives in the addon. Only persist previously unknown
    # profiles in this .blend, not the entire embedded game catalogue again.
    known={row['id'] for row in getattr(_static_materials,'TEMPLATES',())}
    txt=bpy.data.texts.get(CATALOG_TEXT)
    local=[]
    if txt:
        try:local=json.loads(txt.as_string()).get('templates',[])
        except (ValueError,TypeError):pass
    imported=[row for row in catalog_from_raw(raw,name) if row['id'] not in known]
    if imported:
        _save_catalog(local+imported)


def _match_visible_preset(values):
    """An imported exact profile may be represented by a compact UI preset.

    Recognize only explicitly merged profiles. Do not round or alter the
    imported physical fields merely to make its Blender name look friendly.
    """
    exact = template_id(values)
    for preset in getattr(_static_materials, 'TEMPLATES', ()):
        if exact == preset['id'] or exact in preset.get('merged_exact_profiles', ()):
            return preset
    return None


def _source_label(values):
    """Honest fallback label for unusual source-only physical materials."""
    kind = classify(values).replace('_', ' ').title()
    return 'Source / %s - Friction %.3g - Bounce %.3g' % (
        kind, float(values.get('dynamicFriction', 0) or 0),
        float(values.get('restitution', 0) or 0))


def _friendly_name(template):
    """Editor-only label; the exact material ID/values are export identity."""
    found = _friendly_material_names.get(template.get('id', ''), {})
    if found:
        return found['group'].title() + ' / ' + found['name']
    v = template.get('values', {})
    return '%s / Friction %s / Bounce %s' % (
        template.get('type', 'Contact').title(),
        str(v.get('dynamicFriction', '?'))[:9],
        str(v.get('restitution', '?'))[:9])


# Keep dynamic enum string references stable for Blender 4.x. The game scan
# UI is intentionally removed; these presets are distributed with the add-on.
_enum_refs_scene=[]
_enum_refs_material=[]


def _template_items(self, context):
    is_material=isinstance(self,bpy.types.Material)
    cache=_enum_refs_material if is_material else _enum_refs_scene
    if cache:
        return cache
    rows=list(getattr(_static_materials,'TEMPLATES',()))
    if not rows:
        rows=compact_catalog(_get_catalog())
    if is_material:
        cache.append(('SOURCE','Original Source (unchanged)',
                      'Keep the exact imported Havok material without applying a preset'))
    for rec in rows[:2048]:
        v=rec['values']
        named=_friendly_material_names.get(rec['id'],{})
        classification=('sampled prop (not verified physical substance)'
                        if named.get('basis')=='source_example' else 'physical coefficients')
        desc=('%s | Friction: %s, Restitution: %s | %s | %s records | ID: %s' % (
            classification, v.get('dynamicFriction','?'),v.get('restitution','?'),
            rec.get('type',''),rec.get('count',1),rec['id']))
        cache.append((rec['id'],_friendly_name(rec),desc))
    if not rows:
        cache.append(('EMPTY','No embedded templates',
                      'The game-derived presets are missing from the add-on'))
    return cache


def selected_template(context, mat=None):
    # The selected preset belongs to EACH material, not globally to the scene.
    # Merely selecting another material must not overwrite face slot indices.
    choice = (getattr(mat, 'bw_havok_normal_template_choice', '') if mat is not None
              else getattr(context.scene, 'bw_havok_normal_template', 'EMPTY'))
    item=next((x for x in _get_catalog() if x['id']==choice),None)
    if item is None:raise ValueError('Choose one of the embedded WoT Havok material templates')
    return item


def _set_material_template(mat, template, *, virtual=True):
    """Apply physical properties to this Material only; NEVER repaint mesh faces.

    Even on a source material, explicitly applying a preset must clone the
    source hknpMaterial for the relevant body on export. Editing the existing
    shared record in place would unexpectedly change other physical bodies.
    """
    mat['wot_havok_normal_material']=True
    mat['wot_havok_normal_template_id']=template['id']
    mat['wot_havok_normal_class']=template['type']
    mat['wot_havok_normal_friendly_name']=_friendly_name(template)
    mat['wot_havok_normal_new']=True
    mat['wot_havok_normal_template_values_json']=json.dumps(template['values'],separators=(',',':'))
    # The Pro native editor must not silently export edits to the old shared
    # hknpMaterial when Normal mode is explicitly cloning a new record.
    mat['wot_havok_virtual_material']=True
    # Also update the visible Blender Custom Properties. The original source
    # record is still kept separately and cannot be edited in-place by export.
    for field, value in template['values'].items():
        mat[core._native_field_key(field)] = value
    mat.name = _friendly_name(template)
    if hasattr(mat, 'bw_havok_normal_template_choice'):
        mat.bw_havok_normal_template_choice=template['id']


def _assign_material_preset_label(mat, values):
    """Import-time naming, without overwriting the source's exact properties."""
    preset = _match_visible_preset(values)
    mat['wot_havok_normal_material']=True
    mat['wot_havok_normal_template_id']=template_id(values)
    mat['wot_havok_normal_class']=classify(values)
    mat['wot_havok_normal_friendly_name']=(_friendly_name(preset) if preset else _source_label(values))
    mat.name=mat['wot_havok_normal_friendly_name']
    if hasattr(mat, 'bw_havok_normal_template_choice'):
        mat.bw_havok_normal_template_choice=(preset['id'] if preset else 'SOURCE')


def _source_material(mat, original):
    return bool(mat is not None and mat.get('wot_havok_source_sha256')==original.get('wot_havok_source_sha256')
       and mat.get('wot_havok_import_group')==original.get('wot_havok_import_group')
       and 'wot_havok_item' in mat and not mat.get('wot_havok_normal_new'))


def create_normal_mesh(context, data, source_path, root, collection, raw, group_id, placements=None):
    """Create one welded MESH per .havok; face/vertex IDs preserve source layout."""
    filename=Path(source_path).stem
    linked,mapping=core._load_native_materials(raw,data['source_sha256'],group_id)
    vertices=[];faces=[];row_ids=[];face_ids=[];mat_ids=[]
    rows=[];point_ids={};material_slots=[];slot_map={}
    from mathutils import Vector
    placements=placements or {}
    for mat in linked.values():
        vals=json.loads(mat.get('wot_havok_original_fields_json','{}'))
        _assign_material_preset_label(mat, vals)
    for entry in data['objects']:
        key=[int(entry[k]) for k in ('data_item','element','section')]
        indices=[]
        matrix=placements.get(key[0])
        for pos in entry['vertices']:
            # Blender float32 positions already supplied by the reader. Welding
            # identical coordinates is safe for ordinary collision triangle data.
            p=tuple(float(v) for v in (matrix @ Vector(pos) if matrix is not None else pos))
            # Do not weld points from separate placement frames.
            weldkey=(p,tuple(tuple(r) for r in matrix) if matrix is not None else None)
            idx=point_ids.get(weldkey)
            if idx is None:
                idx=len(vertices);point_ids[weldkey]=idx;vertices.append(p)
            indices.append(idx)
        rownum=len(rows)+1
        matkey=mapping['bindings'].get(key[0])
        mat=linked.get(matkey)
        if mat is not None:
            if mat.name not in slot_map:
                slot_map[mat.name]=len(material_slots); material_slots.append(mat)
            slot=slot_map[mat.name]
        else:
            slot=-1
        for poly in entry['faces']:
            mapped=tuple(indices[k] for k in poly)
            if len(set(mapped))!=len(mapped):
                # A section can contain coincident but semantically separate
                # vertices. Keep the original vertex distinct in that case.
                remap=list(mapped)
                for i in range(len(remap)):
                    if remap[i] in remap[:i]:
                        remap[i]=len(vertices);vertices.append(tuple(matrix @ Vector(entry['vertices'][poly[i]])) if matrix is not None else tuple(entry['vertices'][poly[i]]))
                        indices[poly[i]]=remap[i]
                mapped=tuple(remap)
            faces.append(mapped)
            row_ids.append(rownum);face_ids.append(len(face_ids)+1);mat_ids.append(slot)
        rows.append({'key':key,'local_slots':list(entry['local_slots']),
                     'vertex_ids':[i+1 for i in indices],
                     'original_faces':[list(poly) for poly in entry['faces']],
                     'primitive_positions':list(entry['primitive_positions']),
                     'source_face_ids':face_ids[-len(entry['faces']):] if entry['faces'] else [],
                     'material_key':list(matkey) if matkey else None,
                     'placement':[list(r) for r in matrix] if matrix is not None else None,
                     'local_points':entry['vertices']})
    if not faces:raise ValueError('Havok has no supported collision polygons for Pro Import')
    if not material_slots:
        # A material binding may be unresolved, but geometry is still editable
        # as long as users leave its physics material unchanged.
        fallback=bpy.data.materials.new('Havok | Unresolved binding (preserve original)')
        fallback['wot_havok_normal_material']=True
        fallback['wot_havok_normal_unresolved']=True
        material_slots.append(fallback)
    mesh=bpy.data.meshes.new(filename+' | Normal Havok Collision')
    mesh.from_pydata(vertices,[],faces);mesh.update()
    core._point_int_attribute(mesh,'wot_havok_origin_id',range(1,len(vertices)+1))
    core._face_int_attribute(mesh,'hk_normal_section',row_ids)
    core._face_int_attribute(mesh,'hk_normal_face_id',face_ids)
    if any(i == -1 for i in mat_ids):
        unresolved=next((m for m in material_slots if m.get('wot_havok_normal_unresolved')),None)
        if unresolved is None:
            unresolved=bpy.data.materials.new('Havok | Unresolved binding (preserve original)')
            unresolved['wot_havok_normal_material']=True
            unresolved['wot_havok_normal_unresolved']=True
            material_slots.append(unresolved)
        mat_ids=[len(material_slots)-1 if i == -1 else i for i in mat_ids]
    for mat in material_slots:mesh.materials.append(mat)
    for face,slot in zip(mesh.polygons,mat_ids):
        face.material_index=max(0,slot)
    ob=bpy.data.objects.new(filename+' | Normal Havok (editable)',mesh)
    collection.objects.link(ob);ob.parent=root
    ob['wot_havok_normal_mesh']=True
    ob['wot_havok_import_mode']='PRO'
    ob['wot_havok_source_file']=str(source_path)
    ob['wot_havok_source_sha256']=data['source_sha256']
    ob['wot_havok_import_group']=group_id
    ob['wot_havok_stored_source_text']=root['wot_havok_stored_source_text']
    # Metadata kept in Blender Text, not a huge Outliner hierarchy/IDProperty.
    name=META_PREFIX+group_id
    txt=bpy.data.texts.new(name)
    txt.from_string(json.dumps({'schema':1,'rows':rows,'source_points':vertices},separators=(',',':')))
    ob['wot_havok_normal_meta_text']=name
    root['wot_havok_normal_meta_text']=name
    return ob


def _geometry(ob):
    if ob.data.attributes.get('wot_havok_origin_id') is None:
        raise ValueError('Normal Havok vertex identity attribute missing; reimport to avoid invalid export')
    verts,polys,ids=core._read_editable_geometry(ob,False,root_relative=True)
    if ob.mode=='EDIT':
        import bmesh
        bm=bmesh.from_edit_mesh(ob.data)
        bm.faces.ensure_lookup_table();bm.faces.index_update()
        layer_sec=bm.faces.layers.int.get('hk_normal_section')
        layer_id=bm.faces.layers.int.get('hk_normal_face_id')
        section=[int(f[layer_sec]) if layer_sec else 0 for f in bm.faces]
        source_face=[int(f[layer_id]) if layer_id else 0 for f in bm.faces]
        materials=[int(f.material_index) for f in bm.faces]
    else:
        a=ob.data.attributes.get('hk_normal_section');b=ob.data.attributes.get('hk_normal_face_id')
        section=[int(a.data[i].value) if a else 0 for i in range(len(polys))]
        source_face=[int(b.data[i].value) if b else 0 for i in range(len(polys))]
        materials=[int(f.material_index) for f in ob.data.polygons]
    if len(section)!=len(polys) or len(materials)!=len(polys):
        raise ValueError('Normal Havok polygon attributes do not match mesh topology')
    return verts,polys,ids,section,source_face,materials


def _read_meta(ob):
    txt=bpy.data.texts.get(ob.get('wot_havok_normal_meta_text',''))
    if txt is None:raise ValueError('Normal Havok section map missing. Reimport source file.')
    data=json.loads(txt.as_string())
    if data.get('schema')!=1:raise ValueError('Unknown Normal Havok section-map version')
    return data


def _assign_faces(rows,verts,polys,ids,section,face_ids,material_indices,slots, preserve_source_sections=True):
    """Resolve newly made faces from their neighbors/material, never random IDs."""
    faces_by_row=defaultdict(list)
    old_face_row={f:(i+1) for i,row in enumerate(rows) for f in row['source_face_ids']}
    original_buckets=defaultdict(list)
    for i,row in enumerate(rows,1):
        original_buckets[tuple(row['material_key']) if row['material_key'] else None].append(i)
    v_to_rows=defaultdict(Counter)
    # Painting an ENTIRE source section means rebind its body material, not
    # delete its collision section and transfer all polygons into another one.
    row_original_faces=defaultdict(list)
    for i,poly in enumerate(polys):
        orig=section[i] if 1<=section[i]<=len(rows) else old_face_row.get(face_ids[i],0)
        if orig:row_original_faces[orig].append(i)
    whole_row_painted=set()
    for ri,indices in row_original_faces.items():
        if not indices:continue
        desired={material_indices[i] for i in indices}
        if len(desired)==1:
            mi=next(iter(desired))
            mat=slots[mi] if 0<=mi<len(slots) else None
            mk=(int(mat['wot_havok_item']),int(mat['wot_havok_element'])) if mat and 'wot_havok_item' in mat and not mat.get('wot_havok_normal_new') else None
            current=tuple(rows[ri-1]['material_key']) if rows[ri-1]['material_key'] else None
            if mk is not None and mk!=current:whole_row_painted.add(ri)
    assigned=set()
    for i,poly in enumerate(polys):
        target=section[i] if 1<=section[i]<=len(rows) else old_face_row.get(face_ids[i],0)
        if target:
            # Reassign a painted face to a DIFFERENT, already-existing Havok
            # section only when its material uniquely identifies that section.
            # This keeps source BODY/shape ownership meaningful; a new Blender
            # material with no source section remains on its original section.
            mat=slots[material_indices[i]] if 0<=material_indices[i]<len(slots) else None
            mk=(int(mat['wot_havok_item']),int(mat['wot_havok_element'])) if mat and 'wot_havok_item' in mat and not mat.get('wot_havok_normal_new') else None
            oldkey=tuple(rows[target-1]['material_key']) if rows[target-1]['material_key'] else None
            candidates=original_buckets.get(mk,[])
            if not preserve_source_sections and mk is not None and mk!=oldkey and len(candidates)==1 and target not in whole_row_painted:
                target=candidates[0]
            faces_by_row[target].append((i,poly))
            assigned.add(i)
            for vi in poly:v_to_rows[vi][target]+=1
    for i,poly in enumerate(polys):
        if i in assigned:continue
        mat=slots[material_indices[i]] if 0<=material_indices[i]<len(slots) else None
        mk=(int(mat['wot_havok_item']),int(mat['wot_havok_element'])) if mat and 'wot_havok_item' in mat and not mat.get('wot_havok_normal_new') else None
        cand=original_buckets.get(mk,[])
        # Prefer a section sharing an EDGE with the new face; then the
        # unique section using the selected physical material.
        neighbours=Counter()
        for vi in poly:neighbours.update(v_to_rows.get(vi,{}))
        if cand:
            neighbours=Counter({k:v for k,v in neighbours.items() if k in cand})
        if neighbours:
            best=max(neighbours.values());winner=[k for k,v in neighbours.items() if v==best]
            if len(winner)!=1:raise ValueError('New face belongs to multiple Havok sections; assign hk_normal_section manually')
            row=winner[0]
        elif len(cand)==1:row=cand[0]
        elif len(rows)==1:row=1
        else:raise ValueError('Cannot infer Havok section for new face %d; set FACE integer attribute hk_normal_section'%(i+1))
        faces_by_row[row].append((i,poly))
        assigned.add(i)
        for vi in poly:v_to_rows[vi][row]+=1
    return faces_by_row


def snapshots_and_materials(ob,raw):
    meta=_read_meta(ob);rows=meta['rows']
    verts,polys,ids,sections,face_ids,mat_ids=_geometry(ob)
    for v in verts:
        if not all(math.isfinite(float(x)) for x in v):raise ValueError('Non-finite Havok vertex')
    pos_by_id={};dupes=set()
    for i,vid in enumerate(ids):
        if vid>0:
            if vid in pos_by_id:dupes.add(i)
            else:pos_by_id[vid]=i
    faces_by_row=_assign_faces(rows,verts,polys,ids,sections,face_ids,mat_ids,list(ob.data.materials))
    old_face_lookup={fid:(ri,fi) for ri,row in enumerate(rows,1)
                     for fi,fid in enumerate(row['source_face_ids'])}
    result=[];requested={}
    bodymap=map_collision_bodies(raw)['bindings']
    physmap=map_collision_materials(raw)['bindings']
    claimed_face_ids=set()
    for ri,row in enumerate(rows,1):
        key=row['key'];face_entries=sorted(faces_by_row.get(ri,[]))
        if not face_entries:
            raise ValueError('Havok section ITEM %d [%d] / %d has no faces; deleting complete sections requires Pro mode'%tuple(key))
        local=[];origids=[];global_index={};old_vids=row['vertex_ids']
        for oldidx,global_id in enumerate(old_vids):
            global_i=pos_by_id.get(global_id)
            if global_i is None:continue
            local.append(tuple(verts[global_i]));origids.append(oldidx+1)
            if global_i not in global_index:global_index[global_i]=len(local)-1
        outfaces=[];used_materials=set()
        for fi,poly in face_entries:
            indices=[]
            for gi in poly:
                if gi not in global_index:
                    global_index[gi]=len(local);local.append(tuple(verts[gi]));origids.append(0)
                indices.append(global_index[gi])
            if len(set(indices))!=len(indices):
                # Original coincident vertices may weld to a single Blender
                # coordinate. Keep the original per-face slot if unchanged.
                pass
            source_id=face_ids[fi]
            previous=old_face_lookup.get(source_id)
            if previous and previous[0]==ri and source_id not in claimed_face_ids and all(
                    pos_by_id.get(ids[x])==x for x in poly if ids[x]>0):
                oldpoly=row['original_faces'][previous[1]]
                if len(oldpoly)==len(poly) and [old_vids[k] for k in oldpoly]==[ids[x] for x in poly]:
                    # Preserve the exact original local indices (also supports
                    # doubled vertices at coincident positions).
                    by_orig={v-1:j for j,v in enumerate(origids) if v>0}
                    if all(k in by_orig for k in oldpoly):
                        indices=[by_orig[k] for k in oldpoly]
            if len(set(indices))!=len(indices):
                raise ValueError('Degenerate welded polygon in section %s; separate coincident vertices'%str(key))
            outfaces.append(tuple(indices))
            if source_id>0:claimed_face_ids.add(source_id)
            mi=mat_ids[fi]
            if not 0<=mi<len(ob.data.materials):
                raise ValueError('Polygon has an invalid Blender material index')
            used_materials.add(ob.data.materials[mi])
        if len(used_materials)!=1:
            raise ValueError('Section %s has multiple face materials. One Havok body has one material; use an existing separate section or Pro mode.'%str(key))
        mat=next(iter(used_materials))
        origkey=physmap.get(int(key[0]))
        if mat is None:raise ValueError('Section %s has an empty material slot'%str(key))
        if origkey is None:
            if not mat.get('wot_havok_normal_unresolved'):
                raise ValueError('Section %s has no provable native body material. Geometry can export only with its original unresolved placeholder.'%str(key))
        elif not (mat.get('wot_havok_normal_new') or _source_material(mat,ob)):
            raise ValueError('Material "%s" is not a verified template for this Havok file. Choose a source material or create a template-based material.'%mat.name)
        # Undo the display placement; use exact source coordinates for untouched points.
        if row.get('placement') is not None:
            from mathutils import Matrix, Vector
            inv=Matrix(row['placement']).inverted()
            pts=meta['source_points']; local_points=row['local_points']
            for j,vid in enumerate(origids):
                if vid and max(abs(x-y) for x,y in zip(local[j],pts[old_vids[vid-1]-1]))<1e-6:
                    local[j]=tuple(local_points[vid-1])
                else:local[j]=tuple(inv @ Vector(local[j]))
        result.append({'data_item':key[0],'element':key[1],'section':key[2],
                       'local_slots':row['local_slots'],'vertex_orig_ids':origids,
                       'vertices':local,'faces':outfaces})
        if origkey is not None:
            binding=bodymap.get(int(key[0]))
            if binding is None:raise ValueError('Cannot verify body binding for ITEM %d'%key[0])
            target=(int(binding[0]),int(binding[1]))
            choice=('NEW',mat.name,id(mat)) if mat.get('wot_havok_normal_new') else ('EXISTING',int(mat['wot_havok_item']),int(mat['wot_havok_element']))
            previous=requested.get(target)
            if previous and previous[0]!=choice:
                raise ValueError('Multiple materials assigned to one Havok body %s. Use a single template for the entire body.'%(target,))
            requested[target]=(choice,mat,origkey)
    return result,requested


def _normal_material_changes(ob,raw,requested):
    mats=map_collision_materials(raw)['bindings']
    bodies=map_collision_bodies(raw)['bindings']
    # Explicitly require body to be unambiguously linked to source hknpMaterial.
    edits=[];new_specs=[]
    for (bi,be),(choice,mat,original_key) in requested.items():
        original_item,original_el=original_key
        if choice[0]=='EXISTING':
            desired_item,desired_el=choice[1:]
            if desired_item!=original_item:
                raise ValueError('Material from another hknpMaterial array is not compatible with this body')
            if desired_el!=original_el:
                edits.append({'item':bi,'element':be,'path':'materialId','value':desired_el})
        else:
            values=json.loads(mat.get('wot_havok_normal_template_values_json','{}'))
            if not values:raise ValueError('New normal material has no game-derived template')
            old=next((x['values'] for x in material_records(raw)
                      if x['item']==original_item and x['element']==original_el),None)
            if not old:raise ValueError('Cannot clone material source values for Havok body')
            # Only fields actually present in this source's reflection can be
            # applied. Source-specific unsupported fields remain unmodified.
            clone_values={k:v for k,v in values.items() if k in old and type(v)==type(old[k])}
            new_specs.append({'name':mat.name,'material_item':original_item,'base_element':original_el,
                'body_item':bi,'body_element':be,'values':clone_values})
    return edits,new_specs


def validate_template_only(ob):
    """Prohibit arbitrary contact scalar edits in Normal mode.

    The only accepted values are the imported source record or one complete,
    verified observed-game template applied through the Normal UI.
    """
    profiles={row['id']:row for row in _get_catalog()}
    for mat in ob.data.materials:
        if mat is None:continue
        if mat.get('wot_havok_normal_unresolved'):continue
        if not mat.get('wot_havok_normal_material'):
            # A non-Havok Blender material is diagnosed during face binding;
            # unused slots are harmless and may be left in the mesh.
            continue
        if mat.get('wot_havok_source_sha256')!=ob.get('wot_havok_source_sha256') or \
           mat.get('wot_havok_import_group')!=ob.get('wot_havok_import_group'):
            raise ValueError('Havok material belongs to another import: '+mat.name)
        selected=mat.get('wot_havok_normal_template_id','')
        profile=profiles.get(selected)
        if mat.get('wot_havok_normal_new'):
            values=json.loads(mat.get('wot_havok_normal_template_values_json','{}'))
            if not profile or profile['values']!=values:
                raise ValueError('New material "%s" must use a verified WoT template'%mat.name)
        elif 'wot_havok_item' in mat:
            original=json.loads(mat.get('wot_havok_original_fields_json','{}'))
            if not profile and selected==template_id(original):
                profile={'values':original}  # source is itself real WoT data
            if not profile:
                raise ValueError('Material "%s" has no verified source template'%mat.name)
            for name,before in original.items():
                key=core._native_field_key(name)
                if key not in mat:continue
                after=mat[key]
                expected=profile['values'].get(name,before)
                if isinstance(after,(float,int)) and isinstance(expected,(float,int)):
                    same=abs(float(after)-float(expected))<=1e-6*max(1.0,abs(float(expected)))
                else:same=after==expected
                if not same:
                    raise ValueError('Normal mode only permits template-based materials: %s / %s'%(mat.name,name))


def export_normal(arm,filepath):
    from . import havok_authoring as author
    new_convex_bodies=author.check_export(arm)
    from . import havok_editor_ui as editor
    game_body=editor.selected_game_body(arm)
    if arm.get('wot_havok_procedural_no_source'):
        raise ValueError(
            'This new Havok mesh has no Havok physics graph. '
            'Creating a WoT-compatible .havok from scratch is not yet supported; '
            'use Pro Import on an existing .havok for export.')
    children=[c for c in arm.children if c.type=='MESH' and c.get('wot_havok_normal_mesh')]
    if len(children)>1:raise ValueError('Multiple Normal collision meshes under one source')
    ob=children[0] if children else arm
    raw=core._load_embedded_source(ob)
    edits=editor.collect_edits(arm) if 'hk_editor_graph_count' in arm else []
    if children:
        if ob.get('wot_havok_surface_editor'):author.reconcile_surface(ob)
        snaps,requested=snapshots_and_materials(ob,raw)
        validate_template_only(ob)
        tag_plan=editor.surface_plan(ob,raw,snaps)
        shared_report=reconcile(raw,snaps)
        result,manifest=batch_export(raw,snaps)
        result=editor.rewrite_tags(result,tag_plan)
        manifest['surface_sections_edited']=len(tag_plan)
        manifest['shared_identity']=shared_report
        material_edits,new_specs=_normal_material_changes(ob,raw,requested)
        edits.extend(material_edits)
    else:
        if arm.get('wot_havok_section_count',0):raise ValueError('Editable collision mesh missing; reimport')
        result,manifest,new_specs=raw,{'surface_sections_edited':0},[]
    edits.extend(core._collect_native_material_edits(ob))
    seen={}
    for edit in edits:
        key=edit['item'],edit['element'],edit['path']
        if key in seen and seen[key]!=edit['value']:raise ValueError('Conflicting material updates for '+str(key))
        seen[key]=edit['value']
    result,scalar_report=patch_scalars(result,[{'item':k[0],'element':k[1],'path':k[2],'value':v} for k,v in seen.items()])
    from .havok_destruction_edit import patch_materials, patch_names
    from .havok_editor_graph import inspect
    dm_changes=author.destruction_changes(arm,inspect(raw)[1])
    result=patch_materials(result,dm_changes)
    manifest['destruction_material_profiles_edited']=len(dm_changes)
    name_changes=author.native_name_changes(arm)
    result=patch_names(result,name_changes)
    manifest['native_names_edited']=len(name_changes)
    if new_specs:
        result,newreport=append_native_materials(result,new_specs)
        manifest['new_materials']=newreport
    from . import havok_profile_ui
    result=havok_profile_ui.export(arm,result)
    from .havok_convex_rebuild import rebuild
    convex_changes=editor.collect_convex_changes(arm)
    for shape_id,(vertices,faces) in convex_changes.items():
        result=rebuild(result,shape_id,vertices,faces)
    manifest['convex_shapes_rebuilt']=len(convex_changes)
    # Opt-in native TAG0 graph expansion. The existing one-Convex path is
    # preserved; 2..16 independent Parts produce an immutable Compound and
    # rebind precisely the selected hknd Destruction root.
    if new_convex_bodies:
        from .havok_graph_build import add_convex_body
        from .havok_destruction_compound_export import add_destruction_compound_body
        convex_created=[];compound_created=[]
        for spec in new_convex_bodies:
            if 'parts' in spec:
                spec=spec.copy()
                graph_mode=spec.pop('graph_mode','AUTO')
                graph_edges=spec.pop('graph_edges',None)
                result,detail=add_destruction_compound_body(result,**spec)
                # V5.2: a Body.shape reference alone is NOT the native WoT
                # destruction collision graph. Link the SAME Compound through
                # root StaticShape and its existing fracture children's shapes.
                # Count mismatch fails closed rather than exporting a Body that
                # moves but collides against unrelated old source geometry.
                from .havok_destruction_geometry_link import link_destruction_collision
                result,geometry_report=link_destruction_collision(
                    result,detail,root_index=int(spec['root_index']))
                detail['destruction_collision_geometry']=geometry_report
                # Native graph authoring: regenerate connection records, both
                # endpoint next pointers and fracture firstConnectionId. Do
                # not silently retain the old physical joint topology for new
                # Part geometry. Preserve UUID, bone and material references.
                from .havok_destruction_graph_export import rebuild_graph_connections
                if graph_mode=='CUSTOM':
                    # Blender's Part order != native fracture ID order after the
                    # V5.3 spatial matching step. Translate both endpoints.
                    part_map={row['source_part_index']+1:row['fracture_child_index']
                              for row in detail['part_mapping']['mapping']}
                    try:graph_edges=[(part_map[a],part_map[b]) for a,b in graph_edges]
                    except (TypeError,KeyError,ValueError) as e:
                        raise ValueError('Invalid custom Part edge IDs: '+str(e))
                result,graph_report=rebuild_graph_connections(
                    result,root_index=int(spec['root_index']),
                    edges=graph_edges,mode=graph_mode)
                detail['destruction_connection_graph']=graph_report
                compound_created.append(detail)
            else:
                result,detail=add_convex_body(result,**spec)
                convex_created.append(detail)
        manifest['new_native_convex_bodies']=convex_created
        manifest['new_native_destruction_compound_bodies']=compound_created
    # Optional existing-native-hierarchy graph edit. The N-panel stays intact;
    # until its relationship editor is complete, explicit edits can be supplied
    # through the imported Armature's Blender Custom Properties.
    if not new_convex_bodies and 'hk_author_graph_mode' in arm:
        from .havok_destruction_graph_export import rebuild_graph_connections
        mode=str(arm['hk_author_graph_mode']).upper()
        if mode=='CUSTOM':
            try:edges=json.loads(arm.get('hk_author_graph_edges_json','[]'))
            except (ValueError,TypeError) as e:
                raise ValueError('Armature graph edges JSON is invalid: '+str(e))
        else:edges=None
        graph_root_index=int(arm.get('hk_author_graph_root_index',0))
        result,graph_info=rebuild_graph_connections(result,root_index=graph_root_index,
                                                    mode=mode,edges=edges)
        manifest['edited_native_destruction_graph']=graph_info
    if game_body is not None:
        if game_body.get('hk_author_draft'):
            if not any(spec.get('root_index')==0 for spec in new_convex_bodies):
                raise ValueError('Active draft Body needs an exported Compound (1..16 Convex Parts)')
            # add_destruction_compound_body() already rebound root 0 to the new Body.
            manifest['active_game_body']={'name':game_body.name,'root_index':0,'native_record':'new compound'}
        else:
            from .havok_active_body import bind_existing_body
            rec=editor.record(game_body)
            result,game_report=bind_existing_body(result, int(rec['item']),int(rec['element']))
            manifest['active_game_body']=dict(game_report,name=game_body.name)
    _, before_graph=inspect(raw)
    _, after_graph=inspect(result)
    source_bodies={(b['item'],b['element']):b for b in before_graph['bodies']}
    for b in after_graph['bodies']:
        old=source_bodies.get((b['item'],b['element']))
        if old and old['motion_type']!=2 and b['motion_type']==2:
            if not b['motion'] or b['values'].get('mass',0)<=0:
                raise ValueError('Dynamic body requires positive mass and a valid motion profile: '+b['name'])
    # MeshReader.meshes() yields a GENERATOR, not a sized collection.
    # Count streamed records without materializing collision meshes in memory.
    # Importantly, this checks only the current source and generated output;
    # it never searches other WoT game files or tests unrelated collision seeds.
    from .havok_stage6_codec import MeshReader
    original_mesh_count = sum(1 for _ in MeshReader(raw).meshes())
    exported_mesh_count = sum(1 for _ in MeshReader(result).meshes())
    if exported_mesh_count != original_mesh_count:
        raise ValueError('Export changed the number of Havok collision mesh records '
                         '(%d -> %d)' % (original_mesh_count, exported_mesh_count))
    output=Path(filepath).resolve();output.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix='.havok_normal_',suffix='.tmp',dir=str(output.parent))
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(result);stream.flush();os.fsync(stream.fileno())
        source=Path(bpy.path.abspath(ob['wot_havok_source_file'])).resolve()
        if output==source and source.exists():
            import shutil
            bak=Path(str(source)+'.bak')
            if not bak.exists():shutil.copy2(source,bak)
            else:
                bak=Path(str(source)+'.'+sha(raw)[:12]+'.bak')
                if not bak.exists():shutil.copy2(source,bak)
        os.replace(temp,str(output))
    finally:
        if os.path.exists(temp):os.unlink(temp)
    manifest.update(engine='normal_welded_section_preserving',material_scalars=scalar_report,
                    new_material_count=len(new_specs),result_sha256=sha(result))
    Path(str(output)+'.manifest.json').write_text(json.dumps(manifest,indent=2,ensure_ascii=False),encoding='utf8')
    return manifest


def _normal_panel_mesh(ob):
    # Pro Regions use their own shared editor. A split mesh may still carry
    # the legacy normal marker, but its source section text no longer exists.
    return bool(ob and ob.type=='MESH' and ob.get('wot_havok_normal_mesh')
                and not (ob.get('wot_havok_surface_editor') and ob.get('hk_v93_region_id') is not None))


class OBJECT_OT_normal_new_template_material(bpy.types.Operator):
    bl_idname='object.bw_havok_normal_new_material'
    bl_label='New Template-Based Havok Material'
    bl_options={'REGISTER','UNDO'}
    @classmethod
    def poll(cls,context):
        ob=getattr(context,'object',None)
        return _normal_panel_mesh(ob)
    def execute(self,context):
        try:
            template=selected_template(context)
            ob=context.object
            mat=bpy.data.materials.new(_friendly_name(template))
            _set_material_template(mat,template,virtual=True)
            mat['wot_havok_source_sha256']=ob['wot_havok_source_sha256']
            mat['wot_havok_import_group']=ob['wot_havok_import_group']
            mat.diffuse_color=(0.42,0.55,0.64,1.0)
            ob.data.materials.append(mat)
            ob.active_material_index=len(ob.data.materials)-1
            self.report({'INFO'},'New Havok template material created; assign faces in Edit Mode')
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc)[:230]);return {'CANCELLED'}


class MATERIAL_OT_normal_apply_template(bpy.types.Operator):
    bl_idname='material.bw_havok_normal_apply_template'
    bl_label='Apply Verified Havok Template'
    bl_options={'REGISTER','UNDO'}
    @classmethod
    def poll(cls,context):
        ob=getattr(context,'object',None)
        return bool(_normal_panel_mesh(ob) and ob.active_material is not None)

    def execute(self,context):
        try:
            ob=context.object
            mat=ob.active_material
            if mat is None:raise ValueError('Select a Havok material slot first')
            if not any(slot is mat for slot in ob.data.materials):
                raise ValueError('Active material does not belong to this Havok mesh')
            # Snapshot face indices to ensure Apply NEVER reassigns geometry.
            # Multiple sections may share Blender vertex indices; materials
            # are assigned to polygons, never to vertices.
            before=[poly.material_index for poly in ob.data.polygons]
            if mat.get('wot_havok_source_sha256') not in (None,ob['wot_havok_source_sha256']) or \
               mat.get('wot_havok_import_group') not in (None,ob['wot_havok_import_group']):
                raise ValueError('Material belongs to another Havok import; create a new template material')
            template=selected_template(context, mat)
            mat['wot_havok_source_sha256']=ob['wot_havok_source_sha256']
            mat['wot_havok_import_group']=ob['wot_havok_import_group']
            _set_material_template(mat,template,virtual=True)
            if [poly.material_index for poly in ob.data.polygons] != before:
                raise RuntimeError('Unexpected Havok face material reassignment')
            self.report({'INFO'},'Applied %s; existing face assignments unchanged'%mat.name)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc)[:230]);return {'CANCELLED'}


class MATERIAL_PT_normal(bpy.types.Panel):
    bl_label='WoT Havok | Normal Material Templates'
    bl_idname='MATERIAL_PT_bw_havok_normal'
    bl_space_type='PROPERTIES';bl_region_type='WINDOW';bl_context='material'
    @classmethod
    def poll(cls,context):
        ob=getattr(context,'object',None)
        return _normal_panel_mesh(ob)
    def draw(self,context):
        layout=self.layout
        layout.label(text='Game-derived hknpMaterial templates only',icon='PHYSICS')
        ob=context.object;mat=getattr(ob,'active_material',None)
        if mat is not None:
            layout.prop(mat,'bw_havok_normal_template_choice',text='Template')
        else:
            layout.label(text='Select a material slot first',icon='INFO')
        layout.operator('material.bw_havok_normal_apply_template',icon='MATERIAL')
        layout.prop(context.scene,'bw_havok_normal_template',text='New Material Preset')
        layout.operator('object.bw_havok_normal_new_material',icon='ADD')
        if mat:
            layout.label(text='Current: '+mat.name[:48])
            if mat.get('wot_havok_normal_template_id'):
                layout.label(text='Type: '+str(mat.get('wot_havok_normal_friendly_name',mat.get('wot_havok_normal_class','')))[:72])
        layout.label(text='Assign faces using Blender material slots in Edit Mode')
        layout.label(text='One physics body cannot have conflicting materials',icon='INFO')


class OBJECT_PT_normal(bpy.types.Panel):
    bl_label='WoT Havok | Normal Collision'
    bl_idname='OBJECT_PT_bw_havok_normal'
    bl_space_type='PROPERTIES';bl_region_type='WINDOW';bl_context='object'
    @classmethod
    def poll(cls,context):
        ob=getattr(context,'object',None)
        return bool(_normal_panel_mesh(ob) or (ob and ob.type=='ARMATURE'
                    and ob.get('wot_havok_import_mode') in ('NORMAL','PRO')
                    and not ob.get('hk_v99_editable_import')))
    def draw(self,context):
        ob=context.object;layout=self.layout
        if ob.type == 'ARMATURE':
            children=[x for x in ob.children if _normal_panel_mesh(x)]
            if not children:
                layout.label(text='Graph-only import: select a physics node',icon='INFO');return
            ob=children[0]
        if ob.get('wot_havok_procedural_no_source'):
            layout.label(text='Procedural starter: no source Havok physics graph', icon='INFO')
            layout.label(text='Not exportable as .havok until graph creation is supported', icon='ERROR')
        else:
            layout.label(text='Editable compressed collision / source sections preserved',icon='MESH_DATA')
        layout.label(text='%d vertices, %d faces'%(len(ob.data.vertices),len(ob.data.polygons)))
        if bpy.data.texts.get(ob.get('wot_havok_normal_meta_text','')) is None:
            # Redraw must never raise repeatedly for a procedural or missing map.
            if not ob.get('wot_havok_procedural_no_source'):
                layout.label(text='Source section map unavailable',icon='INFO')
            return
        try:meta=_read_meta(ob)
        except (ValueError,KeyError,TypeError) as exc:
            layout.label(text='Invalid source section map',icon='INFO');return
        layout.label(text='Source sections: %d'%len(meta['rows']))
        layout.label(text='Surface tags are separate from physical materials')
        layout.label(text='hk_normal_section FACE attribute stores section ownership')
        layout.label(text='Select Body / Motion / Material nodes for physical properties',icon='INFO')



_CLASSES=(OBJECT_OT_normal_new_template_material,MATERIAL_OT_normal_apply_template,
          MATERIAL_PT_normal,OBJECT_PT_normal)


def register():
    bpy.types.Scene.bw_havok_normal_template=EnumProperty(name='WoT Physical Material',items=_template_items)
    bpy.types.Material.bw_havok_normal_template_choice=EnumProperty(
        name='WoT Havok Template',items=_template_items,
        description='Preset for THIS material slot only; Apply leaves face assignments unchanged')
    for cls in _CLASSES:bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(_CLASSES):bpy.utils.unregister_class(cls)
    if hasattr(bpy.types.Material,'bw_havok_normal_template_choice'):
        del bpy.types.Material.bw_havok_normal_template_choice
    if hasattr(bpy.types.Scene,'bw_havok_normal_template'):del bpy.types.Scene.bw_havok_normal_template
