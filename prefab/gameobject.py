# -*- coding: utf-8 -*-
"""Creation/reparent helpers for serialized CGF prefab GameObjects.

A prefab child is NOT an arbitrary Blender Object.  It is a serialized node in
``data['objects']`` / ``children[]`` with ``name``, ``uuid`` and ``components``.
Blender scene objects are only the live editor representation of those nodes.
"""
import copy

from .raw_storage import load_raw_prefab, update_raw_prefab
from .schema import walk_game_objects, index_game_objects
from .uuid_utils import new_uuid


KIND_TRANSFORM = 'TRANSFORM'
KIND_REPLICATED_TRANSFORM = 'REPLICATED_TRANSFORM'
KIND_SOUND = 'SOUND'
KIND_PARTICLE = 'PARTICLE'
KIND_DYNAMIC_MODEL = 'DYNAMIC_MODEL'
KIND_COLLISION_MODEL = 'COLLISION_MODEL'
KIND_VISIBILITY_POINT = 'VISIBILITY_POINT'
KIND_NODE_LEADER = 'NODE_LEADER'


def _used_uuids(data):
    return {n.get('uuid') for n in walk_game_objects(data['objects']) if n.get('uuid')}


def fresh_uuid(data):
    used = _used_uuids(data)
    while True:
        uid = new_uuid()
        if uid not in used:
            return uid


def parent_map(root):
    out = {}
    def rec(node, parent=None):
        out[node.get('uuid')] = parent
        for child in node.get('children', []) or []:
            rec(child, node)
    rec(root)
    return out


def find_parent(data, uid):
    return parent_map(data['objects']).get(uid)


def _clone_first_component_set(data, predicate):
    for node in walk_game_objects(data['objects']):
        comps = node.get('components') or {}
        if predicate(node, comps):
            return copy.deepcopy(comps)
    return None


def _sound_components(data):
    found = _clone_first_component_set(
        data, lambda n, c: isinstance(c.get('BW::Sound3DComponent'), dict)
    )
    if found is not None:
        # Preserve the game's discovered component shape, but reset user-facing
        # resource identity for a newly created emitter.
        snd = found.get('BW::Sound3DComponent') or {}
        snd['Event name'] = ''
        snd['Object name'] = ''
        return found
    return {
        'BW::Sound3DComponent': {
            'AutoStart': True,
            'Event name': '',
            'Fade time': 0.0,
            'Fade type': 4,
            'Object name': '',
            'Volume': 1.0,
            'disabledDomains': ['Server'],
        },
        'cgf::TransformComponent': {},
    }


def _particle_components(data):
    found = _clone_first_component_set(
        data, lambda n, c: isinstance(c.get('BW::Particle'), dict)
    )
    if found is not None:
        p = found.get('BW::Particle') or {}
        # Known samples use either effect or resource-like strings; only clear
        # the exact field when present so other schema variants survive.
        if 'effect' in p:
            p['effect'] = ''
        return found
    return {
        'BW::Particle': {
            'autoStart': True,
            'disabledDomains': ['Server'],
            'effect': '',
        },
        'cgf::TransformComponent': {},
    }


def _vehicle_visual_components(model_name):
    # Verified from F135 normal_model.  These defaults are an editor preset, not
    # a claim that every DynamicModel requires every component.
    return {
        'BW::ComponentsVisibilityController': {
            'castShadows': '1',
            'visibleInArcadeMode': '1',
            'visibleInArtyMode': '1',
            'visibleInDeathFreeCamMode': '1',
            'visibleInDualGunMode': '1',
            'visibleInKillCamMode': '1',
            'visibleInLookAtKillerMode': '1',
            'visibleInMapCaseArcadeEpicMinefieldMode': '1',
            'visibleInMapCaseArcadeMode': '1',
            'visibleInMapCaseMode': '1',
            'visibleInPostmortemMode': '1',
            'visibleInRespawnDeathMode': '1',
            'visibleInSmEntityViewMode': '1',
            'visibleInSmStrategicMode': '1',
            'visibleInSniperMode': '0',
            'visibleInStrategicMode': '1',
            'visibleInTwinGunMode': '1',
        },
        'BW::DynamicModel': {
            'castShadows': True,
            'disabledDomains': ['Server'],
            'modelName': model_name or '',
        },
        'BW::DynamicSelectableRegion': {'disabledDomains': ['Server']},
        'BW::Effects::DynamicCustomizableComponent': {'disabledDomains': ['Server']},
        'BW::EntityLinkerComponent': {
            'disabledDomains': ['Client', 'Editor'],
            'sourceType': 'InParent',
        },
        'BW::FashionComponent': {'disabledDomains': ['Server']},
        'BW::GpuDecalsReceiverComponent': {'disabledDomains': ['Server']},
        'cgf::TransformComponent': {},
        'cgf::network::ReplicableComponent': {},
    }


def _dynamic_model_components(data, model_name, preset='VEHICLE_VISUAL'):
    if preset == 'MINIMAL':
        return {
            'BW::DynamicModel': {
                'castShadows': True,
                'disabledDomains': ['Server'],
                'modelName': model_name or '',
            },
            'cgf::TransformComponent': {},
            'cgf::network::ReplicableComponent': {},
        }

    # Prefer a rich DynamicModel already present in this resource. This makes a
    # user-created sibling follow the exact schema/version variant of the file.
    found = _clone_first_component_set(
        data,
        lambda n, c: isinstance(c.get('BW::DynamicModel'), dict)
                     and 'BW::ComponentsVisibilityController' in c,
    )
    if found is not None:
        dyn = found.get('BW::DynamicModel') or {}
        dyn['modelName'] = model_name or ''
        return found
    return _vehicle_visual_components(model_name)


def _collision_components(data):
    found = _clone_first_component_set(
        data, lambda n, c: 'BW::DynamicCollisionLinker' in c
    )
    if found is not None:
        return found
    return {
        'BW::Colliders': {},
        'BW::DynamicCollisionLinker': {},
        'cgf::TransformComponent': {},
        'cgf::network::ReplicableComponent': {},
    }


def _visibility_components(data):
    found = _clone_first_component_set(
        data, lambda n, c: 'BW::DynamicVisibilityPoint' in c
    )
    if found is not None:
        return found
    return {
        'BW::DynamicVisibilityPoint': {},
        'cgf::TransformComponent': {},
        'cgf::network::ReplicableComponent': {},
    }


def build_components(data, kind, **kwargs):
    kind = str(kind).upper()
    if kind == KIND_TRANSFORM:
        return {'cgf::TransformComponent': {}}
    if kind == KIND_REPLICATED_TRANSFORM:
        return {
            'cgf::TransformComponent': {},
            'cgf::network::ReplicableComponent': {},
        }
    if kind == KIND_SOUND:
        comps = _sound_components(data)
        snd = comps.get('BW::Sound3DComponent') or {}
        event = kwargs.get('resource') or ''
        snd['Event name'] = event
        snd['Object name'] = event or kwargs.get('name') or ''
        return comps
    if kind == KIND_PARTICLE:
        comps = _particle_components(data)
        p = comps.get('BW::Particle') or {}
        effect = kwargs.get('resource') or ''
        if 'effect' in p or not p:
            p['effect'] = effect
        return comps
    if kind == KIND_DYNAMIC_MODEL:
        return _dynamic_model_components(
            data,
            kwargs.get('model_name') or '',
            kwargs.get('model_preset') or 'VEHICLE_VISUAL',
        )
    if kind == KIND_COLLISION_MODEL:
        return _collision_components(data)
    if kind == KIND_VISIBILITY_POINT:
        return _visibility_components(data)
    if kind == KIND_NODE_LEADER:
        node_name = kwargs.get('node_name') or kwargs.get('name') or ''
        return {
            'BW::NodeLeaderComponent': {
                'disabledDomains': ['Server'],
                'nodeName': node_name,
            },
            'BW::StartAtNodeTransformComponent': {
                'disabledDomains': ['Server'],
                'nodeName': node_name,
            },
            'cgf::TransformComponent': {},
        }
    raise RuntimeError('Unsupported prefab GameObject kind: %s' % kind)


def add_game_object(root_obj, parent_uuid, kind, name, **kwargs):
    data = load_raw_prefab(root_obj)
    idx = index_game_objects(data['objects'])
    parent = idx.get(parent_uuid)
    if parent is None:
        raise RuntimeError('Parent prefab GameObject not found')

    uid = fresh_uuid(data)
    node = {
        'components': build_components(data, kind, name=name, **kwargs),
        'name': (name or 'GameObject').strip() or 'GameObject',
        'uuid': uid,
    }
    parent.setdefault('children', []).append(node)
    update_raw_prefab(root_obj, data)
    return uid


def detach_subtree(data, uid):
    root = data['objects']
    if root.get('uuid') == uid:
        raise RuntimeError('Prefab root GameObject cannot be detached')

    def rec(node):
        children = node.get('children', []) or []
        for i, child in enumerate(list(children)):
            if child.get('uuid') == uid:
                removed = children.pop(i)
                if children:
                    node['children'] = children
                else:
                    node.pop('children', None)
                return removed
            found = rec(child)
            if found is not None:
                return found
        return None

    return rec(root)


def reparent_game_object(root_obj, uid, new_parent_uuid):
    data = load_raw_prefab(root_obj)
    idx = index_game_objects(data['objects'])
    if uid == data['objects'].get('uuid'):
        raise RuntimeError('Prefab root cannot be reparented')
    new_parent = idx.get(new_parent_uuid)
    if new_parent is None:
        raise RuntimeError('Destination parent not found')

    # Prevent cycles: destination may not be inside the moved subtree.
    moving = idx.get(uid)
    if moving is None:
        raise RuntimeError('Prefab GameObject not found')
    descendant_ids = {n.get('uuid') for n in walk_game_objects(moving)}
    if new_parent_uuid in descendant_ids:
        raise RuntimeError('Cannot parent a GameObject under its own descendant')

    removed = detach_subtree(data, uid)
    if removed is None:
        raise RuntimeError('Prefab GameObject could not be detached')
    new_parent = index_game_objects(data['objects']).get(new_parent_uuid)
    new_parent.setdefault('children', []).append(removed)
    update_raw_prefab(root_obj, data)
    return True
