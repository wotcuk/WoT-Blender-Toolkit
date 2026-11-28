"""WoT hknd material allocation from named profiles, and atomic native rebinding.
Shape tags are deliberately NOT treated as material IDs. Only dense active
prefix and canonical tail freelists observed in the reference corpus supported.
"""
from collections.abc import Mapping
import copy
from .native_mesh_model import Builder
from .native_motion_model import profile_row, row_values
from .native_fracture_model import append_hierarchy
NIL=0xffffffff

def capacity_for(n):
    if not isinstance(n,int) or not 1<=n<=NIL:raise ValueError('Invalid active material count')
    return max(8,1<<(n-1).bit_length())

def free_row(i,capacity):
    return {'$.density':-1.,'$.destructionRadius':0.,'$.elasticity':0.,'$.breakingStrength':0.,'$.yieldStrength':0.,'$.flags':i+1 if i+1<capacity else NIL,'$.userData':0}

def append_named_library(model,profiles,*,capacity=None):
    if not isinstance(profiles,Mapping) or None in profiles or not profiles:raise ValueError('Named active material profiles required')
    b=Builder(model);b.m=model;t=b.type('hkndMaterialLibrary');et=b.ref_type(t,'$.materials.elements');n=len(profiles)
    capacity=capacity_for(n) if capacity is None else capacity
    if type(capacity)!=int or not n<=capacity<=NIL:raise ValueError('Invalid capacity')
    rows=[profile_row(model,et,r) for r in profiles.values()]
    if any(r['$.density']<0 for r in rows):raise ValueError('Negative active density')
    rows.extend(free_row(i,capacity) for i in range(n,capacity))
    ref=b.add(t,[{'$.materials.elements':b.add(et,rows),'$.materials.firstFree':n if n<capacity else -1,'$.materials.numAllocated':n}],16)
    return ref,{k:i for i,k in enumerate(profiles)}

def bind_parts(parts,material_ids):
    out=[]
    for p in parts:
        if 'materialId' in p or 'material' not in p:raise ValueError('Use logical fracture material ID')
        k=p['material'];q={a:v for a,v in p.items() if a!='material'}
        if k is not None and k not in material_ids:raise ValueError('Unknown fracture material')
        q['materialId']=NIL if k is None else material_ids[k];out.append(q)
    return out

def _col(m,ref,path):
    r=m['records'][ref];return next(c for f,c in zip(m['layouts'][r['type']],r['columns']) if f[3]==path)

def inspect_library(m,ref):
    if m['types'][m['records'][ref]['type']]['name']!='hkndMaterialLibrary' or m['records'][ref]['count']!=1:raise ValueError('Expected one material library')
    a=row_values(m,ref);ar=a['$.materials.elements'];n=a['$.materials.numAllocated'];cap=m['records'][ar]['count']
    if not 0<=n<=cap or a['$.materials.firstFree']!=(n if n<cap else -1):raise ValueError('Unsupported material freelist layout')
    for i in range(n,cap):
        if row_values(m,ar,i)!=free_row(i,cap):raise ValueError('Unsupported free slot payload')
    return ar,n,cap

def reorder_libraries(model,orders):
    """Return a new graph with active material rows permuted; update every
    hierarchy owner of the library. No mutation on error. Float bits preserved.
    Reject conflicting shared arrays rather than silently reassign materials.
    """
    m=copy.deepcopy(model);maps={};array_orders={};piece_updates={}
    # Include unmodified libraries to catch aliases with different owners.
    for ref,r in m['records'].items():
        if m['types'][r['type']]['name']!='hkndMaterialLibrary':continue
        ar,n,cap=inspect_library(m,ref);order=list(orders.get(ref,range(n)))
        if sorted(order)!=list(range(n)):raise ValueError('Expected permutation of active material IDs')
        perm=order+list(range(n,cap));mp={a:i for i,a in enumerate(order)};maps[ref]=mp
        if ar in array_orders and array_orders[ar]!=perm:raise ValueError('Shared material array conflict')
        array_orders[ar]=perm
    if set(orders)-set(maps):raise ValueError('Unknown library')
    for ref,r in m['records'].items():
        if m['types'][r['type']]['name']!='hkndHierarchy':continue
        for j in range(r['count']):
            h=row_values(m,ref,j);li=h['$.mtlLibrary'];pa=h['$.fracturePieces']
            if not pa:continue
            if li not in maps:raise ValueError('Unknown hierarchy material library')
            mp=maps[li];old=_col(m,pa,'$.materialId.value')
            if any(v!=NIL and v not in mp for v in old):raise ValueError('Fracture references inactive material')
            new=[NIL if v==NIL else mp[v] for v in old]
            if pa in piece_updates and piece_updates[pa]!=new:raise ValueError('Shared piece array conflict')
            piece_updates[pa]=new
    for ar,perm in array_orders.items():
        for col in m['records'][ar]['columns']:
            if col is not None:col[:]=[col[j] for j in perm]
    for pa,new in piece_updates.items():_col(m,pa,'$.materialId.value')[:]=new
    return m,maps
