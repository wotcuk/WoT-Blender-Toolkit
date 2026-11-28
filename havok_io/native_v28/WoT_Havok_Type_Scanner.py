#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""WoT Havok TYPE inventory V2. Python 3.9+, standard library, read-only.
Uses the TAG0 reader from the supplied io_bigworld_model addon.
Input: Blender addon Game Path when available, otherwise --wot/--input.
Writes a new report ZIP next to this script.
"""
from __future__ import annotations
import argparse, collections, csv, hashlib, json, os, struct, sys, time, zipfile
from pathlib import Path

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
        if opt & ~255: raise ParseError('unsupported TBDY options 0x%x at 0x%x'%(opt,begin))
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



def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True,
                                     separators=(',', ':')).encode('ascii')).hexdigest()


def rooted_layout(types, root):
    """Canonical rooted reflection graph, independent of file-local TYPE indices.
    Ordered links preserve member/template order; cycles use local canonical IDs.
    Includes transitive dependencies, not just name and byte size.
    """
    order = [root]
    ids = {root: 0}
    def ref(index):
        if index == 0: return None
        if not isinstance(index, int) or not 0 < index < len(types):
            raise ParseError('invalid TYPE reference %r' % index)
        if index not in ids:
            ids[index] = len(order)
            order.append(index)
        return ids[index]
    nodes = []
    for i in order:
        t = types[i]
        node = {k:t[k] for k in ('name','options','format','version','size','align',
                  'flags','member_count_raw','attribute','resolved_size','resolved_format') if k in t}
        node['parent'] = ref(t.get('parent',0))
        node['subtype'] = ref(t.get('subtype',0))
        node['templates'] = [[a['name'], 'type' if a['name'].startswith('t') else 'value',
            ref(a['value']) if a['name'].startswith('t') else a['value']] for a in t['templates']]
        node['members'] = [[m['name'],m['flags'],m['extra'],m['offset'],ref(m['type_index'])]
                           for m in t['members']]
        node['interfaces'] = [[ref(x['type_index']), x['value']] for x in t.get('interfaces',[])]
        nodes.append(node)
    return digest(nodes)


def jsonline(fp, obj):
    fp.write(json.dumps(obj, ensure_ascii=True, separators=(',',':'))+'\n')


def dump(path, obj):
    with path.open('w',encoding='utf-8') as fp:
        json.dump(obj,fp,ensure_ascii=True,indent=2)


def sources(root, report_dir, max_bytes, errors, stats, archives=True):
    """No extraction to disk. Report every failed read or skipped file."""
    def issue(location, message, kind):
        stats[kind] += 1
        jsonline(errors,{'location':str(location),'kind':kind,'error':str(message)})
    def loose(p):
        stats['havok_found'] += 1
        try:
            if max_bytes and p.stat().st_size>max_bytes:
                issue(p,'size exceeds --max-file-mb','size_skipped'); return
            yield str(p),p.read_bytes()
        except OSError as e: issue(p,e,'read_failed')
    def archive(p):
        stats['archives_seen'] += 1
        try:
            with zipfile.ZipFile(p,'r') as z:
                stats['archives_opened'] += 1
                for info in z.infolist():
                    if info.is_dir() or not info.filename.lower().endswith('.havok'): continue
                    loc=str(p)+' :: '+info.filename
                    stats['havok_found']+=1
                    if max_bytes and info.file_size>max_bytes:
                        issue(loc,'size exceeds --max-file-mb','size_skipped'); continue
                    try: blob=z.read(info)
                    except Exception as e: issue(loc,e,'read_failed'); continue
                    yield loc,blob
        except (OSError,zipfile.BadZipFile,RuntimeError,NotImplementedError) as e:
            issue(p,e,'archive_failed')
    if root.is_file():
        if root.suffix.lower()=='.havok': yield from loose(root)
        else: yield from archive(root)
        return
    def walk_error(e): issue(getattr(e,'filename',root),e,'walk_failed')
    for dp,ds,fs in os.walk(root,onerror=walk_error,followlinks=False):
        ds[:]=sorted(d for d in ds if (Path(dp)/d).resolve()!=report_dir.resolve())
        for name in sorted(fs):
            p=Path(dp)/name; ext=p.suffix.lower()
            if ext=='.havok': yield from loose(p)
            elif archives and ext in ('.pkg','.wotmod','.zip'): yield from archive(p)


def add_example(record, location, size, limit=5):
    examples=record.setdefault('examples',[])
    if len(examples)<limit:
        examples.append({'location':location,'bytes':size})
    elif size<examples[-1]['bytes']:
        examples[-1]={'location':location,'bytes':size}
    examples.sort(key=lambda x:x['bytes'])


def run(root,out,max_mb,archives=True):
    out.mkdir(parents=True,exist_ok=False)
    stats=collections.Counter(); formats=collections.Counter(); variants={}; schemas={}
    section_variants=collections.Counter(); start=time.monotonic()
    with (out/'files.jsonl').open('w',encoding='utf-8') as files, \
         (out/'problems.jsonl').open('w',encoding='utf-8') as errors, \
         (out/'schemas.jsonl').open('w',encoding='utf-8') as catalog:
        for loc,blob in sources(root,out,int(max_mb*1024*1024),errors,stats,archives):
            stats['read_ok']+=1
            magic=blob[4:8].decode('ascii','backslashreplace') if len(blob)>=8 else '<short>'
            formats[magic]+=1
            try:
                sections=get_sections(blob); smap={s['tag']:s for s in sections}
                if 'TYPE' not in smap: raise ParseError('no embedded TYPE section')
                sdk_sec=smap.get('SDKV'); sdk=blob[sdk_sec['payload_offset']:sdk_sec['end_offset']].decode('ascii','replace') if sdk_sec else None
                sec=smap['TYPE']; raw_hash=hashlib.sha256(blob[sec['header_offset']:sec['end_offset']]).hexdigest()
                schema_id=digest([sdk,raw_hash]); schema=schemas.get(schema_id)
                if schema is None:
                    types,meta=parse_types(blob,smap)
                    fps=[None]+[rooted_layout(types,t['index']) for t in types[1:]]
                    schema={'types':types,'fingerprints':fps,'files':0,'sdk':sdk,'type_sha256':raw_hash}
                    schemas[schema_id]=schema
                    for t,fp in zip(types[1:],fps[1:]):
                        v=variants.setdefault(fp,{'fingerprint':fp,'name':t['name'],'signature':t['signature'],
                            'kind':t['kind'],'size':t['resolved_size'],'format':t['resolved_format'],
                            'schemas':set(),'sdk_versions':set(),'files_declared':0,'files_used':0,
                            'items':0,'elements':0,'item_flags':collections.Counter(),'ptch_sites':0,
                            'members':[], 'examples':[]})
                        v['schemas'].add(schema_id);v['sdk_versions'].add(sdk)
                        v['members']=[{'name':m['name'],'offset':m['offset'],'flags':m['flags'],
                            'extra':m['extra'],'type':types[m['type_index']].get('signature', '<void>'),
                            'type_fingerprint':fps[m['type_index']]} for m in all_members(t,types)]
                    jsonline(catalog,{'schema_id':schema_id,'sdk':sdk,'type_sha256':raw_hash,
                       'type_metadata':meta,'types':types,'type_fingerprints':fps,
                       'type_sections':[{'tag':s['tag'],'flags':s['flag_bits'],'payload_bytes':s['payload_bytes'],
                           'sha256':hashlib.sha256(blob[s['payload_offset']:s['end_offset']]).hexdigest()}
                           for s in sections if s['parent']=='TYPE']})
                types=schema['types']; fps=schema['fingerprints']
                items=parse_items(blob,smap,types)
                ptch_error=None
                try: groups,ptmeta=parse_ptch(blob,smap)
                except Exception as e:
                    groups=[];ptmeta=None;ptch_error=str(e);stats['ptch_failed']+=1
                    jsonline(errors,{'location':loc,'kind':'ptch_failed','error':ptch_error})
                # Collect by exact local type ID, then combine by structural fingerprint.
                use={}; invalid=0; outside=0
                for item in items[1:]:
                    ti=item['type_index']
                    if not 0<ti<len(types): invalid+=1;continue
                    if not item['estimated_within_DATA']:outside+=1
                    fp=fps[ti]; rec=use.setdefault(fp,{'items':0,'elements':0,'flags':collections.Counter()})
                    rec['items']+=1;rec['elements']+=item['count'];rec['flags'][str(item['flags'])]+=1
                schema['files']+=1; add_example(schema,loc,len(blob))
                for fp in set(fps[1:]): variants[fp]['files_declared']+=1
                for fp,r in use.items():
                    v=variants[fp];v['files_used']+=1;v['items']+=r['items'];v['elements']+=r['elements']
                    v['item_flags'].update(r['flags']);add_example(v,loc,len(blob))
                for g in groups:
                    ti=g['type_index']
                    if 0<ti<len(fps): variants[fps[ti]]['ptch_sites']+=g['count']
                    else: stats['invalid_ptch_type_groups']+=1
                section_variants.update(s['tag'] for s in sections)
                stats['parsed']+=1;stats['items']+=len(items)-1
                stats['invalid_item_types']+=invalid;stats['items_outside_data']+=outside
                jsonline(files,{'location':loc,'bytes':len(blob),'sdk':sdk,'schema_id':schema_id,
                    'item_count':len(items)-1,'invalid_item_types':invalid,'items_outside_data':outside,
                    'used_types':use,'sections':[s['tag'] for s in sections], 'ptch':ptmeta,
                    'ptch_error':ptch_error})
            except Exception as e:
                stats['parse_failed']+=1
                jsonline(errors,{'location':loc,'kind':'parse_failed','magic_at_4':magic,'first_16_hex':blob[:16].hex(),
                                  'bytes':len(blob),'error':str(e)})
            if stats['read_ok']%100==0:
                print('Read %d | parsed %d | failed %d | schemas %d | variants %d | %.1fs'%(
                    stats['read_ok'],stats['parsed'],stats['parse_failed'],len(schemas),len(variants),time.monotonic()-start),flush=True)
    rows=[]
    names=collections.defaultdict(list); signatures=collections.defaultdict(list)
    for fp,v in variants.items():
        v['schemas']=sorted(v['schemas']);v['sdk_versions']=sorted(v['sdk_versions'],key=str)
        v['item_flags']=dict(v['item_flags']); rows.append(v);names[v['name']].append(fp);signatures[v['signature']].append(fp)
    rows.sort(key=lambda v:(v['name'],v['fingerprint']))
    dump(out/'type_variants.json',rows)
    dump(out/'same_name_variants.json', {n:sorted(fps) for n,fps in sorted(names.items()) if len(fps)>1})
    dump(out/'same_signature_variants.json', {n:sorted(fps) for n,fps in sorted(signatures.items()) if len(fps)>1})
    dump(out/'schema_index.json',[{'schema_id':k,'sdk':s['sdk'],'type_sha256':s['type_sha256'],
        'type_count':len(s['types'])-1,'files':s['files'],'examples':s.get('examples',[])} for k,s in sorted(schemas.items())])
    with (out/'types.csv').open('w',encoding='utf-8-sig',newline='') as fp:
        w=csv.writer(fp);w.writerow(['name','signature','fingerprint','kind','size','format','schemas','files_declared','files_used','items','elements','ptch_sites','example'])
        for v in rows:w.writerow([v['name'],v['signature'],v['fingerprint'],v['kind'],v['size'],v['format'],len(v['schemas']),v['files_declared'],v['files_used'],v['items'],v['elements'],v['ptch_sites'],v['examples'][0]['location'] if v['examples'] else ''])
    summary={'input':str(root),'counts':dict(stats),'magic_counts':dict(formats),'section_counts':dict(section_variants),
        'distinct_raw_schemas':len(schemas),'distinct_structural_variants':len(variants),
        'distinct_names':len(names),'names_with_multiple_variants':sum(len(x)>1 for x in names.values()),
        'signatures_with_multiple_variants':sum(len(x)>1 for x in signatures.values()),
        'max_file_mb':max_mb,'archive_scan':archives,'elapsed_seconds':round(time.monotonic()-start,2),
        'limitations':['TAG0 embedded TYPE reader only; unrecognized formats are reported, not decoded.',
         'Template parameter names starting with t are interpreted as type references, as in addon reader.',
         'PTCH sites are counted by declared type; reference target semantics are not inferred.',
         'ITEM usage counts direct ITEM types only, not embedded member instances; no claim of editor support.',
         'No raw Havok assets are included; example paths identify files for later targeted analysis.']}
    dump(out/'summary.json',summary)
    report=out.with_suffix('.zip') if not out.suffix else out.parent/(out.name+'.zip')
    with zipfile.ZipFile(report,'x',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as z:
        for p in sorted(out.iterdir()):
            if p.is_file():z.write(p,p.name)
    print(json.dumps(summary,ensure_ascii=True,indent=2));print('\nReport ZIP:',report,flush=True)
    return report


def _configured_game_root():
    """Use the owning addon's Game Path inside Blender; CLI stays independent."""
    bpy = sys.modules.get('bpy')
    if bpy is None:
        return None
    addon_id = (__package__ or 'io_bigworld_model').split('.')[0]
    try:
        addon = bpy.context.preferences.addons.get(addon_id)
        value = str(getattr(getattr(addon, 'preferences', None), 'wot_game_path', '') or '').strip()
        if value:
            return Path(bpy.path.abspath(value)).expanduser()
    except (AttributeError, RuntimeError, TypeError, ValueError):
        pass
    return None


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--wot','--input',dest='root',type=Path,default=None,
                   help='WoT root or scan input; defaults to addon Game Path inside Blender')
    p.add_argument('--out',type=Path,default=None,help='new report directory (must not exist)')
    p.add_argument('--max-file-mb',type=float,default=0,help='0 = no per-file size limit')
    p.add_argument('--no-archives',action='store_true')
    a=p.parse_args()
    source = a.root if a.root is not None else _configured_game_root()
    if source is None:
        p.error('Specify --wot/--input, or set Game Path in the Blender addon preferences.')
    root=source.expanduser().resolve()
    if not root.exists():p.error('input path does not exist: '+str(root))
    if a.max_file_mb<0:p.error('--max-file-mb must be >= 0')
    out=(a.out or Path(__file__).resolve().parent/('WoT_Havok_Type_Report_'+time.strftime('%Y%m%d_%H%M%S'))).resolve()
    if out.exists() or Path(str(out)+'.zip').exists():p.error('report output already exists: '+str(out))
    run(root,out,a.max_file_mb,not a.no_archives)

if __name__=='__main__':main()
