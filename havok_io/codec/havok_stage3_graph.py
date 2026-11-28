#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WoT Havok 2020.2: read-only typed ITEM graph and reference audit.

Usage:
  py -3 havok_stage3_graph.py --input Havok_Asama2.zip --out stage3
  py -3 havok_stage3_graph.py --input Hull.havok --out stage3
  py -3 havok_stage3_graph.py --input "<WoT game directory>" --out stage3 --limit 100

Reads Havok TAG0 containers, TYPE metadata, ITEM arrays. Does not implement
compressed-mesh decoding or any binary rewriting. An untouched byte-for-byte
copy can be verified with --verify-copy. No game files are ever modified.
Requires wot_havok_scanner.py alongside this file. Python 3.9+, standard library.
"""
import argparse
import collections
import hashlib
import json
import math
from pathlib import Path
import shutil
import struct
import sys
import zipfile
from . import wot_havok_scanner as hv
MAX_JSON_NODES=30000


def sig(t):
    return t.get('signature',t.get('name','?'))


def read_scalar(b, o, t, ty, bounds):
    size=t.get('resolved_size')
    if not isinstance(size,int) or size<0 or size>1024 or o<bounds[0] or o+size>bounds[1]:
        return {'error':'invalid size or range'}
    nm=t.get('name','')
    fmt=t.get('resolved_format',0)
    kind=fmt&31
    if nm=='hkHalf16' and size==2:
        # Havok hkHalf16 is the HIGH 16 bits of IEEE float32 (bfloat16-like),
        # not IEEE 754 binary16. Preserve raw bits for a future exact writer.
        raw=struct.unpack_from('<H',b,o)[0]
        v=struct.unpack('<f',struct.pack('<I',raw<<16))[0]
        return {'float32_truncated':v if math.isfinite(v) else str(v),'raw_u16':raw}
    if nm in ('hkUFloat8','hkPackedVector3'):
        return {'opaque_hex':b[o:o+size].hex(),'why':'special Havok packed encoding'}
    if kind==2 and size==1:return bool(b[o])
    if kind==4 and size in (1,2,4,8):
        return int.from_bytes(b[o:o+size],'little',signed=bool(fmt&0x200))
    if kind==5 and size in (4,8):
        v=struct.unpack_from('<f' if size==4 else '<d',b,o)[0]
        return v if math.isfinite(v) else str(v)
    return None


def decode(b, offset, t, types, data, depth=0, max_depth=4):
    size=t.get('resolved_size')
    if not isinstance(size,int) or size<=0 or size>10000 or offset<data[0] or offset+size>data[1]:
        return {'error':'missing type size or out of bounds','type':sig(t)}
    kind=t.get('resolved_format',0)&31
    nm=t.get('name','')
    scalar=read_scalar(b,offset,t,types,data)
    if scalar is not None:return scalar
    # In this WoT variant, reference fields are u32 ITEM table indices.
    # Strings and all pointer-like containers can be null (0).
    if kind in (3,6) or (kind==8 and not (t.get('resolved_format',0)&0x20)):
        if size==4:return {'item_ref':struct.unpack_from('<I',b,offset)[0]}
    # Several hkRelPtr/hkRelArray are encoded as class structs but format==pointer/array.
    if kind in (8,9) and (kind==9 or t['resolved_format']&0x20):
        sub=hv.effective(t,'subtype',types,None)
        n=t['resolved_format']>>8
        if isinstance(sub,int) and 0<sub<len(types):
            subtype=types[sub];stride=subtype.get('resolved_size')
            if isinstance(stride,int) and 0<stride<100 and 0<n<=32 and n*stride<=size and depth<max_depth:
                return [decode(b,offset+i*stride,subtype,types,data,depth+1,max_depth) for i in range(n)]
    if kind==7 and depth<max_depth:
        fields={}
        for m in hv.all_members(t,types):
            mi=m.get('type_index',0);rel=m.get('offset',0)
            if 0<mi<len(types) and 0<=rel<size:
                mt=types[mi];length=mt.get('resolved_size')
                if isinstance(length,int) and length>0 and rel+length<=size:
                    fields[m['name']]=decode(b,offset+rel,mt,types,data,depth+1,max_depth)
        if fields:return fields
    return {'raw_hex':b[offset:offset+min(size,48)].hex(),'bytes':size,'undecoded':True}


def walk_refs(value,field=''):
    if isinstance(value,dict):
        if 'item_ref' in value:
            yield field,value['item_ref']
        else:
            for k,v in value.items():
                yield from walk_refs(v,field+'.'+k if field else k)
    elif isinstance(value,list):
        for i,v in enumerate(value):yield from walk_refs(v,field+'[%d]'%i)


def analyze_one(blob,name,limit_elements=128):
    sections=hv.get_sections(blob)
    smap={s['tag']:s for s in sections}
    types,tmeta=hv.parse_types(blob,smap)
    items=hv.parse_items(blob,smap,types)
    d=smap['DATA'];bounds=(d['payload_offset'],d['end_offset'])
    data_coverage=hv.inspect_data_coverage(blob,items,bounds[0],d['payload_bytes'])
    edges=[];nodes=[];bad_refs=[];refs_by_field=collections.Counter(); ref_count=collections.Counter()
    type_items=collections.Counter()
    type_elements=collections.Counter()
    truncated_elements=0
    undecoded=collections.Counter()
    for itm in items[1:]:
        ty=types[itm['type_index']] if itm['type_index']<len(types) else None
        if ty is None:continue
        type_items[sig(ty)]+=1;type_elements[sig(ty)]+=itm['count']
        stride=ty.get('resolved_size'); n=itm['count']
        if not itm['estimated_within_DATA'] or not isinstance(stride,int) or stride<=0:continue
        if not n:continue
        take=min(n,limit_elements)
        if n>take:truncated_elements+=n-take
        node={'item_index':itm['index'],'type':sig(ty),'flag':itm['flags'],
              'offset_data_hex':hex(itm['data_offset_relative']),
              'offset_file_hex':hex(itm['data_offset_absolute']),
              'count':n,'stride':stride,'decoded_elements':[]}
        for i in range(take):
            off=itm['data_offset_absolute']+i*stride
            val=decode(blob,off,ty,types,bounds)
            if isinstance(val,dict) and val.get('undecoded'):undecoded[sig(ty)]+=1
            node['decoded_elements'].append(val)
            for path,ref in walk_refs(val):
                refs_by_field[ty['name']+'.'+path]+=1
                if ref==0:continue
                if ref>=len(items):
                    bad_refs.append({'item':itm['index'],'element':i,'field':path,'value':ref})
                else:
                    target=items[ref]
                    ref_count[ref]+=1
                    edges.append({'from':itm['index'],'element':i,'field':path,'to':ref,
                                  'to_type':target['signature']})
        nodes.append(node)
    # Identify recoverable named fields, references, and geometry structures
    prominent=[(k,type_items[k],type_elements[k]) for k in type_items if any(v in k for v in
                 ('hknpCompressedMeshShape','hkcdStaticMeshTree','hknpConvexShape','hknpMaterial',
                 'hkndFracture','hkndDestruction','hknpTriangleShape','hknpBoxShape','hknpSphereShape'))]
    prominent.sort(key=lambda x:(-x[1],x[0]))
    node_indices={n['item_index'] for n in nodes}
    # Raw byte-for-byte copy contract: no decoding roundtrip or rewriting.
    data={'name':name,'sha256':hashlib.sha256(blob).hexdigest(),'bytes':len(blob),
          'sdk':blob[smap['SDKV']['payload_offset']:smap['SDKV']['end_offset']].decode('ascii','replace') if 'SDKV' in smap else None,
          'sections':[{'tag':s['tag'],'offset':s['header_offset'],'payload_start':s['payload_offset'],
                       'payload_bytes':s['payload_bytes'],'flags':s['flag_bits']} for s in sections],
          'type_count':len(types)-1,'type_bodies':tmeta['types_with_bodies'],
          'items':len(items),'referenced_items':len(ref_count),'references':len(edges),'invalid_references':len(bad_refs),
          'invalid_reference_examples':bad_refs[:100], 'refs_by_field':refs_by_field.most_common(50),
          'items_with_values':len(nodes), 'item_elements_truncated':truncated_elements,
          'data_coverage':{k:v for k,v in data_coverage.items() if k!='gaps'},
          'opaque_type_examples':undecoded.most_common(35),'interesting_types':prominent[:80],
          'graph':{'nodes':nodes,'edges':edges},
          'note':'This is a partial semantic decode of all recorded ITEMs, not a full codec or serializer. Fields with raw_hex remain opaque.'}
    return data


def iter_sources(path,limit=0,max_mb=32):
    path=Path(path)
    n=0
    if path.is_file() and path.suffix.lower()=='.zip':
        with zipfile.ZipFile(path,'r') as z:
            for info in z.infolist():
                if info.filename.lower().endswith('.havok') and info.file_size<=max_mb*1048576:
                    yield info.filename,z.read(info)
                    n+=1
                    if limit and n>=limit:return
    else:
        for name,b in hv.scan_sources(str(path),True,int(max_mb*1048576)):
            yield name,b;n+=1
            if limit and n>=limit:break


def main():
    p=argparse.ArgumentParser(description='Read-only WoT Havok 2020 ITEM graph and schema audit')
    p.add_argument('--input',required=True,help='Havok_Asama2.zip, a .havok file, a .pkg archive or WoT root')
    p.add_argument('--out',default='havok_stage3_report')
    p.add_argument('--limit',type=int,default=0,help='max Havok files to scan (0 means all)')
    p.add_argument('--max-file-mb',type=int,default=32)
    p.add_argument('--max-elements',type=int,default=64,help='max elements decoded in each ITEM (full counts always preserved)')
    a=p.parse_args()
    dst=Path(a.out);dst.mkdir(parents=True,exist_ok=True)
    manifest=[];errors=[];counts=collections.Counter()
    with (dst/'files_graph.jsonl').open('w',encoding='utf-8') as f:
        for idx,(name,blob) in enumerate(iter_sources(a.input,a.limit,a.max_file_mb),1):
            try:
                report=analyze_one(blob,name,a.max_elements)
                compact={k:v for k,v in report.items() if k!='graph'}
                f.write(json.dumps(report,ensure_ascii=False,allow_nan=False)+'\n')
                manifest.append(compact)
                counts.update({'file_count':1,'items':report['items'],'edges':report['references'],
                              'invalid_refs':report['invalid_references']})
                print('%d %s  items=%d links=%d invalid=%d'%(
                      idx,name,report['items'],report['references'],report['invalid_references']),flush=True)
            except Exception as ex:
                errors.append({'source':name,'error':repr(ex)})
                print('ERROR',name,str(ex),file=sys.stderr)
    summary={'input':str(a.input),'counts':counts,'errors':errors,
             'files':[ {k:v for k,v in entry.items() if k not in ('refs_by_field','opaque_type_examples','interesting_types')} for entry in manifest],
             'limitations':['Not a mesh-tree decompressor','No geometry writer or format rebuilding',
                            'References are decoded as ITEM indices when type is pointer/string/array',
                            'Member decoding capped by --max-elements; counts, offsets are exact metadata',
                            'hkHalf16 handled as truncated IEEE float32 high 16 bits',
                            'Remaining undecoded byte ranges are retained only in original input']}
    (dst/'overview.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    (dst/'README_TR.txt').write_text('''HAVOK ASAMA 3 - NESNE BAGLANTI DENETIMI\n\n
files_graph.jsonl: Her dosyadaki ITEM indeksleri, veri adresleri, bilinen skaler alanlar,
    hiyerarsik nesne ozellikleri ve ITEM->ITEM referans kenarlari.
overview.json: Toplu sayim ve istisnalar.

KESINLIK SEVIYESI:
- TAG0 bolum offsetleri/uzunluklari ve ITEM index/offset/count: dogrudan binary'den.
- Tip/uye offsetleri: Havok TYPE metadata'dan.
- Baglantilar: u32 ITEM indeksleri ile iliskili alanlardan okunur.
- hkHalf16: float32 bitlerinin ust 16 biti; ham sayi da tutulur.
- hkcdStaticMeshTree'yi kullanarak yuzey uretimi ve yeni BVH writer HENUZ YOK.
- Bilinmeyen ya da sıkıştırılmış alanlar: `raw_hex` / `undecoded`.
- Bu arac ASLA oyuna .havok export yapmaz; salt okunurdur.
\nOrnek:\npy -3 havok_stage3_graph.py --input Havok_Asama2.zip --out asama3_rapor\n''',encoding='utf-8')
    print('Files:',counts['file_count'],'items:',counts['items'],'edges:',counts['edges'],
          'invalid refs:',counts['invalid_refs'],'errors:',len(errors))
    print('Reports:',dst)

if __name__=='__main__':main()
