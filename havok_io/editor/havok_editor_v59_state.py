"""Explicit Body state for source-free authoring. No Blender or native writer dependency."""
import json
import math

MODES={'STATIC':(0,'RIGID'),'KEYFRAMED':(1,'RIGID'),'DYNAMIC':(2,'RIGID'),'FRACTURE':(2,'FRACTURE')}


def get_mode(body):
    r=json.loads(body.get('hk_editor_record','{}'));fields=json.loads(body.get('hk_editor_fields','{}'))
    mt=int(body.get(fields.get('motionType',''),r.get('motion_type',0)))
    if mt==2:return 'FRACTURE' if body.get('hk_author_body_mode','FRACTURE')=='FRACTURE' else 'DYNAMIC'
    return 'KEYFRAMED' if mt==1 else 'STATIC'


def set_mode(body,mode):
    mt,kind=MODES[mode]
    r=json.loads(body.get('hk_editor_record','{}'));fields=json.loads(body.get('hk_editor_fields','{}'));v=r.setdefault('values',{})
    # Pro mode switches preserve all authored hierarchy and links.
    # Rigid export treats PIECE groups as containers and ignores fracture data.
    def write(k,x):
        v[k]=x
        if k in fields:body[fields[k]]=x
    write('motionType',mt);r['motion_type']=mt
    if mt and kind=='RIGID':
        # Repair only the inactive/static mass sentinel, not a valid authored mass.
        from .havok_body_mass_input import body_mass
        try:mass=body_mass(body)
        except (TypeError,ValueError):mass=0.
        if not math.isfinite(mass) or mass<=0:
            write('mass',1.)
            if 'mass' not in fields:body['hk_fresh_mass']=1.
    # Static export ignores velocities without deleting them from the scene.
    # Fracture never reads or normalizes the retained rigid Body mass.
    body['hk_editor_record']=json.dumps(r,separators=(',',':'))
    body['hk_author_body_mode']=kind
    body['hk_v59_explicit_motion']=True
    body['hk_fresh_aux_motion_type']=mt
    if mt==0:
        body['hk_fresh_aux_linear_velocity_havok']=(0.,0.,0.)
        body['hk_fresh_aux_angular_velocity_havok']=(0.,0.,0.)


def resolve_pairs(parts,pairs):
    """Resolve persistent author IDs after geometry/hierarchy reorder. Fail on stale links."""
    ids={}
    for i,p in enumerate(parts,1):
        if p.get('intermediate'):continue
        ob=p.get('profile_object');uid=ob.get('hk_author_uuid') if ob is not None else None
        if uid:
            if uid in ids:raise ValueError('Duplicate Part identity; re-create copied Parts before linking')
            ids[uid]=i
    edges=[];seen=set()
    for pair in pairs:
        if not isinstance(pair,list) or len(pair)!=2 or pair[0]==pair[1]:raise ValueError('Invalid manual Connection pair')
        if any(uid not in ids for uid in pair):raise ValueError('Manual Connection references a missing Part; remove or reconnect it')
        edge=tuple(sorted(ids[uid] for uid in pair))
        if edge in seen:raise ValueError('Duplicate manual Connection')
        if parts[edge[0]-1].get('parent',0)!=parts[edge[1]-1].get('parent',0):raise ValueError('Manual contact pairs must share a Fracture parent')
        seen.add(edge);edges.append(list(edge))
    return edges


def connect_selected(parts,pairs,owners):
    """Complete undirected graph for selected sibling leaves, independent of contact.
    Keep existing links, reject stale identities, never add duplicates or self links.
    """
    import uuid
    from itertools import combinations
    index={p['profile_object']:i for i,p in enumerate(parts,1) if not p.get('intermediate')}
    if any(o not in index for o in owners):raise ValueError('Select leaf Parts')
    selected=sorted({index[o] for o in owners})
    if len(selected)<2:raise ValueError('Select at least two leaf Parts')
    if len({parts[i-1].get('parent',0) for i in selected})!=1:
        raise ValueError('Selected Parts must share the same Fracture parent')
    old={tuple(e) for e in resolve_pairs(parts,pairs)}
    new=[(i,j) for i,j in combinations(selected,2) if (i,j) not in old]
    ids={i:parts[i-1]['profile_object'].get('hk_author_uuid') or uuid.uuid4().hex for i in selected}
    seen={p['profile_object'].get('hk_author_uuid') for i,p in enumerate(parts,1) if i not in selected and not p.get('intermediate')}
    if len(set(ids.values()))!=len(ids) or any(u in seen for u in ids.values()):raise ValueError('Duplicate Part identity; re-create copied Parts before linking')
    result=[sorted(pair) for pair in pairs]+[sorted((ids[i],ids[j])) for i,j in new]
    for i,u in ids.items():parts[i-1]['profile_object']['hk_author_uuid']=u
    resolve_pairs(parts,result)
    return result,len(new),0
