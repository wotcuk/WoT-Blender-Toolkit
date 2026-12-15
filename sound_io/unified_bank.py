"""Bank-level authoring for standalone BNK collections.
One writer for newly created and imported collections; metadata/media are packed
into the .blend separately from the editable per-Event graph projections.
"""
import copy, os, json, struct, base64, zlib, tempfile, hashlib
from pathlib import Path
from collections import Counter
from . import bank_document, v150_full
from .wwise_offline_core import Bank, Chunk, HircObject, fnv1_32, serialize_hirc, build_stid
from .codec_model import spec_from_object, serialize_spec

PACKED='wot_bnk_packed_media'
META='bank_document_meta'

def media_snapshot(bank):
    # No original HIRC payloads are packed. Graphs are reconstructed from fields.
    return b''.join(Chunk(c.tag,struct.pack('<I',0) if c.tag=='HIRC' else c.payload,0).to_bytes() for c in bank.chunks)

def pack_media(bank):
    import bpy
    text=bpy.data.texts.new('WoT BNK Media '+hashlib.sha256(bank.data).hexdigest()[:16]);text.use_fake_user=True
    encoded=base64.b64encode(zlib.compress(media_snapshot(bank),1)).decode('ascii')
    # Bound individual Blender Text lines for editor/runtime performance.
    text.write('\n'.join(encoded[i:i+65536] for i in range(0,len(encoded),65536)))
    return {'kind':'blend_media','text':text.name,'label':bank.source}

def unpack_media(locator):
    import bpy
    text=bpy.data.texts.get(locator['text'])
    if text is None:raise RuntimeError('Packed BNK media missing from .blend: '+locator['text'])
    return zlib.decompress(base64.b64decode(text.as_string()))

def _key(o):return int(o['type_id']),int(o['object_id'])

# Wwise constructs playback containers using children already present in its
# object index. A valid payload is not enough if a newly authored child is
# appended after its parent. Only enforce typed, local construction edges;
# node.parent, Stop/Pause targets, cross-bank links, and routing references
# are not load-order edges (some can form legitimate cycles).
_PLAYBACK_TYPES = frozenset((2,5,6,7,9,10,11,12,13))
_CHILD_TYPES = {5: (2,5,6,7,9), 6: (2,5,6,7,9), 7: (2,5,6,7,9),
                9: (2,5,6,7,9), 10: (11,), 12: (10,12,13), 13: (10,12,13)}


def _load_dependencies(objects, decoded=None):
    """Get local construction dependencies from the actual serialized fields."""
    keys={(o.type_id,o.object_id) for o in objects}
    result={}
    for o in objects:
        key=(o.type_id,o.object_id); tid=key[0]
        if tid not in _CHILD_TYPES and tid not in (3,4):
            result[key]=[];continue
        v=(decoded[key] if decoded is not None else v150_full.decode_hirc(tid,o.payload,o.object_id))['values']
        deps=[]
        def add(oid,types):
            candidates=[(t,int(oid)) for t in types if (t,int(oid)) in keys]
            # Existing ambiguous IDs may belong to unrelated Wwise object
            # indices. Never guess a load dependency from a bare integer.
            if len(candidates)==1 and candidates[0] not in deps:deps.append(candidates[0])
        if tid in _CHILD_TYPES:
            prefix='music.children' if tid in (10,12,13) else 'children'
            for i in range(v.get(prefix+'.count',0)):
                add(v[prefix+'[%d]'%i],_CHILD_TYPES[tid])
        elif tid==4:
            for i in range(v.get('event.action_count',0)):add(v['event.action[%d]'%i],(3,))
        elif tid==3 and v.get('action.type',0)&0xff00 in (0x0400,0x0500) and not v.get('action.target_flags',0)&1:
            add(v['action.target'],_PLAYBACK_TYPES)
        result[key]=deps
    return result


def _original_forward_edges(objects):
    pos={(o.type_id,o.object_id):i for i,o in enumerate(objects)}
    return [[list(k),list(dep)] for k,deps in _load_dependencies(objects).items()
            for dep in deps if pos[dep]>=pos[k]]


def order_hirc_objects(objects, original_forward=(), decoded=None):
    """Stable dependency-first order, preserving byte order on unchanged banks.

    Walk in original order and emit any as-yet unwritten dependencies just
    before their first consumer. Legacy forward edges explicitly observed in
    imported data are retained; never create new ones. Parent backlinks are
    excluded intentionally. A genuine new containment cycle is an error.
    """
    objects=list(objects);by_key={(o.type_id,o.object_id):o for o in objects}
    if len(by_key)!=len(objects):raise RuntimeError('Duplicate typed HIRC IDs in load order')
    deps=_load_dependencies(objects,decoded)
    allowed={(tuple(a),tuple(b)) for a,b in original_forward}
    done=set();active=set();ordered=[]
    # Iterative depth-first traversal also supports deeply nested authoring.
    for root in by_key:
        if root in done:continue
        stack=[(root,False)]
        while stack:
            key,finish=stack.pop()
            if key in done:continue
            if finish:
                active.remove(key);done.add(key);ordered.append(by_key[key]);continue
            if key in active:raise RuntimeError('Cyclic HIRC construction dependency at %d/%u'%key)
            active.add(key);stack.append((key,True))
            for dep in reversed(deps[key]):
                if (key,dep) not in allowed and dep not in done:stack.append((dep,False))
    pos={(o.type_id,o.object_id):i for i,o in enumerate(ordered)}
    for key,targets in deps.items():
        for dep in targets:
            if (key,dep) not in allowed and pos[dep]>=pos[key]:
                raise RuntimeError('Invalid HIRC load order %d/%u -> %d/%u'%(key+dep))
    return [HircObject(o.type_id,o.object_id,o.payload,i) for i,o in enumerate(ordered)]


def import_project(bank,names,locator):
    from .prefab_bridge import make_import_record_by_id
    from .project import empty_project
    from .wwise_offline_core import graph_closure
    objects=bank.hirc_objects();specs={_key(o) if isinstance(o,dict) else (o.type_id,o.object_id):spec_from_object(bank,o) for o in objects}
    if len(specs)!=len(objects):raise RuntimeError('Duplicate HIRC IDs of the same type require explicit resolution before editing')
    # Build typed, per-event projections once. Keep all remaining bank objects.
    project=empty_project();events=project['events'];covered=set()
    for obj in objects:
        if obj.type_id!=4:continue
        eid=obj.object_id;name=names.get(eid) or 'Event_%u'%eid
        if name in events:name+='_'+str(eid)
        rec=make_import_record_by_id(name,eid,locator,bank=bank)
        rec['event_name_resolved']=eid in names;rec['bank_editor_imported']=True
        variants=rec['variants'];roles={int(v['sound_id']):'variant:%d'%i for i,v in enumerate(variants)}
        # Use typed playback closure instead of scanning coincidental binary IDs.
        # Include parent/routing resources via graph helper, preserve other HIRC in bank_orphans.
        from .project import _event_closure_objects
        graph={'objects':list(specs.values())}
        local=_event_closure_objects(graph,eid)
        for s in local:
            k=_key(s);covered.add(k)
            if k==(4,eid):s['role']='event';s['name']=name
            elif k[0]==2 and k[1] in roles:s['role']=roles[k[1]]
            elif k[0]==3:s['role']='action:%u'%k[1]
        rec['hirc_graph']={'version':1,'preset':'BANK_PROJECT_EVENT','auto_topology':False,'objects':local,'root_event_id':eid,'selected':next((i for i,s in enumerate(local) if _key(s)==(4,eid)),0)}
        events[name]=rec
    project['bank_orphans']=[copy.deepcopy(s) for k,s in specs.items() if k not in covered]
    project[META]={'bank_id':bank.header.bank_id,'name':os.path.basename(bank.source),'media_locator':locator,'original_order':[list(k) for k in specs],'original_event_ids':[o.object_id for o in objects if o.type_id==4],'original_forward_dependencies':_original_forward_edges(objects)}
    return project

def _default_doc(name):
    from .bank_builder import _make_bkhd
    bkhd,bid=_make_bkhd(name)
    raw=b''.join(Chunk(tag,p,0).to_bytes() for tag,p in [('BKHD',bkhd),('DIDX',b''),('DATA',b''),('HIRC',struct.pack('<I',0)),('STID',build_stid([(bid,Path(name).stem)]))])
    return Bank(raw),bid

def build_project(project,name,media_bank=None,replace=False,media_provider=None):
    from .hirc_graph import ensure_record_graph
    from .project import variants_from_record
    from .audio_edit import variant_has_edits
    from .bank_builder import _variant_media_blob,_unique_id
    if media_provider is None:media_provider=_variant_media_blob
    meta=project.get(META,{})
    if media_bank is None:
        media_bank,bid=_default_doc(name)
    else:bid=media_bank.header.bank_id if replace else fnv1_32(Path(name).stem)
    old_bid=media_bank.header.bank_id
    # Merge canonical graph objects by typed identity. Preserve authoring order.
    specs={};payloads={};variants={};events=set();used=set(media_bank.media());
    event_specs=[]
    for event_name,rec in project.get('events',{}).items():
        vs=variants_from_record(rec);rec,g=ensure_record_graph(rec,event_name,vs)
        eid=int(rec.get('event_id') or fnv1_32(event_name));events.add(eid)
        local=copy.deepcopy(g['objects']);root_id=int(g.get('root_event_id') or eid)
        for s in local:
            if _key(s)==(4,root_id):s['object_id']=eid
            p=s.get('params',{});tid=int(s['type_id'])
            if root_id!=eid and tid==3 and int(p.get('target_id') or 0)==root_id:p['target_id']=eid
            # Do not export foreign Event roots from another projection.
            if tid==4 and int(s['object_id'])!=eid:continue
            k=_key(s);used.add(k[1]);event_specs.append((k,s,rec,vs))
        for i,v in enumerate(vs):
            sid=int(v.get('sound_id') or 0)
            if not sid:
                match=next((s for s in local if s['type_id']==2 and s.get('role')=='variant:%d'%i),None)
                if match:sid=int(match['object_id'])
            if sid:
                # Same Sound can appear in multiple Event views. Resolve by ID,
                # reject contradictory edited media rather than silently choose.
                variants.setdefault(sid,[]).append((rec,v))
    for s in project.get('bank_orphans',[]):used.add(int(s['object_id']));event_specs.append((_key(s),copy.deepcopy(s),None,[]))
    for k,s,rec,vs in event_specs:
        if k[0]==4 and k[1] not in events:continue
        current=specs.get(k)
        if current is None:specs[k]=s;continue
        if serialize_spec(current,bid)==serialize_spec(s,bid):continue
        edited=lambda q:q.get('rebuild_from_controls') or q.get('params')!=q.get('control_baseline',q.get('params'))
        if edited(s) and not edited(current):specs[k]=s
        elif edited(current) and not edited(s):continue
        else:raise RuntimeError('Conflicting edits to shared HIRC %d/%u; edit once in the bank Tree'%k)
    media=dict(media_bank.media());didx=bytearray(media_bank.chunk('DIDX').payload if media_bank.chunk('DIDX') else b'');data=bytearray(media_bank.chunk('DATA').payload if media_bank.chunk('DATA') else b'')
    alignment=max(1,media_bank.header.alignment or 16);new_media_by_hash={}
    for k,s in specs.items():
        tid,oid=k
        if tid==2:
            candidates=variants.get(oid,[])
            edited=[(r,v) for r,v in candidates if v.get('kind')!='IMPORTED_WEM' or variant_has_edits(v)]
            if edited:
                blobs=[media_provider(r,v) for r,v in edited];blob=blobs[0]
                if any(b!=blob for b in blobs[1:]):raise RuntimeError('Conflicting media edits on shared Sound %u'%oid)
                from .audio_convert import wave_format_tag
                tag=wave_format_tag(blob)
                if tag!=0xfffe:raise RuntimeError('New audio must use validated WAVEFORMATEXTENSIBLE PCM WEM')
                digest=hashlib.sha256(blob).digest();mid=new_media_by_hash.get(digest)
                if mid is None:
                    mid=_unique_id('%s:media:%u'%(name,oid),used);new_media_by_hash[digest]=mid
                    off=len(data)+(-len(data)%alignment);data.extend(b'\0'*(off-len(data)));data.extend(blob);didx.extend(struct.pack('<III',mid,off,len(blob)));media[mid]=blob
                p=s.setdefault('params',{});p.update(media_id=mid,media_size=len(blob),plugin_id=0x10001,stream_type=0,source_bits=0)
        if tid==3:
            p=s.setdefault('params',{})
            if p.get('kind')=='PLAY' and (not p.get('bank_id') or p.get('bank_id')==old_bid):p['bank_id']=bid
        payloads[k]=serialize_spec(s,bid)
    # Reject dangling *newly deleted* known references. Existing cross-bank links are legal.
    missing=set(tuple(x) for x in meta.get('original_order',[]))-set(specs)
    missing_ids={x[1] for x in missing if not any(k[1]==x[1] for k in specs)}
    decoded={}
    for k,raw in payloads.items():
        d=v150_full.decode_hirc(k[0],raw,k[1]);decoded[k]=d;v=d['values']
        for field,val in v.items():
            if isinstance(val,int) and val in missing_ids and (field in ('action.target','node.parent') or field.startswith(('children[','event.action[','ranseq.playlist[')) and not field.endswith('.weight')):
                raise RuntimeError('Deleted HIRC %u is still referenced by %u (%s)'%(val,k[1],field))
        if k[0]==2 and v.get('sound.stream_type')==0 and v.get('sound.plugin_id',0)&15==1:
            mid=v.get('sound.source_id');size=v.get('sound.in_memory_size')
            if mid in media and size!=len(media[mid]):raise RuntimeError('Sound %u media size mismatch'%k[1])
    order=[tuple(k) for k in meta.get('original_order',[]) if tuple(k) in specs];order.extend(k for k in specs if k not in order)
    objs=[HircObject(k[0],k[1],payloads[k],i) for i,k in enumerate(order)]
    objs=order_hirc_objects(objs,meta.get('original_forward_dependencies',()),decoded)
    repl={'HIRC':serialize_hirc(objs),'DIDX':bytes(didx),'DATA':bytes(data)}
    if bid!=old_bid:
        h=bytearray(media_bank.chunk('BKHD').payload);raw=bid^(media_bank.header.xor_words[1] if media_bank.header.encrypted else 0);struct.pack_into('<I',h,4,raw);repl['BKHD']=bytes(h)
        st=media_bank.chunk('STID')
        if st:
            from . import v150_extended as ext
            d=ext.decode('STID',st.payload);v=d['values']
            for i in range(v['string.count']):
                prefix='string[%d]'%i
                if v[prefix+'.bank_id']==old_bid:
                    v[prefix+'.bank_id']=bid;nm=Path(name).stem.encode();v[prefix+'.name']=nm.hex();v[prefix+'.length']=len(nm)
            repl['STID']=ext.encode('STID',v)
    chunks=[];seen=set()
    for c in media_bank.chunks:
        chunks.append(Chunk(c.tag,repl.get(c.tag,c.payload),0));seen.add(c.tag)
    for tag in ('DIDX','DATA','HIRC'):
        if tag not in seen and (tag=='HIRC' or repl[tag]):chunks.append(Chunk(tag,repl[tag],0))
    blob=b''.join(c.to_bytes() for c in chunks);check=Bank(blob);assert check.exact_roundtrip()
    if set((o.type_id,o.object_id) for o in check.hirc_objects())!=set(specs):raise RuntimeError('HIRC export inventory mismatch')
    # Full field roundtrip, including auxiliary chunks.
    if bank_document.encode_bank(bank_document.decode_bank(blob))!=blob:raise RuntimeError('Full v150 field roundtrip failed')
    return blob

def check_collisions(game,output,bank,replace):
    from .bank_scanner import all_bank_locators,bank_from_locator
    if not game or not os.path.isdir(game):return
    name=Path(output).name.lower();ids={o.object_id for o in bank.hirc_objects() if o.type_id==4}
    for loc in all_bank_locators(game):
        candidate_name=os.path.basename(loc.get('member') or loc.get('path') or '').lower()
        try:other=bank_from_locator(loc)
        except Exception:continue
        same=candidate_name==name and other.header.bank_id==bank.header.bank_id
        overlap=ids.intersection(o.object_id for o in other.hirc_objects() if o.type_id==4)
        if replace and same:continue
        if overlap or other.header.bank_id==bank.header.bank_id or candidate_name==name:
            raise RuntimeError('Bank/Event collision with %s (%s). Enable Replace Existing Bank only for the intended target.'%(candidate_name,', '.join(map(str,sorted(overlap)[:5]))))

def export_collection(collection,output,replace=False,game=''):
    from .project import load_project
    from .bank_scanner import bank_from_locator
    output=os.path.abspath(os.path.expanduser(output));output=output if output.lower().endswith('.bnk') else output+'.bnk'
    project=load_project(collection);meta=project.get(META);bank=None
    if meta:
        bank=bank_from_locator(meta['media_locator'])
        if replace and Path(output).name.lower()!=meta['name'].lower():raise RuntimeError('Replace requires the original bank filename: '+meta['name'])
    elif any(r.get('source') for r in project.get('events',{}).values()):
        raise RuntimeError('This project predates the complete bank model. Re-import the BNK with the new importer before exporting.')
    if os.path.exists(output) and not replace:raise RuntimeError('File already exists. Choose a different name or enable Replace Existing Bank.')
    blob=build_project(project,Path(output).name,bank,replace);check=Bank(blob)
    check_collisions(game,output,check,replace)
    os.makedirs(os.path.dirname(output),exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix='.wot_bnk_',dir=os.path.dirname(output));os.close(fd)
    try:Path(tmp).write_bytes(blob);os.replace(tmp,output)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
    return {'path':output,'hirc':len(check.hirc_objects()),'media':len(check.media()),'bank_id':check.header.bank_id}
