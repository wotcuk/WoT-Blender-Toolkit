"""Classify v150 fields into native controls, specialized editors and residual fields."""
import re,copy
from . import curves,tables

# Only complete equivalents are hidden. Bitfields remain visible when they also
# carry flags not exposed by the existing UI.
NODE={'node.parent','node.override_bus','advanced.max_instances'}
ACTION={'action.type','action.target','action.fade','action.group_id','action.value_id','action.fx_id','action.slot','action.bypass','action.specific_flags'}
RANSEQ={'ranseq.mode','ranseq.loop_count','ranseq.avoid_repeat','ranseq.transition_time'}
BUS={'bus.override_bus','bus.channel_config','bus.max_instances','bus.recovery_time','bus.max_duck_volume'}

def sources(record):
    yield ('codec','values'),record.get('values',{})
    for name,node in record.get('nodes',{}).items():yield ('codec','nodes',name,'values'),node.get('values',{})
    for name,plug in record.get('plugins',{}).items():
        if plug.get('decoded',{}).get('complete'):yield ('codec','plugins',name,'decoded','values'),plug['decoded']['values']

def covered(tid,key,values,path,record):
    if key.endswith('.encoding'):return True
    if key in record.get('nodes',{}) or key in record.get('plugins',{}):return True
    if len(path)>2:return False
    if tid in (2,5,6,7,9) and key in NODE:return True
    if tid in (2,5,6,7,9):
        m=re.match(r'node\.properties\[(\d+)\]\.(id|raw)$',key)
        if m and values.get('node.properties[%s].id'%m[1]) in (0,1,2,3,0x55):return True
    if tid==2 and key=='sound.source_id':return True
    if tid==3 and key in ACTION:return True
    if tid==3 and key=='action.value.base' and values.get('action.type',0)&0xff00 in (0x800,0xa00,0xe00,0x1300,0x2000):return True
    if tid==4 and (key=='event.action_count' or key.startswith('event.action[')):return True
    if tid in (5,6,7,9) and (key=='children.count' or key.startswith('children[')):return True
    if tid==5 and key in RANSEQ:return True
    if tid==6 and key in ('switch.group_id','switch.default','switch.group_type','switch.continuous_validation'):return True
    if tid in (8,18) and key in BUS:return True
    if tid in (10,11,12,13) and key in ('music.children.count','music.children[0]'):return True
    if tid==14 and key in ('atten.cone_enabled','atten.cone.inside_angle','atten.cone.outside_angle','atten.cone.outside_volume'):return True
    if tid==15 and key=='dialogue.probability':return True
    if tid in (16,17,21) and key.endswith('.plugin_id'):return True
    if tid in (19,20,22):
        m=re.match(r'mod\.properties\[(\d+)\]\.(id|raw)$',key)
        if m and m[2]=='raw' and values.get('mod.properties[%s].id'%m[1]) in (0,2,3,4,5,6,7,8,10,11,12,13,14,15,17,19,20):return True
    return False

# Only verified boolean bytes; do not infer bool from a numeric 0/1.
BOOL_KEYS={'fx.override_parent','metadata.override_parent','switch.continuous_validation','layer.continuous_validation','atten.height_spread','atten.cone_enabled','meter.override','action.bypass_transition','action.seek_relative','action.snap_marker','action.device','action.shared','action.bypass'}
PLUGIN_BOOL={'enabled','enable','process_lfe','process_center','feedback_enabled','enable_early_reflections','enable_tone_controls','enable_lfo','infinite_hold','apply_downstream_volume','enable_feedback','enable_crossfeed','sync_dry','oscillator1_invert','oscillator2_invert','channel_link','allow_3d_audio','allow_system_audio_objects','link_stereo_pairs','stereo','hardware_acceleration','frequency_sweep','bypass'}
BIT_FIELDS={'advanced.flags1':[(1,'Kill newest'),(2,'Use virtual voice'),(8,'Ignore parent max instances'),(16,'Override virtual behavior')], 'advanced.flags2':[(4,'Normalize loudness'),(8,'Enable envelope')], 'ranseq.flags':[(1,'Use playlist weights'),(2,'Reset each play'),(4,'Restart backward'),(16,'Global playback')], 'positioning.bits3d':[(8,'Enable attenuation')]}

def bool_field(key,val,path):
    if not isinstance(val,int) or val not in (0,1):return False
    if key in BOOL_KEYS or re.fullmatch(r'(?:metadata|busmeta)\[\d+\]\.share|state\.prop\d+\.in_db|action\.exception\[\d+\]\.is_bus',key):return True
    return path[1]=='plugins' and (key.rsplit('.',1)[-1] in PLUGIN_BOOL or re.search(r'(?:module_bypass|band_bypass)\[\d+\]$',key))

def boolean_controls(obj):
    record=obj.get('codec') or {};tid=int(obj['type_id']);out=[]
    for path,values in sources(record):
        for key,val in values.items():
            if covered(tid,key,values,path,record):continue
            # Row-specific flags remain in their table; common booleans get primary controls.
            if bool_field(key,val,path) and (not tables.group_for(key) or key in BOOL_KEYS) and path[1]!='plugins':
                out.append(field(key,val,path))
            if key in BIT_FIELDS and isinstance(val,int):
                for mask,label in BIT_FIELDS[key]:
                    out.append({'kind':'toggle','label':label,'path':path+(key,),'bitmask':mask,'integer_bool':True})
    return out

def field(key,val,path,readonly=False):
    if readonly:return {'kind':'info','label':key,'text':str(val)}
    if bool_field(key,val,path):return {'kind':'toggle','label':key.replace('_',' ').replace('.',' / '),'path':path+(key,),'integer_bool':True}
    return {'kind':'text','label':key,'path':path+(key,),'parse':('zstring' if key.startswith('marker[') and key.endswith('.name') else 'hexbytes') if isinstance(val,str) else 'float_value' if isinstance(val,float) else 'integer_value'}

def catalog(obj):
    record=obj.get('codec') or {};tid=int(obj['type_id']);groups={};residual=[];graphs=[]
    for name,plugin in record.get('plugins',{}).items():
        if not plugin.get('decoded',{}).get('complete'):
            raw=record.get('values',{}).get(name,'');residual.append({'kind':'info','label':name+' (opaque)','text':'%d bytes preserved; not a decoded parameter block'%(len(raw)//2)})
    for path,values in sources(record):
        found=list(curves.discover(values,path));graphs.extend(found)
        for key,val in values.items():
            if not isinstance(val,(int,float,str)) or covered(tid,key,values,path,record):continue
            if any(key.startswith(c['prefix']+'.') for c in found):continue
            group='Plugin parameters' if path[1]=='plugins' else tables.group_for(key)
            if key.startswith('tree.node[') and record.get('tree') is not None:continue
            if bool_field(key,val,path) and (not group or (key in BOOL_KEYS and path[1]!='plugins')):continue
            known_mask={'advanced.flags1':27,'advanced.flags2':12,'ranseq.flags':31 if tid==5 else 0}.get(key,0)
            if key=='positioning.bits3d' and tid in (2,5,6,7,9) and len(path)==2:known_mask=123
            if known_mask and isinstance(val,int):
                extra=val & ~known_mask
                if extra:residual.append({'kind':'text','label':key+' (unmapped bits)','path':path+(key,),'parse':'int_auto','display':'hex','raw_mask':255 & ~known_mask})
                continue
            dest=groups.setdefault(group,[]) if group else residual
            dest.append(field(key,val,path,tables.structural(key)))
    if record.get('tree') is not None:
        dest=groups.setdefault('Music / decision routing',[])
        for i,row in enumerate(record['tree']):
            dest.append({'kind':'section','label':'Node %d · %s · depth %s'%(i,row['role'],row['depth'])})
            for key,val in row.items():
                if isinstance(val,int) and key not in ('index','depth','parent'):
                    dest.append(field(key,val,('codec','tree',i)))
    return groups,residual,graphs
