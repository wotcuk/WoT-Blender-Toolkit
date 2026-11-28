#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Independent TAG0 serializer proof, for the *known* WoT 2020.2 schema.

Uses only Python stdlib and a structured JSON manifest. Does NOT copy sections
from a donor binary. TYPE/TNA1/TBDY tables, SDKV, DATA and ITEM tables are
constructed in memory. The data records in this *bootstrap manifest* currently
contain opaque native defaults exported from a known-good asset. This proves
independent container serialization, NOT full Havok physics authoring semantics.
"""
import argparse, hashlib, json, struct
from pathlib import Path


def u(v):
    """Havok packed unsigned integer, inverse of the observed WoT TNA1/TBDY decoder."""
    if not isinstance(v,int) or v<0 or v>0xffffffffffffffff:raise ValueError('Bad packed unsigned integer '+repr(v))
    if v < 0x80: return bytes([v])
    for length,limit,prefix in [(2,0x3fff,0x8000),(3,0x1fffff,0xc00000),(4,0xfffffff,0xe0000000),(5,0x7ffffffff,0xe800000000),(8,0x7ffffffffffffff,0xf000000000000000)]:
        if v<=limit:return (prefix|v).to_bytes(length,'big')
    return b'\xf8'+v.to_bytes(8,'big')


def section(name,payload,flags=1):
    if len(name)!=4:raise ValueError('section tag must be exactly 4 letters')
    n=len(payload)+8
    if n>0x3fffffff:raise ValueError('section too large')
    return struct.pack('>I4s',(flags<<30)|n,name.encode('ascii'))+payload


def type_section(schema):
    types=sorted(schema['types'],key=lambda q:q['index'])
    if len(types)+1!=schema['type_count']:raise ValueError('type record count mismatch')
    nameids={s:i for i,s in enumerate(schema['type_strings'])}
    fields={s:i for i,s in enumerate(schema['field_strings'])}
    # String tables generated from names, not copied from original TYPE binary.
    tstr='\x00'.join(schema['type_strings']).encode('utf8')+b'\x00'
    fstr='\x00'.join(schema['field_strings']).encode('utf8')+b'\x00'
    # WoT 2020.2 type string tables use ff padding to 4-byte boundaries.
    tstr+=b'\xff'*((-len(tstr))%4)
    fstr+=b'\xff'*((-len(fstr))%4)
    tna=bytearray(u(schema['type_count']))
    for n,t in enumerate(types,1):
        if t['index']!=n:raise ValueError('noncontiguous type indices')
        if nameids[t['name']]!=t['name_string_index']:raise ValueError('type name index mismatch')
        tna+=u(nameids[t['name']])+u(len(t['templates']))
        for templ in t['templates']:
            tna+=u(nameids[templ['name']])+u(templ['value'])
    tna+=bytes.fromhex(schema.get('tna_padding_hex',''))
    tbdy=bytearray()
    for t in sorted((t for t in types if 'options' in t),key=lambda x:x['tbdy_offset']):
        opt=t['options']
        tbdy+=u(t['index'])+u(t['parent'])+u(opt)
        for bit,keys in ((1,('format',)),(2,('subtype',)),(4,('version',)),(8,('size','align')),(16,('flags',))):
            if opt&bit:
                for key in keys:tbdy+=u(t[key])
        if opt&32:
            m=t['members'];tbdy+=u(t['member_count_raw'])
            if (t['member_count_raw']&0xffff)!=len(m):raise ValueError('bad member count')
            for row in m:
                if fields[row['name']]!=row['field_string_index']:raise ValueError('field name mismatch')
                tbdy+=u(fields[row['name']])+u(row['flags'])
                if row['flags']&0x80:tbdy+=u(row['extra'])
                tbdy+=u(row['offset'])+u(row['type_index'])
        if opt&64:
            rows=t['interfaces'];tbdy+=u(len(rows))
            for row in rows:tbdy+=u(row['type_index'])+u(row['value'])
        if opt&128:tbdy+=u(t['attribute'])
    tbdy+=bytes((-len(tbdy))%4)
    type_chunks=[section('TST1',tstr),section('TNA1',bytes(tna)),section('FST1',fstr),section('TBDY',bytes(tbdy)),section('TPAD',b'')]
    return section('TYPE',b''.join(type_chunks),flags=0), {n:len(b) for n,b in [('TST1',tstr),('TNA1',tna),('FST1',fstr),('TBDY',tbdy)]}


def validate_item_schema(items,schema):
    """Walk reflected TYPE information, verify sizes and every non-null ITEM ref."""
    table={int(t['index']):t for t in schema['types']}
    table[0]={'index':0,'name':'<void>'}
    def inherited(t,key):
        visited=set()
        while t and t['index'] not in visited:
            visited.add(t['index'])
            if key in t and (key!='format' or t[key]):return t[key]
            t=table.get(t.get('parent',0))
        return None
    def members(t):
        chain=[];seen=set()
        while t and t['index'] not in seen:
            seen.add(t['index']);chain.append(t)
            t=table.get(t.get('parent',0))
        return [m for x in reversed(chain) for m in x.get('members',[])]
    refs_cache={}
    def sites(t,offset=0,depth=0):
        if depth>20:raise ValueError('TYPE has excessive recursion')
        fmt=inherited(t,'format') or 0
        size=inherited(t,'size')
        kind=fmt&31
        if not isinstance(size,int) or size<1:return []
        if kind in (3,6) or (kind==8 and not fmt&0x20):
            if size!=4:raise ValueError('TYPE pointer length mismatch')
            return [offset]
        if kind in (8,9) and (kind==9 or fmt&0x20):
            sub=inherited(t,'subtype');n=fmt>>8
            if not sub or n==0:return []
            st=table[sub];sz=inherited(st,'size')
            if not sz or n*sz>size:raise ValueError('TYPE inline-array size mismatch')
            return [p for i in range(n) for p in sites(st,offset+i*sz,depth+1)]
        if kind==7:
            out=[]
            for m in members(t):
                mt=table[m['type_index']]; sz=inherited(mt,'size')
                if not sz or m['offset']+sz>size:raise ValueError('TYPE class member outside record')
                out+=sites(mt,offset+m['offset'],depth+1)
            if len(set(out))!=len(out):raise ValueError('Overlapping pointer fields')
            return sorted(out)
        return []
    counts={'items':len(items)-1,'item_references':0,'nonzero_references':0,'type_count':len(table)-1}
    for it in items[1:]:
        t=table[it['type_index']];stride=inherited(t,'size');raw=bytes.fromhex(it['bytes'])
        if not stride or stride*it['count']!=len(raw):
            raise ValueError('Bad item stride/count for %s: expected %s got %s'%(it['index'],stride*it['count'] if stride else 'unknown',len(raw)))
        if t['index'] not in refs_cache:refs_cache[t['index']]=sites(t)
        for j in range(it['count']):
            for off in refs_cache[t['index']]:
                target=struct.unpack_from('<I',raw,j*stride+off)[0]
                counts['item_references']+=1
                if target:
                    counts['nonzero_references']+=1
                    if not 0<target<len(items):raise ValueError('Dangling reference from item %s to %s'%(it['index'],target))
    return counts


def data_item_sections(items):
    data=bytearray(); entries=[]
    for index,row in enumerate(items):
        if index!=row['index']:raise ValueError('ITEM ids must be sequential')
        raw=bytes.fromhex(row['bytes']);tid=row['type_index'];count=row['count'];flags=row['flags']
        if not index:entries.append((0,0,0));continue
        # Reconstruct DATA layout afresh from records, never from any donor DATA chunk.
        at=(len(data)+15)&~15
        data+=bytes(at-len(data))
        if at!=row['offset']:raise ValueError('ITEM offset mismatch at %s : new %s expected %s'%(index,at,row['offset']))
        data+=raw
        entries.append(((flags<<24)|tid,at,count))
    # All references are direct ITEM integers inside the raw records. We neither
    # repair nor copy pointers from a donor. In this prototype these are captured
    # in the manifest and need additional semantic construction for arbitrary meshes.
    idx=bytearray()
    for e in entries:idx+=struct.pack('<III',*e)
    return section('DATA',bytes(data)),section('INDX',section('ITEM',bytes(idx)),flags=0)


def build(m):
    t,tinfo=type_section(m['schema'])
    data,index=data_item_sections(m['items'])
    payload=section('SDKV',m['sdk'].encode('ascii'))+data+t+index
    blob=section('TAG0',payload,flags=0)
    return blob,tinfo

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('manifest',type=Path)
    p.add_argument('out',type=Path)
    args=p.parse_args()
    m=json.loads(args.manifest.read_text())
    stats=validate_item_schema(m['items'],m['schema'])
    b,info=build(m)
    args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_bytes(b)
    print('Generated TAG0 bytes',len(b),'Type subchunks:',info)
    print('Validated:',stats)
    print('SHA256',hashlib.sha256(b).hexdigest(),'Match baseline',hashlib.sha256(b).hexdigest()==m['source_sha256'])
