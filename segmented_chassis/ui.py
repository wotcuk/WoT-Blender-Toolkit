# -*- coding: utf-8 -*-
"""N-panel UI for WoT visual / spline (.track) / PhysicalTrack authoring."""

from __future__ import annotations

import os
import json

import bpy

from . import data as track_data
from . import physical as physical_data


def _short_resource(path, fallback=''):
    value = str(path or '')
    return os.path.basename(value.replace('\\', '/')) or fallback


def _draw_spline_editor(layout, context, chassis, source):
    """The existing .track editor, kept functionally unchanged."""
    tracks = track_data.iter_track_curves(chassis)
    active = track_data.active_track_curve(chassis)

    box = layout.box()
    row = box.row(align=True)
    row.label(text='Tracks', icon='CURVE_DATA')
    row.operator('wot_segment.add_track', text='', icon='ADD')
    if not tracks:
        box.label(text='No spline tracks', icon='INFO')

    for curve in tracks:
        st = curve.wot_segment_track
        row = box.row(align=True)
        is_active = curve == active
        op = row.operator(
            'wot_segment.select_track',
            text=('● ' if is_active else '') + 'P%d %s  %s' % (
                int(st.pair_index),
                'Left' if st.side == 'L' else 'Right',
                st.display_name or _short_resource(st.track_resource, curve.name),
            ),
            depress=is_active,
        )
        op.curve_name = curve.name
        edit = row.operator('wot_segment.edit_track', text='', icon='GREASEPENCIL')
        edit.curve_name = curve.name
        trash = row.operator('wot_segment.delete_track', text='', icon='TRASH')
        trash.curve_name = curve.name

    if active is None:
        return
    st = active.wot_segment_track

    # One compact splineDesc editor for the active track. Pair-wide values
    # automatically sync to the opposite side of the same pair.
    xml_box = layout.box()
    title = xml_box.row(align=True)
    title.label(text='XML / splineDesc — P%d %s' % (
        st.pair_index, 'Left' if st.side == 'L' else 'Right'), icon='FILE_SCRIPT')
    edit = title.operator('wot_segment.edit_track', text='', icon='GREASEPENCIL')
    edit.curve_name = active.name

    row = xml_box.row(align=True)
    row.prop(st, 'track_resource', text='.track Resource')
    browse = row.operator('wot_vfs.pick_path', text='', icon='FILE_FOLDER')
    browse.owner_type = 'CURVE_TRACK'
    browse.owner_name = active.name
    browse.property_name = 'track_resource'
    browse.choose_directory = True
    browse.vfs_purpose = 'EXPORT'
    browse.append_filename = str(st.track_resource or '').replace('\\','/').rsplit('/',1)[-1] or (active.name + '.track')

    # There is deliberately no fake "track visual model" field in splineDesc.
    # WoT's simple/far track representation is part of the chassis visual and
    # selected by track material names.
    fallback = xml_box.row(align=True)
    fallback.enabled = False
    fallback.label(text='Fallback Visual (chassis):')
    fallback.label(text=_short_resource(source, chassis.name))
    try:
        initial_pairs = set(json.loads(str(chassis.get('wot_segmented_initial_pair_indices_json', '[]') or '[]')))
    except Exception:
        initial_pairs = set()
    if int(st.pair_index) not in initial_pairs:
        warn = xml_box.box()
        warn.alert = True
        warn.label(text='New pair: chassis has no original simple-track fallback for this pair', icon='ERROR')
        warn.label(text='Spline segment export is valid, but far/simple track geometry must exist in the chassis visual.')

    xml_box.separator()
    xml_box.prop(st, 'segment_length', text='Segment Length (pair)')

    seg_header = xml_box.row(align=True)
    seg_header.label(text='Segment Models', icon='MESH_DATA')
    add_row = seg_header.row(align=True)
    add_row.enabled = track_data.segment_slot_count(st) < track_data.MAX_SEGMENT_SLOTS
    add = add_row.operator('wot_segment.add_segment', text='', icon='ADD')
    add.curve_name = active.name

    count = track_data.segment_slot_count(st)
    for slot in range(1, count + 1):
        row = xml_box.row(align=True)
        row.label(text='Segment %d  (.model)' % slot, icon='MESH_CUBE')
        edit = row.operator('wot_segment.edit_segment', text='', icon='GREASEPENCIL')
        edit.curve_name = active.name
        edit.slot = slot
        imp = row.operator('wot_segment.import_segment_model', text='', icon='FILE_FOLDER')
        imp.curve_name = active.name
        imp.slot = slot
        trash = row.row(align=True)
        trash.enabled = count > 1 or slot == 2
        op = trash.operator('wot_segment.delete_segment', text='', icon='TRASH')
        op.curve_name = active.name
        op.slot = slot

    row = xml_box.row(align=True)
    row.prop(st, 'atlas_u_tiles', text='Atlas U')
    row.prop(st, 'atlas_v_tiles', text='Atlas V')
    xml_box.prop(st, 'cast_shadows')

    cache_note = xml_box.row(align=True)
    cache_note.enabled = False
    cache_note.label(text='Vehicle XML is cached by WoT; restart the game after XML export', icon='INFO')

    track_box = layout.box()
    row = track_box.row(align=True)
    row.label(text='.track Spline', icon='CURVE_BEZCURVE')
    edit = row.operator('wot_segment.select_spline_edit', text='Edit Spline', icon='EDITMODE_HLT')
    edit.curve_name = active.name

    point_header = track_box.row(align=True)
    count_points = len(active.data.splines[0].points) if active.data.splines else 0
    point_header.label(text='Control Points (%d)' % count_points)
    addp = point_header.operator('wot_segment.add_point', text='', icon='ADD')
    addp.curve_name = active.name

    names, bones = track_data.point_metadata(active)
    for idx in range(count_points):
        row = track_box.row(align=True)
        name = names[idx] if idx < len(names) and names[idx] else ('Point %d' % (idx + 1))
        bone = bones[idx] if idx < len(bones) and bones[idx] else '<unbound>'
        row.label(text=name)
        row.label(text=bone, icon='BONE_DATA')
        editp = row.operator('wot_segment.edit_point', text='', icon='GREASEPENCIL')
        editp.curve_name = active.name
        editp.point_index = idx
        delp = row.operator('wot_segment.delete_point', text='', icon='TRASH')
        delp.curve_name = active.name
        delp.point_index = idx

    help_box = layout.box()
    help_box.label(text='Viewport Sync', icon='LINKED')
    help_box.label(text='Edit Spline → point positions are edited in Blender')
    help_box.label(text='Segment G X/Z → track placement/size')
    help_box.label(text='Segment G Y → that segment Offset')
    help_box.label(text='Segment Scale → exported segment .model geometry')
    help_box.label(text='Object Rotation is locked; rotate geometry in Edit Mode')
    if context.active_object and context.active_object.get('wot_segmented_track', False):
        help_box.operator('wot_segment.reset_object_transform', icon='LOOP_BACK')


def _draw_physical_editor(layout, context, chassis):
    tracks = physical_data.iter_physical_curves(chassis)
    active = physical_data.active_physical_curve(chassis)
    selected = physical_data.selected_physical_curve(chassis)

    box = layout.box()
    row = box.row(align=True)
    row.label(text='Physical Tracks', icon='MOD_PHYSICS')
    if not tracks:
        box.label(text='No physicalTracks data in this chassis XML', icon='INFO')
        return

    for curve in tracks:
        st = curve.wot_physical_track
        row = box.row(align=True)
        is_active = curve == selected
        op = row.operator(
            'wot_segment.select_physical_track',
            text=('● ' if is_active else '') + 'P%d %s  Physical %d' % (
                int(st.pair_index), 'Left' if st.side == 'L' else 'Right', int(st.physical_index) + 1),
            depress=is_active,
        )
        op.curve_name = curve.name

    if selected is None:
        hint = box.row(align=True)
        hint.alert = True
        hint.label(text='Select a Physical Track row to activate live solver', icon='PAUSE')

    if active is None:
        return
    st = active.wot_physical_track

    config_error = str(active.get('wot_physical_config_error', '') or '')
    if config_error:
        warning = layout.box()
        warning.alert = True
        warning.label(text='Invalid PhysicalTrack index layout', icon='ERROR')
        warning.label(text=config_error)

    # Scene-owned wheel geometry. Position/radius are intentionally not
    # duplicated as numeric N-panel fields; users edit those with Blender G/S.
    wheel_box = layout.box()
    wheel_box.label(text='Physical Wheel Proxies', icon='MESH_CYLINDER')
    helpers = physical_data.physical_collision_helpers_for(
        chassis, st.pair_index, st.side, st.physical_index, role='WHEEL')
    wheel_box.label(text='%d editable wheel collision meshes' % len(helpers))
    active_obj = context.active_object
    if active_obj and active_obj.get('wot_physical_helper_role', '') == 'WHEEL':
        wheel_box.label(text='Selected: %s' % str(active_obj.get('wot_physical_wheel_name', active_obj.name)), icon='RESTRICT_SELECT_OFF')
    note = wheel_box.row(); note.enabled = False
    note.label(text='G: local Y/Z position | S: radius. Plane X is locked to segmentsPlaneOffset.')

    xml_box = layout.box()
    xml_box.label(text='XML / physicalTracks — P%d %s' % (
        int(st.pair_index), 'Left' if st.side == 'L' else 'Right'), icon='FILE_SCRIPT')
    row = xml_box.row(align=True)
    row.prop(st, 'segments_count')
    row.prop(st, 'segments_plane_offset', text='Plane Offset')
    row = xml_box.row(align=True)
    row.prop(st, 'segments_outer_thickness', text='Outer Thickness')
    row.prop(st, 'segments_inner_thickness', text='Inner Thickness')

    seg = xml_box.box()
    seg.label(text='Physical Segment Models', icon='MESH_DATA')
    seg.prop(st, 'main_segment_model', text='Main Model')
    seg.prop(st, 'main_segment_length', text='Main Length')
    seg.prop(st, 'sec_segment_model', text='Second Model')
    if str(st.sec_segment_model or '').strip():
        seg.prop(st, 'sec_segment_length', text='Second Length')

    springs = xml_box.box()
    springs.label(text='Springs Length', icon='MOD_PHYSICS')
    springs.label(text='Backward Movement')
    row = springs.row(align=True); row.prop(st, 'backward_back', text='Back'); row.prop(st, 'backward_top', text='Top')
    row = springs.row(align=True); row.prop(st, 'backward_front', text='Front'); row.prop(st, 'backward_bottom', text='Bottom')
    springs.label(text='Forward Movement')
    row = springs.row(align=True); row.prop(st, 'forward_back', text='Back'); row.prop(st, 'forward_top', text='Top')
    row = springs.row(align=True); row.prop(st, 'forward_front', text='Front'); row.prop(st, 'forward_bottom', text='Bottom')

    bottom = xml_box.box()
    row = bottom.row(align=True); row.label(text='Bottom Wheels', icon='MESH_CIRCLE')
    add = row.operator('wot_segment.physical_collection_add', text='', icon='ADD'); add.collection_id = 'BOTTOM'; add.curve_name = active.name
    for idx, item in enumerate(st.bottom_wheels):
        row = bottom.row(align=True)
        row.prop(item, 'value', text='')
        rm = row.operator('wot_segment.physical_collection_remove', text='', icon='X'); rm.collection_id = 'BOTTOM'; rm.index = idx; rm.curve_name = active.name

    snaps = xml_box.box()
    snaps.label(text='Snap Wheels', icon='CONSTRAINT_BONE')
    for item in st.snap_wheels:
        sub = snaps.box()
        row = sub.row(align=True); row.label(text=item.key); row.prop(item, 'wheel_name', text='Wheel')
        row = sub.row(align=True); row.prop(item, 'shift_x', text='Shift X'); row.prop(item, 'shift_y', text='Shift Y')
        row = sub.row(align=True); row.prop(item, 'joint_idx', text='Joint Index')
        hint = sub.row(); hint.enabled = False; hint.label(text='basePos follows the wheel proxy position in the viewport')

    overrides = xml_box.box()
    row = overrides.row(align=True); row.label(text='Radius Overrides', icon='DRIVER_DISTANCE')
    add = row.operator('wot_segment.physical_collection_add', text='', icon='ADD'); add.collection_id = 'RADIUS'; add.curve_name = active.name
    for idx, item in enumerate(st.radius_overrides):
        row = overrides.row(align=True)
        row.prop(item, 'name', text='')
        val = row.row(align=True); val.enabled = False; val.prop(item, 'radius', text='Radius')
        rm = row.operator('wot_segment.physical_collection_remove', text='', icon='X'); rm.collection_id = 'RADIUS'; rm.index = idx; rm.curve_name = active.name
    hint = overrides.row(); hint.enabled = False; hint.label(text='Radius values follow wheel proxy scale; edit size in the viewport.')

    teeth = xml_box.box()
    teeth.label(text='Teeth Syncs', icon='MOD_ARRAY')
    row = teeth.row(align=True); row.prop(st, 'sync_with_main_model'); row.prop(st, 'segment_sync_pivot_offset', text='Pivot')
    row = teeth.row(align=True)
    add = row.operator('wot_segment.physical_collection_add', text='Add Sync', icon='ADD'); add.collection_id = 'TEETH'; add.curve_name = active.name
    for idx, item in enumerate(st.teeth_syncs):
        row = teeth.row(align=True)
        row.prop(item, 'name', text='Wheel')
        row.prop(item, 'start_angle', text='Angle')
        row.prop(item, 'teeth_count', text='Teeth')
        rm = row.operator('wot_segment.physical_collection_remove', text='', icon='X'); rm.collection_id = 'TEETH'; rm.index = idx; rm.curve_name = active.name

    hull = xml_box.box()
    row = hull.row(align=True); row.label(text='Collision Hull', icon='MESH_GRID')
    add = row.operator('wot_segment.physical_collection_add', text='+ Top'); add.collection_id = 'HULL_TOP'; add.curve_name = active.name
    add = row.operator('wot_segment.physical_collection_add', text='+ Bottom'); add.collection_id = 'HULL_BOTTOM'; add.curve_name = active.name
    for idx, item in enumerate(st.hull_parts):
        sub = hull.box()
        row = sub.row(align=True); row.prop(item, 'section', text=''); row.prop(item, 'x_start', text='X Start'); row.prop(item, 'x_step', text='Step')
        row = sub.row(align=True); row.prop(item, 'y_samples', text='Y Samples')
        rm = row.operator('wot_segment.physical_collection_remove', text='Remove', icon='X'); rm.collection_id = 'HULL'; rm.index = idx; rm.curve_name = active.name

    source = xml_box.box()
    row = source.row(align=True); row.label(text='sourceCollisionHullPoints', icon='CURVE_BEZCURVE')
    edit = row.operator('wot_segment.select_physical_edit', text='Edit in Viewport', icon='EDITMODE_HLT'); edit.curve_name = active.name
    count_points = sum(len(s.points) for s in active.data.splines) if active.data.splines else 0
    source.label(text='Source points: %d' % count_points)

    sim = layout.box()
    sim.label(text='Dynamic Physical Preview', icon='PLAY')
    row = sim.row(align=True)
    row.prop(st, 'live_update', text='Live')
    row.prop(st, 'preview_playing', text='Play')
    row.prop(st, 'preview_time_scale', text='Time')
    row = sim.row(align=True)
    row.prop(st, 'preview_speed', text='Speed')
    row.prop(st, 'preview_acceleration', text='Acceleration')
    row = sim.row(align=True)
    op = row.operator('wot_segment.physical_motion', text='← Reverse'); op.action = 'REVERSE'; op.curve_name = active.name
    op = row.operator('wot_segment.physical_motion', text='Accelerate →'); op.action = 'ACCEL'; op.curve_name = active.name
    op = row.operator('wot_segment.physical_motion', text='Brake'); op.action = 'BRAKE'; op.curve_name = active.name
    op = row.operator('wot_segment.physical_motion', text='Coast'); op.action = 'COAST'; op.curve_name = active.name
    row = sim.row(align=True)
    op = row.operator('wot_segment.physical_settle', text='Settle', icon='PHYSICS'); op.curve_name = active.name
    op = row.operator('wot_segment.physical_reset', text='Reset', icon='LOOP_BACK'); op.curve_name = active.name
    op = row.operator('wot_segment.rebuild_physical_preview', text='Rebuild Geometry', icon='FILE_REFRESH'); op.curve_name = active.name

    target_len = float(active.get('wot_physical_target_length', 0.0) or 0.0)
    solved_len = float(active.get('wot_physical_solver_length', 0.0) or 0.0)
    if target_len > 0.0:
        sim.label(text='Spring rest %.3f m | Current %.3f m | Δ %.3f m' % (target_len, solved_len, solved_len - target_len))
    hint = sim.row(); hint.enabled = False
    hint.label(text='Static geometry is XML-driven. Acceleration controls are preview-only and are not exported.')
    cache = sim.row(); cache.enabled = False
    cache.label(text='WoT may cache item-def XML; cache must be bypassed/invalidated when testing exports in game.', icon='INFO')


class VIEW3D_PT_wot_segmented_chassis(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'WoT Chassis'
    bl_label = 'Track Editor'

    @classmethod
    def poll(cls, context):
        return track_data.find_chassis(context.active_object) is not None

    def draw(self, context):
        layout = self.layout
        chassis = track_data.find_chassis(context.active_object)
        if chassis is None:
            return

        header = layout.box()
        row = header.row(align=True)
        row.label(text='Chassis', icon='ARMATURE_DATA')
        row.label(text=chassis.name)
        source = str(chassis.get('bw_model_resource_path', '') or '')
        if source:
            header.label(text=source, icon='FILE_3D')

        # LOD-like representation selector requested by the authoring workflow.
        # Only the selected representation is visible in the viewport.
        mode_box = layout.box()
        mode_box.label(text='Track Representation')
        mode_box.row(align=True).prop(chassis, 'wot_track_representation', expand=True)

        mode = str(getattr(chassis, 'wot_track_representation', physical_data.REP_SPLINE) or physical_data.REP_SPLINE)
        if mode == physical_data.REP_VISUAL:
            # The chassis/simple visual is edited directly in Blender; no extra
            # N-panel controls are required in this mode.
            return
        if mode == physical_data.REP_PHYSICAL:
            _draw_physical_editor(layout, context, chassis)
            return

        _draw_spline_editor(layout, context, chassis, source)


classes = (VIEW3D_PT_wot_segmented_chassis,)
