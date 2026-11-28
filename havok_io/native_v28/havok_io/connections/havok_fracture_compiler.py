"""Compile fracture topology from stable semantic IDs, not ITEM or piece indexes.
Explicit connections only; no invented contacts, strengths or material policy.
"""
from collections import defaultdict
import math
import numpy as np
from .havok_export_geometry import pack_vector,unpack_vector

NIL16=65535
NIL32=4294967295

def topology(parts,connections):
    parts=list(parts); connections=list(connections)
    ids=[p['id'] for p in parts]
    if not ids or len(ids)>NIL16 or len(set(ids))!=len(ids) or None in ids:raise ValueError('Invalid unique piece IDs/count')
    by={p['id']:p for p in parts}; children=defaultdict(list); roots=[]
    for p in parts:
        parent=p.get('parent')
        if parent is None:roots.append(p['id'])
        elif parent not in by or parent==p['id']:raise ValueError('Invalid parent')
        else:children[parent].append(p['id'])
    if len(roots)!=1:raise ValueError('Exactly one root required')
    order=[];stack=roots[:]
    while stack:
        a=stack.pop();order.append(a);stack.extend(reversed(children[a]))
    if len(order)!=len(ids):raise ValueError('Cycle or unreachable pieces')
    index={a:i for i,a in enumerate(order)};sibling={a:index[b] for group in children.values() for a,b in zip(group,group[1:])};inc=defaultdict(list);rows=[]
    for i,c in enumerate(connections):
        a,b=c['pieces']
        if a not in by or b not in by or a==b:raise ValueError('Invalid connection endpoints')
        if i>=NIL32:raise ValueError('Too many connections')
        rows.append(dict(pieces=[index[a],index[b]],next=[NIL32,NIL32]));inc[a].append((i,0));inc[b].append((i,1))
    for seq in inc.values():
        for (i,side),(n,_) in zip(seq,seq[1:]):rows[i]['next'][side]=n
    out=[]
    for a in order:
        p=by[a];parent=p.get('parent');out.append(dict(parentId=NIL16 if parent is None else index[parent],firstChildId=index[children[a][0]] if children[a] else NIL16,nextSiblingId=sibling.get(a,NIL16),firstConnectionId=inc[a][0][0] if inc[a] else NIL32))
    validate(out,rows)
    return dict(order=order,index=index,pieces=out,connections=rows)

def validate(pieces,connections):
    n=len(pieces);c=len(connections);visited=set();roots=[i for i,p in enumerate(pieces) if p['parentId']==NIL16]
    if len(roots)!=1:raise ValueError('Expected one root')
    stack=roots[:];inc=defaultdict(set)
    for i,row in enumerate(connections):
        a,b=row['pieces']
        if not(0<=a<n and 0<=b<n) or a==b:raise ValueError('Bad endpoints')
        inc[a].add(i);inc[b].add(i)
    while stack:
        i=stack.pop()
        if i in visited:raise ValueError('Tree cycle')
        visited.add(i);q=pieces[i]['firstChildId'];chain=set()
        while q!=NIL16:
            if not 0<=q<n or q in chain or pieces[q]['parentId']!=i:raise ValueError('Bad child/sibling chain')
            chain.add(q);stack.append(q);q=pieces[q]['nextSiblingId']
        q=pieces[i]['firstConnectionId'];chain=set()
        while q!=NIL32:
            if not 0<=q<c or q in chain or i not in connections[q]['pieces']:raise ValueError('Bad connection chain')
            chain.add(q);row=connections[q];q=row['next'][row['pieces'].index(i)]
        if chain!=inc[i]:raise ValueError('Missing connection in adjacency')
    if len(visited)!=n:raise ValueError('Unreachable pieces')
    if pieces[roots[0]]['nextSiblingId']!=NIL16:raise ValueError('Root sibling')
    return True

def rotation_matrix(q):
    q=np.asarray(q,dtype=float)
    if q.shape!=(4,) or not np.isfinite(q).all() or abs(np.linalg.norm(q)-1)>1e-5:raise ValueError('Unit quaternion required (xyzw)')
    x,y,z,w=q/np.linalg.norm(q)
    return np.array([[1-2*(y*y+z*z),2*(x*y-z*w),2*(x*z+y*w)],[2*(x*y+z*w),1-2*(x*x+z*z),2*(y*z-x*w)],[2*(x*z-y*w),2*(y*z+x*w),1-2*(x*x+y*y)]])

def point3(v):
    a=np.asarray(v,dtype=float)
    if a.shape!=(3,) or not np.isfinite(a).all():raise ValueError('Finite xyz required')
    return a

def local_pivots(point,transforms):
    """An explicitly specified common-frame joint point, transformed to each piece.
    Does not discover contact geometry or infer joint strength.
    """
    import struct
    p=point3(point);rows=[]
    for t in transforms:
        local=rotation_matrix(t['rotation']).T@(p-point3(t['translation']))
        raw=pack_vector(local);decoded,step=unpack_vector(raw)
        if not np.allclose(decoded,local,atol=step,rtol=0):raise ValueError('Pivot precision')
        rows.append(struct.unpack('<4h',raw))
    return rows
