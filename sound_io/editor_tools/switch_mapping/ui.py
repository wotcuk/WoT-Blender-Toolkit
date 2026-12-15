"""Switch package node map. Edges are package memberships, not hierarchy links."""
import copy, math
from .. import viewport as vp
from ...wwise_offline_core import fnv1_32


from .model import children,packages,params,replace,edge

def commit(host,obj,v):host._set_field_value(obj,{'path':('codec','values')},v)

def alias(obj,sid,index=None):return (obj.get('editor_names') or {}).get('switch:'+str(sid)) or ('Switch %d'%(index+1) if index is not None else 'Switch value')
def child_label(host,n):
    from ..playlist.ui import label
    return label(host,n)
def sid_for_name(name):
    name=name.strip()
    if not name:raise ValueError('Enter a switch name')
    try:return int(name,0)&0xffffffff
    except ValueError:return fnv1_32(name)

def add_value(host,obj,name):
    v=obj['codec']['values'];p=packages(v);sid=sid_for_name(name)
    if any(i==sid for i,_ in p):raise ValueError('That Switch already exists')
    commit(host,obj,replace(v,p+[(sid,[])]));obj.setdefault('editor_names',{})['switch:'+str(sid)]=name;host._switch_selected=sid;host._graph_dirty=True

def fields(host,obj):
    v=obj['codec']['values'];p=packages(v);ch=children(v);sid=getattr(host,'_switch_selected',None);nid=getattr(host,'_switch_child',None);selected=next((l for i,l in p if i==sid),None)
    out=[dict(kind='switch_plot',label='Switch Mapping',packages=p,children=ch)]
    out.append(dict(kind='cycle',label='Group type',path=('codec','values','switch.group_type'),options=[(0,'Switch'),(1,'State')]))
    out.append(dict(kind='text',label='Group name / existing ID',special='switch_group_name',parse='string'))
    out.append(dict(kind='toggle',label='Continuous validation',path=('codec','values','switch.continuous_validation'),integer_bool=True))
    out.append(dict(kind='text',label='New switch name',special='switch_new_name',parse='string'))
    out.append(dict(kind='tool',label='Add switch value',text='ADD SWITCH',command=('switch_add',)))
    if selected is not None:
        if any(n not in ch for n in selected):out.append(dict(kind='info',label='External legacy links',text='Preserved; not editable here'))
        out.append(dict(kind='section',label='Selected switch'))
        out.append(dict(kind='text',label='Display name',special='switch_alias',parse='string'))
        out.append(dict(kind='toggle',label='Default switch',special='switch_default'))
        out.append(dict(kind='info',label='Connected children',text=str(len(selected))))
        out.append(dict(kind='tool',label='Remove selected switch',text='REMOVE',command=('switch_remove',)))
    if nid in ch:
        out.append(dict(kind='section',label='Child transition · '+child_label(host,nid)))
        i=next((i for i,q in enumerate(params(v)) if q[0]==nid),None)
        if i is None:out.append(dict(kind='tool',label='Transition parameters',text='CREATE',command=('switch_param',nid)))
        else:
            base=f'switch.param[{i}]';path=('codec','values')
            for mask,lab in ((1,'First only'),(2,'Continue playback')):out.append(dict(kind='toggle',label=lab,path=path+(base+'.flags',),bitmask=mask))
            out.append(dict(kind='cycle',label='On switch mode',path=path+(base+'.mode',),options=[(k,'Mode %d'%k) for k in range(8)],raw_mask=7))
            for key,lab in [('fade_in','Fade in (ms)'),('fade_out','Fade out (ms)')]:out.append(dict(kind='text',label=lab,path=path+(base+'.'+key,),parse='integer_value',nonnegative=True))
    return out

def bezier(p,q):
    x,y=p;u,v=q;dx=max(20,abs(u-x)*.52);return [((1-t)**3*x+3*(1-t)**2*t*(x+dx)+3*(1-t)*t*t*(u-dx)+t**3*u,(1-t)**3*y+3*(1-t)**2*t*y+3*(1-t)*t*t*v+t**3*v) for t in [i/24 for i in range(25)]]
def distance(x,y,a,b):
    dx=b[0]-a[0];dy=b[1]-a[1];t=max(0,min(1,((x-a[0])*dx+(y-a[1])*dy)/max(1e-9,dx*dx+dy*dy)));return math.hypot(x-a[0]-dx*t,y-a[1]-dy*t)

def draw(host,f,rect,R,L,T,fit):
    x0,y0,x1,y1=rect;p=f['packages'];ch=f['children'];w=x1-x0;h=y1-y0
    T(x0+4,y1-13,fit('Switch Mapping • drag output to child • RMB cable: cut • MMB pan • Home fit',w-8,10),10)
    r=(x0+3,y0+4,x1-3,y1-22);R(*r,(.035,.05,.065,1));height=max(180,44*max(len(p),len(ch))+24);width= max(380,w-10);initial=(0,width,0,height);key=('switch_nodes',);visible_h=max(90,r[3]-r[1]);b=vp.view(host,key,(0,width,max(0,height-visible_h),height))
    def xy(x,y):return vp.coords((x,y),b,r)
    def rect_clip(rr):
        a,c,d,e=rr;a=max(a,r[0]);c=max(c,r[1]);d=min(d,r[2]);e=min(e,r[3]);return (a,c,d,e) if a<d and c<e else None
    left={};right={};boxes=[];edges=[];nw=width*.32
    for side,items in [('left',[sid for sid,_ in p]),('right',ch)]:
        for i,n in enumerate(items):
            xx=12 if side=='left' else width-nw-12;yy=height-36-i*44;a,c=xy(xx,yy-14);d,e=xy(xx+nw,yy+14);socket=(d,(c+e)/2) if side=='left' else (a,(c+e)/2);(left if side=='left' else right)[n]=socket;boxes.append((side,n,i,(a,c,d,e),socket))
    for sid,links in p:
        for n in links:
            if n not in right:continue
            pts=bezier(left[sid],right[n]);edges.append((sid,n,pts));color=(1,.75,.27,1) if sid==getattr(host,'_switch_selected',None) else (.69,.55,.26,.9)
            for a,d in zip(pts,pts[1:]):vp.segment(L,a,d,r,color,1.7)
    for side,n,i,rr,socket in boxes:
        clipped=rect_clip(rr)
        if clipped:
            selected=n==getattr(host,'_switch_selected' if side=='left' else '_switch_child',None);R(*clipped,(.19,.32,.44,1) if selected else (.105,.18,.25,1) if side=='left' else (.10,.23,.18,1))
            name=alias(host._selected_graph_object(),n,i) if side=='left' else child_label(host,n)
            if side=='left' and n==host._selected_graph_object()['codec']['values']['switch.default']:name+=' • Default'
            if rr[1]>=r[1] and rr[3]<=r[3] and clipped[2]-clipped[0]>15:T(clipped[0]+6,(rr[1]+rr[3])/2-4,fit(name,clipped[2]-clipped[0]-12,10),10)
        sx,sy=socket;sr=rect_clip((sx-5,sy-5,sx+5,sy+5))
        if sr:R(*sr,(.95,.73,.28,1))
    drag=getattr(host,'_switch_wire',None)
    if drag and drag['sid'] in left:
        pts=bezier(left[drag['sid']],drag['mouse'])
        for a,d in zip(pts,pts[1:]):vp.segment(L,a,d,r,(1,.85,.4,1),2)
    host._graph_controls.append(dict(kind='switch_plot',rect=r,plot=r,bounds=b,initial=initial,view_key=key,left=left,right=right,boxes=boxes,edges=edges))
    if not p:T(r[0]+8,r[3]-18,'Add a switch value in the settings below.',10)

def modal(host,obj,e,x,y):
    if getattr(host,'_logic_page',None)!=('switch',None):return False
    c=next((c for c in host._graph_controls if c['kind']=='switch_plot'),None)
    if not c:return False
    inside=vp.inside(x,y,c['rect']);drag=getattr(host,'_switch_wire',None)
    if drag:
        if e.type=='MOUSEMOVE':drag['mouse']=(x,y);return True
        if e.type=='LEFTMOUSE' and e.value=='RELEASE':
            host._switch_wire=None
            if inside:
                target=next((n for n,pos in c['right'].items() if math.hypot(x-pos[0],y-pos[1])<=13),None)
                if target is None:target=next((n for side,n,i,rr,s in c['boxes'] if side=='right' and vp.inside(x,y,rr)),None)
                if target is not None:commit(host,obj,edge(obj['codec']['values'],drag['sid'],target,True));host._switch_child=target
            return True
        if e.type in ('ESC','RIGHTMOUSE') and e.value=='PRESS':host._switch_wire=None;return True
        return True
    if not inside or e.value!='PRESS':return False
    if e.type=='RIGHTMOUSE':
        hits=[(min(distance(x,y,a,b) for a,b in zip(pts,pts[1:])),sid,n) for sid,n,pts in c['edges']]
        if hits:
            dist,sid,n=min(hits)
            if dist<=10:commit(host,obj,edge(obj['codec']['values'],sid,n,False))
        return True
    if e.type=='LEFTMOUSE':
        for sid,pos in c['left'].items():
            if math.hypot(x-pos[0],y-pos[1])<=12:host._switch_selected=sid;host._switch_wire=dict(sid=sid,mouse=(x,y));return True
        for side,n,i,rr,s in c['boxes']:
            if vp.inside(x,y,rr):
                if side=='left':host._switch_selected=n
                else:host._switch_child=n
                return True
        return True
    return False
