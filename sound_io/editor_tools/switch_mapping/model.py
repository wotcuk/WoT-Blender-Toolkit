"""Pure switch mapping binary-field operations."""
import copy

def children(v):return [v[f'children[{i}]'] for i in range(v['children.count'])]
def packages(v):return [(v[f'switch.package[{i}].switch_id'],[v[f'switch.package[{i}].node[{j}]'] for j in range(v[f'switch.package[{i}].count'])]) for i in range(v['switch.package_count'])]
def params(v):return [(v[f'switch.param[{i}].node'],v[f'switch.param[{i}].flags'],v[f'switch.param[{i}].mode'],v[f'switch.param[{i}].fade_out'],v[f'switch.param[{i}].fade_in']) for i in range(v['switch.param_count'])]

def replace(v,packs,ps=None):
    out=copy.deepcopy(v);allowed=set(children(v));ids=[i for i,_ in packs]
    if len(set(ids))!=len(ids):raise ValueError('Duplicate switch value')
    old_external={(sid,n) for sid,links in packages(v) for n in links if n not in allowed}
    if any((sid,n) not in old_external and n not in allowed for sid,links in packs for n in links):raise ValueError('New mapping target must be a direct child')
    for k in list(out):
        if k.startswith('switch.package[') or (ps is not None and k.startswith('switch.param[')):del out[k]
    out['switch.package_count']=len(packs)
    for i,(sid,links) in enumerate(packs):
        stem=f'switch.package[{i}]';out[stem+'.switch_id']=sid;out[stem+'.count']=len(links)
        for j,n in enumerate(links):out[stem+f'.node[{j}]']=n
    if ps is not None:
        out['switch.param_count']=len(ps)
        for i,row in enumerate(ps):
            for name,val in zip(('node','flags','mode','fade_out','fade_in'),row):out[f'switch.param[{i}].'+name]=val
    return out

def edge(v,sid,n,connect):
    p=packages(v);ps=params(v)
    if n not in children(v):raise ValueError('Choose a child of this container')
    if not any(i==sid for i,_ in p):raise ValueError('Switch value no longer exists')
    for i,links in p:
        if i==sid:
            if connect and n not in links:links.append(n)
            elif not connect:links[:]=[j for j in links if j!=n]
    if connect and not any(row[0]==n for row in ps):ps.append((n,0,0,0,0))
    return replace(v,p,ps)

