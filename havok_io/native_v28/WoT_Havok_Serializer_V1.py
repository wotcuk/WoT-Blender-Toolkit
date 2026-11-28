#!/usr/bin/env python3
"""Independent WoT TAG0 reflection serializer experiment; no Blender integration.
Stores reflected field values, including float bits, not original DATA/ITEM blobs.
Unreflected spans must be zero; they are regenerated as padding, not stored.
This is NOT a geometry/BVH builder or a safe arbitrary graph editor yet.
"""
import argparse, collections, hashlib, json, struct, zipfile
from pathlib import Path
from . import WoT_Havok_Type_Scanner as hv

class Unsupported(ValueError): pass

def packed(n):
    for width,bits,prefix in [(1,7,0),(2,14,0x8000),(3,21,0xc00000),(4,28,0xe0000000),(5,35,0xe800000000),(8,59,0xf000000000000000)]:
        if 0<=n<1<<bits: return (prefix|n).to_bytes(width,'big')
    if 0<=n<1<<64:return b'\xf8'+n.to_bytes(8,'big')
    raise Unsupported('packed overflow')

def pad(b,a,fill=0):return b+bytes([fill])*((-len(b))%a)
def section(name,b,container=False):return struct.pack('>I4s',(len(b)+8)|(0 if container else 0x40000000),name.encode('ascii'))+b

def schema_encode(types,meta):
    tn=meta['type_strings'];fn=meta['field_strings']; out=bytearray(packed(len(types)))
    for t in types[1:]:
        out+=packed(t['name_string_index'])+packed(len(t['templates']))
        for a in t['templates']:out+=packed(tn.index(a['name']))+packed(a['value'])
    body=bytearray()
    for t in sorted((t for t in types[1:] if 'tbdy_offset' in t),key=lambda t:t['tbdy_offset']):
        opt=t['options'];body+=packed(t['index'])+packed(t['parent'])+packed(opt)
        for bit,keys in [(1,['format']),(2,['subtype']),(4,['version']),(8,['size','align']),(16,['flags'])]:
            if opt&bit:
                for k in keys:body+=packed(t[k])
        if opt&32:
            body+=packed(t['member_count_raw'])
            for m in t['members']:
                body+=packed(m['field_string_index'])+packed(m['flags'])
                if m['flags']&128:body+=packed(m['extra'])
                body+=packed(m['offset'])+packed(m['type_index'])
        if opt&64:
            body+=packed(len(t['interfaces']))
            for i in t['interfaces']:body+=packed(i['type_index'])+packed(i['value'])
        if opt&128:body+=packed(t['attribute'])
    def strings(seq):return pad(b''.join(x.encode('utf-8')+b'\0' for x in seq),4,255)
    return section('TYPE',section('TST1',strings(tn))+section('TNA1',pad(bytes(out),4))+section('FST1',strings(fn))+section('TBDY',pad(bytes(body),4))+section('TPAD',b''),True)

def layout(types,tid):
    """Non-overlapping leaves; aliases and non-reflected spans explicitly labelled."""
    t=types[tid];size=t['resolved_size']; leaves=[]
    def walk(i,o,path,depth=0):
        v=types[i];n=v.get('resolved_size');fmt=v['resolved_format'];k=fmt&31
        if depth>32 or not n or o<0 or o+n>size:raise Unsupported('bad reflected field '+path)
        if k==7:
            for m in hv.all_members(v,types):
                sub=types[m['type_index']];sz=sub.get('resolved_size')
                if sz and m['offset']+sz<=n:walk(m['type_index'],o+m['offset'],path+'.'+m['name'],depth+1)
                elif sz:raise Unsupported('member outside class '+path+'.'+m['name'])
        elif k in (8,9) and fmt&32:
            sub=hv.effective(v,'subtype',types,0);cnt=fmt>>8;stride=types[sub].get('resolved_size') if sub else None
            if not stride or not cnt or stride*cnt>n:raise Unsupported('invalid tuple '+path)
            for j in range(cnt):walk(sub,o+j*stride,path+'[%d]'%j,depth+1)
        else:
            kind={2:'bool',3:'string_ref',4:'int',5:'float_bits',6:'object_ref',8:'array_ref'}.get(k,'opaque')
            leaves.append((o,n,kind,path,i))
    walk(tid,0,'$');result=[];end=0
    for o,n,k,p,i in sorted(set(leaves)):
        if o<end:
            if any((o,n)==(a,b) for a,b,_,_,_ in result):continue
            raise Unsupported('partially overlapping fields '+t['name']+' '+p)
        if o>end:result.append((end,o-end,'unreflected','$gap_%d'%end,0))
        result.append((o,n,k,p,i));end=o+n
    if end<size:result.append((end,size-end,'unreflected','$gap_%d'%end,0))
    return result

def decode(blob, *, allow_noncanonical_layout=False, layout_audit=None):
    s={x['tag']:x for x in hv.get_sections(blob)}
    if set(s)!={'TAG0','SDKV','DATA','TYPE','TST1','TNA1','FST1','TBDY','TPAD','INDX','ITEM'}:raise Unsupported('unknown section set')
    if blob[s['SDKV']['payload_offset']:s['SDKV']['end_offset']]!=b'20200200':raise Unsupported('SDK')
    types,meta=hv.parse_types(blob,s); its=hv.parse_items(blob,s,types); ds=s['DATA'];base=ds['payload_offset']; schemas={};records={};p=0;order=[]
    if (its[0]['flags'],its[0]['type_index'],its[0]['count'],its[0]['data_offset_relative'])!=(0,0,0,0):raise Unsupported('null ITEM')
    for it in sorted(its[1:],key=lambda x:x['data_offset_relative']):
        tid=it['type_index'];idx=it['index'];n=it['stride_bytes'];cnt=it['count'];o=it['data_offset_relative'];a=hv.effective(types[tid],'align',types,1)&255
        if not n or not a or not it['estimated_within_DATA'] or o<p or o%a:raise Unsupported('invalid DATA allocation (overlap, bounds or alignment)')
        expected=p+(-p)%a
        gap=blob[base+p:base+o]
        if o!=expected or any(gap):
            if not allow_noncanonical_layout:raise Unsupported('DATA allocation mismatch')
            if layout_audit is not None:layout_audit.append({'before_item':idx,'extra_bytes':o-expected,'nonzero_bytes':sum(x!=0 for x in gap)})
        if tid not in schemas:schemas[tid]=layout(types,tid)
        cols=[]
        for off,w,k,path,sub in schemas[tid]:
            signed=k=='int' and bool(types[sub]['resolved_format']&512)
            vals=[int.from_bytes(blob[base+o+j*n+off:base+o+j*n+off+w],'little',signed=signed) for j in range(cnt)]
            if k=='unreflected':
                if any(vals):raise Unsupported('nonzero unreflected field '+types[tid]['name']+' '+path)
                cols.append(None)
            else:cols.append(vals)
        records[idx]={'type':tid,'flags':it['flags'],'count':cnt,'columns':cols};order.append(idx);p=o+n*cnt
    data_align=4 if len(its)==2 and its[1]['type']=='hkRootLevelContainer' else 16
    if ds['payload_bytes']<p:raise Unsupported('DATA tail out of bounds')
    tail=blob[base+p:ds['end_offset']]
    if ds['payload_bytes']!=p+(-p)%data_align or any(tail):
        if not allow_noncanonical_layout:raise Unsupported('DATA tail')
        if layout_audit is not None:layout_audit.append({'before_item':None,'extra_bytes':len(tail)-(-p)%data_align,'nonzero_bytes':sum(x!=0 for x in tail)})
    # Remove source offsets. Schema declaration order is retained as logical rank.
    for rank,t in enumerate(sorted((t for t in types[1:] if 'tbdy_offset' in t),key=lambda x:x['tbdy_offset'])):t['tbdy_offset']=rank
    for t in types:
        for k in ['tna1_offset','tna1_bytes','tbdy_bytes']:t.pop(k,None)
    return {'types':types,'meta':meta,'layouts':schemas,'records':records,'order':order}

def encode(model):
    types=model['types'];records=model['records'];data=bytearray(); table={0:(0,0,0)}
    for idx in model['order']:
        r=records[idx];tid=r['type'];t=types[tid];n=t['resolved_size'];cnt=r['count'];a=hv.effective(t,'align',types,1)&255
        data+=b'\0'*((-len(data))%a);o=len(data);item=bytearray(n*cnt)
        fields=model['layouts'][tid]
        if len(fields)!=len(r['columns']):raise Unsupported('field count mismatch')
        for (off,w,k,path,sub),vals in zip(fields,r['columns']):
            if k=='unreflected':
                if vals is not None:raise Unsupported('padding is not editable')
                continue
            if len(vals)!=cnt:raise Unsupported('column count mismatch')
            signed=k=='int' and bool(types[sub]['resolved_format']&512)
            for j,v in enumerate(vals):item[j*n+off:j*n+off+w]=v.to_bytes(w,'little',signed=signed)
        table[idx]=(tid|(r['flags']<<24),o,cnt);data+=item
    if set(table)!=set(range(len(table))) or len(records)!=len(table)-1:raise Unsupported('noncontiguous ITEM ids')
    return section('TAG0',section('SDKV',b'20200200')+section('DATA',pad(bytes(data),4 if len(records)==1 and types[records[1]['type']]['name']=='hkRootLevelContainer' else 16))+schema_encode(types,model['meta'])+section('INDX',section('ITEM',b''.join(struct.pack('<III',*table[i]) for i in range(len(table)))),True),True)

def audit(m):
    c=collections.Counter();examples=collections.Counter();badrefs=collections.Counter()
    for idx,r in m['records'].items():
        for (o,w,k,p,sub),v in zip(m['layouts'][r['type']],r['columns']):
            if k=='unreflected':
                c['regenerated_zero_bytes']+=w*r['count'];continue
            c[k+'_bytes']+=w*len(v)
            if k in ('unreflected','opaque'):
                nonzero=sum(x!=0 for x in v);c[k+'_nonzero_values']+=nonzero
                if nonzero:examples[(m['types'][r['type']]['name'],p,w)]+=nonzero
            if k.endswith('_ref'):
                c['non_null_refs']+=sum(x!=0 for x in v)
                for x in v:
                    if x and x not in m['records']:badrefs[(m['types'][r['type']]['name'],p,k)]+=1
    return c,examples,badrefs

def run(zip_path,report):
    stats=collections.Counter();unknown=collections.Counter();refs=collections.Counter();results=[]
    with zipfile.ZipFile(zip_path) as z:
        for name in z.namelist():
            if not name.lower().endswith('.havok'):continue
            b=z.read(name);r={'name':name,'bytes':len(b)}
            try:
                m=decode(b);c,u,br=audit(m);stats.update(c);unknown.update(u);refs.update(br);# Exercise a persisted JSON value model, not in-memory references to source.
                restored=json.loads(json.dumps(m));restored['records']={int(k):v for k,v in restored['records'].items()};restored['layouts']={int(k):v for k,v in restored['layouts'].items()};out=encode(restored)
                r['binary_equal']=out==b;r['output_bytes']=len(out);r['status']='PASS' if out==b else 'DIFF'
                if out!=b:
                    r['first_diff']=next((i for i,(x,y) in enumerate(zip(b,out)) if x!=y),min(len(b),len(out)))
                    a={s['tag']:s for s in hv.get_sections(b)};d={s['tag']:s for s in hv.get_sections(out)}
                    r['different_sections']=[k for k in a if k in d and not k in ('TAG0','TYPE','INDX') and b[a[k]['payload_offset']:a[k]['end_offset']]!=out[d[k]['payload_offset']:d[k]['end_offset']]]
            except Exception as e:r['status']='ERROR';r['error']=str(e)
            stats[r['status']]+=1;results.append(r)
            print(r['status'],name, r.get('error',r.get('different_sections','')),flush=True)
    summary={'stats':dict(stats),'unreflected_nonzero_fields':[{'type':k[0],'path':k[1],'size':k[2],'count':v} for k,v in unknown.most_common()],'out_of_range_reference_candidates':[{'type':k[0],'path':k[1],'kind':k[2],'count':v} for k,v in refs.most_common()],'files':results}
    Path(report).write_text(json.dumps(summary,indent=2),encoding='utf-8');print(dict(stats));return 0 if not stats['ERROR'] and not stats['DIFF'] else 1

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('samples_zip');p.add_argument('--report',default='serializer_report.json');a=p.parse_args();raise SystemExit(run(a.samples_zip,a.report))
