# -*- coding: utf-8 -*-
import bpy

from .constants import PROP_PROXY_LOCK
from .raw_storage import load_raw_prefab
from .schema import (
    layer_catalog, layer_contents, index_game_objects, animator_catalog,
    find_layer, sequence_catalog, layer_display_name, named_state_references,
)
from .proxies import state_proxy, track_proxy
from .live_edit import resolve_animation, live_layer_contents, model_scene_status
from .scene_sync import schedule_sync
from .schema_catalog import parameter_entries, boolean_entries
from .resource import (
    is_root_object, selected_content, active_state, ui_expanded,
    resource_from_object, root_from_object, selected_game_object_uuid, object_uuid,
)
from .time_fields import draw_seconds_frames, seconds_frames_text


EDIT_ICON = 'GREASEPENCIL'



def menu_import(self, context):
    # No IMPORT/download-looking icon: a prefab is a scene resource, not a downloader.
    self.layout.operator('import_scene.wot_prefab', text='World of Tanks Prefab (.prefab)')


def menu_export(self, context):
    # Always draw the entry. Blender evaluates PREFAB_OT_export_resource.poll()
    # and greys it out when the active View Layer Collection is not a prefab
    # resource. This keeps File > Export stable instead of hiding entries.
    self.layout.operator(
        'wot_prefab.export_resource',
        text='World of Tanks Prefab (.prefab)',
        icon='OUTLINER_COLLECTION',
    )


def menu_add(self, context):
    # Keep the normal Blender Add menu intact, but expose exactly one prefab
    # entry.  Its submenu is context-sensitive to the currently selected prefab
    # GameObject.  scene_sync rejects ordinary Blender objects if the user tries
    # to place them inside a prefab resource Collection.
    self.layout.separator()
    self.layout.menu('VIEW3D_MT_wot_prefab_add', text='WoT Prefab', icon='OUTLINER_COLLECTION')


class VIEW3D_MT_wot_prefab_add(bpy.types.Menu):
    bl_idname = 'VIEW3D_MT_wot_prefab_add'
    bl_label = 'WoT Prefab'

    def draw(self, context):
        layout = self.layout
        root = root_from_object(context.active_object)
        if root is None:
            layout.operator('wot_prefab.new_resource', text='Create New Prefab', icon='FILE_NEW')
            return

        uid = selected_game_object_uuid(context)
        resource = resource_from_object(root)

        try:
            data = load_raw_prefab(root)
            node = index_game_objects(data['objects']).get(uid) or data['objects']
            comps = node.get('components') or {}
        except Exception:
            node = {}
            comps = {}

        layout.label(text='Add child to: %s' % (node.get('name') or root.name), icon='OUTLINER_OB_EMPTY')
        layout.separator()

        op = layout.operator('wot_prefab.add_game_object', text='Transform / Target GameObject', icon='EMPTY_DATA')
        op.kind = 'TRANSFORM'
        op = layout.operator('wot_prefab.add_game_object', text='Replicated Transform Group', icon='EMPTY_DATA')
        op.kind = 'REPLICATED_TRANSFORM'
        op = layout.operator('wot_prefab.add_game_object', text='3D Sound GameObject', icon='SPEAKER')
        op.kind = 'SOUND'
        op = layout.operator('wot_prefab.add_game_object', text='VFX / Particle GameObject', icon='PARTICLES')
        op.kind = 'PARTICLE'
        layout.operator('wot_prefab.add_dynamic_model', text='Dynamic Model GameObject...', icon='ARMATURE_DATA')

        # DynamicModel children seen in real vehicle prefabs include collision,
        # visibility points and NodeLeader bone drivers.  Only show these high-
        # confidence specialized entries when the selected GO owns DynamicModel.
        if isinstance(comps.get('BW::DynamicModel'), dict):
            layout.separator()
            layout.label(text='DynamicModel children', icon='MODIFIER')
            op = layout.operator('wot_prefab.add_game_object', text='Collision Model Helper', icon='MESH_CUBE')
            op.kind = 'COLLISION_MODEL'
            op = layout.operator('wot_prefab.add_game_object', text='Visibility Point', icon='HIDE_OFF')
            op.kind = 'VISIBILITY_POINT'
            op = layout.operator('wot_prefab.add_game_object', text='Node / Bone Driver', icon='BONE_DATA')
            op.kind = 'NODE_LEADER'

        if len(getattr(context, 'selected_objects', []) or []) > 1:
            layout.separator()
            layout.operator('wot_prefab.reparent_selected_here', text='Move Selected Prefab GO Here', icon='CON_CHILDOF')

        layout.separator()
        layout.label(text='Only serialized prefab GameObjects belong in this Collection.', icon='INFO')


def _is_prefab_root(obj):
    return is_root_object(obj)


def _selected_key(root):
    return selected_content(root)


def _selected_item(root, contents):
    key = _selected_key(root)
    if not key:
        return None
    try:
        _, _, ti = key.rsplit('|', 2)
        ti = int(ti)
    except Exception:
        return None
    return next((x for x in contents if x['track_index'] == ti), None)


def _draw_state_settings(layout, root, seq_uuid, lname):
    proxy = state_proxy(root, seq_uuid, lname)
    if proxy is None:
        return
    box = layout.box()
    head = box.row(align=True)
    head.label(text='State settings', icon='SETTINGS')
    op = head.operator('wot_prefab.edit_state', text='', icon=EDIT_ICON)
    op.sequence_uuid = seq_uuid
    op.layer_name = lname

    box.prop(proxy, 'wot_prefab_state_name', text='Name')
    draw_seconds_frames(box, proxy, 'wot_prefab_state_duration', 'wot_prefab_state_duration_frames', 'Duration')
    row = box.row(align=True)
    row.prop(proxy, 'wot_prefab_state_loop')
    row.prop(proxy, 'wot_prefab_state_pause_on_end')
    box.prop(proxy, 'wot_prefab_state_always_enabled', text='Always Enabled')
    box.label(text='Live prefab fields; Blender preview follows Loop/Pause on End.', icon='LINKED')


def _draw_constraint(layout, root, active_seq, active_layer, node_uuid, con, node, idx):
    """Draw GameObject-level components separately from Sequence state data."""
    comp = (node.get('components') or {}).get('BW::LookAtConstraintComponent')

    box = layout.box()
    head = box.row(align=True)
    head.label(text='Target GameObject components (global)', icon='PROPERTIES')
    if not isinstance(comp, dict):
        add = head.operator('wot_prefab.add_lookat', text='', icon='ADD')
        add.sequence_uuid = active_seq
        add.layer_name = active_layer
        add.node_uuid = node_uuid
        pick = head.operator('wot_prefab.lookat_target_from_selection', text='', icon='EYEDROPPER')
        pick.node_uuid = node_uuid
        box.label(text='No Look At component. + opens settings; eyedropper creates it using the selected prefab target.', icon='INFO')
        box.label(text='Components live on the GameObject, not inside one Sequence state.', icon='LINKED')
        return

    target_node = idx.get(comp.get('target')) or {}
    owner_name = node.get('name') or '?'
    target_name = target_node.get('name') or comp.get('target') or '?'

    row = box.row(align=True)
    row.label(text='Look At: %s -> %s' % (owner_name, target_name), icon='CONSTRAINT_BONE')
    edit = row.operator('wot_prefab.edit_lookat', text='', icon=EDIT_ICON)
    edit.sequence_uuid = active_seq
    edit.layer_name = active_layer
    edit.node_uuid = node_uuid
    delete = row.operator('wot_prefab.delete_lookat', text='', icon='TRASH')
    delete.node_uuid = node_uuid
    box.label(text='Global component: it affects this GameObject in every state while the object/component is active.', icon='INFO')

    src = box.row(align=True)
    src.label(text='CGF Forward %s | Up %s | UpRef %s' % (
        comp.get('forward', '?'), comp.get('up', '?'), comp.get('upRef', '?')
    ))

    if con is None:
        box.label(text='Live Blender Track To missing; pencil can edit/rebuild from the serialized component.', icon='ERROR')
        return

    native = box.box()
    native.label(text='Live Blender Track To', icon='LINKED')
    native.prop(con, 'target', text='Target')
    row = native.row(align=True)
    row.prop(con, 'track_axis', text='Track')
    row.prop(con, 'up_axis', text='Up')
    if hasattr(con, 'use_target_z'):
        native.prop(con, 'use_target_z', text='Target Z Up Reference')
    if hasattr(con, 'target_space') and hasattr(con, 'owner_space'):
        row = native.row(align=True)
        row.prop(con, 'target_space', text='Target Space')
        row.prop(con, 'owner_space', text='Owner Space')
    native.prop(con, 'influence', text='Influence')

    target_obj = getattr(con, 'target', None)
    tgt = box.box()
    row = tgt.row(align=True)
    row.label(text='Target GameObject: %s' % (target_obj.name if target_obj is not None else target_name), icon='EMPTY_DATA')
    pick = row.operator('wot_prefab.lookat_target_from_selection', text='', icon='EYEDROPPER')
    pick.node_uuid = node_uuid
    focus = row.operator('wot_prefab.focus_prefab_target', text='', icon='ZOOM_SELECTED')
    focus.node_uuid = comp.get('target') or ''
    tgt.label(text='Eyedropper: use selected prefab Object/PoseBone | Focus: select target in scene', icon='INFO')

def _draw_parameter_keys(box, root, active_seq, active_layer, item, data):
    """Draw only non-transform Sequence parameters.

    Transform keyframes belong in Blender's Action/Dope Sheet/Graph Editor.
    WoT still serializes X/Y/Z as separate parameter paths, but exposing that
    low-level split here duplicates Blender's own animation UI and makes the
    track editor unnecessarily noisy.
    """
    layer = find_layer(data, active_seq, active_layer)
    if layer is None:
        return
    tracks = layer.get('tracks', []) or []
    if item['track_index'] < 0 or item['track_index'] >= len(tracks):
        return
    tr = tracks[item['track_index']]
    params = tr.get('parameters', []) or []

    transform_params = [
        (pi, par) for pi, par in enumerate(params)
        if par.get('component') == 'cgf::TransformComponent'
    ]
    other_params = [
        (pi, par) for pi, par in enumerate(params)
        if par.get('component') != 'cgf::TransformComponent'
    ]

    # TransformComponent is animation, not a static Sound property. WoT stores
    # individual axes, but Blender users should author it as one familiar
    # Location/Rotation/Scale group and edit the resulting F-Curves in Action
    # Editor. This avoids the old seven-property + seven-key setup dialog.
    tbox = box.box()
    trow = tbox.row(align=True)
    trow.label(text='Transform animation (%d serialized channel%s)' % (len(transform_params), '' if len(transform_params)==1 else 's'), icon='ORIENTATION_GIMBAL')
    quick = tbox.row(align=True)
    for preset, label in (('LOCATION','Location'),('ROTATION','Rotation'),('SCALE','Scale'),('FULL','Full Transform')):
        op = quick.operator('wot_prefab.add_transform_channels', text=label, icon='ADD' if preset=='FULL' else 'NONE')
        op.sequence_uuid = active_seq; op.layer_name = active_layer; op.track_index = item['track_index']; op.preset = preset; op.quick_apply = True
    tbox.label(text='These are real Blender Action/F-Curve channels for this track target; WoT serialization stays synchronized.', icon='INFO')

    pbox = box.box()
    head = pbox.row(align=True)
    head.label(
        text='Component / property animation parameters (%d)' % len(other_params),
        icon='FCURVE'
    )
    add = head.operator('wot_prefab.add_parameter', text='', icon='ADD')
    add.sequence_uuid = active_seq
    add.layer_name = active_layer
    add.track_index = item['track_index']

    try:
        target_node = item.get('node') or {}
        target_components = [
            name for name in (target_node.get('components') or {}).keys()
            if parameter_entries(name)
        ]
        if target_components:
            pbox.label(
                text='Available on target: %s' % ', '.join(target_components),
                icon='PROPERTIES'
            )
    except Exception:
        pass

    if not other_params:
        pbox.label(
            text='Use Full Transform above for movement. + below adds non-transform component properties such as BW::Sound3DComponent.',
            icon='INFO'
        )
        return

    for pi, par in other_params:
        path = '.'.join(
            str(x.get('__cvalue__')) for x in (par.get('property') or [])
            if isinstance(x, dict) and '__cvalue__' in x
        ) or '<property>'
        component = par.get('component') or '?'
        row = pbox.row(align=True)
        row.label(text='%s : %s' % (component, path))
        row.label(text='%d key(s)' % len(par.get('keys', []) or []))

        edit = row.operator('wot_prefab.edit_parameter', text='', icon=EDIT_ICON)
        edit.sequence_uuid = active_seq
        edit.layer_name = active_layer
        edit.track_index = item['track_index']
        edit.parameter_index = pi

        addk = row.operator('wot_prefab.add_parameter_key', text='', icon='ADD')
        addk.sequence_uuid = active_seq
        addk.layer_name = active_layer
        addk.track_index = item['track_index']
        addk.parameter_index = pi

        dele = row.operator('wot_prefab.delete_parameter', text='', icon='TRASH')
        dele.sequence_uuid = active_seq
        dele.layer_name = active_layer
        dele.track_index = item['track_index']
        dele.parameter_index = pi

        for ki, key in enumerate(par.get('keys', []) or []):
            sub = pbox.row(align=True)
            sub.separator(factor=1.5)
            value = (key.get('value') or {}).get('__cvalue__')
            if isinstance(value, dict):
                value_text = ', '.join(
                    '%s=%.3g' % (k, value[k])
                    for k in ('x', 'y', 'z', 'w') if k in value
                )
            else:
                value_text = str(value)
            key_seconds = float(key.get('time', 0.0) or 0.0)
            sub.label(text='t=%s  %s  %s' % (
                seconds_frames_text(key_seconds),
                key.get('type') or '?',
                value_text
            ))

            op = sub.operator(
                'wot_prefab.edit_parameter_key', text='', icon=EDIT_ICON
            )
            op.sequence_uuid = active_seq
            op.layer_name = active_layer
            op.track_index = item['track_index']
            op.parameter_index = pi
            op.key_index = ki

            dele = sub.operator(
                'wot_prefab.delete_parameter_key', text='', icon='TRASH'
            )
            dele.sequence_uuid = active_seq
            dele.layer_name = active_layer
            dele.track_index = item['track_index']
            dele.parameter_index = pi
            dele.key_index = ki

def _draw_animation_editor(layout, root, active_seq, active_layer, item, data, idx):
    live = resolve_animation(root, active_seq, active_layer, item['object_uuid'])

    box = layout.box()
    head = box.row(align=True)
    head.label(text='Animation editor', icon='ACTION')
    dele = head.operator('wot_prefab.delete_content', text='', icon='TRASH')
    dele.sequence_uuid = active_seq
    dele.layer_name = active_layer
    dele.track_index = item['track_index']

    # ------------------------------------------------------------------
    # Track Target
    # ------------------------------------------------------------------
    target_row = box.row(align=True)
    target_row.label(text='Track Target:')
    target_row.label(text=item['label'])

    # Dropdown / explicit target editor.
    edit = target_row.operator(
        'wot_prefab.edit_content', text='', icon=EDIT_ICON
    )
    edit.sequence_uuid = active_seq
    edit.layer_name = active_layer
    edit.track_index = item['track_index']

    # Use whatever prefab Object/PoseBone the user currently selected.
    pick = target_row.operator(
        'wot_prefab.track_target_from_selection',
        text='', icon='EYEDROPPER'
    )
    pick.sequence_uuid = active_seq
    pick.layer_name = active_layer
    pick.track_index = item['track_index']

    # Select the target in scene; PoseBone targets enter Pose Mode and the
    # bottom Timeline/Dope Sheet is switched to Action Editor.
    focus = target_row.operator(
        'wot_prefab.focus_track_target',
        text='', icon='ZOOM_SELECTED'
    )
    focus.sequence_uuid = active_seq
    focus.layer_name = active_layer
    focus.track_index = item['track_index']

    box.label(
        text='Eyedropper: selected imported bone becomes a NodeLeader target automatically.',
        icon='INFO'
    )

    try:
        target_node = item.get('node') or {}
        target_comps = target_node.get('components') or {}
        if isinstance(target_comps.get('BW::LookAtConstraintComponent'), dict):
            box.label(
                text='This target also has global LookAt: position animation can combine with it; rotation may be overridden by LookAt.',
                icon='CONSTRAINT_BONE'
            )
    except Exception:
        pass

    if live is None:
        box.label(text='Live Blender target unresolved', icon='ERROR')
    elif live.get('missing_reason'):
        box.label(text=live.get('missing_reason'), icon='ERROR')

    # Explicit Sequence track time window.
    proxy = track_proxy(root, active_seq, active_layer, item['track_index'])
    if proxy is not None:
        draw_seconds_frames(box, proxy, 'wot_prefab_track_start', 'wot_prefab_track_start_frames', 'Track Start')
        draw_seconds_frames(box, proxy, 'wot_prefab_track_end', 'wot_prefab_track_end_frames', 'Track End')

    # Blender Action is the actual editable transform animation datablock.
    action = live.get('action') if live else None
    if action is not None:
        row = box.row(align=True)
        row.label(text='Blender Action:')
        row.prop(action, 'name', text='')
        op = row.operator(
            'wot_prefab.edit_action_name', text='', icon=EDIT_ICON
        )
        op.sequence_uuid = active_seq
        op.layer_name = active_layer
        op.node_uuid = item['object_uuid']
        box.label(
            text='Transform keys are edited in Action Editor / Dope Sheet / Graph Editor.',
            icon='GRAPH'
        )
    else:
        box.label(
            text='No live Blender Action yet. Add Transform data or another animatable property.',
            icon='INFO'
        )

    # Do NOT duplicate target Location/Rotation/Scale here. The scene itself is
    # the authoritative transform editor.
    _draw_parameter_keys(
        box, root, active_seq, active_layer, item, data
    )

    # ------------------------------------------------------------------
    # Global target components
    # ------------------------------------------------------------------
    # LookAt is NOT a Sequence-track property. If the target GameObject already
    # owns BW::LookAtConstraintComponent, it applies across states while that
    # component is active. Selecting the target for a Transform track does not
    # create a new LookAt; this section merely exposes the GO's existing global
    # component and allows explicit add/remove.
    node = idx.get(item['object_uuid']) or {}
    comp = (node.get('components') or {}).get('BW::LookAtConstraintComponent')

    gbox = box.box()
    grow = gbox.row(align=True)
    grow.label(text='Target GameObject components (global)', icon='PROPERTIES')

    if isinstance(comp, dict):
        target = idx.get(comp.get('target')) or {}
        grow.label(
            text='Look At -> %s' % (
                target.get('name') or comp.get('target') or '?'
            ),
            icon='CONSTRAINT_BONE'
        )
        edit = grow.operator(
            'wot_prefab.edit_lookat', text='', icon=EDIT_ICON
        )
        edit.sequence_uuid = active_seq
        edit.layer_name = active_layer
        edit.node_uuid = item['object_uuid']
        pick = grow.operator(
            'wot_prefab.lookat_target_from_selection', text='', icon='EYEDROPPER'
        )
        pick.node_uuid = item['object_uuid']
        focus = grow.operator(
            'wot_prefab.focus_prefab_target', text='', icon='ZOOM_SELECTED'
        )
        focus.node_uuid = comp.get('target') or ''
        delete = grow.operator(
            'wot_prefab.delete_lookat', text='', icon='TRASH'
        )
        delete.node_uuid = item['object_uuid']
        gbox.label(
            text='This LookAt belongs to the GameObject itself, not to this state/track.',
            icon='INFO'
        )
    else:
        add = grow.operator(
            'wot_prefab.add_lookat', text='Add Look At', icon='ADD'
        )
        add.sequence_uuid = active_seq
        add.layer_name = active_layer
        add.node_uuid = item['object_uuid']
        pick = grow.operator('wot_prefab.lookat_target_from_selection', text='', icon='EYEDROPPER')
        pick.node_uuid = item['object_uuid']
        gbox.label(
            text='No global LookAt. + opens settings; eyedropper creates one using the selected prefab target.',
            icon='INFO'
        )


def _draw_sound_vfx_editor(layout, root, active_seq, active_layer, item, data):
    proxy = track_proxy(root, active_seq, active_layer, item['track_index'])
    box = layout.box()
    head = box.row(align=True)
    head.label(
        text='%s editor' % item['category'].title(),
        icon='SPEAKER' if item['category'] == 'SOUND' else 'PARTICLES'
    )
    op = head.operator('wot_prefab.edit_content', text='', icon=EDIT_ICON)
    op.sequence_uuid = active_seq
    op.layer_name = active_layer
    op.track_index = item['track_index']
    dele = head.operator('wot_prefab.delete_content', text='', icon='TRASH')
    dele.sequence_uuid = active_seq
    dele.layer_name = active_layer
    dele.track_index = item['track_index']

    if proxy is None:
        box.label(text='Editable Blender proxy missing', icon='ERROR')
        return

    box.prop(proxy, 'wot_prefab_item_name', text='Serialized GO Name')
    resource_row = box.row(align=True)
    resource_row.prop(proxy, 'wot_prefab_resource', text='Event' if item['category'] == 'SOUND' else 'Effect')
    if item['category'] != 'SOUND':
        button = resource_row.operator('wot_vfs.pick_path', text='', icon='FILE_FOLDER')
        button.owner_type = 'OBJECT'
        button.owner_name = proxy.name
        button.property_name = 'wot_prefab_resource'
        button.filter_kind = 'VFX'

    draw_seconds_frames(box, proxy, 'wot_prefab_track_start', 'wot_prefab_track_start_frames', 'Start')
    draw_seconds_frames(box, proxy, 'wot_prefab_track_end', 'wot_prefab_track_end_frames', 'End')

    if item['category'] == 'SOUND':
        box.prop(proxy, 'wot_prefab_sound_object_name', text='Sound Object Name')
        row = box.row(align=True)
        row.prop(proxy, 'wot_prefab_sound_auto_start', text='Auto Start')
        row.prop(proxy, 'wot_prefab_sound_volume', text='Volume')
        draw_seconds_frames(box, proxy, 'wot_prefab_sound_fade_time', 'wot_prefab_sound_fade_time_frames', 'Fade Time')
        box.prop(proxy, 'wot_prefab_sound_fade_type', text='Fade Type')
        try:
            from ..sound_io.ui_helpers import draw_sound_controls
            resource_collection = resource_from_object(root)
            draw_sound_controls(box, resource_collection, proxy.wot_prefab_resource, proxy.get('wot_prefab_proxy_object_uuid',''))
        except Exception as exc:
            box.label(text='Sound IO unavailable: %s' % exc, icon='ERROR')
    else:
        box.prop(proxy, 'wot_prefab_vfx_auto_start', text='Auto Start')
        box.label(text='Prefab VFX is loaded in passive edit mode: parameters are available, particle simulation is disabled.', icon='PAUSE')

    _draw_parameter_keys(box, root, active_seq, active_layer, item, data)
    box.label(text='Fields edit the working prefab immediately.', icon='LINKED')


def _draw_content_detail(layout, root, contents, active_seq, active_layer, data, idx):
    item = _selected_item(root, contents)
    if item is None:
        return
    if item['category'] == 'ANIMATION':
        _draw_animation_editor(layout, root, active_seq, active_layer, item, data, idx)
    elif item['category'] in {'SOUND', 'VFX'}:
        _draw_sound_vfx_editor(layout, root, active_seq, active_layer, item, data)
    else:
        box = layout.box()
        head = box.row(align=True)
        head.label(text='Selected item', icon='PROPERTIES')
        op = head.operator('wot_prefab.edit_content', text='', icon=EDIT_ICON)
        op.sequence_uuid = active_seq
        op.layer_name = active_layer
        op.track_index = item['track_index']
        box.label(text='%s: %s' % (item['category'].title(), item['label']))
        if item['detail']:
            box.label(text=item['detail'])
        box.label(text='Time: %s  ->  %s' % (seconds_frames_text(item['start']), seconds_frames_text(item['end'])))
        _draw_parameter_keys(box, root, active_seq, active_layer, item, data)


def _draw_animators(layout, data, root=None):
    catalog = animator_catalog(data)
    if not catalog:
        return
    box = layout.box()
    row = box.row(align=True)
    expanded = True if root is None else ui_expanded(root, 'external_animators', False)
    if root is not None:
        tog = row.operator(
            'wot_prefab.toggle_section', text='',
            icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT', emboss=False
        )
        tog.key = 'external_animators'
    row.label(text='External .seq Animators (%d)' % len(catalog), icon='ANIM')
    if not expanded:
        return
    box.label(text='BW::Animator references external .seq resources. This is separate from the Sequence/State system below.', icon='INFO')
    last = None
    for inf in catalog:
        if inf['owner_uuid'] != last:
            row = box.row(align=True)
            row.label(text=inf['owner_name'], icon='OUTLINER_OB_EMPTY')
            add = row.operator('wot_prefab.add_animator_layer', text='Add Layer', icon='ADD')
            add.owner_uuid = inf['owner_uuid']
            last = inf['owner_uuid']
        row = box.row(align=True)
        row.label(text=inf['name'])
        row.label(text=inf['path'] or '<no .seq path>')
        op = row.operator('wot_prefab.edit_animator_layer', text='', icon=EDIT_ICON)
        op.owner_uuid = inf['owner_uuid']
        op.layer_index = inf['index']
        dele = row.operator('wot_prefab.delete_animator_layer', text='', icon='TRASH')
        dele.owner_uuid = inf['owner_uuid']
        dele.layer_index = inf['index']




# ---------------------------------------------------------------------------
# Selected GameObject boolean / flag editor
# ---------------------------------------------------------------------------

_UI_MISSING = object()


def _ui_path_tokens(path):
    tokens = []
    for token in str(path or '').split('.'):
        if token.isdigit():
            tokens.append(int(token))
        elif token:
            tokens.append(token)
    return tokens


def _ui_nested_value(container, path, default=_UI_MISSING):
    cur = container
    for token in _ui_path_tokens(path):
        if isinstance(token, int):
            if not isinstance(cur, list) or token < 0 or token >= len(cur):
                return default
            cur = cur[token]
        else:
            if not isinstance(cur, dict) or token not in cur:
                return default
            cur = cur[token]
    return cur


def _ui_bool_value(value):
    if isinstance(value, bool):
        return True, value
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return True, bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {'true', '1', 'yes', 'on'}:
            return True, True
        if low in {'false', '0', 'no', 'off', ''}:
            return True, False
    return False, False


def _runtime_bool_paths(value, prefix=''):
    """Return only direct, real Python bool leaves.

    Kept as a defensive helper for diagnostics, but the authoring panel no
    longer merges runtime guesses.  In particular, integer/string 0/1 values
    and nested Sequence key data are never inferred as flags.
    """
    out = []
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(child, bool):
                path = ('%s.%s' % (prefix, key)) if prefix else str(key)
                out.append((path, 'BOOL'))
    return out


def _selected_serialized_node(context, data, idx):
    uid = selected_game_object_uuid(context)
    node = idx.get(uid)
    if node is not None:
        return uid, node

    # Imported model Mesh/Armature children can be selected while their
    # serialized owner GameObject carries the UUID on a parent datablock.
    obj = context.active_object
    seen = set()
    while obj is not None and id(obj) not in seen:
        seen.add(id(obj))
        uid = object_uuid(obj)
        node = idx.get(uid)
        if node is not None:
            return uid, node
        obj = getattr(obj, 'parent', None)
    return '', None


def _draw_boolean_properties(layout, context, root, data, idx):
    """Draw the selected GameObject's verified flag fields.

    The panel is intentionally compact:
      * it lives at the very bottom of the prefab panel;
      * the whole section starts collapsed;
      * every component subsection starts collapsed;
      * only static survey-verified flag paths are shown;
      * arbitrary nested 0/1/string values are never inferred as flags.
    """
    node_uuid, node = _selected_serialized_node(context, data, idx)
    if not node_uuid or not isinstance(node, dict):
        return

    comps = node.get('components') or {}
    groups = []

    for component, comp_data in comps.items():
        if not isinstance(comp_data, dict):
            continue

        records = []
        for rec in boolean_entries(component):
            path = str(rec.get('path') or '')
            if not path:
                continue

            raw = _ui_nested_value(comp_data, path, _UI_MISSING)
            storage = str(rec.get('storage') or 'BOOL').upper()

            # String-backed flags are accepted only for the explicitly curated
            # visibility-controller catalog, and only when the field is already
            # serialized.  This prevents speculative fields such as
            # DynamicModel.isOverlayEnabled from appearing as '+ not serialized'.
            if storage == 'STRING' and raw is _UI_MISSING:
                continue

            # If a supposedly string-backed field contains something other than
            # an actual boolean token, do not present it as a checkbox.
            if storage == 'STRING':
                ok, _state = _ui_bool_value(raw)
                if not ok:
                    continue

            records.append({
                'path': path,
                'storage': storage,
            })

        if records:
            groups.append((component, comp_data, records))

    # GameObjects such as support_target have no verified flag-capable
    # components.  Do not waste vertical space with an empty panel.
    if not groups:
        return

    outer = layout.box()
    panel_key = ('bool_panel_v129_%s' % node_uuid).lower()
    expanded = ui_expanded(root, panel_key, False)

    head = outer.row(align=True)
    tog = head.operator(
        'wot_prefab.toggle_section', text='',
        icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT', emboss=False
    )
    tog.key = panel_key
    total = sum(len(records) for _component, _comp_data, records in groups)
    head.label(
        text='GameObject Boolean / Flag Properties — %s (%d)' % (
            node.get('name') or node_uuid, total
        ),
        icon='CHECKBOX_HLT'
    )

    if not expanded:
        return

    outer.label(
        text='Verified flag fields for this selected GameObject.',
        icon='INFO'
    )

    for component, comp_data, records in groups:
        # toggle_section lower-cases its key before storing it, so the query key
        # must be lower-case too.  v1.28 used mixed case here, which made the
        # triangle appear clickable without actually changing the section.
        key = ('bool_v129_%s_%s' % (node_uuid, component)).lower()
        row = outer.row(align=True)
        component_expanded = ui_expanded(root, key, False)
        tog = row.operator(
            'wot_prefab.toggle_section', text='',
            icon='TRIA_DOWN' if component_expanded else 'TRIA_RIGHT',
            emboss=False
        )
        tog.key = key
        row.label(text='%s (%d)' % (component, len(records)), icon='PROPERTIES')

        if not component_expanded:
            continue

        for rec in sorted(records, key=lambda x: x['path'].lower()):
            path = rec['path']
            raw = _ui_nested_value(comp_data, path, _UI_MISSING)
            defined = raw is not _UI_MISSING
            storage = rec.get('storage', 'BOOL')

            if defined:
                ok, state = _ui_bool_value(raw)
                if not ok:
                    # The catalog says flag, but this particular prefab stores
                    # an incompatible value.  Do not coerce it silently.
                    continue
            else:
                state = False

            sub = outer.row(align=True)
            sub.separator(factor=1.2)
            label = path if defined else ('%s  [not serialized]' % path)
            op = sub.operator(
                'wot_prefab.toggle_component_boolean',
                text=label,
                icon='CHECKBOX_HLT' if state else ('CHECKBOX_DEHLT' if defined else 'ADD'),
                depress=bool(state),
            )
            op.node_uuid = node_uuid
            op.component = component
            op.property_path = path
            op.storage_hint = storage

            if defined:
                rm = sub.operator(
                    'wot_prefab.remove_component_boolean',
                    text='', icon='X'
                )
                rm.node_uuid = node_uuid
                rm.component = component
                rm.property_path = path
            else:
                sub.label(text='bool')



class VIEW3D_PT_wot_prefab(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'WoT Prefab'
    bl_label = 'WoT Prefab'

    @classmethod
    def poll(cls, context):
        # Show this panel for any Blender Object inside exactly one WoT prefab
        # resource Collection. Selecting unrelated scene objects hides it.
        return resource_from_object(context.active_object) is not None

    def draw(self, context):
        layout = self.layout
        root = root_from_object(context.active_object)
        if root is None:
            layout.label(text='Prefab root is missing', icon='ERROR')
            return
        # Scene is authoritative. Reconcile explicit Blender deletions outside
        # the draw call via a deferred timer, then redraw from the updated data.
        schedule_sync()

        box = layout.box()
        row = box.row(align=True)
        resource = resource_from_object(root)
        row.label(text=(resource.name if resource else 'Prefab Resource'), icon='OUTLINER_COLLECTION')
        row.operator('wot_prefab.edit_root', text='', icon=EDIT_ICON)
        box.label(text='objects root: %s' % root.name, icon='OUTLINER_OB_EMPTY')
        box.label(text='Prefab schema: %s' % (resource.get('version', '?') if resource else '?'))


        # Prefab file export lives in File > Export.  The menu entry is always
        # visible and PREFAB_OT_export_resource.poll() controls whether it is
        # enabled for the current active prefab resource Collection.

        # The complete bank hierarchy is a Pro workflow, but it still belongs to
        # this existing Prefab panel rather than another N-panel. Normal Sound
        # rows keep opening their single-Event editor.
        if resource is not None:
            try:
                from ..sound_io.ui_helpers import draw_export_controls
                draw_export_controls(layout, resource)
            except Exception as exc:
                layout.label(text='Wwise Bank UI unavailable: %s' % exc, icon='ERROR')

        try:
            data = load_raw_prefab(root)
            layers = layer_catalog(data)
            sequences = sequence_catalog(data)
            idx = index_game_objects(data['objects'])
        except Exception as exc:
            layout.label(text='Raw prefab unavailable: %s' % exc, icon='ERROR')
            return

        active_seq, active_layer = active_state(root)

        title = layout.row(align=True)
        title.label(text='Sequences', icon='NLA')
        title.label(text='%d component%s' % (len(sequences), '' if len(sequences) == 1 else 's'))
        add_seq = title.operator('wot_prefab.add_sequence', text='Sequence', icon='ADD')
        add_seq.owner_uuid = selected_game_object_uuid(context) or object_uuid(root)

        if sequences:
            for seq_inf in sequences:
                seq_box = layout.box()
                head = seq_box.row(align=True)
                head.label(text=seq_inf['sequence_name'], icon='SEQ_STRIP_DUPLICATE')
                if seq_inf['auto_start']:
                    head.label(text='Auto', icon='PLAY')
                if str(seq_inf['speed']) not in {'', '1', '1.0'}:
                    head.label(text='x%s' % seq_inf['speed'])
                edit = head.operator('wot_prefab.edit_sequence', text='', icon=EDIT_ICON)
                edit.sequence_uuid = seq_inf['sequence_uuid']
                dele_seq = head.operator('wot_prefab.delete_sequence', text='', icon='TRASH')
                dele_seq.sequence_uuid = seq_inf['sequence_uuid']
                add = head.operator('wot_prefab.add_state', text='State', icon='ADD')
                add.sequence_uuid = seq_inf['sequence_uuid']

                domains = set(seq_inf.get('disabled_domains') or ())
                if domains:
                    sub = seq_box.row(align=True)
                    sub.label(text='Disabled: %s' % ', '.join(sorted(domains)), icon='INFO')

                named_seen = False
                for layer_inf in seq_inf['layers']:
                    if not layer_inf['is_base'] and not named_seen:
                        named_seen = True
                        sep = seq_box.row(align=True)
                        sep.label(text='States', icon='BOOKMARKS')

                    row = seq_box.row(align=True)
                    is_preview = (active_seq == seq_inf['sequence_uuid'] and active_layer == layer_inf['name'])
                    label = layer_inf['display_name']
                    if layer_inf['is_serialized_active']:
                        label += '  [Game Default]'
                    op = row.operator(
                        'wot_prefab.activate_layer', text=label, depress=is_preview,
                        icon='NLA' if layer_inf['is_base'] else 'DOT'
                    )
                    op.sequence_uuid = seq_inf['sequence_uuid']
                    op.layer_name = layer_inf['name']
                    default_op = row.operator(
                        'wot_prefab.set_sequence_default_layer', text='',
                        icon='RADIOBUT_ON' if layer_inf['is_serialized_active'] else 'RADIOBUT_OFF',
                        depress=layer_inf['is_serialized_active']
                    )
                    default_op.sequence_uuid = seq_inf['sequence_uuid']
                    default_op.layer_name = layer_inf['name']
                    row.label(text=seconds_frames_text(layer_inf['duration']))
                    row.label(text='%d track%s' % (layer_inf['track_count'], '' if layer_inf['track_count'] == 1 else 's'))
                    if not layer_inf['is_base']:
                        refs = named_state_references(data, layer_inf['name'])
                        if refs:
                            row.label(text='%d ref' % len(refs), icon='LINKED')
                    edit = row.operator('wot_prefab.edit_state', text='', icon=EDIT_ICON)
                    edit.sequence_uuid = seq_inf['sequence_uuid']
                    edit.layer_name = layer_inf['name']
                    if not layer_inf['is_base']:
                        dele = row.operator('wot_prefab.delete_state', text='', icon='TRASH')
                        dele.sequence_uuid = seq_inf['sequence_uuid']
                        dele.layer_name = layer_inf['name']

        # Keep external .seq animators visually separate from SequenceComponent
        # states so the two different animation systems cannot be confused.
        _draw_animators(layout, data, root)

        if active_seq and active_layer:
            contents = live_layer_contents(root, data, active_seq, active_layer)

            layout.separator()
            state_box = layout.box()
            raw_active = find_layer(data, active_seq, active_layer)
            active_label = active_layer
            if raw_active is not None:
                # Internal key 'default' represents the unnamed base layer.
                active_label = 'Base Sequence' if active_layer == 'default' and not str(raw_active.get('name') or '').strip() else ('State: %s' % active_layer)
            state_box.label(text='Contents / %s' % active_label, icon='SEQ_STRIP_DUPLICATE')

            categories = (
                ('ANIMATION', 'Transform', 'ACTION'),
                ('SEQUENCE', 'Sequence / Animator Control', 'NLA'),
                ('MATERIAL', 'Material', 'MATERIAL'),
                ('LIGHT', 'Light', 'LIGHT'),
                ('SOUND', 'Sound', 'SPEAKER'),
                ('VFX', 'VFX / Particle', 'PARTICLES'),
                ('MODEL', 'Model / Visibility', 'OUTLINER_OB_MESH'),
                ('PROPERTY', 'Other Animated Properties', 'PROPERTIES'),
                ('OTHER', 'Activation / Other', 'DOT'),
            )
            selected = _selected_key(root)
            for key, title, icon in categories:
                items = [x for x in contents if x['category'] == key]
                row = state_box.row(align=True)
                expanded = ui_expanded(root, key.lower(), True)
                tog = row.operator(
                    'wot_prefab.toggle_section', text='',
                    icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT', emboss=False
                )
                tog.key = key
                row.label(text='%s (%d)' % (title, len(items)), icon=icon)
                if key in {'ANIMATION', 'SOUND', 'VFX'}:
                    add = row.operator('wot_prefab.add_content', text='', icon='ADD')
                    add.kind = key
                    add.sequence_uuid = active_seq
                    add.layer_name = active_layer

                if expanded:
                    for item in items:
                        item_key = '%s|%s|%d' % (active_seq, active_layer, item['track_index'])
                        r = state_box.row(align=True)
                        row_icon = 'ERROR' if not item.get('live', True) else ('BONE_DATA' if item['is_bone'] else icon)
                        row_text = item['label'] if item.get('live', True) else ('%s  [MISSING]' % item['label'])
                        op = r.operator(
                            'wot_prefab.select_content',
                            text=row_text,
                            depress=(selected == item_key),
                            icon=row_icon
                        )
                        op.sequence_uuid = active_seq
                        op.layer_name = active_layer
                        op.track_index = item['track_index']
                        if item['detail']:
                            r.label(text=item['detail'])
                        if item.get('track_kind') == 'activation_interval':
                            r.label(text='Active interval')
                        r.label(text='%s -> %s' % (seconds_frames_text(item['start'], precision=2), seconds_frames_text(item['end'], precision=2)))
                        edit = r.operator('wot_prefab.edit_content', text='', icon=EDIT_ICON)
                        edit.sequence_uuid = active_seq
                        edit.layer_name = active_layer
                        edit.track_index = item['track_index']
                        dele = r.operator('wot_prefab.delete_content', text='', icon='TRASH')
                        dele.sequence_uuid = active_seq
                        dele.layer_name = active_layer
                        dele.track_index = item['track_index']
                        if not item.get('live', True):
                            miss = state_box.row(align=True)
                            miss.separator(factor=1.5)
                            miss.label(text=item.get('live_reason') or 'Missing Blender scene data', icon='ERROR')

                        if key == 'ANIMATION':
                            node = idx.get(item['object_uuid']) or {}
                            c = (node.get('components') or {}).get('BW::LookAtConstraintComponent')
                            if isinstance(c, dict):
                                target = idx.get(c.get('target')) or {}
                                sub = state_box.row(align=True)
                                sub.separator(factor=1.5)
                                live_bind = item.get('live_binding') or {}
                                con_live = live_bind.get('constraint')
                                suffix = '' if (con_live is not None and getattr(con_live, 'target', None) is not None) else '  [MISSING LIVE]'
                                sub.label(
                                    text='Global Look At  |  owner: %s  ->  target: %s%s' % (
                                        node.get('name') or item['label'],
                                        target.get('name') or c.get('target') or '?', suffix
                                    ),
                                    icon='CONSTRAINT_BONE' if not suffix else 'ERROR'
                                )

            _draw_content_detail(layout, root, contents, active_seq, active_layer, data, idx)

        # Pro/Bank Graph Events which are not assigned to any Sequence are still
        # real serialized BW::Sound3DComponent GameObjects. Keep them visible in
        # one concise N-panel section so users can open or delete them without
        # exposing the complete HIRC hierarchy here.
        try:
            from ..sound_io.prefab_bridge import stateless_sound_emitters
            unassigned = stateless_sound_emitters(root)
        except Exception:
            unassigned = []
        if unassigned:
            layout.separator()
            ubox = layout.box()
            ubox.label(text='Wwise Events not assigned to a Sequence (%d)' % len(unassigned), icon='SPEAKER')
            ubox.label(text='Created/imported Events stay here until a Sequence Sound row references them.', icon='INFO')
            for node, comp in unassigned:
                event_name = str(comp.get('Event name') or '')
                row = ubox.row(align=True)
                row.label(text=event_name or '<empty Event>', icon='SOUND')
                if event_name and resource is not None:
                    edit = row.operator('wot_sound.edit_audio', text='', icon=EDIT_ICON)
                    edit.event_name = event_name
                    edit.collection_name = resource.name
                    edit.editor_scope = 'EVENT'
                dele = row.operator('wot_prefab.delete_stateless_sound', text='', icon='TRASH')
                dele.node_uuid = str(node.get('uuid') or '')

        # Live scene integrity. This is recomputed on every panel draw, not cached
        # from the imported prefab JSON. Deleting an imported model/armature therefore
        # changes the panel immediately.
        status = model_scene_status(root, data)
        if status:
            layout.separator()
            sbox = layout.box()
            live_count = sum(1 for x in status if x['live'])
            sbox.label(text='Scene data: %d/%d DynamicModel(s) live' % (live_count, len(status)), icon='SCENE_DATA')
            for st in status:
                row = sbox.row(align=True)
                row.label(text=st['name'], icon='CHECKMARK' if st['live'] else 'ERROR')
                if st['armature'] is not None:
                    row.prop(st['armature'], 'name', text='')
                elif not st['live']:
                    row.label(text=st['reason'])
            if live_count != len(status):
                sbox.label(text='Missing scene resources are not valid export data.', icon='ERROR')

        layout.separator()
        help_box = layout.box()
        help_box.label(text='Blender-native editing', icon='LINKED')
        help_box.label(text='Transform keys: Action Editor / Graph Editor')
        help_box.label(text='N-panel Blender fields are the same live datablocks used by the scene')
        help_box.label(text='Raw prefab is metadata/schema; scene datablocks are editor truth')

        # Keep the large flag editor out of the normal workflow.  It is the
        # final section and starts collapsed; users open it only when they need
        # to author component flags.
        layout.separator()
        _draw_boolean_properties(layout, context, root, data, idx)



CLASSES = (VIEW3D_MT_wot_prefab_add, VIEW3D_PT_wot_prefab,)
