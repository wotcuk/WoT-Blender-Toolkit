# SPDX-License-Identifier: MIT
"""Independent, conservative hknpMaterial array growth + whole-body binding.

Extends an existing Havok material ITEM array by cloning an existing element;
reassigns an existing bodyCinfo.materialId to the appended element.  Nothing
about per-primitive material tagging is inferred: this operates on WHOLE bodies.
No proprietary Havok SDK code is used.
"""
from collections import defaultdict
from .havok_stage6_codec import MeshReader, FormatError
from .havok_stage10_dynamic import GrowingTagfile
from .havok_full_graph import read_layout, fields_for_element, encode_value
from .havok_native_materials import map_collision_materials
from .havok_native_bodies import map_collision_bodies


def require(test, why):
    if not test:raise FormatError(why)


def append_native_materials(blob, specs):
    """Specs: material_item,base_element,body_item,body_element,values.

    Return new bytes, verification manifest.  No file writes performed here.
    Original ITEM IDs and TYPE bytes preserved. Bodies pointing to the same
    old material ITEM can use newly appended materialId values. The caller
    must explicitly assign this for a whole physics body in Blender.
    """
    if not specs:return blob,[]
    reader=MeshReader(blob)
    layout=read_layout(blob)
    writer=GrowingTagfile(blob)
    buckets=defaultdict(list)
    body_edits={}
    report=[]
    for row in specs:
        mi=int(row['material_item']);be=int(row['base_element']);bi=int(row['body_item']);ei=int(row['body_element'])
        mat=reader.item(mi);body=reader.item(bi)
        require(mat['type']=='hknpMaterial' and mat['count']>0,'Source must be an existing hknpMaterial ITEM')
        require(body['type']=='hknpPhysicsSystemData::ExtendedBodyCinfo','Target must be ExtendedBodyCinfo')
        require(0<=be<mat['count'] and 0<=ei<body['count'],'Material or body index out of range')
        require((bi,ei) not in body_edits,'Two new materials requested for one Havok body')
        # Verify body currently resolves to this physical material array.
        belongs=False
        binds=map_collision_bodies(blob)['bindings']
        mats=map_collision_materials(blob)['bindings']
        for data_item,binding in binds.items():
            if tuple(binding[:2])==(bi,ei) and mats.get(data_item,(None,))[0]==mi:
                belongs=True;break
        require(belongs,'Body/material relationship not proven for target ITEM')
        body_edits[(bi,ei)]=mi
        buckets[mi].append((be,bi,ei,row.get('values',{}),str(row.get('name','New Havok Material'))))
    new_body_indices={}
    for mi,group in buckets.items():
        mat=reader.item(mi)
        stride=mat['stride_bytes'];count=mat['count'];base=mat['data_offset_absolute']
        require(isinstance(stride,int) and 0<stride<=4096,'Material element stride unknown')
        require(count+len(group)<=65535,'Too many materials for 16-bit materialId')
        raw=bytearray(blob[base:base+stride*count])
        require(len(raw)==stride*count,'Source material bytes truncated')
        for j,(be,bi,ei,vals,name) in enumerate(group):
            new_index=count+j
            record=bytearray(raw[be*stride:(be+1)*stride])
            fields={f['path']:f for f in fields_for_element(layout,mi,be)}
            for key,value in vals.items():
                desc=fields.get(key)
                require(desc is not None and desc['editable'], 'Noneditable material field '+key)
                change=encode_value(desc,value)
                relative=desc['offset']-(base+be*stride)
                require(0<=relative and relative+len(change)<=stride,'Material scalar outside element')
                record[relative:relative+len(change)]=change
            raw.extend(record)
            new_body_indices[(bi,ei)]=(mi,new_index)
            report.append({'name':name,'material_item':mi,'new_material_id':new_index,
                           'body_item':bi,'body_element':ei})
        writer.relocate(mi,bytes(raw),count+len(group))
    for (bi,ei),(mi,mid) in new_body_indices.items():
        desc=next((f for f in fields_for_element(layout,bi,ei) if f['path']=='materialId'),None)
        require(desc is not None and desc['editable'] and desc['kind']=='int' and desc['size'] in (2,4),
                'Cannot locate writable body.materialId')
        writer.modify(desc['offset'],encode_value(desc,mid),'Body %d[%d].materialId'%(bi,ei))
    out=writer.produce()
    verify=MeshReader(out)
    resolved=map_collision_materials(out)['bindings']
    bodies=map_collision_bodies(out)['bindings']
    for (bi,ei),(mi,mid) in new_body_indices.items():
        require(verify.item(mi)['count']>mid, 'New material out of ITEM array')
        element=verify.read(bi)[ei]
        require(element.get('materialId')==mid,'Body materialId not updated')
        targets=[data for data,body in bodies.items() if tuple(body[:2])==(bi,ei)]
        require(targets,'No mesh linked to edited body after relocation')
        for data in targets:
            require(resolved.get(data)==(mi,mid),'Havok material binding disappeared after update')
    return out,report
