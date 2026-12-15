#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Semantic decoder for Wwise bank version 150 (Wwise 2023.1), tuned for WoT.

This module is intentionally independent from the game. It converts byte-exact
HIRC payloads parsed by wwise_offline_core into named fields with offsets.
Unknown/plugin-specific bytes are preserved as raw tail data rather than guessed.

The layouts were implemented from public Wwise reverse-engineering references
and then validated against the user's WoT v150 corpus and F135 authored graph.
"""
from __future__ import annotations
import struct, math
from typing import Any, Dict, List, Optional
from .wwise_offline_core import Bank, HircObject, HIRC_NAMES, u16, u32

# v150 AkPropID names. IDs with object-reference values are explicitly marked.
AKPROP_150 = {
  0x00:'Volume',0x01:'Pitch',0x02:'LPF',0x03:'HPF',0x04:'BusVolume',0x05:'MakeUpGain',0x06:'Priority',0x07:'MuteRatio',
  0x08:'UserAuxSendVolume0',0x09:'UserAuxSendVolume1',0x0A:'UserAuxSendVolume2',0x0B:'UserAuxSendVolume3',0x0C:'GameAuxSendVolume',
  0x0D:'OutputBusVolume',0x0E:'OutputBusHPF',0x0F:'OutputBusLPF',0x10:'UserAuxSendLPF0',0x11:'UserAuxSendLPF1',0x12:'UserAuxSendLPF2',0x13:'UserAuxSendLPF3',
  0x14:'UserAuxSendHPF0',0x15:'UserAuxSendHPF1',0x16:'UserAuxSendHPF2',0x17:'UserAuxSendHPF3',0x18:'GameAuxSendLPF',0x19:'GameAuxSendHPF',
  0x1A:'ReflectionBusVolume',0x1B:'HDRBusThreshold',0x1C:'HDRBusRatio',0x1D:'HDRBusReleaseTime',0x1E:'HDRActiveRange',0x1F:'MidiTransposition',
  0x20:'MidiVelocityOffset',0x21:'PlaybackSpeed',0x22:'InitialDelay',0x23:'Positioning_Pan_X_2D',0x24:'Positioning_Pan_Y_2D',0x25:'Positioning_Pan_Z_2D',
  0x26:'Positioning_Pan_X_3D',0x27:'Positioning_Pan_Y_3D',0x28:'Positioning_Pan_Z_3D',0x29:'Positioning_CenterPercent',0x2A:'Positioning_TypeBlend',
  0x2B:'Positioning_EnableAttenuation',0x2C:'Positioning_Cone_AttenuationOnOff',0x2D:'Positioning_Cone_Attenuation',0x2E:'Positioning_Cone_LPF',0x2F:'Positioning_Cone_HPF',
  0x30:'BypassFX',0x31:'BypassAllFX',0x32:'Available_0',0x33:'Available_1',0x34:'Available_2',0x35:'MaxNumInstances',0x36:'BypassAllMetadata',
  0x37:'PlayMechanismSpecialTransitionsValue',0x38:'PriorityDistanceOffset',0x39:'DelayTime',0x3A:'TransitionTime',0x3B:'Probability',0x3C:'DialogueMode',
  0x3D:'HDRBusGameParam',0x3E:'HDRBusGameParamMin',0x3F:'HDRBusGameParamMax',0x40:'LoopStart',0x41:'LoopEnd',0x42:'TrimInTime',0x43:'TrimOutTime',
  0x44:'FadeInTime',0x45:'FadeOutTime',0x46:'FadeInCurve',0x47:'FadeOutCurve',0x48:'LoopCrossfadeDuration',0x49:'CrossfadeUpCurve',0x4A:'CrossfadeDownCurve',
  0x4B:'MidiTrackingRootNote',0x4C:'MidiPlayOnNoteType',0x4D:'MidiKeyRangeMin',0x4E:'MidiKeyRangeMax',0x4F:'MidiVelocityRangeMin',0x50:'MidiVelocityRangeMax',
  0x51:'MidiChannelMask',0x52:'MidiTempoSource',0x53:'MidiTargetNode',0x54:'Loop',0x55:'AttenuationID'
}
AKPROP_OBJECT_IDS = {0x53,0x55}
AKMODPROP_150 = dict(enumerate("Scope Envelope_StopPlayback Lfo_Depth Lfo_Attack Lfo_Frequency Lfo_Waveform Lfo_Smoothing Lfo_PWM Lfo_InitialPhase Lfo_Retrigger Envelope_AttackTime Envelope_AttackCurve Envelope_DecayTime Envelope_SustainLevel Envelope_SustainTime Envelope_ReleaseTime Envelope_TriggerOn Time_Duration Time_Loops Time_PlaybackRate Time_InitialDelay".split()))

ACTION_KIND = {
  0x0100:'Stop',0x0200:'Pause',0x0300:'Resume',0x0400:'Play',0x0600:'Mute',0x0700:'Unmute',0x0800:'SetPitch',0x0900:'ResetPitch',
  0x0A00:'SetVolume',0x0B00:'ResetVolume',0x0C00:'SetBusVolume',0x0D00:'ResetBusVolume',0x0E00:'SetLPF',0x0F00:'ResetLPF',0x1200:'SetState',
  0x1300:'SetGameParameter',0x1400:'ResetGameParameter',0x1900:'SetSwitch',0x1A00:'Break',0x1B00:'Trigger',0x1E00:'Seek',0x1F00:'Release',
  0x2000:'SetHPF',0x2100:'PlayEvent',0x2200:'ResetPlaylist',0x3100:'SetFX',0x3200:'ResetFX',0x3300:'BypassFX'
}

class ParseError(Exception): pass

class R:
    def __new__(cls,data,base=0):
        writer=getattr(data,'_wwise_writer',None)
        if writer is not None:return writer
        return super().__new__(cls)
    def __init__(self, data: bytes, base: int=0):
        self.data=data; self.pos=0; self.base=base; self.fields=[]
    def left(self): return len(self.data)-self.pos
    def need(self,n):
        if self.pos+n>len(self.data): raise ParseError('need %d at +0x%X, left %d'%(n,self.pos,self.left()))
    def _add(self,name,typ,off,size,val,**extra):
        d={'name':name,'type':typ,'offset':self.base+off,'relative_offset':off,'size':size,'value':val}; d.update(extra); self.fields.append(d); return val
    def u8(self,n): off=self.pos; self.need(1); v=self.data[self.pos]; self.pos+=1; return self._add(n,'u8',off,1,v)
    def s8(self,n): off=self.pos; self.need(1); v=struct.unpack_from('<b',self.data,self.pos)[0]; self.pos+=1; return self._add(n,'s8',off,1,v)
    def u16(self,n): off=self.pos; self.need(2); v=struct.unpack_from('<H',self.data,self.pos)[0]; self.pos+=2; return self._add(n,'u16',off,2,v)
    def s16(self,n): off=self.pos; self.need(2); v=struct.unpack_from('<h',self.data,self.pos)[0]; self.pos+=2; return self._add(n,'s16',off,2,v)
    def u32(self,n,kind=None): off=self.pos; self.need(4); v=struct.unpack_from('<I',self.data,self.pos)[0]; self.pos+=4; return self._add(n,'u32',off,4,v,semantic_kind=kind)
    def s32(self,n): off=self.pos; self.need(4); v=struct.unpack_from('<i',self.data,self.pos)[0]; self.pos+=4; return self._add(n,'s32',off,4,v)
    def f32(self,n): off=self.pos; self.need(4); v=struct.unpack_from('<f',self.data,self.pos)[0]; self.pos+=4; return self._add(n,'f32',off,4,v)
    def f64(self,n): off=self.pos; self.need(8); v=struct.unpack_from('<d',self.data,self.pos)[0]; self.pos+=8; return self._add(n,'f64',off,8,v)
    def var(self,n):
        off=self.pos; value=0; count=0
        while True:
            self.need(1); b=self.data[self.pos]; self.pos+=1; count+=1
            value=(value<<7)|(b&0x7F)
            if not (b&0x80): break
            if count>5: raise ParseError('varint too long')
        return self._add(n,'var',off,count,value)
    def bytes(self,n,count): off=self.pos; self.need(count); v=self.data[self.pos:self.pos+count]; self.pos+=count; self._add(n,'bytes',off,count,v.hex()); return v


def _field_result(r:R,start:int,name:str,**extra):
    d={'name':name,'start':start,'end':r.pos,'size':r.pos-start}; d.update(extra); return d

def parse_fx(r:R):
    st=r.pos; override=r.u8('fx.override_parent'); count=r.u8('fx.count'); slots=[]
    bypass=None
    if count:
        bypass=r.u8('fx.bypass_all')
        for i in range(count):
            slots.append({'index':r.u8('fx[%d].index'%i),'fx_id':r.u32('fx[%d].id'%i,'fx'),'flags':r.u8('fx[%d].flags'%i)})
    return _field_result(r,st,'fx',override_parent=bool(override),count=count,bypass_all=bypass,slots=slots)

def parse_metadata(r:R):
    st=r.pos; override=r.u8('metadata.override_parent'); count=r.u8('metadata.count'); slots=[]
    for i in range(count):
        slots.append({'index':r.u8('metadata[%d].index'%i),'fx_id':r.u32('metadata[%d].id'%i,'fx'),'is_share_set':bool(r.u8('metadata[%d].share'%i))})
    return _field_result(r,st,'metadata',override_parent=bool(override),count=count,slots=slots)

def _decode_union(raw:bytes, prop_id:int, modulator=False):
    uv=struct.unpack('<I',raw)[0]; fv=struct.unpack('<f',raw)[0]
    if not modulator and prop_id in AKPROP_OBJECT_IDS: return {'encoding':'object_id','value':uv}
    if modulator and prop_id in (0,5): return {'encoding':'u32','value':uv}
    if math.isfinite(fv): return {'encoding':'float','value':fv,'raw_u32':uv}
    return {'encoding':'u32','value':uv}

def parse_prop_bundle(r:R,prefix='props',ranged=False,modulator=False):
    st=r.pos; count=r.u8(prefix+'.count'); ids=[]
    for i in range(count): ids.append(r.u8('%s[%d].id'%(prefix,i)))
    vals=[]
    for i,pid in enumerate(ids):
        name=(AKMODPROP_150 if modulator else AKPROP_150).get(pid,'Prop_0x%02X'%pid)
        if ranged:
            off=r.pos; a=r.bytes('%s[%d].min_raw'%(prefix,i),4); b=r.bytes('%s[%d].max_raw'%(prefix,i),4)
            vals.append({'id':pid,'name':name,'min':_decode_union(a,pid,modulator),'max':_decode_union(b,pid,modulator),'offset':off})
        else:
            off=r.pos; raw=r.bytes('%s[%d].raw'%(prefix,i),4)
            vals.append({'id':pid,'name':name,'decoded':_decode_union(raw,pid,modulator),'offset':off})
    return _field_result(r,st,prefix,count=count,items=vals)

def parse_positioning(r:R):
    st=r.pos; bits=r.u8('positioning.bits')
    override=bool(bits&1); has_listener=bool(bits&2); panner=(bits>>2)&3; pos_type=(bits>>5)&3
    out={'override_parent':override,'listener_relative':has_listener,'panner_type':panner,'position_type':pos_type}
    if override and has_listener:
        b3=r.u8('positioning.bits3d'); out['bits3d']=b3
        out['spatialization_mode']=b3&3; out['enable_attenuation']=bool(b3&(1<<3)); out['hold_emitter']=bool(b3&(1<<4)); out['hold_listener']=bool(b3&(1<<5)); out['diffraction']=bool(b3&(1<<6))
        # v150 stores AttenuationID in AkPropBundle (0x55), not as a separate field.
        if pos_type != 0:
            out['path_mode']=r.u8('positioning.path_mode'); out['transition_time']=r.s32('positioning.transition_ms')
            n=r.u32('positioning.vertex_count'); verts=[]
            for i in range(n): verts.append([r.f32('positioning.v%d.x'%i),r.f32('positioning.v%d.y'%i),r.f32('positioning.v%d.z'%i),r.s32('positioning.v%d.duration'%i)])
            out['vertices']=verts
            m=r.u32('positioning.playlist_count'); items=[]
            for i in range(m): items.append({'vertex_offset':r.u32('positioning.path%d.offset'%i),'vertex_count':r.u32('positioning.path%d.count'%i)})
            ranges=[]
            for i in range(m): ranges.append([r.f32('positioning.path%d.xrange'%i),r.f32('positioning.path%d.yrange'%i),r.f32('positioning.path%d.zrange'%i)])
            out['playlist']=items; out['ranges']=ranges
    return _field_result(r,st,'positioning',**out)

def parse_aux(r:R):
    st=r.pos; bits=r.u8('aux.bits'); has=bool(bits&(1<<3)); ids=[]
    if has:
        for i in range(4): ids.append(r.u32('aux.user[%d]'%i,'aux_bus'))
    reflection=r.u32('aux.reflections','aux_bus')
    return _field_result(r,st,'aux',bits=bits,override_user=bool(bits&(1<<2)),has_aux=has,override_reflections=bool(bits&(1<<4)),aux_ids=ids,reflection_aux_bus=reflection)

def parse_adv(r:R):
    st=r.pos; b1=r.u8('advanced.flags1'); q=r.u8('advanced.virtual_queue'); maxn=r.u16('advanced.max_instances'); below=r.u8('advanced.below_threshold'); b2=r.u8('advanced.flags2')
    return _field_result(r,st,'advanced',flags1=b1,virtual_queue=q,max_instances=maxn,below_threshold=below,flags2=b2,
        kill_newest=bool(b1&1),use_virtual=bool(b1&2),ignore_parent_max=bool(b1&8),override_virtual=bool(b1&16),normalize_loudness=bool(b2&4),enable_envelope=bool(b2&8))

def parse_state_chunk(r:R):
    st=r.pos; props=[]; np=r.var('state.property_count')
    for i in range(np): props.append({'property_id':r.var('state.prop%d.id'%i),'accum_type':r.u8('state.prop%d.accum'%i),'in_db':bool(r.u8('state.prop%d.in_db'%i))})
    groups=[]; ng=r.var('state.group_count')
    for i in range(ng):
        gid=r.u32('state.group%d.id'%i,'state_group'); sync=r.u8('state.group%d.sync'%i); ns=r.var('state.group%d.state_count'%i); states=[]
        for j in range(ns):
            sid=r.u32('state.group%d.state%d.id'%(i,j),'state_value'); pc=r.u16('state.group%d.state%d.prop_count'%(i,j)); pids=[r.u16('state.group%d.state%d.prop%d.id'%(i,j,k)) for k in range(pc)]; vals=[r.f32('state.group%d.state%d.prop%d.value'%(i,j,k)) for k in range(pc)]
            states.append({'state_id':sid,'properties':[{'id':pids[k],'value':vals[k]} for k in range(pc)]})
        groups.append({'group_id':gid,'sync_type':sync,'states':states})
    return _field_result(r,st,'state',properties=props,groups=groups)

def parse_rtpc(r:R,prefix='rtpc'):
    st=r.pos; n=r.u16(prefix+'.curve_count'); curves=[]
    for i in range(n):
        rid=r.u32('%s[%d].id'%(prefix,i),'rtpc'); typ=r.u8('%s[%d].type'%(prefix,i)); accum=r.u8('%s[%d].accum'%(prefix,i)); pid=r.var('%s[%d].param_id'%(prefix,i)); cid=r.u32('%s[%d].curve_id'%(prefix,i)); scaling=r.u8('%s[%d].scaling'%(prefix,i)); np=r.u16('%s[%d].point_count'%(prefix,i)); pts=[]
        for j in range(np): pts.append({'from':r.f32('%s[%d].p%d.from'%(prefix,i,j)),'to':r.f32('%s[%d].p%d.to'%(prefix,i,j)),'interp':r.u32('%s[%d].p%d.interp'%(prefix,i,j))})
        curves.append({'rtpc_id':rid,'rtpc_type':typ,'accum':accum,'param_id':pid,'curve_id':cid,'scaling':scaling,'points':pts})
    return _field_result(r,st,prefix,curves=curves)

def parse_node_base(r:R):
    st=r.pos; out={}
    out['fx']=parse_fx(r); out['metadata']=parse_metadata(r)
    out['override_bus_id']=r.u32('node.override_bus','bus'); out['parent_id']=r.u32('node.parent','hirc'); out['priority_midi_flags']=r.u8('node.priority_midi_flags')
    out['properties']=parse_prop_bundle(r,'node.properties',False); out['ranged_properties']=parse_prop_bundle(r,'node.ranged',True)
    out['positioning']=parse_positioning(r); out['aux']=parse_aux(r); out['advanced']=parse_adv(r); out['state']=parse_state_chunk(r); out['rtpc']=parse_rtpc(r)
    return _field_result(r,st,'node_base',**out)

def parse_children(r:R,prefix='children'):
    st=r.pos; n=r.u32(prefix+'.count'); ids=[r.u32('%s[%d]'%(prefix,i),'hirc') for i in range(n)]
    return _field_result(r,st,prefix,count=n,ids=ids)

def parse_event(obj:HircObject):
    r=R(obj.payload); n=r.var('event.action_count'); ids=[r.u32('event.action[%d]'%i,'action') for i in range(n)]
    tail=obj.payload[r.pos:]
    return {'semantic':'Event','actions':ids,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def parse_action_exceptions(r:R):
    n=r.var('action.exception_count'); out=[]
    for i in range(n): out.append({'id':r.u32('action.exception[%d].id'%i,'hirc'),'is_bus':bool(r.u8('action.exception[%d].is_bus'%i))})
    return out

def parse_action(obj:HircObject, bank:Bank):
    r=R(obj.payload); raw=r.u16('action.type'); target=r.u32('action.target','hirc'); scope=raw&0xFF; kind=raw&0xFF00
    idext_flags=r.u8('action.target_flags')
    props=parse_prop_bundle(r,'action.properties',False); ranged=parse_prop_bundle(r,'action.ranged',True)
    spec={'raw_type':raw,'kind_code':kind,'kind':ACTION_KIND.get(kind,'Action_0x%04X'%kind),'scope':scope,'target_id':target,'target_flags':idext_flags,'is_bus_target':bool(idext_flags&1),'properties':props,'ranged':ranged}
    # Action params are kind-specific. Decode known/common v150 forms and retain tail.
    try:
        if kind==0x0400: # Play
            spec['fade_curve_bits']=r.u8('action.play.fade_curve'); spec['bank_id']=r.u32('action.play.bank_id','bank'); spec['bank_type']=r.u32('action.play.bank_type')
        elif kind in (0x0100,0x0200,0x0300):
            spec['fade_curve_bits']=r.u8('action.active.fade_curve'); spec['specific_flags']=r.u8('action.active.specific_flags'); spec['exceptions']=parse_action_exceptions(r)
        elif kind in (0x0600,0x0700):
            spec['fade_curve_bits']=r.u8('action.value.fade_curve'); spec['exceptions']=parse_action_exceptions(r)
        elif kind in (0x0800,0x0900,0x0A00,0x0B00,0x0C00,0x0D00,0x0E00,0x0F00,0x2000):
            spec['fade_curve_bits']=r.u8('action.value.fade_curve'); spec['value_meaning']=r.u8('action.value.meaning'); spec['value_base']=r.f32('action.value.base'); spec['value_min']=r.f32('action.value.min'); spec['value_max']=r.f32('action.value.max'); spec['exceptions']=parse_action_exceptions(r)
        elif kind==0x1200: spec['state_group_id']=r.u32('action.state.group','state_group'); spec['state_id']=r.u32('action.state.value','state_value')
        elif kind==0x1900: spec['switch_group_id']=r.u32('action.switch.group','switch_group'); spec['switch_id']=r.u32('action.switch.value','switch_value')
        elif kind in (0x1300,0x1400):
            spec['rtpc_id']=r.u32('action.rtpc.id','rtpc'); spec['rtpc_value']=r.f32('action.rtpc.value')
        elif kind in (0x3100,0x3200):
            spec['is_audio_device']=bool(r.u8('action.setfx.device')); spec['slot']=r.u8('action.setfx.slot'); spec['fx_id']=r.u32('action.setfx.id','fx'); spec['shared']=bool(r.u8('action.setfx.shared')); spec['exceptions']=parse_action_exceptions(r)
        elif kind==0x3300:
            spec['bypass']=bool(r.u8('action.bypass.enabled')); spec['fx_slot']=r.u8('action.bypass.slot'); spec['exceptions']=parse_action_exceptions(r)
    except ParseError: pass
    tail=obj.payload[r.pos:]
    return {'semantic':'Action',**spec,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def parse_sound(obj:HircObject, bank:Bank):
    r=R(obj.payload); plugin=r.u32('sound.plugin_id'); stream=r.u8('sound.stream_type'); source=r.u32('sound.source_id','media'); size=r.u32('sound.in_memory_size'); bits=r.u8('sound.source_bits')
    # For v150 plugin type 2 can carry parameters. WoT/F135 regular codec sources don't.
    out={'semantic':'Sound','plugin_id':plugin,'plugin_type':plugin & 0x0F,'stream_type':stream,'source_id':source,'in_memory_size':size,'source_bits':bits,'embedded':source in bank.media()}
    if (plugin & 0x0F)==2:
        try:
            psz=r.u32('sound.plugin_param_size'); out['plugin_param_hex']=r.bytes('sound.plugin_params',psz).hex()
        except ParseError as e: out['plugin_param_error']=str(e)
    try: out['node_base']=parse_node_base(r)
    except ParseError as e: out['node_parse_error']=str(e)
    tail=obj.payload[r.pos:]
    return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def parse_random_sequence(obj:HircObject):
    r=R(obj.payload); out={'semantic':'RandomSequenceContainer'}
    try:
        out['node_base']=parse_node_base(r); out['loop_count']=r.u16('ranseq.loop_count'); out['loop_mod_min']=r.u16('ranseq.loop_mod_min'); out['loop_mod_max']=r.u16('ranseq.loop_mod_max'); out['transition_time']=r.f32('ranseq.transition_time'); out['transition_mod_min']=r.f32('ranseq.transition_mod_min'); out['transition_mod_max']=r.f32('ranseq.transition_mod_max'); out['avoid_repeat']=r.u16('ranseq.avoid_repeat'); out['transition_mode']=r.u8('ranseq.transition_mode'); out['random_mode']=r.u8('ranseq.random_mode'); out['mode']=r.u8('ranseq.mode'); bv=r.u8('ranseq.flags'); out['flags']={'raw':bv,'using_weight':bool(bv&1),'reset_each_play':bool(bv&2),'restart_backward':bool(bv&4),'continuous':bool(bv&8),'global':bool(bv&16)}; out['children']=parse_children(r); n=r.u16('ranseq.playlist_count'); pl=[]
        for i in range(n): pl.append({'play_id':r.u32('ranseq.playlist[%d].id'%i,'hirc'),'weight':r.s32('ranseq.playlist[%d].weight'%i)})
        out['playlist']=pl
    except ParseError as e: out['parse_error']=str(e)
    tail=obj.payload[r.pos:]; return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def parse_actor_mixer(obj:HircObject):
    r=R(obj.payload); out={'semantic':'ActorMixer'}
    try: out['node_base']=parse_node_base(r); out['children']=parse_children(r)
    except ParseError as e: out['parse_error']=str(e)
    tail=obj.payload[r.pos:]; return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def parse_switch(obj:HircObject):
    r=R(obj.payload); out={'semantic':'SwitchContainer'}
    try:
        out['node_base']=parse_node_base(r); out['group_type']=r.u8('switch.group_type'); out['group_id']=r.u32('switch.group_id','switch_group'); out['default_switch']=r.u32('switch.default','switch_value'); out['continuous_validation']=bool(r.u8('switch.continuous_validation')); out['children']=parse_children(r)
        ng=r.u32('switch.package_count'); packages=[]
        for i in range(ng):
            sid=r.u32('switch.package[%d].switch_id'%i,'switch_value'); ni=r.u32('switch.package[%d].count'%i); ids=[r.u32('switch.package[%d].node[%d]'%(i,j),'hirc') for j in range(ni)]; packages.append({'switch_id':sid,'node_ids':ids})
        out['packages']=packages; np=r.u32('switch.param_count'); params=[]
        for i in range(np):
            nid=r.u32('switch.param[%d].node'%i,'hirc'); f1=r.u8('switch.param[%d].flags'%i); f2=r.u8('switch.param[%d].mode'%i); fo=r.s32('switch.param[%d].fade_out'%i); fi=r.s32('switch.param[%d].fade_in'%i); params.append({'node_id':nid,'first_only':bool(f1&1),'continue_playback':bool(f1&2),'on_switch_mode':f2&7,'fade_out_ms':fo,'fade_in_ms':fi})
        out['params']=params
    except ParseError as e: out['parse_error']=str(e)
    tail=obj.payload[r.pos:]; return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def parse_attenuation(obj:HircObject):
    r=R(obj.payload); out={'semantic':'Attenuation'}
    try:
        out['height_spread']=bool(r.u8('atten.height_spread')); cone=bool(r.u8('atten.cone_enabled')); out['cone_enabled']=cone
        if cone:
            out['cone']={'inside_angle':r.f32('atten.cone.inside_angle'),'outside_angle':r.f32('atten.cone.outside_angle'),'outside_volume':r.f32('atten.cone.outside_volume'),'lo_pass':r.f32('atten.cone.lpf'),'hi_pass':r.f32('atten.cone.hpf')}
        ctu=[r.s8('atten.curve_to_use[%d]'%i) for i in range(19)]; out['curve_to_use']=ctu; nc=r.u8('atten.curve_count'); curves=[]
        for i in range(nc):
            scaling=r.u8('atten.curve[%d].scaling'%i); np=r.u16('atten.curve[%d].point_count'%i); pts=[]
            for j in range(np): pts.append({'from':r.f32('atten.curve[%d].p%d.from'%(i,j)),'to':r.f32('atten.curve[%d].p%d.to'%(i,j)),'interp':r.u32('atten.curve[%d].p%d.interp'%(i,j))})
            curves.append({'scaling':scaling,'points':pts})
        out['curves']=curves; out['rtpc']=parse_rtpc(r,'atten.rtpc')
    except ParseError as e: out['parse_error']=str(e)
    tail=obj.payload[r.pos:]; return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def parse_state(obj:HircObject):
    r=R(obj.payload); out={'semantic':'State'}
    try:
        n=r.u16('state_object.prop_count'); ids=[r.u16('state_object.prop[%d].id'%i) for i in range(n)]; vals=[r.f32('state_object.prop[%d].value'%i) for i in range(n)]; out['properties']=[{'id':ids[i],'value':vals[i]} for i in range(n)]
    except ParseError as e: out['parse_error']=str(e)
    tail=obj.payload[r.pos:]; return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def parse_bus(obj:HircObject):
    # Bus/AuxBus share the main v150 initial layout. Decode the high-value front
    # and common parameter blocks; preserve ducking/effect tails if a rare variant differs.
    r=R(obj.payload); out={'semantic':obj.type_name}
    try:
        ov=r.u32('bus.override_bus','bus'); out['override_bus_id']=ov
        if ov==0: out['device_shareset_id']=r.u32('bus.device_shareset','audio_device')
        out['properties']=parse_prop_bundle(r,'bus.properties',False); out['positioning']=parse_positioning(r); out['aux']=parse_aux(r)
        flags=r.u8('bus.flags'); out['flags']=flags; out['max_instances']=r.u16('bus.max_instances'); cfg=r.u32('bus.channel_config'); out['channel_config']={'raw':cfg,'num_channels':cfg&0xff,'config_type':(cfg>>8)&0xf,'channel_mask':(cfg>>12)&0xfffff}; out['hdr_flags']=r.u8('bus.hdr_flags'); out['recovery_time']=r.s32('bus.recovery_time'); out['max_duck_volume']=r.f32('bus.max_duck_volume'); nd=r.u32('bus.duck_count'); ducks=[]
        for i in range(nd): ducks.append({'bus_id':r.u32('bus.duck[%d].id'%i,'bus'),'volume':r.f32('bus.duck[%d].volume'%i),'fade_out_ms':r.s32('bus.duck[%d].fade_out'%i),'fade_in_ms':r.s32('bus.duck[%d].fade_in'%i),'curve':r.u8('bus.duck[%d].curve'%i),'target_prop':r.u8('bus.duck[%d].target_prop'%i)})
        out['ducks']=ducks
        # v150 bus effect slots (no legacy count prefix): owned effect slots + metadata
        out['fx_owned']=parse_fx_owned(r); out['metadata_owned']=parse_metadata_owned(r); out['rtpc']=parse_rtpc(r,'bus.rtpc'); out['state']=parse_state_chunk(r)
    except ParseError as e: out['parse_error']=str(e)
    tail=obj.payload[r.pos:]; return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def parse_fx_owned(r:R):
    st=r.pos; count=r.u8('busfx.count'); slots=[]; bypass=None
    if count:
        bypass=r.u8('busfx.bypass_all')
        for i in range(count): slots.append({'index':r.u8('busfx[%d].index'%i),'fx_id':r.u32('busfx[%d].id'%i,'fx'),'flags':r.u8('busfx[%d].flags'%i)})
    return _field_result(r,st,'bus_fx',count=count,bypass_all=bypass,slots=slots)

def parse_metadata_owned(r:R):
    st=r.pos; count=r.u8('busmeta.count'); slots=[]
    for i in range(count): slots.append({'index':r.u8('busmeta[%d].index'%i),'fx_id':r.u32('busmeta[%d].id'%i,'fx'),'shared':bool(r.u8('busmeta[%d].share'%i))})
    return _field_result(r,st,'bus_metadata',count=count,slots=slots)

def parse_modulator(obj:HircObject):
    r=R(obj.payload); out={'semantic':obj.type_name}
    try: out['properties']=parse_prop_bundle(r,'mod.properties',False,True); out['ranged_properties']=parse_prop_bundle(r,'mod.ranged',True,True); out['rtpc']=parse_rtpc(r,'mod.rtpc')
    except ParseError as e: out['parse_error']=str(e)
    tail=obj.payload[r.pos:]; return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}


def parse_layer_container(obj:HircObject):
    r=R(obj.payload); out={'semantic':'LayerContainer'}
    try:
        out['node_base']=parse_node_base(r); out['children']=parse_children(r); nl=r.u32('layer.layer_count'); layers=[]
        for i in range(nl):
            lid=r.u32('layer[%d].id'%i,'hirc'); rtpc=parse_rtpc(r,'layer[%d].rtpc'%i); rid=r.u32('layer[%d].crossfade_rtpc_id'%i,'rtpc'); rtype=r.u8('layer[%d].crossfade_rtpc_type'%i); na=r.u32('layer[%d].assoc_count'%i); assoc=[]
            for j in range(na):
                cid=r.u32('layer[%d].assoc[%d].child'%(i,j),'hirc'); np=r.u32('layer[%d].assoc[%d].point_count'%(i,j)); pts=[]
                for k in range(np): pts.append({'from':r.f32('layer[%d].assoc[%d].p%d.from'%(i,j,k)),'to':r.f32('layer[%d].assoc[%d].p%d.to'%(i,j,k)),'interp':r.u32('layer[%d].assoc[%d].p%d.interp'%(i,j,k))})
                assoc.append({'child_id':cid,'points':pts})
            layers.append({'layer_id':lid,'rtpc':rtpc,'crossfade_rtpc_id':rid,'crossfade_rtpc_type':rtype,'associations':assoc})
        out['layers']=layers; out['continuous_validation']=bool(r.u8('layer.continuous_validation'))
    except ParseError as e: out['parse_error']=str(e)
    tail=obj.payload[r.pos:]; return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def parse_fx_object(obj:HircObject):
    r=R(obj.payload); out={'semantic':obj.type_name}
    try:
        fxid=r.u32('fxobj.plugin_id'); out['plugin_id']=fxid; out['plugin_type']=fxid&0x0F
        psz=r.u32('fxobj.param_size'); out['plugin_param_size']=psz; out['plugin_param_hex']=r.bytes('fxobj.param_block',psz).hex()
        nm=r.u8('fxobj.media_count'); media=[]
        for i in range(nm): media.append({'index':r.u8('fxobj.media[%d].index'%i),'source_id':r.u32('fxobj.media[%d].source'%i,'media')})
        out['media']=media; out['rtpc']=parse_rtpc(r,'fxobj.rtpc'); out['state']=parse_state_chunk(r); nv=r.u16('fxobj.property_value_count'); vals=[]
        for i in range(nv): vals.append({'property_id':r.var('fxobj.value[%d].id'%i),'accum':r.u8('fxobj.value[%d].accum'%i),'value':r.f32('fxobj.value[%d].value'%i)})
        out['property_values']=vals
    except ParseError as e: out['parse_error']=str(e)
    tail=obj.payload[r.pos:]; return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}


def parse_audio_device(obj:HircObject):
    r=R(obj.payload); out={'semantic':'AudioDevice'}
    try:
        fxid=r.u32('device.plugin_id'); out['plugin_id']=fxid; psz=r.u32('device.param_size'); out['plugin_param_hex']=r.bytes('device.param_block',psz).hex(); nm=r.u8('device.media_count'); media=[]
        for i in range(nm): media.append({'index':r.u8('device.media[%d].index'%i),'source_id':r.u32('device.media[%d].source'%i,'media')})
        out['media']=media; out['rtpc']=parse_rtpc(r,'device.rtpc'); out['state']=parse_state_chunk(r); nv=r.u16('device.property_value_count'); vals=[]
        for i in range(nv): vals.append({'property_id':r.var('device.value[%d].id'%i),'accum':r.u8('device.value[%d].accum'%i),'value':r.f32('device.value[%d].value'%i)})
        out['property_values']=vals; out['effect_slots']=parse_fx_owned(r)
    except ParseError as e: out['parse_error']=str(e)
    tail=obj.payload[r.pos:]; return {**out,'fields':r.fields,'consumed':r.pos,'tail_hex':tail.hex(),'complete':not tail}

def semantic_decode(bank:Bank,obj:HircObject)->Dict[str,Any]:
    try:
        if obj.type_id==1:return parse_state(obj)
        if obj.type_id==2:return parse_sound(obj,bank)
        if obj.type_id==3:return parse_action(obj,bank)
        if obj.type_id==4:return parse_event(obj)
        if obj.type_id==5:return parse_random_sequence(obj)
        if obj.type_id==6:return parse_switch(obj)
        if obj.type_id==7:return parse_actor_mixer(obj)
        if obj.type_id in (8,18):return parse_bus(obj)
        if obj.type_id==9:return parse_layer_container(obj)
        if obj.type_id==14:return parse_attenuation(obj)
        if obj.type_id in (16,17):return parse_fx_object(obj)
        if obj.type_id in (19,20,22):return parse_modulator(obj)
        if obj.type_id==21:return parse_audio_device(obj)
    except Exception as e:
        return {'semantic':obj.type_name,'complete':False,'consumed':0,'tail_hex':obj.payload.hex(),'error':'%s: %s'%(type(e).__name__,e),'fields':[]}
    return {'semantic':obj.type_name,'complete':False,'consumed':0,'tail_hex':obj.payload.hex(),'fields':[],'note':'raw-preserved: semantic decoder not yet required for this object family'}

def attenuation_to_blender(att:Dict[str,Any])->Dict[str,Any]:
    """Return a loss-aware Blender mapping. Custom curves are retained for runtime."""
    out={'native_mapping':'approximate','curve_points':[]}
    curves=att.get('curves') or []
    if curves:
        # First curve normally represents volume vs distance. Keep exact points.
        out['curve_points']=curves[0].get('points',[])
        pts=out['curve_points']
        if pts:
            out['distance_reference']=float(pts[0]['from'])
            out['distance_max']=float(pts[-1]['from'])
    cone=att.get('cone')
    if cone:
        out['cone_angle_inner']=cone.get('inside_angle'); out['cone_angle_outer']=cone.get('outside_angle'); out['cone_volume_outer']=cone.get('outside_volume')
    return out
