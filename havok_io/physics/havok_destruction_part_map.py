# -*- coding: utf-8 -*-
"""WoT Havok existing-fracture geometric association and export diagnostics.

Associates *new* Blender Convex Parts with existing native hkndFracturePiece
slots using nearest geometry, rather than relying on arbitrary Blender object
iteration order. Never rewrites UUID/bone/material/sibling identities.

For a new unrelated fracture topology, this association is only a heuristic;
true from-scratch fracture generation requires a separate serializer.
"""
import math
import numpy as np
from .havok_editor_graph import ref
from .havok_destruction_geometry_link import _hierarchy_pieces


def _box(points):
    a = np.asarray(points, dtype=float)
    if a.ndim != 2 or a.shape[1] != 3 or a.shape[0] < 4 or not np.isfinite(a).all():
        raise ValueError('Part requires >=4 finite 3D vertices')
    return a.min(axis=0), a.max(axis=0)


def _native_shape_vertices(rd, piece):
    sid = ref(piece, 'shape')
    static = rd.read(sid)[0]
    convex_id = ref(static, 'physicsShape')
    if not convex_id or rd.item(convex_id)['type'] != 'hknpConvexShape':
        raise ValueError('Source fracture piece is not a Convex Shape')
    convex = rd.read(convex_id)[0]
    arr_id = ref(convex['hull'], 'vertices')
    if not arr_id:
        raise ValueError('Source fracture Convex has no native vertices')
    return [(v['x'], v['y'], v['z']) for v in rd.read(arr_id)]


def _hungarian(cost):
    """Deterministic minimum-cost bijection, row -> column (n <= 16)."""
    n = len(cost)
    if n < 1 or any(len(r) != n for r in cost):
        raise ValueError('Bipartite assignment requires square cost matrix')
    u=[0.]*(n+1); v=[0.]*(n+1); p=[0]*(n+1); way=[0]*(n+1)
    for i in range(1,n+1):
        p[0]=i; j0=0; minv=[float('inf')]*(n+1); used=[False]*(n+1)
        while True:
            used[j0]=True; i0=p[j0]; delta=float('inf'); j1=0
            for j in range(1,n+1):
                if used[j]: continue
                cur=cost[i0-1][j-1]-u[i0]-v[j]
                if cur<minv[j]-1.e-12: minv[j]=cur; way[j]=j0
                if minv[j]<delta-1.e-12: delta=minv[j]; j1=j
            if not math.isfinite(delta):raise ValueError('Nonfinite geometry matching cost')
            for j in range(n+1):
                if used[j]:u[p[j]]+=delta;v[j]-=delta
                else:minv[j]-=delta
            j0=j1
            if p[j0]==0:break
        while True:
            j1=way[j0];p[j0]=p[j1];j0=j1
            if j0==0:break
    answer=[0]*n
    for j in range(1,n+1):answer[p[j]-1]=j-1
    return answer


def match_parts_to_fractures(rd, parts, root_index):
    """Return Parts sorted to native fracture-child order and diagnostic report.

    The source shape location/size is an association hint only. It must never
    silently rescale or move the new Blender geometry. Large changes remain
    allowed, but are reported in the exported JSON manifest.
    """
    piece_item, pieces, children = _hierarchy_pieces(rd, root_index)
    if len(parts) != len(children):
        raise ValueError('Fracture hierarchy has %d children, but the new Body has %d Parts'
                         % (len(children), len(parts)))
    if len(parts) > 16:raise ValueError('Maximum 16 Convex Parts supported')
    originals=[_native_shape_vertices(rd,p) for _,p in children]
    old_boxes=[_box(q) for q in originals]
    new_boxes=[_box(q) for q in parts]
    old_lo=np.min([b[0] for b in old_boxes],axis=0)
    old_hi=np.max([b[1] for b in old_boxes],axis=0)
    new_lo=np.min([b[0] for b in new_boxes],axis=0)
    new_hi=np.max([b[1] for b in new_boxes],axis=0)
    scene_size=max(float(np.linalg.norm(old_hi-old_lo)),1.e-3)
    cost=[]
    for a,b in old_boxes:
        center=(a+b)*.5; size=np.maximum(b-a,1.e-4)
        row=[]
        for c,d in new_boxes:
            ctr=(c+d)*.5; sz=np.maximum(d-c,1.e-4)
            dist=float(np.linalg.norm((center-ctr)/scene_size))
            # Size is a weak tie-breaker; location dominates mapping.
            ratio=float(np.linalg.norm(np.log(size/sz)))
            row.append(dist+0.08*ratio)
        cost.append(row)
    matched=_hungarian(cost)
    used=set(matched)
    if len(used)!=len(parts):raise ValueError('Invalid duplicate geometry assignment')
    ratios=[];warnings=[]
    for axis,lo,hi,nlo,nhi in zip('XYZ',old_lo,old_hi,new_lo,new_hi):
        orig=float(hi-lo); curr=float(nhi-nlo)
        ratio=curr/max(orig,1.e-5)
        ratios.append(ratio)
        if ratio>=2.5 or ratio<=0.4:
            warnings.append('Axis %s: collision bounds %.3fm -> %.3fm (%.2fx); check Part transforms/visual fit'
                            %(axis,orig,curr,ratio))
    mapping=[{'fracture_child_index':int(children[i][0]),'source_part_index':int(j),
              'source_center':[round(float(v),5) for v in (old_boxes[i][0]+old_boxes[i][1])*.5],
              'export_center':[round(float(v),5) for v in (new_boxes[j][0]+new_boxes[j][1])*.5]}
             for i,j in enumerate(matched)]
    out=[parts[j] for j in matched]
    report={'mode':'source-fracture-geometric-association','root_index':int(root_index),
            'child_count':len(children),'mapping':mapping,
            'source_bounds_m':{'min':list(map(float,old_lo)), 'max':list(map(float,old_hi))},
            'export_bounds_m':{'min':list(map(float,new_lo)), 'max':list(map(float,new_hi))},
            'axis_size_ratio':list(map(float,ratios)), 'warnings':warnings}
    return out,report
