"""Semantic motion/material profiles and drag records; no source DATA needed.
No inferred solver tuning or drag coefficients. The profile values are explicit
physical inputs. Motion/material ordinals are compiler-owned, not UI values.
"""
import math, struct
from collections.abc import Mapping
import numpy as np
from .native_mesh_model import Builder


def row_values(model, ref, index=0):
    """Decode reflected scalar leaves to authoring values (not raw buffers)."""
    r=model['records'][ref]
    if not 0<=index<r['count']:raise ValueError('Invalid record row')
    out={}
    for (off,w,k,p,sub),col in zip(model['layouts'][r['type']],r['columns']):
        if col is None:continue
        v=col[index]
        if k=='float_bits':
            if w==4:v=struct.unpack('<f',struct.pack('<I',v))[0]
            elif w==2 and model['types'][sub]['name'] in ('hkHalf','hkHalf16'):v=struct.unpack('<f',struct.pack('<I',v<<16))[0]
            else:raise ValueError('Unsupported authoring float')
        out[p]=v
    return out


def profile_row(model,type_name,profile):
    """Validate all reflected fields, including representable integer ranges.
    Values are explicit, no silent clamping or defaulting of unknown properties.
    """
    b=Builder(model);b.m=model;t=type_name if isinstance(type_name,int) else b.type(type_name);fields=b.fields(t);type_name=model['types'][t]['name']
    if not isinstance(profile,Mapping) or set(profile)!={p for _,_,k,p,_ in fields if k!='unreflected'}:raise ValueError('Incomplete/excess '+type_name+' profile')
    for _,w,k,p,sub in fields:
        if k=='unreflected':continue
        v=profile[p]
        if k=='float_bits':
            if isinstance(v,bool) or not isinstance(v,(int,float,np.integer,np.floating)) or not math.isfinite(v):raise ValueError('Invalid float '+p)
            try:struct.pack('<f',v)
            except (OverflowError,struct.error) as e:raise ValueError('Float overflow '+p) from e
        else:
            if not isinstance(v,(int,np.integer)):raise ValueError('Integer required '+p)
            signed=k=='int' and bool(model['types'][sub]['resolved_format']&512)
            lo,hi=(-(1<<(w*8-1)),1<<(w*8-1)) if signed else (0,1<<(w*8))
            if not lo<=v<hi:raise ValueError('Integer overflow '+p)
            if k.endswith('_ref') and v and v not in model['records']:raise ValueError('Dangling reference '+p)
    return dict(profile)


def bind_profiles(model,bodies,materials,motions):
    """Maps logical profile IDs to current array ordinals. Ordered mappings
    retain distinct profiles (including equal or exclusive ones). No dedup.
    None means null motion ID, not a guessed default.
    """
    if not isinstance(materials,Mapping) or not isinstance(motions,Mapping):raise ValueError('Named profile mappings required')
    if not materials or len(materials)>65535 or len(motions)>65535:raise ValueError('Profile count out of range')
    if None in materials or None in motions:raise ValueError('None reserved for missing motion')
    mats=[profile_row(model,'hknpMaterial',r) for r in materials.values()];mots=[profile_row(model,'hknpMotionProperties',r) for r in motions.values()]
    ma={k:i for i,k in enumerate(materials)};mo={k:i for i,k in enumerate(motions)}
    result=[]
    for x in bodies:
        if 'materialId' in x or 'motionPropertiesId' in x:raise ValueError('Use semantic IDs only')
        if x.get('material') not in ma or (x.get('motion') is not None and x['motion'] not in mo):raise ValueError('Missing profile ID')
        row={k:v for k,v in x.items() if k not in ('material','motion')};row['materialId']=ma[x['material']];row['motionPropertiesId']=65535 if x.get('motion') is None else mo[x['motion']];result.append(row)
    return result,mats,mots


def drag_row(profile):
    if set(profile)!={'centerAndOffset','angularEffectsAndArea','armUVs'}:raise ValueError('Complete drag profile required')
    row={'$.propertyKey':61460}
    for k,shape in [('centerAndOffset',(3,4)),('angularEffectsAndArea',(6,4)),('armUVs',(12,))]:
        a=np.asarray(profile[k],dtype=float)
        if a.shape!=shape or not np.isfinite(a).all():raise ValueError('Invalid drag '+k)
        for ix in np.ndindex(a.shape):row['$.dragProperties.'+k+''.join('[%d]'%i for i in ix)]=float(a[ix])
    return row


def append_drag(model,profile):
    b=Builder(model);b.m=model;row=profile_row(model,'hknpRefDragProperties',drag_row(profile));return b.add(b.type('hknpRefDragProperties'),[row],16)


def attach_body_drag(model,body_array,index,drag):
    """Explicit association; the same drag record may serve multiple bodies."""
    b=Builder(model);b.m=model;r=model['records'][body_array]
    if model['types'][r['type']]['name']!='hknpPhysicsSystemData::ExtendedBodyCinfo' or not 0<=index<r['count']:raise ValueError('Not a Body row')
    if drag and (drag not in model['records'] or model['types'][model['records'][drag]['type']]['name']!='hknpRefDragProperties' or model['records'][drag]['count']!=1):raise ValueError('Invalid drag target')
    j=next(j for j,f in enumerate(b.fields(r['type'])) if f[3]=='$.dragProperties');r['columns'][j][index]=drag
