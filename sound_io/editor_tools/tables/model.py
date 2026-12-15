"""Table views of the canonical v150 record. Views contain paths, never a second model."""
import re, copy
from . import resize_rules, edit_rows, structural
from .. import inspector

# Existing rows for structurally coupled data may be edited, but not resized here.
FIXED=(('transition.count','transition[{i}]'),('playlist.count','playlist[{i}]'),
       ('positioning.vertex_count','positioning.v{i}'),('positioning.playlist_count','positioning.path{i}'),
       ('tree.depth','tree.groups[{i}]'),('tree.depth','tree.group_types[{i}]'))
EXTRA=(('fx.count','fx[{i}]',{'index':0,'id':0,'flags':0}),('busfx.count','busfx[{i}]',{'index':0,'id':0,'flags':0}),
 ('metadata.count','metadata[{i}]',{'index':0,'id':0,'share':0}),('busmeta.count','busmeta[{i}]',{'index':0,'id':0,'share':0}),
 ('bus.duck_count','bus.duck[{i}]',{'id':0,'volume':0.,'fade_out':0,'fade_in':0,'curve':4,'target_prop':0}),
 ('fxobj.media_count','fxobj.media[{i}]',None),('device.media_count','device.media[{i}]',None),
 ('fxobj.property_value_count','fxobj.value[{i}]',None),('device.property_value_count','device.value[{i}]',None))
NAMES={'state.prop{i}':'State properties','state.group{i}':'State groups','action.exception[{i}]':'Exceptions',
 'fx[{i}]':'Effect slots','busfx[{i}]':'Bus effect slots','metadata[{i}]':'Metadata slots','busmeta[{i}]':'Bus metadata slots',
 'bus.duck[{i}]':'Ducking targets','transition[{i}]':'Transitions','playlist[{i}]':'Music playlist nodes',
 'positioning.v{i}':'Path vertices','positioning.path{i}':'Path ranges','tree.groups[{i}]':'Decision groups','tree.group_types[{i}]':'Decision group types'}

def title(s):
    return NAMES.get(s,s.replace('{i}','').replace('[ ]','').replace('[]','').replace('.',' / ').replace('_',' ').strip().capitalize())

def regex(prefix):return re.compile(r'^'+re.escape(prefix).replace(re.escape('{i}'),r'(\d+)')+r'(?:\.(.*))?$')

def locked(key):
    return structural(key) or (key.endswith('.offset') and key.startswith('positioning.path')) or key.endswith('.has_segment')

def sheets(obj,group,groups):
    fields=groups.get(group,[]);out=[];used=set()
    for path,values in inspector.sources(obj['codec']):
        rules=list(resize_rules(values,group))
        if group=='FX / metadata / routing':rules += [(a,b,c) for a,b,c in EXTRA if a in values]
        if group in ('Music / decision routing','Position paths'):
            rules += [(a,b,None) for a,b in FIXED if a in values and ((group=='Position paths')==a.startswith('positioning.'))]
        # Most specific nested arrays claim their fields first. Parent sheets show only direct fields.
        rules.sort(key=lambda r:len(r[1]),reverse=True)
        for count,prefix,defaults in rules:
            n=int(values[count]);match=regex(prefix);rows=[{} for _ in range(n)];cols=[]
            for f in fields:
                p=tuple(f.get('path',()))
                if len(p)==0 or p[:-1]!=path or p in used:continue
                k=p[-1];m=match.fullmatch(k)
                if not m:continue
                i=int(m[1]);suffix=m[2] or 'value'
                if i>=n or re.search(r'(?:\[\d+\]|\.state\d+|\.prop\d+)',suffix):continue
                if suffix not in cols:cols.append(suffix)
                field=dict(f)
                if isinstance(values[k],int) and values[k] in (0,1) and ((prefix=='playlist[{i}]' and suffix in ('using_weight','shuffle')) or (prefix=='transition[{i}]' and suffix in ('post_exit','pre_entry','match_cue','segment_pre_entry','segment_post_exit'))):
                    field=dict(field,kind='toggle',integer_bool=True)
                if locked(k):field={'kind':'info','label':k,'text':str(values[k]),'path':p}
                rows[i][suffix]=field;used.add(p)
            used.add(path+(count,))
            # Empty arrays expose their schema without manufacturing a row.
            if defaults is not None:
                for k in defaults:
                    if k and k not in cols and not structural(k):cols.append(k)
            if not cols:cols=['value']
            label=title(prefix)
            if len(path)>2:label=path[2].replace('.node_base','')+' / '+label
            out.append(dict(key=(path,count,prefix),label=label,path=path,count=count,prefix=prefix,defaults=defaults,rows=rows,cols=cols))
    # Explicit tree roles: child indices/count and parent/depth are derived, never edit them here.
    if group=='Music / decision routing' and obj['codec'].get('tree'):
        rows=[];cols=['role','depth','key','audio_node_id','weight','probability']
        for i,r in enumerate(obj['codec']['tree']):
            row={}
            for k in cols:
                if k not in r:continue
                p=('codec','tree',i,k);used.add(p)
                row[k]=({'kind':'info','label':k,'text':str(r[k]),'path':p} if k in ('role','depth') else inspector.field(k,r[k],p[:-1]))
            for k in r:used.add(('codec','tree',i,k))
            rows.append(row)
        out.append(dict(key=('decision',),label='Decision nodes (fixed structure)',rows=rows,cols=cols,defaults=None))
    scalar=[]
    for f in fields:
        p=tuple(f.get('path',()))
        if not p or p in used or p[:2]==('codec','tree'):continue
        if f.get('kind')=='info' and (structural(str(p[-1])) or str(f.get('label','')).endswith('.count')):continue
        # Scalar setting names identify their source when multiple NodeBases exist.
        label=f.get('label','')
        if len(p)>3:label=str(p[2])+' / '+label
        if locked(str(p[-1])):f={'kind':'info','label':label,'text':str(_get(obj,p)),'path':p}
        scalar.append({'parameter':{'kind':'info','text':label},'value':dict(f)})
    if scalar or not out:out.insert(0,dict(key=('settings',),label='Settings',rows=scalar,cols=['parameter','value'],defaults=None))
    # Stable order: parent sheets precede their descendants.
    return sorted(out,key=lambda s:(s['key']!=('settings',),len(s.get('prefix','')),s['label']))

def _get(obj,p):
    for k in p:obj=obj[k]
    return obj

def edit(values,sheet,op,index,initial=None):
    count,prefix,defaults=sheet['count'],sheet['prefix'],sheet['defaults']
    if defaults is None:raise ValueError('Structure is fixed in this table')
    if op=='add' and count in ('fx.count','busfx.count','metadata.count','busmeta.count') and values[count]>=255:raise ValueError('Slot count limit reached')
    out=edit_rows(values,count,prefix,defaults,op,index,initial)
    if count=='state.property_count' and op=='remove':
        removed=values[prefix.format(i=index)+'.id']
        # State values refer to the descriptor IDs; remove associated overrides.
        for key in list(out):
            if re.fullmatch(r'state\.group\d+\.state\d+\.prop_count',key):
                pat=key[:-11]+'.prop{i}'
                for i in reversed(range(out[key])):
                    if out.get(pat.format(i=i)+'.id')==removed:out=edit_rows(out,key,pat,{},'remove',i)
    if count in ('fx.count','busfx.count'):
        base=count[:-6];key=base+'.bypass_all'
        if out[count]:out.setdefault(key,0)
        else:out.pop(key,None);out.pop(key+'.encoding',None)
    return out


def state_id_edit(values,key,new):
    """Return a validated whole StateChunk values map, or None for other fields."""
    m=re.fullmatch(r'(state\.prop)(\d+)\.id',key)
    if m:
        if not 0<=int(new)<=65535:raise ValueError('State property ID outside uint16 range')
        old=values[key];new=int(new)
        if old==new:return values
        if any(k!=key and re.fullmatch(r'state\.prop\d+\.id',k) and v==new for k,v in values.items()):raise ValueError('State property already exists')
        out=copy.deepcopy(values);out[key]=new;out.pop(key+'.encoding',None)
        for k in list(out):
            if re.fullmatch(r'state\.group\d+\.state\d+\.prop\d+\.id',k) and out[k]==old:out[k]=new;out.pop(k+'.encoding',None)
        return out
    m=re.fullmatch(r'(state\.group\d+\.state\d+\.prop)(\d+)\.id',key)
    if m:
        new=int(new);old=values[key]
        if old==new:return values
        ids={v for k,v in values.items() if re.fullmatch(r'state\.prop\d+\.id',k)}
        if new not in ids:raise ValueError('Add this ID to State properties first')
        if any(k!=key and re.fullmatch(re.escape(m[1])+r'\d+\.id',k) and v==new for k,v in values.items()):raise ValueError('State override already exists')
        out=copy.deepcopy(values);out[key]=new;return out
    return None
