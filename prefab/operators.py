# -*- coding: utf-8 -*-
import json
import os
import traceback
from pathlib import Path
import bpy
from bpy_extras.io_utils import ImportHelper, ExportHelper

from .importer import import_prefab
from .animation_runtime import find_prefab_root, activate_state
from .constants import (
    FRAME_ORIGIN, PREFAB_RAW_TYPE, ROOT_SERIALIZED_UUID,
    PROP_MODEL_OWNER_UUID,
)
from .editor import (
    add_sequence, delete_sequence,
    add_state, add_content, animation_targets, rename_prefab_root,
    update_sequence_settings, update_animator_layer, add_animator_layer, set_sequence_active_layer,
    add_parameter, add_parameter_key, update_parameter_header,
    add_transform_channels, update_track_target,
    add_look_at, update_look_at_raw,
    delete_state, delete_track, delete_look_at, delete_parameter,
    delete_parameter_key, delete_animator_layer, delete_stateless_sound,
)
from .raw_storage import load_raw_prefab, update_raw_prefab, store_raw_prefab
from .resource import (
    is_root_object, set_selected_content, toggle_ui, set_active_state,
    create_resource_collection, mirror_game_object, instance_id, resource_from_object,
    root_from_object, object_uuid, selected_game_object_uuid,
)
from .schema import (
    find_layer, find_sequence, find_animator, index_game_objects,
    layer_contents, property_path, walk_game_objects, layer_is_base,
)
from .proxies import build_proxies, state_proxy, track_proxy
from .live_edit import resolve_animation, ensure_look_at, resolve_node_binding
from .gameobject import (
    add_game_object, reparent_game_object, detach_subtree, fresh_uuid,
    KIND_TRANSFORM, KIND_REPLICATED_TRANSFORM, KIND_SOUND, KIND_PARTICLE,
    KIND_DYNAMIC_MODEL, KIND_COLLISION_MODEL, KIND_VISIBILITY_POINT, KIND_NODE_LEADER,
)
from .model_import import import_dynamic_model, model_resource_path_from_file
from .exporter import export_prefab
from .resource import is_resource_collection, root_object, source_path
from .time_fields import (
    draw_seconds_frames, float_frames_getter, float_frames_setter,
    string_frames_getter, string_frames_setter,
)
from .schema_catalog import (
    PARAMETER_CATALOG, parameter_entries, parameter_meta,
    boolean_entries, is_virtual_parameter,
)


def _selected_prefab_root(context):
    """Return the prefab resource root for ANY selected object inside it.

    The N-panel remains usable while editing a model child / Armature / PoseBone.
    """
    return root_from_object(context.active_object)


class PREFAB_OT_new_resource(bpy.types.Operator):
    bl_idname = 'wot_prefab.new_resource'
    bl_label = 'New WoT Prefab Resource'
    bl_description = 'Create an empty editable WoT .prefab resource Collection and its root CGF GameObject'
    bl_options = {'REGISTER', 'UNDO'}

    resource_name: bpy.props.StringProperty(name='Prefab File', default='New.prefab')
    root_name: bpy.props.StringProperty(name='Root GameObject', default='Root')
    version: bpy.props.IntProperty(name='Version', default=5, min=0)
    version_modules_json: bpy.props.StringProperty(name='versionModules', default='{}')
    create_root_transform: bpy.props.BoolProperty(name='Root Transform', default=True)
    create_sequence: bpy.props.BoolProperty(name='Create Sequence', default=True)

    # The first Sequence layer is always the unnamed Base layer in the verified corpus.
    initial_state_duration: bpy.props.FloatProperty(name='Duration', default=1.0, min=0.001)
    initial_state_duration_frames: bpy.props.IntProperty(
        name='Duration Frames', min=1,
        get=float_frames_getter('initial_state_duration', min_frames=1),
        set=float_frames_setter('initial_state_duration', min_seconds=0.001),
    )
    sequence_auto_start: bpy.props.BoolProperty(name='Auto Start', default=False)
    sequence_speed: bpy.props.StringProperty(name='Speed', default='1')
    state_loop: bpy.props.BoolProperty(name='Loop', default=False)
    state_pause_on_end: bpy.props.BoolProperty(name='Pause on End', default=True)
    state_always_enabled: bpy.props.BoolProperty(name='Always Enabled', default=False)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        layout = self.layout

        file_box = layout.box()
        file_box.label(text='Prefab Resource', icon='OUTLINER_COLLECTION')
        # This is a new resource *name*, not an existing file path.
        file_box.prop(self, 'resource_name')
        file_box.label(text='__type__: %s' % PREFAB_RAW_TYPE)
        row = file_box.row(align=True)
        row.prop(self, 'version')
        row.prop(self, 'version_modules_json')

        root_box = layout.box()
        root_box.label(text='objects Root GameObject', icon='OUTLINER_OB_EMPTY')
        root_box.prop(self, 'root_name')
        root_box.prop(self, 'create_root_transform')

        seq_box = layout.box()
        seq_box.prop(self, 'create_sequence')
        if self.create_sequence:
            seq_box.label(text='Initial BW::SequenceComponent', icon='NLA')
            seq_box.label(text='Base Sequence (unnamed first layer)', icon='NLA')
            draw_seconds_frames(seq_box, self, 'initial_state_duration', 'initial_state_duration_frames', 'Duration')
            seq_box.prop(self, 'sequence_speed')
            row = seq_box.row(align=True)
            row.prop(self, 'sequence_auto_start')
            row.prop(self, 'state_always_enabled')
            row = seq_box.row(align=True)
            row.prop(self, 'state_loop')
            row.prop(self, 'state_pause_on_end')

        layout.label(
            text='All values have valid defaults; press OK to create immediately.',
            icon='INFO'
        )

    def execute(self, context):
        name = (self.resource_name or 'New.prefab').strip()
        if not name.lower().endswith('.prefab'):
            name += '.prefab'
        root_name = (self.root_name or 'Root').strip() or 'Root'

        try:
            version_modules = json.loads(self.version_modules_json or '{}')
            if not isinstance(version_modules, dict):
                raise ValueError('versionModules must be a JSON object')
        except Exception as exc:
            self.report({'ERROR'}, 'Invalid versionModules JSON: %s' % exc)
            return {'CANCELLED'}

        components = {}
        if self.create_root_transform:
            components['cgf::TransformComponent'] = {}

        if self.create_sequence:
            components['BW::SequenceComponent'] = {
                'activeLayer': 1,
                'autoStart': bool(self.sequence_auto_start),
                'layers': [{
                    'alwaysEnabled': bool(self.state_always_enabled),
                    'duration': max(0.001, float(self.initial_state_duration)),
                    'loop': bool(self.state_loop),
                    'pauseOnEnd': bool(self.state_pause_on_end),
                    'tracks': [],
                }],
                'speed': str(self.sequence_speed or '1'),
            }

        data = {
            '__type__': PREFAB_RAW_TYPE,
            'objects': {
                'components': components,
                'name': root_name,
                'uuid': ROOT_SERIALIZED_UUID,
            },
            'version': int(self.version),
            'versionModules': version_modules,
        }
        collection = create_resource_collection(context, name, data, '')
        root = bpy.data.objects.new(root_name, None)
        collection.objects.link(root)
        root.empty_display_type = 'PLAIN_AXES'
        root.empty_display_size = 0.35
        mirror_game_object(root, data['objects'])
        store_raw_prefab(root, data, collection.wot_prefab_resource.instance_id, name)
        try:
            build_proxies(root, data)
        except Exception:
            pass
        if self.create_sequence:
            try:
                activate_state(root, ROOT_SERIALIZED_UUID, 'default', False)
            except Exception:
                set_active_state(root, ROOT_SERIALIZED_UUID, 'default')
        for obj in context.selected_objects:
            obj.select_set(False)
        root.select_set(True)
        context.view_layer.objects.active = root
        self.report({'INFO'}, 'Created WoT prefab resource: %s' % collection.name)
        return {'FINISHED'}


class IMPORT_OT_wot_prefab(bpy.types.Operator, ImportHelper):
    bl_idname = 'import_scene.wot_prefab'
    bl_label = 'World of Tanks Prefab'
    bl_options = {'REGISTER', 'UNDO'}
    filename_ext = '.prefab'
    filter_glob: bpy.props.StringProperty(default='*.prefab', options={'HIDDEN'})

    def execute(self, context):
        try:
            root, warning = import_prefab(self.filepath, context)
            if warning:
                self.report({'WARNING'}, warning)
            self.report({'INFO'}, 'WoT prefab imported: %s' % root.name)
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, 'Prefab import failed: %s' % exc)
            return {'CANCELLED'}


class PREFAB_OT_activate_layer(bpy.types.Operator):
    bl_idname = 'wot_prefab.activate_layer'
    bl_label = 'Activate Prefab State'
    bl_options = {'REGISTER', 'UNDO'}
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context) or find_prefab_root(context.active_object)
        if root is None:
            self.report({'ERROR'}, 'No WoT prefab selected')
            return {'CANCELLED'}
        n = activate_state(root, self.sequence_uuid, self.layer_name, False)
        set_selected_content(root, '')
        self.report({'INFO'}, '%s: %d Blender Action target(s)' % (self.layer_name, n))
        return {'FINISHED'}


class PREFAB_OT_set_sequence_default_layer(bpy.types.Operator):
    bl_idname = 'wot_prefab.set_sequence_default_layer'
    bl_label = 'Set Game Default Layer'
    bl_description = 'Write this layer to BW::SequenceComponent.activeLayer (1-based game format)'
    bl_options = {'REGISTER', 'UNDO'}
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            set_sequence_active_layer(root, self.sequence_uuid, self.layer_name)
            build_proxies(root, load_raw_prefab(root))
            self.report({'INFO'}, 'Game default layer updated')
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_toggle_section(bpy.types.Operator):
    bl_idname = 'wot_prefab.toggle_section'
    bl_label = 'Expand/Collapse Prefab Section'
    key: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        toggle_ui(root, self.key.lower())
        return {'FINISHED'}


class PREFAB_OT_select_content(bpy.types.Operator):
    bl_idname = 'wot_prefab.select_content'
    bl_label = 'Select Prefab State Item'
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        set_selected_content(root, '%s|%s|%d' % (self.sequence_uuid, self.layer_name, self.track_index))
        return {'FINISHED'}


class PREFAB_OT_edit_root(bpy.types.Operator):
    bl_idname = 'wot_prefab.edit_root'
    bl_label = 'Edit Prefab Root'
    bl_options = {'REGISTER', 'UNDO'}
    resource_name: bpy.props.StringProperty(name='Prefab File')
    root_name: bpy.props.StringProperty(name='objects Root Name')

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        resource = resource_from_object(root)
        self.resource_name = resource.name if resource is not None else 'Prefab.prefab'
        try:
            self.root_name = load_raw_prefab(root)['objects'].get('name') or root.name
        except Exception:
            self.root_name = root.name
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        # Renaming a prefab resource is not selecting an input prefab file.
        self.layout.prop(self, 'resource_name')
        self.layout.prop(self, 'root_name')
        self.layout.label(text='Collection = .prefab resource, Empty = data["objects"] root.', icon='INFO')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            resource = resource_from_object(root)
            if resource is not None:
                name = (self.resource_name or resource.name).strip() or resource.name
                if not name.lower().endswith('.prefab'):
                    name += '.prefab'
                resource.name = name
            rename_prefab_root(root, self.root_name)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}



class PREFAB_OT_add_sequence(bpy.types.Operator):
    bl_idname = 'wot_prefab.add_sequence'
    bl_label = 'Add Sequence Component'
    bl_description = 'Add BW::SequenceComponent to the currently selected prefab GameObject'
    bl_options = {'REGISTER', 'UNDO'}

    owner_uuid: bpy.props.StringProperty(options={'HIDDEN'})
    duration: bpy.props.FloatProperty(name='Base Duration', default=1.0, min=0.001)
    duration_frames: bpy.props.IntProperty(
        name='Base Duration Frames', min=1,
        get=float_frames_getter('duration', min_frames=1),
        set=float_frames_setter('duration', min_seconds=0.001),
    )
    auto_start: bpy.props.BoolProperty(name='Auto Start', default=False)
    speed: bpy.props.StringProperty(name='Speed', default='1')
    loop: bpy.props.BoolProperty(name='Loop', default=False)
    pause_on_end: bpy.props.BoolProperty(name='Pause on End', default=True)
    always_enabled: bpy.props.BoolProperty(name='Always Enabled', default=False)

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        if root is None:
            self.report({'ERROR'}, 'No WoT prefab selected')
            return {'CANCELLED'}

        uid = selected_game_object_uuid(context) or object_uuid(root)
        if not uid:
            self.report({'ERROR'}, 'Select a serialized prefab GameObject first')
            return {'CANCELLED'}

        try:
            data = load_raw_prefab(root)
            node = index_game_objects(data['objects']).get(uid)
            if node is None:
                raise RuntimeError('Selected prefab GameObject was not found in raw data')
            if isinstance((node.get('components') or {}).get('BW::SequenceComponent'), dict):
                raise RuntimeError(
                    'Selected GameObject already owns a Sequence. '
                    'Select another prefab GameObject before pressing + Sequence.'
                )
            self.owner_uuid = uid
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

        return context.window_manager.invoke_props_dialog(self, width=430)

    def draw(self, context):
        root = _selected_prefab_root(context)
        name = '<selected GameObject>'
        try:
            data = load_raw_prefab(root)
            node = index_game_objects(data['objects']).get(self.owner_uuid) or {}
            name = node.get('name') or name
        except Exception:
            pass

        layout = self.layout
        box = layout.box()
        box.label(text='Owner: %s' % name, icon='OUTLINER_OB_EMPTY')
        box.label(text='Creates BW::SequenceComponent with an unnamed Base layer.', icon='INFO')
        draw_seconds_frames(box, self, 'duration', 'duration_frames', 'Base Duration')
        box.prop(self, 'speed')
        row = box.row(align=True)
        row.prop(self, 'auto_start')
        row.prop(self, 'always_enabled')
        row = box.row(align=True)
        row.prop(self, 'loop')
        row.prop(self, 'pause_on_end')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            uid = add_sequence(
                root, self.owner_uuid,
                duration=self.duration,
                auto_start=self.auto_start,
                speed=self.speed,
                loop=self.loop,
                pause_on_end=self.pause_on_end,
                always_enabled=self.always_enabled,
            )
            try:
                activate_state(root, uid, 'default', False)
            except Exception:
                set_active_state(root, uid, 'default')
            self.report({'INFO'}, 'BW::SequenceComponent created')
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_add_state(bpy.types.Operator):
    bl_idname = 'wot_prefab.add_state'
    bl_label = 'Add Prefab State'
    bl_options = {'REGISTER', 'UNDO'}
    sequence_uuid: bpy.props.StringProperty()
    state_name: bpy.props.StringProperty(name='Name', default='')
    duration: bpy.props.FloatProperty(name='Duration', default=1.0, min=0.001)
    duration_frames: bpy.props.IntProperty(
        name='Duration Frames', min=1,
        get=float_frames_getter('duration', min_frames=1),
        set=float_frames_setter('duration', min_seconds=0.001),
    )

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        self.layout.prop(self, 'state_name')
        draw_seconds_frames(self.layout, self, 'duration', 'duration_frames', 'Duration')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            name = add_state(root, self.sequence_uuid, self.state_name, self.duration)
            build_proxies(root, load_raw_prefab(root))
            # A newly created state becomes the actual Blender state immediately:
            # clear any Actions left from opening/closing, then move to frame 0.
            activate_state(root, self.sequence_uuid, name, False)
            set_selected_content(root, '')
            self.report({'INFO'}, 'State added: %s' % name)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_edit_state(bpy.types.Operator):
    bl_idname = 'wot_prefab.edit_state'
    bl_label = 'Edit Sequence State'
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    proxy_name: bpy.props.StringProperty(options={'HIDDEN'})
    is_base_layer: bpy.props.BoolProperty(options={'HIDDEN'}, default=False)

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        p = state_proxy(root, self.sequence_uuid, self.layer_name) if root else None
        if p is not None:
            self.proxy_name = p.name
        self.is_base_layer = False
        if root is not None:
            try:
                _owner, seq = find_sequence(load_raw_prefab(root), self.sequence_uuid)
                for i, layer in enumerate((seq or {}).get('layers', []) or []):
                    if (layer.get('name') or 'default') == self.layer_name:
                        self.is_base_layer = layer_is_base(layer, i)
                        break
            except Exception:
                pass
        return context.window_manager.invoke_props_dialog(self, width=380)

    def draw(self, context):
        p = bpy.data.objects.get(self.proxy_name) if self.proxy_name else None
        if p is None:
            self.layout.label(text='State proxy unavailable', icon='ERROR')
            return
        if self.is_base_layer:
            self.layout.label(text='Base Sequence', icon='NLA')
            self.layout.label(text='The first layer is unnamed in the prefab and cannot be renamed or deleted.', icon='INFO')
        else:
            self.layout.prop(p, 'wot_prefab_state_name', text='State Name')
        draw_seconds_frames(self.layout, p, 'wot_prefab_state_duration', 'wot_prefab_state_duration_frames', 'Duration')
        self.layout.prop(p, 'wot_prefab_state_loop', text='Loop')
        self.layout.prop(p, 'wot_prefab_state_pause_on_end', text='Pause on End')
        self.layout.prop(p, 'wot_prefab_state_always_enabled', text='Always Enabled')
        self.layout.label(text='These are live working-prefab fields.', icon='LINKED')

    def execute(self, context):
        return {'FINISHED'}


class PREFAB_OT_edit_sequence(bpy.types.Operator):
    bl_idname = 'wot_prefab.edit_sequence'
    bl_label = 'Edit Sequence Component'
    bl_options = {'REGISTER', 'UNDO'}
    sequence_uuid: bpy.props.StringProperty()
    owner_name: bpy.props.StringProperty(name='Owner GO Name')
    auto_start: bpy.props.BoolProperty(name='Auto Start')
    speed: bpy.props.StringProperty(name='Speed')
    run_client: bpy.props.BoolProperty(name='Client', default=True)
    run_server: bpy.props.BoolProperty(name='Server', default=True)

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        owner, seq = find_sequence(load_raw_prefab(root), self.sequence_uuid)
        if owner is None:
            return {'CANCELLED'}
        self.owner_name = owner.get('name') or ''
        self.auto_start = bool(seq.get('autoStart', False))
        self.speed = str(seq.get('speed', '1'))
        disabled = set(str(x) for x in (seq.get('disabledDomains', []) or []))
        self.run_client = 'Client' not in disabled
        self.run_server = 'Server' not in disabled
        return context.window_manager.invoke_props_dialog(self, width=380)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'owner_name')
        row = layout.row(align=True)
        row.prop(self, 'auto_start')
        row.prop(self, 'speed')
        box = layout.box()
        box.label(text='Runtime Domains', icon='WORLD')
        row = box.row(align=True)
        row.prop(self, 'run_client', toggle=True)
        row.prop(self, 'run_server', toggle=True)
        box.label(text='Unchecked domains are written to disabledDomains.', icon='INFO')

    def execute(self, context):
        root = _selected_prefab_root(context)
        try:
            _owner, seq = find_sequence(load_raw_prefab(root), self.sequence_uuid)
            existing = list((seq or {}).get('disabledDomains', []) or [])
            disabled = [str(x) for x in existing if str(x) not in {'Client', 'Server'}]
            if not self.run_client:
                disabled.append('Client')
            if not self.run_server:
                disabled.append('Server')
            update_sequence_settings(root, self.sequence_uuid, self.owner_name, self.auto_start, self.speed, disabled)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}



_BONE_ENUM_PREFIX = 'B:'


def _bone_enum_id(model_uuid, bone_index):
    compact = str(model_uuid or '').replace('-', '')
    return '%s%s:%d' % (_BONE_ENUM_PREFIX, compact, int(bone_index))


def _parse_bone_enum_id(value):
    text = str(value or '')
    if not text.startswith(_BONE_ENUM_PREFIX):
        return None
    try:
        compact, index_text = text[len(_BONE_ENUM_PREFIX):].rsplit(':', 1)
        return compact, int(index_text)
    except Exception:
        return None


def _live_unserialized_bone_items(root):
    """List every imported-model PoseBone not already represented by NodeLeader.

    Merely opening the dropdown must NOT modify prefab JSON. These rows use a
    compact virtual enum id and are materialized to a real NodeLeader UUID only
    if the user actually selects one.
    """
    if root is None:
        return []
    try:
        data = load_raw_prefab(root)
        from .live_edit import model_scene_status
        statuses = model_scene_status(root, data)
    except Exception:
        return []

    result = []
    for status in statuses:
        arm = status.get('armature')
        model_uuid = str(status.get('uuid') or '')
        if arm is None or not model_uuid:
            continue

        represented = _nodeleader_nodes_for_model(data, model_uuid)
        model_label = status.get('name') or arm.name
        try:
            bones = list(arm.pose.bones)
        except Exception:
            bones = []

        for i, pbone in enumerate(bones):
            if pbone.name in represented:
                continue
            result.append((
                _bone_enum_id(model_uuid, i),
                'Bone: %s / %s' % (model_label, pbone.name),
                'Imported model bone; selecting it creates BW::NodeLeaderComponent + BW::StartAtNodeTransformComponent',
            ))
    return result


def _materialize_target_identifier(root, value):
    """Turn a virtual imported-bone enum id into a serialized NodeLeader UUID."""
    parsed = _parse_bone_enum_id(value)
    if parsed is None:
        return '' if value == 'NONE' else str(value or '')

    compact_uuid, bone_index = parsed
    try:
        data = load_raw_prefab(root)
        from .live_edit import model_scene_status
        statuses = model_scene_status(root, data)
    except Exception:
        return ''

    for status in statuses:
        model_uuid = str(status.get('uuid') or '')
        if model_uuid.replace('-', '') != compact_uuid:
            continue
        arm = status.get('armature')
        if arm is None:
            return ''
        try:
            bones = list(arm.pose.bones)
            if bone_index < 0 or bone_index >= len(bones):
                return ''
            return _ensure_posebone_prefab_target(root, bones[bone_index])
        except Exception:
            return ''
    return ''


def _animation_target_items(self, context):
    root = _selected_prefab_root(context)
    if root is None:
        return [('NONE', 'No prefab root selected', '')]

    # First: real serialized GameObjects / existing NodeLeaders.
    items = list(animation_targets(root))

    # Then: every imported model bone that is not serialized yet. These are
    # virtual rows and do not alter the prefab until selected.
    items.extend(_live_unserialized_bone_items(root))

    if not items:
        return [('NONE', 'No prefab GameObjects or imported model bones', '')]
    return [(uid, label, desc) for uid, label, desc in items]




def _lookat_target_items(self, context):
    root = _selected_prefab_root(context)
    if root is None:
        return [('NONE', 'No prefab root selected', '')]
    try:
        data = load_raw_prefab(root)
        rows = []
        for n in walk_game_objects(data['objects']):
            uid = n.get('uuid') or ''
            if not uid:
                continue
            rows.append((uid, n.get('name') or uid, ', '.join(sorted((n.get('components') or {}).keys()))))
        return rows or [('NONE', 'No prefab GameObjects', '')]
    except Exception:
        return [('NONE', 'Prefab data unavailable', '')]


def _parameter_value_kind_from_key(key):
    value = (key or {}).get('value') or {}
    ctype = str(value.get('__ctype__') or '')
    raw = value.get('__cvalue__')
    if ctype == 'bool' or isinstance(raw, bool):
        return 'BOOL'
    if ctype == 'BW::Vector2':
        return 'VECTOR2'
    if ctype == 'BW::Vector3':
        return 'VECTOR3'
    if ctype == 'BW::Vector4':
        return 'VECTOR4'
    if ctype == 'BW::Moo::PackedColour':
        return 'PACKED_COLOR'
    if isinstance(raw, dict):
        keys = set(raw.keys())
        if 'w' in keys or {'r', 'g', 'b', 'a'} <= keys:
            return 'VECTOR4'
        if 'z' in keys:
            return 'VECTOR3'
        if {'x', 'y'} <= keys:
            return 'VECTOR2'
    return 'FLOAT'



def _nodeleader_nodes_for_model(data, model_uuid):
    """Return {nodeName: serialized GO} for one DynamicModel subtree.

    Stop at nested DynamicModel GameObjects so a bone from one imported model
    cannot accidentally bind to a NodeLeader belonging to a child model.
    """
    idx = index_game_objects(data['objects'])
    model = idx.get(model_uuid)
    if model is None:
        return {}

    out = {}

    def rec(node, is_root=False):
        comps = node.get('components') or {}
        if not is_root and isinstance(comps.get('BW::DynamicModel'), dict):
            return

        nl = comps.get('BW::NodeLeaderComponent')
        if isinstance(nl, dict):
            name = nl.get('nodeName') or ''
            if name and name not in out:
                out[name] = node

        for child in node.get('children', []) or []:
            rec(child, False)

    rec(model, True)
    return out


def _ensure_posebone_prefab_target(root, pbone):
    """Return/create the serialized NodeLeader GO represented by a PoseBone.

    Imported model bones do not all need to exist in a prefab initially.  The
    moment the user explicitly chooses one as a Track/LookAt target, materialize
    a NodeLeader GameObject under that DynamicModel and mirror its UUID onto the
    real PoseBone.
    """
    if root is None or pbone is None:
        return ''

    try:
        arm = pbone.id_data
    except Exception:
        arm = None
    if arm is None:
        return ''

    # Already mapped to a serialized GO.
    try:
        data = load_raw_prefab(root)
        idx = index_game_objects(data['objects'])
    except Exception:
        return ''

    uid = object_uuid(pbone)
    if uid in idx:
        return uid

    # The imported Armature is the live representation of one BW::DynamicModel
    # GameObject and carries that owner's UUID.
    try:
        model_uuid = str(arm.get(PROP_MODEL_OWNER_UUID) or '')
    except Exception:
        model_uuid = ''
    model_node = idx.get(model_uuid)
    if not model_uuid or model_node is None:
        return ''
    if not isinstance((model_node.get('components') or {}).get('BW::DynamicModel'), dict):
        return ''

    node_name = str(getattr(pbone, 'name', '') or '')
    if not node_name:
        return ''

    # If the prefab already contains a NodeLeader for this model bone but the
    # PoseBone lost/missed its mirror metadata, reuse it instead of duplicating.
    by_bone = _nodeleader_nodes_for_model(data, model_uuid)
    existing = by_bone.get(node_name)
    if existing is not None:
        uid = existing.get('uuid') or ''
        if uid:
            mirror_game_object(pbone, existing)
            return uid

    # Preserve known prefab hierarchy where possible: if an ancestor bone
    # already has a NodeLeader GO, put the new GO below it. Otherwise it is a
    # direct child of the DynamicModel GameObject.
    parent_uuid = model_uuid
    parent_bone = getattr(pbone, 'parent', None)
    while parent_bone is not None:
        parent_node = by_bone.get(parent_bone.name)
        if parent_node is not None and parent_node.get('uuid'):
            parent_uuid = parent_node['uuid']
            break
        parent_bone = getattr(parent_bone, 'parent', None)

    uid = add_game_object(
        root,
        parent_uuid,
        KIND_NODE_LEADER,
        node_name,
        node_name=node_name,
    )

    # Reload after structural mutation and stamp UUID/components on the actual
    # PoseBone. From here onward it behaves exactly like an imported NodeLeader.
    data = load_raw_prefab(root)
    node = index_game_objects(data['objects']).get(uid)
    if node is not None:
        mirror_game_object(pbone, node)

    return uid



def _selected_scene_target_uuid(context, root):
    """Map the Blender selection to a serialized prefab GameObject UUID.

    A selected imported PoseBone that is not represented in the prefab yet is
    intentionally materialized as a NodeLeader GO. This makes arbitrary model
    bones usable as Sequence Track Targets and LookAt Targets without adding
    every bone to every imported prefab up front.
    """
    if root is None:
        return ''

    try:
        idx = index_game_objects(load_raw_prefab(root)['objects'])
    except Exception:
        return ''

    try:
        pbone = context.active_pose_bone
    except Exception:
        pbone = None

    if pbone is not None:
        uid = object_uuid(pbone)
        if uid in idx:
            return uid

        # Explicit user selection is the point at which an unmapped imported
        # model bone becomes a serialized prefab NodeLeader GameObject.
        uid = _ensure_posebone_prefab_target(root, pbone)
        if uid:
            return uid

    obj = context.active_object
    seen = set()
    while obj is not None and id(obj) not in seen:
        seen.add(id(obj))

        uid = object_uuid(obj)
        if uid in idx:
            return uid

        # Imported Armatures/Meshes carry their DynamicModel-owner UUID.
        try:
            uid = str(obj.get(PROP_MODEL_OWNER_UUID) or '')
        except Exception:
            uid = ''
        if uid in idx:
            return uid

        obj = getattr(obj, 'parent', None)

    return ''


def _switch_bottom_editor_to_action(context):
    """Turn an existing timeline/animation area into Action Editor if possible."""
    screen = getattr(context, 'screen', None)
    if screen is None:
        return False

    # Do not replace the 3D View that owns the prefab N-panel.
    candidates = [
        area for area in screen.areas
        if area != context.area and area.type in {
            'DOPESHEET_EDITOR', 'TIMELINE', 'GRAPH_EDITOR', 'NLA_EDITOR'
        }
    ]
    if not candidates:
        return False

    # Prefer an existing Dope Sheet; otherwise the lowest animation area is
    # usually the user's bottom Timeline.
    area = next((a for a in candidates if a.type == 'DOPESHEET_EDITOR'), None)
    if area is None:
        area = min(candidates, key=lambda a: a.y)

    try:
        area.type = 'DOPESHEET_EDITOR'
        space = area.spaces.active
        if hasattr(space, 'ui_mode'):
            space.ui_mode = 'ACTION'
        return True
    except Exception:
        return False


def _track_target_uuid(root, sequence_uuid, layer_name, track_index):
    try:
        layer = find_layer(load_raw_prefab(root), sequence_uuid, layer_name)
        tracks = (layer or {}).get('tracks', []) or []
        if 0 <= track_index < len(tracks):
            return tracks[track_index].get('object') or ''
    except Exception:
        pass
    return ''


class PREFAB_OT_track_target_from_selection(bpy.types.Operator):
    bl_idname = 'wot_prefab.track_target_from_selection'
    bl_label = 'Use Selected Prefab Target'
    bl_description = 'Use the selected prefab Object or PoseBone as this Sequence track target'
    bl_options = {'REGISTER', 'UNDO'}

    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            self.report({'ERROR'}, 'Select an Object/PoseBone inside the same prefab resource')
            return {'CANCELLED'}

        uid = _selected_scene_target_uuid(context, root)
        if not uid:
            self.report({'ERROR'}, 'Selected Blender element is not mapped to a serialized prefab GameObject')
            return {'CANCELLED'}

        try:
            update_track_target(
                root, self.sequence_uuid, self.layer_name,
                self.track_index, uid
            )
            try:
                from .importer import ensure_scene_game_object
                ensure_scene_game_object(root, uid)
            except Exception:
                pass
            try:
                from .animation_import import ensure_live_track
                ensure_live_track(
                    root, self.sequence_uuid,
                    self.layer_name, self.track_index
                )
            except Exception:
                traceback.print_exc()

            build_proxies(root, load_raw_prefab(root))
            set_selected_content(
                root,
                '%s|%s|%d' % (
                    self.sequence_uuid, self.layer_name, self.track_index
                )
            )
            self.report({'INFO'}, 'Track target changed; an unmapped model bone is automatically created as a NodeLeader GameObject when needed')
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_focus_track_target(bpy.types.Operator):
    bl_idname = 'wot_prefab.focus_track_target'
    bl_label = 'Focus Track Target'
    bl_description = 'Select the track target in Blender and open its Action in the Action Editor'
    bl_options = {'REGISTER'}

    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}

        uid = _track_target_uuid(
            root, self.sequence_uuid, self.layer_name, self.track_index
        )
        if not uid:
            self.report({'ERROR'}, 'Track target is missing')
            return {'CANCELLED'}

        live = resolve_node_binding(root, uid)
        if live is None:
            self.report({'ERROR'}, 'Track target has no live Blender representation')
            return {'CANCELLED'}

        action_info = resolve_animation(
            root, self.sequence_uuid, self.layer_name, uid
        )
        action = action_info.get('action') if action_info else None

        # Leave any previous Pose Mode safely before changing active object.
        try:
            if context.active_object is not None and context.active_object.mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
        except Exception:
            pass

        for obj in list(context.selected_objects):
            try:
                obj.select_set(False)
            except Exception:
                pass

        if live.get('kind') == 'BONE':
            arm = live.get('armature')
            pbone = live.get('bone')
            if arm is None or pbone is None:
                self.report({'ERROR'}, 'Target bone/Armature is missing')
                return {'CANCELLED'}

            try:
                arm.hide_set(False)
                arm.hide_viewport = False
            except Exception:
                pass

            arm.select_set(True)
            context.view_layer.objects.active = arm

            if action is not None:
                arm.animation_data_create()
                arm.animation_data.action = action

            try:
                bpy.ops.object.mode_set(mode='POSE')
                for bone in arm.data.bones:
                    bone.select = False
                pbone.bone.select = True
                arm.data.bones.active = pbone.bone
            except Exception:
                pass
        else:
            obj = live.get('object')
            if obj is None:
                self.report({'ERROR'}, 'Target Object is missing')
                return {'CANCELLED'}

            try:
                obj.hide_set(False)
                obj.hide_viewport = False
            except Exception:
                pass
            obj.select_set(True)
            context.view_layer.objects.active = obj

            if action is not None:
                obj.animation_data_create()
                obj.animation_data.action = action

        set_selected_content(
            root,
            '%s|%s|%d' % (
                self.sequence_uuid, self.layer_name, self.track_index
            )
        )
        _switch_bottom_editor_to_action(context)
        return {'FINISHED'}


def _sound_project_event_items(self, context):
    try:
        root = _selected_prefab_root(context)
        col = resource_from_object(root) if root is not None else None
        if col is not None:
            from ..sound_io.project import load_project
            names = sorted(str(x) for x in load_project(col).get('events',{}).keys())
            if names:
                return [(name,name,'Existing Event in this Blender Wwise project') for name in names]
    except Exception:
        pass
    return [('NONE','<No Blender Wwise Events>','')]


def _scene_eff_items(self, context):
    items = []
    for obj in bpy.data.objects:
        try:
            if obj.get('wot_eff_root'):
                path = str(obj.get('wot_eff_resource_path') or obj.get('wot_eff_source_path') or '')
                label = obj.name
                items.append((obj.name, label, path or 'EFF in current scene'))
        except Exception:
            pass
    return items or [('NONE', '<No EFF in scene>', '')]


class PREFAB_OT_add_content(bpy.types.Operator):
    bl_idname = 'wot_prefab.add_content'
    bl_label = 'Add Prefab State Content'
    bl_options = {'REGISTER', 'UNDO'}
    kind: bpy.props.EnumProperty(items=[
        ('ANIMATION', 'Animation', ''),
        ('SOUND', 'Sound', ''),
        ('VFX', 'EFF / Particle', ''),
    ])
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    target_uuid: bpy.props.EnumProperty(name='Target GameObject', items=_animation_target_items)
    transform_preset: bpy.props.EnumProperty(name='Initial Transform Data', items=[
        ('LOCATION', 'Location XYZ', 'Create position.x/y/z parameters and editable Blender keys'),
        ('ROTATION', 'Rotation', 'Create one BW::Vector3 rotation parameter and editable Blender keys'),
        ('SCALE', 'Scale XYZ', 'Create scale.x/y/z parameters and editable Blender keys'),
        ('FULL', 'Full Transform', 'Create Location + Rotation + Scale parameters'),
        ('EMPTY', 'Empty Track', 'Create only the time window; add component/property parameters later'),
    ], default='LOCATION')
    item_name: bpy.props.StringProperty(name='Name', default='')
    resource: bpy.props.StringProperty(name='Resource / Event', default='')
    vfx_source_mode: bpy.props.EnumProperty(name='EFF Source', items=[('SCENE','Select from Scene','Use an EFF already imported in this Blender scene'),('GAME','Select from Game','Use a WoT EFF/EFFBIN resource path')], default='GAME')
    vfx_scene_eff: bpy.props.EnumProperty(name='Scene EFF', items=_scene_eff_items)
    sound_source_mode: bpy.props.EnumProperty(name='Sound Source', items=[
        ('PROJECT_EVENT','Existing Blender Wwise Event','Assign an Event already present in this prefab/BNK project'),
        ('EVENT_IMPORT','Import Wwise Event','Find/import an existing Event from WoT or a selected BNK'),
        ('DIRECT_AUDIO','Direct Audio -> New Event','Import WEM/WAV/audio and create a new Event for BNK export'),
        ('EVENT_ONLY','Event Name Only','Legacy mode; only write the Event name into the prefab'),
    ], default='EVENT_IMPORT')
    sound_project_event: bpy.props.EnumProperty(name='Wwise Event', items=_sound_project_event_items)
    sound_source_bnk: bpy.props.StringProperty(name='Source BNK (optional)')
    sound_audio_path: bpy.props.StringProperty(name='Audio File')
    start_time: bpy.props.FloatProperty(name='Start', default=0.0, min=0.0)
    end_time: bpy.props.FloatProperty(name='End', default=1.0, min=0.0)
    start_frame: bpy.props.IntProperty(
        name='Start Frames', min=0,
        get=float_frames_getter('start_time'), set=float_frames_setter('start_time'),
    )
    end_frame: bpy.props.IntProperty(
        name='End Frames', min=0,
        get=float_frames_getter('end_time'), set=float_frames_setter('end_time'),
    )

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        if root is not None:
            try:
                layer = find_layer(load_raw_prefab(root), self.sequence_uuid, self.layer_name)
                if layer:
                    self.end_time = float(layer.get('duration', 1.0) or 1.0)
            except Exception:
                pass
        return context.window_manager.invoke_props_dialog(self, width=400)

    def draw(self, context):
        layout = self.layout
        layout.label(text='Add %s to %s' % (self.kind.title(), self.layer_name))
        from ..wot_vfs.path_picker import draw_operator_path
        if self.kind == 'ANIMATION':
            layout.prop(self, 'target_uuid')
            layout.prop(self, 'transform_preset')
            layout.label(text='A Sequence track targets a GameObject UUID; the target may be a bone, Empty, sound GO, model GO, etc.', icon='INFO')
            layout.label(text='The same target may be used by multiple independent time-window tracks.', icon='NLA')
        else:
            layout.prop(self, 'item_name')
            if self.kind == 'SOUND':
                layout.prop(self, 'sound_source_mode')
                if self.sound_source_mode == 'PROJECT_EVENT':
                    layout.prop(self, 'sound_project_event')
                    layout.label(text='Assigns the existing Event without re-importing or duplicating its Wwise graph.', icon='LINKED')
                else:
                    layout.prop(self, 'resource', text='Event name')
                if self.sound_source_mode == 'EVENT_IMPORT':
                    draw_operator_path(layout, self, 'sound_source_bnk', kind='SOUND')
                    layout.label(text='Leave BNK empty to search the configured WoT installation.', icon='INFO')
                elif self.sound_source_mode == 'DIRECT_AUDIO':
                    draw_operator_path(layout, self, 'sound_audio_path', kind='SOUND')
                    layout.label(text='WEM/WAV export directly; other formats use ffmpeg when available.', icon='INFO')
                layout.label(text='This creates a REAL serialized Sound3D GameObject inside the prefab.', icon='SPEAKER')
            else:
                layout.prop(self, 'vfx_source_mode', expand=True)
                if self.vfx_source_mode == 'SCENE':
                    layout.prop(self, 'vfx_scene_eff', text='EFF')
                else:
                    draw_operator_path(layout, self, 'resource', kind='VFX', text='EFF / VFX resource path')
        draw_seconds_frames(layout, self, 'start_time', 'start_frame', 'Start')
        draw_seconds_frames(layout, self, 'end_time', 'end_frame', 'End')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            selected_target = self.target_uuid
            if self.kind == 'ANIMATION':
                selected_target = _materialize_target_identifier(
                    root, selected_target
                )
                if not selected_target:
                    raise RuntimeError('Track Target could not be resolved')

            if self.kind == 'SOUND':
                from .resource import resource_from_object
                collection = resource_from_object(root)
                if self.sound_source_mode == 'PROJECT_EVENT':
                    selected = str(self.sound_project_event or '')
                    if selected == 'NONE' or not selected:
                        raise RuntimeError('Select an existing Blender Wwise Event')
                    from ..sound_io.project import event_record
                    if event_record(collection, selected) is None:
                        raise RuntimeError('Wwise Event is no longer present in this project: %s' % selected)
                    self.resource = selected
                elif self.sound_source_mode == 'EVENT_IMPORT':
                    from ..sound_io.prefab_bridge import import_event
                    from ..wot_vfs.path_picker import resource_as_windows_path
                    with resource_as_windows_path(self.sound_source_bnk, context) as bank_path:
                        import_event(collection, self.resource, context, bank_path)
                elif self.sound_source_mode == 'DIRECT_AUDIO':
                    from ..sound_io.prefab_bridge import add_direct_event
                    if not self.resource.strip():
                        stem = Path(self.sound_audio_path).stem
                        self.resource = 'mod_' + stem
                    from ..wot_vfs.path_picker import resource_as_windows_path
                    with resource_as_windows_path(self.sound_audio_path, context) as audio_path:
                        add_direct_event(collection, self.resource, audio_path)

                # The Sequence +Sound operation must own a serialized emitter GO,
                # just like F135's pods_move_up_sfx / pods_attach_sfx objects.
                if not str(self.item_name or '').strip():
                    safe = ''.join(ch if (ch.isalnum() or ch == '_') else '_' for ch in str(self.resource or 'sound'))
                    safe = safe.strip('_') or 'sound'
                    if not safe.lower().endswith('_sfx'):
                        safe += '_sfx'
                    self.item_name = safe[-80:]

            if self.kind == 'VFX' and self.vfx_source_mode == 'SCENE':
                src = bpy.data.objects.get(self.vfx_scene_eff)
                if src is None or not src.get('wot_eff_root'):
                    raise RuntimeError('Select an EFF from the scene')
                self.resource = str(src.get('wot_eff_resource_path') or src.get('wot_eff_source_path') or '')
                if not self.resource:
                    raise RuntimeError('Selected scene EFF has no game/source path yet')

            uid = add_content(
                root, self.sequence_uuid, self.layer_name, self.kind,
                '' if selected_target == 'NONE' else selected_target,
                self.item_name, self.resource, self.start_time, self.end_time,
            )
            data = load_raw_prefab(root)
            layer = find_layer(data, self.sequence_uuid, self.layer_name)
            ti = len(layer.get('tracks', []) or []) - 1
            try:
                from .importer import ensure_scene_game_object
                ensure_scene_game_object(root, uid)
            except Exception:
                traceback.print_exc()
            if self.kind == 'VFX':
                # Prefab keeps only the serialized BW::Particle/EFF/VFX resource
                # reference. Do not materialize the referenced effect in the scene.
                pass
            if self.kind == 'ANIMATION':
                if self.transform_preset != 'EMPTY':
                    add_transform_channels(root, self.sequence_uuid, self.layer_name, ti, self.transform_preset)
                    try:
                        from .importer import ensure_scene_game_object
                        ensure_scene_game_object(root, uid)
                        from .animation_import import ensure_live_track
                        ensure_live_track(root, self.sequence_uuid, self.layer_name, ti)
                    except Exception:
                        traceback.print_exc()
            data = load_raw_prefab(root)
            build_proxies(root, data)
            try:
                from .scene_sync import capture_live_registry
                capture_live_registry(root, data)
            except Exception:
                pass
            self.report({'INFO'}, '%s track added (%s)' % (self.kind, uid[:8]))
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_edit_content(bpy.types.Operator):
    bl_idname = 'wot_prefab.edit_content'
    bl_label = 'Edit Sequence Track'
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()
    target_uuid: bpy.props.EnumProperty(name='Target GameObject', items=_animation_target_items)
    original_target_uuid: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        if root is not None:
            try:
                layer = find_layer(load_raw_prefab(root), self.sequence_uuid, self.layer_name)
                tr = (layer.get('tracks') or [])[self.track_index]
                self.target_uuid = tr.get('object') or 'NONE'
                self.original_target_uuid = tr.get('object') or ''
            except Exception:
                pass
        return context.window_manager.invoke_props_dialog(self, width=500)

    def draw(self, context):
        root = _selected_prefab_root(context)
        p = track_proxy(root, self.sequence_uuid, self.layer_name, self.track_index) if root else None
        if p is None:
            self.layout.label(text='Track proxy unavailable', icon='ERROR')
            return
        kind = p.get('wot_prefab_proxy_kind', 'OTHER')
        self.layout.label(text='Type: %s' % kind, icon='ACTION' if kind == 'ANIMATION' else ('SPEAKER' if kind == 'SOUND' else 'PARTICLES'))
        self.layout.prop(self, 'target_uuid', text='Track Target')
        self.layout.label(text='Changing target preserves the serialized track parameters/keys and rebinds the Blender edit target.', icon='LINKED')
        self.layout.prop(p, 'wot_prefab_item_name', text='Serialized GO Name')
        draw_seconds_frames(self.layout, p, 'wot_prefab_track_start', 'wot_prefab_track_start_frames', 'Start')
        draw_seconds_frames(self.layout, p, 'wot_prefab_track_end', 'wot_prefab_track_end_frames', 'End')

        if kind == 'SOUND':
            self.layout.prop(p, 'wot_prefab_resource', text='Event Name')
            self.layout.prop(p, 'wot_prefab_sound_object_name', text='Object Name')
            self.layout.prop(p, 'wot_prefab_sound_auto_start', text='Auto Start')
            draw_seconds_frames(self.layout, p, 'wot_prefab_sound_fade_time', 'wot_prefab_sound_fade_time_frames', 'Fade Time')
            self.layout.prop(p, 'wot_prefab_sound_fade_type', text='Fade Type')
            self.layout.prop(p, 'wot_prefab_sound_volume', text='Volume')
        elif kind == 'VFX':
            row = self.layout.row(align=True)
            row.prop(p, 'wot_prefab_resource', text='Effect')
            picker = row.operator('wot_vfs.pick_path', text='', icon='FILE_FOLDER')
            picker.owner_type = 'OBJECT'
            picker.owner_name = p.name
            picker.property_name = 'wot_prefab_resource'
            picker.filter_kind = 'VFX'
            self.layout.prop(p, 'wot_prefab_vfx_auto_start', text='Auto Start')
        elif kind == 'ANIMATION':
            try:
                info = next(x for x in layer_contents(load_raw_prefab(root), self.sequence_uuid, self.layer_name) if x['track_index'] == self.track_index)
                self.layout.label(text='Target: %s' % info['label'], icon='BONE_DATA' if info['is_bone'] else 'OBJECT_DATA')
                self.layout.label(text='Parameters: %d | Keys: %d' % (info['parameter_count'], info['key_count']))
                if info['key_types']:
                    self.layout.label(text='Interpolation: %s' % ', '.join(sorted(info['key_types'])))
                self.layout.label(text='Motion keys are the Blender Action/F-Curves.', icon='GRAPH')
            except Exception:
                pass
        self.layout.label(text='Changes above write to working prefab data.', icon='LINKED')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            new_uid = _materialize_target_identifier(
                root, self.target_uuid
            )
            if new_uid and new_uid != self.original_target_uuid:
                update_track_target(root, self.sequence_uuid, self.layer_name, self.track_index, new_uid)
                try:
                    from .importer import ensure_scene_game_object
                    ensure_scene_game_object(root, new_uid)
                    from .animation_import import ensure_live_track
                    ensure_live_track(root, self.sequence_uuid, self.layer_name, self.track_index)
                except Exception:
                    traceback.print_exc()
                build_proxies(root, load_raw_prefab(root))
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_add_transform_channels(bpy.types.Operator):
    bl_idname = 'wot_prefab.add_transform_channels'
    bl_label = 'Add Transform Data'
    bl_options = {'REGISTER', 'UNDO'}
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()
    preset: bpy.props.EnumProperty(name='Transform Data', items=[
        ('LOCATION', 'Location XYZ', ''),
        ('ROTATION', 'Rotation', ''),
        ('SCALE', 'Scale XYZ', ''),
        ('FULL', 'Full Transform', ''),
    ], default='LOCATION')
    quick_apply: bpy.props.BoolProperty(default=False, options={'HIDDEN'})

    def invoke(self, context, event):
        if self.quick_apply:
            return self.execute(context)
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        self.layout.prop(self, 'preset')
        self.layout.label(text='WoT serializes position/scale axes separately; Blender shows their F-Curves as standard X/Y/Z channels.', icon='INFO')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            n = add_transform_channels(root, self.sequence_uuid, self.layer_name, self.track_index, self.preset)
            try:
                layer = find_layer(load_raw_prefab(root), self.sequence_uuid, self.layer_name)
                uid = (layer.get('tracks') or [])[self.track_index].get('object')
                from .importer import ensure_scene_game_object
                ensure_scene_game_object(root, uid)
            except Exception:
                pass
            from .animation_import import ensure_live_track
            ensure_live_track(root, self.sequence_uuid, self.layer_name, self.track_index)
            data = load_raw_prefab(root)
            build_proxies(root, data)
            try:
                from .scene_sync import capture_live_registry
                capture_live_registry(root, data)
            except Exception:
                pass
            self.report({'INFO'}, 'Added %d serialized transform parameter(s)' % n)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_edit_action_name(bpy.types.Operator):
    bl_idname = 'wot_prefab.edit_action_name'
    bl_label = 'Rename Blender Action Label'
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    node_uuid: bpy.props.StringProperty()

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=430)

    def draw(self, context):
        root = _selected_prefab_root(context)
        live = resolve_animation(root, self.sequence_uuid, self.layer_name, self.node_uuid) if root else None
        act = live.get('action') if live else None
        if act is None:
            self.layout.label(text='Action unavailable', icon='ERROR')
            return
        self.layout.prop(act, 'name', text='Blender Action Name')
        self.layout.label(text='Editor-only label. WoT binding uses UUID metadata, not this text.', icon='INFO')

    def execute(self, context):
        return {'FINISHED'}



class PREFAB_OT_edit_lookat(bpy.types.Operator):
    bl_idname = 'wot_prefab.edit_lookat'
    bl_label = 'Edit Look At Constraint'
    bl_options = {'REGISTER', 'UNDO'}

    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    node_uuid: bpy.props.StringProperty()
    target_uuid: bpy.props.EnumProperty(name='CGF Target', items=_lookat_target_items)
    forward: bpy.props.EnumProperty(name='Forward', items=[
        ('X','X',''),('-X','-X',''),('Y','Y',''),('-Y','-Y',''),('Z','Z',''),('-Z','-Z','')
    ], default='-Y')
    up: bpy.props.EnumProperty(name='Up', items=[('X','X',''),('-X','-X',''),('Y','Y',''),('-Y','-Y',''),('Z','Z',''),('-Z','-Z','')], default='Z')
    up_ref: bpy.props.EnumProperty(name='Up Ref', items=[('X','X',''),('-X','-X',''),('Y','Y',''),('-Y','-Y',''),('Z','Z',''),('-Z','-Z','')], default='Y')
    up_ref_object_uuid: bpy.props.EnumProperty(name='Up Ref Object', items=_lookat_target_items)

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            data = load_raw_prefab(root)
            node = index_game_objects(data['objects']).get(self.node_uuid) or {}
            comp = (node.get('components') or {}).get('BW::LookAtConstraintComponent') or {}
            if not comp:
                self.report({'ERROR'}, 'This animation target has no LookAt component')
                return {'CANCELLED'}
            self.target_uuid = comp.get('target') or 'NONE'
            self.forward = str(comp.get('forward') or '-Y')
            self.up = str(comp.get('up') or 'Z')
            self.up_ref = str(comp.get('upRef') or 'Y')
            self.up_ref_object_uuid = comp.get('upRefObject') or self.target_uuid
            return context.window_manager.invoke_props_dialog(self, width=470)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, context):
        root = _selected_prefab_root(context)
        live = resolve_animation(root, self.sequence_uuid, self.layer_name, self.node_uuid) if root else None
        node = live.get('node') if live else None
        self.layout.label(text='Owner: %s' % ((node or {}).get('name') or '?'), icon='BONE_DATA')
        raw = self.layout.box()
        raw.label(text='CGF LookAt', icon='CONSTRAINT_BONE')
        raw.prop(self, 'target_uuid')
        row = raw.row(align=True)
        row.prop(self, 'forward')
        row.prop(self, 'up')
        raw.prop(self, 'up_ref')
        raw.prop(self, 'up_ref_object_uuid')

        con = live.get('constraint') if live else None
        native = self.layout.box()
        native.label(text='Blender native preview', icon='LINKED')
        if con is None:
            native.label(text='Constraint is missing; OK will rebuild it.', icon='ERROR')
        else:
            native.prop(con, 'target', text='Target Object')
            row = native.row(align=True)
            row.prop(con, 'track_axis', text='Track')
            row.prop(con, 'up_axis', text='Up')
            if hasattr(con, 'use_target_z'):
                native.prop(con, 'use_target_z', text='Target Z Up Reference')
            row = native.row(align=True)
            if hasattr(con, 'target_space'):
                row.prop(con, 'target_space', text='Target Space')
            if hasattr(con, 'owner_space'):
                row.prop(con, 'owner_space', text='Owner Space')
            native.prop(con, 'influence', text='Influence')
        self.layout.label(text='CGF fields are serialized; Blender fields are the live preview constraint.', icon='INFO')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            update_look_at_raw(
                root, self.node_uuid, self.target_uuid,
                self.forward, self.up, self.up_ref, self.up_ref_object_uuid
            )
            con = ensure_look_at(root, self.node_uuid)
            if con is None:
                self.report({'WARNING'}, 'CGF LookAt saved, but Blender preview constraint could not be built')
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_add_lookat(bpy.types.Operator):
    bl_idname = 'wot_prefab.add_lookat'
    bl_label = 'Add Look At Constraint'
    bl_options = {'REGISTER', 'UNDO'}

    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    node_uuid: bpy.props.StringProperty()
    target_uuid: bpy.props.EnumProperty(name='Target', items=_lookat_target_items)
    forward: bpy.props.EnumProperty(name='Forward', items=[
        ('X','X',''),('-X','-X',''),('Y','Y',''),('-Y','-Y',''),('Z','Z',''),('-Z','-Z','')
    ], default='-Y')
    up: bpy.props.EnumProperty(name='Up', items=[('X','X',''),('-X','-X',''),('Y','Y',''),('-Y','-Y',''),('Z','Z',''),('-Z','-Z','')], default='Z')
    up_ref: bpy.props.EnumProperty(name='Up Ref', items=[('X','X',''),('-X','-X',''),('Y','Y',''),('-Y','-Y',''),('Z','Z',''),('-Z','-Z','')], default='Y')
    up_ref_object_uuid: bpy.props.EnumProperty(name='Up Ref Object', items=_lookat_target_items)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        self.layout.prop(self, 'target_uuid')
        row = self.layout.row(align=True)
        row.prop(self, 'forward')
        row.prop(self, 'up')
        self.layout.prop(self, 'up_ref')
        self.layout.prop(self, 'up_ref_object_uuid')
        self.layout.label(text='Creates BW::LookAtConstraintComponent and a live Blender Track To preview.', icon='INFO')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            add_look_at(root, self.node_uuid, self.target_uuid, self.forward, self.up, self.up_ref)
            update_look_at_raw(root, self.node_uuid, self.target_uuid, self.forward, self.up, self.up_ref, self.up_ref_object_uuid or self.target_uuid)
            if ensure_look_at(root, self.node_uuid) is None:
                self.report({'WARNING'}, 'LookAt added to prefab data; Blender preview could not be built')
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}



# ---------------------------------------------------------------------------
# Survey-backed Sequence parameter chooser
# ---------------------------------------------------------------------------

_VALUE_KIND_ITEMS = (
    ('FLOAT', 'Float', 'BW float key value'),
    ('BOOL', 'Boolean', 'BW bool key value'),
    ('VECTOR2', 'Vector2', 'BW::Vector2 key value'),
    ('VECTOR3', 'Vector3 / Rotation', 'BW::Vector3 key value'),
    ('VECTOR4', 'Vector4', 'BW::Vector4 key value'),
    ('PACKED_COLOR', 'Packed Colour', 'BW::Moo::PackedColour uint32 value'),
)

_INTERPOLATION_ITEMS = (
    ('Linear', 'Linear', ''),
    ('Step', 'Step', ''),
    ('CubicBezier', 'CubicBezier', ''),
    ('SpecialRotation', 'SpecialRotation', ''),
    ('Hermite', 'Hermite', ''),
)


def _parameter_track_data(self, context):
    root = _selected_prefab_root(context)
    if root is None:
        return None, None, None, None
    data = load_raw_prefab(root)
    layer = find_layer(data, self.sequence_uuid, self.layer_name)
    if layer is None:
        return data, None, None, None
    tracks = layer.get('tracks') or []
    if self.track_index < 0 or self.track_index >= len(tracks):
        return data, layer, None, None
    tr = tracks[self.track_index]
    node = index_game_objects(data['objects']).get(tr.get('object')) or {}
    return data, layer, tr, node


_PARAMETER_ENUM_COMPONENT_CACHE = {}
_PARAMETER_ENUM_PROPERTY_CACHE = {}


def _parameter_component_items(self, context):
    try:
        _data, _layer, _tr, node = _parameter_track_data(self, context)
        comps = (node or {}).get('components') or {}
    except Exception:
        comps = {}

    names = [
        name for name in comps.keys()
        if parameter_entries(name)
    ]

    # Editing an old/future prefab must never strand a currently serialized
    # parameter simply because it is outside the completed survey catalog.
    current = str(getattr(self, 'current_component', '') or '')
    if current and current not in names:
        names.append(current)
    # Transform animation is intentionally authored through the grouped
    # Location/Rotation/Scale preset UI. Do not make users add position.x,
    # position.y, position.z, rotation, scale.x... one by one from the generic
    # Component/Property dialog. Existing serialized transform parameters remain
    # editable because edit_parameter sets current_component.
    if not current:
        names = [n for n in names if n != 'cgf::TransformComponent']

    if not names:
        return [('NONE', 'No animatable component on target', '')]

    preferred = (
        'BW::Sound3DComponent', 'BW::Particle', 'cgf::TransformComponent',
        'BW::Animator', 'BW::SequenceComponent', 'BW::ModelPropertyChanger',
        'BW::SpotLightComponent', 'BW::OmniLightComponent',
        'BW::PostProcessComponent',
    )
    rank = {name: i for i, name in enumerate(preferred)}
    names = sorted(set(names), key=lambda n: (rank.get(n, 999), n.lower()))
    key = tuple(names)
    cached = _PARAMETER_ENUM_COMPONENT_CACHE.get(key)
    if cached is None:
        cached = tuple(
            (name, name, '%d observed animatable property path(s)' % len(parameter_entries(name)))
            for name in names
        )
        _PARAMETER_ENUM_COMPONENT_CACHE[key] = cached
    return cached


def _parameter_property_records(self, context):
    component = str(getattr(self, 'component_choice', '') or '')
    records = [dict(x) for x in parameter_entries(component)]

    current = str(getattr(self, 'current_property_path', '') or '')
    if current and not any(x.get('path') == current for x in records):
        records.append({
            'path': current,
            'count': 0,
            'kind': str(getattr(self, 'current_value_kind', '') or 'FLOAT'),
            'interpolation': str(getattr(self, 'current_key_type', '') or 'Linear'),
            'legacy': True,
        })
    return records


def _parameter_property_items(self, context):
    records = _parameter_property_records(self, context)
    if not records:
        return [('NONE', 'No surveyed property for this component', '')]
    cache_key = (
        str(getattr(self, 'component_choice', '') or ''),
        tuple(
            (str(rec.get('path') or ''), str(rec.get('kind') or 'FLOAT'),
             int(rec.get('count', 0) or 0), bool(rec.get('legacy')))
            for rec in records
        ),
    )
    cached = _PARAMETER_ENUM_PROPERTY_CACHE.get(cache_key)
    if cached is not None:
        return cached

    items = []
    for i, rec in enumerate(records):
        path = str(rec.get('path') or '')
        kind = str(rec.get('kind') or 'FLOAT')
        count = int(rec.get('count', 0) or 0)
        desc = '%s' % kind
        if count:
            desc += ' • observed in %d Sequence parameter(s)' % count
        elif rec.get('legacy'):
            desc += ' • already present in this prefab'
        items.append(('P%03d' % i, path, desc))
    cached = tuple(items)
    _PARAMETER_ENUM_PROPERTY_CACHE[cache_key] = cached
    return cached


def _selected_parameter_property(self, context):
    choice = str(getattr(self, 'property_choice', '') or '')
    records = _parameter_property_records(self, context)
    if choice.startswith('P'):
        try:
            index = int(choice[1:])
            if 0 <= index < len(records):
                return str(records[index].get('path') or '')
        except Exception:
            pass
    return str(getattr(self, 'current_property_path', '') or '')


def _property_choice_for_path(self, context, path):
    path = str(path or '')
    records = _parameter_property_records(self, context)
    for i, rec in enumerate(records):
        if str(rec.get('path') or '') == path:
            return 'P%03d' % i
    return 'P000' if records else 'NONE'


def _sync_parameter_meta(self, context):
    component = str(getattr(self, 'component_choice', '') or '')
    path = _selected_parameter_property(self, context)
    meta = parameter_meta(component, path)
    if meta is None:
        return
    if hasattr(self, 'value_kind'):
        try:
            self.value_kind = str(meta.get('kind') or 'FLOAT')
        except Exception:
            pass
    if hasattr(self, 'key_type'):
        try:
            self.key_type = str(meta.get('interpolation') or 'Linear')
        except Exception:
            pass


def _parameter_property_update(self, context):
    _sync_parameter_meta(self, context)


def _parameter_component_update(self, context):
    records = _parameter_property_records(self, context)
    try:
        self.property_choice = 'P000' if records else 'NONE'
    except Exception:
        pass
    _sync_parameter_meta(self, context)


def _first_parameter_component(self, context):
    items = _parameter_component_items(self, context)
    if not items:
        return 'NONE'
    return items[0][0]


def _set_value_fields_from_key(op, key):
    kind = _parameter_value_kind_from_key(key)
    op.value_kind = kind
    value = (key or {}).get('value') or {}
    raw = value.get('__cvalue__')

    if kind == 'BOOL':
        op.value_bool = bool(raw)
    elif kind == 'VECTOR2' and isinstance(raw, dict):
        op.value_vec2 = [float(raw.get(k, 0.0) or 0.0) for k in ('x', 'y')]
    elif kind == 'VECTOR3' and isinstance(raw, dict):
        op.value_vec = [float(raw.get(k, 0.0) or 0.0) for k in ('x', 'y', 'z')]
    elif kind == 'VECTOR4' and isinstance(raw, dict):
        if any(k in raw for k in ('r', 'g', 'b', 'a')):
            op.value_vec4 = [
                float(raw.get(k, 0.0) or 0.0) for k in ('r', 'g', 'b', 'a')
            ]
        else:
            op.value_vec4 = [
                float(raw.get(k, 0.0) or 0.0) for k in ('x', 'y', 'z', 'w')
            ]
    elif kind == 'PACKED_COLOR':
        try:
            op.value_packed = str(int(raw))
        except Exception:
            op.value_packed = '0'
    elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
        op.value_float = float(raw)


class PREFAB_OT_edit_parameter(bpy.types.Operator):
    bl_idname = 'wot_prefab.edit_parameter'
    bl_label = 'Edit Sequence Parameter'
    bl_options = {'REGISTER', 'UNDO'}

    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()
    parameter_index: bpy.props.IntProperty()

    current_component: bpy.props.StringProperty(options={'HIDDEN'})
    current_property_path: bpy.props.StringProperty(options={'HIDDEN'})
    current_value_kind: bpy.props.StringProperty(options={'HIDDEN'}, default='FLOAT')
    current_key_type: bpy.props.StringProperty(options={'HIDDEN'}, default='Linear')

    component_choice: bpy.props.EnumProperty(
        name='Component', items=_parameter_component_items,
        update=_parameter_component_update,
    )
    property_choice: bpy.props.EnumProperty(
        name='Property', items=_parameter_property_items,
    )

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        try:
            layer = find_layer(load_raw_prefab(root), self.sequence_uuid, self.layer_name)
            par = (layer.get('tracks') or [])[self.track_index].get('parameters', [])[self.parameter_index]
            self.current_component = str(par.get('component') or '')
            self.current_property_path = '.'.join(property_path(par))
            keys = par.get('keys') or []
            if keys:
                self.current_value_kind = _parameter_value_kind_from_key(keys[0])
                self.current_key_type = str(keys[0].get('type') or 'Linear')
            self.component_choice = self.current_component or _first_parameter_component(self, context)
            self.property_choice = _property_choice_for_path(
                self, context, self.current_property_path
            )
            return context.window_manager.invoke_props_dialog(self, width=620)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'component_choice')
        layout.prop(self, 'property_choice')
        layout.label(
            text='Choices come from the target GameObject components + completed prefab survey.',
            icon='INFO'
        )

    def execute(self, context):
        root = _selected_prefab_root(context)
        component = str(self.component_choice or '')
        path = _selected_parameter_property(self, context)
        if component == 'NONE' or not path:
            self.report({'ERROR'}, 'No valid Component / Property selection')
            return {'CANCELLED'}
        try:
            update_parameter_header(
                root, self.sequence_uuid, self.layer_name, self.track_index,
                self.parameter_index, component, path
            )
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class _ParameterValueMixin:
    def _draw_value(self, layout):
        row = layout.row()
        row.enabled = False
        row.prop(self, 'value_kind', text='Value Type (auto)')
        draw_seconds_frames(layout, self, 'key_time', 'key_frame', 'Key Time')
        layout.prop(self, 'key_type')

        if self.value_kind == 'BOOL':
            layout.prop(self, 'value_bool')
        elif self.value_kind == 'VECTOR2':
            layout.prop(self, 'value_vec2')
        elif self.value_kind == 'VECTOR3':
            layout.prop(self, 'value_vec')
        elif self.value_kind == 'VECTOR4':
            layout.prop(self, 'value_vec4')
        elif self.value_kind == 'PACKED_COLOR':
            layout.prop(self, 'value_packed')
        else:
            layout.prop(self, 'value_float')

    def _packed_int(self):
        text = str(getattr(self, 'value_packed', '0') or '0').strip()
        try:
            return int(text, 0)
        except Exception:
            return int(text)


class PREFAB_OT_add_parameter(_ParameterValueMixin, bpy.types.Operator):
    value_kind: bpy.props.EnumProperty(
        name='Value Type', items=_VALUE_KIND_ITEMS, default='FLOAT'
    )
    key_time: bpy.props.FloatProperty(name='Key Time', default=0.0, min=0.0)
    key_frame: bpy.props.IntProperty(
        name='Key Frame', min=0,
        get=float_frames_getter('key_time'), set=float_frames_setter('key_time'),
    )
    key_type: bpy.props.EnumProperty(
        name='Interpolation', items=_INTERPOLATION_ITEMS, default='Linear'
    )
    value_float: bpy.props.FloatProperty(name='Value', default=0.0)
    value_bool: bpy.props.BoolProperty(name='Value', default=False)
    value_vec2: bpy.props.FloatVectorProperty(
        name='Value', size=2, default=(0.0, 0.0)
    )
    value_vec: bpy.props.FloatVectorProperty(
        name='Value', size=3, default=(0.0, 0.0, 0.0)
    )
    value_vec4: bpy.props.FloatVectorProperty(
        name='Value', size=4, default=(0.0, 0.0, 0.0, 0.0)
    )
    value_packed: bpy.props.StringProperty(
        name='Packed Colour (uint32)', default='0'
    )

    bl_idname = 'wot_prefab.add_parameter'
    bl_label = 'Add Sequence Parameter'
    bl_options = {'REGISTER', 'UNDO'}

    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()

    current_component: bpy.props.StringProperty(options={'HIDDEN'})
    current_property_path: bpy.props.StringProperty(options={'HIDDEN'})
    component_choice: bpy.props.EnumProperty(
        name='Component', items=_parameter_component_items,
        update=_parameter_component_update,
    )
    property_choice: bpy.props.EnumProperty(
        name='Property', items=_parameter_property_items,
        update=_parameter_property_update,
    )

    def invoke(self, context, event):
        try:
            _data, _layer, tr, _node = _parameter_track_data(self, context)
            params = (tr or {}).get('parameters') or []
            # If this track already has a non-transform property, start beside
            # it. Otherwise choose the first actual target component that has
            # surveyed animatable properties.
            existing = next((
                p for p in params
                if p.get('component') != 'cgf::TransformComponent'
                and parameter_entries(p.get('component'))
            ), None)
            if existing is not None:
                self.component_choice = str(existing.get('component') or '')
            else:
                self.component_choice = _first_parameter_component(self, context)

            records = _parameter_property_records(self, context)
            self.property_choice = 'P000' if records else 'NONE'
            _sync_parameter_meta(self, context)
        except Exception:
            pass
        return context.window_manager.invoke_props_dialog(self, width=640)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'component_choice')
        layout.prop(self, 'property_choice')
        self._draw_value(layout)
        layout.label(
            text='Component list is restricted to components on this track target.',
            icon='INFO'
        )

    def execute(self, context):
        root = _selected_prefab_root(context)
        component = str(self.component_choice or '')
        path = _selected_parameter_property(self, context)
        if component == 'NONE' or not path:
            self.report({'ERROR'}, 'Target GameObject has no surveyed animatable Component / Property')
            return {'CANCELLED'}
        try:
            add_parameter(
                root, self.sequence_uuid, self.layer_name, self.track_index,
                component, path, self.value_kind,
                self.key_time, self.key_type, self.value_float,
                self.value_bool, self.value_vec,
                self.value_vec2, self.value_vec4, self._packed_int()
            )
            if component == 'cgf::TransformComponent':
                from .animation_import import ensure_live_track
                ensure_live_track(
                    root, self.sequence_uuid, self.layer_name, self.track_index
                )
            build_proxies(root, load_raw_prefab(root))
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_add_parameter_key(_ParameterValueMixin, bpy.types.Operator):
    value_kind: bpy.props.EnumProperty(
        name='Value Type', items=_VALUE_KIND_ITEMS, default='FLOAT'
    )
    key_time: bpy.props.FloatProperty(name='Key Time', default=0.0, min=0.0)
    key_frame: bpy.props.IntProperty(
        name='Key Frame', min=0,
        get=float_frames_getter('key_time'), set=float_frames_setter('key_time'),
    )
    key_type: bpy.props.EnumProperty(
        name='Interpolation', items=_INTERPOLATION_ITEMS, default='Linear'
    )
    value_float: bpy.props.FloatProperty(name='Value', default=0.0)
    value_bool: bpy.props.BoolProperty(name='Value', default=False)
    value_vec2: bpy.props.FloatVectorProperty(
        name='Value', size=2, default=(0.0, 0.0)
    )
    value_vec: bpy.props.FloatVectorProperty(
        name='Value', size=3, default=(0.0, 0.0, 0.0)
    )
    value_vec4: bpy.props.FloatVectorProperty(
        name='Value', size=4, default=(0.0, 0.0, 0.0, 0.0)
    )
    value_packed: bpy.props.StringProperty(
        name='Packed Colour (uint32)', default='0'
    )

    bl_idname = 'wot_prefab.add_parameter_key'
    bl_label = 'Add Sequence Parameter Key'
    bl_options = {'REGISTER', 'UNDO'}

    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()
    parameter_index: bpy.props.IntProperty()

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        try:
            layer = find_layer(
                load_raw_prefab(root), self.sequence_uuid, self.layer_name
            )
            par = (layer.get('tracks') or [])[self.track_index].get(
                'parameters', []
            )[self.parameter_index]
            keys = par.get('keys') or []
            if keys:
                last = keys[-1]
                self.key_time = float(last.get('time', 0.0) or 0.0)
                kt = str(last.get('type') or 'Linear')
                if kt in {x[0] for x in _INTERPOLATION_ITEMS}:
                    self.key_type = kt
                _set_value_fields_from_key(self, last)
            else:
                path = '.'.join(property_path(par))
                meta = parameter_meta(par.get('component'), path)
                if meta:
                    self.value_kind = str(meta.get('kind') or 'FLOAT')
                    self.key_type = str(meta.get('interpolation') or 'Linear')
        except Exception:
            pass
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        self._draw_value(self.layout)

    def execute(self, context):
        root = _selected_prefab_root(context)
        try:
            add_parameter_key(
                root, self.sequence_uuid, self.layer_name, self.track_index,
                self.parameter_index, self.key_time, self.key_type,
                self.value_kind, self.value_float, self.value_bool, self.value_vec,
                self.value_vec2, self.value_vec4, self._packed_int()
            )
            try:
                layer = find_layer(
                    load_raw_prefab(root), self.sequence_uuid, self.layer_name
                )
                par = (layer.get('tracks') or [])[self.track_index].get(
                    'parameters', []
                )[self.parameter_index]
                if par.get('component') == 'cgf::TransformComponent':
                    from .animation_import import ensure_live_track
                    ensure_live_track(
                        root, self.sequence_uuid, self.layer_name,
                        self.track_index
                    )
            except Exception:
                pass
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_edit_parameter_key(bpy.types.Operator):
    """Edit one typed Sequence parameter key without exposing raw ctype strings."""
    bl_idname = 'wot_prefab.edit_parameter_key'
    bl_label = 'Edit Sequence Parameter Key'
    bl_options = {'REGISTER', 'UNDO'}

    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()
    parameter_index: bpy.props.IntProperty()
    key_index: bpy.props.IntProperty()

    key_time: bpy.props.FloatProperty(name='Time', min=0.0)
    key_frame: bpy.props.IntProperty(
        name='Frame', min=0,
        get=float_frames_getter('key_time'), set=float_frames_setter('key_time'),
    )
    key_type: bpy.props.EnumProperty(
        name='Interpolation / Type', items=_INTERPOLATION_ITEMS, default='Linear'
    )
    value_kind: bpy.props.StringProperty(options={'HIDDEN'})
    value_float: bpy.props.FloatProperty(name='Value')
    value_bool: bpy.props.BoolProperty(name='Value')
    value_vec2: bpy.props.FloatVectorProperty(name='Value', size=2)
    value_vec: bpy.props.FloatVectorProperty(name='Value', size=3)
    value_vec4: bpy.props.FloatVectorProperty(name='Value', size=4)
    value_packed: bpy.props.StringProperty(name='Packed Colour (uint32)')
    tangent_left: bpy.props.FloatVectorProperty(name='Tangent Left', size=3)
    tangent_right: bpy.props.FloatVectorProperty(name='Tangent Right', size=3)

    def _key(self, root):
        data = load_raw_prefab(root)
        layer = find_layer(data, self.sequence_uuid, self.layer_name)
        tr = (layer.get('tracks') or [])[self.track_index]
        par = (tr.get('parameters') or [])[self.parameter_index]
        key = (par.get('keys') or [])[self.key_index]
        return data, key

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        try:
            _data, key = self._key(root)
            self.key_time = float(key.get('time', 0.0) or 0.0)
            kt = str(key.get('type') or 'Linear')
            self.key_type = kt if kt in {x[0] for x in _INTERPOLATION_ITEMS} else 'Linear'
            _set_value_fields_from_key(self, key)

            tang = key.get('tangents') or {}
            left = tang.get('left') or {}
            right = tang.get('right') or {}
            self.tangent_left = [
                float(left.get(k, 0.0) or 0.0) for k in ('x', 'y', 'z')
            ]
            self.tangent_right = [
                float(right.get(k, 0.0) or 0.0) for k in ('x', 'y', 'z')
            ]
            return context.window_manager.invoke_props_dialog(self, width=480)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, context):
        layout = self.layout
        draw_seconds_frames(layout, self, 'key_time', 'key_frame', 'Time')
        layout.prop(self, 'key_type')
        if self.value_kind == 'BOOL':
            layout.prop(self, 'value_bool')
        elif self.value_kind == 'VECTOR2':
            layout.prop(self, 'value_vec2')
        elif self.value_kind == 'VECTOR3':
            layout.prop(self, 'value_vec')
        elif self.value_kind == 'VECTOR4':
            layout.prop(self, 'value_vec4')
        elif self.value_kind == 'PACKED_COLOR':
            layout.prop(self, 'value_packed')
        elif self.value_kind == 'FLOAT':
            layout.prop(self, 'value_float')
        else:
            layout.label(text='Unsupported raw value shape; value preserved.', icon='INFO')
        layout.prop(self, 'tangent_left')
        layout.prop(self, 'tangent_right')

    def execute(self, context):
        root = _selected_prefab_root(context)
        try:
            data, key = self._key(root)
            key['time'] = float(self.key_time)
            key['type'] = str(self.key_type)
            value = key.get('value') or {}
            raw = value.get('__cvalue__')

            if self.value_kind == 'BOOL':
                value['__cvalue__'] = bool(self.value_bool)
            elif self.value_kind == 'FLOAT':
                value['__cvalue__'] = float(self.value_float)
            elif self.value_kind == 'PACKED_COLOR':
                value['__cvalue__'] = int(str(self.value_packed or '0'), 0)
            elif self.value_kind in {'VECTOR2', 'VECTOR3', 'VECTOR4'} and isinstance(raw, dict):
                if self.value_kind == 'VECTOR2':
                    vals = self.value_vec2
                    names = ('x', 'y')
                elif self.value_kind == 'VECTOR3':
                    vals = self.value_vec
                    names = ('x', 'y', 'z')
                else:
                    vals = self.value_vec4
                    names = ('x', 'y', 'z', 'w')
                    if any(k in raw for k in ('r', 'g', 'b', 'a')):
                        names = ('r', 'g', 'b', 'a')
                for i, name in enumerate(names):
                    raw[name] = float(vals[i])

            key['value'] = value
            key['tangents'] = {
                'left': {
                    'x': self.tangent_left[0],
                    'y': self.tangent_left[1],
                    'z': self.tangent_left[2],
                },
                'right': {
                    'x': self.tangent_right[0],
                    'y': self.tangent_right[1],
                    'z': self.tangent_right[2],
                },
            }
            update_raw_prefab(root, data)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


# ---------------------------------------------------------------------------
# Generic GameObject boolean editor
# ---------------------------------------------------------------------------

_MISSING = object()


def _component_path_tokens(path):
    out = []
    for token in str(path or '').split('.'):
        if token.isdigit():
            out.append(int(token))
        elif token:
            out.append(token)
    return out


def _nested_value(container, path, default=_MISSING):
    cur = container
    for token in _component_path_tokens(path):
        try:
            if isinstance(token, int):
                if not isinstance(cur, list) or token < 0 or token >= len(cur):
                    return default
                cur = cur[token]
            else:
                if not isinstance(cur, dict) or token not in cur:
                    return default
                cur = cur[token]
        except Exception:
            return default
    return cur


def _nested_set(container, path, value):
    tokens = _component_path_tokens(path)
    if not tokens:
        raise RuntimeError('Property path is empty')
    cur = container
    for i, token in enumerate(tokens[:-1]):
        next_token = tokens[i + 1]
        if isinstance(token, int):
            if not isinstance(cur, list) or token < 0 or token >= len(cur):
                raise RuntimeError('List index out of range in %s' % path)
            cur = cur[token]
            continue

        if not isinstance(cur, dict):
            raise RuntimeError('Non-object parent in %s' % path)
        child = cur.get(token)
        if child is None:
            child = [] if isinstance(next_token, int) else {}
            cur[token] = child
        cur = child

    leaf = tokens[-1]
    if isinstance(leaf, int):
        if not isinstance(cur, list) or leaf < 0 or leaf >= len(cur):
            raise RuntimeError('List index out of range in %s' % path)
        cur[leaf] = value
    else:
        if not isinstance(cur, dict):
            raise RuntimeError('Non-object parent in %s' % path)
        cur[leaf] = value


def _nested_delete(container, path):
    tokens = _component_path_tokens(path)
    if not tokens:
        return False
    cur = container
    for token in tokens[:-1]:
        if isinstance(token, int):
            if not isinstance(cur, list) or token < 0 or token >= len(cur):
                return False
            cur = cur[token]
        else:
            if not isinstance(cur, dict) or token not in cur:
                return False
            cur = cur[token]
    leaf = tokens[-1]
    if isinstance(leaf, int):
        return False
    if isinstance(cur, dict) and leaf in cur:
        del cur[leaf]
        return True
    return False


def _bool_from_raw(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {'true', '1', 'yes', 'on'}:
            return True
        if low in {'false', '0', 'no', 'off', ''}:
            return False
    return bool(value)


def _store_bool_like(old_value, value, storage_hint='BOOL'):
    value = bool(value)
    if isinstance(old_value, bool):
        return value
    if isinstance(old_value, int) and not isinstance(old_value, bool):
        return 1 if value else 0
    if isinstance(old_value, str):
        raw = old_value.strip()
        low = raw.lower()
        if low in {'1', '0'}:
            return '1' if value else '0'
        if raw.isupper() and low in {'true', 'false'}:
            return 'TRUE' if value else 'FALSE'
        if raw[:1].isupper() and low in {'true', 'false'}:
            return 'True' if value else 'False'
        return 'true' if value else 'false'
    if str(storage_hint or '').upper() == 'STRING':
        return 'true' if value else 'false'
    return value


class PREFAB_OT_toggle_component_boolean(bpy.types.Operator):
    bl_idname = 'wot_prefab.toggle_component_boolean'
    bl_label = 'Toggle GameObject Boolean'
    bl_options = {'REGISTER', 'UNDO'}

    node_uuid: bpy.props.StringProperty()
    component: bpy.props.StringProperty()
    property_path: bpy.props.StringProperty()
    storage_hint: bpy.props.StringProperty(default='BOOL')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            data = load_raw_prefab(root)
            node = index_game_objects(data['objects']).get(self.node_uuid)
            if node is None:
                raise RuntimeError('GameObject not found')
            comp = (node.get('components') or {}).get(self.component)
            if not isinstance(comp, dict):
                raise RuntimeError('Component not found: %s' % self.component)

            old = _nested_value(comp, self.property_path, _MISSING)
            current = False if old is _MISSING else _bool_from_raw(old)
            new_raw = _store_bool_like(
                None if old is _MISSING else old,
                not current,
                self.storage_hint,
            )
            _nested_set(comp, self.property_path, new_raw)
            update_raw_prefab(root, data)
            try:
                build_proxies(root, data)
            except Exception:
                pass
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_remove_component_boolean(bpy.types.Operator):
    bl_idname = 'wot_prefab.remove_component_boolean'
    bl_label = 'Remove Serialized Boolean Property'
    bl_description = 'Remove this optional field so export returns to the prefab default/absence state'
    bl_options = {'REGISTER', 'UNDO'}

    node_uuid: bpy.props.StringProperty()
    component: bpy.props.StringProperty()
    property_path: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            data = load_raw_prefab(root)
            node = index_game_objects(data['objects']).get(self.node_uuid)
            if node is None:
                raise RuntimeError('GameObject not found')
            comp = (node.get('components') or {}).get(self.component)
            if not isinstance(comp, dict):
                raise RuntimeError('Component not found: %s' % self.component)
            if _nested_delete(comp, self.property_path):
                update_raw_prefab(root, data)
                try:
                    build_proxies(root, data)
                except Exception:
                    pass
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_edit_animator_layer(bpy.types.Operator):
    bl_idname = 'wot_prefab.edit_animator_layer'
    bl_label = 'Edit BW::Animator Layer'
    bl_options = {'REGISTER', 'UNDO'}

    owner_uuid: bpy.props.StringProperty()
    layer_index: bpy.props.IntProperty()
    layer_name: bpy.props.StringProperty(name='Layer Name')
    path: bpy.props.StringProperty(name='External .seq Path')
    clip: bpy.props.StringProperty(name='Clip')
    graphics_preset: bpy.props.StringProperty(name='Graphics Preset')
    auto_start: bpy.props.BoolProperty(name='Auto Start')
    lod_scale: bpy.props.FloatProperty(name='LOD Scale', default=1.0)
    weight: bpy.props.FloatProperty(name='Weight', default=1.0)
    delay: bpy.props.StringProperty(name='Delay')
    delay_frames: bpy.props.IntProperty(
        name='Delay Frames', min=0,
        get=string_frames_getter('delay'), set=string_frames_setter('delay'),
    )
    loop: bpy.props.StringProperty(name='Loop')
    loop_count: bpy.props.StringProperty(name='Loop Count')
    speed: bpy.props.StringProperty(name='Speed')

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        owner, anim = find_animator(load_raw_prefab(root), self.owner_uuid)
        layer = (anim.get('layers') or [])[self.layer_index]
        props = layer.get('properties') or {}
        self.layer_name = layer.get('layerName') or ''
        self.path = layer.get('path') or ''
        self.clip = layer.get('clip') or ''
        self.graphics_preset = layer.get('graphicsPreset') or ''
        self.auto_start = bool(layer.get('autoStart', False))
        self.lod_scale = float(layer.get('lodScale', 1.0) or 1.0)
        self.weight = float(layer.get('weight', 1.0) or 1.0)
        self.delay = str(props.get('delay', '0'))
        self.loop = str(props.get('loop', '0'))
        self.loop_count = str(props.get('loopCount', '-1'))
        self.speed = str(props.get('speed', '1'))
        return context.window_manager.invoke_props_dialog(self, width=480)

    def draw(self, context):
        for prop in ('layer_name', 'path', 'clip', 'graphics_preset', 'auto_start', 'lod_scale', 'weight'):
            self.layout.prop(self, prop)
        draw_seconds_frames(self.layout, self, 'delay', 'delay_frames', 'Delay')
        for prop in ('loop', 'loop_count', 'speed'):
            self.layout.prop(self, prop)
        self.layout.label(text='BW::Animator references an external .seq; it is not a SequenceComponent layer.', icon='INFO')

    def execute(self, context):
        root = _selected_prefab_root(context)
        try:
            update_animator_layer(root, self.owner_uuid, self.layer_index, {
                'layerName': self.layer_name,
                'path': self.path,
                'clip': self.clip,
                'graphicsPreset': self.graphics_preset,
                'autoStart': self.auto_start,
                'lodScale': self.lod_scale,
                'weight': self.weight,
                'delay': self.delay,
                'loop': self.loop,
                'loopCount': self.loop_count,
                'speed': self.speed,
            })
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_add_animator_layer(bpy.types.Operator):
    bl_idname = 'wot_prefab.add_animator_layer'
    bl_label = 'Add BW::Animator Layer'
    owner_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty(name='Layer Name', default='layer')
    path: bpy.props.StringProperty(name='External .seq Path', default='')

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=420)

    def execute(self, context):
        root = _selected_prefab_root(context)
        try:
            add_animator_layer(root, self.owner_uuid, self.layer_name, self.path)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}



class _DeleteConfirmMixin:
    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)



class PREFAB_OT_delete_stateless_sound(_DeleteConfirmMixin, bpy.types.Operator):
    bl_idname = 'wot_prefab.delete_stateless_sound'
    bl_label = 'Delete Unassigned Wwise Event'
    bl_description = 'Delete this Sequence-less Sound3D GameObject and remove its Wwise Event if no other prefab emitter uses it'
    node_uuid: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            delete_stateless_sound(root, self.node_uuid, remove_project=True)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}



class PREFAB_OT_delete_sequence(_DeleteConfirmMixin, bpy.types.Operator):
    bl_idname = 'wot_prefab.delete_sequence'
    bl_label = 'Delete Sequence Component'
    bl_description = 'Remove this BW::SequenceComponent and all of its states/tracks; keep the owner GameObject'
    bl_options = {'REGISTER', 'UNDO'}

    sequence_uuid: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            delete_sequence(root, self.sequence_uuid)
            self.report({'INFO'}, 'BW::SequenceComponent deleted')
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_delete_state(_DeleteConfirmMixin, bpy.types.Operator):
    bl_idname = 'wot_prefab.delete_state'
    bl_label = 'Delete Prefab State'
    bl_options = {'REGISTER', 'UNDO'}
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            delete_state(root, self.sequence_uuid, self.layer_name)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_delete_content(_DeleteConfirmMixin, bpy.types.Operator):
    bl_idname = 'wot_prefab.delete_content'
    bl_label = 'Delete Prefab Content'
    bl_options = {'REGISTER', 'UNDO'}
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            delete_track(root, self.sequence_uuid, self.layer_name, self.track_index)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_delete_lookat(_DeleteConfirmMixin, bpy.types.Operator):
    bl_idname = 'wot_prefab.delete_lookat'
    bl_label = 'Delete Look At Constraint'
    bl_options = {'REGISTER', 'UNDO'}
    node_uuid: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            delete_look_at(root, self.node_uuid)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_delete_parameter(_DeleteConfirmMixin, bpy.types.Operator):
    bl_idname = 'wot_prefab.delete_parameter'
    bl_label = 'Delete Sequence Parameter'
    bl_options = {'REGISTER', 'UNDO'}
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()
    parameter_index: bpy.props.IntProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            delete_parameter(
                root, self.sequence_uuid, self.layer_name,
                self.track_index, self.parameter_index
            )
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_delete_parameter_key(_DeleteConfirmMixin, bpy.types.Operator):
    bl_idname = 'wot_prefab.delete_parameter_key'
    bl_label = 'Delete Sequence Key'
    bl_options = {'REGISTER', 'UNDO'}
    sequence_uuid: bpy.props.StringProperty()
    layer_name: bpy.props.StringProperty()
    track_index: bpy.props.IntProperty()
    parameter_index: bpy.props.IntProperty()
    key_index: bpy.props.IntProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            delete_parameter_key(
                root, self.sequence_uuid, self.layer_name, self.track_index,
                self.parameter_index, self.key_index
            )
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_delete_animator_layer(_DeleteConfirmMixin, bpy.types.Operator):
    bl_idname = 'wot_prefab.delete_animator_layer'
    bl_label = 'Delete Animator Layer'
    bl_options = {'REGISTER', 'UNDO'}
    owner_uuid: bpy.props.StringProperty()
    layer_index: bpy.props.IntProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            delete_animator_layer(root, self.owner_uuid, self.layer_index)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}




# ---------------------------------------------------------------------------
# Shift+A / hierarchy-oriented prefab GameObject creation
# ---------------------------------------------------------------------------


def _selected_parent_uuid(context, root):
    uid = selected_game_object_uuid(context)
    if uid:
        try:
            if uid in index_game_objects(load_raw_prefab(root)['objects']):
                return uid
        except Exception:
            pass
    try:
        return load_raw_prefab(root)['objects'].get('uuid') or ROOT_SERIALIZED_UUID
    except Exception:
        return ROOT_SERIALIZED_UUID


def _refresh_after_structure_edit(root):
    data = load_raw_prefab(root)
    try:
        build_proxies(root, data)
    except Exception:
        pass
    try:
        from .resource import mirror_scene_graph
        mirror_scene_graph(root, data)
    except Exception:
        pass
    try:
        from .scene_sync import capture_live_registry
        capture_live_registry(root, data)
    except Exception:
        pass


class PREFAB_OT_add_game_object(bpy.types.Operator):
    bl_idname = 'wot_prefab.add_game_object'
    bl_label = 'Add Prefab GameObject'
    bl_description = 'Create a serialized CGF GameObject under the selected prefab GameObject'
    bl_options = {'REGISTER', 'UNDO'}

    kind: bpy.props.EnumProperty(name='GameObject Type', items=[
        (KIND_TRANSFORM, 'Transform / Target', 'cgf::TransformComponent; useful for pivots/targets such as support_target'),
        (KIND_REPLICATED_TRANSFORM, 'Replicated Transform Group', 'Transform + network Replicable; useful for groups such as movable_part'),
        (KIND_SOUND, '3D Sound', 'BW::Sound3DComponent + Transform'),
        (KIND_PARTICLE, 'EFF / Particle', 'BW::Particle + Transform'),
        (KIND_COLLISION_MODEL, 'Collision Model Helper', 'Dynamic collision GameObject preset'),
        (KIND_VISIBILITY_POINT, 'Visibility Point', 'BW::DynamicVisibilityPoint + Transform'),
        (KIND_NODE_LEADER, 'Model Node / Bone Driver', 'NodeLeader + StartAtNodeTransform + Transform'),
    ], default=KIND_TRANSFORM)
    go_name: bpy.props.StringProperty(name='Name', default='GameObject')
    resource: bpy.props.StringProperty(name='Resource / Event', default='')
    sound_source_mode: bpy.props.EnumProperty(name='Sound Source', items=[
        ('EVENT_IMPORT', 'Import Wwise Event', 'Find/import an existing Event from WoT or a selected BNK'),
        ('DIRECT_AUDIO', 'Direct Audio -> New Event', 'Import WEM/WAV/audio and create a new Event for BNK export'),
        ('EVENT_ONLY', 'Event Name Only', 'Only serialize the Event name'),
    ], default='EVENT_IMPORT')
    sound_source_bnk: bpy.props.StringProperty(name='Source BNK (optional)')
    sound_audio_path: bpy.props.StringProperty(name='Audio File')
    node_name: bpy.props.StringProperty(name='Model Node / Bone', default='')
    parent_uuid: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        if root is None:
            self.report({'ERROR'}, 'Select a prefab GameObject first')
            return {'CANCELLED'}
        self.parent_uuid = _selected_parent_uuid(context, root)
        if self.kind == KIND_SOUND and self.go_name == 'GameObject':
            self.go_name = 'sound'
        elif self.kind == KIND_PARTICLE and self.go_name == 'GameObject':
            self.go_name = 'vfx'
        elif self.kind == KIND_COLLISION_MODEL and self.go_name == 'GameObject':
            self.go_name = 'collision_model'
        elif self.kind == KIND_VISIBILITY_POINT and self.go_name == 'GameObject':
            self.go_name = 'visibility_points'
        elif self.kind == KIND_REPLICATED_TRANSFORM and self.go_name == 'GameObject':
            self.go_name = 'movable_part'
        elif self.kind == KIND_NODE_LEADER:
            try:
                pb = context.active_pose_bone
            except Exception:
                pb = None
            if pb is not None:
                self.node_name = pb.name
                if self.go_name == 'GameObject':
                    self.go_name = pb.name
        return context.window_manager.invoke_props_dialog(self, width=450)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'go_name')
        if self.kind == KIND_SOUND:
            from ..wot_vfs.path_picker import draw_operator_path
            layout.prop(self, 'sound_source_mode')
            layout.prop(self, 'resource', text='Sound Event')
            if self.sound_source_mode == 'EVENT_IMPORT':
                draw_operator_path(layout, self, 'sound_source_bnk', kind='SOUND')
                layout.label(text='Leave BNK empty to search the configured WoT installation.', icon='INFO')
            elif self.sound_source_mode == 'DIRECT_AUDIO':
                draw_operator_path(layout, self, 'sound_audio_path', kind='SOUND')
            layout.label(text='This GameObject itself is serialized with BW::Sound3DComponent.', icon='SPEAKER')
            layout.label(text='cgf::TransformComponent is the spatial transform of the 3D sound emitter.', icon='INFO')
        elif self.kind == KIND_PARTICLE:
            from ..wot_vfs.path_picker import draw_operator_path
            draw_operator_path(layout, self, 'resource', kind='VFX', text='EFF / VFX Path')
        elif self.kind == KIND_NODE_LEADER:
            layout.prop(self, 'node_name')
            layout.label(text='Tip: enter Pose Mode and select a bone before Shift+A.', icon='BONE_DATA')
        layout.label(text='UUID and components are generated automatically.', icon='INFO')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            if self.kind == KIND_SOUND:
                collection = resource_from_object(root)
                if self.sound_source_mode == 'EVENT_IMPORT':
                    from ..sound_io.prefab_bridge import import_event
                    from ..wot_vfs.path_picker import resource_as_windows_path
                    with resource_as_windows_path(self.sound_source_bnk, context) as bank_path:
                        import_event(collection, self.resource, context, bank_path)
                elif self.sound_source_mode == 'DIRECT_AUDIO':
                    from ..sound_io.prefab_bridge import add_direct_event
                    if not self.resource.strip():
                        self.resource = 'mod_' + Path(self.sound_audio_path).stem
                    from ..wot_vfs.path_picker import resource_as_windows_path
                    with resource_as_windows_path(self.sound_audio_path, context) as audio_path:
                        add_direct_event(collection, self.resource, audio_path)
                if self.go_name in {'', 'GameObject', 'sound'}:
                    safe = ''.join(ch if (ch.isalnum() or ch == '_') else '_' for ch in str(self.resource or 'sound'))
                    safe = safe.strip('_') or 'sound'
                    if not safe.lower().endswith('_sfx'):
                        safe += '_sfx'
                    self.go_name = safe[-80:]

            uid = add_game_object(
                root, self.parent_uuid or _selected_parent_uuid(context, root),
                self.kind, self.go_name,
                resource=self.resource, node_name=self.node_name,
            )
            if self.kind == KIND_NODE_LEADER:
                # NodeLeader has no duplicate Empty. Bind the serialized identity
                # to the selected live PoseBone when it matches the requested node.
                try:
                    pb = context.active_pose_bone
                except Exception:
                    pb = None
                if pb is not None and (not self.node_name or pb.name == self.node_name):
                    node = index_game_objects(load_raw_prefab(root)['objects']).get(uid)
                    mirror_game_object(pb, node)
            else:
                from .importer import ensure_scene_game_object
                obj = ensure_scene_game_object(root, uid)
                if obj is not None:
                    for o in context.selected_objects:
                        o.select_set(False)
                    obj.select_set(True)
                    context.view_layer.objects.active = obj
            _refresh_after_structure_edit(root)
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_add_dynamic_model(bpy.types.Operator, ImportHelper):
    bl_idname = 'wot_prefab.add_dynamic_model'
    bl_label = 'Add Prefab Dynamic Model'
    bl_description = 'Create a BW::DynamicModel GameObject and import its model as the live Blender representation'
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = '.model'
    filter_glob: bpy.props.StringProperty(default='*.model;*.temp_model', options={'HIDDEN'})
    go_name: bpy.props.StringProperty(name='GameObject Name', default='normal_model')
    model_preset: bpy.props.EnumProperty(name='Prefab Components', items=[
        ('VEHICLE_VISUAL', 'Vehicle Visual', 'DynamicModel plus visibility/selectable/fashion/decal components learned from vehicle prefabs'),
        ('MINIMAL', 'Minimal Dynamic Model', 'Only DynamicModel + Transform + Replicable'),
    ], default='VEHICLE_VISUAL')
    import_empty: bpy.props.BoolProperty(name='Import Empty', default=True)
    import_textures: bpy.props.BoolProperty(name='Import Textures', default=True)
    parent_uuid: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        root = _selected_prefab_root(context)
        if root is None:
            self.report({'ERROR'}, 'Select a prefab GameObject first')
            return {'CANCELLED'}
        self.parent_uuid = _selected_parent_uuid(context, root)
        return ImportHelper.invoke(self, context, event)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'go_name')
        layout.prop(self, 'model_preset')
        layout.prop(self, 'import_empty')
        layout.prop(self, 'import_textures')
        layout.label(text='Files under res_mods/<version>/ are stored as WoT resource-relative paths.', icon='INFO')
        layout.label(text='Other filesystem paths are allowed for editing but will trigger an export-path warning.', icon='ERROR')

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            model_name, valid_resource = model_resource_path_from_file(self.filepath)
            uid = add_game_object(
                root, self.parent_uuid or _selected_parent_uuid(context, root),
                KIND_DYNAMIC_MODEL, self.go_name,
                model_name=model_name, model_preset=self.model_preset,
            )
            from .importer import ensure_scene_game_object
            anchor = ensure_scene_game_object(root, uid)
            data = load_raw_prefab(root)
            node = index_game_objects(data['objects']).get(uid)
            col = resource_from_object(root)
            report = []
            binding = import_dynamic_model(
                node, anchor.parent if anchor is not None else root,
                col, instance_id(root), os.path.dirname(self.filepath), report,
                existing_anchor=anchor, explicit_file=self.filepath,
                import_textures=self.import_textures, import_empty=self.import_empty,
            )
            # The DynamicModel modelName is mirrored both on the serialized GO
            # and on the imported Armature for convenient live editing.
            if binding.get('anchor') is not None:
                binding['anchor']['wot_prefab_dynamic_model'] = model_name
                mirror_game_object(binding['anchor'], node)
            if binding.get('armature') is not None:
                binding['armature']['wot_prefab_dynamic_model'] = model_name
            _refresh_after_structure_edit(root)
            if not valid_resource:
                self.report({'WARNING'}, 'Model is outside res_mods/<version>; modelName currently stores the filesystem path: %s' % model_name)
            else:
                self.report({'INFO'}, 'DynamicModel added: %s' % model_name)
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_lookat_target_from_selection(bpy.types.Operator):
    bl_idname = 'wot_prefab.lookat_target_from_selection'
    bl_label = 'Use Selected LookAt Target'
    bl_description = 'Use the selected prefab Object/PoseBone as BW::LookAtConstraintComponent target'
    bl_options = {'REGISTER', 'UNDO'}

    node_uuid: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        uid = _selected_scene_target_uuid(context, root)
        if not uid:
            self.report({'ERROR'}, 'Selected element cannot be represented as a prefab GameObject/NodeLeader target')
            return {'CANCELLED'}
        try:
            data = load_raw_prefab(root)
            owner = index_game_objects(data['objects']).get(self.node_uuid)
            comps = (owner or {}).setdefault('components', {})
            comp = comps.get('BW::LookAtConstraintComponent')
            if not isinstance(comp, dict):
                comp = {
                    'target': uid,
                    'upRefObject': uid,
                    'forward': '-Y',
                    'up': 'Z',
                    'upRef': 'Y',
                }
                comps['BW::LookAtConstraintComponent'] = comp
            else:
                comp['target'] = uid
                comp['upRefObject'] = uid
            update_raw_prefab(root, data)
            ensure_look_at(root, self.node_uuid)
            _refresh_after_structure_edit(root)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_focus_prefab_target(bpy.types.Operator):
    bl_idname = 'wot_prefab.focus_prefab_target'
    bl_label = 'Select Prefab Target'
    bl_description = 'Select the serialized target GameObject/PoseBone in Blender'
    node_uuid: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        live = resolve_node_binding(root, self.node_uuid) if root else None
        if not live:
            self.report({'ERROR'}, 'Target has no live Blender representation')
            return {'CANCELLED'}
        try:
            if context.active_object and context.active_object.mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
        except Exception:
            pass
        for obj in list(context.selected_objects):
            try: obj.select_set(False)
            except Exception: pass
        if live.get('kind') == 'BONE':
            arm = live.get('armature'); pbone = live.get('bone')
            if arm is None or pbone is None:
                return {'CANCELLED'}
            arm.hide_set(False); arm.select_set(True); context.view_layer.objects.active = arm
            try:
                bpy.ops.object.mode_set(mode='POSE')
                for b in arm.data.bones: b.select = False
                pbone.bone.select = True
                arm.data.bones.active = pbone.bone
            except Exception:
                pass
        else:
            obj = live.get('object')
            if obj is None: return {'CANCELLED'}
            obj.hide_set(False); obj.select_set(True); context.view_layer.objects.active = obj
        return {'FINISHED'}


class PREFAB_OT_reparent_selected_here(bpy.types.Operator):
    bl_idname = 'wot_prefab.reparent_selected_here'
    bl_label = 'Move Selected Prefab GO Here'
    bl_description = 'Reparent one other selected serialized prefab GameObject under the active prefab GameObject'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        dest_root = _selected_prefab_root(context)
        dest_obj = context.active_object
        if dest_root is None or dest_obj is None:
            return {'CANCELLED'}
        dest_uid = _selected_parent_uuid(context, dest_root)
        candidates = [o for o in context.selected_objects if o != dest_obj and object_uuid(o)]
        if len(candidates) != 1:
            self.report({'ERROR'}, 'Select exactly one prefab GameObject plus the active destination parent')
            return {'CANCELLED'}
        src_obj = candidates[0]
        src_root = root_from_object(src_obj)
        if src_root is None:
            self.report({'ERROR'}, 'Source is not a prefab GameObject')
            return {'CANCELLED'}
        if src_root != dest_root:
            self.report({'ERROR'}, 'Cross-prefab transfer is not yet safe for model/Sequence references; use same-prefab reparenting for now')
            return {'CANCELLED'}
        try:
            reparent_game_object(dest_root, object_uuid(src_obj), dest_uid)
            live_parent = resolve_node_binding(dest_root, dest_uid)
            if live_parent and live_parent.get('kind') == 'OBJECT':
                src_obj.parent = live_parent.get('object')
            _refresh_after_structure_edit(dest_root)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class PREFAB_OT_export_resource(bpy.types.Operator, ExportHelper):
    bl_idname = 'wot_prefab.export_resource'
    bl_label = 'Export WoT Prefab'
    bl_description = 'Export the active WoT prefab resource Collection from the live Blender scene'
    bl_options = {'REGISTER'}

    filename_ext = '.prefab'
    filter_glob: bpy.props.StringProperty(default='*.prefab', options={'HIDDEN'})
    collection_name: bpy.props.StringProperty(options={'HIDDEN'})
    sound_bank_path: bpy.props.StringProperty(name='Sound Bank Output')
    pretty_print: bpy.props.BoolProperty(
        name='Pretty Print',
        description='Write readable tab-indented JSON. Whitespace does not change prefab semantics',
        default=True,
    )

    @classmethod
    def poll(cls, context):
        try:
            alc = context.view_layer.active_layer_collection
            col = alc.collection if alc is not None else None
            return is_resource_collection(col)
        except Exception:
            return False

    def _collection(self, context):
        col = bpy.data.collections.get(self.collection_name) if self.collection_name else None
        if col is not None and is_resource_collection(col):
            return col
        try:
            alc = context.view_layer.active_layer_collection
            col = alc.collection if alc is not None else None
            return col if is_resource_collection(col) else None
        except Exception:
            return None

    def invoke(self, context, event):
        col = self._collection(context)
        if col is None:
            self.report({'ERROR'}, 'Outliner/View Layer active Collection is not a WoT prefab resource')
            return {'CANCELLED'}
        self.collection_name = col.name
        root = root_object(col)
        src = source_path(root) if root is not None else ''
        basename = col.name
        if not basename.lower().endswith('.prefab'):
            basename += '.prefab'
        if src:
            # Use the original directory as a convenience, but do not silently
            # write anything until the user confirms in Blender's file browser.
            self.filepath = str(Path(src).with_name(basename))
        else:
            self.filepath = basename
        try:
            self.sound_bank_path = str(getattr(col, 'wot_sound_bank_output', '') or '')
            from ..sound_io.project import needs_bank_export
            if needs_bank_export(col) and not self.sound_bank_path:
                base = os.path.splitext(os.path.abspath(self.filepath))[0]
                self.sound_bank_path = base + '.bnk'
        except Exception:
            pass
        return ExportHelper.invoke(self, context, event)

    def draw(self, context):
        self.layout.prop(self, 'pretty_print')
        col = self._collection(context)
        if col is not None:
            try:
                from ..sound_io.project import needs_bank_export
                if needs_bank_export(col):
                    box = self.layout.box()
                    box.label(text='Sound edits require bank output.', icon='SPEAKER')
                    from ..wot_vfs.path_picker import draw_operator_path
                    draw_operator_path(box, self, 'sound_bank_path', kind='SOUND', purpose='EXPORT', text='Custom Bank / Output Root')
                    box.label(text='New Events -> this custom BNK; edited stock Events -> original source BNK names beside it.', icon='INFO')
                    box.label(text='Unchanged stock Events are not re-exported.', icon='INFO')
            except Exception:
                pass

    def execute(self, context):
        col = self._collection(context)
        if col is None:
            self.report({'ERROR'}, 'Selected/active Collection is not exportable as a WoT prefab')
            return {'CANCELLED'}
        try:
            from ..sound_io.project import needs_bank_export
            if needs_bank_export(col):
                if not str(self.sound_bank_path or '').strip():
                    raise RuntimeError('Sound Bank Output is required for new/editable sound Events')
                col.wot_sound_bank_output = self.sound_bank_path

            path, warnings, report = export_prefab(
                col, self.filepath, context.scene, pretty=self.pretty_print
            )

            if needs_bank_export(col):
                from ..sound_io.prefab_bridge import export_prefab_sound_banks
                root = root_object(col)
                from ..wot_vfs.path_picker import export_target_path
                bank_export = export_prefab_sound_banks(root, context, export_target_path(self.sound_bank_path, context))
                for bank_result in bank_export.get('results', []):
                    if bank_result.get('role') == 'SOURCE_BANK_OVERRIDE':
                        report.append(
                            'WWISE SOURCE OVERRIDE: %s | edited Sound=%d HIRC=%d media=%d' % (
                                bank_result['path'], int(bank_result.get('edited_sounds') or 0),
                                bank_result['hirc'], bank_result['media']
                            )
                        )
                    else:
                        report.append(
                            'WWISE CUSTOM BNK: %s | HIRC=%d media=%d' % (
                                bank_result['path'], bank_result['hirc'], bank_result['media']
                            )
                        )
                if bank_export.get('unchanged'):
                    report.append(
                        'WWISE ORIGINAL BANKS: %d unchanged Event(s) left to game originals' %
                        len(bank_export['unchanged'])
                    )
            for line in warnings[:4]:
                self.report({'WARNING'}, line)
            self.report({'INFO'}, 'Prefab exported: %s' % path)
            print('[WoT Prefab Export] %s' % path)
            for line in report:
                print('[WoT Prefab Export] %s' % line)
            return {'FINISHED'}
        except Exception as exc:
            traceback.print_exc()
            self.report({'ERROR'}, 'Prefab export failed: %s' % exc)
            return {'CANCELLED'}


class PREFAB_OT_edit_eff(bpy.types.Operator):
    bl_idname = 'wot_prefab.edit_eff'
    bl_label = 'Edit EFF / Particle'
    owner_uuid: bpy.props.StringProperty()

    def execute(self, context):
        root = _selected_prefab_root(context)
        if root is None:
            return {'CANCELLED'}
        try:
            from .resource import resource_from_object, object_uuid
            col = resource_from_object(root)
            owner = next((o for o in col.all_objects if object_uuid(o) == self.owner_uuid), None) if col else None
            if owner is None:
                raise RuntimeError('Prefab effect owner is not live in Blender')
            target = None
            stack = list(owner.children)
            while stack:
                o = stack.pop(0)
                if o.get('wot_eff_root') or o.get('wot_vfx_root'):
                    target = o; break
                stack.extend(list(o.children))
            if target is None:
                raise RuntimeError('Imported EFF/VFX tree is not available for this prefab effect')
            bpy.ops.object.select_all(action='DESELECT')
            target.hide_set(False); target.select_set(True); context.view_layer.objects.active = target
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


CLASSES = (
    PREFAB_OT_new_resource,
    PREFAB_OT_edit_eff,
    PREFAB_OT_export_resource,
    PREFAB_OT_add_game_object,
    PREFAB_OT_add_dynamic_model,
    PREFAB_OT_lookat_target_from_selection,
    PREFAB_OT_focus_prefab_target,
    PREFAB_OT_reparent_selected_here,
    IMPORT_OT_wot_prefab,
    PREFAB_OT_activate_layer,
    PREFAB_OT_set_sequence_default_layer,
    PREFAB_OT_toggle_section,
    PREFAB_OT_select_content,
    PREFAB_OT_edit_root,
    PREFAB_OT_add_sequence,
    PREFAB_OT_add_state,
    PREFAB_OT_edit_state,
    PREFAB_OT_edit_sequence,
    PREFAB_OT_track_target_from_selection,
    PREFAB_OT_focus_track_target,
    PREFAB_OT_add_content,
    PREFAB_OT_edit_content,
    PREFAB_OT_add_transform_channels,
    PREFAB_OT_edit_action_name,
    PREFAB_OT_edit_lookat,
    PREFAB_OT_add_lookat,
    PREFAB_OT_toggle_component_boolean,
    PREFAB_OT_remove_component_boolean,
    PREFAB_OT_edit_parameter,
    PREFAB_OT_add_parameter,
    PREFAB_OT_add_parameter_key,
    PREFAB_OT_edit_parameter_key,
    PREFAB_OT_edit_animator_layer,
    PREFAB_OT_add_animator_layer,
    PREFAB_OT_delete_stateless_sound,
    PREFAB_OT_delete_sequence,
    PREFAB_OT_delete_state,
    PREFAB_OT_delete_content,
    PREFAB_OT_delete_lookat,
    PREFAB_OT_delete_parameter,
    PREFAB_OT_delete_parameter_key,
    PREFAB_OT_delete_animator_layer,
)
