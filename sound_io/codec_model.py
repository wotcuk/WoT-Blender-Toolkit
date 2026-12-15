"""Editable v150 records. UI controls are projections; exact fields are the model.
A control edit is applied as a delta, never by rebuilding unrelated fields.
"""
import copy, math, struct
from . import v150_full as codec
from .wwise_offline_core import fnv1_32

def compact(rec):
    r=copy.deepcopy(rec)
    r.pop('semantic',None);r.pop('fields',None)
    for n in r.get('nodes',{}).values():n.pop('semantic',None);n.pop('fields',None)
    for p in r.get('plugins',{}).values():p['decoded'].pop('fields',None)
    return r

def spec_from_object(bank,obj):
    from .hirc_graph import _params_from_semantic,HIRC_TYPE_INFO,_node_from_semantic
    d=codec.decode_hirc(obj.type_id,obj.payload,obj.object_id,bank)
    v=d['values'];p=_params_from_semantic(obj.type_id,d.get('semantic',{}))
    if obj.type_id==3:
        raw=v['action.type'];p.update(kind_code=raw&0xff00,scope=raw&255,target_id=v['action.target'],is_bus_target=bool(v['action.target_flags']&1))
        from .hirc_graph import ACTION_KIND_TO_CODE
        p['kind']=next((k for k,n in ACTION_KIND_TO_CODE.items() if n==raw&0xff00),'ACTION_0x%04X'%(raw&0xff00))
        for key,field in {'bank_id':'action.bank_id','bank_type':'action.bank_type','fade_curve_bits':'action.fade','specific_flags':'action.specific_flags','state_group_id':'action.group_id','state_id':'action.value_id','switch_group_id':'action.group_id','switch_id':'action.value_id','rtpc_id':'action.target','rtpc_value':'action.value.base'}.items():
            if field in v:p[key]=v[field]
        # Existing semantic parser covers common Action kinds, including UI controls.
        from .wwise_v150_semantics import semantic_decode
        sd=semantic_decode(bank or codec.EmptyBank(),obj)
        if sd.get('complete'):p.update(_params_from_semantic(3,sd))
        p['properties']=[];p['ranged_properties']=[]
        for i in range(v.get('action.properties.count',0)):
            pid=v['action.properties.ids[%d]'%i];raw=bytes.fromhex(v['action.properties.value[%d]'%i]);p['properties'].append({'id':pid,'value':struct.unpack('<I' if pid in (0x39,0x3a,0x3b,0x53,0x55) else '<f',raw)[0]})
        if raw is not None and (v['action.type']&0xff00) in (0x1300,0x1400):p['rtpc_id']=v['action.target'];p['rtpc_value']=v['action.value.base']
    if obj.type_id in (10,11,12,13):
        node=next(iter(d.get('nodes',{}).values()),{})
        nv=node.get('values',{});p['parent_id']=nv.get('node.parent',0)
        p['children']=[v['music.children[%d]'%i] for i in range(v.get('music.children.count',0))]
        if obj.type_id==11:p['media_id']=v.get('source[0].source_id',0)
    if obj.type_id==15:p['probability']=v.get('dialogue.probability',v.get('dialogue.probability_value',100))
    return {'type_id':obj.type_id,'object_id':obj.object_id,'name':'%s %u'%(HIRC_TYPE_INFO.get(obj.type_id,(obj.type_name,))[0],obj.object_id),'role':'object:%u'%obj.object_id,'codec':compact(d),'control_baseline':copy.deepcopy(p),'params':p,'source_payload_hex':'codec','source_ordinal':obj.ordinal}

def eq(a,b):
    if isinstance(a,float) and isinstance(b,float) and math.isnan(a) and math.isnan(b):return True
    return a==b

def copy_changed(before,after,current):
    """Preserve unrelated bits, arrays and original float encodings."""
    b={k:v for k,v in before.items() if not k.endswith('.encoding')};a={k:v for k,v in after.items() if not k.endswith('.encoding')}
    # Property arrays are keyed by property ID, not their transient array index.
    for prefix in ('node.properties','node.ranged','mod.properties','mod.ranged','action.properties','action.ranged'):
        if prefix+'.count' not in b or prefix+'.count' not in a or prefix+'.count' not in current:continue
        style='ext' if prefix+'.ids[0]' in b or prefix+'.ids[0]' in a or prefix+'.ids[0]' in current else 'base'
        ranged=prefix.endswith('ranged')
        def rows(v):
            out=[]
            for i in range(v[prefix+'.count']):
                if style=='ext':
                    idkey=f'{prefix}.ids[{i}]';keys=[f'{prefix}.value[{i}]']
                else:
                    idkey=f'{prefix}[{i}].id';keys=[f'{prefix}[{i}].min_raw',f'{prefix}[{i}].max_raw'] if ranged else [f'{prefix}[{i}].raw']
                if idkey not in v or any(k not in v for k in keys):return None
                out.append((v[idkey],tuple(v[k] for k in keys)))
            return out
        br,ar,cr=rows(b),rows(a),rows(current)
        if br is None or ar is None or cr is None:continue
        if br!=ar:
            bd,ad=dict(br),dict(ar);result=[]
            for pid,raw in cr:
                if pid in bd and pid not in ad:continue
                result.append((pid,ad[pid] if pid in ad and bd.get(pid)!=ad[pid] else raw))
            for pid,raw in ar:
                if pid not in dict(result) and bd.get(pid)!=raw:result.append((pid,raw))
            for k in list(current):
                if k.startswith(prefix+'[') or k.startswith(prefix+'.'):current.pop(k)
            current[prefix+'.count']=len(result)
            for i,(pid,raw) in enumerate(result):
                if style=='ext':
                    current[f'{prefix}.ids[{i}]']=pid;keys=[f'{prefix}.value[{i}]']
                else:
                    current[f'{prefix}[{i}].id']=pid;keys=[f'{prefix}[{i}].min_raw',f'{prefix}[{i}].max_raw'] if ranged else [f'{prefix}[{i}].raw']
                current.update(zip(keys,raw))
        for k in list(b.keys()|a.keys()):
            if k.startswith(prefix+'[') or k.startswith(prefix+'.'):b.pop(k,None);a.pop(k,None)
    for k in b.keys()-a.keys():current.pop(k,None);current.pop(k+'.encoding',None)
    for k,val in a.items():
        if k not in b or not eq(b[k],val):
            # Preserve unknown bits from the exact record when a UI toggle changes one bit.
            if k in current and k in b and isinstance(val,int) and (k.endswith(('.bits','.bits3d','.flags','.flags1','.flags2')) or k=='action.target_flags'):
                mask=b[k]^val;current[k]=(current[k]&~mask)|(val&mask)
            else:current[k]=val
            current.pop(k+'.encoding',None)
    return current

def serialize_spec(spec, bank_id=0):
    from .hirc_graph import _legacy_serialize_object_spec
    tid=int(spec['type_id']);oid=int(spec['object_id']);p=copy.deepcopy(spec.get('params',{}));r=spec.get('codec')
    def generated(params):
        s={'type_id':tid,'object_id':oid,'params':copy.deepcopy(params)}
        if tid==3 and s['params'].get('kind','PLAY')=='PLAY' and not s['params'].get('bank_id'):s['params']['bank_id']=bank_id
        raw=_legacy_serialize_object_spec(s,bank_id)
        return codec.decode_hirc(tid,raw,oid)
    if r is None:
        d=generated(p);return codec.encode_hirc(d)
    r=copy.deepcopy(r);r['object_id']=oid;v=r['values'];old=spec.get('control_baseline',{})
    if p!=old:
        # Simple references and topology are explicit field edits (no old factory offsets).
        # Everything else uses differences between two UI projections, not a wholesale rebuild.
        before=copy.deepcopy(old);after=copy.deepcopy(p)
        if tid in (2,5,6,7,9):
            bn=before.setdefault('node',{});an=after.setdefault('node',{})
            for k,f in [('parent_id','node.parent'),('output_bus_id','node.override_bus')]:
                if bn.get(k,0)!=an.get(k,0):v[f]=int(an.get(k,0));bn[k]=an.get(k,0)
        if tid==2:
            for k,f in [('media_id','sound.source_id'),('media_size','sound.in_memory_size'),('plugin_id','sound.plugin_id'),('stream_type','sound.stream_type'),('source_bits','sound.source_bits')]:
                if before.get(k,0)!=after.get(k,0):v[f]=int(after.get(k,0));before[k]=after.get(k,0)
            if v['sound.plugin_id']&15!=2:
                r.get('plugins',{}).pop('sound.plugin_params',None)
                v.pop('sound.plugin_params',None);v.pop('sound.plugin_param_size',None)
        if tid==5:
            for k in ('loop_count','loop_mod_min','loop_mod_max','transition_time','transition_mod_min','transition_mod_max','avoid_repeat','transition_mode','random_mode','mode'):
                if before.get(k)!=after.get(k):v['ranseq.'+k]=after[k];before[k]=after[k]
            if before.get('children')!=after.get('children') or before.get('playlist')!=after.get('playlist'):
                for k in list(v):
                    if k.startswith('children[') or k.startswith('ranseq.playlist['):v.pop(k)
                ids=after.get('children',[]);pl=after.get('playlist',[])
                v['children.count']=len(ids);v['ranseq.playlist_count']=len(pl)
                for i,x in enumerate(ids):v[f'children[{i}]']=int(x)
                for i,x in enumerate(pl):v[f'ranseq.playlist[{i}].id']=int(x['play_id']);v[f'ranseq.playlist[{i}].weight']=int(x.get('weight',50000))
                v['ranseq.avoid_repeat']=min(v['ranseq.avoid_repeat'],max(0,len(ids)-1));before['children']=copy.deepcopy(ids);before['playlist']=copy.deepcopy(pl)
            for k,bit in [('using_weight',1),('reset_each_play',2),('restart_backward',4),('continuous',8),('global_mode',16)]:
                if before.get(k)!=after.get(k):v['ranseq.flags']=(v['ranseq.flags']&~bit)|(bit if after.get(k) else 0);before[k]=after.get(k)
        if tid==6 and before.get('children')!=after.get('children'):
            removed=set(before.get('children',[]))-set(after.get('children',[]))
            from .editor_tools.switch_mapping.model import packages,params,replace
            packs=[(sid,[n for n in ns if n not in removed]) for sid,ns in packages(v)]
            ps=[q for q in params(v) if q[0] not in removed]
            # Validate against previous child list before replacing the list itself.
            v2=replace(v,packs,ps)
            for k in list(v2):
                if k.startswith('children['):v2.pop(k)
            ids=after.get('children',[]);v2['children.count']=len(ids);v2.update({f'children[{i}]':int(n) for i,n in enumerate(ids)})
            v.clear();v.update(v2)
            before['children']=copy.deepcopy(ids)
            # Keep explicit UI edits, but don't reintroduce deleted targets from a stale projection.
            for projection in (before,after):
                for pkg in projection.get('packages',[]):pkg['node_ids']=[n for n in pkg.get('node_ids',[]) if n not in removed]
                projection['switch_params']=[q for q in projection.get('switch_params',[]) if q.get('node_id') not in removed]
        if tid==4 and before.get('actions')!=after.get('actions'):
            ids=after.get('actions',[])
            for k in list(v):
                if k.startswith('event.action['):v.pop(k)
            v['event.action_count']=len(ids);v.update({f'event.action[{i}]':int(x) for i,x in enumerate(ids)});before['actions']=copy.deepcopy(ids)
        if tid==3:
            # Preserve delayed actions/exceptions when editing common target fields.
            for k,f in [('target_id','action.target'),('bank_id','action.bank_id')]:
                if before.get(k)!=after.get(k) and f in v:v[f]=int(after.get(k,0));before[k]=after.get(k)
        if before!=after:
            b=generated(before);a=generated(after)
            copy_changed(b['values'],a['values'],v)
            for name in a.get('nodes',{}):
                if name in r.get('nodes',{}) and name in b.get('nodes',{}):copy_changed(b['nodes'][name]['values'],a['nodes'][name]['values'],r['nodes'][name]['values'])
            for name in set(b.get('plugins',{}))|set(a.get('plugins',{})):
                if b.get('plugins',{}).get(name)!=a.get('plugins',{}).get(name):
                    if name in a.get('plugins',{}):r.setdefault('plugins',{})[name]=a['plugins'][name]
                    else:r.get('plugins',{}).pop(name,None)
    raw=codec.encode_hirc(r);codec.decode_hirc(tid,raw,oid);return raw
