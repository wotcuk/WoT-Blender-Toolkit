# SPDX-License-Identifier: MIT
"""Fresh 2020.2 static collision/physics TAG0 writer.

No game file loaded at export time. We reuse the Fresh convex/compound
builder's structural output and discard all unreachable fracture records.
Output is structurally verified, not yet game-runtime validated.
"""
from .havok_fresh_graph import build_fresh, _bf16, _valid_parameters
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import GrowingTagfile
from .havok_tag0_compact import repack
from .havok_editor_graph import ref
from .havok_graph_build import _fields
import struct


def build_static(parts, *, name='ARES_Static', mass=10., edges=None, compact=True,
                 linear_velocity=(0.,0.,0.), angular_velocity=(0.,0.,0.),
                 motion=None, material=None, destruction_materials=None):
    if edges:
        raise ValueError('Static-only TAG0 cannot contain fracture connections')
    if motion:
        raise ValueError('Static-only TAG0 cannot contain dynamic Motion parameters')
    if any(x is not None for x in (destruction_materials or [])):
        raise ValueError('Static-only TAG0 cannot contain Destruction materials')
    # Geometry is created from input vertices, not from an existing file.
    # Fresh graph currently allocates an ephemeral destructible root. Remove
    # the root handles before packing so all destruction ITEMs are unreachable.
    _,contact=_valid_parameters(None,material)
    generated,_=build_fresh(parts,name=name,mass=mass,edges=None,
                            compact=True)
    rd=MeshReader(generated)
    root=rd.read(1)[0]
    variant=rd.read(ref(root,'namedVariants'))[0]
    rc=rd.read(ref(variant,'variant'))[0]
    handles_id=ref(rc,'resourceHandles')
    handle_rows=rd.read(handles_id)
    if len(handle_rows)!=5 or rd.item(handles_id)['stride_bytes']!=4:
        raise ValueError('Unexpected Fresh TAG0 native resource handle layout')
    wr=GrowingTagfile(generated)
    # Static resources have their OWN material tables. The temporary dynamic
    # system's material table will be pruned; never write profile values there.
    for index in (0,2):
        h=rd.read(handle_rows[index]['item_ref'])[0]
        system=rd.read(ref(h,'variant'))[0]
        mat_id=ref(system,'materials')
        material_item=rd.item(mat_id)
        if material_item['type']!='hknpMaterial' or material_item['count']!=1:
            raise ValueError('Unsupported static native hknpMaterial table')
        offsets=_fields(rd,mat_id)
        for key,value in contact.items():
            if key not in offsets:raise ValueError('Missing static Contact field '+key)
            offset=material_item['data_offset_absolute']+offsets[key]
            wr.modify(offset,struct.pack('<H',_bf16(value)),
                      'static %d contact %s'%(index,key))
    handle=rd.item(handles_id)
    prefix=generated[handle['data_offset_absolute']:handle['data_offset_absolute']+12]
    wr.relocate(handles_id,prefix,3)
    interim=wr.produce()
    output,report=repack(interim,physics_only=True)
    verify=MeshReader(output)
    if any(it['type'] in ('hkndDestructionSystemData','hkndIntegrationUtil::MeshInfo')
           for it in verify.items):
        raise ValueError('Static writer retained a destruction/visual binding ITEM')
    report['producer']='ARES fresh static compound; generated convex/compound, no original ITEM reuse'
    report['input_part_count']=len(parts)
    report['static_resource_count']=2
    report['bone_binding_count']=0
    report['contact_fields_written']=sorted(contact)
    report['game_runtime_tested']=False
    return output,report
