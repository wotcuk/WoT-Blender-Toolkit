# -*- coding: utf-8 -*-
"""Operators for authoring WoT segmented/spline chassis tracks."""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

import bpy
from bpy_extras.io_utils import ImportHelper
from mathutils import Matrix, Vector

from . import data as track_data


def _safe_name(value):
    value = re.sub(r'[^A-Za-z0-9_\-]+', '_', str(value or '').strip())
    return value.strip('_') or 'track'


def _collection_for(obj, context):
    if obj and obj.users_collection:
        return obj.users_collection[0]
    return context.view_layer.active_layer_collection.collection


def _curve_for_operator(self, context):
    name = str(getattr(self, 'curve_name', '') or '')
    obj = bpy.data.objects.get(name) if name else None
    if obj and obj.type == 'CURVE' and obj.get('wot_track_spline_helper', False):
        return obj
    chassis = track_data.find_chassis(context.active_object)
    return track_data.active_track_curve(chassis) if chassis else None


_PAIR_ENUM_ITEMS = tuple(
    (str(i), 'P%d' % i, 'Track pair index %d' % i)
    for i in range(track_data.MAX_PAIR_INDEX + 1)
)


def _available_pair_indices_for_operator(self, context):
    curve = _curve_for_operator(self, context)
    chassis = track_data.find_chassis(curve or context.active_object)
    side = str(getattr(self, 'side', 'L') or 'L')
    if chassis is None:
        return set(range(track_data.MAX_PAIR_INDEX + 1))
    return set(track_data.available_pair_indices(chassis, side, ignore=curve))


def _ensure_pair_available(self, context):
    available = sorted(_available_pair_indices_for_operator(self, context))
    if not available:
        return
    try:
        current = int(str(getattr(self, 'pair_index', '0') or '0'))
    except Exception:
        current = -1
    if current not in available:
        self.pair_index = str(available[0])


def _draw_side_pair_picker(layout, operator, context):
    """Stable radio-button UI for side + pair selection.

    Blender requires dynamic EnumProperty strings to stay alive.  The previous
    callback manufactured P0/P1/... strings on every redraw, which is why the
    labels could visually corrupt while the mouse moved.  Pair identifiers are
    now static and availability is handled only by row.enabled.
    """
    side_box = layout.box()
    side_box.label(text='Side')
    row = side_box.row(align=True)
    row.prop_enum(operator, 'side', value='L', text='Left')
    row.prop_enum(operator, 'side', value='R', text='Right')

    side_box.separator(factor=0.35)
    side_box.label(text='Pair')
    available = _available_pair_indices_for_operator(operator, context)
    max_pair = track_data.MAX_PAIR_INDEX
    # Two compact rows keep P0..P9 readable even in the standard dialog width.
    split = (max_pair + 2) // 2
    for first, last in ((0, split), (split, max_pair + 1)):
        row = side_box.row(align=True)
        for idx in range(first, last):
            cell = row.row(align=True)
            cell.enabled = idx in available
            cell.prop_enum(operator, 'pair_index', value=str(idx), text='P%d' % idx)

def _bone_items(self, context):
    curve = _curve_for_operator(self, context)
    chassis = track_data.find_chassis(curve or context.active_object)
    if chassis is None or chassis.type != 'ARMATURE':
        return [('__NONE__', '<No chassis bones>', '')]
    names = sorted(b.name for b in chassis.data.bones)
    return [(name, name, '') for name in names] or [('__NONE__', '<No chassis bones>', '')]


def _mesh_items(self, context):
    items = [('__PRIMARY__', 'Duplicate Segment 1', 'Use the current primary segment mesh')]
    for obj in sorted((o for o in bpy.data.objects if o.type == 'MESH' and not o.get('wot_segmented_track', False)), key=lambda o: o.name.lower()):
        items.append((obj.name, obj.name, 'Use this Blender mesh as the new segment resource'))
    return items


def _swap_lr_token(text):
    text = str(text or '')
    text = re.sub(r'_L(?=\d|_|$)', '__WOT_TMP_R__', text)
    text = re.sub(r'_R(?=\d|_|$)', '_L', text)
    return text.replace('__WOT_TMP_R__', '_R')


def _track_filename(name):
    base = _safe_name(name)
    return base if base.lower().endswith('.track') else base + '.track'


def _resource_from_physical_path(filepath, current_resource='', extension=None):
    """Resolve a physical WoT path to a logical resource, with safe fallbacks."""
    filepath = os.path.abspath(str(filepath or ''))
    try:
        from ..animation_io.metadata import resource_path_from_filesystem, model_resource_path_from_filesystem
        if extension == '.model':
            logical, _ = model_resource_path_from_filesystem(filepath)
        else:
            logical, _ = resource_path_from_filesystem(filepath)
        if logical:
            if extension:
                logical = os.path.splitext(logical)[0] + extension
            return logical.replace('\\', '/')
    except Exception:
        pass

    norm = filepath.replace('\\', '/')
    low = norm.lower()
    marker = '/vehicles/'
    idx = low.find(marker)
    if idx >= 0:
        logical = norm[idx + 1:]
        if extension:
            logical = os.path.splitext(logical)[0] + extension
        return logical

    # Outside a recognizable WoT tree, preserve the imported track directory
    # and only use the chosen file/folder basename.  This stays a valid logical
    # resource instead of leaking C:/... into vehicle XML.
    parent = os.path.dirname(str(current_resource or '').replace('\\', '/')).rstrip('/')
    base = os.path.basename(norm.rstrip('/'))
    if extension and not base.lower().endswith(extension.lower()):
        base = os.path.splitext(base)[0] + extension
    return (parent + '/' + base).lstrip('/') if parent else base


def _segment_preview_modifiers(obj, curve, segment_length):
    for mod in list(obj.modifiers):
        if mod.type in {'ARRAY', 'CURVE'} and mod.name.startswith('WoT Track'):
            obj.modifiers.remove(mod)
    arr = obj.modifiers.new('WoT Track Segments', 'ARRAY')
    arr.fit_type = 'FIT_CURVE'
    arr.curve = curve
    arr.use_relative_offset = False
    arr.use_constant_offset = True
    arr.constant_offset_displace = (0.0, float(segment_length), 0.0)
    cur = obj.modifiers.new('WoT Track Spline', 'CURVE')
    cur.object = curve
    cur.deform_axis = 'NEG_Y'


def _configure_segment_object(obj, curve, slot, resource, offset, source_path=''):
    chassis = track_data.find_chassis(curve)
    st = curve.wot_segment_track
    pair_index = int(st.pair_index)
    side = str(st.side)
    for modifier in list(obj.modifiers):
        if modifier.type == 'ARMATURE':
            obj.modifiers.remove(modifier)
    try:
        obj.vertex_groups.clear()
    except Exception:
        pass
    obj.parent = chassis
    obj.matrix_parent_inverse = Matrix.Identity(4)
    obj.location = (0.0, float(offset), 0.0)
    to_invert = bool(curve.get('wot_track_to_invert', False))
    obj.rotation_euler = (0.0, math.pi if to_invert else 0.0, math.pi)
    obj.lock_rotation = (True, True, True)

    source_name = str(obj.get('wot_segment_source_name', '') or re.sub(r'\.\d{3}$', '', obj.name))
    obj['wot_segment_source_name'] = source_name
    obj.name = 'trackSegment_P%d_%s_S%d_%s' % (pair_index, side, int(slot), source_name)
    obj['wot_segmented_track'] = True
    obj['wot_track_pair_idx'] = pair_index
    obj['wot_track_side'] = side
    obj['wot_track_segment_slot'] = int(slot)
    obj['wot_track_curve'] = curve.name
    obj['wot_track_resource'] = str(st.track_resource)
    obj['wot_segment_model_resource'] = str(resource or '')
    if source_path:
        obj['wot_segment_model_source_path'] = os.path.abspath(source_path)
    obj['wot_segment_length'] = float(st.segment_length)
    obj['wot_segment_phase_offset'] = float(offset)
    obj['wot_preview_base_location'] = [float(v) for v in obj.location]
    obj['wot_preview_base_rotation'] = [float(v) for v in obj.rotation_euler]
    obj['wot_preview_base_scale'] = [float(v) for v in obj.scale]
    obj['wot_export_resource_enabled'] = True
    _segment_preview_modifiers(obj, curve, st.segment_length)
    return obj


def _delete_segment_objects(chassis, pair_index, side, slot):
    for obj in list(track_data.segment_objects_for(chassis, pair_index, side=side, slot=slot)):
        mesh = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        if mesh is not None and mesh.users == 0:
            try:
                bpy.data.meshes.remove(mesh)
            except Exception:
                pass


def _duplicate_slot(curve, source_slot, target_slot, resource, offset):
    chassis = track_data.find_chassis(curve)
    source = track_data.segment_objects_for(chassis, curve.wot_segment_track.pair_index, curve.wot_segment_track.side, source_slot)
    if not source:
        raise RuntimeError('Source segment preview is missing')
    col = _collection_for(curve, bpy.context)
    result = []
    for src in source:
        dup = src.copy()
        dup.data = src.data  # same resource until user explicitly forks/replaces it
        col.objects.link(dup)
        dup.scale = src.scale.copy()
        _configure_segment_object(dup, curve, target_slot, resource, offset, str(src.get('wot_segment_model_source_path', '') or ''))
        result.append(dup)
    return result


def _import_model_meshes(filepath, collection):
    from ..import_bw_primitives_textured import load_bw_primitive_textured
    before = set(collection.objects)
    result = load_bw_primitive_textured(collection, Path(filepath), import_empty=False, isolate_materials=True)
    if 'CANCELLED' in result:
        raise RuntimeError('Could not import segment .model')
    created = [o for o in list(collection.objects) if o not in before]
    meshes = [o for o in created if o.type == 'MESH']
    for obj in created:
        if obj.type != 'MESH':
            bpy.data.objects.remove(obj, do_unlink=True)
    if not meshes:
        raise RuntimeError('Selected .model contains no mesh')
    return meshes


def _replace_slot_from_file(curve, slot, filepath):
    chassis = track_data.find_chassis(curve)
    st = curve.wot_segment_track
    col = _collection_for(curve, bpy.context)
    meshes = _import_model_meshes(filepath, col)
    resource = _resource_from_physical_path(filepath, st.track_resource, extension='.model')
    offset = track_data.segment_offset(st, slot)
    # Configure first; only destroy the current slot after successful import.
    for obj in meshes:
        obj.scale = (1.0, 1.0, 1.0)
        _configure_segment_object(obj, curve, slot, resource, offset, filepath)
    old = [o for o in track_data.segment_objects_for(chassis, st.pair_index, st.side, slot) if o not in meshes]
    for obj in old:
        mesh = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        if mesh is not None and mesh.users == 0:
            try:
                bpy.data.meshes.remove(mesh)
            except Exception:
                pass
    if slot == 1:
        st.segment_model = resource
    else:
        st.segment2_model = resource
    chassis['wot_segment_xml_dirty'] = True
    return resource


def _replace_slot_from_object(curve, slot, source_obj, resource):
    chassis = track_data.find_chassis(curve)
    st = curve.wot_segment_track
    if source_obj is None or source_obj.type != 'MESH':
        raise RuntimeError('Choose a Blender mesh object')
    col = _collection_for(curve, bpy.context)
    dup = source_obj.copy()
    dup.data = source_obj.data.copy()
    # Bake object rotation/scale into the resource mesh; placement is not part
    # of a spline segment model.
    try:
        mat = source_obj.matrix_basis.copy()
        mat.translation = Vector((0.0, 0.0, 0.0))
        dup.data.transform(mat)
    except Exception:
        pass
    dup.scale = (1.0, 1.0, 1.0)
    dup.rotation_euler = (0.0, 0.0, 0.0)
    col.objects.link(dup)
    offset = track_data.segment_offset(st, slot)
    _configure_segment_object(dup, curve, slot, resource, offset)
    _delete_segment_objects(chassis, st.pair_index, st.side, slot)
    # _delete_segment_objects also sees dup now, so re-link a fresh configured copy.
    dup2 = source_obj.copy()
    dup2.data = dup.data.copy()
    col.objects.link(dup2)
    _configure_segment_object(dup2, curve, slot, resource, offset)
    if slot == 1:
        st.segment_model = resource
    else:
        st.segment2_model = resource
    chassis['wot_segment_xml_dirty'] = True
    return resource


def _mirror_curve_side(curve):
    if curve is None or not curve.data.splines:
        return
    spline = curve.data.splines[0]
    for point in spline.points:
        point.co.x = -float(point.co.x)
    names, bones = track_data.point_metadata(curve)
    names = [_swap_lr_token(v) for v in names]
    bones = [_swap_lr_token(v) for v in bones]
    track_data.set_point_metadata(curve, names, bones, rebind=True)


def _rename_curve_identity(curve, pair_index, side):
    old_pair = int(curve.wot_segment_track.pair_index)
    old_side = str(curve.wot_segment_track.side)
    st = curve.wot_segment_track
    st.pair_index = int(pair_index)
    st.side = str(side)
    curve['wot_track_pair_idx'] = int(pair_index)
    curve['wot_track_side'] = str(side)
    old_curve_name = curve.name
    curve.name = 'WoT_TrackSpline_P%d_%s' % (int(pair_index), str(side))
    curve.data.name = curve.name
    chassis = track_data.find_chassis(curve)
    for obj in track_data.iter_segment_objects(chassis):
        if int(obj.get('wot_track_pair_idx', -1)) == old_pair and str(obj.get('wot_track_side', '')) == old_side and str(obj.get('wot_track_curve', '')) in {old_curve_name, curve.name}:
            obj['wot_track_pair_idx'] = int(pair_index)
            obj['wot_track_side'] = str(side)
            obj['wot_track_curve'] = curve.name
            obj['wot_track_resource'] = st.track_resource
            src = str(obj.get('wot_segment_source_name', obj.name))
            slot = int(obj.get('wot_track_segment_slot', 1))
            obj.name = 'trackSegment_P%d_%s_S%d_%s' % (int(pair_index), str(side), slot, src)
            for mod in obj.modifiers:
                if mod.type == 'CURVE' and mod.name.startswith('WoT Track'):
                    mod.object = curve
                elif mod.type == 'ARRAY' and mod.name.startswith('WoT Track'):
                    mod.curve = curve
    return chassis


def _rebuild_spline(curve, coords):
    data = curve.data
    for spline in list(data.splines):
        data.splines.remove(spline)
    spline = data.splines.new('NURBS')
    spline.points.add(len(coords) - 1)
    flat = []
    for co in coords:
        vals = list(co)
        if len(vals) < 4:
            vals.append(0.01)
        flat.extend((float(vals[0]), float(vals[1]), float(vals[2]), float(vals[3])))
    spline.points.foreach_set('co', flat)
    spline.use_cyclic_u = True
    spline.order_u = min(2, max(2, len(coords)))
    return spline


def _normalise_point_name(name, bone, index):
    bone = str(bone or '').strip()
    raw = str(name or '').strip()
    match = re.search(r'_loc(\d+)$', raw, re.IGNORECASE)
    loc_no = match.group(1) if match else str(index + 1)
    return '%s_loc%s' % (bone, loc_no) if bone else raw or ('V_loc%s' % loc_no)


class WOT_SEG_OT_select_track(bpy.types.Operator):
    bl_idname = 'wot_segment.select_track'
    bl_label = 'Select Segmented Track'
    bl_options = {'INTERNAL'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        chassis = track_data.find_chassis(curve or context.active_object)
        if chassis is None or curve is None:
            return {'CANCELLED'}
        chassis['wot_active_track_curve'] = curve.name
        return {'FINISHED'}


class WOT_SEG_OT_add_track(bpy.types.Operator):
    bl_idname = 'wot_segment.add_track'
    bl_label = 'Add Track'
    bl_description = 'Add one Left or Right spline track; the pair index is chosen explicitly'
    bl_options = {'REGISTER', 'UNDO'}

    name: bpy.props.StringProperty(name='Track Name', default='new_track')
    side: bpy.props.EnumProperty(name='Side', items=(('L', 'Left', ''), ('R', 'Right', '')), default='L', update=_ensure_pair_available)
    pair_index: bpy.props.EnumProperty(name='Pair', items=_PAIR_ENUM_ITEMS, default='0')

    def invoke(self, context, event):
        chassis = track_data.find_chassis(context.active_object)
        if chassis is None:
            return {'CANCELLED'}
        active = track_data.active_track_curve(chassis)
        if active is not None:
            self.side = active.wot_segment_track.side
        available = sorted(_available_pair_indices_for_operator(self, context))
        if not available:
            self.report({'ERROR'}, 'No free P0-P%d slot exists on this side' % track_data.MAX_PAIR_INDEX)
            return {'CANCELLED'}
        self.pair_index = str(available[0])
        self.name = 'track_%s_%s' % (self.pair_index, self.side.lower())
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        col = self.layout.column(align=True)
        col.prop(self, 'name')
        _draw_side_pair_picker(col, self, context)

    def execute(self, context):
        chassis = track_data.find_chassis(context.active_object)
        if chassis is None:
            return {'CANCELLED'}
        pair_index = int(self.pair_index)
        side = str(self.side)
        if not track_data.track_identity_available(chassis, pair_index, side):
            self.report({'ERROR'}, 'P%d %s already exists' % (pair_index, side))
            return {'CANCELLED'}
        tracks = track_data.iter_track_curves(chassis)
        if not tracks:
            self.report({'ERROR'}, 'No source spline exists to clone')
            return {'CANCELLED'}
        same_side = next((c for c in tracks if c.wot_segment_track.side == side), None)
        src = same_side or track_data.active_track_curve(chassis) or tracks[0]
        dup = src.copy()
        dup.data = src.data.copy()
        _collection_for(src, context).objects.link(dup)
        dup.parent = chassis
        dup.matrix_parent_inverse = Matrix.Identity(4)
        if src.wot_segment_track.side != side:
            _mirror_curve_side(dup)
        _rename_curve_identity(dup, pair_index, side)

        st_src = src.wot_segment_track
        st = dup.wot_segment_track
        st.display_name = _safe_name(self.name)
        track_dir = os.path.dirname(str(st_src.track_resource or '').replace('\\', '/'))
        st.track_resource = ((track_dir.rstrip('/') + '/') if track_dir else '') + _track_filename(self.name)
        st.segment_model = st_src.segment_model
        st.segment2_model = st_src.segment2_model
        st.segment_length = st_src.segment_length
        st.segment_offset = st_src.segment_offset
        st.segment2_offset = st_src.segment2_offset
        st.atlas_u_tiles = st_src.atlas_u_tiles
        st.atlas_v_tiles = st_src.atlas_v_tiles
        st.cast_shadows = st_src.cast_shadows
        dup['wot_track_source_path'] = ''
        dup['wot_track_initial_hash'] = ''
        dup['wot_export_track_enabled'] = True

        # If the opposite side already exists in this pair, pair-wide parameters
        # must be identical; adopt that side's values.
        sibling = track_data.curve_for_track(chassis, pair_index, 'R' if side == 'L' else 'L')
        if sibling is not None and sibling != dup:
            other = sibling.wot_segment_track
            st.segment_length = other.segment_length
            st.segment_offset = other.segment_offset
            st.segment2_offset = other.segment2_offset
            st.atlas_u_tiles = other.atlas_u_tiles
            st.atlas_v_tiles = other.atlas_v_tiles
            st.cast_shadows = other.cast_shadows

        # Clone segment preview resources from the nearest same-side track.
        source_segments = track_data.segment_objects_for(chassis, st_src.pair_index, st_src.side)
        for slot in (1, 2):
            slot_src = [o for o in source_segments if int(o.get('wot_track_segment_slot', 0)) == slot]
            if not slot_src:
                continue
            resource = st.segment_model if slot == 1 else st.segment2_model
            if not resource:
                continue
            offset = st.segment_offset if slot == 1 else st.segment2_offset
            for sobj in slot_src:
                obj = sobj.copy()
                obj.data = sobj.data
                _collection_for(src, context).objects.link(obj)
                obj.scale = sobj.scale.copy()
                _configure_segment_object(obj, dup, slot, resource, offset, str(sobj.get('wot_segment_model_source_path', '') or ''))

        track_data.set_point_metadata(dup, *track_data.point_metadata(dup), rebind=True)
        chassis['wot_active_track_curve'] = dup.name
        chassis['wot_segment_xml_dirty'] = True
        chassis['wot_segmented_track_pairs'] = len({c.wot_segment_track.pair_index for c in track_data.iter_track_curves(chassis)})
        self.report({'INFO'}, 'Added P%d %s track' % (pair_index, 'Left' if side == 'L' else 'Right'))
        return {'FINISHED'}


class WOT_SEG_OT_edit_track(bpy.types.Operator):
    bl_idname = 'wot_segment.edit_track'
    bl_label = 'Edit Track'
    bl_options = {'REGISTER', 'UNDO'}

    curve_name: bpy.props.StringProperty(options={'HIDDEN'})
    name: bpy.props.StringProperty(name='Track Name')
    side: bpy.props.EnumProperty(name='Side', items=(('L', 'Left', ''), ('R', 'Right', '')), default='L', update=_ensure_pair_available)
    pair_index: bpy.props.EnumProperty(name='Pair', items=_PAIR_ENUM_ITEMS, default='0')

    def invoke(self, context, event):
        curve = _curve_for_operator(self, context)
        if curve is None:
            return {'CANCELLED'}
        st = curve.wot_segment_track
        self.curve_name = curve.name
        self.name = st.display_name or os.path.splitext(os.path.basename(st.track_resource))[0]
        self.side = st.side
        self.pair_index = str(st.pair_index)
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        col = self.layout.column(align=True)
        col.prop(self, 'name')
        _draw_side_pair_picker(col, self, context)

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        chassis = track_data.find_chassis(curve)
        if curve is None or chassis is None:
            return {'CANCELLED'}
        new_pair = int(self.pair_index)
        new_side = str(self.side)
        if not track_data.track_identity_available(chassis, new_pair, new_side, ignore=curve):
            self.report({'ERROR'}, 'P%d %s already exists' % (new_pair, new_side))
            return {'CANCELLED'}
        st = curve.wot_segment_track
        old_side = st.side
        if old_side != new_side:
            _mirror_curve_side(curve)
        _rename_curve_identity(curve, new_pair, new_side)
        st = curve.wot_segment_track
        old_resource = str(st.track_resource or '')
        parent = os.path.dirname(old_resource.replace('\\', '/'))
        st.display_name = _safe_name(self.name)
        st.track_resource = ((parent.rstrip('/') + '/') if parent else '') + _track_filename(self.name)

        sibling = track_data.curve_for_track(chassis, new_pair, 'R' if new_side == 'L' else 'L')
        if sibling is not None and sibling != curve:
            other = sibling.wot_segment_track
            st.segment_length = other.segment_length
            st.segment_offset = other.segment_offset
            st.segment2_offset = other.segment2_offset
            st.atlas_u_tiles = other.atlas_u_tiles
            st.atlas_v_tiles = other.atlas_v_tiles
            st.cast_shadows = other.cast_shadows
        chassis['wot_active_track_curve'] = curve.name
        chassis['wot_segment_xml_dirty'] = True
        return {'FINISHED'}


class WOT_SEG_OT_delete_track(bpy.types.Operator):
    bl_idname = 'wot_segment.delete_track'
    bl_label = 'Delete Track'
    bl_options = {'REGISTER', 'UNDO'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        chassis = track_data.find_chassis(curve)
        if curve is None or chassis is None:
            return {'CANCELLED'}
        st = curve.wot_segment_track
        _delete_segment_objects(chassis, st.pair_index, st.side, 1)
        _delete_segment_objects(chassis, st.pair_index, st.side, 2)
        data = curve.data
        bpy.data.objects.remove(curve, do_unlink=True)
        if data is not None and data.users == 0:
            bpy.data.curves.remove(data)
        remaining = track_data.iter_track_curves(chassis)
        chassis['wot_active_track_curve'] = remaining[0].name if remaining else ''
        chassis['wot_segment_xml_dirty'] = True
        chassis['wot_segmented_track_pairs'] = len({c.wot_segment_track.pair_index for c in remaining})
        return {'FINISHED'}


class WOT_SEG_OT_choose_track_folder(bpy.types.Operator):
    bl_idname = 'wot_segment.choose_track_folder'
    bl_label = 'Choose .track Resource Folder'
    bl_options = {'REGISTER', 'UNDO'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})
    directory: bpy.props.StringProperty(name='Folder', subtype='DIR_PATH')

    def invoke(self, context, event):
        curve = _curve_for_operator(self, context)
        if curve is None:
            return {'CANCELLED'}
        self.curve_name = curve.name
        src = str(curve.get('wot_track_source_path', '') or '')
        if src:
            self.directory = os.path.dirname(src) + os.sep
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        if curve is None:
            return {'CANCELLED'}
        st = curve.wot_segment_track
        filename = os.path.basename(str(st.track_resource or '')) or _track_filename(st.display_name)
        candidate = os.path.join(self.directory, filename)
        # VFS folders are temporary Windows navigation shims.  Never store
        # their physical names in a permanent .track resource path.
        try:
            from ..wot_vfs.import_session import virtual_folder_picker_path, cleanup_folder_pickers
            folder = virtual_folder_picker_path(self.directory)
            if folder is not None:
                from ..wot_vfs.index import normal_path
                st.track_resource = normal_path('/'.join(x for x in (folder, filename) if x))
            else:
                st.track_resource = _resource_from_physical_path(candidate, st.track_resource, extension='.track')
            cleanup_folder_pickers()
        except (ImportError, AttributeError):
            st.track_resource = _resource_from_physical_path(candidate, st.track_resource, extension='.track')
        track_data.find_chassis(curve)['wot_segment_xml_dirty'] = True
        return {'FINISHED'}

    def cancel(self, context):
        try:
            from ..wot_vfs.import_session import cleanup_folder_pickers
            cleanup_folder_pickers()
        except (ImportError, AttributeError):
            pass


class WOT_SEG_OT_select_spline_edit(bpy.types.Operator):
    bl_idname = 'wot_segment.select_spline_edit'
    bl_label = 'Edit Spline in Viewport'
    bl_description = 'Select this .track curve and enter Edit Mode to move control points'
    bl_options = {'REGISTER'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        chassis = track_data.find_chassis(curve)
        if curve is None or chassis is None:
            return {'CANCELLED'}
        if context.object and context.object.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        for obj in context.selected_objects:
            obj.select_set(False)
        try:
            curve.hide_set(False)
        except Exception:
            pass
        curve.hide_viewport = False
        curve.select_set(True)
        context.view_layer.objects.active = curve
        chassis['wot_active_track_curve'] = curve.name
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.curve.select_all(action='SELECT')
        return {'FINISHED'}


class WOT_SEG_OT_add_point(bpy.types.Operator):
    bl_idname = 'wot_segment.add_point'
    bl_label = 'Add Track Control Point'
    bl_options = {'REGISTER', 'UNDO'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})
    point_name: bpy.props.StringProperty(name='Point Name', default='')
    bone_name: bpy.props.EnumProperty(name='Chassis Bone', items=_bone_items)

    def invoke(self, context, event):
        curve = _curve_for_operator(self, context)
        if curve is None:
            return {'CANCELLED'}
        self.curve_name = curve.name
        items = _bone_items(self, context)
        preferred = 'V' if any(i[0] == 'V' for i in items) else items[0][0]
        self.bone_name = preferred
        count = len(curve.data.splines[0].points) if curve.data.splines else 0
        self.point_name = '%s_loc%d' % (preferred if preferred != '__NONE__' else 'V', count + 1)
        return context.window_manager.invoke_props_dialog(self, width=430)

    def draw(self, context):
        self.layout.prop(self, 'point_name')
        self.layout.prop(self, 'bone_name', text='Bone')

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        if curve is None or not curve.data.splines or self.bone_name == '__NONE__':
            return {'CANCELLED'}
        if context.object == curve and getattr(context.object, 'mode', 'OBJECT') == 'EDIT':
            bpy.ops.object.mode_set(mode='OBJECT')
        points = list(curve.data.splines[0].points)
        coords = [tuple(p.co) for p in points]
        if len(coords) >= 2:
            a, b = Vector(coords[-1][:3]), Vector(coords[0][:3])
            mid = (a + b) * 0.5
            coords.append((mid.x, mid.y, mid.z, 0.01))
        elif coords:
            coords.append(tuple(coords[-1]))
        else:
            coords.append((0.0, 0.0, 0.0, 0.01))
        _rebuild_spline(curve, coords)
        names, bones = track_data.point_metadata(curve)
        # metadata was resized by the rebuilt spline; replace final entries.
        names[-1] = _normalise_point_name(self.point_name, self.bone_name, len(coords) - 1)
        bones[-1] = self.bone_name
        track_data.set_point_metadata(curve, names, bones, rebind=True)
        track_data.mark_track_dirty(curve)
        return {'FINISHED'}


class WOT_SEG_OT_edit_point(bpy.types.Operator):
    bl_idname = 'wot_segment.edit_point'
    bl_label = 'Edit Track Control Point'
    bl_options = {'REGISTER', 'UNDO'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})
    point_index: bpy.props.IntProperty(options={'HIDDEN'})
    point_name: bpy.props.StringProperty(name='Point Name')
    bone_name: bpy.props.EnumProperty(name='Chassis Bone', items=_bone_items)

    def invoke(self, context, event):
        curve = bpy.data.objects.get(self.curve_name)
        if curve is None:
            return {'CANCELLED'}
        names, bones = track_data.point_metadata(curve)
        idx = int(self.point_index)
        if idx < 0 or idx >= len(names):
            return {'CANCELLED'}
        self.point_name = names[idx] or ('Point_%d' % idx)
        items = {i[0] for i in _bone_items(self, context)}
        bone = bones[idx] if idx < len(bones) else ''
        self.bone_name = bone if bone in items else ('V' if 'V' in items else next(iter(items)))
        return context.window_manager.invoke_props_dialog(self, width=430)

    def draw(self, context):
        self.layout.prop(self, 'point_name')
        self.layout.prop(self, 'bone_name', text='Bone')

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        if curve is None or self.bone_name == '__NONE__':
            return {'CANCELLED'}
        names, bones = track_data.point_metadata(curve)
        idx = int(self.point_index)
        if idx < 0 or idx >= len(names):
            return {'CANCELLED'}
        names[idx] = _normalise_point_name(self.point_name, self.bone_name, idx)
        bones[idx] = self.bone_name
        track_data.set_point_metadata(curve, names, bones, rebind=True)
        track_data.mark_track_dirty(curve)
        return {'FINISHED'}


class WOT_SEG_OT_delete_point(bpy.types.Operator):
    bl_idname = 'wot_segment.delete_point'
    bl_label = 'Delete Track Control Point'
    bl_options = {'REGISTER', 'UNDO'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})
    point_index: bpy.props.IntProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        if curve is None or not curve.data.splines:
            return {'CANCELLED'}
        points = list(curve.data.splines[0].points)
        if len(points) <= 3:
            self.report({'ERROR'}, 'A cyclic WoT .track spline needs at least 3 control points')
            return {'CANCELLED'}
        idx = int(self.point_index)
        if idx < 0 or idx >= len(points):
            return {'CANCELLED'}
        if context.object == curve and getattr(context.object, 'mode', 'OBJECT') == 'EDIT':
            bpy.ops.object.mode_set(mode='OBJECT')
        coords = [tuple(p.co) for i, p in enumerate(points) if i != idx]
        names, bones = track_data.point_metadata(curve)
        names = [v for i, v in enumerate(names) if i != idx]
        bones = [v for i, v in enumerate(bones) if i != idx]
        _rebuild_spline(curve, coords)
        track_data.set_point_metadata(curve, names, bones, rebind=True)
        track_data.mark_track_dirty(curve)
        return {'FINISHED'}


class WOT_SEG_OT_add_segment(bpy.types.Operator):
    bl_idname = 'wot_segment.add_segment'
    bl_label = 'Add Segment Model'
    bl_description = 'Add the optional second WoT spline segment model (the game format supports at most two)'
    bl_options = {'REGISTER', 'UNDO'}

    curve_name: bpy.props.StringProperty(options={'HIDDEN'})
    source_mode: bpy.props.EnumProperty(
        name='Source',
        items=(('DUPLICATE', 'Duplicate Segment 1', ''), ('OBJECT', 'Blender Mesh', ''), ('FILE', '.model File', '')),
        default='DUPLICATE',
    )
    source_object: bpy.props.EnumProperty(name='Blender Mesh', items=_mesh_items)
    filepath: bpy.props.StringProperty(name='.model File')
    resource_path: bpy.props.StringProperty(name='Resource Path')
    offset: bpy.props.FloatProperty(name='Offset', precision=6)

    def invoke(self, context, event):
        curve = _curve_for_operator(self, context)
        if curve is None:
            return {'CANCELLED'}
        self.curve_name = curve.name
        st = curve.wot_segment_track
        if track_data.segment_slot_count(st) >= track_data.MAX_SEGMENT_SLOTS:
            self.report({'ERROR'}, 'WoT splineDesc supports only Segment 1 + optional Segment 2')
            return {'CANCELLED'}
        self.resource_path = ''
        self.offset = float(st.segment_length) * 0.5
        return context.window_manager.invoke_props_dialog(self, width=500)

    def draw(self, context):
        col = self.layout.column(align=True)
        col.prop(self, 'source_mode', expand=True)
        if self.source_mode == 'OBJECT':
            col.prop(self, 'source_object')
        elif self.source_mode == 'FILE':
            from ..wot_vfs.path_picker import draw_operator_path
            draw_operator_path(col, self, 'filepath', kind='MODEL')
        from ..wot_vfs.path_picker import draw_operator_path
        draw_operator_path(col, self, 'resource_path', kind='MODEL', text='Resource Override')
        col.prop(self, 'offset')
        info = col.box()
        info.label(text='WoT limit: max 2 segment models per side', icon='INFO')

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        chassis = track_data.find_chassis(curve)
        if curve is None or chassis is None:
            return {'CANCELLED'}
        st = curve.wot_segment_track
        if track_data.segment_slot_count(st) >= 2:
            return {'CANCELLED'}
        resource = str(self.resource_path or st.segment_model or '').replace('\\', '/')
        st.segment2_offset = float(self.offset)
        if self.source_mode == 'FILE':
            if not self.filepath:
                self.report({'ERROR'}, 'Choose a .model file')
                return {'CANCELLED'}
            from ..wot_vfs.path_picker import resource_as_windows_path
            with resource_as_windows_path(self.filepath, context) as model_source:
                resource = _replace_slot_from_file(curve, 2, model_source)
            if self.resource_path.strip():
                resource = self.resource_path.strip().replace('\\', '/')
                st.segment2_model = resource
                for obj in track_data.segment_objects_for(chassis, st.pair_index, st.side, 2):
                    obj['wot_segment_model_resource'] = resource
        elif self.source_mode == 'OBJECT':
            obj = bpy.data.objects.get(self.source_object)
            if obj is None or obj.type != 'MESH':
                return {'CANCELLED'}
            if not resource:
                parent = os.path.dirname(st.track_resource.replace('\\', '/'))
                resource = ((parent.rstrip('/') + '/') if parent else '') + _safe_name(obj.name) + '.model'
            # Directly create one independent resource preview from the chosen mesh.
            _delete_segment_objects(chassis, st.pair_index, st.side, 2)
            dup = obj.copy(); dup.data = obj.data.copy(); _collection_for(curve, context).objects.link(dup)
            _configure_segment_object(dup, curve, 2, resource, st.segment2_offset)
            st.segment2_model = resource
        else:
            if not resource:
                resource = st.segment_model
            _duplicate_slot(curve, 1, 2, resource, st.segment2_offset)
            st.segment2_model = resource
        chassis['wot_segment_xml_dirty'] = True
        return {'FINISHED'}


class WOT_SEG_OT_edit_segment(bpy.types.Operator):
    bl_idname = 'wot_segment.edit_segment'
    bl_label = 'Edit Segment Model'
    bl_options = {'REGISTER', 'UNDO'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})
    slot: bpy.props.IntProperty(options={'HIDDEN'})
    resource_path: bpy.props.StringProperty(name='Resource Path')
    offset: bpy.props.FloatProperty(name='Offset', precision=6)

    def invoke(self, context, event):
        curve = bpy.data.objects.get(self.curve_name)
        if curve is None:
            return {'CANCELLED'}
        st = curve.wot_segment_track
        self.resource_path = track_data.segment_resource(st, self.slot)
        self.offset = track_data.segment_offset(st, self.slot)
        return context.window_manager.invoke_props_dialog(self, width=500)

    def draw(self, context):
        from ..wot_vfs.path_picker import draw_operator_path
        draw_operator_path(self.layout, self, 'resource_path', kind='MODEL')
        self.layout.prop(self, 'offset')

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        chassis = track_data.find_chassis(curve)
        if curve is None or chassis is None:
            return {'CANCELLED'}
        st = curve.wot_segment_track
        resource = self.resource_path.strip().replace('\\', '/')
        if not resource:
            self.report({'ERROR'}, 'Segment resource path cannot be empty')
            return {'CANCELLED'}
        if self.slot == 1:
            st.segment_model = resource
            st.segment_offset = self.offset
        else:
            st.segment2_model = resource
            st.segment2_offset = self.offset
        for obj in track_data.segment_objects_for(chassis, st.pair_index, st.side, self.slot):
            obj['wot_segment_model_resource'] = resource
        chassis['wot_segment_xml_dirty'] = True
        return {'FINISHED'}


class WOT_SEG_OT_import_segment_model(bpy.types.Operator, ImportHelper):
    bl_idname = 'wot_segment.import_segment_model'
    bl_label = 'Import/Replace Segment .model'
    bl_options = {'REGISTER', 'UNDO'}
    filename_ext = '.model'
    filter_glob: bpy.props.StringProperty(default='*.model', options={'HIDDEN'})
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})
    slot: bpy.props.IntProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        if curve is None:
            return {'CANCELLED'}
        try:
            resource = _replace_slot_from_file(curve, int(self.slot), self.filepath)
            self.report({'INFO'}, 'Segment resource: %s' % resource)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class WOT_SEG_OT_delete_segment(bpy.types.Operator):
    bl_idname = 'wot_segment.delete_segment'
    bl_label = 'Delete Segment Model'
    bl_options = {'REGISTER', 'UNDO'}
    curve_name: bpy.props.StringProperty(options={'HIDDEN'})
    slot: bpy.props.IntProperty(options={'HIDDEN'})

    def execute(self, context):
        curve = bpy.data.objects.get(self.curve_name)
        chassis = track_data.find_chassis(curve)
        if curve is None or chassis is None:
            return {'CANCELLED'}
        st = curve.wot_segment_track
        count = track_data.segment_slot_count(st)
        if count <= 1 and self.slot == 1:
            self.report({'ERROR'}, 'WoT requires a primary segment model for every spline track side')
            return {'CANCELLED'}
        if self.slot == 2:
            _delete_segment_objects(chassis, st.pair_index, st.side, 2)
            st.segment2_model = ''
            st.segment2_offset = 0.0
        else:
            # Promote Segment 2 into the mandatory primary slot.
            _delete_segment_objects(chassis, st.pair_index, st.side, 1)
            for obj in track_data.segment_objects_for(chassis, st.pair_index, st.side, 2):
                obj['wot_track_segment_slot'] = 1
                obj['wot_segment_phase_offset'] = float(st.segment2_offset)
                src = str(obj.get('wot_segment_source_name', obj.name))
                obj.name = 'trackSegment_P%d_%s_S1_%s' % (st.pair_index, st.side, src)
            st.segment_model = st.segment2_model
            st.segment_offset = st.segment2_offset
            st.segment2_model = ''
            st.segment2_offset = 0.0
        chassis['wot_segment_xml_dirty'] = True
        return {'FINISHED'}


class WOT_SEG_OT_reset_segment_object_transform(bpy.types.Operator):
    bl_idname = 'wot_segment.reset_object_transform'
    bl_label = 'Reset Segment Preview Transform'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        obj = context.active_object
        if obj is None or not obj.get('wot_segmented_track', False):
            return {'CANCELLED'}
        base_loc = obj.get('wot_preview_base_location', [0.0, obj.location.y, 0.0])
        base_rot = obj.get('wot_preview_base_rotation', [0.0, 0.0, 0.0])
        obj.location = base_loc
        obj.rotation_euler = base_rot
        obj.lock_rotation = (True, True, True)
        return {'FINISHED'}



classes = (
    WOT_SEG_OT_select_track,
    WOT_SEG_OT_add_track,
    WOT_SEG_OT_edit_track,
    WOT_SEG_OT_delete_track,
    WOT_SEG_OT_choose_track_folder,
    WOT_SEG_OT_select_spline_edit,
    WOT_SEG_OT_add_point,
    WOT_SEG_OT_edit_point,
    WOT_SEG_OT_delete_point,
    WOT_SEG_OT_add_segment,
    WOT_SEG_OT_edit_segment,
    WOT_SEG_OT_import_segment_model,
    WOT_SEG_OT_delete_segment,
    WOT_SEG_OT_reset_segment_object_transform,
)
