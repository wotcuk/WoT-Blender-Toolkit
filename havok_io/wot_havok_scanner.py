#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""World of Tanks Havok 2020 Tagfile inventory scanner (read-only).

Python 3.9+, standard library only. Does not overwrite game files.
Enumerates TAG0/TYPE/INDX chunks, reflection types, members, ITEM offsets, PTCH,
and optionally observed values. Retains all source data untouched. Not a serializer.
"""
from __future__ import annotations
import argparse
import collections
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import struct
import sys
import time
import zipfile

KIND = ('void','opaque','bool','string','int','float','pointer','class','array','tuple')
CONTAINERS = {'TAG0','TYPE','INDX'}
MAX_SECTIONS = 100_000

class ParseError(Exception):
    pass

class Cursor:
    __slots__=('blob','pos','end')
    def __init__(self, blob, start, end):
        self.blob,self.pos,self.end=blob,start,end
    def packed(self):
        p=self.pos
        if p >= self.end: raise ParseError('packed integer runs beyond section at 0x%x'%p)
        x=self.blob[p]
        if x<0x80:n,mask,skip=1,0x7f,0
        elif x<0xc0:n,mask,skip=2,0x3fff,0
        elif x<0xe0:n,mask,skip=3,0x1fffff,0
        elif x<0xe8:n,mask,skip=4,0xfffffff,0
        elif x<0xf0:n,mask,skip=5,0x7ffffffff,0
        elif x<0xf8:n,mask,skip=8,0x7ffffffffffffff,0
        else:n,mask,skip=9,0xffffffffffffffff,1
        if p+n>self.end: raise ParseError('truncated packed integer at 0x%x'%p)
        self.pos=p+n
        return int.from_bytes(self.blob[p+skip:p+n],'big')&mask
    def u32le(self):
        if self.pos+4>self.end: raise ParseError('truncated u32 at 0x%x'%self.pos)
        z=struct.unpack_from('<I',self.blob,self.pos)[0]
        self.pos+=4
        return z


def text_strings(b, start, end):
    raw=b[start:end]
    return [v.decode('utf-8','replace') for v in raw.split(b'\0')[:-1]]


def get_sections(b):
    result=[]
    def walk(st,end,level,parent):
        if level>20: raise ParseError('excessive section nesting')
        off=st
        while off<end:
            if off+8>end: raise ParseError('unparsed trailing %d bytes at 0x%x'%(end-off,off))
            head,tag=struct.unpack_from('>I4s',b,off)
            size=head&0x3fffffff
            if size<8 or off+size>end: raise ParseError('invalid section at 0x%x size %d parent_end 0x%x'%(off,size,end))
            name=tag.decode('ascii','replace')
            entry={'tag':name,'header_offset':off,'payload_offset':off+8,'payload_bytes':size-8,
                   'end_offset':off+size,'size_bytes':size,'flag_bits':head>>30,'parent':parent,'level':level}
            result.append(entry)
            if len(result)>MAX_SECTIONS: raise ParseError('too many sections')
            if head>>30==0:walk(off+8,off+size,level+1,name)
            off+=size
    walk(0,len(b),0,None)
    if not result or result[0]['tag']!='TAG0': raise ParseError('not a TAG0 Havok Tagfile')
    if result[0]['end_offset']!=len(b):raise ParseError('file has bytes after main TAG0')
    return result


def variant_key(t,types):
    # type-name plus template args, by type's local references
    items=[]
    for param in t['templates']:
        nm=param['name']
        value=param['value']
        if nm.startswith('t') and 0<value<len(types):
            value=types[value]['name']
        items.append((nm,value))
    return t['name']+'<'+','.join('%s=%s'%(a,v) for a,v in items)+'>' if items else t['name']


def parse_types(b, smap):
    missing=[n for n in ('TST1','TNA1','FST1','TBDY') if n not in smap]
    if missing:raise ParseError('missing type sections: '+','.join(missing))
    tn=text_strings(b, smap['TST1']['payload_offset'],smap['TST1']['end_offset'])
    fn=text_strings(b, smap['FST1']['payload_offset'],smap['FST1']['end_offset'])
    s=smap['TNA1'];r=Cursor(b,s['payload_offset'],s['end_offset'])
    count=r.packed()
    if count>1_000_000:raise ParseError('suspicious type count %d'%count)
    types=[{'index':0,'name':'<void>','templates':[],'members':[]}]
    for i in range(1,count):
        start=r.pos
        name_idx=r.packed(); ntemp=r.packed()
        if name_idx>=len(tn) or ntemp>200:raise ParseError('bad type name or template count at %d'%i)
        args=[]
        for _ in range(ntemp):
            nm=r.packed();v=r.packed()
            if nm>=len(tn):raise ParseError('template name out of range at %d'%i)
            args.append({'name':tn[nm],'value':v})
        types.append({'index':i,'name':tn[name_idx],'name_string_index':name_idx,
                      'templates':args,'members':[],'tna1_offset':start,'tna1_bytes':r.pos-start})
    tna_tail=b[r.pos:s['end_offset']]
    s=smap['TBDY'];r=Cursor(b,s['payload_offset'],s['end_offset'])
    seen=[]
    while r.pos<s['end_offset']:
        begin=r.pos
        i=r.packed()
        if i==0:continue  # zero byte padding, also raw span retained
        if i>=len(types):raise ParseError('TBDY type index %d exceeds TNA1 at 0x%x'%(i,begin))
        t=types[i]
        t['tbdy_offset']=begin
        parent=r.packed(); opt=r.packed()
        if parent>=len(types):raise ParseError('invalid parent at 0x%x'%begin)
        t['parent']=parent;t['options']=opt
        if opt&1:t['format']=r.packed()
        if opt&2:t['subtype']=r.packed()
        if opt&4:t['version']=r.packed()
        if opt&8:t['size']=r.packed();t['align']=r.packed()
        if opt&16:t['flags']=r.packed()
        if opt&32:
            raw_count=r.packed()
            # Observed in WoT 2020: member-count word includes metadata in upper bits.
            # Lower 16 bits match the count of following member records. Preserve both.
            n=raw_count&0xffff
            if n>10_000:raise ParseError('huge member count %d at 0x%x'%(n,begin))
            t['member_count_raw']=raw_count
            t['member_count_high_bits']=raw_count>>16
            for _ in range(n):
                name=r.packed();flags=r.packed()
                extra=r.packed() if flags&0x80 else None
                rel=r.packed(); type_id=r.packed()
                if name>=len(fn) or type_id>=len(types):
                    raise ParseError('invalid member at 0x%x'%begin)
                t['members'].append({'name':fn[name],'field_string_index':name,'flags':flags,
                     'extra':extra,'offset':rel,'type_index':type_id,'type':types[type_id]['name']})
        if opt&64:
            count_if=r.packed()
            if count_if>10000:raise ParseError('suspicious interface count at 0x%x'%begin)
            t['interfaces']=[{'type_index':r.packed(),'value':r.packed()} for _ in range(count_if)]
        if opt&128:t['attribute']=r.packed()
        t['tbdy_bytes']=r.pos-begin
        seen.append(i)
    for t in types[1:]:
        t['signature']=variant_key(t,types)
        fmt=effective(t,'format',types,0)
        t['resolved_format']=fmt
        t['kind']=KIND[fmt&0x1f] if (fmt&0x1f)<len(KIND) else 'kind_%d'%(fmt&31)
        t['resolved_size']=effective(t,'size',types,None)
    return types, {'type_names':len(tn),'field_names':len(fn), 'type_count_including_void':count,
                   'tna1_padding_bytes':len(tna_tail),'tna1_padding_hex':tna_tail.hex(),
                   'types_with_bodies':len(seen),'type_strings':tn,'field_strings':fn}


def effective(t,key,types,default=None):
    visited=set()
    while t is not None and t['index'] not in visited:
        visited.add(t['index'])
        if key in t and (key!='format' or t[key]):return t[key]
        idx=t.get('parent',0)
        t=types[idx] if idx and idx<len(types) else None
    return default


def all_members(t,types):
    chain=[];seen=set()
    while t is not None and t['index'] not in seen:
        seen.add(t['index']);chain.append(t)
        idx=t.get('parent',0)
        t=types[idx] if idx and idx<len(types) else None
    out=[]
    for t in reversed(chain):out.extend(t['members'])
    return out


def parse_items(b,smap,types):
    if 'ITEM' not in smap or 'DATA' not in smap: raise ParseError('missing ITEM or DATA')
    item=smap['ITEM']; data=smap['DATA']; n=item['payload_bytes']
    if n%12: raise ParseError('ITEM section size not multiple of 12')
    items=[]
    for i,off in enumerate(range(item['payload_offset'],item['end_offset'],12)):
        fl,pos,count=struct.unpack_from('<III',b,off)
        tid=fl&0xffffff;flag=fl>>24
        t=types[tid] if tid<len(types) else None
        stride=t.get('resolved_size') if t else None
        estimate=stride*count if isinstance(stride,int) else None
        # DATA offset is local to DATA payload, not the file start.
        begin=data['payload_offset']+pos
        fits=pos<=data['payload_bytes'] and (estimate is None or pos+estimate<=data['payload_bytes'])
        items.append({'index':i,'item_record_offset':off,'type_index':tid,
             'type':t['name'] if t else '<INVALID TYPE>','signature':t.get('signature','<void>') if t else '<INVALID>',
             'flags':flag,'data_offset_relative':pos,'data_offset_absolute':begin,
             'count':count,'stride_bytes':stride,'estimated_bytes':estimate,'estimated_end_absolute':begin+estimate if estimate is not None else None,
             'estimated_within_DATA':fits})
    return items


def parse_ptch(b,smap):
    if 'PTCH' not in smap:return [], {'present':False,'record_count':0}
    sec=smap['PTCH'];p=sec['payload_offset'];end=sec['end_offset'];groups=[]
    while p<end:
        if p+8>end:raise ParseError('truncated PTCH group')
        type_idx,count=struct.unpack_from('<II',b,p);p+=8
        if count>(end-p)//4:raise ParseError('invalid PTCH group count')
        offs=[struct.unpack_from('<I',b,p+4*i)[0] for i in range(count)]
        groups.append({'type_index':type_idx,'count':count,'data_offsets':offs})
        p+=count*4
    return groups,{'present':True,'record_count':len(groups),'pointer_site_count':sum(x['count'] for x in groups)}


def safe_scalar(blob,abs_off,t,types,data_start,data_end):
    """Preview only. References hold item indices; no dereference/exec."""
    size=effective(t,'size',types,None)
    fmt=effective(t,'format',types,0); kind=fmt&31
    if size is None or not 0<=size<=128 or abs_off<data_start or abs_off+size>data_end:return None
    if kind==2:return bool(blob[abs_off])
    if kind==4 and size in (1,2,4,8):return int.from_bytes(blob[abs_off:abs_off+size],'little',signed=bool(fmt&0x200))
    if kind==5 and size in (4,8):
        value=struct.unpack_from('<f' if size==4 else '<d',blob,abs_off)[0]
        return value if math.isfinite(value) else repr(value)
    if kind in (3,6,8) and not (fmt&0x20) and size>=4:
        return {'item_index':struct.unpack_from('<I',blob,abs_off)[0]}
    if kind==2:return bool(blob[abs_off])
    if kind in (9,8) and (kind==9 or fmt&0x20):
        subtype=effective(t,'subtype',types,None)
        if isinstance(subtype,int) and 0<subtype<len(types):
            et=types[subtype];stride=effective(et,'size',types,None);cnt=fmt>>8
            if stride and 0<cnt<=16 and stride*cnt<=size:
                return [safe_scalar(blob,abs_off+j*stride,et,types,data_start,data_end) for j in range(cnt)]
    return {'raw_hex':blob[abs_off:abs_off+min(size,32)].hex(), 'total_bytes':size}


def inspect_data_coverage(blob, items, data_start, data_len):
    spans=[]
    for it in items:
        length=it['estimated_bytes']
        if not it['estimated_within_DATA'] or not isinstance(length,int) or length<=0:continue
        a=it['data_offset_relative'];spans.append((a,a+length))
    spans.sort()
    cursor=0;covered=0;overlap_bytes=0;gaps=[]
    for start,end in spans:
        if start>cursor:
            gaps.append({'offset_relative':cursor,'offset_absolute':data_start+cursor,
                         'size_bytes':start-cursor,'hex_preview':blob[data_start+cursor:data_start+min(start,cursor+48)].hex()})
            covered+=end-start
            cursor=end
        else:
            overlap_bytes+=max(0,min(end,cursor)-start)
            if end>cursor:covered+=end-cursor;cursor=end
    if cursor<data_len:
        gaps.append({'offset_relative':cursor,'offset_absolute':data_start+cursor,
                     'size_bytes':data_len-cursor,'hex_preview':blob[data_start+cursor:data_start+min(data_len,cursor+48)].hex()})
    return {'covered_bytes_by_estimated_items':covered,'DATA_bytes':data_len,
            'coverage_fraction':round(covered/data_len,6) if data_len else 1,
            'overlapping_item_bytes':overlap_bytes,'gap_count':len(gaps),'gaps':gaps}


def inspect_one(blob,location,with_values=True,max_value_objects=50000):
    sections=get_sections(blob)
    smap={s['tag']:s for s in sections}
    data=smap.get('DATA')
    if not data:raise ParseError('no DATA section')
    types,tinfo=parse_types(blob,smap)
    items=parse_items(blob,smap,types)
    ptch,ptch_meta=parse_ptch(blob,smap)
    coverage=inspect_data_coverage(blob,items,data['payload_offset'],data['payload_bytes'])
    sdk=smap.get('SDKV')
    sdk_str=blob[sdk['payload_offset']:sdk['end_offset']].decode('ascii','replace') if sdk else None
    value_stats=collections.defaultdict(lambda:{'observed_objects':0,'observed_values':0,'examples':[], 'min':None,'max':None})
    examined=0; skipped=0; unknown_types=0
    if with_values:
        for item in items[1:]:
            ti=item['type_index'];count=item['count']
            if not (0<ti<len(types)) or not count:continue
            t=types[ti]
            if t['kind']!='class': continue
            stride=t['resolved_size']
            if not stride or not item['estimated_within_DATA']:continue
            members=all_members(t,types)
            for j in range(count):
                if examined>=max_value_objects:skipped+=count-j;break
                examined+=1
                base=item['data_offset_absolute']+j*stride
                for m in members:
                    mt=types[m['type_index']]
                    if m['offset']>=stride:continue
                    val=safe_scalar(blob,base+m['offset'],mt,types,data['payload_offset'],data['end_offset'])
                    if val is None:continue
                    key=(t['signature'],m['name'],m['offset'],mt['signature'])
                    st=value_stats[key];st['observed_values']+=1
                    sample=json.dumps(val,ensure_ascii=False,sort_keys=True)
                    if sample not in st['examples'] and len(st['examples'])<10:st['examples'].append(sample)
                    if isinstance(val,(int,float)) and not isinstance(val,bool):
                        st['min']=min(st['min'],val) if st['min'] is not None else val
                        st['max']=max(st['max'],val) if st['max'] is not None else val
    filesum={'location':location,'bytes':len(blob),'sha256':hashlib.sha256(blob).hexdigest(),
         'sdk':sdk_str,'sections':sections,'type_count':len(types)-1,'type_bodies':tinfo['types_with_bodies'],
         'field_name_count':tinfo['field_names'],'item_count':len(items),
         'items_by_flags':dict(collections.Counter(str(i['flags']) for i in items)),
         'items_with_invalid_type':sum(i['type_index']>=len(types) for i in items),
         'items_outside_DATA':sum(not i['estimated_within_DATA'] for i in items),
         'ptch':ptch_meta,'data_coverage':coverage,'value_objects_inspected':examined,'value_objects_skipped_by_limit':skipped,
         'types':types, 'items':items,'ptch_groups':ptch,
         'value_stats':[{'owner':k[0],'field':k[1],'offset':k[2], 'field_type':k[3],**v} for k,v in value_stats.items()],
         'type_table_metadata':{k:v for k,v in tinfo.items() if not k.endswith('_strings')}}
    return filesum


def scan_sources(source,include_packages,max_file_bytes):
    """Yield (location, bytes) lazily. Archives opened read-only."""
    root=Path(source)
    if root.is_file():
        if root.suffix.lower()=='.havok':
            if root.stat().st_size<=max_file_bytes:yield str(root),root.read_bytes()
            return
        choices=[root]
    elif root.is_dir():
        choices=[]
        for dirpath,ds,fs in os.walk(root):
            ds[:]=[d for d in ds if not d.lower().startswith(('.',))]
            for name in fs:
                p=Path(dirpath)/name
                ext=p.suffix.lower()
                if ext=='.havok':
                    try:
                        if p.stat().st_size<=max_file_bytes:yield str(p),p.read_bytes()
                    except OSError:pass
                if include_packages and ext in ('.pkg','.wotmod','.zip'):choices.append(p)
    else:raise FileNotFoundError(source)
    for pack in choices:
        try:
            with zipfile.ZipFile(pack,'r') as z:
                for info in z.infolist():
                    if not info.is_dir() and info.filename.lower().endswith('.havok') and info.file_size<=max_file_bytes:
                        try:yield str(pack)+' :: '+info.filename,z.read(info)
                        except (RuntimeError,zipfile.BadZipFile,OSError) as exc:
                            print('[WARN] cannot extract %s :: %s: %s'%(pack,info.filename,exc),file=sys.stderr)
        except (zipfile.BadZipFile,OSError,RuntimeError) as exc:
            print('[WARN] cannot open archive %s: %s'%(pack,exc),file=sys.stderr)


def write_csv_header(path,header):
    fp=open(path,'w',encoding='utf-8',newline='')
    w=csv.writer(fp);w.writerow(header)
    return fp,w


def summarize(input_path,outdir,include_packages,max_file_mb,with_values,max_value_objects,include_full_json=False):
    out=Path(outdir);out.mkdir(parents=True,exist_ok=True)
    files=[];types=collections.defaultdict(lambda:{'file_count':0,'item_count':0,'object_count':0,'sizes':set(),'formats':set(),'parents':set(),'sdk':set()})
    members=collections.defaultdict(lambda:{'files':0,'offsets':set(),'flags':set(),'versions':set(),'types':set()})
    tags=collections.defaultdict(lambda:{'files':0,'lengths':collections.Counter(),'flags':collections.Counter()})
    value_aggregate=collections.defaultdict(lambda:{'files':0,'observations':0,'min':None,'max':None,'examples':[]})
    failures=[];found=0;good=0; total_items=0; t0=time.time()
    with open(out/'files.jsonl','w',encoding='utf-8') as files_json, \
         open(out/'type_schemas.jsonl','w',encoding='utf-8') as types_json, \
         open(out/'sample_values.jsonl','w',encoding='utf-8') as vals_json, \
         open(out/'problems.jsonl','w',encoding='utf-8') as err_json:
        fp_item,w_item=write_csv_header(out/'items.csv', ['file','item_index','item_record_offset_hex','type_index','type','type_signature','flags_hex','data_rel_hex','data_abs_hex','count','stride_bytes','estimated_bytes','estimated_end_hex','fits_DATA'])
        fp_section,w_sec=write_csv_header(out/'sections.csv',['file','tag','parent','depth','flags','header_offset_hex','payload_offset_hex','payload_bytes','end_hex'])
        fp_gaps,w_gaps=write_csv_header(out/'data_gaps.csv',['file','relative_offset_hex','absolute_offset_hex','bytes','hex_preview'])
        fp_fields,w_fields=write_csv_header(out/'fields.csv',['file','type_index','owner_signature','type_body_offset_hex','field','member_offset','member_type','member_type_index','field_flags_hex','extra'])
        try:
            for loc,blob in scan_sources(input_path,include_packages,int(max_file_mb*1024*1024)):
                found+=1
                try:rep=inspect_one(blob,loc,with_values,max_value_objects)
                except Exception as e:
                    issue={'file':loc,'error':str(e),'bytes':len(blob)}
                    failures.append(issue);err_json.write(json.dumps(issue,ensure_ascii=False)+'\n')
                    if found%25==0:print('files checked',found,'valid',good,'failures',len(failures),flush=True)
                    continue
                good+=1;total_items+=rep['item_count']
                compact={k:v for k,v in rep.items() if k not in ('types','items','ptch_groups','value_stats')}
                compact['ptch_groups']=rep['ptch_groups']
                files_json.write(json.dumps(compact,ensure_ascii=False)+'\n')
                types_json.write(json.dumps({'file':loc,'sdk':rep['sdk'],'types':rep['types']},ensure_ascii=False)+'\n')
                if rep['value_stats']:
                    vals_json.write(json.dumps({'file':loc,'values':rep['value_stats']},ensure_ascii=False)+'\n')
                    for vv in rep['value_stats']:
                        key=(vv['owner'],vv['field'],vv['offset'],vv['field_type'])
                        stat=value_aggregate[key]
                        stat['files']+=1
                        stat['observations']+=vv['observed_values']
                        for v in vv['examples']:
                            if v not in stat['examples'] and len(stat['examples'])<20:stat['examples'].append(v)
                        for k in ('min','max'):
                            if vv[k] is not None:
                                if stat[k] is None:stat[k]=vv[k]
                                elif k=='min':stat[k]=min(stat[k],vv[k])
                                else:stat[k]=max(stat[k],vv[k])
                item_counts=collections.Counter(x['signature'] for x in rep['items'][1:])
                obj_counts=collections.Counter()
                for x in rep['items'][1:]:obj_counts[x['signature']]+=x['count']
                for g in rep['data_coverage']['gaps']:
                    w_gaps.writerow([loc,hex(g['offset_relative']),hex(g['offset_absolute']),g['size_bytes'],g['hex_preview']])
                for s in rep['sections']:
                    w_sec.writerow([loc,s['tag'],s['parent'],s['level'],s['flag_bits'],hex(s['header_offset']),hex(s['payload_offset']),s['payload_bytes'],hex(s['end_offset'])])
                    v=tags[s['tag']];v['files']+=1;v['lengths'][s['payload_bytes']]+=1;v['flags'][s['flag_bits']]+=1
                for it in rep['items']:
                    w_item.writerow([loc,it['index'],hex(it['item_record_offset']),it['type_index'],it['type'],it['signature'],hex(it['flags']),hex(it['data_offset_relative']),hex(it['data_offset_absolute']),it['count'],it['stride_bytes'],it['estimated_bytes'],hex(it['estimated_end_absolute']) if it['estimated_end_absolute'] is not None else '',it['estimated_within_DATA']])
                for t in rep['types'][1:]:
                    sig=t['signature']; agg=types[sig]
                    agg['file_count']+=1;agg['item_count']+=item_counts[sig];agg['object_count']+=obj_counts[sig]
                    if t['resolved_size'] is not None:agg['sizes'].add(t['resolved_size'])
                    agg['formats'].add(t['resolved_format']);agg['sdk'].add(rep['sdk'])
                    if 'parent' in t:agg['parents'].add(rep['types'][t['parent']]['name'])
                    for m in t['members']:
                        w_fields.writerow([loc,t['index'],sig,hex(t.get('tbdy_offset',0)),m['name'],m['offset'],m['type'],m['type_index'],hex(m['flags']),m['extra']])
                        mk=(sig,m['name']);ma=members[mk];ma['files']+=1;ma['offsets'].add(m['offset']);ma['flags'].add(m['flags']);ma['versions'].add(t.get('version'));ma['types'].add(m['type'])
                if found%25==0:print('files checked',found,'valid',good,'failures',len(failures),'elapsed %.1fs'%(time.time()-t0),flush=True)
        finally:
            fp_item.close();fp_section.close();fp_fields.close();fp_gaps.close()
    aggregated_types=[]
    for key,x in sorted(types.items()):
        aggregated_types.append({'signature':key, 'files':x['file_count'],'items':x['item_count'],
           'elements':x['object_count'],'sizes':sorted(x['sizes']),'formats':sorted(x['formats']),
           'sdk':sorted(x['sdk']),'parents':sorted(x['parents'])})
    aggregated_members=[]
    for (owner,field),x in sorted(members.items()):
        aggregated_members.append({'owner':owner,'field':field,'files':x['files'],
          'offsets':sorted(x['offsets']),'flags':sorted(x['flags']),'versions':sorted(str(v) for v in x['versions']),
          'field_types':sorted(x['types'])})
    values_summary=[{'owner':k[0],'field':k[1],'offset':k[2],'field_type':k[3],**v} for k,v in sorted(value_aggregate.items())]
    tag_summaries={k:{'occurrences':v['files'],'flags':dict(v['flags']),
         'min_payload':min(v['lengths']), 'max_payload':max(v['lengths']),
         'distinct_payload_lengths':len(v['lengths']), 'common_sizes':v['lengths'].most_common(15)} for k,v in sorted(tags.items())}
    summary={'scan_input':str(input_path),'created_local':time.strftime('%Y-%m-%d %H:%M:%S'),
      'files_detected':found,'files_parsed':good,'files_failed':len(failures),'total_items':total_items,
      'distinct_type_signatures':len(types),'distinct_named_fields':len(members),'section_kinds':tag_summaries,
      'type_variants':aggregated_types,'field_variants':aggregated_members,'value_variants':values_summary,
      'errors':failures[:200],'elapsed_sec':round(time.time()-t0,2),
      'note':'Inventory is metadata-complete for successfully parsed TAG0 files. Scalar values are previews only; unknown object layouts, shape compression and pointers are NOT fully decoded. The original files are NEVER modified.'}
    (out/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    with open(out/'type_variants.csv','w',newline='',encoding='utf-8') as f:
        w=csv.writer(f);w.writerow(['type_signature','files','item_records','elements','sizes','formats','sdk','parents'])
        for x in aggregated_types:w.writerow([x['signature'],x['files'],x['items'],x['elements'],repr(x['sizes']),repr(x['formats']),repr(x['sdk']),repr(x['parents'])])
    with open(out/'member_variants.csv','w',newline='',encoding='utf-8') as f:
        w=csv.writer(f);w.writerow(['owner','member','files','offsets','flags','field_types','versions'])
        for x in aggregated_members:w.writerow([x['owner'],x['field'],x['files'],repr(x['offsets']),repr(x['flags']),repr(x['field_types']),repr(x['versions'])])
    with open(out/'value_variants.csv','w',newline='',encoding='utf-8') as f:
        w=csv.writer(f);w.writerow(['owner','field','offset','field_type','files_sampled','observations','min','max','sample_values_json'])
        for x in values_summary:w.writerow([x['owner'],x['field'],x['offset'],x['field_type'],x['files'],x['observations'],x['min'],x['max'],json.dumps(x['examples'],ensure_ascii=False)])
    write_html(out/'index.html',summary)
    (out/'README_TR.txt').write_text('''WoT Havok TARAYICI - RAPOR ACIKLAMASI

summary.json          Butun taramanin sinif/alan/bolum varyasyonlari
files.jsonl           Her dosyanin SDK, SHA256, bolum offsetleri, PTCH ve sayilari
sections.csv          Dosyadaki TUM TAG0/SDKV/DATA/TYPE/... bolumlerinin boyut/offsetleri
items.csv             TUM ITEM kayitlari: type, offset, count, hesaplanan alan
fields.csv            Her dosyanin her TBDY type uyesinin alan ofseti ve tipi
data_gaps.csv        ITEM alanlariyla kapsanmayan DATA araliklari; cogunlukla padding olabilir
type_schemas.jsonl    TNA1 + TBDY tip semasi, tam tablo (dosya basina satir)
type_variants.csv     Oyunda gorulen sinif/tip varyasyonlari
member_variants.csv   Oyunda gorulen uye offset/tip/flag varyasyonlari
sample_values.jsonl   Opsiyonel incelenen scalar degerleri/ornekler
value_variants.csv     Scalar alanlarin gozlenen tum dosyalardaki min/max ve ornekleri
index.html             Internet gerekmeden acilabilen interaktif rapor
problems.jsonl        Parse edilemeyen dosyalar

NOT: ITEM estimated_bytes resolved stride*count ile hesaplanir. Nihai gercek
veri uzunlugu/hiyerarsisi anlamina gelmeyebilir; farkliliklari analiz edin.
Tarayici, bilinmeyen Havok class verilerini genel sekilde tamamen decode edemez.
PTCH yoksa reference/patch bilgisi yok varsayilmamalidir.
Degisik dosyalari yeniden Havok'a yazma/export yetenegi HENUZ YOKTUR.

Orijinal dosyalarla ilgili herhangi bir yazma islemi yapilmaz.
''',encoding='utf-8')
    print('Finished:',found,'found,',good,'parsed,',len(failures),'failed,',len(types),'types,',len(members),'named fields')
    print('Reports:',out.resolve())
    return summary


def write_html(path, data):
    # Self-contained, no external assets or network. JSON is escaped before being embedded.
    payload=json.dumps(data,ensure_ascii=False).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
    html="""<!doctype html><html lang="tr"><head><meta charset="utf-8"/>
    <title>WoT Havok Scanner</title><style>
    :root{font-family:system-ui,Segoe UI,sans-serif;color-scheme:dark;}
    body{margin:28px auto;max-width:1250px;padding:0 20px;background:#141820;color:#e8ecf5}
    h1{font-size:1.6rem}h2{font-size:1.2rem;margin-top:28px}input,select{background:#222936;color:white;border:1px solid #445067;padding:10px;border-radius:7px}
    .stats{display:flex;gap:12px;flex-wrap:wrap}.stat{background:#232b38;border:1px solid #3c4658;border-radius:10px;padding:14px 22px}
    .stat b{display:block;font-size:1.5rem}.stat span{color:#aab5c8;font-size:.83rem}
    .toolbar{display:flex;gap:10px;margin:14px 0;flex-wrap:wrap}input{flex:1;min-width:220px}
    table{border-collapse:collapse;width:100%;font-size:13px}th,td{padding:8px 10px;text-align:left;border-bottom:1px solid #39404b;overflow-wrap:anywhere}
    th{position:sticky;top:0;background:#222936}tr:hover{background:#252c37}.scroll{max-height:560px;overflow:auto;border:1px solid #39404b;border-radius:10px}
    code{color:#acd4ff}.hint{color:#aab5c8;font-size:.9rem}.bad{color:#ffb1ae}
    </style></head><body>
    <h1>WoT Havok / Tagfile tarama raporu</h1>
    <p class="hint">Orijinal dosyalar değişmedi. Bu rapor, tip şemasını ve dosya offsetlerini gösterir; tüm fizik verisi çözümlendiği anlamına gelmez.</p>
    <div class="stats" id="stats"></div>
    <div class="toolbar"><select id="view"><option value="type_variants">Tipler</option><option value="field_variants">Alanlar</option><option value="value_variants">Değer varyasyonları</option><option value="section_kinds">Bölümler</option><option value="errors">Hatalar</option></select><input id="q" placeholder="Tip, sınıf veya üye ara..."/><span id="num" class="hint"></span></div>
    <div class="scroll"><table><thead id="head"></thead><tbody id="body"></tbody></table></div>
    <h2>Nasıl devam etmeli?</h2><p class="hint">Tiplerin gerçek offsetleri: <code>fields.csv</code>. Tek tek ITEM offsetleri: <code>items.csv</code>. Dosya bazlı tam reflection: <code>type_schemas.jsonl</code>.</p>
    <script>const DATA=__PAYLOAD__;
    const byId=x=>document.getElementById(x);
    for(const [label,val] of [['Dosyalar',DATA.files_parsed],['Tip varyasyonları',DATA.distinct_type_signatures],['Alan varyasyonları',DATA.distinct_named_fields],['ITEM toplamı',DATA.total_items],['Hata',DATA.files_failed]]){
      const d=document.createElement('div');d.className='stat';const b=document.createElement('b');b.textContent=val.toLocaleString('tr-TR');const s=document.createElement('span');s.textContent=label;d.append(b,s);byId('stats').append(d);
    }
    function rows(){const v=byId('view').value;const q=byId('q').value.toLocaleLowerCase('tr');
      let src=v==='section_kinds'?Object.entries(DATA.section_kinds).map(([tag,info])=>({tag,...info})):DATA[v]||[];
      const all=src.filter(x=>JSON.stringify(x).toLocaleLowerCase('tr').includes(q));byId('num').textContent=all.length+' sonuç';
      let cols=v==='type_variants'?['signature','files','items','elements','sizes','formats']:v==='field_variants'?['owner','field','offsets','flags','field_types','files']:v==='value_variants'?['owner','field','offset','field_type','observations','min','max','examples']:v==='section_kinds'?['tag','occurrences','min_payload','max_payload','distinct_payload_lengths']:['file','error'];
      const h=byId('head');h.replaceChildren();const tr=document.createElement('tr');cols.forEach(c=>{const th=document.createElement('th');th.textContent=c;tr.append(th)});h.append(tr);
      const body=byId('body');body.replaceChildren();const lim=1000;
      all.slice(0,lim).forEach(obj=>{const tr=document.createElement('tr');cols.forEach(k=>{const td=document.createElement('td');td.textContent=typeof obj[k]==='object'?JSON.stringify(obj[k]):String(obj[k]??'');tr.append(td)});body.append(tr)});
      if(all.length>lim)byId('num').textContent+=' (ilk '+lim+' gösteriliyor)';
    }
    byId('view').onchange=rows;byId('q').oninput=rows;rows();
    </script></body></html>""".replace('__PAYLOAD__',payload)
    path.write_text(html,encoding='utf-8')


def main():
    a=argparse.ArgumentParser(description='WoT Havok Tagfile forensic scanner (read-only)')
    group=a.add_mutually_exclusive_group(required=True)
    group.add_argument('--wot',help='WoT game installation folder, scans all .pkg and loose .havok recursively')
    group.add_argument('--input',help='one .havok, one .pkg, or a directory')
    a.add_argument('--out',default='havok_scan_reports',help='output report directory')
    a.add_argument('--max-file-mb',type=float,default=256,help='skip huge .havok files')
    a.add_argument('--no-values',action='store_true',help='disable scalar field value sampling for speed')
    a.add_argument('--value-limit',type=int,default=50000,help='max class-object instances inspected per file; raise for detailed scans')
    a.add_argument('--no-archives',action='store_true',help='only scan loose .havok files')
    x=a.parse_args()
    if not Path(x.wot or x.input).exists():a.error('input path not found')
    summarize(x.wot or x.input,x.out,not x.no_archives,x.max_file_mb,not x.no_values,max(x.value_limit,0))

if __name__=='__main__':main()
