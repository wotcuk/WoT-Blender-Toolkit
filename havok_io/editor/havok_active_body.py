"""Exported-game Body selection for WoT Havok 2020.2 Destruction root 0.

This module has no Blender dependency. It changes only one reflected
hkndBodyCinfo.rigidBodyIndex (the root verified in the K1/K2 game tests).
It does not change the other Destruction roots or visual/animation assets.
"""
import struct
from .havok_stage6_codec import MeshReader
from .havok_destruction_compound_export import _locate_destruction_root
from .havok_graph_build import _fields
from .havok_editor_graph import ref

ROOT_INDEX = 0


def current_body(raw, root_index=ROOT_INDEX):
    """Return (native body ITEM, native Body element, root ITEM)."""
    reader = MeshReader(raw)
    root_item, ri, body_item, element, _system = _locate_destruction_root(reader, root_index)
    return body_item, element, root_item


def bind_existing_body(raw, body_item, body_element, root_index=ROOT_INDEX):
    """Switch one existing hknd root to a compatible native Dynamic Body.

    Never interpret Blender list order or ITEM IDs as native Body indices.
    Changes only the root's one fixed-width int32 reference, and verifies it
    after a full reparse. No automatic choice if the source is ambiguous.
    """
    reader = MeshReader(raw)
    root_item, ri, native_body_item, previous, system_item = _locate_destruction_root(reader, int(root_index))
    if type(body_item) is not int or type(body_element) is not int:
        raise ValueError('Game Body must have a native ITEM and element index')
    if body_item != native_body_item:
        raise ValueError('Selected Body is in a different Physics System from Destruction root %d' % root_index)
    bodies = reader.read(native_body_item)
    if not (0 <= body_element < len(bodies)):
        raise ValueError('Selected Body native index is outside the Physics System')
    body = bodies[body_element]
    if body.get('motionType') != 2 or float(body.get('mass', -1)) <= 0:
        raise ValueError('Game Body must be Dynamic with positive mass')
    motion = ref(reader.read(system_item)[0], 'motionProperties')
    mp = body.get('motionPropertiesId', 65535)
    if not motion or type(mp) is not int or not (0 <= mp < reader.item(motion)['count']):
        raise ValueError('Game Body needs a valid native Motion Profile')
    root = reader.item(root_item)
    if root['type'] != 'hkndBodyCinfo':
        raise ValueError('Expected hkndBodyCinfo root layout')
    field_offset = _fields(reader, root_item)['rigidBodyIndex']
    if root['stride_bytes'] <= field_offset or field_offset + 4 > root['stride_bytes']:
        raise ValueError('Unexpected rigidBodyIndex layout')
    offset = root['data_offset_absolute'] + ri * root['stride_bytes'] + field_offset
    if struct.unpack_from('<i', raw, offset)[0] != previous:
        raise ValueError('Current native root index does not match parser')
    out = bytearray(raw)
    struct.pack_into('<i', out, offset, body_element)
    result = bytes(out)
    verify = MeshReader(result)
    if verify.read(root_item)[ri]['rigidBodyIndex'] != body_element:
        raise ValueError('Game Body selection failed native roundtrip')
    if len(result) != len(raw) or len(verify.read(native_body_item)) != len(bodies):
        raise ValueError('Game Body selection modified the graph structure')
    return result, {
        'root_index': root_index, 'root_item': root_item,
        'body_item': native_body_item, 'body_index': body_element,
        'previous_body_index': previous, 'changed': body_element != previous,
    }
