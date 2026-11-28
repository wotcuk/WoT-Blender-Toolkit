"""Pure metadata rules for ordinary Blender mesh edits (no Blender dependency).
Face row = (region, section, tag, material slot, interior A, interior B).
Existing valid rows never get reassigned by geometry adjacency.
"""
from collections import deque


def valid_row(row, sections, drafts):
    r,s,t,m,a,b=row
    return ((r in drafts and s==0) or (s in sections and sections[s]==r)) and 0<=t<=65535 and m>=0 and a in (0,1) and b in (0,1)


def repair_rows(rows, neighbors, sections, drafts, preferred=None):
    """Fill only missing metadata. Conflicting seams are explicit, not guessed.
    Connected unknown faces use a uniform boundary; disconnected islands use
    the selected or only region's uniform tag/material, exterior by default.
    Returns resolved rows and unresolved face indices, in linear graph time.
    """
    rows=list(rows);valid={i for i,r in enumerate(rows) if valid_row(r,sections,drafts)}
    known={i:rows[i] for i in valid};pending=set(range(len(rows)))-valid
    by_region={}
    for row in known.values():by_region.setdefault(row[0],set()).add(row)
    valid_regions=set(sections.values())|set(drafts)
    if preferred not in valid_regions:preferred=None
    if preferred is None and len(by_region)==1:preferred=next(iter(by_region))
    if preferred is None and len(valid_regions)==1:preferred=next(iter(valid_regions))
    unresolved=[]
    while pending:
        first=pending.pop();queue=deque([first]);component=[first];boundary=set()
        while queue:
            i=queue.popleft()
            for j in neighbors[i]:
                if j in pending:pending.remove(j);queue.append(j);component.append(j)
                elif j in known:boundary.add(known[j])
        hints={rows[i][0] for i in component if rows[i][0] in valid_regions}
        hints.update(sections[rows[i][1]] for i in component if rows[i][1] in sections)
        if len(hints)>1:unresolved.extend(component);continue
        hint=next(iter(hints),None)
        # Existing valid region IDs must not be overwritten. A seam with
        # different owners or tags is ambiguous even if one has more faces.
        candidates={r for r in boundary if hint is None or r[0]==hint}
        if boundary and not candidates:unresolved.extend(component);continue
        if candidates:
            signatures={(r,t,m,a,b) for r,s,t,m,a,b in candidates}
            if len(signatures)!=1:unresolved.extend(component);continue
            chosen=min(candidates)
            if chosen[4]!=chosen[5]:unresolved.extend(component);continue
        else:
            rid=hint if hint is not None else preferred
            choices=by_region.get(rid,set())
            # For an entirely new island the interior defaults to exterior.
            flat={(r,s,t,m,0,0) for r,s,t,m,_,_ in choices}
            if len({(r,t,m) for r,s,t,m,_,_ in flat})==1:chosen=min(flat)
            elif not flat and rid in drafts:chosen=(rid,0,65535,0,0,0)
            else:unresolved.extend(component);continue
        for i in component:rows[i]=chosen
    return rows,sorted(unresolved)


def explicit_row(rows, region, sections, drafts, active=None):
    choices={r for r in rows if r[0]==region and valid_row(r,sections,drafts)}
    if active in choices:return active[:4]+(0,0)
    flat={(r,s,t,m,0,0) for r,s,t,m,_,_ in choices}
    if len({(r,t,m) for r,s,t,m,_,_ in flat})==1:return min(flat)
    if not flat and region in drafts:return (region,0,65535,0,0,0)
    raise ValueError('Region has multiple native face profiles; make an existing face of that region active before assigning')


def convex_promotion(template, points):
    """Explicit primitive -> generic Convex conversion. Recompute shape-specific
    flags/cache instead of carrying primitive-specific encodings to a new type.
    Preserve density, user data, radius, penetration and semantic properties.
    """
    import numpy as np
    p=np.asarray(points,dtype=float)
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<3 or not np.isfinite(p).all():raise ValueError('Convex mesh requires finite vertices')
    rank=np.linalg.matrix_rank(p-p.mean(axis=0))
    if rank<2:raise ValueError('Convex mesh needs at least three non-collinear vertices')
    out={k:template[k] for k in ('density','max_penetration','convex_radius','user_data','imported_shape_properties') if k in template}
    out.update(kind='Convex',mode='solid' if rank==3 else 'planar',vertices=p.tolist())
    if rank==2:out.update(distance_tolerance=max(1e-7,float(np.ptp(p,axis=0).max())*1e-6),mass_thickness=.001)
    if template.get('shape_mass_cache'):out['shape_mass_cache']='geometry'
    return out


def adapt_convex(template, points):
    """A planar authoring Part may be extruded into a solid and a solid may
    be flattened. Preserve native point-only shapes unless explicitly promoted.
    No tolerance-based collapse of thin source solids."""
    import numpy as np
    s=dict(template,vertices=list(points));p=np.asarray(points,dtype=float)
    if s.get('kind')!='Convex' or s.get('mode')=='points':return s
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<3 or not np.isfinite(p).all():return s
    q=p-p.mean(axis=0);rank=np.linalg.matrix_rank(q);mode=s.get('mode','solid')
    if rank<2:return s  # normal compiler gives a meaningful invalid hull error
    if mode=='planar' and rank==3:
        _,_,axes=np.linalg.svd(q,full_matrices=False)
        if np.max(np.abs(q@axes[-1]))<=float(s.get('distance_tolerance',1e-7)):return s
    elif mode=='solid' and rank==3 or mode=='planar' and rank==2:return s
    # Only the geometric representation changes; hierarchy-based mass is
    # still derived from its children, not from a coincident preview hull.
    out=convex_promotion(s,p)
    cache=s.get('shape_mass_cache')
    if isinstance(cache,dict) and 'sum_parts' in cache:out['shape_mass_cache']=cache
    return out


def preview_faces(points):
    """Build editable polygonal hull faces from exact source coordinates.
    Keep source point indices (including unused coplanar points) unchanged.
    This removes artificial triangulation edges in Section preview meshes.
    """
    from .native_v28.havok_io.havok_polygon_hull import polygon_hull
    p=[tuple(map(float,v)) for v in points];lookup={v:i for i,v in enumerate(p)}
    g=polygon_hull(p)
    ids=[lookup[tuple(v)] for v in g['vertices']]
    return [[ids[i] for i in f] for f in g['polygons']]
