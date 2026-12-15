"""WoT Wwise 150 extension. Research reference: bnnm/wwiser wparser.py and
wparser_cls.py, v150 branches. Independent schema implementation.
Raw plugin data and tree node union values are deliberately preserved.
Read/write share the same layout; common NodeBase is delegated to the addon.
"""
import struct, math

FORMATS = {'u8':'B','s8':'b','u16':'H','s16':'h','u32':'I','s32':'i','f32':'f','f64':'d'}

class Codec:
    def __init__(self, data=None, values=None, base_parser=None):
        self.data=data; self.values={} if values is None else dict(values)
        self.pos=0; self.fields=[]; self.out=bytearray(); self.base_parser=base_parser
    def field(self, name, typ, size=None):
        off=self.pos
        if self.data is not None:
            if typ in FORMATS: size=struct.calcsize('<'+FORMATS[typ])
            elif typ=='zstr':
                end=self.data.find(b'\0',off)
                if end<0: raise ValueError('unterminated string: '+name)
                size=end-off+1
            if size is None or size<0 or off+size>len(self.data): raise ValueError('truncated '+name)
            raw=self.data[off:off+size]
            value=struct.unpack('<'+FORMATS[typ],raw)[0] if typ in FORMATS else raw.hex()
            self.values[name]=value
            if typ in ('f32','f64'):self.values[name+'.encoding']=raw.hex()
        else:
            value=self.values[name]
            raw=struct.pack('<'+FORMATS[typ],value) if typ in FORMATS else bytes.fromhex(value)
            if typ in ('f32','f64'):
                old=bytes.fromhex(self.values.get(name+'.encoding',''))
                if len(old)==len(raw):
                    v=struct.unpack('<'+FORMATS[typ],old)[0]
                    if raw==old or (math.isnan(v) and math.isnan(value)):raw=old
            if size is not None and len(raw)!=size: raise ValueError('length mismatch: '+name)
            if typ=='zstr' and (not raw.endswith(b'\0') or b'\0' in raw[:-1]): raise ValueError('invalid C string: '+name)
            size=len(raw)
        self.pos+=size; self.out.extend(raw)
        self.fields.append(dict(name=name,type=typ,offset=off,relative_offset=off,size=size,value=value,raw_hex=raw.hex()))
        return value
    def u8(self,n): return self.field(n,'u8')
    def u16(self,n): return self.field(n,'u16')
    def s16(self,n): return self.field(n,'s16')
    def u32(self,n): return self.field(n,'u32')
    def s32(self,n): return self.field(n,'s32')
    def f32(self,n): return self.field(n,'f32')
    def f64(self,n): return self.field(n,'f64')
    def raw(self,n,k=None): return self.field(n,'bytes',k)
    def zstr(self,n): return self.field(n,'zstr')
    def count(self,n,typ='u32',minimum=1):
        k=getattr(self,typ)(n)
        if k>1000000 or (self.data is not None and k*minimum>len(self.data)-self.pos): raise ValueError('invalid count: '+n)
        return k
    def array(self,n,typ='u32',count=None):
        if count is None: count=self.count(n+'.count',minimum=struct.calcsize('<'+FORMATS[typ]))
        return [getattr(self,typ)(f'{n}[{i}]') for i in range(count)]
    def node(self,n):
        if self.data is not None:
            if self.base_parser is None: raise ValueError('NodeBase parser required')
            # The addon Reader reports its current cursor and field offsets.
            size, fields=self.base_parser(self.data[self.pos:])
            start=self.pos
            self.raw(n,size)
            for f in fields:
                ff=dict(f); ff['name']=n+'.'+ff['name']; ff['offset']=ff['relative_offset']=start+int(ff['relative_offset']); ff['nested']=True
                self.fields.append(ff)
        else: self.raw(n)
    def finish(self):
        if self.data is not None and self.pos!=len(self.data): raise ValueError('unparsed tail: %d bytes at %d'%(len(self.data)-self.pos,self.pos))
        return bytes(self.out)

def points(c,p,n):
    for i in range(n):
        q=f'{p}[{i}]'; c.f32(q+'.from'); c.f32(q+'.to'); c.u32(q+'.interpolation')

def fade(c,p):
    c.s32(p+'.time'); c.u32(p+'.curve'); c.s32(p+'.offset')

def source(c,p):
    plugin=c.u32(p+'.plugin_id'); c.u8(p+'.stream_type'); c.u32(p+'.source_id'); c.u32(p+'.size'); c.u8(p+'.bits')
    if plugin not in (0,0xffffffff) and plugin&15==2:
        c.raw(p+'.plugin_data',c.u32(p+'.plugin_size'))

def music_base(c):
    c.u8('music.flags'); c.node('music.node_base'); c.array('music.children')
    c.f64('meter.period'); c.f64('meter.offset'); c.f32('meter.tempo'); c.u8('meter.beats'); c.u8('meter.beat_value'); c.u8('meter.override')
    for i in range(c.count('stinger.count',minimum=24)):
        p=f'stinger[{i}]'; c.u32(p+'.trigger'); c.u32(p+'.segment'); c.u32(p+'.sync'); c.u32(p+'.cue'); c.s32(p+'.repeat_time'); c.u32(p+'.lookahead')

def music_segment(c):
    music_base(c); c.f64('segment.duration')
    for i in range(c.count('marker.count',minimum=13)):
        p=f'marker[{i}]'; c.u32(p+'.id'); c.f64(p+'.position'); c.zstr(p+'.name')

def music_track(c):
    c.u8('track.flags')
    for i in range(c.count('source.count',minimum=14)): source(c,f'source[{i}]')
    n=c.count('clip.count',minimum=44)
    for i in range(n):
        p=f'clip[{i}]'; c.u32(p+'.track_id'); c.u32(p+'.source_id'); c.u32(p+'.event_id')
        for f in ('play_at','begin_trim','end_trim','duration'): c.f64(p+'.'+f)
    if n: c.u32('track.subtrack_count')
    for i in range(c.count('automation.count',minimum=12)):
        p=f'automation[{i}]'; c.u32(p+'.clip_index'); c.u32(p+'.type'); points(c,p+'.point',c.count(p+'.point_count',minimum=12))
    c.node('track.node_base'); kind=c.u8('track.type')
    if kind==3:
        c.u8('switch.group_type'); c.u32('switch.group_id'); c.u32('switch.default'); c.array('switch.associations')
        fade(c,'switch.source_fade'); c.u32('switch.sync'); c.u32('switch.cue'); fade(c,'switch.destination_fade')
    c.s32('track.lookahead')

def transition_base(c):
    music_base(c)
    for i in range(c.count('transition.count',minimum=52)):
        p=f'transition[{i}]'; c.array(p+'.source_ids'); c.array(p+'.destination_ids')
        fade(c,p+'.src_fade'); c.u32(p+'.sync'); c.u32(p+'.src_cue'); c.u8(p+'.post_exit')
        fade(c,p+'.dst_fade'); c.u32(p+'.dst_cue'); c.u32(p+'.jump_id'); c.u16(p+'.jump_type'); c.u16(p+'.entry_type'); c.u8(p+'.pre_entry'); c.u8(p+'.match_cue')
        if c.u8(p+'.has_segment'):
            c.u32(p+'.segment'); fade(c,p+'.segment_fade_in'); fade(c,p+'.segment_fade_out'); c.u8(p+'.segment_pre_entry'); c.u8(p+'.segment_post_exit')

def tree(c):
    depth=c.count('tree.depth',minimum=5)
    c.array('tree.groups',count=depth); c.array('tree.group_types','u8',count=depth)
    size=c.u32('tree.byte_size'); c.u8('tree.mode')
    if size%12 or size>12000000 or (c.data is not None and size>len(c.data)-c.pos): raise ValueError('invalid v150 decision tree size')
    # The middle word is a union: leaf audio ID OR uint16 index + uint16 count.
    # Do not guess its semantic role from numeric coincidence.
    for i in range(size//12):
        p=f'tree.node[{i}]'; c.u32(p+'.key'); c.u32(p+'.id_or_children'); c.u16(p+'.weight'); c.u16(p+'.probability')

def music_switch(c):
    transition_base(c); c.u8('switch.continue_playback'); tree(c)

def music_playlist(c):
    transition_base(c); n=c.count('playlist.count',minimum=30)
    pending=1 if n else 0
    for i in range(n):
        if pending<=0: raise ValueError('extra playlist node')
        p=f'playlist[{i}]'; c.u32(p+'.segment'); c.u32(p+'.item_id'); children=c.u32(p+'.child_count'); pending+=children-1
        c.u32(p+'.mode'); c.s16(p+'.loop'); c.s16(p+'.loop_min'); c.s16(p+'.loop_max'); c.u32(p+'.weight'); c.u16(p+'.avoid_repeat'); c.u8(p+'.using_weight'); c.u8(p+'.shuffle')
    if pending: raise ValueError('incomplete playlist tree')

def props(c,p,ranged=False):
    n=c.count(p+'.count','u8'); c.array(p+'.ids','u8',count=n)
    for i in range(n): c.raw(f'{p}.value[{i}]',8 if ranged else 4)

def dialogue(c):
    c.u8('dialogue.probability'); tree(c); props(c,'dialogue.properties'); props(c,'dialogue.ranged',True)

HIRCS={10:music_segment,11:music_track,12:music_switch,13:music_playlist,15:dialogue}

def stid(c):
    c.u32('string.type')
    for i in range(c.count('string.count',minimum=5)):
        p=f'string[{i}]'; c.u32(p+'.bank_id'); c.raw(p+'.name',c.u8(p+'.length'))

def init(c):
    for i in range(c.count('plugin.count',minimum=5)):
        p=f'plugin[{i}]'; c.u32(p+'.id'); c.zstr(p+'.dll')

def envs(c):
    for i in range(2):
        for j in range(3):
            p=f'curve[{i}][{j}]'; c.u8(p+'.enabled'); c.u8(p+'.scaling'); points(c,p+'.point',c.count(p+'.count','u16',12))

def stmg(c):
    c.u16('global.filter_behavior'); c.f32('global.volume_threshold'); c.u16('global.max_voices'); c.u16('global.max_virtual_voices')
    for i in range(c.count('state.count',minimum=12)):
        p=f'state[{i}]'; c.u32(p+'.group'); c.u32(p+'.default_transition')
        for j in range(c.count(p+'.transition_count',minimum=12)):
            q=f'{p}.transition[{j}]'; c.u32(q+'.from'); c.u32(q+'.to'); c.u32(q+'.time')
    for i in range(c.count('switch.count',minimum=13)):
        p=f'switch[{i}]'; c.u32(p+'.group'); c.u32(p+'.rtpc'); c.u8(p+'.rtpc_type'); points(c,p+'.point',c.count(p+'.point_count',minimum=12))
    for i in range(c.count('rtpc.count',minimum=21)):
        p=f'rtpc[{i}]'; c.u32(p+'.id'); c.f32(p+'.value'); c.u32(p+'.ramp_type'); c.f32(p+'.ramp_up'); c.f32(p+'.ramp_down'); c.u8(p+'.binding')
    for i in range(c.count('texture.count',minimum=28)):
        p=f'texture[{i}]'; c.u32(p+'.id')
        for k in ('offset','low','mid_low','mid_high','high','scattering'): c.f32(p+'.'+k)

def plat(c): c.zstr('platform.name')

def fxpr(c):
    for i in range(c.count('fx.count',minimum=14)):
        p=f'fx[{i}]'; c.u32(p+'.environment'); plugin=c.u32(p+'.plugin_id')
        # Zero plugin ID is a special case; leave opaque unless verified.
        if plugin not in (0,0xffffffff): c.raw(p+'.preset',c.u32(p+'.preset_size'))
        for j in range(c.count(p+'.bank_data_count',minimum=8)):
            q=f'{p}.bank_data[{j}]'; c.u32(q+'.set_id'); c.u32(q+'.item')
        for j in range(c.count(p+'.rtpc_count','u16',20)):
            q=f'{p}.rtpc[{j}]'; c.u32(q+'.buffer'); c.u8(q+'.slot'); c.u32(q+'.id'); c.u32(q+'.param'); c.u32(q+'.curve'); c.u8(q+'.scaling'); points(c,q+'.point',c.count(q+'.point_count','u16',12))

CHUNKS={'STID':stid,'INIT':init,'ENVS':envs,'STMG':stmg,'PLAT':plat,'FXPR':fxpr}

def decode(kind,data,base_parser=None):
    schema=(HIRCS if isinstance(kind,int) else CHUNKS)[kind]
    c=Codec(data=data,base_parser=base_parser)
    try:
        schema(c); c.finish()
        return {'complete':True,'consumed':c.pos,'tail_hex':'','fields':c.fields,'values':c.values}
    except Exception as e:
        return {'complete':False,'consumed':c.pos,'tail_hex':data[c.pos:].hex(),'fields':c.fields,'values':c.values,'error':str(e)}

def encode(kind,values):
    c=Codec(values=values); (HIRCS if isinstance(kind,int) else CHUNKS)[kind](c); return c.finish()

def exact_rebuild(kind,data,base_parser=None):
    d=decode(kind,data,base_parser)
    if not d['complete']: raise ValueError(d['error'])
    return encode(kind,d['values'])

# V150 Action-specific layout (including actual exception lists).
def variable(c,n):
    if c.data is not None:
        start=c.pos; v=0
        for _ in range(5):
            if c.pos>=len(c.data): raise ValueError('truncated varint')
            b=c.data[c.pos]; c.pos+=1; v=(v<<7)|(b&127)
            if not b&128: break
        else: raise ValueError('oversized varint')
        raw=c.data[start:c.pos]; c.values[n]=v; c.values[n+'.encoding']=raw.hex()
    else:
        start=c.pos; v=int(c.values[n]); raw=bytes.fromhex(c.values.get(n+'.encoding',''))
        old=0
        for b in raw: old=(old<<7)|(b&127)
        if not raw or old!=v:
            if not 0<=v<=0xffffffff: raise ValueError('invalid varint')
            groups=[v&127]; x=v>>7
            while x: groups.insert(0,(x&127)|128); x>>=7
            raw=bytes(groups)
        c.pos+=len(raw)
    c.out.extend(raw); c.fields.append(dict(name=n,type='var',offset=start,relative_offset=start,size=len(raw),value=v,raw_hex=raw.hex()))
    return v

def exceptions(c):
    n=variable(c,'action.exception_count')
    if n>1000000: raise ValueError('exception count too large')
    for i in range(n):
        p=f'action.exception[{i}]'; c.u32(p+'.id'); c.u8(p+'.is_bus')

def action(c):
    kind=c.u16('action.type')&0xff00; c.u32('action.target'); c.u8('action.target_flags')
    props(c,'action.properties'); props(c,'action.ranged',True)
    if kind in (0x0400,0x0500):
        c.u8('action.fade'); c.u32('action.bank_id'); c.u32('action.bank_type')
    elif kind in (0x0100,0x0200,0x0300):
        c.u8('action.fade'); c.u8('action.specific_flags'); exceptions(c)
    elif kind in (0x0600,0x0700,0x2200):
        c.u8('action.fade'); exceptions(c)
    elif kind in (0x0800,0x0900,0x0a00,0x0b00,0x0c00,0x0d00,0x0e00,0x0f00,0x1300,0x1400,0x2000,0x3000):
        c.u8('action.fade')
        if kind in (0x1300,0x1400): c.u8('action.bypass_transition')
        c.u8('action.meaning')
        for k in ('base','min','max'): c.f32('action.value.'+k)
        exceptions(c)
    elif kind in (0x1200,0x1900):
        c.u32('action.group_id'); c.u32('action.value_id')
    elif kind==0x1e00:
        c.u8('action.seek_relative')
        for k in ('base','min','max'): c.f32('action.seek.'+k)
        c.u8('action.snap_marker'); exceptions(c)
    elif kind in (0x3100,0x3200):
        c.u8('action.device'); c.u8('action.slot'); c.u32('action.fx_id'); c.u8('action.shared'); exceptions(c)
    elif kind in (0x3300,0x3400,0x3500,0x3600,0x3700):
        c.u8('action.bypass'); c.u8('action.slot'); exceptions(c)
    elif kind in (0x1000,0x1100,0x1a00,0x1b00,0x1c00,0x1d00,0x1f00,0x2100):
        pass # no subtype payload in reference layout
    else: raise ValueError('unverified action subtype: 0x%04x'%kind)
HIRCS[3]=action
