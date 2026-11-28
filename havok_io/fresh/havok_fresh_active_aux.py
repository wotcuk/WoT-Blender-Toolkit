# SPDX-License-Identifier: MIT
"""ARES Fresh TAG0: native active-destruction Static / Keyframed helper Body.

Adds one helper Body directly to the *active destruction hknpPhysicsSystemData*
that WoT's PhysicalDebrisSpawnerComponent actually spawns.  The first ordinary collision system and HKBodyFlagsData remain unchanged.
The second ordinary system receives a Static copy of the helper; the active
destruction system receives the Static or Keyframed helper. This reproduces
the in-game verified 1/2/2 Body layout while leaving the main Dynamic Body
and destruction joints untouched.

This is not a CompressedMeshShape synthesizer.  The known-good game behavior is
one d_stone 2-convex compound helper, both Static and Keyframed.  Arbitrary
Blender geometry still requires in-game validation.
"""
import math
import struct

from .havok_fresh_graph import build_fresh
from .havok_stage6_codec import MeshReader
from .havok_editor_graph import ref
from .havok_stage10_dynamic import GrowingTagfile
from .havok_tag0_compact import all_item_references, reference_sites
from .havok_graph_build import _fields, _copy, _set, _new


def _resource_ids(reader):
    root = reader.read(1)[0]
    variants = reader.read(ref(root, 'namedVariants'))
    if len(variants) != 1:
        raise ValueError('Active helper currently requires one NamedVariant module')
    container = reader.read(ref(variants[0], 'variant'))[0]
    handles = reader.read(ref(container, 'resourceHandles'))
    expected = ['hknpPhysicsSystemData', 'HKBodyFlagsData',
                'hknpPhysicsSystemData', 'hkndDestructionSystemData',
                'hkndIntegrationUtil::MeshInfo']
    if len(handles) != len(expected):
        raise ValueError('Unexpected active destruction resource count')
    ids = [ref(reader.read(h['item_ref'])[0], 'variant') for h in handles]
    if [reader.item(i)['type'] for i in ids] != expected:
        raise ValueError('Unexpected resource handle types; refuse unsafe edit')
    return ids


def _convex_from_donor(reader):
    for it in reader.items[1:]:
        if it['type'] != 'hkndFracturePiece' or it['count'] < 2:
            continue
        item = reader.read(it['index'])[1]
        piece_shape = ref(item, 'shape')
        if not piece_shape:
            continue
        geom = ref(reader.read(piece_shape)[0], 'physicsShape')
        if geom and reader.item(geom)['type'] == 'hknpConvexShape':
            return geom
    raise ValueError('Fresh shape donor has no convex child')


def _compound_from_donor(reader):
    ids = _resource_ids(reader)
    system = reader.read(ids[0])[0]
    bodies = reader.read(ref(system, 'bodyCinfos'))
    if len(bodies) != 1:
        raise ValueError('Fresh shape donor ordinary collision Body count != 1')
    shape = ref(bodies[0], 'shape')
    if not shape or reader.item(shape)['type'] != 'hknpCompoundShape':
        raise ValueError('Fresh shape donor has no root compound')
    return shape


def _clone_typed_graph(source, writer, source_root):
    # Clone the reachable typed ITEM closure; rewrite all native reference IDs.
    graph, _ = all_item_references(source)
    ids = {source_root}
    queue = [source_root]
    for original in queue:
        for _, _, dest in graph.get(original, []):
            if dest not in ids:
                ids.add(dest)
                queue.append(dest)
    order = sorted(ids)
    mapping = {old: len(writer.rd.items) + len(writer.added_items) + n
               for n, old in enumerate(order)}
    for old in order:
        item = source.item(old)
        length = item['stride_bytes'] * item['count']
        off = item['data_offset_absolute']
        content = bytearray(source.b[off:off + length])
        sites = reference_sites(source.types[item['type_index']], source.types)
        for i in range(item['count']):
            for site in sites:
                at = i * item['stride_bytes'] + site
                target = struct.unpack_from('<I', content, at)[0]
                if target:
                    struct.pack_into('<I', content, at, mapping[target])
        new_id = writer.append_item(item['type_index'], bytes(content),
                                    item['count'], item['flags'])
        if new_id != mapping[old]:
            raise ValueError('Cloned ITEM IDs do not match generated references')
    return mapping[source_root], len(order)


def _parts(points):
    values = list(points)
    if not values:
        raise ValueError('Auxiliary Body needs convex points')
    # Single shape [[x,y,z],...] or compound [[[x,y,z],...],...].
    single = len(values[0]) == 3 and all(isinstance(x, (int,float)) for x in values[0])
    result = [values] if single else values
    if not 1 <= len(result) <= 16:
        raise ValueError('Auxiliary Body supports 1..16 convex hulls')
    out = []
    for hull in result:
        vertices = [tuple(float(x) for x in v) for v in hull]
        if len(vertices) < 4 or any(len(v) != 3 for v in vertices):
            raise ValueError('Every auxiliary convex hull needs >=4 XYZ vertices')
        if any(not math.isfinite(x) for v in vertices for x in v):
            raise ValueError('Auxiliary convex hull contains NaN or infinity')
        out.append(vertices)
    return out


def add_active_helper(raw, points, *, motion_type=0,
                      linear_velocity=(0.0, 0.0, 0.0), angular_velocity=(0.0, 0.0, 0.0)):
    """Return (new TAG0 bytes, audit) with one native helper in ACTIVE system.

    `points` are already expressed in Havok root coordinates (Y-up).
    `linear_velocity` is also Havok XYZ, NOT Blender Z-up, and is only
    meaningful for Keyframed motion.  The native Body name d_stone is kept
    deliberately fixed because a custom Body name was rejected by WoT.
    """
    hulls = _parts(points)
    mt = int(motion_type)
    if mt not in (0, 1):
        raise ValueError('Only native Static (0) and Keyframed (1) are supported')
    vel = tuple(float(x) for x in linear_velocity)
    spin = tuple(float(x) for x in angular_velocity)
    if len(spin)!=3 or any(not math.isfinite(x) for x in spin):
        raise ValueError('Invalid angular velocity for keyframed helper')
    if mt==0 and any(abs(x)>0 for x in spin):
        raise ValueError('Static helper cannot rotate')
    if len(vel) != 3 or any(not math.isfinite(x) for x in vel):
        raise ValueError('Invalid helper Havok XYZ velocity')
    if mt == 0 and any(abs(x) > 0 for x in vel):
        raise ValueError('A static helper cannot have nonzero velocity')
    reader = MeshReader(raw)
    ordinary0, flags_id, ordinary1, destruction_id, _ = _resource_ids(reader)
    active_sys = reader.read(destruction_id)[0]
    # The fourth handle is a destruction-resource graph. The active hknp
    # PhysicsSystemData lives inside its physicsData/systemDatas, not in an
    # ordinary static collision resource. This is the game-verified path.
    physics_id = ref(active_sys, 'physicsData')
    phys = reader.read(physics_id)[0]
    system_handles = reader.read(ref(phys, 'systemDatas'))
    if len(system_handles) != 1:
        raise ValueError('Expected one active PhysicsSystemData inside destruction module')
    active_id = system_handles[0]['item_ref']
    if reader.item(active_id)['type'] != 'hknpPhysicsSystemData':
        raise ValueError('Destruction system does not contain hknpPhysicsSystemData')
    dyn_sys = reader.read(active_id)[0]
    dyn_ref = ref(dyn_sys, 'bodyCinfos')
    dynamic = reader.read(dyn_ref)
    if len(dynamic) != 1 or dynamic[0]['motionType'] != 2:
        raise ValueError('Active helper path requires exactly one Dynamic main Body')
    if mt == 1 and (not ref(dyn_sys, 'motionProperties') or
                     not reader.read(ref(dyn_sys, 'motionProperties'))):
        raise ValueError('Keyframed helper requires an active motionProperties profile')
    ordinary_ref = ref(reader.read(ordinary1)[0], 'bodyCinfos')
    ordinary = reader.read(ordinary_ref)
    if len(ordinary) != 1 or ordinary[0]['motionType'] != 0:
        raise ValueError('Unmodified ordinary static Body donor is required')
    if reader.item(ordinary_ref)['type'] != reader.item(dyn_ref)['type'] or \
       reader.item(dyn_ref)['stride_bytes'] != 160:
        raise ValueError('Unexpected native ExtendedBodyCinfo layout')

    # Build genuinely new convex geometry; only the known WoT TYPE schema is
    # used as the donor (no imported collision ITEM is reused).
    donor_parts = [dict(name='ARES_Aux_%d' % i, points=p,
                        bone_index=i, bone_name='b%d_BlendBone' % i)
                   for i, p in enumerate(hulls)]
    donor_raw, _ = build_fresh(donor_parts,
                               name='ARES_Auxiliary_Donor', mass=1.0)
    donor = MeshReader(donor_raw)
    if donor_raw[donor.sections['TYPE']['header_offset']:donor.sections['TYPE']['end_offset']] != \
       raw[reader.sections['TYPE']['header_offset']:reader.sections['TYPE']['end_offset']]:
        raise ValueError('Auxiliary convex donor has a different Havok TYPE schema')
    writer = GrowingTagfile(raw)
    native_shape, closure_count = _clone_typed_graph(
        donor, writer, (_convex_from_donor(donor) if len(hulls) == 1
                        else _compound_from_donor(donor)))
    label = b'd_stone\0'  # Confirmed native WoT auxiliary name.
    char_id = next((it['index'] for it in reader.items
                    if it['type'] == 'char' and it['stride_bytes'] == 1), None)
    if char_id is None:
        raise ValueError('Native schema has no char storage for helper name')
    name_id = _new(writer, char_id, label, len(label))

    # Copy a canonical native static BodyCinfo. The original game-confirmed
    # files have it BOTH as Static in ordinary system 2, AND as Static or
    # Keyframed in the active destruction system. No extra BodyFlags entry.
    row = bytearray(_copy(reader, ordinary_ref))
    fields = _fields(reader, ordinary_ref)
    _set(row, fields, 'shape', 'I', native_shape)
    _set(row, fields, 'name', 'I', name_id)
    _set(row, fields, 'collisionFilterInfo', 'I', 0)
    _set(row, fields, 'qualityId', 'B', 255)
    _set(row, fields, 'position', '4f', 0.0, 0.0, 0.0, 1.0)
    _set(row, fields, 'orientation', '4f', 0.0, 0.0, 0.0, 1.0)
    static_data = reader.item(ordinary_ref)
    ordinary_old = reader.b[static_data['data_offset_absolute']:
                            static_data['data_offset_absolute']+static_data['stride_bytes']]
    writer.relocate(ordinary_ref, ordinary_old + row, 2)
    active_row = bytearray(row)
    _set(active_row, fields, 'motionType', 'B', mt)
    _set(active_row, fields, 'mass', 'f', 1.0 if mt == 1 else -1.0)
    _set(active_row, fields, 'motionPropertiesId', 'H', 0 if mt == 1 else 65535)
    _set(active_row, fields, 'linearVelocity', '4f', vel[0], vel[1], vel[2], 0.0)
    _set(active_row, fields, 'angularVelocity', '4f', spin[0], spin[1], spin[2], 0.0)
    active_data = reader.item(dyn_ref)
    old = reader.b[active_data['data_offset_absolute']:
                   active_data['data_offset_absolute']+active_data['stride_bytes']]
    writer.relocate(dyn_ref, old + active_row, 2)
    output = writer.produce()

    check = MeshReader(output)
    all_item_references(check)
    sys = check.read(active_id)[0]
    body_check = check.read(ref(sys, 'bodyCinfos'))
    if len(body_check) != 2 or body_check[0] != dynamic[0]:
        raise ValueError('Active destruction Body was altered unexpectedly')
    helper = body_check[1]
    if helper['motionType'] != mt or any(abs(a-b)>1e-5 for a,b in zip(helper['linearVelocity'][:3],vel)) or any(abs(a-b)>1e-5 for a,b in zip(helper['angularVelocity'][:3],spin)):
        raise ValueError('Helper motion failed native roundtrip')
    if helper['qualityId'] != 255 or helper['collisionFilterInfo'] != 0:
        raise ValueError('Helper collision flags failed native roundtrip')
    helper_shape = ref(helper, 'shape')
    expected_shape = 'hknpConvexShape' if len(hulls) == 1 else 'hknpCompoundShape'
    if check.item(helper_shape)['type'] != expected_shape:
        raise ValueError('Helper collision shape graph failed native roundtrip')
    for idx in (ordinary0, flags_id):
        if check.read(idx) != reader.read(idx):
            raise ValueError('First ordinary collision / BodyFlags was modified')
    second_sys = check.read(ordinary1)[0]
    second_bodies = check.read(ref(second_sys, 'bodyCinfos'))
    if len(second_bodies) != 2 or second_bodies[0] != ordinary[0]:
        raise ValueError('Second ordinary system lost its original Static Body')
    if second_bodies[1]['motionType'] != 0 or \
       ref(second_bodies[1], 'shape') != helper_shape or \
       ref(second_bodies[1], 'name') != ref(helper, 'name'):
        raise ValueError('Second ordinary native Static helper mismatch')
    return output, dict(active_body_count=2,
                        auxiliary_native_name='d_stone',
                        auxiliary_motion_type=mt,
                        auxiliary_velocity_havok=list(vel),
                        auxiliary_angular_velocity_havok=list(spin),
                        auxiliary_convex_count=len(hulls),
                        auxiliary_shape_type=expected_shape,
                        cloned_geometry_items=closure_count,
                        body_flags_untouched=True,
                        ordinary_body_counts=[1, 2],
                        active_body_count_including_helper=2,
                        first_ordinary_and_bodyflags_untouched=True,
                        structural_validation='PASS',
                        runtime_reference='WoT game-confirmed Static and Keyframed 2-hull active Body; newly authored geometry not yet game-tested')
