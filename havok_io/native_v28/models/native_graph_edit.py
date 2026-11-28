"""Safe reference rebasing for reflected same-schema ITEM graphs.
Non-reference integers (body/shape/fracture indices) need domain compilers.
"""
import copy
from . import WoT_Havok_Serializer_V1 as ser

def targets(m,i):
    r=m['records'][i]
    return {v for f,col in zip(m['layouts'][r['type']],r['columns']) if f[2].endswith('_ref') for v in col if v}

def reindex(m,ids,*,root=None):
    ids=list(ids);old=m['records']
    if not ids or len(ids)!=len(set(ids)) or not set(ids)<=set(old):raise ValueError('Bad ITEM selection')
    if root is not None and ids[0]!=root:raise ValueError('Root must be first ITEM')
    remap={a:i+1 for i,a in enumerate(ids)}
    for a in ids:
        if not targets(m,a)<=remap.keys():raise ValueError('Deletion would leave a dangling ITEM reference')
    out={'types':m['types'],'meta':m['meta'],'layouts':dict(m['layouts']),'records':{},'order':[]}
    for a in ids:
        r=copy.deepcopy(old[a]);out['records'][remap[a]]=r
        for f,col in zip(out['layouts'][r['type']],r['columns']):
            if f[2].endswith('_ref'):col[:]=[remap[v] if v else 0 for v in col]
    out['order']=list(range(1,len(ids)+1));return out,remap

def reachable(m,root):
    seen=set();todo=[root]
    while todo:
        a=todo.pop()
        if a in seen:continue
        if a not in m['records']:raise ValueError('Dangling ITEM')
        seen.add(a);todo.extend(targets(m,a)-seen)
    return seen

def compact(m,root):
    seen=reachable(m,root);return reindex(m,[root]+sorted(seen-{root}),root=root)
