"""Compile shape-local mass cache for a dynamic Body without mutating shared Shapes.
Native massDistribution stays null: no supported reflected nonnull target is known.
Mass policy (density, override and inertia multiplier) is explicit, not inferred.
"""
import copy, math, struct
import numpy as np
from .native_mesh_model import Builder
from .havok_io.havok_mass_compiler import pack_mass


def with_mass_cache(model, shape, properties, *, inertia_multiplier=1.0):
    b=Builder(model);b.m=model;rec=model['records'][shape];tid=rec['type']
    if rec['count']!=1:raise ValueError('Expected one Shape')
    if not math.isfinite(inertia_multiplier) or inertia_multiplier<=0:raise ValueError('Positive inertia multiplier required')
    for k in ('mass','volume'):
        if not math.isfinite(properties[k]) or properties[k]<=0:raise ValueError('Positive finite '+k+' required')
    raw=pack_mass(properties,inertia_multiplier=inertia_multiplier)
    idx=next(i for i,f in enumerate(b.fields(tid)) if f[3]=='$.properties.properties')
    arr=rec['columns'][idx][0];keep=[]
    if arr:
        ar=model['records'][arr];fields=b.fields(ar['type'])
        if [f[3] for f in fields]!=['$.object']:raise ValueError('Unsupported Shape property array')
        for target in ar['columns'][0]:
            if not target:raise ValueError('Null Shape property')
            r=model['records'][target];t=model['types'][r['type']]['name']
            if t!='hknpShapeMassProperties':keep.append({'$.object':target})
    # All existing non-mass properties and child references are retained.
    mt=b.type('hknpShapeMassProperties');row={'$.propertyKey':61696};prefix='$.compressedMassProperties.'
    for off,w,k,path,sub in b.fields(mt):
        if not path.startswith(prefix):continue
        chunk=raw[off-8:off-8+w]
        row[path]=struct.unpack('<f',chunk)[0] if k=='float_bits' else int.from_bytes(chunk,'little',signed=bool(model['types'][sub]['resolved_format']&512))
    mid=b.add(mt,[row],16);keep.append({'$.object':mid});prop=b.array(tid,'$.properties.properties',keep)
    clone=copy.deepcopy(rec);clone['columns'][idx]=[prop];new=len(model['records'])+1
    model['records'][new]=clone;model['order'].append(new)
    return new,mid,raw
