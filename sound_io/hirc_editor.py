# -*- coding: utf-8 -*-
"""Property dialogs used by the integrated Wwise HIRC graph tab.

These are operators, not N-panel panels. They are launched from the existing
modal Wwise editor and reopen that editor after applying a graph change.
"""
from __future__ import annotations

import copy
import bpy

from .hirc_graph import HIRC_TYPE_INFO, add_graph_object, default_node
from .wwise_offline_core import fnv1_32
from .project import load_project, save_project, variants_from_record


def _collection(name):
    return bpy.data.collections.get(str(name or ''))


def _schedule_reopen(event_name, collection_name):
    def cb():
        try:
            for win in bpy.context.window_manager.windows:
                for area in win.screen.areas:
                    if area.type != 'VIEW_3D': continue
                    region = next((r for r in area.regions if r.type == 'WINDOW'), None)
                    if region is None: continue
                    with bpy.context.temp_override(window=win, area=area, region=region, space_data=area.spaces.active):
                        bpy.ops.wot_sound.edit_audio('INVOKE_DEFAULT', event_name=event_name, collection_name=collection_name, start_tab='HIRC')
                    return None
        except Exception:
            import traceback; traceback.print_exc()
        return None
    bpy.app.timers.register(cb, first_interval=0.10)


def _type_items(self, context):
    return [(str(k), '%02d  %s' % (k, v[0]), v[1]) for k,v in sorted(HIRC_TYPE_INFO.items())]


def _graph_context(self):
    col=_collection(self.collection_name)
    if col is None: return None,None,None
    project=load_project(col); rec=dict(project.setdefault('events',{}).get(self.event_name,{}) or {})
    graph=copy.deepcopy(rec.get('hirc_graph') or {})
    return col,rec,graph


def _object_items(self, context):
    _col,_rec,g=_graph_context(self)
    items=[('0','None','No object')]
    for o in (g or {}).get('objects') or []:
        oid=int(o.get('object_id',0)) & 0xffffffff; tid=int(o.get('type_id',0)); name=str(o.get('name') or HIRC_TYPE_INFO.get(tid,('HIRC',))[0])
        items.append((str(oid),'%s  [%s]'%(name,HIRC_TYPE_INFO.get(tid,('?',))[0]),'ID %u'%oid))
    return items


def _event_items(self, context):
    _col,_rec,g=_graph_context(self)
    items=[('0','None','Not attached to an Event')]
    for o in (g or {}).get('objects') or []:
        if int(o.get('type_id',0)) != 4: continue
        oid=int(o.get('object_id',0)) & 0xffffffff
        items.append((str(oid),str(o.get('name') or 'Event'),'Event ID %u'%oid))
    return items


def _id_from_enum(v):
    try: return int(str(v or '0')) & 0xffffffff
    except Exception: return 0


def _named_id(v):
    text=str(v or '').strip()
    if not text: return 0
    try: return int(text,0) & 0xffffffff
    except Exception: return fnv1_32(text)


def _enum_from_id(v): return str(int(v or 0)&0xffffffff)


class WOT_SOUND_OT_hirc_add(bpy.types.Operator):
    bl_idname='wot_sound.hirc_add'; bl_label='Add Wwise HIRC Object'; bl_options={'REGISTER','UNDO'}
    event_name:bpy.props.StringProperty(options={'HIDDEN'})
    collection_name:bpy.props.StringProperty(options={'HIDDEN'})
    type_id:bpy.props.EnumProperty(name='Object Type',items=_type_items)
    def invoke(self,context,event): return context.window_manager.invoke_props_dialog(self,width=480)
    def draw(self,context):
        self.layout.prop(self,'type_id')
        self.layout.label(text='HIRC 1 is intentionally absent: WoT v150 uses inline StateChunk.',icon='INFO')
    def execute(self,context):
        col,rec,graph=_graph_context(self)
        if col is None or not rec: self.report({'ERROR'},'Wwise Event/project not found'); return {'CANCELLED'}
        try:
            graph,obj=add_graph_object(graph,self.event_name,int(self.type_id))
            if int(self.type_id)==3:
                root=int(graph.get('root_event_id',0) or 0)
                for candidate in graph.get('objects') or []:
                    if int(candidate.get('type_id',0))==4 and int(candidate.get('object_id',0))==root:
                        actions=candidate.setdefault('params',{}).setdefault('actions',[])
                        if int(obj['object_id']) not in [int(x) for x in actions]: actions.append(int(obj['object_id']))
                        break
            rec['hirc_graph']=graph; rec['hirc_graph_dirty']=True
            project=load_project(col); project['events'][self.event_name]=rec; save_project(col,project)
            self.report({'INFO'},'Added %s' % obj.get('name'))
            _schedule_reopen(self.event_name,col.name); return {'FINISHED'}
        except Exception as exc: self.report({'ERROR'},str(exc)); return {'CANCELLED'}


_ACTION_ITEMS=[
 ('PLAY','Play','Play target object'),('STOP','Stop','Stop target'),('PAUSE','Pause','Pause target'),('RESUME','Resume','Resume target'),
 ('MUTE','Mute','Mute target'),('UNMUTE','Unmute','Unmute target'),('SET_VOLUME','Set Volume','Set target volume'),('RESET_VOLUME','Reset Volume','Reset volume'),
 ('SET_PITCH','Set Pitch','Set pitch'),('RESET_PITCH','Reset Pitch','Reset pitch'),('SET_LPF','Set LPF','Set low-pass'),('RESET_LPF','Reset LPF','Reset low-pass'),
 ('SET_HPF','Set HPF','Set high-pass'),('SET_STATE','Set State','Set Wwise State'),('SET_SWITCH','Set Switch','Set Wwise Switch'),('SET_RTPC','Set RTPC','Set game parameter'),
 ('PLAY_EVENT','Play Event','Trigger another Event'),('SET_FX','Set FX','Assign effect'),('BYPASS_FX','Bypass FX','Bypass effect')]


class WOT_SOUND_OT_hirc_edit(bpy.types.Operator):
    bl_idname='wot_sound.hirc_edit'; bl_label='Wwise HIRC Object Properties'; bl_options={'REGISTER','UNDO'}
    event_name:bpy.props.StringProperty(options={'HIDDEN'})
    collection_name:bpy.props.StringProperty(options={'HIDDEN'})
    object_index:bpy.props.IntProperty(options={'HIDDEN'},default=-1)
    object_name:bpy.props.StringProperty(name='Name')
    parent_object:bpy.props.EnumProperty(name='Parent',items=_object_items)
    output_bus_object:bpy.props.EnumProperty(name='Output Bus',items=_object_items)
    attenuation_object:bpy.props.EnumProperty(name='Attenuation',items=_object_items)
    target_object:bpy.props.EnumProperty(name='Target',items=_object_items)
    owner_event_object:bpy.props.EnumProperty(name='Triggered by Event',items=_event_items)
    action_fx_object:bpy.props.EnumProperty(name='Effect',items=_object_items)
    volume_db:bpy.props.FloatProperty(name='Volume (dB)',default=0.0,soft_min=-96.0,soft_max=24.0)
    pitch_cents:bpy.props.FloatProperty(name='Pitch (cents)',default=0.0,soft_min=-2400.0,soft_max=2400.0)
    lpf:bpy.props.FloatProperty(name='LPF',default=0.0,min=0.0,max=100.0)
    hpf:bpy.props.FloatProperty(name='HPF',default=0.0,min=0.0,max=100.0)
    positioning_3d:bpy.props.BoolProperty(name='3D Positioning',default=False)
    spatialization_mode:bpy.props.IntProperty(name='Spatialization Mode',default=0,min=0,max=3)
    max_instances:bpy.props.IntProperty(name='Max Instances (0 = unlimited)',default=0,min=0,max=65535)
    action_kind:bpy.props.EnumProperty(name='Action',items=_ACTION_ITEMS,default='PLAY')
    action_scope:bpy.props.IntProperty(name='Scope',default=3,min=0,max=255)
    fade_curve:bpy.props.IntProperty(name='Fade Curve',default=4,min=0,max=255)
    action_value:bpy.props.FloatProperty(name='Value',default=0.0)
    action_state_group:bpy.props.StringProperty(name='State Group (name or ID)',default='0')
    action_state_id:bpy.props.StringProperty(name='State (name or ID)',default='0')
    action_switch_group:bpy.props.StringProperty(name='Switch Group (name or ID)',default='0')
    action_switch_id:bpy.props.StringProperty(name='Switch (name or ID)',default='0')
    action_rtpc_id:bpy.props.StringProperty(name='Game Parameter / RTPC (name or ID)',default='0')
    action_rtpc_value:bpy.props.FloatProperty(name='RTPC Value',default=0.0)
    action_fx_slot:bpy.props.IntProperty(name='FX Slot',default=0,min=0,max=255)
    action_bypass:bpy.props.BoolProperty(name='Bypass',default=False)
    loop_count:bpy.props.IntProperty(name='Loop Count',default=1,min=0,max=65535)
    avoid_repeat:bpy.props.IntProperty(name='Avoid Repeat',default=1,min=0,max=65535)
    transition_ms:bpy.props.FloatProperty(name='Transition (ms)',default=0.0,min=0.0)
    sequence_mode:bpy.props.BoolProperty(name='Sequence Mode',default=False)
    continuous:bpy.props.BoolProperty(name='Continuous',default=False)
    switch_group_id:bpy.props.StringProperty(name='Switch/State Group ID',default='0')
    default_switch_id:bpy.props.StringProperty(name='Default Switch ID',default='0')
    channel_config:bpy.props.StringProperty(name='Channel Config',default='0x3102')
    recovery_time:bpy.props.IntProperty(name='Recovery Time (ms)',default=0)
    max_duck_volume:bpy.props.FloatProperty(name='Max Duck Volume',default=0.0)
    attenuation_max:bpy.props.FloatProperty(name='Max Distance',default=120.0,min=0.01)
    attenuation_mid:bpy.props.FloatProperty(name='Mid Distance',default=20.0,min=0.0)
    attenuation_mid_gain:bpy.props.FloatProperty(name='Mid Gain',default=-0.2)
    attenuation_end_gain:bpy.props.FloatProperty(name='End Gain',default=-1.0)
    cone_enabled:bpy.props.BoolProperty(name='Enable Cone',default=False)
    cone_inside:bpy.props.FloatProperty(name='Cone Inside Angle',default=360.0,min=0.0,max=360.0)
    cone_outside:bpy.props.FloatProperty(name='Cone Outside Angle',default=360.0,min=0.0,max=360.0)
    cone_volume:bpy.props.FloatProperty(name='Cone Outside Volume',default=0.0)
    plugin_id:bpy.props.StringProperty(name='Plugin ID',default='0')
    plugin_params:bpy.props.StringProperty(name='Plugin Parameters (hex)',default='')
    music_parent:bpy.props.EnumProperty(name='Music Parent',items=_object_items)
    music_child:bpy.props.EnumProperty(name='Primary Child',items=_object_items)
    probability:bpy.props.IntProperty(name='Probability / Weight',default=100,min=0,max=1000000)
    mod_value0:bpy.props.FloatProperty(name='Parameter 1',default=0.0)
    mod_value1:bpy.props.FloatProperty(name='Parameter 2',default=0.0)
    mod_value2:bpy.props.FloatProperty(name='Parameter 3',default=0.0)
    mod_value3:bpy.props.FloatProperty(name='Parameter 4',default=0.0)
    mod_value4:bpy.props.FloatProperty(name='Parameter 5',default=0.0)
    mod_value5:bpy.props.FloatProperty(name='Parameter 6',default=0.0)
    mod_value6:bpy.props.FloatProperty(name='Parameter 7',default=0.0)
    mod_value7:bpy.props.FloatProperty(name='Parameter 8',default=0.0)

    _type_id=0
    _mod_prop_ids=[]

    def _load(self):
        _col,_rec,g=_graph_context(self); objs=(g or {}).get('objects') or []
        if self.object_index<0 or self.object_index>=len(objs): return None
        o=objs[self.object_index]; p=o.get('params') or {}; self._type_id=int(o.get('type_id',0)); self.object_name=str(o.get('name') or '')
        n=p.get('node') or {}
        self.parent_object=_enum_from_id(n.get('parent_id',p.get('parent_id',0))); self.output_bus_object=_enum_from_id(n.get('output_bus_id',0)); self.attenuation_object=_enum_from_id(n.get('attenuation_id',0))
        self.volume_db=float(n.get('volume_db',0.0) or 0.0); self.pitch_cents=float(n.get('pitch_cents',0.0) or 0.0); self.lpf=float(n.get('lpf',0.0) or 0.0); self.hpf=float(n.get('hpf',0.0) or 0.0)
        self.positioning_3d=bool(n.get('positioning_3d')); self.spatialization_mode=int(n.get('spatialization_mode',0) or 0); self.max_instances=int(n.get('max_instances',0) or 0)
        self.target_object=_enum_from_id(p.get('target_id',0)); self.action_kind=str(p.get('kind','PLAY')); self.action_scope=int(p.get('scope',3)); self.fade_curve=int(p.get('fade_curve_bits',4))
        action_id=int(o.get('object_id',0)); owner=0
        for ev in objs:
            if int(ev.get('type_id',0))==4 and action_id in [int(x) for x in ((ev.get('params') or {}).get('actions') or [])]: owner=int(ev.get('object_id',0)); break
        self.owner_event_object=_enum_from_id(owner); self.action_value=float(p.get('value_base',p.get('rtpc_value',0.0)) or 0.0)
        self.action_state_group=str(int(p.get('state_group_id',0) or 0)); self.action_state_id=str(int(p.get('state_id',0) or 0)); self.action_switch_group=str(int(p.get('switch_group_id',0) or 0)); self.action_switch_id=str(int(p.get('switch_id',0) or 0)); self.action_rtpc_id=str(int(p.get('rtpc_id',0) or 0)); self.action_rtpc_value=float(p.get('rtpc_value',0.0) or 0.0); self.action_fx_object=_enum_from_id(p.get('fx_id',0)); self.action_fx_slot=int(p.get('slot',p.get('fx_slot',0)) or 0); self.action_bypass=bool(p.get('bypass',False))
        self.loop_count=int(p.get('loop_count',1) or 0); self.avoid_repeat=int(p.get('avoid_repeat',1) or 0); self.transition_ms=float(p.get('transition_time',0.0) or 0.0); self.sequence_mode=bool(int(p.get('mode',0) or 0)); self.continuous=bool(p.get('continuous'))
        self.switch_group_id=str(int(p.get('group_id',0) or 0)); self.default_switch_id=str(int(p.get('default_switch',0) or 0))
        self.channel_config=hex(int(p.get('channel_config',0x3102) or 0x3102)); self.recovery_time=int(p.get('recovery_time',0) or 0); self.max_duck_volume=float(p.get('max_duck_volume',0.0) or 0.0)
        curves=p.get('curves') or []; pts=(curves[0].get('points') if curves else []) or []
        if pts:
            self.attenuation_max=float(pts[-1].get('from',120.0)); self.attenuation_end_gain=float(pts[-1].get('to',-1.0))
            if len(pts)>1: self.attenuation_mid=float(pts[1].get('from',20.0)); self.attenuation_mid_gain=float(pts[1].get('to',-0.2))
        self.cone_enabled=bool(p.get('cone_enabled')); c=p.get('cone') or {}; self.cone_inside=float(c.get('inside_angle',360.0)); self.cone_outside=float(c.get('outside_angle',360.0)); self.cone_volume=float(c.get('outside_volume',0.0))
        self.plugin_id=str(int(p.get('plugin_id',0) or 0)); self.plugin_params=str(p.get('plugin_param_hex','') or '')
        if self._type_id in (8,18): self.output_bus_object=_enum_from_id(p.get('override_bus_id',0)); self.max_instances=int(p.get('max_instances',0) or 0)
        self.music_parent=_enum_from_id(p.get('parent_id',0)); ch=p.get('children') or []; self.music_child=_enum_from_id(ch[0] if ch else 0); self.probability=int(p.get('probability',100) or 0)
        vals=list(p.get('properties') or [])[:8]; self._mod_prop_ids=[int(x.get('id',i)) for i,x in enumerate(vals)]
        for i in range(8): setattr(self,'mod_value%d'%i,float(vals[i].get('value',0.0)) if i<len(vals) else 0.0)
        return o

    def invoke(self,context,event):
        if self._load() is None: self.report({'ERROR'},'HIRC object not found'); return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self,width=560)

    def draw(self,context):
        L=self.layout; tid=int(self._type_id); L.prop(self,'object_name'); L.label(text='HIRC %02d — %s'%(tid,HIRC_TYPE_INFO.get(tid,('Unknown',))[0]),icon='SOUND')
        if tid in (2,5,6,7,9):
            box=L.box(); box.label(text='Audio Node'); box.prop(self,'parent_object'); box.prop(self,'output_bus_object'); box.prop(self,'volume_db'); box.prop(self,'pitch_cents'); row=box.row(align=True); row.prop(self,'lpf'); row.prop(self,'hpf'); box.prop(self,'positioning_3d')
            if self.positioning_3d: box.prop(self,'spatialization_mode'); box.prop(self,'attenuation_object')
            box.prop(self,'max_instances')
        if tid==2:
            L.label(text='Media is linked automatically to this Sound variant.',icon='INFO')
        elif tid==3:
            box=L.box(); box.label(text='Action'); box.prop(self,'owner_event_object'); box.prop(self,'action_kind'); box.prop(self,'target_object'); row=box.row(align=True); row.prop(self,'action_scope'); row.prop(self,'fade_curve')
            if self.action_kind in {'SET_VOLUME','SET_PITCH','SET_LPF','SET_HPF'}: box.prop(self,'action_value')
            elif self.action_kind=='SET_STATE': box.prop(self,'action_state_group'); box.prop(self,'action_state_id')
            elif self.action_kind=='SET_SWITCH': box.prop(self,'action_switch_group'); box.prop(self,'action_switch_id')
            elif self.action_kind=='SET_RTPC': box.prop(self,'action_rtpc_id'); box.prop(self,'action_rtpc_value')
            elif self.action_kind in {'SET_FX','BYPASS_FX'}:
                box.prop(self,'action_fx_object'); box.prop(self,'action_fx_slot')
                if self.action_kind=='BYPASS_FX': box.prop(self,'action_bypass')
        elif tid==4:
            L.label(text='The Event action list is maintained by graph links.',icon='INFO')
        elif tid==5:
            box=L.box(); box.label(text='Random / Sequence'); row=box.row(align=True); row.prop(self,'loop_count'); row.prop(self,'avoid_repeat'); box.prop(self,'transition_ms'); box.prop(self,'sequence_mode'); box.prop(self,'continuous')
        elif tid==6:
            box=L.box(); box.label(text='Switch Routing'); box.prop(self,'switch_group_id'); box.prop(self,'default_switch_id'); L.label(text='Children are linked by their Parent control.',icon='INFO')
        elif tid in (8,18):
            box=L.box(); box.label(text='Bus'); box.prop(self,'output_bus_object'); box.prop(self,'channel_config'); box.prop(self,'max_instances'); box.prop(self,'recovery_time'); box.prop(self,'max_duck_volume')
        elif tid==9:
            L.label(text='Blend children use Parent links; RTPC layers remain in graph data.',icon='INFO')
        elif tid in (10,11,12,13):
            box=L.box(); box.label(text='Music Graph'); box.prop(self,'music_parent'); box.prop(self,'music_child'); L.label(text='Timeline/playlist structure uses the solved v150 schema factory.',icon='INFO')
        elif tid==14:
            box=L.box(); box.label(text='Distance Curve'); row=box.row(align=True); row.prop(self,'attenuation_mid'); row.prop(self,'attenuation_max'); row=box.row(align=True); row.prop(self,'attenuation_mid_gain'); row.prop(self,'attenuation_end_gain'); box.prop(self,'cone_enabled')
            if self.cone_enabled: row=box.row(align=True); row.prop(self,'cone_inside'); row.prop(self,'cone_outside'); box.prop(self,'cone_volume')
        elif tid==15:
            L.prop(self,'probability'); L.label(text='Dialogue object is authored from the solved v150 decision-tree schema.',icon='INFO')
        elif tid in (16,17,21):
            box=L.box(); box.label(text='Plugin'); box.prop(self,'plugin_id'); box.prop(self,'plugin_params'); L.label(text='Media/RTPC/State/FX slots are kept in the graph model.',icon='INFO')
        elif tid in (19,20,22):
            box=L.box(); box.label(text='Modulator Parameters')
            ids=list(getattr(self,'_mod_prop_ids',[]) or [])
            for i,pid in enumerate(ids[:8]):
                row=box.row(align=True); row.label(text='Parameter ID %d'%int(pid)); row.prop(self,'mod_value%d'%i,text='Value')
            if not ids: box.label(text='No scalar parameters in this object.',icon='INFO')
            L.label(text='RTPC/ranged bundles are preserved in the graph model.',icon='INFO')

    def execute(self,context):
        col,rec,g=_graph_context(self); objs=(g or {}).get('objects') or []
        if col is None or self.object_index<0 or self.object_index>=len(objs): return {'CANCELLED'}
        o=objs[self.object_index]; tid=int(o.get('type_id',0)); p=o.setdefault('params',{}); o['name']=self.object_name.strip() or o.get('name') or HIRC_TYPE_INFO.get(tid,('HIRC',))[0]
        if tid in (2,5,6,7,9):
            n=p.setdefault('node',default_node()); n['parent_id']=_id_from_enum(self.parent_object); n['output_bus_id']=_id_from_enum(self.output_bus_object); n['volume_db']=self.volume_db; n['pitch_cents']=self.pitch_cents; n['lpf']=self.lpf; n['hpf']=self.hpf; n['positioning_3d']=self.positioning_3d; n['spatialization_mode']=self.spatialization_mode; n['attenuation_id']=_id_from_enum(self.attenuation_object); n['max_instances']=self.max_instances
        if tid==3:
            p['kind']=self.action_kind; p['target_id']=_id_from_enum(self.target_object); p['scope']=self.action_scope; p['fade_curve_bits']=self.fade_curve
            if self.action_kind in {'SET_VOLUME','SET_PITCH','SET_LPF','SET_HPF'}: p['value_meaning']=0; p['value_base']=self.action_value; p['value_min']=0.0; p['value_max']=0.0
            elif self.action_kind=='SET_STATE': p['state_group_id']=_named_id(self.action_state_group); p['state_id']=_named_id(self.action_state_id)
            elif self.action_kind=='SET_SWITCH': p['switch_group_id']=_named_id(self.action_switch_group); p['switch_id']=_named_id(self.action_switch_id)
            elif self.action_kind=='SET_RTPC': p['rtpc_id']=_named_id(self.action_rtpc_id); p['rtpc_value']=self.action_rtpc_value
            elif self.action_kind=='SET_FX': p['fx_id']=_id_from_enum(self.action_fx_object); p['slot']=self.action_fx_slot; p['shared']=True
            elif self.action_kind=='BYPASS_FX': p['fx_slot']=self.action_fx_slot; p['bypass']=self.action_bypass
            aid=int(o.get('object_id',0)); owner=_id_from_enum(self.owner_event_object)
            for ev in objs:
                if int(ev.get('type_id',0))!=4: continue
                actions=[int(x) for x in ((ev.get('params') or {}).get('actions') or []) if int(x)!=aid]
                if int(ev.get('object_id',0))==owner: actions.append(aid)
                ev.setdefault('params',{})['actions']=actions
        elif tid==5: p['loop_count']=self.loop_count; p['avoid_repeat']=self.avoid_repeat; p['transition_time']=self.transition_ms; p['mode']=1 if self.sequence_mode else 0; p['continuous']=self.continuous
        elif tid==6:
            p['group_id']=_named_id(self.switch_group_id); p['default_switch']=_named_id(self.default_switch_id)
        elif tid in (8,18):
            try:p['channel_config']=int(self.channel_config,0)
            except Exception:p['channel_config']=0x3102
            p['override_bus_id']=_id_from_enum(self.output_bus_object); p['max_instances']=self.max_instances; p['recovery_time']=self.recovery_time; p['max_duck_volume']=self.max_duck_volume
        elif tid in (10,11,12,13): p['parent_id']=_id_from_enum(self.music_parent); p['children']=[_id_from_enum(self.music_child)] if _id_from_enum(self.music_child) else []
        elif tid==14:
            mid=max(0.0,min(self.attenuation_mid,self.attenuation_max)); end=max(mid,self.attenuation_max)
            p['curves']=[{'scaling':2,'points':[{'from':0.0,'to':0.0,'interp':4},{'from':mid,'to':self.attenuation_mid_gain,'interp':4},{'from':end,'to':self.attenuation_end_gain,'interp':4}]}]; p['curve_to_use']=[0,0,0]+[-1]*16; p['height_spread']=True; p['cone_enabled']=self.cone_enabled; p['cone']={'inside_angle':self.cone_inside,'outside_angle':self.cone_outside,'outside_volume':self.cone_volume,'lpf':0.0,'hpf':0.0}; p.setdefault('rtpc',{'curves':[]})
        elif tid==15: p['probability']=self.probability
        elif tid in (16,17,21):
            try:p['plugin_id']=int(self.plugin_id,0)
            except Exception:p['plugin_id']=0
            try: bytes.fromhex(self.plugin_params or '')
            except Exception: self.report({'ERROR'},'Plugin Parameters must be hexadecimal bytes'); return {'CANCELLED'}
            p['plugin_param_hex']=self.plugin_params.replace(' ','')
        elif tid in (19,20,22):
            ids=list(getattr(self,'_mod_prop_ids',[]) or [])
            p['properties']=[{'id':int(pid),'value':float(getattr(self,'mod_value%d'%i))} for i,pid in enumerate(ids[:8])]
        if o.get('source_payload_hex'):
            # The first explicit user edit converts this imported object from
            # byte preservation to control-driven serialization.
            o['rebuild_from_controls']=True
        # Rebuild simple parent/child lists from Parent controls.
        parent_map={}
        for x in objs:
            xp=x.get('params') or {}; xn=xp.get('node') or {}; parent=int(xn.get('parent_id',xp.get('parent_id',0)) or 0)
            if parent: parent_map.setdefault(parent,[]).append(int(x.get('object_id',0)))
        for x in objs:
            if int(x.get('type_id',0)) in (5,6,7,9):
                xp=x.setdefault('params',{}); xp['children']=parent_map.get(int(x.get('object_id',0)),[])
                if int(x.get('type_id',0))==5:
                    oldw={int(q.get('play_id',0)):int(q.get('weight',50000)) for q in xp.get('playlist') or []}; xp['playlist']=[{'play_id':cid,'weight':oldw.get(cid,50000)} for cid in xp['children']]; xp['using_weight']=bool(xp['playlist'])
        g['objects']=objs; g['selected']=self.object_index; g['auto_topology']=False; rec['hirc_graph']=g; rec['hirc_graph_dirty']=True
        project=load_project(col); project['events'][self.event_name]=rec; save_project(col,project); _schedule_reopen(self.event_name,col.name); return {'FINISHED'}


CLASSES=(WOT_SOUND_OT_hirc_add,WOT_SOUND_OT_hirc_edit)
