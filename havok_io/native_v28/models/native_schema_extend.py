"""V12 conservative TYPE completion. Only reflection declarations, no source DATA.
An absent TYPE body can be completed; conflicting complete definitions are rejected.
Nested template identities are used, not the scanner's shallow display signatures.
Engine acceptance of synthesized schemas is not yet verified.
"""
import copy
from collections import Counter
from . import WoT_Havok_Serializer_V1 as ser


def identity(types, i, stack=()):
    if not i: return ('<void>',)
    if i in stack: raise ValueError('Cyclic template identity')
    t=types[i]
    return (t['name'],tuple((a['name'],identity(types,a['value'],stack+(i,)) if a['name'].startswith('t') else a['value']) for a in t['templates']))


def scalar_declaration(t):
    return (tuple((k,t.get(k)) for k in ('options','format','version','size','align','flags','member_count_raw','attribute')),
            tuple((a['name'],a['flags'],a.get('extra'),a['offset']) for a in t['members']),
            tuple(a['value'] for a in t.get('interfaces',[])))


def dependencies(t):
    return [t.get('parent',0),t.get('subtype',0)]+[a['value'] for a in t['templates'] if a['name'].startswith('t')]+[a['type_index'] for a in t['members']]+[a['type_index'] for a in t.get('interfaces',[])]


def complete(base, donor, roots):
    """Transactional graft; both schemas are untouched on failure. Roots are donor IDs."""
    out=copy.deepcopy(base);ts=out['types'];ds=donor['types'];meta=out['meta'];mapping={0:0};changes=[]
    identities={}
    for i in range(1,len(ts)):
        key=identity(ts,i)
        if key in identities:raise ValueError('Ambiguous nested template identity: '+ts[i]['name'])
        identities[key]=i
    tn=meta['type_strings'];fn=meta['field_strings'];rank=max((t.get('tbdy_offset',-1) for t in ts),default=-1)+1
    def intern(a,v):
        if v not in a:a.append(v)
        return a.index(v)
    def remap(i):
        nonlocal rank
        if i in mapping:return mapping[i]
        d=ds[i];key=identity(ds,i);j=identities.get(key);new=j is None
        if new:
            j=len(ts);identities[key]=j;ts.append(None)
        mapping[i]=j
        old=ts[j];dfull='tbdy_offset' in d;ofull=old is not None and 'tbdy_offset' in old
        if ofull and dfull:
            if scalar_declaration(old)!=scalar_declaration(d):raise ValueError('Conflicting complete declaration: '+d['name'])
            a=dependencies(old);b=dependencies(d)
            if len(a)!=len(b):raise ValueError('Conflicting dependency count: '+d['name'])
            # Match logical identities before recursion, since the union can contain pending nodes.
            for x,y in zip(a,b):
                if remap(y)!=x:raise ValueError('Conflicting dependency: '+d['name'])
            return j
        if old is not None and not dfull:
            # A forward declaration cannot replace a complete definition.
            for x,y in zip((a['value'] for a in old['templates'] if a['name'].startswith('t')),(a['value'] for a in d['templates'] if a['name'].startswith('t'))):
                if remap(y)!=x:raise ValueError('Conflicting template: '+d['name'])
            return j
        t=copy.deepcopy(d);t['index']=j;t['name_string_index']=intern(tn,t['name']);ts[j]=t
        if dfull:t['tbdy_offset']=rank;rank+=1
        for k in ('parent','subtype'):
            if k in t:t[k]=remap(t[k])
        for a in t['templates']:
            intern(tn,a['name'])
            if a['name'].startswith('t'):a['value']=remap(a['value'])
        for a in t['members']:
            a['field_string_index']=intern(fn,a['name']);a['type_index']=remap(a['type_index'])
        for a in t.get('interfaces',[]):a['type_index']=remap(a['type_index'])
        changes.append({'type':d['name'],'operation':'added' if new else 'completed','index':j,'defined':dfull})
        return j
    for i in roots:remap(i)
    # Re-resolve inheritance and parse our generated TYPE, without any DATA.
    for t in ts[1:]:
        t['resolved_size']=ser.hv.effective(t,'size',ts,None);t['resolved_format']=ser.hv.effective(t,'format',ts,0)
        t['signature']=ser.hv.variant_key(t,ts)
    meta.update(type_names=len(tn),field_names=len(fn),type_count_including_void=len(ts),types_with_bodies=sum('tbdy_offset' in t for t in ts[1:]))
    blob=ser.section('TAG0',ser.schema_encode(ts,meta),True);sections={x['tag']:x for x in ser.hv.get_sections(blob)};parsed,pm=ser.hv.parse_types(blob,sections)
    # No pre-existing complete type may change its direct declaration or field layout.
    for i,t in enumerate(base['types'][1:],1):
        if 'tbdy_offset' not in t:continue
        p=parsed[i]
        if scalar_declaration(t)!=scalar_declaration(p) or dependencies(t)!=dependencies(p):raise ValueError('Existing TYPE altered: '+t['name'])
        if t.get('resolved_size'):
            try:before=ser.layout(base['types'],i)
            except ser.Unsupported:continue
            if before!=ser.layout(parsed,i):raise ValueError('Existing layout altered: '+t['name'])
    # Every grafted direct declaration and mapped dependency must match donor.
    for i,j in mapping.items():
        if not i or 'tbdy_offset' not in ds[i]:continue
        if scalar_declaration(ds[i])!=scalar_declaration(parsed[j]) or [mapping[x] for x in dependencies(ds[i])]!=dependencies(parsed[j]):raise ValueError('Graft verification failed: '+ds[i]['name'])
    return {'types':parsed,'meta':pm},changes


def extend_for(base, donors, required):
    result=base;log=[]
    for name in sorted(required):
        def defined(s):return [t['index'] for t in s['types'][1:] if t['name']==name and 'tbdy_offset' in t and t.get('resolved_size')]
        if len(defined(result))==1:continue
        errors=[]
        for label,donor in donors:
            ids=defined(donor)
            if len(ids)!=1:continue
            try:
                candidate,changes=complete(result,donor,ids)
                if len(defined(candidate))!=1:raise ValueError('Ambiguous required type '+name)
            except (ValueError,KeyError,IndexError) as e:errors.append(label+': '+str(e));continue
            result=candidate;log.extend(dict(x,donor=label) for x in changes);break
        else:raise ValueError('Cannot complete '+name+': '+ '; '.join(errors))
    return result,log
