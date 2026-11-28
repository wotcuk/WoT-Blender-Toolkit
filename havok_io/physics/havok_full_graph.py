# SPDX-License-Identifier: MIT
"""Independent, reflection-driven WoT 2020.2 ITEM graph inspector/editor.

Implements conservative, fixed-width *semantic scalar* edits of known physics
records. Non-scalar/unknown data and pointer graph remain byte-for-byte intact.
Only indices and existing type members from the file are used, never C++ SDK code.
Does not create Havok objects, change pointers, or adjust physics caches.
"""
from __future__ import annotations
import hashlib
import math
import struct
from . import wot_havok_scanner as hv
class GraphError(ValueError):
    pass

# These are records with independently meaningful scalar properties. Other
# ITEM records are imported as read-only placeholders, not discarded.
EDITABLE_TYPES={
    'hknpMaterial',
    'hknpMotionProperties',
    'hknpPhysicsSystemData::ExtendedBodyCinfo',
    'hknpShapeMassProperties',
    'hknpDestructionShapeProperties',
    'hknpBoxShape',
    'hknpSphereShape',
    'hknpCapsuleShape',
    'hknpConvexShape',
    'hknpTriangleShape',
}
# Fields that control memory interpretation, collision tree references or
# immutable shape identity must not be changed by a generic scalar editor.
STRUCTURAL_FIELDS={
    'type','dispatchType','numShapeKeyBits','shapeTagCodecInfo',
    'numTriangles','numConvexShapes','numPrimitiveKeys','numBits',
    'firstPrimitiveIndex','firstPackedVertexIndex','firstSharedVertexIndex',
    'numPackedVertices','numSharedVertices','numPrimitives','firstDataRunIndex',
    'numDataRuns','page','flags', 'shape','properties','hull',
}

def read_layout(blob):
    sections=hv.get_sections(blob)
    smap={s['tag']:s for s in sections}
    types,_=hv.parse_types(blob,smap)
    items=hv.parse_items(blob,smap,types)
    ds=smap['DATA']
    return {'types':types,'items':items, 'data_start':ds['payload_offset'],
            'data_end':ds['end_offset'], 'sha256':hashlib.sha256(blob).hexdigest()}


def _kind(t):return t.get('resolved_format',0)&31

def _leaf_desc(t,types,offset,path,depth,base,seen):
    """Yield scalar leaf descriptors without traversing pointer targets."""
    if depth>8:return
    size=t.get('resolved_size');fmt=t.get('resolved_format',0);kind=fmt&31
    if not isinstance(size,int) or size<=0 or size>65536 or offset<base[0] or offset+size>base[1]:return
    nm=t.get('name','')
    if nm=='hkHalf16' and size==2:
        yield {'path':path,'offset':offset,'kind':'half16','size':2};return
    if nm in ('hkUFloat8','hkPackedVector3'):
        return
    if kind==2 and size==1:
        yield {'path':path,'offset':offset,'kind':'bool','size':1};return
    if kind==4 and size in (1,2,4,8):
        yield {'path':path,'offset':offset,'kind':'int','size':size,'signed':bool(fmt&0x200)};return
    if kind==5 and size in (4,8):
        yield {'path':path,'offset':offset,'kind':'float','size':size};return
    if kind==7:
        for m in hv.all_members(t,types):
            i=m['type_index'];rel=m['offset']
            if not 0<i<len(types):continue
            sub=types[i];s=sub.get('resolved_size')
            if not isinstance(s,int) or rel<0 or rel+s>size:continue
            key=m['name']
            # Malformed/reflected union: ensure unique name by offset.
            subpath=path+'.'+key if path else key
            yield from _leaf_desc(sub,types,offset+rel,subpath,depth+1,base,seen)
    # Havok fixed-size tuple/vector, not dynamic hkArray/hkRelArray.
    elif kind in (8,9) and (kind==9 or (fmt&0x20)):
        sub_id=hv.effective(t,'subtype',types,None)
        cnt=fmt>>8
        if isinstance(sub_id,int) and 0<sub_id<len(types) and 0<cnt<=32:
            sub=types[sub_id];stride=sub.get('resolved_size')
            if isinstance(stride,int) and stride>0 and stride*cnt<=size:
                for j in range(cnt):
                    yield from _leaf_desc(sub,types,offset+j*stride,path+'[%d]'%j,depth+1,base,seen)


def fields_for_element(layout,item_index,element):
    items=layout['items'];types=layout['types']
    if not 0<item_index<len(items):raise GraphError('Unknown ITEM index %r'%item_index)
    it=items[item_index]
    if not 0<=element<it['count']:raise GraphError('ITEM element outside array')
    stride=it['stride_bytes']
    if not it['estimated_within_DATA'] or not isinstance(stride,int) or stride<=0:
        return []
    start=it['data_offset_absolute']+element*stride
    if start<layout['data_start'] or start+stride>layout['data_end']:
        raise GraphError('ITEM data region outside DATA payload')
    t=types[it['type_index']]
    fields=list(_leaf_desc(t,types,start,'',0,(start,start+stride),set()))
    seen=set();result=[]
    for f in fields:
        path=f['path'] or '$value'
        if path in seen:continue
        seen.add(path)
        editable=(t['name'] in EDITABLE_TYPES and
                  not any(part in STRUCTURAL_FIELDS for part in path.replace('[','.[').split('.')))
        # Large geometry blobs, bitfields and unnamed arrays remain read-only.
        result.append({**f,'path':path,'editable':editable})
    return result


def _read_value(blob,f):
    off=f['offset'];n=f['size'];k=f['kind'];b=blob[off:off+n]
    if k=='bool':return bool(b[0])
    if k=='int':return int.from_bytes(b,'little',signed=f.get('signed',False))
    if k=='float':
        x=struct.unpack('<f' if n==4 else '<d',b)[0]
        return x if math.isfinite(x) else None
    if k=='half16':
        x=struct.unpack('<f',struct.pack('<I',int.from_bytes(b,'little')<<16))[0]
        return x if math.isfinite(x) else None
    return None


def read_element(blob,item_index,element,layout=None,include_readonly=True):
    if layout is None:layout=read_layout(blob)
    fields=fields_for_element(layout,item_index,element)
    return [{**f,'value':_read_value(blob,f)} for f in fields
            if include_readonly or f['editable']]


def encode_value(f,value):
    k=f['kind'];n=f['size']
    if k=='bool':
        if type(value) is not bool:raise GraphError('Expected boolean')
        return bytes([int(value)])
    if k=='int':
        if isinstance(value,bool):raise GraphError('Expected integer')
        try:v=int(value,0) if isinstance(value,str) else int(value)
        except (ValueError,TypeError,OverflowError):raise GraphError('Invalid integer')
        if isinstance(value,float) and value!=v:raise GraphError('Nonintegral integer value')
        try:return v.to_bytes(n,'little',signed=f.get('signed',False))
        except OverflowError:raise GraphError('Integer out of %d-byte range'%n)
    if k in ('float','half16'):
        try:v=float(value)
        except (ValueError,TypeError,OverflowError):raise GraphError('Invalid float')
        if not math.isfinite(v):raise GraphError('Float must be finite')
        if k=='half16':
            try:b=struct.pack('<f',v)
            except OverflowError:raise GraphError('Float32 range exceeded')
            # 16 high bits of float32, explicitly truncated by this Havok variant.
            return b[2:4]
        try:return struct.pack('<f' if n==4 else '<d',v)
        except OverflowError:raise GraphError('Float width exceeded')
    raise GraphError('Unsupported type for writing')


def patch_scalars(blob,edits):
    """Apply [{'item':1,'element':0,'path':'mass', 'value':15.0},...].

    Fail atomically: all edits resolve in the *current* output binary so edits
    can follow resized DATA/ITEM. Unknown fields and dynamic memory fields are
    never guessed, no file changes on failure.
    """
    layout=read_layout(blob);updates={};report=[]
    for e in edits:
        item=int(e['item']);element=int(e.get('element',0));path=str(e['path'])
        desc=next((f for f in fields_for_element(layout,item,element) if f['path']==path),None)
        if desc is None:raise GraphError('Unknown scalar %s ITEM %d[%d]'%(path,item,element))
        if not desc['editable']:
            raise GraphError('Field is not safe for generic editing: ITEM %d %s'%(item,path))
        new=encode_value(desc,e['value']);off=desc['offset']
        old=blob[off:off+len(new)]
        if off in updates and updates[off]!=new:raise GraphError('Conflicting scalar edits at offset %d'%off)
        updates[off]=new
        if new!=old:
            report.append({'item':item,'element':element,'path':path,'old':old.hex(),'new':new.hex(),'offset':off})
    output=bytearray(blob)
    for off,new in updates.items():output[off:off+len(new)]=new
    result=bytes(output)
    after=read_layout(result)
    if len(after['items'])!=len(layout['items']) or len(result)!=len(blob):
        raise GraphError('Scalar patch altered file structure')
    for i in range(len(after['items'])):
        if after['items'][i]['data_offset_relative']!=layout['items'][i]['data_offset_relative']:
            raise GraphError('ITEM offsets changed unexpectedly')
    return result,{'scalar_edits':len(report),'changes':report}


def catalog(blob):
    layout=read_layout(blob)
    out=[]
    for it in layout['items'][1:]:
        if it['count']==0:continue
        if not it['estimated_within_DATA']:continue
        out.append({'item':it['index'],'type':it['type'],'count':it['count'],
                    'flags':it['flags'],'size_bytes':it['estimated_bytes'],
                    'editable_type':it['type'] in EDITABLE_TYPES})
    return {'sha256':layout['sha256'],'count':len(out),
            'all_items':len(layout['items'])-1,
            'editable_items':sum(x['editable_type'] for x in out),'items':out}
