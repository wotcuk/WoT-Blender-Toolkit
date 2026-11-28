# -*- coding: utf-8 -*-
"""Blender-native mapping for CGF LookAt constraints.

v0.9 rule:
    A serialized NodeLeader + StartAtNodeTransform + LookAt owner is represented
    by a REAL Blender PoseBone Track-To constraint.

This is the correct editable Blender representation for mechanisms such as the
F135 hydraulic support:
    support_target    : separate prefab GameObject / Empty
    upper_support     : PoseBone, pivots at its model-node rest position
    LookAt(-Y, Z, Y)  : rotates upper_support toward support_target
    lower_support     : child bone, keeps sliding on its own animated local axis

No hidden helper-driver is required for this output representation.  Older helper
objects/Copy-Transforms from v0.7/v0.8 are removed when the constraint is rebuilt.
"""

import bpy

from .constants import CONSTRAINT_PREFIX


# Kept for scene_sync compatibility with v0.8 imports.
DRIVER_TAG = 'wot_prefab_lookat_driver'
DRIVER_OWNER_UUID = 'wot_prefab_lookat_owner_uuid'
DRIVER_TARGET_UUID = 'wot_prefab_lookat_target_uuid'
COPY_PREFIX = 'WOT_PREFAB_NODELEADER_COPY::'


def _axis_to_bl(axis):
    """BigWorld basis X,Y,Z -> Blender X,Z,Y, preserving sign."""
    text = str(axis or '').strip().upper()
    sign = '-' if text.startswith('-') else ''
    raw = text[1:] if sign else text
    mapped = {'X': 'X', 'Y': 'Z', 'Z': 'Y'}.get(raw)
    return (sign + mapped) if mapped else None


def _track_axis(axis):
    return {
        'X': 'TRACK_X', '-X': 'TRACK_NEGATIVE_X',
        'Y': 'TRACK_Y', '-Y': 'TRACK_NEGATIVE_Y',
        'Z': 'TRACK_Z', '-Z': 'TRACK_NEGATIVE_Z',
    }.get(_axis_to_bl(axis))


def _up_axis(axis):
    a = _axis_to_bl(axis)
    if a and a.startswith('-'):
        a = a[1:]
    return {'X': 'UP_X', 'Y': 'UP_Y', 'Z': 'UP_Z'}.get(a)


def constraint_name(uid):
    return CONSTRAINT_PREFIX + str(uid)[:8]


def copy_constraint_name(uid):
    return COPY_PREFIX + str(uid)[:8]


def driver_name(uid, owner_name='LookAt'):
    return '__WOT_LOOKAT_DRIVER__%s__%s' % (
        str(owner_name or 'LookAt'), str(uid)[:8]
    )


def _owner_constraint_target(binding):
    if not binding:
        return None, None

    if binding.get('kind') == 'bone':
        arm = binding.get('armature')
        bone = binding.get('bone')
        if arm is None or not bone:
            return None, None
        try:
            return arm.pose.bones.get(bone), 'BONE'
        except Exception:
            return None, None

    if binding.get('kind') == 'object':
        return binding.get('object'), 'OBJECT'

    return None, None


def _constraint_uid(con):
    try:
        return con.get('wot_prefab_node_uuid')
    except Exception:
        return None


def _old_driver_from_copy(owner, uid):
    """Resolve an obsolete v0.7/v0.8 helper driver, if one exists."""
    if owner is None:
        return None

    try:
        copy = owner.constraints.get(copy_constraint_name(uid))
        if copy is not None and getattr(copy, 'type', '') == 'COPY_TRANSFORMS':
            return getattr(copy, 'target', None)
    except Exception:
        pass

    try:
        for con in owner.constraints:
            if getattr(con, 'type', '') != 'COPY_TRANSFORMS':
                continue
            if _constraint_uid(con) == uid:
                return getattr(con, 'target', None)
    except Exception:
        pass

    return None


def find_look_at_constraint(owner, uid):
    """Resolve the live Blender constraint.

    Canonical v0.9 representation is a direct TRACK_TO on the PoseBone/Object.
    Older helper-driver representation is accepted only as a compatibility
    fallback so old .blend files can still be inspected.
    """
    if owner is None:
        return None

    # 1) Canonical deterministic name.
    try:
        con = owner.constraints.get(constraint_name(uid))
        if con is not None and getattr(con, 'type', '') == 'TRACK_TO':
            return con
    except Exception:
        pass

    # 2) Canonical metadata fallback.
    try:
        for con in owner.constraints:
            if (getattr(con, 'type', '') == 'TRACK_TO' and
                    _constraint_uid(con) == uid):
                return con
    except Exception:
        pass

    # 3) Old v0.7/v0.8 helper-driver fallback.
    driver = _old_driver_from_copy(owner, uid)
    if driver is not None:
        try:
            con = driver.constraints.get(constraint_name(uid))
            if con is not None and getattr(con, 'type', '') == 'TRACK_TO':
                return con
        except Exception:
            pass
        try:
            for con in driver.constraints:
                if (getattr(con, 'type', '') == 'TRACK_TO' and
                        _constraint_uid(con) == uid):
                    return con
        except Exception:
            pass

    return None


def find_lookat_driver(owner, uid):
    """Compatibility API.

    v0.9 has no separate driver: the owner itself is the live LookAt owner.
    For an old scene, return the obsolete helper driver if present.
    """
    if owner is None:
        return None

    con = find_look_at_constraint(owner, uid)
    if con is not None:
        try:
            if con.id_data == owner.id_data:
                return owner
        except Exception:
            pass

    old = _old_driver_from_copy(owner, uid)
    return old if old is not None else owner


# Compatibility spelling used by scene_sync.py.
find_look_at_driver = find_lookat_driver


def _configure_track_to(con, uid, node, comp, target_obj, target_subtarget=''):
    con.name = constraint_name(uid)
    con.target = target_obj

    # Blender Track-To can aim at an Armature bone using target + subtarget.
    # This lets a prefab LookAt target another NodeLeader bone, including a bone
    # whose transform is animated by the same/another Sequence track.
    try:
        con.subtarget = str(target_subtarget or '')
    except Exception:
        pass

    track = _track_axis(comp.get('forward'))
    up = _up_axis(comp.get('up'))

    if track:
        con.track_axis = track
    if up:
        con.up_axis = up

    # F135:
    #   CGF forward = -Y -> Blender local -Z
    #   CGF up      =  Z -> Blender local  Y
    #   CGF upRef   =  Y -> Blender target Z
    same_ref = (comp.get('upRefObject') == comp.get('target'))
    up_ref_bl = _axis_to_bl(comp.get('upRef'))

    try:
        con.use_target_z = bool(same_ref and up_ref_bl == 'Z')
    except Exception:
        pass

    # support_target and model bones may live in different prefab branches.
    # Evaluate the actual target point in world space; Track-To only affects
    # rotation, so the bone pivot/rest position remains untouched.
    try:
        con.owner_space = 'WORLD'
    except Exception:
        pass
    try:
        con.target_space = 'WORLD'
    except Exception:
        pass
    try:
        con.influence = 1.0
    except Exception:
        pass

    try:
        con['wot_prefab_node_uuid'] = uid
        con['wot_prefab_owner_name'] = node.get('name') or ''
        con['wot_prefab_target_uuid'] = comp.get('target') or ''
        con['wot_prefab_forward'] = str(comp.get('forward') or '')
        con['wot_prefab_up'] = str(comp.get('up') or '')
        con['wot_prefab_up_ref'] = str(comp.get('upRef') or '')
        con['wot_prefab_live_representation'] = 'DIRECT_TRACK_TO'
    except Exception:
        pass


def _remove_old_helper(owner, uid):
    """Delete obsolete v0.7/v0.8 Copy-Transforms + helper Empty."""
    if owner is None:
        return

    old_driver = _old_driver_from_copy(owner, uid)

    try:
        for con in list(owner.constraints):
            if (getattr(con, 'type', '') == 'COPY_TRANSFORMS' and
                    (con.name == copy_constraint_name(uid) or
                     _constraint_uid(con) == uid)):
                owner.constraints.remove(con)
    except Exception:
        pass

    if old_driver is not None:
        try:
            if old_driver.get(DRIVER_TAG):
                bpy.data.objects.remove(old_driver, do_unlink=True)
        except Exception:
            pass


def _ensure_direct_constraint(uid, node, comp, owner, target_obj, target_subtarget=''):
    _remove_old_helper(owner, uid)

    # Remove wrong/obsolete constraint occupying the deterministic slot.
    try:
        existing = owner.constraints.get(constraint_name(uid))
    except Exception:
        existing = None

    if existing is not None and getattr(existing, 'type', '') != 'TRACK_TO':
        try:
            owner.constraints.remove(existing)
        except Exception:
            pass
        existing = None

    # Reuse a direct Track-To if it already exists.
    con = existing
    if con is None:
        try:
            for item in owner.constraints:
                if (getattr(item, 'type', '') == 'TRACK_TO' and
                        _constraint_uid(item) == uid):
                    con = item
                    break
        except Exception:
            con = None

    if con is None:
        con = owner.constraints.new('TRACK_TO')

    _configure_track_to(con, uid, node, comp, target_obj, target_subtarget)
    return con


def apply_one_look_at(uid, node, node_index, target_bindings, blender_go, report=None):
    comp = (node.get('components') or {}).get('BW::LookAtConstraintComponent')
    if not isinstance(comp, dict):
        return None

    owner, owner_kind = _owner_constraint_target(target_bindings.get(uid))
    target_uid = comp.get('target')

    target_obj = None
    target_subtarget = ''

    # Prefer the live prefab binding. A NodeLeader target is represented by an
    # Armature + bone subtarget rather than a duplicate Empty.
    target_binding = target_bindings.get(target_uid)
    if target_binding:
        if target_binding.get('kind') == 'bone':
            target_obj = target_binding.get('armature')
            target_subtarget = target_binding.get('bone') or ''
        elif target_binding.get('kind') == 'object':
            target_obj = target_binding.get('object')

    # Compatibility/fallback for ordinary spatial GameObjects.
    if target_obj is None:
        target_obj = blender_go.get(target_uid)

    if owner is None or target_obj is None:
        if report is not None:
            report.append(
                'LOOKAT UNRESOLVED: owner=%s ownerLive=%s target=%s targetLive=%s' % (
                    node.get('name') or uid,
                    bool(owner),
                    node_index.get(target_uid, {}).get('name', target_uid),
                    bool(target_obj),
                )
            )
        return None

    try:
        con = _ensure_direct_constraint(
            uid, node, comp, owner, target_obj, target_subtarget
        )
    except Exception as exc:
        if report is not None:
            report.append(
                'LOOKAT CREATE ERROR: %s (%s): %r' % (
                    node.get('name') or uid, owner_kind, exc
                )
            )
        return None

    if report is not None:
        report.append(
            'LOOKAT DIRECT: owner=%s (%s) target=%s '
            'track=%s up=%s targetZ=%s subtarget=%s constraint=%s' % (
                node.get('name'), owner_kind,
                node_index.get(target_uid, {}).get('name', target_uid),
                getattr(con, 'track_axis', '?'),
                getattr(con, 'up_axis', '?'),
                getattr(con, 'use_target_z', False),
                getattr(con, 'subtarget', ''),
                getattr(con, 'name', '?'),
            )
        )

    return con


def apply_look_at_constraints(root_node, node_index, target_bindings, blender_go, report):
    count = 0

    try:
        bpy.context.view_layer.update()
    except Exception:
        pass

    for uid, node in node_index.items():
        if not isinstance(
            (node.get('components') or {}).get('BW::LookAtConstraintComponent'),
            dict
        ):
            continue

        if apply_one_look_at(
            uid, node, node_index, target_bindings, blender_go, report
        ) is not None:
            count += 1

    try:
        bpy.context.view_layer.update()
    except Exception:
        pass

    return count


def remove_live_look_at(owner, uid):
    """Remove Blender-side representation of one serialized LookAt."""
    if owner is None:
        return False

    changed = False
    old_driver = _old_driver_from_copy(owner, uid)

    try:
        for con in list(owner.constraints):
            if (
                (getattr(con, 'type', '') == 'TRACK_TO' and
                 (con.name == constraint_name(uid) or _constraint_uid(con) == uid))
                or
                (getattr(con, 'type', '') == 'COPY_TRANSFORMS' and
                 (con.name == copy_constraint_name(uid) or _constraint_uid(con) == uid))
            ):
                owner.constraints.remove(con)
                changed = True
    except Exception:
        pass

    if old_driver is not None:
        try:
            if old_driver.get(DRIVER_TAG):
                bpy.data.objects.remove(old_driver, do_unlink=True)
                changed = True
        except Exception:
            pass

    return changed
