"""Grouped fields and safe row operations for flat Wwise arrays."""
import copy,re
# Row templates follow the actual v150 reader; nested arrays retain their
# descendants when reordered. No manual count editing is required.
RULES=(
 ('ranseq.playlist_count','ranseq.playlist[{i}]',{'id':0,'weight':50000}),
 ('action.exception_count','action.exception[{i}]',{'id':0,'is_bus':0}),
 ('marker.count','marker[{i}]',{'id':0,'position':0.,'name':'00'}),
 ('stinger.count','stinger[{i}]',{'trigger':0,'segment':0,'sync':0,'cue':0,'repeat_time':0,'lookahead':0}),
 ('switch.package_count','switch.package[{i}]',{'switch_id':0,'count':0}),
 ('switch.param_count','switch.param[{i}]',{'node':0,'flags':0,'mode':0,'fade_out':0,'fade_in':0}),
 ('state.property_count','state.prop{i}',{'id':0,'accum':0,'in_db':0}),
 ('state.group_count','state.group{i}',{'id':0,'sync':0,'state_count':0}),
 ('layer.layer_count','layer[{i}]',{'id':0,'rtpc.curve_count':0,'crossfade_rtpc_id':0,'crossfade_rtpc_type':0,'assoc_count':0}),
 ('fxobj.state.group_count','fxobj.state.group{i}',{'id':0,'sync':0,'state_count':0}),
)

def resize_rules(values,group):
    for count,pattern,defaults in RULES:
        if count in values and group==group_for(count):yield count,pattern,defaults
    for key in values:
        if re.fullmatch(r'switch\.package\[\d+\]\.count',key) and group=='Switch mapping':
            yield key,key[:-6]+'.node[{i}]',{'':0}
        m=re.fullmatch(r'((?:\w+\.)?state\.group\d+)\.state_count',key)
        if m and group=='State groups':yield key,m[1]+'.state{i}',{'id':0,'prop_count':0}
        m=re.fullmatch(r'((?:\w+\.)?state\.group\d+\.state\d+)\.prop_count',key)
        if m and group=='State groups':yield key,m[1]+'.prop{i}',{'id':0,'value':0.}
        m=re.fullmatch(r'(layer\[\d+\])\.assoc_count',key)
        if m and group=='Blend layers':yield key,m[1]+'.assoc[{i}]',{'child':0,'point_count':0}
def group_for(key):
    if key.startswith(('ranseq.playlist','ranseq.playlist_count')):return 'Playlist / weights'
    if key.startswith(('switch.package','switch.param','switch.associations')):return 'Switch mapping'
    if key.startswith('state.') or '.state.' in key or key.startswith('state['):return 'State groups'
    if key.startswith(('clip[','clip.','source[','source.','marker[','marker.','stinger[','stinger.','segment.','meter.','track.')):return 'Music timeline'
    if key.startswith(('transition[','transition.','playlist[','playlist.','tree.','dialogue.')):return 'Music / decision routing'
    if key.startswith(('layer[','layer.')):return 'Blend layers'
    if key.startswith('positioning.') and key not in ('positioning.bits','positioning.bits3d'):return 'Position paths'
    if key.startswith(('fx[','fx.','metadata[','metadata.','fxobj.media','fxobj.property','fxobj.value','device.media','device.property','device.value','bus.duck','busfx[','busfx.','busmeta[','busmeta.')):return 'FX / metadata / routing'
    if key.startswith('action.exception'):return 'Action exceptions'
    return None

def structural(key):
    return bool(re.search(r'(?:[._](?:count|size)|_count|_size)$',key)) or key.endswith(('.byte_size','.depth'))

def edit_rows(values,count,prefix,defaults,op,index=None,initial=None):
    pattern=prefix if '{i}' in prefix else prefix+'[{i}]'
    n=int(values[count]);out=copy.deepcopy(values);rows=[]
    for i in range(n):
        stem=pattern.format(i=i)
        rows.append({k[len(stem)+1:] if k!=stem else '':v for k,v in values.items() if k==stem or k.startswith(stem+'.')})
    if op=='add':
        if n>=65535:raise ValueError('Too many rows')
        rows.append(dict(defaults,**(initial or {})))
    elif op=='remove':
        if not 0<=index<n:raise ValueError('Select a row')
        del rows[index]
    elif op in ('up','down'):
        other=index+(-1 if op=='up' else 1)
        if not (0<=index<n and 0<=other<n):return out
        rows[index],rows[other]=rows[other],rows[index]
    else:raise ValueError(op)
    for i in range(n):
        stem=pattern.format(i=i)
        for key in list(out):
            if key==stem or key.startswith(stem+'.'):del out[key]
    out[count]=len(rows);out.pop(count+'.encoding',None)
    for i,row in enumerate(rows):
        stem=pattern.format(i=i);out.update({stem+('.'+k if k else ''):v for k,v in row.items()})
    return out
