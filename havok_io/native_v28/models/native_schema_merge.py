"""Reflection-only cross-schema union and ITEM rebasing. No domain-index rebasing.
Different structural variants are kept separate; engine acceptance is not implied.
"""
import copy, collections
from . import WoT_Havok_Serializer_V1 as ser
from .native_graph_edit import targets


def merge(models):
    models=list(models)
    if not models: raise ValueError('Empty schema union')
    types=[copy.deepcopy(models[0]['types'][0])]; representatives=[]; maps=[]; fingerprints={}; signatures=collections.defaultdict(set)
    for mi,m in enumerate(models):
        mp={0:0}
        for i,t in enumerate(m['types'][1:],1):
            h=ser.hv.rooted_layout(m['types'],i); signatures[t['signature']].add(h)
            if h not in fingerprints:
                fingerprints[h]=len(types); types.append(None); representatives.append((mi,i,h))
            mp[i]=fingerprints[h]
        maps.append(mp)
    tn=[];fn=[];tni={};fni={}
    def intern(s,a,d):
        if s not in d:d[s]=len(a);a.append(s)
        return d[s]
    rank=0
    for mi,i,h in representatives:
        mp=maps[mi];t=copy.deepcopy(models[mi]['types'][i]);j=mp[i];t['index']=j
        t['name_string_index']=intern(t['name'],tn,tni)
        for k in ('parent','subtype'):
            if k in t:t[k]=mp[t[k]]
        for a in t['templates']:
            intern(a['name'],tn,tni)
            if a['name'].startswith('t'):a['value']=mp[a['value']]
        for a in t['members']:
            a['field_string_index']=intern(a['name'],fn,fni);a['type_index']=mp[a['type_index']]
        for a in t.get('interfaces',[]):a['type_index']=mp[a['type_index']]
        if 'tbdy_offset' in t:t['tbdy_offset']=rank;rank+=1
        types[j]=t
    # Deduplication may collapse aliases with structurally identical declarations.
    # Verify each original declaration's direct mapped edges and complete layout.
    def declaration(t,mp):
        return (t['name'],tuple((k,t.get(k)) for k in ('options','format','version','size','align','flags','member_count_raw','attribute','resolved_size','resolved_format')),mp[t.get('parent',0)],mp[t.get('subtype',0)],tuple((a['name'],mp[a['value']] if a['name'].startswith('t') else a['value']) for a in t['templates']),tuple((a['name'],a['flags'],a['extra'],a['offset'],mp[a['type_index']]) for a in t['members']),tuple((mp[a['type_index']],a['value']) for a in t.get('interfaces',[])))
    ident={i:i for i in range(len(types))}
    for m,mp in zip(models,maps):
        for i,t in enumerate(m['types'][1:],1):
            if declaration(t,mp)!=declaration(types[mp[i]],ident):raise ValueError('Incompatible type deduplication: '+t['name'])
    out={'types':types,'meta':{'type_strings':tn,'field_strings':fn,'type_names':len(tn),'field_names':len(fn),'types_with_bodies':rank,'type_count_including_void':len(types)},'layouts':{},'records':{},'order':[]}
    item_maps=[]
    for m,mp in zip(models,maps):
        im={i:len(out['records'])+j+1 for j,i in enumerate(sorted(m['records']))};item_maps.append(im)
        for i in m['order']:
            r=copy.deepcopy(m['records'][i]);old=r['type'];new=mp[old];r['type']=new
            if new not in out['layouts']:out['layouts'][new]=ser.layout(types,new)
            expected=[(o,w,k,p,mp[s]) for o,w,k,p,s in m['layouts'][old]]
            if expected!=out['layouts'][new]:raise ValueError('Layout changed during union: '+types[new]['name'])
            for f,col in zip(out['layouts'][new],r['columns']):
                if f[2].endswith('_ref'):col[:]=[im[v] if v else 0 for v in col]
            out['records'][im[i]]=r;out['order'].append(im[i])
    return out,maps,item_maps,{k:len(v) for k,v in signatures.items() if len(v)>1}
