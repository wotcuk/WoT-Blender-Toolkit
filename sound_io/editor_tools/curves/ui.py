"""Shared multi-curve workspace. G/S use frozen data/pixel scale, commit atomically."""
import math,copy,re
from .. import curves as cv,inspector,viewport as vp
COLORS=[(.27,.67,.98,1),(.99,.64,.24,1),(.37,.82,.53,1),(.78,.54,.95,1),(.96,.45,.50,1),(.28,.82,.82,1)]
INTERP=('Log 3','Sine','Log 1','Inverse S','Linear','S Curve','Exp 1','Sine Reciprocal','Exp 3','Constant')

def interpolation(t,k):
    """Visual approximations of Wwise nonlinear fade shapes; endpoints exact."""
    t=max(0.,min(1.,t))
    if k==0:return 1-(1-t)**3
    if k==1:return math.sin(math.pi*t/2)
    if k==2:return 1-(1-t)**1.5
    if k==3:return .5*(2*t)**(1/3) if t<.5 else 1-.5*(2*(1-t))**(1/3)
    if k==5:return t*t*(3-2*t)
    if k==6:return t**1.5
    if k==7:return 1-math.cos(math.pi*t/2)
    if k==8:return t**3
    if k==9:return 0. if t<1 else 1.
    return t

def key(c):return tuple(c['path']),c['prefix']
def curves_for(arg):return arg if isinstance(arg,list) else [arg]
def offset(obj,c):
    if not c['prefix'].startswith('automation['):return 0.
    v=obj['codec']['values'];i=v.get(c['prefix']+'.clip_index',-1)
    return v.get('clip[%d].play_at'%i,0.)+v.get('clip[%d].begin_trim'%i,0.)
def get_series(self,obj,arg):
    out=[]
    for c in curves_for(arg):
        vals=self._path_get(obj,c['path'],{});rows=cv.points(vals,c);off=offset(obj,c);scale=1000. if c['prefix'].startswith('automation[') else 1.
        out.append(dict(curve=c,rows=[(x*scale+off,y,k) for x,y,k in rows],offset=off,xscale=scale,clip_index=vals.get(c['prefix']+'.clip_index',-1),label=('Clip %d · Auto %s'%(vals.get(c['prefix']+'.clip_index',0)+1,vals.get(c['prefix']+'.type',0))) if c['prefix'].startswith('automation[') else c.get('label',c['prefix'])))
    return out

def state(self):
    if not hasattr(self,'_curve_selected'):self._curve_selected=set()
    if not hasattr(self,'_curve_hidden'):self._curve_hidden=set()
    return self._curve_selected,self._curve_hidden

def reset(self):
    self._curve_selected=set();self._curve_hidden=set();self._curve_active=0;self._curve_legend_start=0;self._editor_views={};self._editor_pan=None;self._curve_transform=None;self._timeline_transform=None;self._timeline_selected=set();self._timeline_focus='clips';self._timeline_x=None;self._timeline_display='BOTH';self._logic_point=0;self._logic_selection=set();self._playlist_row=-1;self._playlist_scroll=0;self._playlist_drag=None;self._playlist_add_id=0;self._switch_selected=None;self._switch_child=None;self._switch_wire=None;self._switch_new_name=''

def build_fields(self,obj,arg,plot=True):
    series=get_series(self,obj,arg);sel,hidden=state(self);valid={(j,i) for j,s in enumerate(series) for i in range(len(s['rows'])) if j not in hidden};sel.intersection_update(valid)
    fields=[dict(kind='curve_plot',label='Curves',series=series,time=any(s['curve']['prefix'].startswith('automation[') for s in series))] if plot else []
    if not series:return fields
    active=min(max(0,getattr(self,'_curve_active',0)),len(series)-1);c=series[active]['curve'];v=self._path_get(obj,c['path'],{})
    if c['prefix'].startswith('rtpc[') or '.rtpc[' in c['prefix']:fields.append({'kind':'tool','label':'RTPC connection','text':'REMOVE CURVE','command':('curve_remove',c)})
    if len(sel)==1:
        j,i=next(iter(sel));c=series[j]['curve'];v=self._path_get(obj,c['path'],{})
        for axis,label in [('from','Local time (s)' if c['prefix'].startswith('automation[') else 'X / input'),('to','Y / output'),('interp','Interpolation')]:
            k=cv.point_key(c,i,axis);f=inspector.field(k,v[k],c['path']);f['label']=label
            if axis=='interp':
                f.update(kind='cycle',options=list(enumerate(INTERP)),label='Outgoing interpolation' if i<len(series[j]['rows'])-1 else 'Interpolation (last point)')
            fields.append(f)
    for k,val in v.items():
        if k.startswith(c['prefix']+'.') and not k.endswith('.encoding') and k!=c['count'] and not re.search(r'\.(from|to|interp|interpolation|child)$',k):fields.append(inspector.field(k,val,c['path'],k.endswith('.clip_index')))
    return fields

def draw(self,field,rect,_rect,_line,_text,_fit_text,shared=None,shared_initial=None):
    x0,y0,x1,y1=rect;w=x1-x0;h=y1-y0;series=field['series'];sel,hidden=state(self);t=getattr(self,'_curve_transform',None)
    if h<70 or w<110:return
    active=getattr(self,'_curve_active',0);start=getattr(self,'_curve_legend_start',0);cap=max(1,int((w-95)/115));start=max(0,min(start,max(0,len(series)-cap)));self._curve_legend_start=start
    _text(x0+4,y1-12,_fit_text('Curves • MMB pan / wheel zoom / Shift X / Ctrl Y / Home fit',w-36,9),9)
    add=(x1-23,y1-19,x1-3,y1);_rect(*add,(.12,.25,.36,1));_text(add[0]+6,add[1]+4,'+',12);self._graph_controls.append(dict(kind='curve_add',rect=add,series=series))
    # Click a label to hide/show; visible series determine selection. Active via click on a point or Shift-click legend.
    for col,j in enumerate(range(start,min(len(series),start+cap))):
        l=x0+3+col*max(1,(w-49)/cap);r=min(x1-47,l+max(1,(w-49)/cap)-3);rr=(l,y1-38,r,y1-21);color=COLORS[j%len(COLORS)];_rect(*rr,(.10,.13,.17,1) if j not in hidden else (.06,.07,.08,1));_rect(l+2,rr[1]+3,l+5,rr[3]-3,color if j not in hidden else (.3,.3,.3,1));_text(l+8,rr[1]+4,_fit_text(series[j]['label'],r-l-10,9),9,color if j not in hidden else (.42,.44,.46,1));self._graph_controls.append(dict(kind='curve_legend',rect=rr,index=j,series=series))
        if j==active:_line(l,rr[1],r,rr[1],(1,1,1,.8))
    if len(series)>cap:
        for step,l,txt in [(-1,x1-44,'<'),(1,x1-22,'>')]:
            rr=(l,y1-38,l+19,y1-21);_rect(*rr,(.12,.15,.19,1));_text(l+5,rr[1]+3,txt,10);self._graph_controls.append(dict(kind='curve_legend_step',rect=rr,step=step))
    status=('%s %s | LMB/Enter confirm • Esc/RMB cancel'%(t['mode'],t['axis'] or 'XY')) if t else '%d selected • Shift-click • G/S • X/Y • Del • A: all'%len(sel)
    _text(x0+3,y0+2,_fit_text(status,w-6,9),9)
    r=(x0+46,y0+29,x1-9,y1-43)
    if r[3]<=r[1]+8:return
    allrows=[row for j,s in enumerate(series) if j not in hidden for row in s['rows'] if math.isfinite(row[0]) and not math.isnan(row[1])];initial=cv.bounds(allrows);vk=('curve',tuple(key(s['curve']) for s in series));b=vp.view(self,vk,initial)
    if shared is not None:
        b=(shared[0],shared[1],b[2],b[3]);initial=(*(shared_initial or shared),initial[2],initial[3])
    vp.grid(r,b,_rect,_line,_text,_fit_text,field.get('time',False));screens={}
    for j,s in enumerate(series):
        if j in hidden:continue
        rows=t['preview'][j] if t and j in t['preview'] else s['rows'];color=COLORS[j%len(COLORS)];screen=[]
        for x,y,k in rows:
            screen.append(vp.coords((x,y if math.isfinite(y) else b[2] if y<0 else b[3]),b,r) if math.isfinite(x) and not math.isnan(y) else None)
        for i,(p,q) in enumerate(zip(screen,screen[1:])):
            if p is None or q is None:continue
            if rows[i][2]==9:vp.segment(_line,p,(q[0],p[1]),r,color,1.5);vp.segment(_line,(q[0],p[1]),q,r,color,1.5)
            elif rows[i][2]==4 or not all(math.isfinite(z) for z in (rows[i][1],rows[i+1][1])):vp.segment(_line,p,q,r,color,1.5)
            else:
                k=rows[i][2];steps=max(12,min(80,int(abs(q[0]-p[0])/5)));a=p
                for n in range(1,steps+1):
                    t=n/steps;bpt=(p[0]+(q[0]-p[0])*t,p[1]+(q[1]-p[1])*interpolation(t,k));vp.segment(_line,a,bpt,r,color,1.5);a=bpt
        for i,p in enumerate(screen):
            if p and vp.inside(*p,r):
                x,y=p;screens[j,i]=p;_rect(max(r[0],x-4),max(r[1],y-4),min(r[2],x+4),min(r[3],y+4),(1,.86,.38,1) if (j,i) in sel else color)
    if t and t['axis']:
        p=vp.coords(t['center'],b,r)
        if t['axis']=='X':vp.segment(_line,(r[0],p[1]),(r[2],p[1]),r,(1,1,1,.9))
        else:vp.segment(_line,(p[0],r[1]),(p[0],r[3]),r,(1,1,1,.9))
    self._graph_controls.append(dict(field,rect=r,plot=r,bounds=b,initial=initial,view_key=vk,screen=screens))

def click(self,control,mx,my,shift):
    kind=control['kind'];sel,hidden=state(self);self._timeline_focus='curves'
    if kind=='curve_legend_step':self._curve_legend_start=max(0,getattr(self,'_curve_legend_start',0)+control['step']);return
    if kind=='curve_legend':
        j=control['index'];self._curve_active=j
        if shift:hidden.discard(j)
        else:
            prefix=control['series'][j]['curve']['prefix'];group=prefix.split(']',1)[0]+']' if prefix.startswith('layer[') else None
            targets={i for i,item in enumerate(control['series']) if group and item['curve']['prefix'].startswith(group+'.')} if group else {j}
            if targets.issubset(hidden):hidden.difference_update(targets)
            else:hidden.update(targets);sel.difference_update({p for p in sel if p[0] in targets})
        return
    screens=control['screen'];hit=min(screens,key=lambda p:sum((a-b)**2 for a,b in zip(screens[p],(mx,my))),default=None)
    if hit is None or sum((a-b)**2 for a,b in zip(screens[hit],(mx,my)))>144:
        if not shift:sel.clear()
    else:
        self._curve_active=hit[0]
        if shift:sel.symmetric_difference_update({hit})
        else:sel.clear();sel.add(hit)

def commit(self,obj,series,changes,selected):
    record=copy.deepcopy(obj['codec']);newsel=set()
    for j,rows in changes.items():
        s=series[j];c=s['curve'];ordered=sorted(enumerate(rows),key=lambda a:a[1][0]);idx={old:new for new,(old,_) in enumerate(ordered)}
        path=c['path'][1:];v=record
        for k in path[:-1]:v=v[k]
        v[path[-1]]=cv.replace_points(v[path[-1]],c,[((x-s['offset'])/s.get('xscale',1.),y,k) for _,(x,y,k) in ordered]);newsel.update((j,idx[i]) for jj,i in selected if jj==j and i in idx)
    # one validated transaction for all changed curves; no partial commits
    from ..schema import view
    self._set_field_value(obj,{'path':('codec',)},view(record));self._curve_selected=newsel|{p for p in selected if p[0] not in changes}

def add(self,obj,control):
    series=control['series'];sel,hidden=state(self);j=getattr(self,'_curve_active',0)
    if j>=len(series) or j in hidden:j=next((i for i in range(len(series)) if i not in hidden),None)
    if j is None:return
    rows=series[j]['rows'];i=max((i for jj,i in sel if jj==j),default=len(rows)-1);rows,i=cv.add_point(rows,i);commit(self,obj,series,{j:rows},{(j,i)});self._curve_active=j

def begin(self,control,mode,mx,my):
    sel,_=state(self);series=control['series'];sel={p for p in sel if p[0]<len(series) and p[1]<len(series[p[0]]['rows'])}
    if not sel:return False
    pts=[series[j]['rows'][i] for j,i in sel]
    if not all(math.isfinite(x) and math.isfinite(y) for x,y,k in pts):raise ValueError('Select finite points for G/S')
    cx=sum(x for x,y,k in pts)/len(pts);cy=sum(y for x,y,k in pts)/len(pts);a,b,d,e=control['bounds'];px,py,qx,qy=control['plot'];sx=(qx-px)/(b-a);sy=(qy-py)/(e-d)
    rows={j:list(series[j]['rows']) for j,i in sel};self._curve_transform=dict(series=series,mode=mode,axis=None,rows=rows,preview=copy.deepcopy(rows),selected=set(sel),anchor=(mx,my),pivot=vp.coords((cx,cy),control['bounds'],control['plot']),center=(cx,cy),scale=(sx,sy));return True

def update(self,mx,my):
    t=self._curve_transform;ax,ay=t['anchor'];sx,sy=t['scale'];cx,cy=t['center'];axis=t['axis'];rows=copy.deepcopy(t['rows']);dx=(mx-ax)/sx;dy=(my-ay)/sy;px,py=t['pivot'];vx,vy=ax-px,ay-py
    if axis=='X':vy=0
    if axis=='Y':vx=0
    norm=vx*vx+vy*vy;factor=((mx-px)*vx+(my-py)*vy)/norm if norm>16 else 1+((my-ay) if axis=='Y' else (mx-ax))/100
    for j,i in t['selected']:
        x,y,k=rows[j][i]
        if t['mode']=='G':xx=x+(0 if axis=='Y' else dx);yy=y+(0 if axis=='X' else dy)
        else:xx=x if axis=='Y' else cx+(x-cx)*factor;yy=y if axis=='X' else cy+(y-cy)*factor
        series=t['series'][j];prefix=series['curve']['prefix']
        if prefix.startswith('atten.curve['):xx=max(0.,xx)
        if prefix.startswith('automation['):xx=max(series['offset'],xx)
        rows[j][i]=(xx,yy,k)
    t['preview']=rows

def modal(self,obj,event,mx,my):
    t=getattr(self,'_curve_transform',None)
    if t:
        if event.type=='MOUSEMOVE':update(self,mx,my)
        elif event.value=='PRESS':
            if event.type in {'X','Y'}:t['axis']=None if t['axis']==event.type else event.type;update(self,mx,my)
            elif event.type in {'ESC','RIGHTMOUSE'}:self._curve_transform=None
            elif event.type in {'RET','NUMPAD_ENTER','LEFTMOUSE'}:commit(self,obj,t['series'],t['preview'],t['selected']);self._curve_transform=None
        return True
    page=getattr(self,'_logic_page',None)
    if not page or page[0] not in ('curve','blend','timeline') or event.value!='PRESS':return False
    if page[0]=='timeline' and getattr(self,'_timeline_focus','clips')!='curves':return False
    ctrl=next((x for x in self._graph_controls if x['kind']=='curve_plot' and 'series' in x),None)
    if not ctrl:return False
    sel,hidden=state(self);series=ctrl['series']
    if event.type=='A' and not event.ctrl:sel.clear();sel.update((j,i) for j,s in enumerate(series) if j not in hidden for i in range(len(s['rows'])));return True
    if event.type in {'DEL','BACK_SPACE'}:
        changes={j:[r for i,r in enumerate(s['rows']) if (j,i) not in sel] for j,s in enumerate(series) if any(jj==j for jj,i in sel)}
        if any(not rows for rows in changes.values()):raise ValueError('Keep at least one point per curve')
        if changes:commit(self,obj,series,changes,set())
        return True
    if event.type in {'G','S'} and not event.ctrl and not event.alt:begin(self,ctrl,event.type,mx,my);return True
    return False

def drag(self,obj,control,mx,my,_clamp):
    if begin(self,control,'G',mx,my):return
