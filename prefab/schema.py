# -*- coding: utf-8 -*-
import copy
import json
from collections import Counter

from .constants import PREFAB_RAW_TYPE, CURRENT_KNOWN_VERSION
from .uuid_utils import validate_uuid_tree


class PrefabFormatError(Exception):
    pass


def load_prefab_file(filepath):
    with open(filepath, "r", encoding="utf-8") as stream:
        data = json.load(stream)
    validate_prefab(data)
    return data


def save_prefab_file(filepath, data):
    validate_prefab(data, strict_version=False)
    with open(filepath, "w", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, indent="\t")
        stream.write("\n")


def validate_prefab(data, strict_version=False):
    if not isinstance(data, dict):
        raise PrefabFormatError("Prefab root must be a JSON object")
    if data.get("__type__") != PREFAB_RAW_TYPE:
        raise PrefabFormatError("Unsupported prefab __type__: %r" % data.get("__type__"))
    if not isinstance(data.get("objects"), dict):
        raise PrefabFormatError("Prefab 'objects' root GameObject is missing")
    version = data.get("version")
    if not isinstance(version, int):
        raise PrefabFormatError("Prefab 'version' must be an integer")
    if strict_version and version != CURRENT_KNOWN_VERSION:
        raise PrefabFormatError(
            "Prefab version %s is not the currently verified version %s" %
            (version, CURRENT_KNOWN_VERSION)
        )
    if not isinstance(data.get("versionModules", {}), dict):
        raise PrefabFormatError("Prefab 'versionModules' must be an object")
    duplicates, invalid = validate_uuid_tree(data["objects"])
    if duplicates:
        raise PrefabFormatError("Duplicate serialized GameObject UUID(s): %r" % duplicates)
    if invalid:
        raise PrefabFormatError("Invalid serialized GameObject UUID(s): %r" % invalid)
    return True


def clone_prefab(data):
    return copy.deepcopy(data)


def walk_game_objects(root):
    yield root
    for child in root.get("children", []) or []:
        for item in walk_game_objects(child):
            yield item


def index_game_objects(root):
    return {obj.get("uuid"): obj for obj in walk_game_objects(root)}


def find_game_object(root, serialized_uuid):
    return index_game_objects(root).get(serialized_uuid)


def component(node, component_name):
    return (node.get("components") or {}).get(component_name)


def sequence_owners(root):
    for node in walk_game_objects(root):
        seq = component(node, "BW::SequenceComponent")
        if isinstance(seq, dict):
            yield node, seq


def animator_owners(root):
    """Yield GameObjects that own BW::Animator.

    BW::Animator is a different animation family from BW::SequenceComponent.
    Its layers normally reference external .seq resources instead of embedding
    Transform/Sound tracks in the prefab itself.
    """
    for node in walk_game_objects(root):
        anim = component(node, "BW::Animator")
        if isinstance(anim, dict):
            yield node, anim


def find_sequence(data, sequence_uuid):
    for owner, seq in sequence_owners(data['objects']):
        if owner.get('uuid') == sequence_uuid:
            return owner, seq
    return None, None


def find_animator(data, owner_uuid):
    for owner, anim in animator_owners(data['objects']):
        if owner.get('uuid') == owner_uuid:
            return owner, anim
    return None, None


def layer_name(layer, index):
    # Internal compatibility key.  The serialized first layer is unnamed; the
    # editor historically called it "default".  Keep that key stable so old
    # Actions/proxies still resolve, but do not present it as a named state.
    return layer.get("name") or "default"


def layer_is_base(layer, index):
    return int(index) == 0 and not str((layer or {}).get("name") or "").strip()


def layer_display_name(layer, index):
    return "Base" if layer_is_base(layer, index) else (str((layer or {}).get("name") or "").strip() or ("State %d" % int(index)))


def serialized_active_layer_index(sequence):
    """Return the serialized activeLayer as a zero-based layer index.

    Full-game corpus evidence (873 SequenceComponents) shows activeLayer is
    1-based: value 1 is by far the common default and components exist where
    activeLayer == layerCount.
    """
    layers = (sequence or {}).get("layers", []) or []
    if not layers:
        return -1
    try:
        raw = int((sequence or {}).get("activeLayer", 1) or 1)
    except Exception:
        raw = 1
    return min(max(raw - 1, 0), len(layers) - 1)


def sequence_catalog(data):
    """Grouped SequenceComponent view: one base sequence plus optional states."""
    result = []
    for owner, seq in sequence_owners(data["objects"]):
        layers = seq.get("layers", []) or []
        active_index = serialized_active_layer_index(seq)
        rows = []
        for i, layer in enumerate(layers):
            rows.append({
                "index": i,
                "name": layer_name(layer, i),
                "display_name": layer_display_name(layer, i),
                "is_base": layer_is_base(layer, i),
                "is_serialized_active": i == active_index,
                "duration": float(layer.get("duration", 0.0) or 0.0),
                "loop": bool(layer.get("loop", False)),
                "pauseOnEnd": bool(layer.get("pauseOnEnd", False)),
                "alwaysEnabled": bool(layer.get("alwaysEnabled", False)),
                "track_count": len(layer.get("tracks", []) or []),
            })
        result.append({
            "sequence_uuid": owner.get("uuid") or "",
            "sequence_name": owner.get("name") or "<unnamed>",
            "auto_start": bool(seq.get("autoStart", False)),
            "speed": str(seq.get("speed", "1")),
            "active_layer_raw": seq.get("activeLayer", 1),
            "active_index": active_index,
            "disabled_domains": tuple(seq.get("disabledDomains", []) or []),
            "layers": rows,
        })
    return result


def find_layer(data, sequence_uuid, wanted_name):
    owner, seq = find_sequence(data, sequence_uuid)
    if seq is None:
        return None
    for i, layer in enumerate(seq.get('layers', []) or []):
        if layer_name(layer, i) == wanted_name:
            return layer
    return None


_VERIFIED_STATE_REFERENCE_FIELDS = {
    'script::StationaryReloadSequenceParamsComponent': frozenset({
        'sequencePreparingLayer', 'sequenceFinishingLayer',
    }),
    'script::CrestMovingSequenceParamsComponent': frozenset({
        'sequence0PosLayer', 'sequence1PosLayer', 'sequence2PosLayer', 'sequence3PosLayer',
    }),
}


def named_state_references(data, state_name):
    """Return verified script fields that explicitly reference a Sequence state name.

    The full corpus scan found real cross-component state-name references only in
    these two script component families.  We intentionally do not global-string
    replace arbitrary object names that happen to equal a state name.
    """
    wanted = str(state_name or '')
    out = []
    if not wanted or not isinstance(data, dict):
        return out
    root = data.get('objects') or {}
    for node in walk_game_objects(root):
        comps = node.get('components') or {}
        for comp_name, fields in _VERIFIED_STATE_REFERENCE_FIELDS.items():
            comp_data = comps.get(comp_name)
            if not isinstance(comp_data, dict):
                continue
            for field in fields:
                if str(comp_data.get(field) or '') == wanted:
                    out.append({
                        'object_uuid': node.get('uuid') or '',
                        'object_name': node.get('name') or '',
                        'component': comp_name,
                        'field': field,
                    })
    return out


def rename_named_state_references(data, old_name, new_name):
    old_name = str(old_name or '')
    new_name = str(new_name or '')
    changed = 0
    if not old_name or old_name == new_name:
        return changed
    refs = named_state_references(data, old_name)
    if not refs:
        return changed
    idx = index_game_objects(data.get('objects') or {})
    for ref in refs:
        node = idx.get(ref['object_uuid'])
        comp_data = ((node or {}).get('components') or {}).get(ref['component'])
        if isinstance(comp_data, dict) and str(comp_data.get(ref['field']) or '') == old_name:
            comp_data[ref['field']] = new_name
            changed += 1
    return changed


def property_path(parameter):
    result = []
    for entry in parameter.get("property", []) or []:
        if isinstance(entry, dict) and "__cvalue__" in entry:
            result.append(str(entry["__cvalue__"]))
    return tuple(result)


def parameter_key_summary(parameter):
    key_types = Counter()
    ctypes = Counter()
    for key in parameter.get('keys', []) or []:
        key_types[str(key.get('type') or 'Unknown')] += 1
        value = key.get('value') or {}
        if isinstance(value, dict):
            ctypes[str(value.get('__ctype__') or 'Unknown')] += 1
    return {
        'component': parameter.get('component') or '',
        'property': property_path(parameter),
        'key_count': sum(key_types.values()),
        'key_types': dict(key_types),
        'ctypes': dict(ctypes),
    }


def layer_catalog(data):
    result = []
    for owner, seq in sequence_owners(data["objects"]):
        owner_uuid = owner.get("uuid")
        owner_name = owner.get("name") or "<unnamed>"
        for i, layer in enumerate(seq.get("layers", []) or []):
            result.append({
                "sequence_uuid": owner_uuid,
                "sequence_name": owner_name,
                "sequence_speed": seq.get('speed', '1'),
                "sequence_auto_start": bool(seq.get('autoStart', False)),
                "sequence_active_layer": seq.get('activeLayer'),
                "index": i,
                "name": layer_name(layer, i),
                "display_name": layer_display_name(layer, i),
                "is_base": layer_is_base(layer, i),
                "role": "base" if layer_is_base(layer, i) else "state",
                "serialized_active": i == serialized_active_layer_index(seq),
                "duration": float(layer.get("duration", 0.0) or 0.0),
                "loop": bool(layer.get("loop", False)),
                "pauseOnEnd": bool(layer.get("pauseOnEnd", False)),
                "alwaysEnabled": bool(layer.get("alwaysEnabled", False)),
            })
    return result


def animator_catalog(data):
    result = []
    for owner, anim in animator_owners(data['objects']):
        owner_uuid = owner.get('uuid') or ''
        owner_name = owner.get('name') or '<unnamed>'
        for i, layer in enumerate(anim.get('layers', []) or []):
            props = layer.get('properties') or {}
            result.append({
                'owner_uuid': owner_uuid,
                'owner_name': owner_name,
                'index': i,
                'name': layer.get('layerName') or ('layer_%d' % i),
                'path': layer.get('path') or '',
                'clip': layer.get('clip') or '',
                'autoStart': bool(layer.get('autoStart', False)),
                'graphicsPreset': layer.get('graphicsPreset') or '',
                'lodScale': float(layer.get('lodScale', 1.0) or 1.0),
                'weight': float(layer.get('weight', 1.0) or 1.0),
                'delay': str(props.get('delay', '0')),
                'loop': str(props.get('loop', '0')),
                'loopCount': str(props.get('loopCount', '-1')),
                'speed': str(props.get('speed', '1')),
                'animatorAutoStart': bool(anim.get('autoStart', False)),
            })
    return result


def _category_for_track(node, track):
    """Classify a track from the component/property it actually animates.

    This ordering is corpus-driven.  In the 2348-prefab scan, parameter-less
    tracks are activation windows, while parameter tracks span Transform,
    Sequence/Animator control, materials, lights, sound and particles.
    """
    node_comps = set((node.get('components') or {}).keys()) if node else set()
    param_comps = set(p.get('component') for p in (track.get('parameters') or []) if p.get('component'))

    def any_comp(pool, needles):
        return any(any(n in c for n in needles) for c in pool)

    # Parameters are authoritative.
    if 'cgf::TransformComponent' in param_comps:
        return 'ANIMATION'
    if ('BW::SequenceComponent' in param_comps) or ('BW::Animator' in param_comps):
        return 'SEQUENCE'
    if 'BW::ModelPropertyChanger' in param_comps:
        return 'MATERIAL'
    if any_comp(param_comps, ('SpotLight', 'OmniLight', 'LightParametrization')):
        return 'LIGHT'
    if any_comp(param_comps, ('Sound',)):
        return 'SOUND'
    if any_comp(param_comps, ('Particle', 'VFX', 'Effect')):
        return 'VFX'
    if any_comp(param_comps, ('DynamicModel', 'Visibility', 'StateSwitcher')):
        return 'MODEL'
    if param_comps:
        return 'PROPERTY'

    # No parameters => activation interval.  Use the target GO family.
    if any_comp(node_comps, ('Sound',)):
        return 'SOUND'
    if any_comp(node_comps, ('Particle', 'VFX', 'Effect')):
        return 'VFX'
    if any_comp(node_comps, ('SpotLight', 'OmniLight', 'LightParametrization')):
        return 'LIGHT'
    if 'BW::Animator' in node_comps or 'BW::SequenceComponent' in node_comps:
        return 'SEQUENCE'
    if 'BW::ModelPropertyChanger' in node_comps:
        return 'MATERIAL'
    # Constraint-driven NodeLeader windows are mechanical animation intervals.
    if 'BW::NodeLeaderComponent' in node_comps:
        return 'ANIMATION'
    if any_comp(node_comps, ('DynamicModel', 'Visibility', 'StateSwitcher')):
        return 'MODEL'
    return 'OTHER'


def layer_contents(data, sequence_uuid, wanted_layer):
    layer = find_layer(data, sequence_uuid, wanted_layer)
    if layer is None:
        return []
    idx = index_game_objects(data['objects'])
    result = []
    for ti, track in enumerate(layer.get('tracks', []) or []):
        uid = track.get('object')
        node = idx.get(uid) or {}
        comps = node.get('components') or {}
        nl = comps.get('BW::NodeLeaderComponent') if isinstance(comps.get('BW::NodeLeaderComponent'), dict) else None
        label = (nl.get('nodeName') if nl else None) or node.get('name') or uid or '<missing>'
        props = []
        key_count = 0
        key_types = Counter()
        ctypes = Counter()
        parameter_summaries = []
        for p in track.get('parameters', []) or []:
            path = '.'.join(property_path(p))
            if path:
                props.append('%s:%s' % (p.get('component', '?'), path))
            ps = parameter_key_summary(p)
            parameter_summaries.append(ps)
            key_count += ps['key_count']
            key_types.update(ps['key_types'])
            ctypes.update(ps['ctypes'])
        category = _category_for_track(node, track)
        detail = ''
        if category == 'SOUND':
            c = comps.get('BW::Sound3DComponent') or {}
            detail = c.get('Event name') or c.get('Object name') or ''
        elif category == 'VFX':
            c = comps.get('BW::Particle') or {}
            detail = c.get('effect') or ''
        result.append({
            'track_index': ti,
            'object_uuid': uid,
            'object_name': node.get('name') or '',
            'label': label,
            'category': category,
            'start': float(track.get('startTime', 0.0) or 0.0),
            'end': float(track.get('endTime', layer.get('duration', 0.0)) or 0.0),
            'components': sorted(comps.keys()),
            'properties': props,
            'detail': detail,
            'is_bone': bool(nl),
            'parameter_count': len(parameter_summaries),
            'key_count': key_count,
            'key_types': dict(key_types),
            'ctypes': dict(ctypes),
            'parameters': parameter_summaries,
            'track_kind': 'activation_interval' if not parameter_summaries else 'animated_parameters',
        })
    return result
