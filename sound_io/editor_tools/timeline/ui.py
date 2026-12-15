"""MusicTrack clips and MusicSegment markers on the same time axis as automation.
The HIRC source duration is not a playback-rate control. S edits clip trims.
"""
import copy,math
from .. import inspector,viewport as vp,schema
from ..curves import ui as cu

def rows_for(obj):
    v=obj['codec']['values'];rows=[]
    if int(obj['type_id'])==11:
        for i in range(v.get('clip.count',0)):
            p=f'clip[{i}]';row={k:v[p+'.'+k] for k in ('track_id','source_id','event_id','play_at','begin_trim','end_trim','duration')};row.update(index=i,kind='clip');rows.append(row)
    else:
        for i in range(v.get('marker.count',0)):
            p=f'marker[{i}]';rows.append(dict(index=i,kind='marker',position=v[p+'.position'],id=v[p+'.id'],name=v[p+'.name']))
    return rows

def interval(r):
    if r['kind']=='marker':return r['position'],r['position']
    return r['play_at']+r['begin_trim'],r['play_at']+r['duration']+r['end_trim']

def build_fields(self,obj,curves):
    v=obj['codec']['values'];rows=rows_for(obj);auto=[c for c in curves if c['prefix'].startswith('automation[')];series=cu.get_series(self,obj,auto) if auto else []
    fields=[dict(kind='timeline_plot',label='Music timeline',rows=rows,series=series,lanes=max(1,v.get('track.subtrack_count',1)),duration=v.get('segment.duration',0),is_track=int(obj['type_id'])==11)]
    sel=getattr(self,'_timeline_selected',set());sel.intersection_update(range(len(rows)))
    if len(sel)==1:
        i=next(iter(sel));r=rows[i];p=('clip' if r['kind']=='clip' else 'marker')+f'[{i}]'
        if r['kind']=='clip':
            # Source selection remains available here, not repeated in the main inspector.
            for k,label in [('track_id','Subtrack'),('source_id','Source ID'),('event_id','Event ID'),('play_at','Play at (ms)'),('begin_trim','Begin trim (ms)'),('end_trim','End trim (ms)'),('duration','Source duration (ms)')]:
                f=inspector.field(p+'.'+k,r[k],('codec','values'),k=='duration');f['label']=label;fields.append(f)
        else:
            for k in ('id','position','name'):fields.append(inspector.field(p+'.'+k,r[k],('codec','values')))
    if int(obj['type_id'])==10:fields.append(inspector.field('segment.duration',v['segment.duration'],('codec','values')))
    if auto:fields.extend(cu.build_fields(self,obj,auto,plot=False))
    return fields

def time_initial(rows,series,duration):
    xs=[0.,duration]+[x for r in rows for x in interval(r) if math.isfinite(x)]+[x for s in series for x,y,k in s['rows'] if math.isfinite(x)]
    lo,hi=min(xs),max(xs);span=max(1000.,hi-lo);return lo-span*.04,hi+span*.08

def draw(self,field,rect,_rect,_line,_text,_fit_text):
    x0,y0,x1,y1=rect;w=x1-x0;h=y1-y0;rows=field['rows'];series=field['series'];lanes=field['lanes'];t=getattr(self,'_timeline_transform',None);sel=getattr(self,'_timeline_selected',set());focus=getattr(self,'_timeline_focus','clips')
    if h<85 or w<110:return
    mode=getattr(self,'_timeline_display','BOTH')
    if series:
        bw=min(54.,(w-10)/5);l=x1-3*bw-5
        for idx,(m,lab) in enumerate((('TRACKS','Tracks'),('BOTH','Both'),('CURVES','Curves'))):
            rr=(l+idx*bw,y1-17,l+(idx+1)*bw-2,y1-1);_rect(*rr,(.17,.32,.45,1) if mode==m else (.09,.12,.15,1));_text(rr[0]+3,rr[1]+4,_fit_text(lab,bw-6,9),9);self._graph_controls.append(dict(kind='timeline_display',rect=rr,mode=m))
        _text(x0+3,y1-12,_fit_text('Timeline • MMB pan / wheel zoom / Home fit',l-x0-6,9),9)
    else:_text(x0+3,y1-12,_fit_text('Timeline • MMB pan / wheel time zoom / Ctrl-wheel lane zoom / Home fit',w-6,9),9)
    _text(x0+3,y1-26,_fit_text('Shift-click multi • G move • X time / Y lane • S trim • Enter/LMB confirm • Esc cancel',w-6,9),9)
    # Timeline and graph always have identical horizontal plot extents.
    auto_h=min(h*.55,max(110.,h-94)) if series and h>=205 and mode=='BOTH' else 0
    if series and mode=='BOTH' and not auto_h:_text(x0+3,y0+3,'Use Curves tab to edit automation in this small window',9)
    if series and mode=='CURVES':
        b=time_initial(rows,series,field['duration']);shared=getattr(self,'_timeline_x',None) or b;self._timeline_x=shared
        cu.draw(self,dict(kind='curve_plot',label='Clip automation',series=series,time=True),(x0,y0,x1,y1-31),_rect,_line,_text,_fit_text,shared=shared,shared_initial=b);return
    r=(x0+46,y0+auto_h+29,x1-9,y1-32)
    if r[3]<=r[1]+5:return
    vk=('timeline',);initial_x=time_initial(rows,series,field['duration']);initial=(*initial_x,0.,float(max(1,lanes)));b=vp.view(self,vk,initial);shared=getattr(self,'_timeline_x',None)
    if shared:b=(*shared,b[2],b[3])
    else:self._timeline_x=b[:2]
    vp.grid(r,b,_rect,_line,_text,_fit_text,True,False)
    for lane in range(max(0,int(math.floor(b[2]))),min(lanes,int(math.ceil(b[3])))):
        _,yy=vp.coords((b[0],lane+.5),b,r);_,edge=vp.coords((b[0],lane),b,r)
        if r[1]<=edge<=r[3]:_line(r[0],edge,r[2],edge,(.28,.33,.38,1))
        if r[1]+5<=yy<=r[3]-5:_text(x0+3,yy-4,_fit_text('Track %d'%(lane+1) if field['is_track'] else 'Cues',40,9),9)
    display=t['preview'] if t else rows;hits={}
    for i,row in enumerate(display):
        a,z=interval(row)
        if not math.isfinite(a) or not math.isfinite(z):continue
        x,_=vp.coords((a,0),b,r);xx,_=vp.coords((z,0),b,r);selected=i in sel;col=(.85,.56,.18,1) if selected else (.16,.42,.61,1)
        if row['kind']=='marker' or row.get('event_id') and not row.get('source_id'):
            if r[0]<=x<=r[2]:
                _line(x,r[1],x,r[3],col,2);rr=(max(r[0],x-6),r[1],min(r[2],x+6),r[3]);hits[i]=rr;_text(max(r[0],min(r[2]-35,x+3)),r[3]-12,_fit_text('Cue %d'%(i+1) if row['kind']=='marker' else 'Event',35,9),9)
            continue
        lane=row['track_id'];_,l=vp.coords((a,lane),b,r);_,u=vp.coords((a,lane+1),b,r);rr=(max(r[0],min(x,xx)),max(r[1],l+3),min(r[2],max(x+3,xx)),min(r[3],u-3))
        if rr[2]<=rr[0] or rr[3]<=rr[1]:continue
        _rect(*rr,col);hits[i]=rr
        if rr[3]-rr[1]>12:_text(rr[0]+4,rr[3]-12,_fit_text('Clip %d · %u'%(i+1,row['source_id']),max(0,rr[2]-rr[0]-8),9),9)
        if rr[3]-rr[1]>29:_text(rr[0]+4,rr[1]+5,_fit_text('%.3f s'%((z-a)/1000),max(0,rr[2]-rr[0]-8),9),9)
    if t:
        p=vp.coords((t['pivot'],t['lane_pivot']),b,r)
        if t['axis']=='Y':vp.segment(_line,(p[0],r[1]),(p[0],r[3]),r,(1,1,1,1))
        else:vp.segment(_line,(r[0],p[1]),(r[2],p[1]),r,(1,1,1,1))
    self._graph_controls.append(dict(field,kind='timeline_lanes',rect=r,plot=r,bounds=b,initial=initial,view_key=vk,timeline_time=True,timeline_lanes=True,hits=hits))
    if series and auto_h:
        if t:
            # Preview curve timing follows the dragged clip, without changing data.
            series=copy.deepcopy(series)
            for sr in series:
                prefix=sr['curve']['prefix'];idx=sr.get('clip_index',-1)
                if idx not in t['selected'] or not 0<=idx<len(rows):continue
                a,z=interval(rows[idx]);aa,zz=interval(display[idx]);factor=(zz-aa)/(z-a) if t['mode']=='S' and z>a else 1.
                sr['rows']=[(aa+(x-a)*factor,y,k) for x,y,k in sr['rows']];sr['offset']=aa
        cu.draw(self,dict(kind='curve_plot',label='Clip automation',series=series,time=True),(x0,y0,x1,y0+auto_h),_rect,_line,_text,_fit_text,shared=b[:2],shared_initial=initial_x)

def click(self,c,mx,my,shift):
    if c['kind']=='timeline_display':
        self._timeline_display=c['mode'];self._timeline_focus='curves' if c['mode']=='CURVES' else 'clips';return
    self._timeline_focus='clips';s=getattr(self,'_timeline_selected',set());hit=next((i for i,r in reversed(list(c['hits'].items())) if vp.inside(mx,my,r)),None)
    if hit is None:
        if not shift:s.clear()
    elif shift:s.symmetric_difference_update({hit})
    else:s.clear();s.add(hit)
    self._timeline_selected=s

def validate_rows(rows,lanes):
    for r in rows:
        a,z=interval(r)
        if not math.isfinite(a) or not math.isfinite(z) or a<-.0001 or z<a:raise ValueError('Invalid clip or marker timing')
        if r['kind']=='clip' and not 0<=r['track_id']<lanes:raise ValueError('Invalid subtrack')

def commit(self,obj,rows,changed,scale_automation=False):
    record=copy.deepcopy(obj['codec']);v=record['values'];validate_rows([rows[i] for i in changed],max(1,v.get('track.subtrack_count',1)))
    for i in changed:
        r=rows[i];prefix=r['kind']+f'[{i}]'
        keys=('track_id','play_at','begin_trim','end_trim') if r['kind']=='clip' else ('position',)
        for k in keys:
            field=prefix+'.'+k
            if v[field]!=r[k]:v[field]=r[k];v.pop(field+'.encoding',None)
    if scale_automation and int(obj['type_id'])==11:
        original=rows_for(obj)
        for i in range(v.get('automation.count',0)):
            a=f'automation[{i}]';j=v[a+'.clip_index']
            if j not in changed or j>=len(original):continue
            start,end=interval(original[j]);new_start,new_end=interval(rows[j]);old_len=end-start
            if old_len>0:
                factor=(new_end-new_start)/old_len
                for k in range(v[a+'.point_count']):
                    key=f'{a}.point[{k}].from';v[key]*=factor;v.pop(key+'.encoding',None)
    # Do not shorten the segment or invalidate cue order. Extend its duration if necessary.
    if int(obj['type_id'])==10:
        if len(rows)>=2 and rows[0]['position']>rows[1]['position']:raise ValueError('Entry cue must precede exit cue')
        new=max([v['segment.duration']]+[r['position'] for r in rows]);v['segment.duration']=new
    parent=None;parent_record=None
    if int(obj['type_id'])==11 and hasattr(self,'_graph_object_by_id'):
        pid=record.get('nodes',{}).get('track.node_base',{}).get('values',{}).get('node.parent',0);_,parent=self._graph_object_by_id(pid)
        if parent and int(parent['type_id'])==10 and parent.get('codec'):
            end=max([0.]+[interval(r)[1] for r in rows]);pv=parent['codec']['values'];old=pv['segment.duration']
            if end>old:parent_record=copy.deepcopy(parent['codec']);parent_record['values']['segment.duration']=end;parent_record['values'].pop('segment.duration.encoding',None)
    before=copy.deepcopy(obj);pb=copy.deepcopy(parent) if parent_record else None;dirty=getattr(self,'_graph_dirty',False)
    try:
        self._set_field_value(obj,{'path':('codec',)},schema.view(record))
        if parent_record:self._set_field_value(parent,{'path':('codec',)},schema.view(parent_record))
    except Exception:
        obj.clear();obj.update(before)
        if pb is not None:parent.clear();parent.update(pb)
        self._graph_dirty=dirty;raise

def begin(self,control,mode,mx,my):
    rows=control['rows'];s={i for i in getattr(self,'_timeline_selected',set()) if 0<=i<len(rows)}
    if not s:return
    pts=[interval(rows[i]) for i in s];pivot=sum((a+z)*.5 for a,z in pts)/len(pts);lane=sum(rows[i].get('track_id',0)+.5 for i in s)/len(s);b=control['bounds'];r=control['plot'];sx=(r[2]-r[0])/(b[1]-b[0]);sy=(r[3]-r[1])/(b[3]-b[2]);self._timeline_transform=dict(rows=rows,preview=copy.deepcopy(rows),selected=s,mode=mode,axis='X',anchor=(mx,my),pivot=pivot,lane_pivot=lane,pivot_px=vp.coords((pivot,lane),b,r)[0],sx=sx,sy=sy,lanes=control['lanes'])

def update(self,mx,my):
    t=self._timeline_transform;rows=copy.deepcopy(t['rows']);s=t['selected'];dx=(mx-t['anchor'][0])/t['sx'];dy=round((my-t['anchor'][1])/t['sy']);pivot=t['pivot'];p=t['pivot_px'];den=t['anchor'][0]-p;factor=max(.001,(mx-p)/den if abs(den)>8 else 1+(mx-t['anchor'][0])/100)
    if t['mode']=='G':
        dx=max(dx,-min(interval(rows[i])[0] for i in s));ls=[rows[i].get('track_id',0) for i in s];dy=max(-min(ls),min(t['lanes']-1-max(ls),dy))
    for i in s:
        r=rows[i];a,z=interval(r)
        if t['mode']=='G':
            if t['axis']=='Y':
                if r['kind']=='clip':r['track_id']+=dy
            elif r['kind']=='clip':r['play_at']+=dx
            else:r['position']+=dx
        elif t['axis']!='Y':
            aa=max(0.,pivot+(a-pivot)*factor);zz=max(aa+.001,pivot+(z-pivot)*factor)
            if r['kind']=='marker':r['position']=aa
            elif r['event_id'] and not r['source_id']:r['play_at']=aa
            else:
                # Preserve source length and prevent introducing a new repeat beyond source bounds.
                # Existing repeated regions are preserved as possible limits.
                max_len=r['duration']+max(0.,r['end_trim'])-min(0.,r['begin_trim']);length=min(zz-aa,max_len)
                if length<=0:continue
                bt=min(r['begin_trim'],r['duration']+max(0.,r['end_trim'])-length);r['begin_trim']=bt;r['play_at']=aa-bt;r['end_trim']=bt+length-r['duration']
    t['preview']=rows

def modal(self,obj,event,mx,my):
    t=getattr(self,'_timeline_transform',None)
    if t:
        if event.type=='MOUSEMOVE':update(self,mx,my)
        elif event.value=='PRESS':
            if event.type in ('X','Y'):t['axis']=event.type;update(self,mx,my)
            elif event.type in ('ESC','RIGHTMOUSE'):self._timeline_transform=None
            elif event.type in ('LEFTMOUSE','RET','NUMPAD_ENTER'):commit(self,obj,t['preview'],t['selected'],t['mode']=='S');self._timeline_transform=None
        return True
    page=getattr(self,'_logic_page',None)
    if not page or page[0]!='timeline' or getattr(self,'_timeline_focus','clips')=='curves' or event.value!='PRESS':return False
    c=next((x for x in self._graph_controls if x['kind']=='timeline_lanes'),None)
    if not c:return False
    if event.type=='A' and not event.ctrl:self._timeline_selected=set(range(len(c['rows'])));return True
    if event.type in ('G','S') and not event.ctrl and not event.alt:begin(self,c,event.type,mx,my);return True
    return False


def edit_numeric(self,obj,path,value):
    import re
    if len(path)!=3 or tuple(path[:2])!=('codec','values'):return False
    k=path[-1];m=re.fullmatch(r'(clip|marker)\[(\d+)\]\.(play_at|begin_trim|end_trim|track_id|position)',k)
    if m:
        rows=rows_for(obj);idx=int(m[2]);rows[idx][m[3]]=value;commit(self,obj,rows,{idx});return True
    if k=='segment.duration':
        duration=float(value)
        if not math.isfinite(duration) or duration<0:raise ValueError('Invalid segment duration')
        v=obj['codec']['values'];min_duration=max([0.]+[r['position'] for r in rows_for(obj)])
        if hasattr(self,'_graph_object_by_id'):
            for i in range(v.get('music.children.count',0)):
                _,child=self._graph_object_by_id(v[f'music.children[{i}]'])
                if child and child.get('codec') and child['type_id']==11:min_duration=max([min_duration]+[interval(r)[1] for r in rows_for(child)])
        if duration<min_duration:raise ValueError('Duration must include the last clip and cue')
    return False
