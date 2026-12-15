"""Bidirectional v150 HIRC payload codec, plus typed decision tree and plugins.
All 22 HIRC families; the old semantic parser is also used as a write schema.
No Blender dependency. Unknown values are explicit; no opaque object fallback.
"""
import struct, math, copy
from . import wwise_offline_core as core
from . import wwise_v150_semantics as sem
from . import v150_extended as ext
from . import v150_plugins as plugins

class EmptyBank:
    def media(self): return {}

class Writer:
    def __init__(self,values):
        self.values=values;self.out=bytearray();self.fields=[];self.pos=0
    def field(self,name,typ,size=None):
        value=self.values[name];off=self.pos
        if typ=='bytes':
            raw=bytes.fromhex(value)
            if len(raw)!=size:raise ValueError('bad length: '+name)
        elif typ=='var':
            raw=bytes.fromhex(self.values.get(name+'.encoding',''))
            old=0
            for b in raw:old=(old<<7)|(b&127)
            if not raw or old!=value or len(raw)>5 or raw[-1]&128 or any(not b&128 for b in raw[:-1]):
                if not 0<=value<=0xffffffff:raise ValueError('varint range: '+name)
                a=[value&127];v=value>>7
                while v:a.insert(0,(v&127)|128);v>>=7
                raw=bytes(a)
        else:
            fmt='<'+ext.FORMATS[typ];raw=struct.pack(fmt,value)
            if typ in ('f32','f64'):
                old=bytes.fromhex(self.values.get(name+'.encoding',''))
                if len(old)==len(raw):
                    v=struct.unpack(fmt,old)[0]
                    if (math.isnan(v) and math.isnan(value)) or raw==old:raw=old
        self.out.extend(raw);self.pos+=len(raw);self.fields.append(dict(name=name,type=typ,relative_offset=off,offset=off,size=len(raw),value=value))
        return raw if typ=='bytes' else value
    def u8(self,n):return self.field(n,'u8')
    def s8(self,n):return self.field(n,'s8')
    def u16(self,n):return self.field(n,'u16')
    def s16(self,n):return self.field(n,'s16')
    def u32(self,n,kind=None):return self.field(n,'u32')
    def s32(self,n):return self.field(n,'s32')
    def f32(self,n):return self.field(n,'f32')
    def f64(self,n):return self.field(n,'f64')
    def var(self,n):return self.field(n,'var')
    def bytes(self,n,count):return self.field(n,'bytes',count)

class WritePayload:
    def __init__(self,writer):self._wwise_writer=writer
    def __getitem__(self,i):
        if isinstance(i,slice):return b''
        raise TypeError('not readable')
    def hex(self):return self._wwise_writer.out.hex()

def fields_to_values(data,fields):
    values={};pos=0
    for field in fields:
        name=field['name'];off=field['relative_offset'];size=field['size'];typ=field['type']
        if off!=pos:raise ValueError(f'gap/overlap at {name}: {off} != {pos}')
        if name in values:raise ValueError('duplicate field: '+name)
        values[name]=field['value']
        if typ in ('var','f32','f64'):values[name+'.encoding']=data[off:off+size].hex()
        pos+=size
    if pos!=len(data):raise ValueError(f'not all bytes represented: {pos}/{len(data)}')
    return values

def base_reader(data):
    r=sem.R(data);sem.parse_node_base(r);return r.pos,r.fields

def decode_node(data):
    r=sem.R(data);d=sem.parse_node_base(r)
    if r.pos!=len(data):raise ValueError('NodeBase trailing bytes')
    return dict(values=fields_to_values(data,r.fields),fields=r.fields,semantic=d)

def encode_node(values):
    w=Writer(values);sem.parse_node_base(w);return bytes(w.out)

def tree_roles(values,known_ids=()):
    n=values['tree.byte_size']//12;depth=values['tree.depth'];known=set(known_ids)
    if not n:return []
    if depth>256:raise ValueError('tree too deep')
    out={};stack=[(0,0,None)]
    while stack:
        i,level,parent=stack.pop()
        if i in out:raise ValueError('overlap or cycle at tree node '+str(i))
        p=f'tree.node[{i}]';word=values[p+'.id_or_children'];idx=word&65535;count=word>>16
        valid=(count>0 and idx>i and idx+count<=n)
        row=dict(index=i,depth=level,parent=parent,key=values[p+'.key'],weight=values[p+'.weight'],probability=values[p+'.probability'])
        if level==depth or not valid or (word in known and not valid):row.update(role='leaf',audio_node_id=word)
        elif word in known:
            raise ValueError('ambiguous child range / audio ID at node '+str(i))
        else:
            row.update(role='branch',child_index=idx,child_count=count);stack.extend((j,level+1,i) for j in reversed(range(idx,idx+count)))
        out[i]=row
    if len(out)!=n:raise ValueError('unreachable decision tree nodes')
    return [out[i] for i in range(n)]

def apply_tree_roles(values,rows):
    if len(rows)!=values['tree.byte_size']//12:raise ValueError('tree size mismatch')
    for i,row in enumerate(rows):
        if row['index']!=i:raise ValueError('tree order mismatch')
        p=f'tree.node[{i}]';values[p+'.key']=row['key'];values[p+'.weight']=row['weight'];values[p+'.probability']=row['probability']
        if row['role']=='leaf':values[p+'.id_or_children']=row['audio_node_id']
        elif row['role']=='branch':
            idx=row['child_index'];count=row['child_count']
            if not 0<=idx<=65535 or not 1<=count<=65535:raise ValueError('invalid child range')
            values[p+'.id_or_children']=idx|(count<<16)
        else:raise ValueError('unknown tree role')
    tree_roles(values)

def decode_hirc(tid,payload,oid=0,bank=None):
    bank=bank or EmptyBank();obj=core.HircObject(tid,oid,payload,0)
    if tid in ext.HIRCS:
        d=ext.decode(tid,payload,base_reader)
        if not d['complete']:raise ValueError(d['error'])
        v=d['values'];result=dict(type_id=tid,object_id=oid,values=v,fields=d['fields'],nodes={},plugins={})
        for name in ('music.node_base','track.node_base'):
            if name in v:result['nodes'][name]=decode_node(bytes.fromhex(v[name]))
        if tid in (12,15):
            known=[v[f'music.children[{i}]'] for i in range(v.get('music.children.count',0))]
            try:result['tree']=tree_roles(v,known)
            except ValueError as e:result['tree_error']=str(e)
        if tid==11:
            for i in range(v['source.count']):
                p=f'source[{i}]';name=p+'.plugin_data'
                if name in v:result['plugins'][name]=dict(id=v[p+'.plugin_id'],size_field=p+'.plugin_size',decoded=plugins.decode_plugin(v[p+'.plugin_id'],bytes.fromhex(v[name])))
        return result
    d=sem.semantic_decode(bank,obj)
    if not d.get('complete') or any(k.endswith('error') for k in d):raise ValueError(d.get('error') or d.get('parse_error') or d.get('node_parse_error') or 'unparsed HIRC payload')
    v=fields_to_values(payload,d['fields']);result=dict(type_id=tid,object_id=oid,values=v,fields=d['fields'],nodes={},plugins={},semantic=d)
    for name,size in [('sound.plugin_params','sound.plugin_param_size'),('fxobj.param_block','fxobj.param_size'),('device.param_block','device.param_size')]:
        if name in v and v[name]:
            pid=d['plugin_id'];result['plugins'][name]=dict(id=pid,size_field=size,decoded=plugins.decode_plugin(pid,bytes.fromhex(v[name])))
    return result

def encode_hirc(record,bank=None):
    tid=record['type_id'];v=copy.deepcopy(record['values']);bank=bank or EmptyBank()
    for name,node in record.get('nodes',{}).items():v[name]=encode_node(node['values']).hex()
    for name,p in record.get('plugins',{}).items():
        d=p['decoded']
        if d.get('complete'):
            raw=plugins.encode_plugin(p['id'],d['values']);v[name]=raw.hex();v[p['size_field']]=len(raw)
        elif d.get('raw_hex')!=v[name]:raise ValueError('unverified plugin edited: '+name)
    if tid in ext.HIRCS:
        if 'tree' in record:apply_tree_roles(v,record['tree'])
        return ext.encode(tid,v)
    w=Writer(v);obj=core.HircObject(tid,record.get('object_id',0),WritePayload(w),0);d=sem.semantic_decode(bank,obj)
    if not d.get('complete') or any(k.endswith('error') for k in d):raise ValueError(d.get('error') or d.get('parse_error') or d.get('node_parse_error') or 'failed HIRC write')
    return bytes(w.out)
