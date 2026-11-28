"""Existing Driven Bone Index -> fresh dense BoneInfo palette + Piece metadata.
No Visual file, names are only human labels. No root bone. One palette/owner.
"""
import json
from . import blender_topology as top


def palette(body,parts,root_id):
    obs={o.get(top.ID_KEY):o for o in top.descendants(body) if o.get('hk_editor_kind')=='PIECE'}
    candidates=[p for p in parts if p['id']!=root_id]
    if not candidates: # a single terminal root is allowed to drive index 0
        candidates=list(parts)
    elif obs[root_id].get('hk_fresh_bone_index',-1)>=0:
        raise ValueError('Hierarchy root is not a visual bone; assign indices to Parts')
    n=len(candidates);explicit={};auto=[]
    for p in candidates:
        ob=obs[p['id']];i=ob.get('hk_fresh_bone_index',-1)
        if type(i)!=int or i < -1 or i>=n:raise ValueError('Bone Index must be -1 or 0..%d: %s'%(n-1,ob.name))
        if i==-1:auto.append(p)
        elif i in explicit:raise ValueError('Duplicate Bone Index %d'%i)
        else:explicit[i]=p
    for i,p in zip((i for i in range(n) if i not in explicit),auto):explicit[i]=p
    for i,p in explicit.items():
        p['bone_index']=i
        p['bone_count']=n
        p['bone_label']=str(obs[p['id']].get('hk_author_label',obs[p['id']].name))
    return [explicit[i]['id'] for i in range(n)]
