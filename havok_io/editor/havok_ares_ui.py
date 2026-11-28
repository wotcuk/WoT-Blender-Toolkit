# -*- coding: utf-8 -*-
"""Havok Editor Export & Physics workspace V1, additive to the existing Havok editor.

No native Havok format writes occur here. This module edits only the exact
scene Custom Properties consumed by the already installed Fresh and V2 native
exporters; export remains the original export_scene.bigworld_havok operator.
"""
import json
import math

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatVectorProperty
from . import havok_editor_ui as ui
from . import havok_authoring as author


VERSION = '1.0'


def _root(context):
    ob = context.object
    if ob is None:
        return None
    return ui.root_of(ob)


def _body(context):
    root = _root(context)
    if root is None:
        return None
    ob = context.object
    if ob.get('hk_editor_kind') == 'BODY':
        return ob
    return ui.body_of(ob)


def _pipeline_get(root):
    return 1 if bool(root.get('hk_source_extended_native', False)) else 0


def _pipeline_set(root, value):
    root['hk_source_extended_native'] = bool(value == 1)


def _aux_get(root):
    return str(root.get('hk_fresh_auxiliary_mode', '')).upper() == 'ACTIVE'


def _aux_set(root, enabled):
    if enabled:
        root['hk_fresh_auxiliary_mode'] = 'ACTIVE'
    elif 'hk_fresh_auxiliary_mode' in root:
        del root['hk_fresh_auxiliary_mode']


def _motion_get(body):
    v = int(body.get('hk_fresh_aux_motion_type', ui.motion_type(body)))
    return 1 if v == 1 else 0


def _assign_motion(body, value):
    mt = 1 if int(value) == 1 else 0
    if body.get('hk_editor_kind') != 'BODY':
        raise ValueError('Target must be a BODY')
    fields = json.loads(body.get('hk_editor_fields', '{}'))
    key = fields.get('motionType')
    if key:
        body[key] = mt
    # Keep the fallback (used by Fresh) and native imported record consistent.
    record = json.loads(body.get('hk_editor_record', '{}'))
    record['motion_type'] = mt
    record.setdefault('values', {})['motionType'] = mt
    body['hk_editor_record'] = json.dumps(record, ensure_ascii=False)
    body['hk_fresh_aux_motion_type'] = mt
    if mt == 0:
        body['hk_fresh_aux_linear_velocity_havok'] = (0.0, 0.0, 0.0)


def _motion_set(body, value):
    _assign_motion(body, value)


def _speed_get(body):
    v = body.get('hk_fresh_aux_linear_velocity_havok', (0.0, 0.0, 0.0))
    try:
        return tuple(float(v[i]) for i in range(3))
    except (IndexError, TypeError, ValueError):
        return (0.0, 0.0, 0.0)


def _speed_set(body, value):
    v = tuple(float(x) for x in value)
    if len(v) != 3 or not all(math.isfinite(x) for x in v):
        raise ValueError('Finite Havok XYZ velocity required')
    if _motion_get(body) == 0 and any(abs(x) > 1e-8 for x in v):
        raise ValueError('Static helper must have zero velocity')
    body['hk_fresh_aux_linear_velocity_havok'] = v


def _main_bodies(root):
    return [o for o in root.children_recursive
            if o.get('hk_editor_kind') == 'BODY']


def preflight(root):
    """Read-only scene guard; returns (status text, details); no file writes."""
    if not root or not root.get('wot_havok_root'):
        raise ValueError('Select a Havok resource root or child')
    if _pipeline_get(root) == 1:
        if root.get('wot_havok_procedural_no_source'):
            raise ValueError('SOURCE_EXTENDED requires a Normal imported source')
        from . import havok_fresh_extended
        if not hasattr(havok_fresh_extended, 'export_source_extended'):
            raise ValueError('SOURCE_EXTENDED exporter is not installed')
        from . import core
        if not root.get('wot_havok_stored_source_text'):
            # Imported Source may be on child nodes in some import flows.
            owners = [root] + list(root.children_recursive)
            if not any(o.get('wot_havok_stored_source_text') for o in owners):
                raise ValueError('No embedded native source on imported resource')
        return 'SOURCE_EXTENDED ready', 'Original native geometry/Body guard enabled'
    if not _aux_get(root):
        return 'Fresh ready', 'Auxiliary mode disabled; legacy Fresh route retained'
    if str(root.get('hk_fresh_export_mode', 'AUTO')).upper() == 'MULTI':
        raise ValueError('ACTIVE mode is not compatible with MULTI export')
    bodies = _main_bodies(root)
    dyn = [b for b in bodies if ui.motion_type(b) == 2]
    helper = [b for b in bodies if bool(b.get('hk_fresh_auxiliary_body'))]
    if len(dyn) != 1:
        raise ValueError('ACTIVE requires exactly one Dynamic Body (found %d)' % len(dyn))
    if len(helper) != 1 or helper[0] in dyn:
        raise ValueError('Exactly one separate helper Body must be tagged')
    if len(bodies) != 2:
        raise ValueError('ACTIVE currently supports only 1 Dynamic + 1 Helper Body')
    mt = ui.motion_type(helper[0])
    if mt not in (0, 1) or mt != _motion_get(helper[0]):
        raise ValueError('Helper motion values are inconsistent')
    v = _speed_get(helper[0])
    if mt == 0 and any(abs(x) > 1e-8 for x in v):
        raise ValueError('Static helper cannot have a starting speed')
    from . import havok_fresh_export
    groups = havok_fresh_export._convex_groups(root, helper[0])
    if not (1 <= len(groups) <= 16):
        raise ValueError('Helper needs 1..16 valid convex collision pieces')
    return 'ACTIVE helper ready', '%s, %d convex pieces, Havok Y velocity %.3f m/s' % (
        'Keyframed' if mt == 1 else 'Static', len(groups), v[1])


class ARES_OT_create_helper(bpy.types.Operator):
    bl_idname = 'object.ares_havok_create_helper'
    bl_label = 'Create helper Body + convex'
    bl_description = 'Add one Fresh auxiliary Body and a default editable convex collision cube'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return _root(context) is not None and context.mode == 'OBJECT'

    def execute(self, context):
        root = _root(context)
        bodies = _main_bodies(root)
        if any(b.get('hk_fresh_auxiliary_body') for b in bodies):
            self.report({'ERROR'}, 'A helper already exists; select and edit it')
            return {'CANCELLED'}
        if len(bodies) != 1 or ui.motion_type(bodies[0]) != 2:
            self.report({'ERROR'}, 'First prepare exactly one Dynamic main Body')
            return {'CANCELLED'}
        try:
            helper = author.add(context, root, 'BODIES')
            _assign_motion(helper, 0)
            helper['hk_fresh_auxiliary_body'] = True
            helper['hk_author_label'] = 'Physics Helper'
            root['hk_fresh_auxiliary_mode'] = 'ACTIVE'
            # author.add selects the new Body; the next Part belongs to that Body.
            hull = author.add(context, root, 'PARTS')
            hull['hk_author_label'] = 'Helper Convex'
            self.report({'INFO'}, 'Helper + convex created. Edit cube, choose Static/Keyframed, then Preflight.')
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc)[:230])
            return {'CANCELLED'}


class ARES_OT_tag_helper(bpy.types.Operator):
    bl_idname = 'object.ares_havok_tag_helper'
    bl_label = 'Use this Body as helper'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return _body(context) is not None and context.mode == 'OBJECT'

    def execute(self, context):
        root = _root(context)
        body = _body(context)
        if body.get('hk_game_active_body'):
            self.report({'ERROR'}, 'The active Dynamic game Body cannot be a helper')
            return {'CANCELLED'}
        if not body.get('hk_author_draft') and not ui.record(body).get('motion_switchable'):
            self.report({'ERROR'}, 'This imported native Body is not motion-switchable')
            return {'CANCELLED'}
        for other in _main_bodies(root):
            if other is not body and other.get('hk_fresh_auxiliary_body'):
                del other['hk_fresh_auxiliary_body']
        _assign_motion(body, 0)
        body['hk_fresh_auxiliary_body'] = True
        root['hk_fresh_auxiliary_mode'] = 'ACTIVE'
        self.report({'INFO'}, 'Helper assigned. Add a Convex Part to this Body if absent.')
        return {'FINISHED'}


class ARES_OT_preflight(bpy.types.Operator):
    bl_idname = 'object.ares_havok_preflight'
    bl_label = 'Check export setup'
    bl_description = 'Read-only validation of selected native export route and helper geometry'

    @classmethod
    def poll(cls, context):
        return _root(context) is not None and context.mode == 'OBJECT'

    def execute(self, context):
        try:
            status, detail = preflight(_root(context))
            print('[HAVOK UI CHECK] PASS | %s | %s' % (status, detail))
            self.report({'INFO'}, status + ': ' + detail)
            return {'FINISHED'}
        except Exception as exc:
            print('[HAVOK UI CHECK] FAIL | ' + str(exc))
            self.report({'ERROR'}, str(exc)[:230])
            return {'CANCELLED'}


class HK_PT_ares_export(bpy.types.Panel):
    bl_label = 'Export & Physics'
    bl_idname = 'VIEW3D_PT_ares_havok_export'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Havok'
    bl_parent_id = 'VIEW3D_PT_hk_source_editor'

    @classmethod
    def poll(cls, context):
        return _root(context) is not None

    def draw(self, context):
        root = _root(context)
        layout = self.layout
        if 'hk_v30_rigid_settings' in root:
            layout.label(text='V34 semantic export', icon='MOD_PHYSICS')
        else:
            layout.label(text='Legacy Fresh compatibility', icon='INFO')
            # Existing projects still need this authoring property when they
            # contain both Surface and Part representations; no file options.
            layout.prop(root, 'hk_fresh_geometry_source', text='Geometry')
            layout.prop(root, 'ares_active_helper', text='Active helper Body', toggle=True)
        row = layout.row(align=True)
        row.enabled = context.mode == 'OBJECT'
        row.operator('export_scene.bigworld_havok', text='Export .havok', icon='EXPORT')


class HK_PT_ares_helper(bpy.types.Panel):
    bl_label = 'Static / Keyframed Helper'
    bl_idname = 'VIEW3D_PT_ares_havok_helper'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Havok'
    bl_parent_id = 'VIEW3D_PT_ares_havok_export'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        root = _root(context)
        return root is not None and _pipeline_get(root) == 0

    def draw(self, context):
        root = _root(context)
        layout = self.layout
        bodies = _main_bodies(root)
        helpers = [b for b in bodies if b.get('hk_fresh_auxiliary_body')]
        body = _body(context)
        if helpers:
            active = helpers[0]
            layout.label(text='Helper: ' + active.name, icon='OBJECT_DATA')
            if len(helpers) != 1:
                layout.label(text='Multiple tagged helpers detected!', icon='ERROR')
            if body != active:
                row = layout.row()
                row.operator('object.hk_related', text='Select helper', icon='RESTRICT_SELECT_OFF').target = active.name
            else:
                layout.prop(body, 'ares_helper_motion', text='Motion')
                if _motion_get(body) == 1:
                    layout.prop(body, 'ares_helper_velocity', text='Speed XYZ')
                    layout.label(text='+Y = Up, native Havok coordinates')
                else:
                    layout.label(text='Static: velocity is always zero')
                hulls = [o for o in body.children_recursive if
                         o.type == 'MESH' and o.get('hk_editor_kind') == 'CONVEX']
                layout.label(text='%d convex mesh(es) under Body' % len(hulls))
                layout.label(text='Edit meshes in Blender, then Check')
        else:
            layout.label(text='No helper Body assigned', icon='INFO')
            if len(bodies) == 1 and ui.motion_type(bodies[0]) == 2:
                row = layout.row()
                row.enabled = context.mode == 'OBJECT'
                row.operator('object.ares_havok_create_helper', icon='ADD')
            if body is not None and not body.get('hk_game_active_body'):
                row = layout.row()
                row.enabled = context.mode == 'OBJECT'
                row.operator('object.ares_havok_tag_helper', icon='CHECKMARK')
        layout.label(text='Runtime movement tested in WoT', icon='CHECKMARK')


_CLASSES = (ARES_OT_create_helper, ARES_OT_tag_helper,
            ARES_OT_preflight)


def register():
    bpy.types.Object.ares_export_pipeline = EnumProperty(
        name='Export Writer',
        items=[('FRESH', 'Fresh TAG0', 'Generate a fresh TAG0 graph from Blender geometry'),
               ('SOURCE', 'Source Extended', 'Preserve imported native Body and collision data')],
        get=_pipeline_get, set=_pipeline_set)
    bpy.types.Object.ares_active_helper = BoolProperty(
        name='Active helper', description='Graft one Static or Keyframed helper into active destruction physics',
        get=_aux_get, set=_aux_set)
    bpy.types.Object.ares_helper_motion = EnumProperty(
        name='Helper Motion',
        items=[('STATIC', 'Static', 'Motion type 0, no velocity'),
               ('KEYFRAMED', 'Keyframed', 'Motion type 1, uses initial native velocity')],
        get=_motion_get, set=_motion_set)
    bpy.types.Object.ares_helper_velocity = FloatVectorProperty(
        name='Helper Velocity (Havok)', size=3, subtype='XYZ', precision=3,
        description='Native Havok axes: +Y is up, units m/s',
        get=_speed_get, set=_speed_set)
    try:
        for cls in _CLASSES:
            bpy.utils.register_class(cls)
    except Exception:
        for cls in reversed(_CLASSES):
            if getattr(cls, 'is_registered', False):
                bpy.utils.unregister_class(cls)
        for key in ('ares_export_pipeline', 'ares_active_helper',
                    'ares_helper_motion', 'ares_helper_velocity'):
            if hasattr(bpy.types.Object, key):
                delattr(bpy.types.Object, key)
        raise
    print('[HAVOK UI] Export workspace registered')


def unregister():
    for cls in reversed(_CLASSES):
        if getattr(cls, 'is_registered', False):
            bpy.utils.unregister_class(cls)
    for key in ('ares_export_pipeline', 'ares_active_helper',
                'ares_helper_motion', 'ares_helper_velocity'):
        if hasattr(bpy.types.Object, key):
            delattr(bpy.types.Object, key)
