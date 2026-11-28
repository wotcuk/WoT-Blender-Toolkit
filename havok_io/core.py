# SPDX-License-Identifier: MIT
bl_info = {
    'name': 'WoT Havok 2020 - Collision & Physics Editor',
    'author': 'WoT Havok integration contributors',
    'version': (0, 24, 0),
    'blender': (4, 3, 0),
    'location': 'File > Import / Export; Object Properties',
    'description': 'Material editing + tombstone-preserving packed/shared collision export',
    'category': 'Import-Export',
}

import json
import sys
import traceback
import zlib
import base64
import uuid
import hashlib
from pathlib import Path


import bpy
from bpy.props import BoolProperty, StringProperty, EnumProperty
try:
    from bpy.props import FloatProperty, PointerProperty
except ImportError:
    FloatProperty=lambda **kwargs:None
    PointerProperty=lambda **kwargs:None
try:
    from bpy.props import IntProperty
except ImportError:
    # Used only by lightweight offline Blender mocks.
    IntProperty=lambda **kwargs:None
from bpy_extras.io_utils import ImportHelper, ExportHelper
try:
    from bpy.app.handlers import persistent
except ImportError:
    persistent=lambda fn:fn

from .havok_blender_bridge import extract_scene, extract_section, write_fixed_vertex_edits, sha
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import export_model, grow_mesh
from .havok_stage13_batch import batch_export
from .havok_shared_link import reconcile
from .havok_full_graph import catalog as graph_catalog, read_layout as graph_layout, read_element as graph_read_element, patch_scalars
from .havok_stage3_graph import decode as graph_decode, walk_refs as graph_refs
from .havok_native_materials import material_records, map_collision_materials, SURFACE_FIELDS
from .havok_material_writer import append_native_materials
from .havok_native_bodies import map_collision_bodies, editable_fields, BODY_FIELDS, MOTION_FIELDS


# Editable starting presets, NOT engine-certified materials. Per-island density is
# stored as Blender metadata until a real Havok body/mass-property binding exists.
_MATERIAL_PRESETS={
    'METAL': ('Metal', 7850.0, 0.55, 0.12),
    'STONE': ('Stone', 2600.0, 0.65, 0.08),
    'WOOD': ('Wood', 650.0, 0.45, 0.20),
    'RUBBER': ('Rubber', 1100.0, 0.90, 0.70),
    'GLASS': ('Glass', 2500.0, 0.35, 0.05),
    'CUSTOM': ('Custom', 1000.0, 0.50, 0.10),
}
_MATERIAL_PRESET_ITEMS=[(key, row[0], 'Example starting values; can be edited')
                        for key,row in _MATERIAL_PRESETS.items()]


def _update_preset(settings, context):
    p=_MATERIAL_PRESETS.get(settings.material_preset)
    if p and settings.material_preset!='CUSTOM':
        settings.density=float(p[1]);settings.friction=float(p[2]);settings.restitution=float(p[3])


class BW_Havok_Island_Settings(getattr(bpy.types,'PropertyGroup',object)):
    enabled: BoolProperty(name='Collision island settings',default=False)
    material_preset: EnumProperty(name='Starting Material',items=_MATERIAL_PRESET_ITEMS,
                                  default='METAL',update=_update_preset)
    density: FloatProperty(name='Density',description='Authoring metadata in kg/m³; not exported as actual Havok mass yet',
                           default=7850.0,min=0.0,soft_max=30000.0,precision=2)
    friction: FloatProperty(name='Friction',description='Havok static/dynamic friction for an EXPLICITLY selected existing material record',
                            default=0.55,min=0.0,soft_max=2.0,precision=3)
    restitution: FloatProperty(name='Restitution',description='Havok bounce factor for an EXPLICITLY selected existing material record',
                               default=0.12,min=0.0,max=1.0,precision=3)
    collision_type: EnumProperty(name='Collision Role',items=[
        ('DEFAULT','Default','Metadata only; existing Havok collision filtering is preserved'),
        ('SOLID','Solid','Editor label only; does not modify collision filter'),
        ('SENSOR','Sensor','Editor label only; does not create a Havok trigger')],default='DEFAULT')


def _operator_preset_changed(op,context):
    vals=_preset_values(op.preset)
    if op.preset!='CUSTOM':
        op.density=vals['density'];op.friction=vals['friction'];op.restitution=vals['restitution']


def _preset_values(key):
    p=_MATERIAL_PRESETS.get(key,_MATERIAL_PRESETS['CUSTOM'])
    return {'preset':key,'density':p[1],'friction':p[2],'restitution':p[3]}


def _write_island_settings(ob,preset='METAL',density=None,friction=None,restitution=None,
                           collision_type='DEFAULT'):
    v=_preset_values(preset)
    v['density']=float(v['density'] if density is None else density)
    v['friction']=float(v['friction'] if friction is None else friction)
    v['restitution']=float(v['restitution'] if restitution is None else restitution)
    v['collision_type']=collision_type
    ob['wot_havok_island_preset_json']=json.dumps(v,separators=(',',':'))
    settings=getattr(ob,'bw_havok_island_settings',None)
    if settings is not None:
        settings.enabled=True
        settings.material_preset=preset
        settings.density=v['density'];settings.friction=v['friction'];settings.restitution=v['restitution']
        settings.collision_type=collision_type
    return v


def _read_island_settings(ob):
    settings=getattr(ob,'bw_havok_island_settings',None)
    if settings is not None and getattr(settings,'enabled',False):
        return {'preset':settings.material_preset,'density':float(settings.density),
                'friction':float(settings.friction),'restitution':float(settings.restitution),
                'collision_type':settings.collision_type}
    try:return json.loads(ob.get('wot_havok_island_preset_json',''))
    except Exception:return None


def _material_selector_items(self,context):
    ob=getattr(context,'object',None) or getattr(context,'active_object',None)
    inv=_inventory_for(ob) if ob else None
    result=[('NONE','Select an existing Havok material','No record will be modified')]
    if inv:
        for it in inv['items']:
            if it['type']!='hknpMaterial':continue
            for element in range(min(int(it['count']),512)):
                key='%d:%d'%(it['item'],element)
                result.append((key,'Material ITEM %d · element %d'%(it['item'],element),
                               'This material may be shared by multiple collision bodies'))
    # Keep Python-owned strings alive for EnumProperty callbacks.
    _enum_cache[('materials',inv.get('sha256') if inv else 'NONE')]=result
    return _enum_cache[('materials',inv.get('sha256') if inv else 'NONE')]


def _apply_material_values_to_record(ob,source,item,element,friction,restitution):
    # Explicit target only: cannot infer per-island material mapping from spatial
    # proximity or ITEM positions. This uses the established scalar-patch writer.
    inv=_inventory_for(ob)
    rec=next((r for r in inv['items'] if r['item']==item),None) if inv else None
    if rec is None or rec['type']!='hknpMaterial' or not 0<=element<int(rec['count']):
        raise ValueError('Selected record is not an hknpMaterial element')
    _,fields=_add_item_edit_fields(ob,source,item,element)
    records=json.loads(ob.get('wot_havok_fields_json','[]'))
    fields_map={(int(row['item']),int(row['element']),row['path']):row['key'] for row in records}
    count=0
    for path,value in (('dynamicFriction',friction),('staticFriction',friction),('restitution',restitution)):
        key=fields_map.get((item,element,path))
        if key is None:raise ValueError('Missing writable hknpMaterial field: '+path)
        ob[key]=float(value);count+=1
    return count


class OBJECT_OT_wot_havok_apply_material(bpy.types.Operator):
    bl_idname='object.bw_havok_apply_material'
    bl_label='Apply to Existing Havok Material'
    bl_description='Write friction and restitution to the explicitly selected Havok material ITEM on export. All bodies sharing that material are affected.'
    bl_options={'REGISTER','UNDO'}
    def execute(self,context):
        ob=context.object
        try:
            if ob is None or not _src_property(ob,'source_sha256'):raise ValueError('Select an imported collision mesh')
            chosen=getattr(context.scene,'bw_havok_material_choice','NONE')
            if chosen=='NONE':raise ValueError('Choose an existing Havok material ITEM first')
            item,element=(int(v) for v in chosen.split(':'))
            vals=_read_island_settings(ob)
            if vals is None:raise ValueError('Enable material settings for this object first')
            _apply_material_values_to_record(ob,_load_embedded_source(ob),item,element,
                vals['friction'],vals['restitution'])
            self.report({'INFO'},'Material ITEM %d prepared; export to write. Other bodies using this material may change.'%item)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc)[:220]);return {'CANCELLED'}


class OBJECT_OT_wot_havok_set_preset(bpy.types.Operator):
    bl_idname='object.bw_havok_set_preset'
    bl_label='Enable Collision Material Settings'
    bl_description='Enable editable Blender authoring properties; nothing is written to Havok until explicitly applied to a material record'
    bl_options={'REGISTER','UNDO'}
    def execute(self,context):
        ob=context.object
        if not ob or not _src_property(ob,'source_sha256'):
            self.report({'ERROR'},'Select Havok collision object');return {'CANCELLED'}
        _write_island_settings(ob)
        return {'FINISHED'}



# Native Blender Material datablocks: imported hknpMaterial ITEM records are
# represented once per source-file import (not as one Empty per ITEM).
# Collision BodyCinfo.materialId -> PhysicsSystemData.materials references are
# followed to assign the correct material to each compressed mesh.
_MATERIAL_KEY_PREFIX='hk_physics_'
_MATERIAL_PREVIEW_COLORS=[(0.40,0.53,0.67,1.0),(0.65,0.52,0.35,1.0),
                          (0.34,0.61,0.47,1.0),(0.63,0.40,0.52,1.0)]

def _native_field_key(name):
    """Blender IDProperty names must be <= 63 UTF-8 bytes. Stable, collision-safe key."""
    raw=_MATERIAL_KEY_PREFIX+str(name)
    if len(raw.encode('utf-8'))<=63:
        return raw
    digest=hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]
    return raw.encode('utf-8')[:44].decode('utf-8','ignore')+'_'+digest


def _load_native_materials(raw, source_hash, group_id):
    """One native Blender Material datablock for each physical hknpMaterial."""
    if not hasattr(bpy.data,'materials'):
        return {},map_collision_materials(raw)
    records=material_records(raw)
    linked={}
    for rec in records:
        item,element=rec['item'],rec['element']
        mat=bpy.data.materials.new('Havok Material %d [%d]'%(item,element))
        mat['wot_havok_source_sha256']=source_hash
        mat['wot_havok_import_group']=group_id
        mat['wot_havok_item']=item
        mat['wot_havok_element']=element
        mat['wot_havok_original_fields_json']=json.dumps(rec['values'],separators=(',',':'))
        mat['wot_havok_property_fields_json']=json.dumps([name for name,_ in SURFACE_FIELDS if name in rec['values']])
        for name,value in rec['values'].items():
            mat[_native_field_key(name)]=value
        try:
            mat.diffuse_color=_MATERIAL_PREVIEW_COLORS[(item+element)%len(_MATERIAL_PREVIEW_COLORS)]
            mat.use_nodes=False
        except Exception:pass
        linked[(item,element)]=mat
    return linked,map_collision_materials(raw)


def _bind_native_materials(imported_objects,record_materials,mapping):
    """Attach a shared material slot ONLY for a proven physics-body binding."""
    bound=0
    for ob in imported_objects:
        idx=int(ob['wot_havok_data_item'])
        key=mapping['bindings'].get(idx)
        if key not in record_materials:
            ob['wot_havok_material_binding']='Unresolved (preserved in Havok file)'
            continue
        mat=record_materials[key]
        # Blender material slots and face.material_index belong to the mesh.
        # One body material per compressed shape is known here; explicit
        # primitive overrides are excluded by the binding resolver.
        try:
            if not any(m is mat for m in ob.data.materials):
                ob.data.materials.append(mat)
            slot=next(i for i,m in enumerate(ob.data.materials) if m is mat)
            for face in ob.data.polygons:
                face.material_index=slot
            ob['wot_havok_material_binding']='ITEM %d element %d'%key
            ob['wot_havok_material_item']=int(key[0]);ob['wot_havok_material_element']=int(key[1])
            bound+=1
        except (AttributeError,TypeError):pass
    return bound




def _motion_profile_options(self, context):
    ob=getattr(context,'active_object',None)
    inventory=_inventory_for(ob) if ob else None
    results=[]
    if inventory:
        for it in inventory['items']:
            if it['type']!='hknpMotionProperties':continue
            for element in range(min(it['count'],128)):
                token='%d:%d'%(it['item'],element)
                results.append((token,'Motion ITEM %d [%d]'%(it['item'],element),
                                'File motion profile; may not be attached to this specific body'))
    key=('motion_choices',inventory.get('sha256') if inventory else 'NONE')
    _enum_cache[key]=results or [('NONE','No motion profiles in file','')]
    return _enum_cache[key]


def _load_motion_profile_on_object(raw, ob, item, element):
    """Expose an existing file motion profile, not invent a new motion link."""
    rd=MeshReader(raw)
    info=rd.item(item)
    if info['type']!='hknpMotionProperties' or not 0<=element<info['count']:
        raise ValueError('Only a real hknpMotionProperties ITEM can be selected')
    fields=editable_fields(raw,item,element,MOTION_FIELDS)
    old=json.loads(ob.get('wot_havok_native_body_fields_json','{}'))
    for path,value in fields.items():
        key=_body_field_key('motion',path)
        ob[key]=value
        old['motion:'+path]={'key':key,'item':item,'element':element,'path':path,'original':value}
    ob['wot_havok_native_body_fields_json']=json.dumps(old,separators=(',',':'))
    ob['wot_havok_motion_binding_status']='File motion profile ITEM %d [%d] — body link NOT verified'%(item,element)
    ob['wot_havok_motion_profile_manual']=True
    return len(fields)


class OBJECT_OT_wot_havok_open_motion_profile(bpy.types.Operator):
    bl_idname='object.bw_havok_open_motion_profile'
    bl_label='Edit Existing Havok Motion Profile'
    bl_description='Load a motion properties ITEM from the Havok file; does not attach it to a body'
    bl_options={'REGISTER','UNDO'}
    def execute(self,context):
        ob=context.active_object
        try:
            if ob is None or not _src_property(ob,'source_sha256'):
                raise ValueError('Select an imported Havok collision object')
            raw=_load_embedded_source(ob)
            value=context.scene.bw_havok_motion_profile_choice
            if value=='NONE':raise ValueError('No motion profiles in this file')
            item,el=(int(v) for v in value.split(':'))
            count=_load_motion_profile_on_object(raw,ob,item,el)
            self.report({'WARNING'},'%d motion fields loaded. File profile NOT guaranteed to affect this body.'%count)
            return {'FINISHED'}
        except Exception as ex:
            self.report({'ERROR'},str(ex)[:200]);return {'CANCELLED'}


def _body_field_key(group, field):
    return 'hk_'+group+'_'+field.replace('[','_').replace(']','').replace('.','_')


def _bind_native_body_properties(raw, imported_objects):
    binding=map_collision_bodies(raw)
    count=0
    for ob in imported_objects:
        identity=binding['bindings'].get(int(ob['wot_havok_data_item']))
        if identity is None:
            ob['wot_havok_body_binding_status']='Unknown or ambiguous; source preserved'
            continue
        bitem,belem,mitem,melem=identity
        body=editable_fields(raw,bitem,belem,BODY_FIELDS)
        motion=editable_fields(raw,mitem,melem,MOTION_FIELDS)
        original={}
        for group,fields,idx,el in (('body',body,bitem,belem),('motion',motion,mitem,melem)):
            for path,val in fields.items():
                key=_body_field_key(group,path)
                ob[key]=val
                original[group+':'+path]={'key':key,'item':idx,'element':el,'path':path,'original':val}
        ob['wot_havok_native_body_fields_json']=json.dumps(original,separators=(',',':'))
        ob['wot_havok_body_binding_status']='Body ITEM %d [%d]'%(bitem,belem)
        if mitem:ob['wot_havok_motion_binding_status']='Motion ITEM %d [%d]'%(mitem,melem)
        count+=1
    return count


def _collect_native_body_edits(anchor):
    source=_src_property(anchor,'source_sha256');group=_src_property(anchor,'import_group')
    pending={}
    for ob in bpy.data.objects:
        if (_src_property(ob,'source_sha256')!=source or
            _src_property(ob,'import_group')!=group or
            'wot_havok_native_body_fields_json' not in ob):continue
        for rec in json.loads(ob['wot_havok_native_body_fields_json']).values():
            key=rec['key']
            if key not in ob or ob[key]==rec['original']:continue
            ident=(rec['item'],rec['element'],rec['path'])
            if ident in pending and pending[ident]!=ob[key]:
                raise ValueError('Conflicting Body/Motion edits of ITEM %d path %s'%(rec['item'],rec['path']))
            pending[ident]=ob[key]
    return [{'item':a,'element':b,'path':c,'value':v}
        for (a,b,c),v in sorted(pending.items())]



def _collect_new_native_materials(anchor):
    src=_src_property(anchor,'source_sha256');group=_src_property(anchor,'import_group')
    rows=[]
    if not hasattr(bpy.data,'materials'):return rows
    active_set={id(m) for ob in _same_source_objects(anchor) for m in getattr(ob.data,'materials',[])}
    for mat in bpy.data.materials:
        if not mat.get('wot_havok_virtual_material'):continue
        if mat.get('wot_havok_source_sha256')!=src or mat.get('wot_havok_import_group')!=group:continue
        if id(mat) not in active_set:continue
        if 'wot_havok_new_material_base_item' not in mat:
            raise ValueError('Preview-only material cannot export: '+mat.name)
        vals={}
        for name,_ in SURFACE_FIELDS:
            key=_native_field_key(name)
            if key in mat: vals[name]=mat[key]
        rows.append({'name':mat.name,'material_item':int(mat['wot_havok_new_material_base_item']),
             'base_element':int(mat['wot_havok_new_material_base_element']),
             'body_item':int(mat['wot_havok_new_material_body_item']),
             'body_element':int(mat['wot_havok_new_material_body_element']), 'values':vals})
    return rows

def _collect_native_material_edits(anchor):
    """Compare Blender Material datablocks to imported physical Havok values.

    Editing the same datablock updates all meshes sharing it. No geometry
    material_index is silently treated as a Havok shape-tag reallocation.
    """
    coll=getattr(bpy.data,'materials',None)
    if coll is None:return []
    src=_src_property(anchor,'source_sha256')
    group=_src_property(anchor,'import_group')
    pending={}
    for mat in coll:
        if mat.get('wot_havok_source_sha256')!=src or mat.get('wot_havok_import_group')!=group:
            continue
        # Native Blender materials without an hknpMaterial ITEM are not binary
        # Havok materials. Do not crash or pretend they can export.
        if mat.get('wot_havok_virtual_material') or 'wot_havok_item' not in mat:
            continue
        original=json.loads(mat.get('wot_havok_original_fields_json','{}'))
        item=int(mat['wot_havok_item']);el=int(mat['wot_havok_element'])
        for path,before in original.items():
            key=_native_field_key(path)
            if key not in mat:continue
            value=mat[key]
            if value==before:continue
            ident=(item,el,path)
            if ident in pending and pending[ident]!=value:
                raise ValueError('Duplicated Blender materials conflict for Havok ITEM %s'%str(ident))
            pending[ident]=value
    return [{'item':a,'element':b,'path':c,'value':v} for (a,b,c),v in sorted(pending.items())]


def _on_native_material_preset(mat,context):
    name=getattr(mat,'bw_havok_material_preset','CUSTOM')
    if name=='CUSTOM' or not ('wot_havok_item' in mat or mat.get('wot_havok_virtual_material')):return
    p=_preset_values(name)
    # These are examples, NOT engine-certified material properties.
    for field in ('dynamicFriction','staticFriction'):
        if _native_field_key(field) in mat:mat[_native_field_key(field)]=p['friction']
    if _native_field_key('restitution') in mat:mat[_native_field_key('restitution')]=p['restitution']



def _stage_blender_material_as_havok(reference, mat, preset='METAL'):
    """Convert an existing Blender Material into a NEW real hknpMaterial record.

    The new record is appended to its source physics system's materials ITEM on
    export; the whole owning physics body's materialId is updated. Per-island
    material IDs are NOT implied by this operation.
    """
    if mat is None:raise ValueError('Select or create a Blender Material')
    if 'wot_havok_item' in mat:
        raise ValueError('Existing Havok material cannot be converted a second time; duplicate it in Blender first')
    if _src_property(reference,'data_item') is None:
        raise ValueError('Select an imported collision section')
    raw=_load_embedded_source(reference)
    data_item=int(_src_property(reference,'data_item'))
    matkey=map_collision_materials(raw)['bindings'].get(data_item)
    bodykey=map_collision_bodies(raw)['bindings'].get(data_item)
    if not matkey or not bodykey:
        raise ValueError('Cannot prove this collision body and original material binding')
    mi,el=matkey;bi,be=bodykey[:2]
    base=next((r['values'] for r in material_records(raw)
               if r['item']==mi and r['element']==el),None)
    if not base:raise ValueError('No readable hknpMaterial fields to clone')
    if mat.get('wot_havok_new_material_base_item') is not None:
        raise ValueError('This Blender Material is already staged for new Havok output')
    # Preserve every available source scalar. Auto-fill missing physics fields
    # from actual source material, not arbitrary fabricated defaults.
    for name,value in base.items():
        key=_native_field_key(name)
        if key not in mat:mat[key]=value
    vals=_preset_values(preset)
    if preset!='CUSTOM':
        for field in ('staticFriction','dynamicFriction'):
            mat[_native_field_key(field)]=vals['friction']
        mat[_native_field_key('restitution')]=vals['restitution']
    mat['wot_havok_virtual_material']=True
    mat['wot_havok_source_sha256']=_src_property(reference,'source_sha256')
    mat['wot_havok_import_group']=_src_property(reference,'import_group')
    mat['wot_havok_original_fields_json']=json.dumps(base,separators=(',',':'))
    mat['wot_havok_new_material_base_item']=int(mi)
    mat['wot_havok_new_material_base_element']=int(el)
    mat['wot_havok_new_material_body_item']=int(bi)
    mat['wot_havok_new_material_body_element']=int(be)
    mat['wot_havok_density_kg_m3']=vals['density']
    try:mat.bw_havok_material_preset=preset
    except (AttributeError,TypeError):pass
    # Keep Blender UI consistent with the Havok body-level binding.
    binds=map_collision_bodies(raw)['bindings']
    affected=0
    for ob in _same_source_objects(reference):
        link=binds.get(int(ob['wot_havok_data_item']))
        if link and tuple(link[:2])==(bi,be):
            _set_object_material(ob,mat)
            affected+=1
            for island in _islands(ob):_set_object_material(island,mat)
    return affected


class MATERIAL_OT_wot_havok_make_native(bpy.types.Operator):
    bl_idname='material.bw_havok_make_native'
    bl_label='Create Native Havok Material for Body'
    bl_description='Create a real hknpMaterial on export, for the whole Havok body (not only one section or island)'
    bl_options={'REGISTER','UNDO'}
    preset: EnumProperty(name='Starting Material',items=_MATERIAL_PRESET_ITEMS,default='METAL')

    def invoke(self,context,event):
        return context.window_manager.invoke_props_dialog(self,width=430)
    def draw(self,context):
        self.layout.prop(self,'preset')
        self.layout.label(text='Copies all remaining fields from the current Havok material',icon='INFO')
        self.layout.label(text='Affects ENTIRE physics body, including attached islands',icon='ERROR')
    def execute(self,context):
        ob=getattr(context,'object',None)
        mat=getattr(context,'material',None) or getattr(ob,'active_material',None)
        try:
            if ob is None or _src_property(ob,'data_item') is None:
                raise ValueError('Select an imported collision mesh')
            count=_stage_blender_material_as_havok(ob,mat,self.preset)
            self.report({'INFO'},'New Havok material staged for whole body (%d mesh sections). Export to write.'%count)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc)[:220]);return {'CANCELLED'}

class MATERIAL_PT_bw_havok_physics(bpy.types.Panel):
    bl_label='WoT Havok | Physical Material'
    bl_idname='MATERIAL_PT_bw_havok_physics'
    bl_space_type='PROPERTIES'
    bl_region_type='WINDOW'
    bl_context='material'

    @classmethod
    def poll(cls,context):
        mat=getattr(context,'material',None)
        if mat is None:
            obj=getattr(context,'object',None)
            mat=getattr(obj,'active_material',None) if obj else None
        ob=getattr(context,'object',None)
        if ob is not None and ob.get('wot_havok_normal_mesh'):return False
        if mat is not None and mat.get('wot_havok_normal_material'):return False
        return bool(mat and (('wot_havok_item' in mat or mat.get('wot_havok_virtual_material')) or
                    (ob is not None and _src_property(ob,'data_item') is not None)))

    def draw(self,context):
        mat=getattr(context,'material',None) or context.object.active_material
        layout=self.layout
        virtual=bool(mat.get('wot_havok_virtual_material'))
        if 'wot_havok_item' not in mat and (not virtual or 'wot_havok_new_material_base_item' not in mat):
            layout.label(text='This Blender material is not linked to Havok yet',icon='INFO')
            layout.operator('material.bw_havok_make_native',text='Create Native Havok Material',icon='ADD')
            layout.label(text='The new material will affect this entire physics body',icon='ERROR')
            return
        if virtual:
            layout.label(text='NEW Havok material: created on export (whole body)',icon='INFO')
        else:
            layout.label(text='Havok ITEM %s  |  element %s'%(mat['wot_havok_item'],mat['wot_havok_element']),icon='PHYSICS')
        layout.prop(mat,'bw_havok_material_preset',text='Starting Preset')
        layout.label(text='Contact Surface',icon='MATERIAL')
        main={'dynamicFriction','staticFriction','restitution','weldingTolerance'}
        for field,label in SURFACE_FIELDS:
            if field in main:
                key=_native_field_key(field)
                if key in mat:layout.prop(mat,'["%s"]'%key,text=label)
        layout.prop(context.scene,'bw_havok_show_material_advanced',text='Advanced Contact / Impulse / Trigger Settings')
        if context.scene.bw_havok_show_material_advanced:
            advanced=layout.box()
            for field,label in SURFACE_FIELDS:
                if field not in main:
                    key=_native_field_key(field)
                    if key in mat:advanced.prop(mat,'["%s"]'%key,text=label)
            advanced.label(text='Mass/gravity/motion are BODY settings, not material fields',icon='INFO')
        if virtual:
            if 'wot_havok_density_kg_m3' in mat:
                layout.prop(mat,'["wot_havok_density_kg_m3"]',text='Density (kg/m³) [editor only]')
            layout.label(text='Material ID created in Havok and assigned to the WHOLE body',icon='INFO')
        else:
            layout.label(text='Changes export to the existing Havok material ITEM.',icon='CHECKMARK')
            layout.label(text='All bodies sharing this material are affected.',icon='INFO')
        layout.label(text='Armor / decoration / collision filtering is NOT a material friction setting.',icon='INFO')
        layout.label(text='Material slots alone do not rewrite Havok primitive tags.',icon='ERROR')


def _src_property(ob, name, default=None):
    return ob.get('wot_havok_'+name, default)


def _point_int_attribute(mesh, name, values):
    a=mesh.attributes.new(name=name,type='INT',domain='POINT')
    for i,val in enumerate(values):
        a.data[i].value=int(val)


def _face_int_attribute(mesh, name, values):
    values=[int(v) for v in values]
    if len(values)!=len(mesh.polygons):raise ValueError('FACE attribute length mismatch: '+name)
    a=mesh.attributes.new(name=name,type='INT',domain='FACE')
    if hasattr(a.data,'foreach_set'):a.data.foreach_set('value',values)
    else:
        for i,val in enumerate(values):a.data[i].value=val


def _scene_obj(context, collection, entry, sourcepath, source_hash, mode, group_id, aliases, slots=None, inventory_text=None):
    di=entry['data_item'];el=entry['element'];si=entry['section']
    mesh=bpy.data.meshes.new('HK_ITEM%d_e%d_s%d' % (di,el,si))
    mesh.from_pydata(entry['vertices'], [], entry['faces'])
    mesh.update()
    n=len(mesh.vertices)
    _point_int_attribute(mesh,'wot_havok_origin_id',range(1,n+1))
    # These five source-identity columns can be read in Geometry Nodes through
    # Named Attribute. Only wot_havok_origin_id controls existing-vertex
    # tracking; the other columns are diagnostic and retained with the mesh.
    if slots is not None:
        slotmap={int(s['local']):s for s in slots}
        source_slots=[slotmap.get(int(v)) for v in entry['local_slots']]
        _point_int_attribute(mesh,'hk_local_slot',entry['local_slots'])
        _point_int_attribute(mesh,'hk_storage_kind',[1 if a and a['kind']=='shared' else 0 for a in source_slots])
        _point_int_attribute(mesh,'hk_storage_item',[a['ref_item'] if a else 0 for a in source_slots])
        _point_int_attribute(mesh,'hk_storage_index',[a['index'] if a else -1 for a in source_slots])
        for axis,label in enumerate('xyz'):
            _point_int_attribute(mesh,'hk_quantized_'+label,[a['q'][axis] if a else 0 for a in source_slots])
    # Imported primitive ordinals identify existing faces in the original
    # section. Topology-changing exporter may rewrite them; do not use these
    # values to direct binary edits.
    if len(entry.get('primitive_positions',[]))==len(mesh.polygons):
        _face_int_attribute(mesh,'hk_primitive_index',entry['primitive_positions'])
        _face_int_attribute(mesh,'hk_source_section',[entry['section']]*len(mesh.polygons))
    ob=bpy.data.objects.new('Collision Mesh %03d.%d | Section %02d'%(di,el,si), mesh)
    collection.objects.link(ob)
    if hasattr(ob,'vertex_groups') and slots is not None:
        try:
            by_local={int(s['local']):s['kind'] for s in slots}
            for display,kind in (('Havok | Shared Vertices','shared'),('Havok | Packed Vertices','packed')):
                vertices=[i for i,slot in enumerate(entry['local_slots']) if by_local.get(int(slot))==kind]
                if vertices:
                    group=ob.vertex_groups.new(name=display)
                    group.add(vertices,1.0,'REPLACE')
        except Exception as exc:
            print('[WoT Havok v0.24] vertex groups:',exc)
    ob['wot_havok_source_file'] = str(sourcepath)
    ob['wot_havok_graph_inventory_text'] = inventory_text or ''
    ob['wot_havok_fields_json']='[]'
    ob['wot_havok_stored_source_text'] = 'WOT_HK_BASE_'+source_hash[:40]
    ob['wot_havok_source_sha256'] = source_hash
    ob['wot_havok_import_group'] = group_id
    ob['wot_havok_aliases_json'] = json.dumps(aliases, separators=(',',':'))
    ob['wot_havok_data_item'] = di
    ob['wot_havok_element'] = el
    ob['wot_havok_section'] = si
    ob['wot_havok_section_count'] = entry['section_count']
    ob['wot_havok_slots_json'] = json.dumps(entry['local_slots'], separators=(',',':'))
    ob['wot_havok_edit_mode'] = mode
    ob['wot_havok_shared_slots'] = entry['shared_slots']
    ob['wot_havok_packed_slots'] = entry['packed_slots']
    ob['wot_havok_original_faces'] = len(entry['faces'])
    ob['wot_havok_notice'] = 'Geometry = Mesh; metadata = Mesh Attributes; physics = WoT Havok Properties. Unknown binary preserved.'
    return ob



# The .havok itself is preserved as compressed bytes in a Blender Text block.
# ITEM Empty objects represent its entire object/array inventory. Only verified
# scalar fields of supported types are mutable; unknown binary stays untouched.
def _add_item_edit_fields(ob, original, idx, element):
    import hashlib
    fields=graph_read_element(original,idx,element,include_readonly=True)
    previous=json.loads(ob.get('wot_havok_fields_json','[]'))
    existing={(r.get('item',int(ob.get('wot_havok_item_index',idx))),r['element'],r['path']) for r in previous}
    created=0
    for field in fields:
        if not field['editable'] or field['value'] is None:continue
        path=field['path']
        if (idx,element,path) in existing:continue
        digest=hashlib.blake2s(path.encode('utf-8'),digest_size=5).hexdigest()
        key='HKF_%d_%d_%s'%(idx,element,digest)
        value=field['value']
        # Blender IDProperties use a signed integer representation. Store
        # uint64 and out-of-range values as decimal strings, not truncated ints.
        if isinstance(value,int) and not isinstance(value,bool) and not -(1<<31)<=value<(1<<31):
            value=str(value)
        ob[key]=value
        previous.append({'key':key,'item':idx,'element':element,'path':path,'original':value})
        existing.add((idx,element,path));created+=1
    ob['wot_havok_fields_json']=json.dumps(previous,ensure_ascii=False,separators=(',',':'))
    ob['wot_havok_loaded_element']=element
    # Read-only values are displayed contextually in Properties, not as Empties.
    ro=[{'path':f['path'],'value':f['value']} for f in fields if not f['editable'] and f['value'] is not None]
    ob['wot_havok_readonly_json']=json.dumps({'item':idx,'element':element,'fields':ro[:64]},ensure_ascii=False)
    return created,fields


def _create_inventory(blob, source_hash):
    """Keep complete TYPE/ITEM catalog in Blender Text; no synthetic Outliner objects."""
    info=graph_catalog(blob)
    text_name='WOT_HK_INVENTORY_'+source_hash[:40]
    if hasattr(bpy.data,'texts'):
        txt=bpy.data.texts.get(text_name)
        if txt is None:
            txt=bpy.data.texts.new(text_name)
            txt.from_string(json.dumps(info,ensure_ascii=False,separators=(',',':')))
    return text_name,info


def _inventory_for(ob):
    name=ob.get('wot_havok_graph_inventory_text','') if ob is not None else ''
    txt=bpy.data.texts.get(name) if name and hasattr(bpy.data,'texts') else None
    if txt is None:return None
    try:return json.loads(txt.as_string())
    except Exception:return None


def _graph_category(name):
    if name=='hknpMaterial' or name.endswith('Material'):return 'MATERIAL'
    if 'MotionProperties' in name:return 'MOTION'
    if 'BodyCinfo' in name or 'Body' in name and ('Cinfo' in name or 'Motion' not in name):return 'BODY'
    if 'ShapeMassProperties' in name or 'ShapeProperties' in name:return 'BODY'
    if 'Constraint' in name or 'Joint' in name:return 'CONSTRAINT'
    if 'Shape' in name or 'Hull' in name:return 'SHAPE'
    return 'OTHER'


# Blender requires dynamic EnumProperty strings to stay alive; cache the tuples.
_enum_cache={}

def _item_selector_items(self,context):
    ob=getattr(context,'active_object',None)
    inv=_inventory_for(ob)
    cat=getattr(context.scene,'bw_havok_graph_category','OTHER')
    if inv is None:return [('NONE','No Havok file selected','')]
    search=str(getattr(context.scene,'bw_havok_record_search','')).strip().lower()
    editable_only=bool(getattr(context.scene,'bw_havok_editable_only',True))
    key=(inv.get('sha256'),cat,search,editable_only)
    if key not in _enum_cache:
        eligible=[it for it in inv['items']
                  if (cat in ('ALL','OTHER') or _graph_category(it['type'])==cat)
                  and (not editable_only or it.get('editable_type',False))
                  and (not search or search in it['type'].lower() or search in str(it['item']))]
        if cat=='OTHER' and not search:
            # Present genuinely unclassified records first in the legacy Raw
            # browser. Explicit searches still reach ALL ITEMs, including hidden
            # material, body/mass and shape types, without the 250-item cap
            # masking an earlier match.
            eligible.sort(key=lambda it:(_graph_category(it['type'])!='OTHER',it['item']))
        data=[(str(it['item']),'%s [%d] · ITEM %d'%(it['type'].split('::')[-1][:46],it['count'],it['item']),
               it['type']) for it in eligible[:250]]
        _enum_cache[key]=data or [('NONE','No matching records','Try Advanced/Raw or disable the editable-only filter')]
    return _enum_cache[key]


def _selected_item(context):
    inv=_inventory_for(context.active_object)
    if not inv:return None
    records=_item_selector_items(None,context)
    wanted=str(getattr(context.scene,'bw_havok_item_choice','NONE'))
    if wanted not in {x[0] for x in records}:wanted=records[0][0]
    if wanted=='NONE':return None
    return next((it for it in inv['items'] if it['item']==int(wanted)),None)


def _collect_graph_field_edits(anchor):
    out=[]
    src=_src_property(anchor,'source_sha256')
    group=_src_property(anchor,'import_group')
    for node in bpy.data.objects:
        if (_src_property(node,'source_sha256')!=src or
            not node.get('wot_havok_fields_json')):continue
        if _src_property(node,'import_group')!=group:continue
        for r in json.loads(node.get('wot_havok_fields_json','[]')):
            key=r['key']
            if key in node and node[key]!=r['original']:
                out.append({'item':int(r.get('item',node.get('wot_havok_item_index',0))),
                            'element':int(r['element']),'path':r['path'],'value':node[key]})
    return out


class OBJECT_OT_wot_havok_load_item_element(bpy.types.Operator):
    bl_idname='object.bw_havok_load_item_element'
    bl_label='Open Havok Data Fields'
    bl_description='Load selected Havok physics/shape fields into this Blender object properties, without creating Empties'
    bl_options={'REGISTER','UNDO'}
    def execute(self,context):
        node=context.active_object
        if node is None or not _src_property(node,'source_sha256'):
            self.report({'ERROR'},'Select a Havok collision mesh');return {'CANCELLED'}
        try:
            item=_selected_item(context)
            if item is None:raise ValueError('No Havok ITEM selected')
            element=context.scene.bw_havok_item_element
            if not 0<=element<int(item['count']):raise ValueError('Element outside ITEM count')
            original=_load_embedded_source(node)
            count,fields=_add_item_edit_fields(node,original,item['item'],element)
            self.report({'INFO'},'%s: %d editable properties exposed, %d fields total'%(
                item['type'],count,len(fields)))
            return {'FINISHED'}
        except Exception as e:
            traceback.print_exc();self.report({'ERROR'},str(e)[:220]);return {'CANCELLED'}


def _load_embedded_source(ob):
    source=Path(bpy.path.abspath(ob['wot_havok_source_file'])).resolve()
    digest=ob['wot_havok_source_sha256']
    raw=source.read_bytes() if source.is_file() else None
    if raw is not None and sha(raw)==digest:return raw
    name=ob.get('wot_havok_stored_source_text','')
    txt=bpy.data.texts.get(name) if name and hasattr(bpy.data,'texts') else None
    if txt is None:raise ValueError('Original Havok not found in file or .blend Text backup')
    marker='WOT_HAVOK_ZLIB_BASE64\n'
    body=txt.as_string()
    if not body.startswith(marker):raise ValueError('Embedded source text encoding invalid')
    raw=zlib.decompress(base64.b64decode(body[len(marker):]))
    if sha(raw)!=digest:raise ValueError('Embedded source hash mismatch')
    return raw

class IMPORT_OT_wot_havok_dynamic(bpy.types.Operator, ImportHelper):
    bl_idname = 'import_scene.bw_havok_internal'
    bl_label = 'WoT Havok Collision (.havok)'
    bl_options = {'UNDO'}
    filename_ext = '.havok'
    filter_glob: StringProperty(default='*.havok',options={'HIDDEN'})

    def execute(self,context):
        try:
            p=Path(self.filepath).resolve()
            b=p.read_bytes()
            data=extract_scene(b)
            # Keep a compressed snapshot inside .blend: VFS temporary source
            # paths may disappear after Blender restarts or temp cleanup.
            if hasattr(bpy.data,'texts'):
                text_name='WOT_HK_BASE_'+data['source_sha256'][:40]
                txt=bpy.data.texts.get(text_name)
                if txt is None:
                    txt=bpy.data.texts.new(text_name)
                    txt.from_string('WOT_HAVOK_ZLIB_BASE64\n'+base64.b64encode(zlib.compress(b,6)).decode('ascii'))
            group=bpy.data.collections.new('Havok Collision | '+p.stem)
            context.scene.collection.children.link(group)
            shape_supported={}
            for entry in data['objects']:
                key=(entry['data_item'],entry['element'])
                if key not in shape_supported:
                    try:
                        # The dynamic exporter is deliberately independent from the importer.
                        model=export_model(b,key[0],key[1],0)
                        shape_supported[key]=(len(entry['local_slots']) == len(model['packed_vertices_q']) and
                                              entry['local_slots']==list(range(len(model['packed_vertices_q']))))
                    except Exception:
                        shape_supported[key]=False
            made=[]
            import_group=uuid.uuid4().hex
            inventory_text,inventory=_create_inventory(b,data['source_sha256'])
            reader=MeshReader(b)
            mesh_map={(m['data_item'],m['element']):m for m in reader.meshes()}
            for entry in data['objects']:
                dynamic=(shape_supported[(entry['data_item'],entry['element'])]
                         and entry['section']==0 and entry['shared_slots']==0)
                srcmesh=mesh_map[(entry['data_item'], entry['element'])]
                aliases=[[int(sl['ref_item']),int(sl['index'])] for sl in reader.slots(srcmesh,entry['section'])]
                slotrecords=list(reader.slots(srcmesh,entry['section']))
                made.append(_scene_obj(context, group, entry, p, data['source_sha256'],
                                       'DYNAMIC' if dynamic else 'FIXED', import_group, aliases,
                                       slotrecords, inventory_text))
            native_mats,material_links=_load_native_materials(b,data['source_sha256'],import_group)
            material_bound=_bind_native_materials(made,native_mats,material_links)
            body_bound=_bind_native_body_properties(b,made)
            for ob in context.selected_objects:
                ob.select_set(False)
            _store_live_baselines(made)
            for ob in made:
                ob.select_set(True)
            if not made:
                # Geometryless files need one selectable file anchor, not a tree
                # of fake physics objects. All original data stays in Text.
                anchor=bpy.data.objects.new('Havok Source | '+p.stem,None)
                group.objects.link(anchor)
                anchor['wot_havok_source_file']=str(p)
                anchor['wot_havok_source_sha256']=data['source_sha256']
                anchor['wot_havok_import_group']=import_group
                anchor['wot_havok_stored_source_text']=text_name
                anchor['wot_havok_graph_inventory_text']=inventory_text
                anchor['wot_havok_graph_root']=True
                anchor['wot_havok_fields_json']='[]'
            context.view_layer.objects.active=made[0] if made else anchor
            report='Imported %d sections from %d meshes; %d unsupported sections' % (
                len(made),data['meshes_total'],len(data['errors'])) + '; %d native materials, %d sections bound; %d ITEM records retained'%(len(native_mats),material_bound,inventory['count'])
            self.report({'INFO'}, report)
            print('[WoT Havok v0.24]',report,'| source',p)
            if data['errors']:
                print('[WoT Havok] Opaque sections:',data['errors'][:30])
            return {'FINISHED'}
        except ValueError as ex:
            # Expected authoring limitations are user messages, not Python crashes.
            self.report({'ERROR'},str(ex)[:230]);return {'CANCELLED'}
        except Exception as ex:
            traceback.print_exc()
            self.report({'ERROR'},str(ex)[:230]);return {'CANCELLED'}


def _same_source_objects(ob):
    path=_src_property(ob,'source_file')
    sha256=_src_property(ob,'source_sha256')
    group=_src_property(ob,'import_group')
    return sorted((other for other in bpy.data.objects if other.type=='MESH'
                   and _src_property(other,'source_file')==path
                   and _src_property(other,'source_sha256')==sha256
                   and (group is None or _src_property(other,'import_group')==group)
                   and _src_property(other,'data_item') is not None),
                  key=lambda x:(int(_src_property(x,'data_item',0)),
                                int(_src_property(x,'element',0)),
                                int(_src_property(x,'section',0))))


def _islands(ob):
    target=(int(ob['wot_havok_data_item']),int(ob['wot_havok_element']),int(ob['wot_havok_section']))
    found=[]
    for other in bpy.data.objects:
        if other.type!='MESH' or other==ob:continue
        if _src_property(other,'source_file')!=_src_property(ob,'source_file'):continue
        if _src_property(other,'source_sha256')!=_src_property(ob,'source_sha256'):continue
        if _src_property(other,'import_group')!=_src_property(ob,'import_group'):continue
        raw=_src_property(other,'island_target_json')
        if not raw:continue
        try:ref=tuple(json.loads(raw))
        except Exception:continue
        if ref==target:found.append(other)
    return found


def _read_editable_geometry(ob, apply_modifiers=False, root_relative=False):
    """Read current BMesh/mesh, optionally in its Havok ARMATURE local space."""
    matrix=ob.matrix_world
    if root_relative:
        node=getattr(ob,'parent',None)
        while node is not None and not node.get('wot_havok_root'):
            node=getattr(node,'parent',None)
        if node is not None:
            matrix=node.matrix_world.inverted_safe() @ matrix
    # In Blender Edit Mode, ob.data vertices/polygons may not yet contain the
    # current BMesh state. Read live BMesh instead of exporting stale geometry.
    if ob.mode=='EDIT':
        if apply_modifiers and getattr(ob,'modifiers',None):
            raise ValueError('Finish Edit Mode before exporting evaluated Geometry Nodes/modifier output')
        import bmesh
        bm=bmesh.from_edit_mesh(ob.data)
        bm.verts.ensure_lookup_table();bm.verts.index_update()
        layer=bm.verts.layers.int.get('wot_havok_origin_id')
        if layer is None and _src_property(ob,'data_item') is not None:
            raise ValueError('Missing stable Havok vertex IDs in Edit Mode; reimport with v0.17')
        verts=[tuple(matrix @ v.co) for v in bm.verts]
        polys=[tuple(v.index for v in face.verts) for face in bm.faces]
        ids=[int(v[layer]) if layer is not None else 0 for v in bm.verts]
    else:
        evaluated=None
        srcmesh=ob.data
        if apply_modifiers and getattr(ob,'modifiers',None):
            depsgraph=bpy.context.evaluated_depsgraph_get()
            evaluated=ob.evaluated_get(depsgraph)
            srcmesh=evaluated.to_mesh(preserve_all_data_layers=True,depsgraph=depsgraph)
            if srcmesh is None:
                raise ValueError('Cannot evaluate this modifier stack to Mesh')
        try:
            verts=[tuple(matrix @ v.co) for v in srcmesh.vertices]
            polys=[tuple(int(i) for i in face.vertices) for face in srcmesh.polygons]
            attr=srcmesh.attributes.get('wot_havok_origin_id')
            if attr is None and _src_property(ob,'data_item') is not None:
                raise ValueError('Geometry Nodes/modifiers removed wot_havok_origin_id; preserve it using Named Attribute')
            ids=[int(attr.data[i].value) if i<len(attr.data) else 0 for i in range(len(verts))] if attr else [0]*len(verts)
        finally:
            if evaluated is not None:evaluated.to_mesh_clear()
    return verts,polys,ids


def _polygon_faces(polys, vertices, offset):
    # Blender N-gons are triangulated; original n-gons cannot live in a Havok
    # primitive which has only 3/4 vertex index slots.
    result=[]
    for poly in polys:
        ids=list(poly)
        if len(ids)<3:continue
        if len(ids)<=4:
            result.append(tuple(offset+i for i in ids));continue
        from mathutils import Vector
        from mathutils.geometry import tessellate_polygon
        triangles=tessellate_polygon([[Vector(vertices[i]) for i in ids]])
        # Avoid coordinate-based lookup: coincident vertices need unique IDs.
        # For triangulation, match by source Vector identity where available,
        # falling back to shortest local nearest point.
        for tri in triangles:
            available=list(ids);chosen=[]
            for vec in tri:
                pick=min(available,key=lambda k:sum((vertices[k][ax]-vec[ax])**2 for ax in range(3)))
                chosen.append(offset+pick);available.remove(pick)
            result.append(tuple(chosen))
    return result


def _snapshot(ob, apply_modifiers=False):
    if ob.type!='MESH':raise ValueError('Only MESH objects can be exported')
    vertices,polys,origids=_read_editable_geometry(ob,apply_modifiers,root_relative=True)
    # Blender Shift+D duplicates custom point attributes. A cloned vertex is
    # not another reference to the original Havok vertex: retain the first
    # source ID and classify subsequent copies as NEW (ID 0).
    seen_ids=set()
    for i,vid in enumerate(origids):
        if vid>0:
            if vid in seen_ids:origids[i]=0
            else:seen_ids.add(vid)
    faces=_polygon_faces(polys,vertices,0)
    for island in _islands(ob):
        shift=len(vertices)
        coords,ispolys,_=_read_editable_geometry(island,apply_modifiers,root_relative=True)
        newfaces=_polygon_faces(ispolys,coords,shift)
        if not coords or not newfaces:continue
        vertices.extend(coords);origids.extend([0]*len(coords));faces.extend(newfaces)
    # Canonicalise no-deletion case: Blender may reorder its vertices when
    # editing without logically changing the source mesh structure.
    original_n=len(json.loads(ob['wot_havok_slots_json']))
    keep=[(v-1,i) for i,v in enumerate(origids) if 1<=v<=original_n]
    if len(keep)==original_n and len({v for v,_ in keep})==original_n:
        order=[i for _,i in sorted(keep)]+[i for i,v in enumerate(origids) if v<=0]
        inverse={old:new for new,old in enumerate(order)}
        vertices=[vertices[i] for i in order];origids=[origids[i] for i in order]
        faces=[tuple(inverse[x] for x in f) for f in faces]
    return {'data_item':int(ob['wot_havok_data_item']),
            'element':int(ob['wot_havok_element']),
            'section':int(ob['wot_havok_section']),
            'local_slots':json.loads(ob['wot_havok_slots_json']),
            'vertex_orig_ids':origids,'vertices':vertices,'faces':faces}


def _attach_island(island, target):
    if island.type!='MESH' or island==target:raise ValueError('Target and island must be different mesh objects')
    if _src_property(target,'data_item') is None:raise ValueError('Active object must be imported Havok section')
    # A duplicated Havok section must become a distinct island, never duplicate
    # its source ITEM ID and silently cause overlapping binary updates.
    for prop in list(island.keys()):
        if prop.startswith('wot_havok_'):del island[prop]
    island['wot_havok_source_file']=target['wot_havok_source_file']
    island['wot_havok_source_sha256']=target['wot_havok_source_sha256']
    island['wot_havok_import_group']=target.get('wot_havok_import_group','')
    island['wot_havok_graph_inventory_text']=target.get('wot_havok_graph_inventory_text','')
    island['wot_havok_stored_source_text']=target.get('wot_havok_stored_source_text','')
    island['wot_havok_fields_json']='[]'
    island['wot_havok_island_target_json']=json.dumps([
        int(target['wot_havok_data_item']),int(target['wot_havok_element']),int(target['wot_havok_section'])])
    if getattr(target,'parent',None) is not None and target.parent.get('wot_havok_root'):
        world=island.matrix_world.copy()
        island.parent=target.parent
        island.matrix_world=world
    return island


# v0.21: Blender materials are the *only* place where users edit physical
# material properties. A new native material without an existing hknpMaterial
# A standalone Blender material becomes a new hknpMaterial only after explicit
# body binding. Density remains authoring-only; per-island independent shapes
# and material IDs are not serialized by this version.
def _material_is_havok_bound(mat, reference):
    return bool(mat is not None and 'wot_havok_item' in mat
        and mat.get('wot_havok_source_sha256')==_src_property(reference,'source_sha256')
        and mat.get('wot_havok_import_group')==_src_property(reference,'import_group'))


def _create_artist_material(reference, name, preset='METAL'):
    """Create a staged Material; exporter appends hknpMaterial and changes body ID."""
    mat=bpy.data.materials.new(name or 'Havok Collision Material')
    mat['wot_havok_virtual_material']=True
    mat['wot_havok_virtual_origin']='New native hknpMaterial on export; applies to the ENTIRE physics body'
    mat['wot_havok_source_sha256']=_src_property(reference,'source_sha256','')
    mat['wot_havok_import_group']=_src_property(reference,'import_group','')
    values=_preset_values(preset)
    mat['wot_havok_density_kg_m3']=values['density']
    # Reuse reflected defaults of the existing bound material.  All 60 bytes,
    # including non-editable fields, are cloned at export; only known scalars
    # are changed.  Blender stores the new reference as a staged body change.
    previous=getattr(reference,'active_material',None)
    if previous is None and getattr(reference,'data',None) is not None:
        materials=getattr(reference.data,'materials',[])
        if materials:previous=materials[0]
    if previous is None or 'wot_havok_item' not in previous:
        # Offline Blender/legacy scenes can still hold preview-only Materials.
        # They are not representable in the Havok output until reimported.
        mat[_native_field_key('dynamicFriction')]=values['friction']
        mat[_native_field_key('staticFriction')]=values['friction']
        mat[_native_field_key('restitution')]=values['restitution']
        return mat
    source=_load_embedded_source(reference)
    bindings=map_collision_bodies(source)['bindings']
    data_item=int(_src_property(reference,'data_item',0))
    if data_item not in bindings:
        raise ValueError('Havok body of selected mesh cannot be resolved. New material refused.')
    body_item,body_el,_,_=bindings[data_item]
    mat['wot_havok_new_material_base_item']=int(previous['wot_havok_item'])
    mat['wot_havok_new_material_base_element']=int(previous['wot_havok_element'])
    mat['wot_havok_new_material_body_item']=int(body_item)
    mat['wot_havok_new_material_body_element']=int(body_el)
    base=json.loads(previous.get('wot_havok_original_fields_json','{}'))
    mat['wot_havok_original_fields_json']=json.dumps(base,separators=(',',':'))
    for field,value in base.items():
        mat[_native_field_key(field)]=value
    mat[_native_field_key('dynamicFriction')]=values['friction']
    mat[_native_field_key('staticFriction')]=values['friction']
    mat[_native_field_key('restitution')]=values['restitution']
    try:
        mat.bw_havok_material_preset=preset
        mat.use_nodes=False
    except (AttributeError,TypeError):pass
    return mat


def _set_object_material(ob, mat):
    """Blender-native material selection: set a Material datablock and slot."""
    if mat is None:raise ValueError('Select a Blender physical material')
    slots=ob.data.materials
    if len(slots):
        slots[0]=mat
    else:
        slots.append(mat)
    try:ob.active_material=mat
    except (AttributeError,TypeError):pass
    # New islands are all assigned the first slot, not an implicit other material.
    for face in ob.data.polygons:
        try:face.material_index=0
        except (AttributeError,TypeError):pass
    return mat


def _island_material_export_issues(anchor):
    """Detect unsupported per-island material assignment before writing bytes.

    Every island still merges into a target section. The parent material is
    bound at the Havok body/shape level, not the island mesh's Blender slot.
    """
    by_section={}
    for ob in _same_source_objects(anchor):
        if _src_property(ob,'data_item') is not None:
            k=(int(_src_property(ob,'data_item')),int(_src_property(ob,'element',0)),
               int(_src_property(ob,'section',0)))
            by_section[k]=ob
    issues=[]
    # _same_source_objects intentionally excludes islands (they have no
    # data_item). Iterate Blender objects, but scope by exact source & group.
    for ob in bpy.data.objects:
        if getattr(ob,'type',None)!='MESH':continue
        if _src_property(ob,'source_file')!=_src_property(anchor,'source_file'):continue
        if _src_property(ob,'source_sha256')!=_src_property(anchor,'source_sha256'):continue
        if _src_property(ob,'import_group')!=_src_property(anchor,'import_group'):continue
        ref=ob.get('wot_havok_island_target_json')
        if not ref:continue
        try:ids=tuple(int(i) for i in json.loads(ref))
        except (ValueError,TypeError):continue
        parent=by_section.get(ids)
        if parent is None:continue
        parent_mat=getattr(parent,'active_material',None)
        island_mat=getattr(ob,'active_material',None)
        if island_mat is None:
            slots=getattr(ob.data,'materials',[])
            island_mat=slots[0] if slots else None
        if parent_mat is None:
            slots=getattr(parent.data,'materials',[])
            parent_mat=slots[0] if slots else None
        if island_mat is None or island_mat is parent_mat:continue
        issues.append((ob,parent,island_mat,parent_mat))
    return issues


def _validate_island_materials_for_export(anchor):
    issues=_island_material_export_issues(anchor)
    if issues:
        ob,parent,mat,expected=issues[0]
        raise ValueError('Island "%s" uses material "%s" but its Havok section "%s" '
            'uses "%s". Separate island material IDs are NOT yet serialized. '
            'Choose the parent material to export, or wait for independent '
            'shape/material binding support.'%(
                ob.name, mat.name, parent.name, expected.name if expected else '(unbound)'))
    return True


def _exportable_island_material_items(self, context):
    """Blender operators cannot own PointerProperty to ID datablocks.

    Return a Blender-native RNA Enum of real material datablock names instead.
    Never offer unrelated .blend materials / other source files as valid bindings.
    """
    target=getattr(context,'active_object',None) or getattr(context,'object',None)
    rows=[]
    if target is not None and hasattr(bpy.data,'materials'):
        for mat in bpy.data.materials:
            if _material_is_havok_bound(mat,target):
                rows.append((str(mat.name),str(mat.name),
                     'Existing hknpMaterial ITEM %s (this file)'%mat.get('wot_havok_item')))
    # Use enum cache to keep Python strings alive in Blender's dynamic callback.
    key=('island_exportable',_src_property(target,'source_sha256','') if target else '',
         _src_property(target,'import_group','') if target else '')
    _enum_cache[key]=rows or [('__NO_HAVOK_MATERIAL__',
             'No linked Havok material', 'Import a collision with its existing materials')]
    return _enum_cache[key]


def _find_exportable_island_material(target, material_key):
    if not material_key or material_key=='__NO_HAVOK_MATERIAL__':return None
    for mat in bpy.data.materials:
        if mat.name==material_key and _material_is_havok_bound(mat,target):
            return mat
    return None


class OBJECT_OT_wot_havok_new_island(bpy.types.Operator):
    bl_idname='object.bw_havok_add_island'
    bl_label='Add Havok Collision Island'
    bl_description='Add Blender mesh geometry to the active Havok section; select a Blender Material'
    bl_options={'REGISTER','UNDO'}
    island_name: StringProperty(name='Island Name',default='New Collision Island')
    material_key: EnumProperty(name='Physical Material',items=_exportable_island_material_items,
                 description='Existing Havok material from this imported file; datablock selected by name')
    create_material: BoolProperty(name='Create NEW Havok Material (whole body)',default=False,
                      description='Clone current Havok material, write new hknpMaterial element and assign it to the entire linked Havok body')
    new_material_name: StringProperty(name='New Material Name',default='Collision Material')
    new_material_preset: EnumProperty(name='Starting Preset',items=_MATERIAL_PRESET_ITEMS,default='METAL')
    def invoke(self,context,event):
        target=context.active_object
        if target is not None:
            try:
                if target.active_material is not None:
                    self.material_key=target.active_material.name
            except (AttributeError,TypeError,ValueError):pass
        return context.window_manager.invoke_props_dialog(self,width=460)
    def draw(self,context):
        layout=self.layout
        layout.prop(self,'island_name')
        layout.prop(self,'create_material')
        if self.create_material:
            layout.prop(self,'new_material_name')
            layout.prop(self,'new_material_preset',text='Material Preset')
            layout.label(text='Edit friction / bounce in Blender Material Properties',icon='MATERIAL')
            layout.label(text='New Havok material on export, applied to WHOLE body',icon='INFO')
        else:
            layout.prop(self,'material_key',text='Havok Material')
            layout.label(text='Only parent section material can export this island',icon='INFO')
        layout.label(text='Island adds geometry to an existing collision section',icon='MESH_DATA')
        layout.label(text='Collision filtering / armor role belongs to body & shape data',icon='INFO')
    def execute(self,context):
        target=context.active_object
        if target is None or _src_property(target,'data_item') is None:
            self.report({'ERROR'},'Select an imported Havok section')
            return {'CANCELLED'}
        if getattr(self,'create_material',False):
            try:mat=_create_artist_material(target,
                       getattr(self,'new_material_name','Collision Material'),
                       getattr(self,'new_material_preset','METAL'))
            except (ValueError,KeyError) as exc:
                self.report({'ERROR'},str(exc)[:220]);return {'CANCELLED'}
        else:
            mat=_find_exportable_island_material(target,getattr(self,'material_key',''))
            if mat is None:
                mat=getattr(target,'active_material',None)
            if mat is None or not _material_is_havok_bound(mat,target):
                self.report({'ERROR'},'No valid linked Havok Material. Import the source file again to rebuild bindings.')
                return {'CANCELLED'}
            parent_mat=getattr(target,'active_material',None)
            if parent_mat is not None and mat is not parent_mat:
                self.report({'ERROR'},'This island merges into its parent section; select the parent material to export. Independent material bindings are not implemented.')
                return {'CANCELLED'}
        mesh=bpy.data.meshes.new('Havok island geometry')
        mesh.from_pydata([(0,0,0),(.1,0,0),(0,.1,0),(0,0,.1)],[],
                         [(0,2,1),(0,1,3),(1,2,3),(2,0,3)])
        mesh.update()
        island=bpy.data.objects.new(getattr(self,'island_name','New Collision Island') or 'New Collision Island',mesh)
        collection=target.users_collection[0] if getattr(target,'users_collection',None) else context.scene.collection
        collection.objects.link(island)
        island.matrix_world=target.matrix_world.copy()
        _attach_island(island,target)
        _set_object_material(island,mat)
        # v0.20 authoring settings remain only as legacy metadata; do not
        # fabricate a second material record from preset/density inputs.
        island['wot_havok_island_material_source']='NEW_HAVOK_BODY' if getattr(self,'create_material',False) else 'EXISTING_HAVOK'
        if getattr(self,'create_material',False):
            # There is no per-island independent shape yet. Apply the material
            # consistently to every Blender section belonging to the same body.
            bb=(int(mat['wot_havok_new_material_body_item']),int(mat['wot_havok_new_material_body_element']))
            binding=map_collision_bodies(_load_embedded_source(target))['bindings']
            for other in _same_source_objects(target):
                ref=binding.get(int(other['wot_havok_data_item']))
                if ref and tuple(ref[:2])==bb:
                    _set_object_material(other,mat)
            self.report({'WARNING'},'New Havok material will be created on export for the ENTIRE body (not just island)')
        else:
            self.report({'INFO'},'Island created with existing Havok material')
        for obj in context.selected_objects:obj.select_set(False)
        island.select_set(True);context.view_layer.objects.active=island
        return {'FINISHED'}


class OBJECT_OT_wot_havok_create_island_material(bpy.types.Operator):
    bl_idname='object.bw_havok_create_island_material'
    bl_label='New Havok Material for This Body'
    bl_description='Create a new Havok material by cloning a source material; applies to the entire physics body'
    bl_options={'REGISTER','UNDO'}
    material_name: StringProperty(name='Name',default='Collision Material')
    preset: EnumProperty(name='Starting Values',items=_MATERIAL_PRESET_ITEMS,default='METAL')
    def invoke(self,context,event):
        return context.window_manager.invoke_props_dialog(self,width=370)
    def draw(self,context):
        self.layout.prop(self,'material_name')
        self.layout.prop(self,'preset')
        self.layout.label(text='Friction / bounce editable in Material Properties',icon='MATERIAL')
        self.layout.label(text='New Havok material will apply to the WHOLE body',icon='INFO')
    def execute(self,context):
        ob=context.object
        if ob is None or ob.type!='MESH' or not ob.get('wot_havok_island_target_json'):
            self.report({'ERROR'},'Select a Havok geometry island')
            return {'CANCELLED'}
        ids=tuple(json.loads(ob['wot_havok_island_target_json']))
        target=next((m for m in bpy.data.objects if m.type=='MESH' and
            tuple(_src_property(m,key) for key in ('data_item','element','section'))==ids and
            _src_property(m,'import_group')==_src_property(ob,'import_group')),None)
        if target is None:
            self.report({'ERROR'},'Parent Havok mesh not found');return {'CANCELLED'}
        try:mat=_create_artist_material(target,self.material_name,self.preset)
        except (ValueError,KeyError) as exc:
            self.report({'ERROR'},str(exc)[:220]);return {'CANCELLED'}
        _set_object_material(ob,mat)
        binding=map_collision_bodies(_load_embedded_source(target))['bindings']
        body=(int(mat['wot_havok_new_material_body_item']),int(mat['wot_havok_new_material_body_element']))
        for other in _same_source_objects(target):
            ref=binding.get(int(other['wot_havok_data_item']))
            if ref and tuple(ref[:2])==body:_set_object_material(other,mat)
        ob['wot_havok_island_material_source']='NEW_HAVOK_BODY'
        self.report({'WARNING'},'New Havok material will apply to the WHOLE collision body')
        return {'FINISHED'}


class OBJECT_OT_wot_havok_restore_parent_material(bpy.types.Operator):
    bl_idname='object.bw_havok_restore_parent_material'
    bl_label='Restore Exportable Havok Material'
    bl_description='Restore the parent Havok material on the island so its geometry can be exported'
    bl_options={'REGISTER','UNDO'}

    @classmethod
    def poll(cls,context):
        ob=getattr(context,'object',None)
        return bool(ob and getattr(ob,'type',None)=='MESH'
                    and ob.get('wot_havok_island_target_json'))

    def execute(self,context):
        island=context.object
        key=island.get('wot_havok_island_target_json')
        try:
            ids=tuple(int(x) for x in json.loads(key))
        except (TypeError,ValueError):
            self.report({'ERROR'},'Invalid Havok island target');return {'CANCELLED'}
        parent=None
        for ob in _same_source_objects(island):
            if (_src_property(ob,'data_item') is not None and
                (int(_src_property(ob,'data_item')),int(_src_property(ob,'element',0)),
                 int(_src_property(ob,'section',0)))==ids):
                parent=ob;break
        if parent is None:
            self.report({'ERROR'},'Parent Havok section not present in scene');return {'CANCELLED'}
        mat=getattr(parent,'active_material',None)
        if mat is None and len(getattr(parent.data,'materials',[])):
            mat=parent.data.materials[0]
        if mat is None or not _material_is_havok_bound(mat,parent):
            self.report({'ERROR'},'Parent has no valid source Havok material');return {'CANCELLED'}
        _set_object_material(island,mat)
        island['wot_havok_island_material_source']='EXISTING_HAVOK'
        self.report({'INFO'},'Island now uses parent Havok material; independent material customization not exported')
        return {'FINISHED'}


class OBJECT_OT_wot_havok_attach_islands(bpy.types.Operator):
    bl_idname='object.bw_havok_attach_islands'
    bl_label='Attach Selected Meshes as Collision Islands'
    bl_description='Attach selected Blender mesh objects to active Havok section for merged export'
    bl_options={'REGISTER','UNDO'}
    def execute(self,context):
        target=context.active_object
        if target is None or _src_property(target,'data_item') is None:
            self.report({'ERROR'},'Active object must be an imported Havok section')
            return {'CANCELLED'}
        selected=[x for x in context.selected_objects if x.type=='MESH' and x!=target]
        if not selected:
            self.report({'ERROR'},'Also select one or more mesh objects to attach')
            return {'CANCELLED'}
        for island in selected:
            _attach_island(island,target)
            try:
                if len(target.data.materials) and not len(island.data.materials):
                    island.data.materials.append(target.data.materials[0])
            except AttributeError:pass
            _write_island_settings(island)
        self.report({'INFO'},'Attached %d meshes. Export their target Havok section.'%len(selected))
        return {'FINISHED'}


def _export_dynamic(blob, ob):
    """Backwards compatible stage10, only independent packed-only one-section meshes."""
    from collections import defaultdict, deque
    from .havok_stage4_mesh import vertex_packed
    from .havok_stage6_codec import pack_packed
    di=int(ob['wot_havok_data_item']);el=int(ob['wot_havok_element'])
    rd=MeshReader(blob)
    doc=export_model(blob,di,el,0)
    m=next(m for m in rd.meshes() if m['data_item']==di and m['element']==el)
    codec=m['sections'][0]['codecParms']
    # Rebuild packed quantization instead of constraining Blender coordinates
    # to the old 11/11/10 section codec.
    from .havok_stage11_requant import _make_packed_codec, _to_packed, _pad_box
    desired=[]
    for v in ob.data.vertices:
        co=ob.matrix_world@v.co
        p=(float(co.x),float(co.z),float(co.y))
        if not all(__import__('math').isfinite(a) for a in p):
            raise ValueError('Non-finite Blender vertex')
        desired.append(p)
    codec=_make_packed_codec(desired)
    from .havok_stage6_codec import unpack_packed
    coords=[list(unpack_packed(_to_packed(p,codec))) for p in desired]
    olddomain=m['domain']
    domain,_expanded=_pad_box((olddomain['min'][:3],olddomain['max'][:3]),desired,0.01)
    # For the only section, both the mesh and section root domains must cover
    # all new geometry, and the Codec5 root leaf must be re-encoded.
    domain=([float(v) for v in domain[0]],[float(v) for v in domain[1]])
    prim=[]
    for poly in ob.data.polygons:
        vs=[int(x) for x in poly.vertices]
        vs=vs[:1]+vs[:0:-1]
        if len(vs)==3:vs.append(vs[-1])
        if len(vs)!=4:raise ValueError('Only triangles and quads supported')
        prim.append(vs)
    # Preserve interior flags for exactly matching primitive quadruples.
    owners=[]
    for it in rd.items[1:]:
        if it['type']=='hknpCompressedMeshShape':
            for si,v in enumerate(rd.read(it['index'])):
                if v.get('data',{}).get('item_ref')==di:owners.append(v)
    if len(owners)!=1:raise ValueError('Ambiguous compressed shape owner')
    bf=owners[0]['triangleIsInterior'];it=rd.item(bf['words']['item_ref'])
    bits=int.from_bytes(blob[it['data_offset_absolute']:it['data_offset_absolute']+it['count']*4],'little')
    lookup=defaultdict(deque);pos=0
    for old in doc['primitives']:
        n=1 if old[2]==old[3] else 2
        lookup[tuple(old)].append([(bits>>(pos+i))&1 for i in range(n)])
        pos+=n
    interior=[]
    for cur in prim:
        existing=lookup.get(tuple(cur))
        if existing:interior.extend(existing.popleft())
        else:interior.extend([0]*(1 if cur[2]==cur[3] else 2))
    doc['packed_vertices_q']=coords
    doc['codec_parms']=codec
    doc['mesh_domain']=domain
    doc['section_domain']=domain
    doc['primitives']=prim
    doc['triangle_interior_bits']=interior
    return grow_mesh(blob,doc)


def export_source(ob, filepath, all_sections=True, backup_on_overwrite=True, apply_modifiers=False):
    if ob is not None and ob.type=='ARMATURE' and ob.get('wot_havok_root'):
        if ob.get('wot_havok_simple_import'):
            raise ValueError('Simple Import is not exportable; import normally to edit collision')
        children=[x for x in ob.children if x.type=='MESH' and _src_property(x,'data_item') is not None]
        if not children:
            raise ValueError('Havok armature has no editable mesh sections')
        ob=children[0]
    if ob is None or not _src_property(ob,'source_file'):
        raise ValueError('Select an imported WoT Havok mesh or Havok armature')
    graph_anchor=ob if bool(ob.get('wot_havok_data_node') or ob.get('wot_havok_graph_root')) else None
    graph_only=False
    if graph_anchor is not None:
        matched=[m for m in bpy.data.objects if m.type=='MESH' and
                 _src_property(m,'data_item') is not None and
                 _src_property(m,'source_sha256')==_src_property(graph_anchor,'source_sha256') and
                 _src_property(m,'import_group')==_src_property(graph_anchor,'import_group')]
        if matched:ob=matched[0]
        else:ob=graph_anchor;graph_only=True
    elif ob.type!='MESH':
        raise ValueError('Selected object is not an imported Havok geometry or ITEM')
    if not graph_only and _src_property(ob,'data_item') is None:
        target_ref=ob.get('wot_havok_island_target_json')
        if target_ref:
            ids=tuple(json.loads(target_ref))
            original_section=next((candidate for candidate in bpy.data.objects
               if candidate.type=='MESH' and _src_property(candidate,'data_item') is not None
               and (_src_property(candidate,'data_item'),_src_property(candidate,'element'),_src_property(candidate,'section'))==ids
               and _src_property(candidate,'source_sha256')==_src_property(ob,'source_sha256')
               and _src_property(candidate,'source_file')==_src_property(ob,'source_file')),None)
            if original_section is not None:ob=original_section
        if _src_property(ob,'data_item') is None:
            raise ValueError('Original imported Havok section is missing; cannot place island in file')
    if not graph_only:
        _validate_island_materials_for_export(ob)
    source=Path(bpy.path.abspath(ob['wot_havok_source_file'])).resolve()
    output=Path(filepath).resolve()
    original=source.read_bytes() if source.is_file() else None
    digest=ob['wot_havok_source_sha256']
    if original is None or sha(original)!=digest:
        stored=ob.get('wot_havok_stored_source_text','')
        txt=bpy.data.texts.get(stored) if stored and hasattr(bpy.data,'texts') else None
        if txt is None:
            raise ValueError('Havok source file is missing/changed and no embedded original exists; reimport')
        body=txt.as_string()
        marker='WOT_HAVOK_ZLIB_BASE64\n'
        if not body.startswith(marker):raise ValueError('Stored Havok backup has unexpected encoding')
        original=zlib.decompress(base64.b64decode(body[len(marker):]))
        if sha(original)!=digest:raise ValueError('Stored Havok backup hash mismatch')
    if graph_only:
        candidate=original
        manifest={'engine':'full_graph_scalar_only','edited_sections':0}
    else:
        objs=_same_source_objects(ob) if all_sections else [ob]
        snaps=[_snapshot(x,apply_modifiers=apply_modifiers) for x in objs]
        shared_stats=reconcile(original,snaps)
        candidate,manifest=batch_export(original,snaps)
        manifest['shared_identity']=shared_stats
        manifest['engine']='stage13_batch_multi_resize_and_islands'
    scalar_edits=_collect_graph_field_edits(ob)
    native_edits=_collect_native_material_edits(ob)
    body_edits=_collect_native_body_edits(ob)
    # Do not quietly overwrite the same scalar from two Blender editors.
    planned={(e['item'],e['element'],e['path']):e['value'] for e in scalar_edits}
    for e in native_edits+body_edits:
        ident=(e['item'],e['element'],e['path'])
        if ident in planned and planned[ident]!=e['value']:
            raise ValueError('Havok field edited inconsistently in multiple Blender panels: %s'%str(ident))
        if ident not in planned:scalar_edits.append(e)
    candidate,scalar_manifest=patch_scalars(candidate,scalar_edits)
    new_material_specs=_collect_new_native_materials(ob)
    if new_material_specs:
        candidate,native_material_report=append_native_materials(candidate,new_material_specs)
        manifest['created_native_materials']=native_material_report
    manifest['native_blender_material_edits']=len(native_edits)
    manifest['native_body_motion_edits']=len(body_edits)
    manifest['item_graph_scalars']=scalar_manifest
    manifest['source_size']=len(original)
    manifest['result_size']=len(candidate)
    manifest['result_sha256']=sha(candidate)
    output.parent.mkdir(parents=True,exist_ok=True)
    # Write a temporary file before any replacement; never half-write a Havok.
    import os, shutil, tempfile
    fd,tempname=tempfile.mkstemp(prefix='.havok_export_',suffix='.tmp',dir=str(output.parent))
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(candidate);stream.flush();os.fsync(stream.fileno())
        if output==source and output.exists():
            if not backup_on_overwrite:raise ValueError('Enable backup to overwrite imported source')
            backup=Path(str(source)+'.bak')
            if backup.exists():
                # Never destroy the only pristine source backup.
                backup=Path(str(source)+'.'+sha(original)[:12]+'.bak')
            if not backup.exists():shutil.copy2(source,backup)
            manifest['backup_file']=str(backup)
        os.replace(tempname,str(output))
    finally:
        if os.path.exists(tempname):os.unlink(tempname)
    Path(str(output)+'.manifest.json').write_text(json.dumps(manifest,indent=2,ensure_ascii=False),encoding='utf-8')
    return manifest


class EXPORT_OT_wot_havok_dynamic(bpy.types.Operator, ExportHelper):
    bl_idname='export_scene.bw_havok_internal'
    bl_label='WoT Havok Edited Collision (.havok)'
    filename_ext='.havok'
    filter_glob: StringProperty(default='*.havok',options={'HIDDEN'})
    export_all_imported: BoolProperty(name='Export all modified sections from this source',default=True)
    backup_on_overwrite: BoolProperty(name='Backup original when overwriting',default=True)
    apply_modifiers: BoolProperty(name='Export evaluated Geometry Nodes and modifiers',default=False,
        description='Use evaluated mesh; Named Attribute wot_havok_origin_id MUST survive the modifier stack')

    def execute(self,context):
        try:
            result=export_source(context.active_object,self.filepath,self.export_all_imported,self.backup_on_overwrite,self.apply_modifiers)
            self.report({'INFO'},'Exported Havok using '+result.get('engine','unknown')+'. NOT in-game verified')
            return {'FINISHED'}
        except Exception as ex:
            traceback.print_exc()
            self.report({'ERROR'},str(ex)[:230]);return {'CANCELLED'}


class OBJECT_OT_wot_havok_sync_shared(bpy.types.Operator):
    bl_idname='object.bw_havok_sync_shared'
    bl_label='Synchronize Shared Vertices'
    bl_description='Copy selected active section shared vertex positions to all imported linked sections (uses physical ITEM identity)'
    bl_options={'REGISTER','UNDO'}

    def execute(self,context):
        import bmesh
        from mathutils import Vector
        active=context.active_object
        if active is None or _src_property(active,'data_item') is None:
            self.report({'ERROR'},'Select an imported Havok section');return {'CANCELLED'}
        group=_same_source_objects(active)
        def read_entries(ob):
            aliases=json.loads(ob.get('wot_havok_aliases_json','[]'))
            if ob.mode=='EDIT':
                bm=bmesh.from_edit_mesh(ob.data)
                bm.verts.ensure_lookup_table();bm.verts.index_update()
                layer=bm.verts.layers.int.get('wot_havok_origin_id')
                if layer is None:raise ValueError('Stable vertex ID layer missing')
                return [(tuple(aliases[v[layer]-1]),v, bool(v.select))
                        for v in bm.verts if 0<v[layer]<=len(aliases)]
            attr=ob.data.attributes.get('wot_havok_origin_id')
            if attr is None:raise ValueError('Stable vertex ID layer missing')
            return [(tuple(aliases[attr.data[i].value-1]),v, bool(v.select))
                    for i,v in enumerate(ob.data.vertices)
                    if 0<attr.data[i].value<=len(aliases)]
        try:
            sources={}
            for alias,v,sel in read_entries(active):
                if sel:
                    sources[alias]=tuple(active.matrix_world @ v.co)
            if not sources:
                self.report({'WARNING'},'Select shared vertices on the active section');return {'CANCELLED'}
            changes=0
            for other in group:
                if other==active:continue
                entries=read_entries(other)
                matrix=other.matrix_world.inverted_safe()
                for alias,v,_ in entries:
                    desired=sources.get(alias)
                    if desired is None:continue
                    v.co=matrix @ Vector(desired)
                    changes+=1
                if other.mode=='EDIT' and changes:
                    bmesh.update_edit_mesh(other.data,loop_triangles=False,destructive=False)
                else:
                    other.data.update()
            self.report({'INFO'},'Synchronized %d shared vertex occurrences'%changes)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc)[:220]);return {'CANCELLED'}


class OBJECT_OT_wot_havok_shared_deletes(bpy.types.Operator):
    bl_idname='object.bw_havok_propagate_shared_deletes'
    bl_label='Propagate Shared Vertex Deletions'
    bl_description='Delete matching physical shared vertices in other imported sections after deleting from the active section'
    bl_options={'REGISTER','UNDO'}
    def execute(self,context):
        import bmesh
        active=context.active_object
        if active is None or _src_property(active,'data_item') is None:
            self.report({'ERROR'},'Select imported section where a shared vertex was deleted');return {'CANCELLED'}
        try:
            aliases=json.loads(active.get('wot_havok_aliases_json','[]'))
            _,_,ids=_read_editable_geometry(active)
            existing={i for i in ids if i>0}
            missing={tuple(a) for i,a in enumerate(aliases,1) if i not in existing}
            group=_same_source_objects(active)
            victims=[]
            for other in group:
                if other==active:continue
                own=json.loads(other.get('wot_havok_aliases_json','[]'))
                if not set(map(tuple,own)).intersection(missing):continue
                if other.mode=='EDIT':
                    bm=bmesh.from_edit_mesh(other.data)
                    layer=bm.verts.layers.int.get('wot_havok_origin_id')
                    if layer is None:raise ValueError('Missing original vertex IDs')
                    to_remove=[v for v in bm.verts if 0<v[layer]<=len(own)
                               and tuple(own[v[layer]-1]) in missing]
                    remaining=[f for f in bm.faces if not any(v in to_remove for v in f.verts)]
                else:
                    bm=bmesh.new();bm.from_mesh(other.data)
                    layer=bm.verts.layers.int.get('wot_havok_origin_id')
                    if layer is None:bm.free();raise ValueError('Missing original vertex IDs')
                    to_remove=[v for v in bm.verts if 0<v[layer]<=len(own)
                               and tuple(own[v[layer]-1]) in missing]
                    remaining=[f for f in bm.faces if not any(v in to_remove for v in f.verts)]
                if to_remove and not remaining:
                    if other.mode!='EDIT':bm.free()
                    raise ValueError('Deletion would empty an entire Havok section: '+other.name)
                victims.append((other,bm,to_remove))
            n=0
            for other,bm,vertices in victims:
                if vertices:
                    n+=len(vertices)
                    bmesh.ops.delete(bm,geom=vertices,context='VERTS')
                    if other.mode=='EDIT':bmesh.update_edit_mesh(other.data,loop_triangles=False,destructive=True)
                    else:bm.to_mesh(other.data);other.data.update()
                if other.mode!='EDIT':bm.free()
            self.report({'INFO'},'Removed %d linked vertex occurrences from other sections'%n)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc)[:220]);return {'CANCELLED'}


# Lightweight, deferred Edit Mode synchronizer. Blender cannot let two distinct
# Mesh objects literally share a BMVert; aliases below refer to the SAME Havok
# ITEM array entry. Live moves are projected into each linked Blender object,
# while topology deletion remains an explicit, undoable operation or is
# reconciled on export. Geometry mutation NEVER runs inside depsgraph handler.
_live_shared_cache={}
_live_pending=False
_live_running=False

def _key_for_blender_object(ob):
    try:return ob.as_pointer()
    except Exception:return id(ob)


def _shared_positions(ob):
    try:
        coords,_,ids=_read_editable_geometry(ob)
        aliases=json.loads(ob.get('wot_havok_aliases_json','[]'))
        result={};seen=set()
        for co,vid in zip(coords,ids):
            if 0<vid<=len(aliases) and vid not in seen:
                seen.add(vid);result[tuple(aliases[vid-1])]=tuple(float(x) for x in co)
        return result
    except Exception:return {}


def _store_live_baselines(objects):
    for ob in objects:
        group=ob.get('wot_havok_import_group')
        for alias,pt in _shared_positions(ob).items():
            _live_shared_cache[(group,_key_for_blender_object(ob),alias)]=pt


def _apply_shared_world_point(ob,alias,pt):
    from mathutils import Vector
    matrix=ob.matrix_world.inverted_safe()
    local=matrix @ Vector(pt)
    aliases=json.loads(ob.get('wot_havok_aliases_json','[]'))
    if ob.mode=='EDIT':
        import bmesh
        bm=bmesh.from_edit_mesh(ob.data)
        layer=bm.verts.layers.int.get('wot_havok_origin_id')
        if layer is None:return 0
        changed=0;seen=set()
        for v in bm.verts:
            vid=int(v[layer])
            if 0<vid<=len(aliases) and vid not in seen:
                seen.add(vid)
                if tuple(aliases[vid-1])==alias:
                    v.co=local;changed+=1
        if changed:bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)
        return changed
    attr=ob.data.attributes.get('wot_havok_origin_id')
    if attr is None:return 0
    changed=0;seen=set()
    for i,v in enumerate(ob.data.vertices):
        vid=int(attr.data[i].value)
        if 0<vid<=len(aliases) and vid not in seen:
            seen.add(vid)
            if tuple(aliases[vid-1])==alias:
                v.co=local;changed+=1
    if changed:ob.data.update()
    return changed


def _live_shared_tick():
    global _live_pending,_live_running
    _live_pending=False
    if _live_running:return None
    try:
        scene=bpy.context.scene
        if scene is None or not bool(getattr(scene,'bw_havok_live_shared',True)):return None
        ob=bpy.context.view_layer.objects.active
        if ob is None or ob.type!='MESH' or _src_property(ob,'data_item') is None:return None
        group=ob.get('wot_havok_import_group')
        if not group:return None
        cohort=_same_source_objects(ob)
        if len(cohort)<2:return None
        # Only aliases truly reused among imported sections are propagated.
        aliases_by_object={target:set(_shared_positions(target)) for target in cohort}
        shared=set()
        for target,aliases in aliases_by_object.items():
            if target!=ob:shared.update(aliases)
        changed=[]
        for alias,pt in _shared_positions(ob).items():
            ck=(group,_key_for_blender_object(ob),alias)
            before=_live_shared_cache.get(ck,pt)
            if alias in shared and any(abs(pt[k]-before[k])>1e-6 for k in range(3)):
                changed.append((alias,pt))
            _live_shared_cache[ck]=pt
        if changed:
            _live_running=True
            for target in cohort:
                if target==ob:continue
                for alias,pt in changed:
                    if alias in aliases_by_object[target]:
                        _apply_shared_world_point(target,alias,pt)
                        _live_shared_cache[(group,_key_for_blender_object(target),alias)]=pt
    except Exception as exc:
        print('[WoT Havok v0.24] Shared live sync:',str(exc))
    finally:
        _live_running=False
    return None


@persistent
def _on_havok_depsgraph_update(scene,depsgraph):
    global _live_pending
    if _live_pending or _live_running:return
    try:
        ob=bpy.context.view_layer.objects.active
        if ob is None or _src_property(ob,'data_item') is None:return
        if not getattr(scene,'bw_havok_live_shared',True):return
        # Filter unrelated dependency updates (other WoT addons can be noisy).
        if not any(getattr(update,'id',None)==ob or
                   getattr(update,'id',None)==ob.data
                   for update in depsgraph.updates):return
        _live_pending=True
        bpy.app.timers.register(_live_shared_tick,first_interval=0.08)
    except Exception:
        _live_pending=False



class OBJECT_PT_bw_havok_data(bpy.types.Panel):
    bl_label='WoT Havok | Advanced ITEM Data'
    bl_idname='OBJECT_PT_bw_havok_data'
    bl_space_type='PROPERTIES'
    bl_region_type='WINDOW'
    bl_context='object'
    bl_options={'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls,context):
        ob=context.object
        return ob is not None and not ob.get('wot_havok_normal_mesh') and bool(ob.get('wot_havok_graph_inventory_text'))

    def draw(self,context):
        ob=context.object;layout=self.layout
        inv=_inventory_for(ob)
        if inv is None:
            layout.label(text='Havok inventory not available',icon='ERROR');return
        layout.label(text='%d ITEM records preserved; raw editor is optional'%inv['count'],icon='FILE')
        layout.label(text='Materials: Material Properties | Shapes: Mesh Edit Mode',icon='INFO')
        layout.label(text='Bodies / mass still preserved; browse through Advanced / Raw')
        layout.prop(context.scene,'bw_havok_record_search',text='',icon='VIEWZOOM')
        layout.prop(context.scene,'bw_havok_editable_only',text='Only editable data types')
        layout.prop(context.scene,'bw_havok_graph_category',text='Data group')
        layout.prop(context.scene,'bw_havok_item_choice',text='Record (up to 250 matches)')
        item=_selected_item(context)
        if item is None:return
        layout.label(text=item['type'][:60])
        layout.label(text='%d element(s) | ITEM %d'%(item['count'],item['item']))
        layout.prop(context.scene,'bw_havok_item_element',text='Element')
        layout.operator('object.bw_havok_load_item_element',text='Show / Edit Fields',icon='PROPERTIES')
        records=json.loads(ob.get('wot_havok_fields_json','[]'))
        filtered=[e for e in records if int(e.get('item',ob.get('wot_havok_item_index',-1)))==item['item'] and e['element']==context.scene.bw_havok_item_element]
        if filtered:
            layout.label(text='Editable fields (exported):',icon='CHECKMARK')
            for e in filtered:
                if e['key'] not in ob:continue
                row=layout.row(align=True)
                row.label(text=e['path'].split('.')[-1][:38])
                row.prop(ob,'["%s"]'%e['key'],text='')
        else:
            layout.label(text='Click Show / Edit Fields to load values')
        ro=json.loads(ob.get('wot_havok_readonly_json','{}') or '{}')
        if ro.get('item')==item['item'] and ro.get('element')==context.scene.bw_havok_item_element:
            box=layout.box();box.label(text='Read-only / structural data:')
            for e in ro.get('fields',[])[:8]:
                box.label(text='%s: %s'%(e['path'][:26],str(e['value'])[:40]))
        layout.label(text='Unknown fields & all references preserved',icon='INFO')


class DATA_PT_bw_havok_attributes(bpy.types.Panel):
    bl_label='WoT Havok | Mesh Attributes'
    bl_idname='DATA_PT_bw_havok_attributes'
    bl_space_type='PROPERTIES'
    bl_region_type='WINDOW'
    bl_context='data'

    @classmethod
    def poll(cls,context):
        ob=context.object
        return bool(ob is not None and ob.type=='MESH' and _src_property(ob,'data_item') is not None)

    def draw(self,context):
        ob=context.object;layout=self.layout
        layout.label(text='Vertex positions: Blender Edit Mode / Geometry Nodes')
        layout.label(text='Attribute names for Geometry Nodes:')
        for name in ('wot_havok_origin_id','hk_storage_kind','hk_storage_item',
                     'hk_storage_index','hk_local_slot','hk_quantized_x','hk_quantized_y',
                     'hk_quantized_z','hk_primitive_index'):
            attr=ob.data.attributes.get(name)
            if attr is not None:
                row=layout.row(align=True)
                row.label(text=name,icon='VERTEXSEL' if attr.domain=='POINT' else 'FACESEL')
                row.label(text=attr.domain)
        layout.label(text='Positions and stable IDs drive geometry export; material properties use Material Properties tab',icon='INFO')
        layout.label(text='Other attributes are source diagnostics (read-only semantics)')
        layout.label(text='Apply Geometry Nodes modifiers before export',icon='GEOMETRY_NODES')


class OBJECT_PT_bw_havok_info(bpy.types.Panel):
    bl_label='WoT Havok | Collision Properties'
    bl_idname='OBJECT_PT_bw_havok_info'
    bl_space_type='PROPERTIES'
    bl_region_type='WINDOW'
    bl_context='object'

    @classmethod
    def poll(cls,context):
        ob=context.object
        return ob is not None and not ob.get('wot_havok_normal_mesh') and ob.get('wot_havok_import_mode') not in ('NORMAL','PRO') and _src_property(ob,'source_file') is not None

    def draw(self,context):
        layout=self.layout;ob=context.object
        is_island=bool(ob.get('wot_havok_island_target_json'))
        if is_island:
            layout.label(text='Collision island / part of an existing Havok section',icon='MESH_ICOSPHERE')
        elif _src_property(ob,'data_item') is not None:
            layout.label(text='Collision section %s'%_src_property(ob,'section'),icon='MESH_DATA')
        else:
            layout.label(text='Havok file data; no collision mesh selected',icon='FILE')
        if ob.type=='MESH':
            box=layout.box()
            row=box.row(align=True);row.label(text='Edit Geometry',icon='EDITMODE_HLT')
            box.label(text='Edit Mode: move, add or delete vertices and faces')
            if not is_island and _src_property(ob,'data_item') is not None:
                box.operator('object.bw_havok_add_island',text='Add Geometry Island',icon='ADD')
                box.operator('object.bw_havok_attach_islands',text='Attach Selected Meshes',icon='OUTLINER_OB_MESH')
                box.prop(context.scene,'bw_havok_live_shared',text='Synchronize shared vertices')
                sync=box.row(align=True)
                sync.operator('object.bw_havok_sync_shared',text='Sync Now',icon='UV_SYNC_SELECT')
                sync.operator('object.bw_havok_propagate_shared_deletes',text='Propagate Deletes',icon='X')
            else:
                box.label(text='Island exports inside its target section',icon='INFO')
            physical=layout.box()
            physical.label(text='Physical Material (Blender Material Properties)',icon='MATERIAL')
            mat=getattr(ob,'active_material',None)
            if mat is not None and 'wot_havok_item' in mat:
                physical.label(text=mat.name,icon='MATERIAL')
                physical.label(text='Go to Material Properties to edit friction and bounce.')
                physical.label(text='Shared datablock changes every linked shape.',icon='INFO')
            else:
                physical.label(text='No proven Havok material binding for this shape.',icon='INFO')
            if is_island:
                island_box=layout.box()
                island_box.label(text='Island Material',icon='MATERIAL')
                island_box.prop(ob,'active_material',text='Blender Material')
                island_box.operator('object.bw_havok_create_island_material',text='New Material',icon='ADD')
                island_box.label(text='Edit physical properties in Material Properties',icon='INFO')
                if mat is not None and mat.get('wot_havok_virtual_material'):
                    island_box.label(text='New hknpMaterial will be created on export for ENTIRE body',icon='INFO')
                    island_box.operator('object.bw_havok_restore_parent_material',
                                        text='Fix: Use Exportable Havok Material',icon='FILE_TICK')
                elif _island_material_export_issues(ob):
                    island_box.label(text='Material differs from parent; export blocked',icon='ERROR')
                    island_box.operator('object.bw_havok_restore_parent_material',
                                        text='Fix: Use Exportable Havok Material',icon='FILE_TICK')
                else:
                    island_box.label(text='Uses parent Havok collision material',icon='CHECKMARK')
            if mat is None or 'wot_havok_item' not in mat:
                physical.label(text='Browse raw materials in Advanced ITEM Data.',icon='INFO')
        layout.label(text='All original Havok ITEM data preserved on export',icon='FILE_TICK')
        layout.label(text='Physics caches/SIMD not fully rebuilt',icon='ERROR')


class OBJECT_PT_bw_havok_body_motion(bpy.types.Panel):
    bl_label='WoT Havok | Body & Motion'
    bl_idname='OBJECT_PT_bw_havok_body_motion'
    bl_space_type='PROPERTIES'
    bl_region_type='WINDOW'
    bl_context='object'
    bl_options={'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls,context):
        ob=context.object
        return bool(ob is not None and _src_property(ob,'data_item') is not None)

    def draw(self,context):
        ob=context.object;layout=self.layout
        records=json.loads(ob.get('wot_havok_native_body_fields_json','{}'))
        if not records:
            layout.label(text='No unambiguous body for this shape',icon='INFO')
        layout.label(text=ob.get('wot_havok_body_binding_status','Body linked'),icon='PHYSICS')
        main_body={'mass','motionType','collisionCntrl','collisionFilterInfo','qualityId'}
        main_motion={'gravityFactor','timeFactor','linearDamping','angularDamping','maxLinearSpeed','maxAngularSpeed'}
        layout.label(text='Collision Body',icon='OBJECT_DATA')
        for path,label in BODY_FIELDS:
            rec=records.get('body:'+path)
            if rec and path in main_body:layout.prop(ob,'["%s"]'%rec['key'],text=label)
        if 'body:mass' in records and ob.get(records['body:mass']['key'])==-1:
            layout.label(text='Mass -1 = existing engine/default sentinel',icon='INFO')
        layout.separator()
        if any(k.startswith('motion:') for k in records):
            layout.label(text=ob.get('wot_havok_motion_binding_status','Motion'),icon='FORCE_FORCE')
            for path,label in MOTION_FIELDS:
                rec=records.get('motion:'+path)
                if rec and path in main_motion:layout.prop(ob,'["%s"]'%rec['key'],text=label)
        else:
            layout.label(text='No MotionProperties bound to this body',icon='INFO')
        layout.separator()
        layout.label(text='Other Motion Profiles in this Havok file',icon='PHYSICS')
        layout.prop(context.scene,'bw_havok_motion_profile_choice',text='Profile')
        layout.operator('object.bw_havok_open_motion_profile',text='Load / Edit File Motion Profile',icon='IMPORT')
        if ob.get('wot_havok_motion_profile_manual'):
            layout.label(text='Profile editable, but its link to this body is unverified',icon='ERROR')
        layout.prop(context.scene,'bw_havok_show_body_advanced',text='More Body / Motion Fields')
        if context.scene.bw_havok_show_body_advanced:
            box=layout.box()
            for title,fields,prefix,visible in (
                ('Body',BODY_FIELDS,'body',main_body),
                ('Motion',MOTION_FIELDS,'motion',main_motion)):
                for path,label in fields:
                    rec=records.get(prefix+':'+path)
                    if rec and path not in visible:
                        box.prop(ob,'["%s"]'%rec['key'],text=label)
        layout.label(text='Changes export to existing body / motion ITEM',icon='INFO')
        layout.label(text='Do not infer armor or bullet behavior solely from material',icon='ERROR')


def import_menu(self,context):
    self.layout.operator(IMPORT_OT_wot_havok_dynamic.bl_idname,text='WoT Havok Collision (.havok) ')
def export_menu(self,context):
    self.layout.operator(EXPORT_OT_wot_havok_dynamic.bl_idname,text='WoT Havok Edited Collision (.havok) ')

classes=(MATERIAL_OT_wot_havok_make_native,MATERIAL_PT_bw_havok_physics,BW_Havok_Island_Settings,OBJECT_OT_wot_havok_set_preset,OBJECT_OT_wot_havok_apply_material,OBJECT_OT_wot_havok_load_item_element,OBJECT_PT_bw_havok_data,DATA_PT_bw_havok_attributes,IMPORT_OT_wot_havok_dynamic,EXPORT_OT_wot_havok_dynamic,OBJECT_OT_wot_havok_new_island,OBJECT_OT_wot_havok_open_motion_profile,OBJECT_OT_wot_havok_create_island_material,OBJECT_OT_wot_havok_restore_parent_material,OBJECT_OT_wot_havok_attach_islands,OBJECT_OT_wot_havok_sync_shared,OBJECT_OT_wot_havok_shared_deletes,OBJECT_PT_bw_havok_info,OBJECT_PT_bw_havok_body_motion)

def register():
    for cls in classes:bpy.utils.register_class(cls)
    if hasattr(bpy.types,'Material'):
        bpy.types.Material.bw_havok_material_preset=EnumProperty(
            name='Material Preset',items=_MATERIAL_PRESET_ITEMS,
            default='CUSTOM',update=_on_native_material_preset)
    bpy.types.Object.bw_havok_island_settings=PointerProperty(type=BW_Havok_Island_Settings) if hasattr(bpy.types,'Object') else None
    bpy.types.Scene.bw_havok_motion_profile_choice=EnumProperty(name='Existing Motion Profile',items=_motion_profile_options)
    bpy.types.Scene.bw_havok_show_material_advanced=BoolProperty(name='Advanced Material Settings',default=False)
    bpy.types.Scene.bw_havok_show_body_advanced=BoolProperty(name='More Body/Motion Settings',default=False)
    bpy.types.Scene.bw_havok_material_choice=EnumProperty(name='Existing Havok material',items=_material_selector_items)
    bpy.types.Scene.bw_havok_record_search=StringProperty(name='Search ITEM',description='Filter by TYPE name or ITEM number',default='')
    bpy.types.Scene.bw_havok_editable_only=BoolProperty(name='Only editable',default=True)
    bpy.types.Scene.bw_havok_live_shared=BoolProperty(name='Live shared Havok vertex movement',default=True)
    bpy.types.Scene.bw_havok_item_element=IntProperty(name='ITEM element',default=0,min=0)
    # The common Havok material and collision shape operations already have
    # Blender-native Material / Mesh interfaces. Don't expose redundant groups
    # in the everyday ITEM menu. Body/Mass is intentionally NOT conflated with
    # Material: its original ITEM values remain available from Advanced / Raw.
    bpy.types.Scene.bw_havok_graph_category=EnumProperty(name='Havok Data Group',items=[
        ('MOTION','Motion','Motion properties and damping'),
        ('CONSTRAINT','Constraints','Constraint and joint records'),
        ('OTHER','Advanced / Raw','Search ALL preserved Havok TYPE/ITEM records, including body/mass, material and shape data')],default='OTHER')
    bpy.types.Scene.bw_havok_item_choice=EnumProperty(name='Havok ITEM',items=_item_selector_items)
    bpy.app.handlers.depsgraph_update_post.append(_on_havok_depsgraph_update)
    print('[WoT Havok v0.24] REGISTERED | Native materials + tombstone-safe topology export')

def unregister():
    if hasattr(bpy.types,'Material') and hasattr(bpy.types.Material,'bw_havok_material_preset'):
        del bpy.types.Material.bw_havok_material_preset
    try:bpy.app.handlers.depsgraph_update_post.remove(_on_havok_depsgraph_update)
    except ValueError:pass
    if hasattr(bpy.types,'Object') and hasattr(bpy.types.Object,'bw_havok_island_settings'):
        del bpy.types.Object.bw_havok_island_settings
    del bpy.types.Scene.bw_havok_motion_profile_choice
    del bpy.types.Scene.bw_havok_show_material_advanced
    del bpy.types.Scene.bw_havok_show_body_advanced
    del bpy.types.Scene.bw_havok_material_choice
    del bpy.types.Scene.bw_havok_record_search
    del bpy.types.Scene.bw_havok_editable_only
    del bpy.types.Scene.bw_havok_item_choice
    del bpy.types.Scene.bw_havok_graph_category
    del bpy.types.Scene.bw_havok_item_element
    del bpy.types.Scene.bw_havok_live_shared
    for cls in reversed(classes):bpy.utils.unregister_class(cls)

if __name__=='__main__':register()
