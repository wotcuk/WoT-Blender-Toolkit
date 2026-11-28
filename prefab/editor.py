# -*- coding: utf-8 -*-
"""Small import-side prefab editor helpers. Export is still intentionally out of scope."""
import copy
import bpy

from .raw_storage import load_raw_prefab, update_raw_prefab
from .resource import (
    instance_id, resource_from_object, resource_objects, object_uuid,
    set_selected_content, active_state, set_active_state,
)
from .schema import find_sequence, find_layer, walk_game_objects, index_game_objects, sequence_owners, named_state_references
from .uuid_utils import new_uuid
from .constants import (
    PROP_SERIALIZED_UUID, PROP_PROXY, ACTION_MARKER, ACTION_INSTANCE_ID,
    ACTION_SEQUENCE_UUID, ACTION_LAYER, ACTION_TARGET_UUID,
)


def _used_uuids(data):
    return set(n.get('uuid') for n in walk_game_objects(data['objects']))


def _fresh_uuid(data):
    used = _used_uuids(data)
    while True:
        u = new_uuid()
        if u not in used:
            return u


def _unique_layer_name(seq, base='state'):
    names = set((x.get('name') or 'default') for x in (seq.get('layers') or []))
    i = 1
    while True:
        n = '%s_%d' % (base, i)
        if n not in names:
            return n
        i += 1



def add_sequence(root_obj, owner_uuid, duration=1.0, auto_start=False, speed='1',
                 loop=False, pause_on_end=True, always_enabled=False):
    """Add one BW::SequenceComponent to an existing serialized GameObject."""
    data = load_raw_prefab(root_obj)
    idx = index_game_objects(data['objects'])
    owner = idx.get(owner_uuid)
    if owner is None:
        raise RuntimeError('Sequence owner GameObject not found')

    components = owner.setdefault('components', {})
    if isinstance(components.get('BW::SequenceComponent'), dict):
        raise RuntimeError('Selected GameObject already has a BW::SequenceComponent')

    components['BW::SequenceComponent'] = {
        'activeLayer': 1,
        'autoStart': bool(auto_start),
        'layers': [{
            'alwaysEnabled': bool(always_enabled),
            'duration': max(0.001, float(duration)),
            'loop': bool(loop),
            'pauseOnEnd': bool(pause_on_end),
            'tracks': [],
        }],
        'speed': str(speed or '1'),
    }

    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)
    try:
        from .proxies import build_proxies
        build_proxies(root_obj, data)
    except Exception:
        pass
    set_active_state(root_obj, owner_uuid, 'default')
    set_selected_content(root_obj, '')
    return owner_uuid


def delete_sequence(root_obj, sequence_uuid):
    """Remove BW::SequenceComponent but keep its owner GameObject."""
    data = load_raw_prefab(root_obj)
    owner, seq = find_sequence(data, sequence_uuid)
    if owner is None or seq is None:
        raise RuntimeError('Sequence not found')

    # Protect verified script fields that refer to named Sequence states.
    for layer in seq.get('layers', []) or []:
        name = str(layer.get('name') or '').strip()
        if not name:
            continue
        refs = named_state_references(data, name)
        if refs:
            preview = ', '.join('%s.%s' % (r['component'], r['field']) for r in refs[:3])
            more = '' if len(refs) <= 3 else ' (+%d more)' % (len(refs) - 3)
            raise RuntimeError(
                'Sequence state "%s" is referenced by prefab script fields: %s%s. '
                'Update/delete those references first.' % (name, preview, more)
            )

    iid = instance_id(root_obj)
    for action in list(bpy.data.actions):
        try:
            if (action.get(ACTION_MARKER) and
                    action.get(ACTION_INSTANCE_ID) == iid and
                    action.get(ACTION_SEQUENCE_UUID) == sequence_uuid):
                bpy.data.actions.remove(action)
        except Exception:
            pass

    components = owner.get('components') or {}
    components.pop('BW::SequenceComponent', None)
    owner['components'] = components

    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)

    active_seq, _active_layer = active_state(root_obj)
    if active_seq == sequence_uuid:
        set_active_state(root_obj, '', '')
    set_selected_content(root_obj, '')

    try:
        from .proxies import build_proxies
        build_proxies(root_obj, data)
    except Exception:
        pass
    return True


def add_state(root_obj, sequence_uuid, name=None, duration=1.0):
    data = load_raw_prefab(root_obj)
    owner, seq = find_sequence(data, sequence_uuid)
    if seq is None:
        raise RuntimeError('Sequence not found: %s' % sequence_uuid)
    lname = (name or '').strip() or _unique_layer_name(seq)
    if any((l.get('name') or 'default') == lname for l in (seq.get('layers') or [])):
        raise RuntimeError('State already exists: %s' % lname)
    seq.setdefault('layers', []).append({
        'alwaysEnabled': False,
        'duration': max(0.001, float(duration)),
        'loop': False,
        'name': lname,
        'pauseOnEnd': True,
        'tracks': [],
    })
    update_raw_prefab(root_obj, data)
    return lname


def _nearest_dynamic_ancestor(node, parent_map, dynamic_ids):
    p = parent_map.get(node.get('uuid'))
    while p is not None:
        if p.get('uuid') in dynamic_ids:
            return p
        p = parent_map.get(p.get('uuid'))
    return None


def _parent_map(root):
    result = {}
    def rec(n, p=None):
        result[n.get('uuid')] = p
        for c in n.get('children', []) or []:
            rec(c, n)
    rec(root)
    return result


def animation_targets(root_obj, model_owner_uuid=None):
    """Return every serialized GameObject as a legal Sequence track target."""
    data = load_raw_prefab(root_obj)
    root = data['objects']
    parents = _parent_map(root)
    dynamic_ids = set(
        n.get('uuid') for n in walk_game_objects(root)
        if isinstance((n.get('components') or {}).get('BW::DynamicModel'), dict)
    )

    def path_of(node):
        parts = [node.get('name') or '<unnamed>']
        parent = parents.get(node.get('uuid'))
        while parent is not None:
            parts.append(parent.get('name') or '<unnamed>')
            parent = parents.get(parent.get('uuid'))
        return '/'.join(reversed(parts))

    result = []
    for n in walk_game_objects(root):
        uid = n.get('uuid') or ''
        if not uid:
            continue
        comps = n.get('components') or {}
        nl = comps.get('BW::NodeLeaderComponent')
        dyn = _nearest_dynamic_ancestor(n, parents, dynamic_ids)
        if model_owner_uuid and (dyn is None or dyn.get('uuid') != model_owner_uuid):
            continue
        if isinstance(nl, dict):
            model_name = dyn.get('name') if dyn else '<model>'
            bone = nl.get('nodeName') or n.get('name') or '<node>'
            label = 'Bone: %s / %s' % (model_name, bone)
        else:
            label = 'GO: %s' % path_of(n)
        desc = ', '.join(sorted(comps.keys())) or 'GameObject'
        result.append((uid, label, desc))
    return result


def _append_child(owner, child):
    owner.setdefault('children', []).append(child)


def _sound_template(data):
    for n in walk_game_objects(data['objects']):
        c = (n.get('components') or {}).get('BW::Sound3DComponent')
        if isinstance(c, dict):
            return copy.deepcopy(c)
    return {
        'AutoStart': True,
        'Event name': '',
        'Fade time': 0.0,
        'Fade type': 4,
        'Object name': '',
        'Volume': 1.0,
        'disabledDomains': ['Server'],
    }


def _particle_template(data):
    for n in walk_game_objects(data['objects']):
        c = (n.get('components') or {}).get('BW::Particle')
        if isinstance(c, dict):
            return copy.deepcopy(c)
    return {'autoStart': True, 'disabledDomains': ['Server'], 'effect': ''}


def add_content(root_obj, sequence_uuid, layer_name, kind, target_uuid='', name='', resource='', start_time=0.0, end_time=None):
    data = load_raw_prefab(root_obj)
    owner, seq = find_sequence(data, sequence_uuid)
    layer = find_layer(data, sequence_uuid, layer_name)
    if owner is None or seq is None or layer is None:
        raise RuntimeError('Sequence/state not found')
    duration = float(layer.get('duration', 1.0) or 1.0)
    start = max(0.0, float(start_time or 0.0))
    end = duration if end_time is None else max(start, float(end_time))
    kind = str(kind).upper()

    if kind == 'ANIMATION':
        if not target_uuid:
            raise RuntimeError('Select a Sequence target GameObject')
        # Tracks are independent time windows. The same target UUID may appear
        # multiple times in one state (for example 1-4 s and again 6-7 s).
        layer.setdefault('tracks', []).append({
            'endTime': end,
            'object': target_uuid,
            'parameters': [],
            'startTime': start,
        })
        update_raw_prefab(root_obj, data)
        return target_uuid

    # If this Event already exists as a Sequence-less Sound3D GameObject (for
    # example created from Bank Graph / Pro Mode), assigning it to a state should
    # reuse that exact serialized emitter rather than creating a duplicate.
    if kind == 'SOUND' and str(resource or '').strip():
        for existing in index_game_objects(data['objects']).values():
            comp = ((existing.get('components') or {}).get('BW::Sound3DComponent'))
            euid = str(existing.get('uuid') or '')
            if (isinstance(comp, dict) and euid and
                    str(comp.get('Event name') or '') == str(resource) and
                    not _all_track_refs(data, euid)):
                if (name or '').strip(): existing['name'] = str(name).strip()
                # Move the previously stateless GO under this Sequence owner so
                # authored hierarchy matches normal Sound-track creation while
                # keeping the same UUID/Blender object identity.
                moved = _remove_node_by_uuid(data['objects'], euid)
                if moved is not None and moved is not owner:
                    _append_child(owner, moved)
                layer.setdefault('tracks', []).append({
                    'endTime': end, 'object': euid, 'parameters': [], 'startTime': start,
                })
                update_raw_prefab(root_obj, data)
                return euid

    uid = _fresh_uuid(data)
    go_name = (name or '').strip() or ('sound' if kind == 'SOUND' else 'vfx')
    comps = {'cgf::TransformComponent': {}}
    if kind == 'SOUND':
        comp = _sound_template(data)
        comp['Event name'] = resource or ''
        comp['Object name'] = resource or go_name
        comps['BW::Sound3DComponent'] = comp
    elif kind == 'VFX':
        comp = _particle_template(data)
        comp['effect'] = resource or ''
        comps['BW::Particle'] = comp
    else:
        raise RuntimeError('Unsupported content kind: %s' % kind)

    child = {'children': [], 'components': comps, 'name': go_name, 'uuid': uid}
    _append_child(owner, child)
    layer.setdefault('tracks', []).append({
        'endTime': end,
        'object': uid,
        'parameters': [],
        'startTime': start,
    })
    update_raw_prefab(root_obj, data)
    return uid



def _sequence_property_name(parameter):
    value = (parameter or {}).get('property')
    if isinstance(value, str):
        return value
    parts = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get('__cvalue__') or ''))
            elif item is not None:
                parts.append(str(item))
    elif isinstance(value, dict):
        parts.append(str(value.get('__cvalue__') or ''))
    return '.'.join(x for x in parts if x)


def ensure_sound_track_lifecycle(node, track, update_existing=True):
    """Normalize one Blender-authored custom BW::Sound3D Sequence track.

    This is deliberately conservative: stock/imported tracks are filtered by
    the exporter before this function is called.  The authored emitter becomes
    Sequence-controlled (SelfInactive + AutoStart), and a positive Fade time
    gets one Step ``Fade Activated`` key near the track end.  Existing authored
    keys are preserved except for that exact lifecycle key when
    ``update_existing`` is requested.
    """
    if not isinstance(node, dict) or not isinstance(track, dict):
        return 0
    comp = (node.get('components') or {}).get('BW::Sound3DComponent')
    if not isinstance(comp, dict):
        return 0
    changed = 0
    flags = list(node.get('flags') or [])
    if 'SelfInactive' not in flags:
        flags.append('SelfInactive')
        node['flags'] = flags
        changed += 1
    if comp.get('AutoStart') is not True:
        comp['AutoStart'] = True
        changed += 1

    try:
        fade = max(0.0, float(comp.get('Fade time', 0.0) or 0.0))
        start = max(0.0, float(track.get('startTime', 0.0) or 0.0))
        end = max(start, float(track.get('endTime', start) or start))
    except Exception:
        fade = 0.0; start = 0.0; end = 0.0
    if fade <= 0.0:
        return changed

    parameters = track.setdefault('parameters', [])
    par = next((x for x in parameters
                if str(x.get('component') or '') == 'BW::Sound3DComponent' and
                _sequence_property_name(x).lower() == 'fade activated'), None)
    if par is None:
        par = {
            'component': 'BW::Sound3DComponent',
            'property': _property_entries('Fade Activated'),
            'keys': [],
        }
        parameters.append(par)
        changed += 1
    elif not update_existing:
        return changed

    # Sequence parameter key times are layer/state times (not track-relative).
    fade_time = max(start, end - fade)
    desired = {
        'tangents': _default_tangents('Step'),
        'time': float(fade_time),
        'type': 'Step',
        'value': {'__ctype__': 'bool', '__cvalue__': True},
    }
    keys = list(par.get('keys') or [])
    if len(keys) != 1 or keys[0] != desired:
        par['keys'] = [desired]
        changed += 1
    return changed

def rename_prefab_root(root_obj, new_name):
    data = load_raw_prefab(root_obj)
    new_name = (new_name or '').strip()
    if not new_name:
        raise RuntimeError('Root name cannot be empty')
    data['objects']['name'] = new_name
    update_raw_prefab(root_obj, data)
    root_obj.name = new_name
    return new_name



def set_sequence_active_layer(root_obj, sequence_uuid, layer_name):
    """Set BW::SequenceComponent.activeLayer using the verified 1-based format."""
    data = load_raw_prefab(root_obj)
    owner, seq = find_sequence(data, sequence_uuid)
    if owner is None or seq is None:
        raise RuntimeError('Sequence not found')
    layers = seq.get('layers', []) or []
    for i, layer in enumerate(layers):
        if (layer.get('name') or 'default') == layer_name:
            seq['activeLayer'] = int(i) + 1
            update_raw_prefab(root_obj, data)
            return True
    raise RuntimeError('Sequence layer not found: %s' % layer_name)

def update_sequence_settings(root_obj, sequence_uuid, owner_name=None, auto_start=None, speed=None, disabled_domains=None):
    data = load_raw_prefab(root_obj)
    owner, seq = find_sequence(data, sequence_uuid)
    if owner is None or seq is None:
        raise RuntimeError('Sequence not found')
    if owner_name is not None:
        owner['name'] = str(owner_name)
    if auto_start is not None:
        seq['autoStart'] = bool(auto_start)
    if speed is not None:
        # Existing CGF data serializes Sequence.speed as a string in the verified samples.
        seq['speed'] = str(speed)
    if disabled_domains is not None:
        domains = []
        for value in disabled_domains:
            value = str(value or '').strip()
            if value and value not in domains:
                domains.append(value)
        if domains:
            seq['disabledDomains'] = domains
        else:
            seq.pop('disabledDomains', None)
    update_raw_prefab(root_obj, data)
    return True


def update_animator_layer(root_obj, owner_uuid, layer_index, values):
    from .schema import find_animator
    data = load_raw_prefab(root_obj)
    owner, animator = find_animator(data, owner_uuid)
    if owner is None or animator is None:
        raise RuntimeError('BW::Animator not found')
    layers = animator.get('layers', []) or []
    if layer_index < 0 or layer_index >= len(layers):
        raise RuntimeError('Animator layer index out of range')
    layer = layers[layer_index]
    for key in ('layerName', 'path', 'clip', 'graphicsPreset'):
        if key in values:
            layer[key] = str(values[key])
    for key in ('autoStart',):
        if key in values:
            layer[key] = bool(values[key])
    for key in ('lodScale', 'weight'):
        if key in values:
            layer[key] = float(values[key])
    props = layer.setdefault('properties', {})
    for key in ('delay', 'loop', 'loopCount', 'speed'):
        if key in values:
            props[key] = str(values[key])
    update_raw_prefab(root_obj, data)
    return True


def add_animator_layer(root_obj, owner_uuid, name='layer', path=''):
    from .schema import find_animator
    data = load_raw_prefab(root_obj)
    owner, animator = find_animator(data, owner_uuid)
    if owner is None or animator is None:
        raise RuntimeError('BW::Animator not found')
    existing = set((x.get('layerName') or '') for x in animator.get('layers', []) or [])
    base = (name or 'layer').strip() or 'layer'
    final = base
    i = 1
    while final in existing:
        final = '%s_%d' % (base, i)
        i += 1
    animator.setdefault('layers', []).append({
        'autoStart': False,
        'clip': '<Default Clip>',
        'graphicsPreset': 'TYPE_NULL_SHADING',
        'layerName': final,
        'lodScale': 1.0,
        'path': path or '',
        'properties': {'delay': '0', 'loop': '0', 'loopCount': '-1', 'speed': '1'},
        'weight': 1.0,
    })
    update_raw_prefab(root_obj, data)
    return final


def update_track_range(root_obj, sequence_uuid, layer_name, track_index, start, end):
    data = load_raw_prefab(root_obj)
    layer = find_layer(data, sequence_uuid, layer_name)
    if layer is None:
        raise RuntimeError('State not found')
    tracks = layer.get('tracks', []) or []
    if track_index < 0 or track_index >= len(tracks):
        raise RuntimeError('Track index out of range')
    tracks[track_index]['startTime'] = max(0.0, float(start))
    tracks[track_index]['endTime'] = max(float(start), float(end))
    update_raw_prefab(root_obj, data)
    return True


def _property_entries(path):
    text = str(path or '').strip()
    if not text:
        raise RuntimeError('Property path cannot be empty')
    # CGF Transform uses e.g. position.y while other components can use a
    # single property containing spaces such as "Fade Activated".
    parts = text.split('.') if '.' in text else [text]
    return [
        {'__ctype__': 'std::string', '__cvalue__': p.strip()}
        for p in parts if p.strip()
    ]


def _default_tangents(key_type):
    if str(key_type) == 'Step':
        v = 1.5707999467849731
        return {
            'left': {'x': v, 'y': v, 'z': v},
            'right': {'x': v, 'y': v, 'z': v},
        }
    return {
        'left': {'x': 0.0, 'y': 0.0, 'z': 0.0},
        'right': {'x': 0.0, 'y': 0.0, 'z': 0.0},
    }


def _make_value(value_kind, value_float=0.0, value_bool=False, value_vec=None,
                value_vec2=None, value_vec4=None, value_int=0):
    """Build one typed Sequence key value.

    The completed prefab survey shows exactly these authored value families:
    float, bool, BW::Vector2, BW::Vector3, BW::Vector4 and
    BW::Moo::PackedColour.  Keep the older ``value_vec`` argument as the
    Vector3 path so existing callers remain source-compatible.
    """
    kind = str(value_kind or 'FLOAT').upper()
    if kind == 'BOOL':
        return {'__ctype__': 'bool', '__cvalue__': bool(value_bool)}
    if kind == 'VECTOR2':
        vals = list(value_vec2 or (0.0, 0.0))
        while len(vals) < 2:
            vals.append(0.0)
        return {
            '__ctype__': 'BW::Vector2',
            '__cvalue__': {'x': float(vals[0]), 'y': float(vals[1])},
        }
    if kind == 'VECTOR3':
        vals = list(value_vec or (0.0, 0.0, 0.0))
        while len(vals) < 3:
            vals.append(0.0)
        return {
            '__ctype__': 'BW::Vector3',
            '__cvalue__': {
                'x': float(vals[0]), 'y': float(vals[1]), 'z': float(vals[2])
            },
        }
    if kind == 'VECTOR4':
        vals = list(value_vec4 or (0.0, 0.0, 0.0, 0.0))
        while len(vals) < 4:
            vals.append(0.0)
        return {
            '__ctype__': 'BW::Vector4',
            '__cvalue__': {
                'x': float(vals[0]), 'y': float(vals[1]),
                'z': float(vals[2]), 'w': float(vals[3]),
            },
        }
    if kind == 'PACKED_COLOR':
        return {
            '__ctype__': 'BW::Moo::PackedColour',
            '__cvalue__': int(value_int),
        }
    return {'__ctype__': 'float', '__cvalue__': float(value_float)}


def add_parameter(root_obj, sequence_uuid, layer_name, track_index, component,
                  property_path, value_kind='FLOAT', key_time=0.0,
                  key_type='Linear', value_float=0.0, value_bool=False,
                  value_vec=None, value_vec2=None, value_vec4=None,
                  value_int=0):
    data = load_raw_prefab(root_obj)
    layer = find_layer(data, sequence_uuid, layer_name)
    if layer is None:
        raise RuntimeError('State not found')
    tracks = layer.get('tracks', []) or []
    if track_index < 0 or track_index >= len(tracks):
        raise RuntimeError('Track index out of range')
    tr = tracks[track_index]
    component = str(component or '').strip()
    if not component:
        raise RuntimeError('Component cannot be empty')
    prop = _property_entries(property_path)
    par = {
        'component': component,
        'keys': [{
            'tangents': _default_tangents(key_type),
            'time': max(0.0, float(key_time)),
            'type': str(key_type or 'Linear'),
            'value': _make_value(value_kind, value_float, value_bool, value_vec,
                                 value_vec2, value_vec4, value_int),
        }],
        'property': prop,
    }
    tr.setdefault('parameters', []).append(par)
    update_raw_prefab(root_obj, data)
    return len(tr['parameters']) - 1


def add_parameter_key(root_obj, sequence_uuid, layer_name, track_index,
                      parameter_index, key_time=0.0, key_type='Linear',
                      value_kind='FLOAT', value_float=0.0, value_bool=False,
                      value_vec=None, value_vec2=None, value_vec4=None,
                      value_int=0):
    data = load_raw_prefab(root_obj)
    layer = find_layer(data, sequence_uuid, layer_name)
    if layer is None:
        raise RuntimeError('State not found')
    tr = (layer.get('tracks') or [])[track_index]
    par = (tr.get('parameters') or [])[parameter_index]
    key = {
        'tangents': _default_tangents(key_type),
        'time': max(0.0, float(key_time)),
        'type': str(key_type or 'Linear'),
        'value': _make_value(value_kind, value_float, value_bool, value_vec,
                             value_vec2, value_vec4, value_int),
    }
    par.setdefault('keys', []).append(key)
    par['keys'].sort(key=lambda k: float(k.get('time', 0.0) or 0.0))
    update_raw_prefab(root_obj, data)
    return True


def update_parameter_header(root_obj, sequence_uuid, layer_name, track_index,
                            parameter_index, component, property_path):
    data = load_raw_prefab(root_obj)
    layer = find_layer(data, sequence_uuid, layer_name)
    if layer is None:
        raise RuntimeError('State not found')
    tr = (layer.get('tracks') or [])[track_index]
    par = (tr.get('parameters') or [])[parameter_index]
    component = str(component or '').strip()
    if not component:
        raise RuntimeError('Component cannot be empty')
    par['component'] = component
    par['property'] = _property_entries(property_path)
    update_raw_prefab(root_obj, data)
    return True


def add_look_at(root_obj, node_uuid, target_uuid, forward='-Y', up='Z', up_ref='Y'):
    data = load_raw_prefab(root_obj)
    idx = index_game_objects(data['objects'])
    node = idx.get(node_uuid)
    target = idx.get(target_uuid)
    if node is None:
        raise RuntimeError('Animation target node not found')
    if target is None:
        raise RuntimeError('LookAt target GameObject not found')
    if node_uuid == target_uuid:
        raise RuntimeError('LookAt owner and target cannot be the same GameObject')
    comps = node.setdefault('components', {})
    comps['BW::LookAtConstraintComponent'] = {
        'forward': str(forward),
        'target': target_uuid,
        'up': str(up),
        'upRef': str(up_ref),
        'upRefObject': target_uuid,
    }
    update_raw_prefab(root_obj, data)
    return True


def update_look_at_raw(root_obj, node_uuid, target_uuid, forward, up, up_ref,
                       up_ref_object=None):
    data = load_raw_prefab(root_obj)
    idx = index_game_objects(data['objects'])
    node = idx.get(node_uuid)
    if node is None:
        raise RuntimeError('LookAt owner not found')
    if target_uuid not in idx:
        raise RuntimeError('LookAt target not found')
    comp = (node.setdefault('components', {})).setdefault('BW::LookAtConstraintComponent', {})
    comp['forward'] = str(forward)
    comp['target'] = target_uuid
    comp['up'] = str(up)
    comp['upRef'] = str(up_ref)
    comp['upRefObject'] = up_ref_object if up_ref_object in idx else target_uuid
    update_raw_prefab(root_obj, data)
    return True


def _refresh_live_registry(root_obj, data=None):
    try:
        from .scene_sync import capture_live_registry
        capture_live_registry(root_obj, data if data is not None else load_raw_prefab(root_obj))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Destructive live-editor operations
# ---------------------------------------------------------------------------

def _remove_node_by_uuid(root_node, uid):
    """Remove one serialized child GO subtree. Root itself is never removed."""
    children = root_node.get('children', []) or []
    for i, child in enumerate(list(children)):
        if child.get('uuid') == uid:
            del children[i]
            root_node['children'] = children
            return child
        found = _remove_node_by_uuid(child, uid)
        if found is not None:
            return found
    return None


def _all_track_refs(data, uid):
    refs = []
    for owner, seq in sequence_owners(data['objects']):
        for layer in seq.get('layers', []) or []:
            for tr in layer.get('tracks', []) or []:
                if tr.get('object') == uid:
                    refs.append(tr)
    return refs


def _delete_instance_objects(root_obj, serialized_uuid):
    col = resource_from_object(root_obj)
    objs = resource_objects(col) if col is not None else list(bpy.data.objects)
    for obj in list(objs):
        try:
            if object_uuid(obj) == serialized_uuid and not obj.get(PROP_PROXY):
                bpy.data.objects.remove(obj, do_unlink=True)
        except Exception:
            pass


def _delete_track_curves(root_obj, data, sequence_uuid, layer_name, track):
    """Delete Blender F-Curves represented by one Sequence Transform track."""
    uid = track.get('object') or ''
    idx = index_game_objects(data['objects'])
    node = idx.get(uid) or {}
    comps = node.get('components') or {}
    removed_sound_event = _sound_event_for_node(node) if 'BW::Sound3DComponent' in comps else ''
    nl = comps.get('BW::NodeLeaderComponent')
    iid = instance_id(root_obj)

    target_action_uuid = uid
    prefix = ''
    if isinstance(nl, dict):
        parents = _parent_map(data['objects'])
        dyn_ids = set(
            n.get('uuid') for n in walk_game_objects(data['objects'])
            if isinstance((n.get('components') or {}).get('BW::DynamicModel'), dict)
        )
        dyn = _nearest_dynamic_ancestor(node, parents, dyn_ids)
        if dyn is not None:
            target_action_uuid = dyn.get('uuid') or uid
        bone = nl.get('nodeName') or ''
        escaped = bone.replace('\\\\', '\\\\\\\\').replace('"', '\\\\"')
        prefix = 'pose.bones["%s"]' % escaped

    action = None
    for a in bpy.data.actions:
        try:
            if (a.get(ACTION_MARKER) and
                    a.get(ACTION_INSTANCE_ID) == iid and
                    a.get(ACTION_SEQUENCE_UUID) == sequence_uuid and
                    a.get(ACTION_LAYER) == layer_name and
                    a.get(ACTION_TARGET_UUID) == target_action_uuid):
                action = a
                break
        except Exception:
            pass
    if action is None:
        return

    try:
        for fc in list(action.fcurves):
            if prefix:
                if fc.data_path.startswith(prefix):
                    action.fcurves.remove(fc)
            else:
                action.fcurves.remove(fc)
    except Exception:
        pass

    try:
        if not action.fcurves:
            bpy.data.actions.remove(action)
    except Exception:
        pass


def delete_track(root_obj, sequence_uuid, layer_name, track_index):
    """Delete one state content row from prefab data and its Blender edit data."""
    data = load_raw_prefab(root_obj)
    layer = find_layer(data, sequence_uuid, layer_name)
    if layer is None:
        raise RuntimeError('State not found')
    tracks = layer.get('tracks', []) or []
    if track_index < 0 or track_index >= len(tracks):
        raise RuntimeError('Track index out of range')

    track = tracks[track_index]
    uid = track.get('object') or ''
    idx = index_game_objects(data['objects'])
    node = idx.get(uid) or {}
    comps = node.get('components') or {}
    removed_sound_event = _sound_event_for_node(node) if 'BW::Sound3DComponent' in comps else ''

    try:
        from .animation_import import remove_live_track_keys
        remove_live_track_keys(root_obj, data, sequence_uuid, layer_name, track)
    except Exception:
        _delete_track_curves(root_obj, data, sequence_uuid, layer_name, track)
    del tracks[track_index]
    layer['tracks'] = tracks

    # Sound/VFX helper GOs normally exist only to serve their track. If the GO
    # is no longer referenced anywhere, delete the serialized GO and Blender
    # representation too. Mechanical NodeLeader/model nodes stay intact.
    if (('BW::Sound3DComponent' in comps) or ('BW::Particle' in comps)) and not _all_track_refs(data, uid):
        _remove_node_by_uuid(data['objects'], uid)
        _delete_instance_objects(root_obj, uid)

    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)
    set_selected_content(root_obj, '')
    try:
        from .proxies import build_proxies
        build_proxies(root_obj, data)
    except Exception:
        pass
    if removed_sound_event:
        _remove_project_event_if_unreferenced(root_obj, removed_sound_event)
    return True



def _sound_event_for_node(node):
    try:
        return str((((node or {}).get('components') or {}).get('BW::Sound3DComponent') or {}).get('Event name') or '')
    except Exception:
        return ''


def _remove_project_event_if_unreferenced(root_obj, event_name):
    event_name = str(event_name or '')
    if not event_name:
        return
    try:
        from ..sound_io.prefab_bridge import serialized_sound_emitters
        if any(str(comp.get('Event name') or '') == event_name for _node, comp in serialized_sound_emitters(root_obj)):
            return
        from .resource import resource_from_object
        from ..sound_io.project import remove_event
        col = resource_from_object(root_obj)
        if col is not None:
            remove_event(col, event_name)
    except Exception:
        pass


def delete_stateless_sound(root_obj, node_uuid, remove_project=True):
    """Delete one Sequence-less Sound3D GameObject and optionally its project Event."""
    data = load_raw_prefab(root_obj)
    idx = index_game_objects(data['objects'])
    node = idx.get(str(node_uuid or ''))
    if node is None:
        raise RuntimeError('Sound GameObject not found')
    event_name = _sound_event_for_node(node)
    if not event_name:
        raise RuntimeError('GameObject is not a BW::Sound3DComponent')
    if _all_track_refs(data, str(node_uuid or '')):
        raise RuntimeError('This sound is assigned to a Sequence; remove its Sound row from that state instead')
    _remove_node_by_uuid(data['objects'], str(node_uuid or ''))
    _delete_instance_objects(root_obj, str(node_uuid or ''))
    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)
    try:
        from .proxies import build_proxies
        build_proxies(root_obj, data)
    except Exception:
        pass
    if remove_project:
        _remove_project_event_if_unreferenced(root_obj, event_name)
    return True


def rename_sound_event_everywhere(root_obj, old_event_name, new_event_name):
    """Rename serialized Sound3D Event references without changing Sequence placement."""
    old_event_name = str(old_event_name or '').strip()
    new_event_name = str(new_event_name or '').strip()
    if not old_event_name or not new_event_name or old_event_name == new_event_name:
        return False
    data = load_raw_prefab(root_obj)
    changed = False
    for node in index_game_objects(data['objects']).values():
        comp = ((node.get('components') or {}).get('BW::Sound3DComponent'))
        if isinstance(comp, dict) and str(comp.get('Event name') or '') == old_event_name:
            comp['Event name'] = new_event_name
            changed = True
    if not changed:
        return False
    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)
    try:
        from .proxies import build_proxies
        build_proxies(root_obj, data)
    except Exception:
        pass
    return True


def delete_sound_event_everywhere(root_obj, event_name, remove_project=True):
    """Remove every prefab emitter/Sequence track that references one Wwise Event."""
    event_name = str(event_name or '')
    if not event_name:
        return False
    while True:
        data = load_raw_prefab(root_obj)
        idx = index_game_objects(data['objects'])
        found = None
        from .schema import sequence_owners
        for owner, seq in sequence_owners(data['objects']):
            for layer in (seq.get('layers') or []):
                lname = layer.get('name') or 'default'
                tracks = layer.get('tracks') or []
                for ti in range(len(tracks) - 1, -1, -1):
                    node = idx.get(tracks[ti].get('object')) or {}
                    if _sound_event_for_node(node) == event_name:
                        found = (owner.get('uuid') or '', lname, ti)
                        break
                if found:
                    break
            if found:
                break
        if not found:
            break
        delete_track(root_obj, found[0], found[1], found[2])

    data = load_raw_prefab(root_obj)
    for node in list(index_game_objects(data['objects']).values()):
        if _sound_event_for_node(node) == event_name:
            uid = str(node.get('uuid') or '')
            if uid and not _all_track_refs(data, uid):
                _remove_node_by_uuid(data['objects'], uid)
                _delete_instance_objects(root_obj, uid)
    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)
    try:
        from .proxies import build_proxies
        build_proxies(root_obj, data)
    except Exception:
        pass
    if remove_project:
        try:
            from .resource import resource_from_object
            from ..sound_io.project import remove_event
            col = resource_from_object(root_obj)
            if col is not None:
                remove_event(col, event_name)
        except Exception:
            pass
    return True

def delete_state(root_obj, sequence_uuid, layer_name):
    data = load_raw_prefab(root_obj)
    owner, seq = find_sequence(data, sequence_uuid)
    if seq is None:
        raise RuntimeError('Sequence not found')

    layers = seq.get('layers', []) or []
    found = None
    for i, layer in enumerate(layers):
        if (layer.get('name') or 'default') == layer_name:
            found = i
            break
    if found is None:
        raise RuntimeError('State not found')
    # Corpus rule: every BW::SequenceComponent has one unnamed first layer.
    # That is the base sequence, not a deletable named state.
    if found == 0 and not str((layers[found] or {}).get('name') or '').strip():
        raise RuntimeError('Base Sequence cannot be deleted')
    refs = named_state_references(data, layer_name)
    if refs:
        preview = ', '.join('%s.%s' % (r['component'], r['field']) for r in refs[:3])
        more = '' if len(refs) <= 3 else ' (+%d more)' % (len(refs) - 3)
        raise RuntimeError('State is referenced by prefab script fields: %s%s. Rename/update those references first.' % (preview, more))

    iid = instance_id(root_obj)
    for a in list(bpy.data.actions):
        try:
            if (a.get(ACTION_MARKER) and a.get(ACTION_INSTANCE_ID) == iid and
                    a.get(ACTION_SEQUENCE_UUID) == sequence_uuid and
                    a.get(ACTION_LAYER) == layer_name):
                bpy.data.actions.remove(a)
        except Exception:
            pass

    del layers[found]
    seq['layers'] = layers
    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)

    active_seq, active_layer = active_state(root_obj)
    if active_seq == sequence_uuid and active_layer == layer_name:
        set_active_state(root_obj, '', '')
    set_selected_content(root_obj, '')

    try:
        from .proxies import build_proxies
        build_proxies(root_obj, data)
    except Exception:
        pass
    return True


def delete_parameter(root_obj, sequence_uuid, layer_name, track_index, parameter_index):
    data = load_raw_prefab(root_obj)
    layer = find_layer(data, sequence_uuid, layer_name)
    if layer is None:
        raise RuntimeError('State not found')
    tr = (layer.get('tracks') or [])[track_index]
    params = tr.get('parameters', []) or []
    if parameter_index < 0 or parameter_index >= len(params):
        raise RuntimeError('Parameter index out of range')
    del params[parameter_index]
    tr['parameters'] = params
    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)
    return True


def delete_parameter_key(root_obj, sequence_uuid, layer_name, track_index, parameter_index, key_index):
    data = load_raw_prefab(root_obj)
    layer = find_layer(data, sequence_uuid, layer_name)
    if layer is None:
        raise RuntimeError('State not found')
    par = (layer.get('tracks') or [])[track_index].get('parameters', [])[parameter_index]
    keys = par.get('keys', []) or []
    if key_index < 0 or key_index >= len(keys):
        raise RuntimeError('Key index out of range')
    del keys[key_index]
    par['keys'] = keys
    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)
    return True


def delete_animator_layer(root_obj, owner_uuid, layer_index):
    from .schema import find_animator
    data = load_raw_prefab(root_obj)
    owner, animator = find_animator(data, owner_uuid)
    if animator is None:
        raise RuntimeError('BW::Animator not found')
    layers = animator.get('layers', []) or []
    if layer_index < 0 or layer_index >= len(layers):
        raise RuntimeError('Animator layer index out of range')
    del layers[layer_index]
    animator['layers'] = layers
    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)
    return True


def delete_look_at(root_obj, node_uuid):
    """Remove CGF LookAt component and its live Blender driver/constraints."""
    data = load_raw_prefab(root_obj)
    idx = index_game_objects(data['objects'])
    node = idx.get(node_uuid)
    if node is None:
        raise RuntimeError('Node not found')
    comps = node.get('components') or {}
    if 'BW::LookAtConstraintComponent' not in comps:
        return False

    # Resolve owner before mutating raw data.
    try:
        from .live_edit import resolve_node_binding
        live = resolve_node_binding(root_obj, node_uuid)
        owner = live.get('bone') if live and live.get('kind') == 'BONE' else (live.get('object') if live else None)
        from .constraints import remove_live_look_at
        remove_live_look_at(owner, node_uuid)
    except Exception:
        pass

    comps.pop('BW::LookAtConstraintComponent', None)
    node['components'] = comps
    update_raw_prefab(root_obj, data)
    _refresh_live_registry(root_obj, data)
    return True


# ---------------------------------------------------------------------------
# Generic Sequence track editing
# ---------------------------------------------------------------------------

def _transform_base_values(node):
    """Serialized/default TransformComponent values (fallback only)."""
    from .transforms import bw_transform_values
    comps = node.setdefault('components', {})
    tr = comps.get('cgf::TransformComponent')
    if not isinstance(tr, dict):
        tr = {}
        comps['cgf::TransformComponent'] = tr
    return bw_transform_values(tr)


def _live_transform_base_values(root_obj, node):
    """Read the target's CURRENT Blender authoring transform.

    Critical bone-space rule:
        animation_import._write_bone_action() reconstructs a PoseBone as

            basis = rest_local^-1 @ animated_local

        therefore the exact inverse for a new authored track is

            animated_local = rest_local @ current_matrix_basis

    Do NOT use parent_pose^-1 @ pose_matrix here. Blender's pose hierarchy/rest
    transforms make that a different space and it can collapse a freshly added
    track to identity/zero.

    Constraints such as LookAt are deliberately not baked into the Sequence
    starting value: matrix_basis is the authored pre-constraint pose, while the
    global prefab constraint remains a separate component.
    """
    from .live_edit import resolve_node_binding
    from .transforms import bl_matrix_to_transform_component, bw_transform_values

    uid = node.get('uuid') or ''
    live = resolve_node_binding(root_obj, uid)
    if not live:
        return _transform_base_values(node)

    if live.get('kind') == 'BONE':
        arm = live.get('armature')
        pbone = live.get('bone')
        if arm is None or pbone is None:
            return _transform_base_values(node)

        try:
            bone = arm.data.bones.get(pbone.name)
            if bone is None:
                return _transform_base_values(node)

            if bone.parent is not None:
                rest_local = bone.parent.matrix_local.inverted_safe() @ bone.matrix_local
            else:
                rest_local = bone.matrix_local.copy()

            # matrix_basis is exactly the transform driven by Blender Action
            # pose.bones[...].location/rotation/scale channels.
            current_basis = pbone.matrix_basis.copy()
            animated_local_bl = rest_local @ current_basis

            return bw_transform_values(
                bl_matrix_to_transform_component(animated_local_bl)
            )
        except Exception:
            return _transform_base_values(node)

    if live.get('kind') == 'OBJECT':
        obj = live.get('object')
        if obj is None:
            return _transform_base_values(node)
        try:
            # apply_transform_component() and Blender Action object channels both
            # operate on matrix_basis. Read the same authoring space back.
            return bw_transform_values(
                bl_matrix_to_transform_component(obj.matrix_basis.copy())
            )
        except Exception:
            return _transform_base_values(node)

    return _transform_base_values(node)


def _parameter_two_keys(prop, value_kind, value, span, key_type):
    if value_kind == 'VECTOR3':
        v = {'__ctype__': 'BW::Vector3', '__cvalue__': {
            'x': float(value[0]), 'y': float(value[1]), 'z': float(value[2])
        }}
    else:
        v = {'__ctype__': 'float', '__cvalue__': float(value)}
    return {
        'component': 'cgf::TransformComponent',
        'property': _property_entries(prop),
        'keys': [
            {'tangents': _default_tangents(key_type), 'time': 0.0,
             'type': key_type, 'value': copy.deepcopy(v)},
            {'tangents': _default_tangents(key_type), 'time': max(0.0, float(span)),
             'type': key_type, 'value': copy.deepcopy(v)},
        ],
    }


def add_transform_channels(root_obj, sequence_uuid, layer_name, track_index, preset='LOCATION'):
    """Add grouped Location/Rotation/Scale data to one Sequence track."""
    data = load_raw_prefab(root_obj)
    layer = find_layer(data, sequence_uuid, layer_name)
    if layer is None:
        raise RuntimeError('State not found')
    tracks = layer.get('tracks', []) or []
    if track_index < 0 or track_index >= len(tracks):
        raise RuntimeError('Track index out of range')
    tr = tracks[track_index]
    node = index_game_objects(data['objects']).get(tr.get('object'))
    if node is None:
        raise RuntimeError('Track target GameObject not found')

    # Capture the CURRENT Blender pose before creating any Action/F-Curve.
    # This prevents a newly-authored track from snapping a bone/object to
    # identity (0 location / 0 rotation / 1 scale).
    base = _live_transform_base_values(root_obj, node)
    existing = set()
    for par in tr.get('parameters', []) or []:
        path = '.'.join(
            str(x.get('__cvalue__')) for x in (par.get('property') or [])
            if isinstance(x, dict) and '__cvalue__' in x
        )
        existing.add((par.get('component'), path))

    span = max(0.0, float(tr.get('endTime', 0.0) or 0.0) - float(tr.get('startTime', 0.0) or 0.0))
    preset = str(preset or 'LOCATION').upper()
    params = tr.setdefault('parameters', [])
    wanted = []
    if preset in {'LOCATION', 'FULL'}:
        wanted += [
            ('position.x', 'FLOAT', base.get('position.x', 0.0), 'Linear'),
            ('position.y', 'FLOAT', base.get('position.y', 0.0), 'Linear'),
            ('position.z', 'FLOAT', base.get('position.z', 0.0), 'Linear'),
        ]
    if preset in {'ROTATION', 'FULL'}:
        wanted.append((
            'rotation', 'VECTOR3',
            (base.get('rotation.x', 0.0), base.get('rotation.y', 0.0), base.get('rotation.z', 0.0)),
            'SpecialRotation'
        ))
    if preset in {'SCALE', 'FULL'}:
        wanted += [
            ('scale.x', 'FLOAT', base.get('scale.x', 1.0), 'Linear'),
            ('scale.y', 'FLOAT', base.get('scale.y', 1.0), 'Linear'),
            ('scale.z', 'FLOAT', base.get('scale.z', 1.0), 'Linear'),
        ]

    added = 0
    for prop, kind, value, key_type in wanted:
        if ('cgf::TransformComponent', prop) in existing:
            continue
        params.append(_parameter_two_keys(prop, kind, value, span, key_type))
        existing.add(('cgf::TransformComponent', prop))
        added += 1

    update_raw_prefab(root_obj, data)
    return added


def update_track_target(root_obj, sequence_uuid, layer_name, track_index, new_target_uuid):
    data = load_raw_prefab(root_obj)
    layer = find_layer(data, sequence_uuid, layer_name)
    if layer is None:
        raise RuntimeError('State not found')
    tracks = layer.get('tracks', []) or []
    if track_index < 0 or track_index >= len(tracks):
        raise RuntimeError('Track index out of range')
    if new_target_uuid not in index_game_objects(data['objects']):
        raise RuntimeError('Target GameObject not found')
    tr = tracks[track_index]
    old_target = tr.get('object') or ''
    if old_target == new_target_uuid:
        return old_target
    try:
        from .animation_import import remove_live_track_keys
        remove_live_track_keys(root_obj, data, sequence_uuid, layer_name, tr)
    except Exception:
        pass
    tr['object'] = new_target_uuid
    # If this track already carries Transform parameters, the new target must
    # own a TransformComponent as well so the serialized reference is valid.
    if any(p.get('component') == 'cgf::TransformComponent'
           for p in (tr.get('parameters') or [])):
        new_node = index_game_objects(data['objects']).get(new_target_uuid)
        if new_node is not None:
            new_node.setdefault('components', {}).setdefault('cgf::TransformComponent', {})
    update_raw_prefab(root_obj, data)
    return old_target
