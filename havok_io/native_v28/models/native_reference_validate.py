"""Validate typed references in newly compiled WoT resource graphs.
Strict policy for the generated graphs; not a general runtime verifier.
"""
from . import WoT_Havok_Serializer_V1 as ser


def validate_references(model):
    types=model['types'];records=model['records'];n=0
    def ancestry(t):
        seen=set()
        while t:
            if t in seen:raise ValueError('Cyclic TYPE inheritance')
            seen.add(t);t=types[t].get('parent',0)
        return seen
    for i,r in records.items():
        for (_,_,kind,path,sub),col in zip(model['layouts'][r['type']],r['columns']):
            if not kind.endswith('_ref'):continue
            expected=ser.hv.effective(types[sub],'subtype',types,0)
            for x in col:
                if not x:continue
                n+=1;target=records.get(x)
                def fail(msg):raise ValueError('ITEM %s %s -> %s: %s'%(i,path,x,msg))
                if not target:fail('missing target')
                actual=target['type'];count=target['count'];flags=target['flags']
                if kind=='string_ref':
                    if types[actual]['name']!='char' or flags!=32 or count<1:fail('not a char array')
                    c=target['columns'][0]
                    if c[-1]!=0 or 0 in c[:-1]:fail('invalid string terminator')
                elif kind=='array_ref':
                    if not expected or expected!=actual or flags!=32 or count<1:fail('array element TYPE or ITEM kind mismatch')
                elif kind=='object_ref':
                    if not expected or expected not in ancestry(actual) or flags!=16 or count!=1:fail('object TYPE or ITEM kind mismatch')
                else:fail('unknown reference kind')
    return n
