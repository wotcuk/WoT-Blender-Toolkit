"""Shared data-space navigation and clipped drawing; no model mutations."""
import math

def inside(x,y,r):return r[0]<=x<=r[2] and r[1]<=y<=r[3]
def view(self,key,initial):
    cache=getattr(self,'_editor_views',None)
    if cache is None:cache=self._editor_views={}
    return cache.setdefault(key,tuple(initial))
def set_view(self,key,b):
    self._editor_views[key]=tuple(b)
    if getattr(self,'_logic_page',None) and self._logic_page[0]=='timeline':self._timeline_x=tuple(b[:2])
def coords(p,b,r):
    a,z,c,d=b; x,y=p; l,t,h,k=r
    return l+(x-a)/(z-a)*(h-l),t+(y-c)/(d-c)*(k-t)
def nav(self,event,mx,my):
    drag=getattr(self,'_editor_pan',None)
    if drag:
        if event.type=='MIDDLEMOUSE' and event.value=='RELEASE' or event.type=='ESC' and event.value=='PRESS':self._editor_pan=None;return True
        if event.type=='MOUSEMOVE':
            key,b,r,anchor,shift,ctrl=drag;dx=mx-anchor[0];dy=my-anchor[1];a,z,c,d=b
            if ctrl:
                fx=math.exp(max(-8,min(8,-dx*.009)));fy=math.exp(max(-8,min(8,-dy*.009)))
                set_view(self,key,zoom(b,r,*anchor,fx,fy))
            else:
                xx=-dx*(z-a)/max(1,r[2]-r[0]);yy=0 if shift else -dy*(d-c)/max(1,r[3]-r[1]);set_view(self,key,(a+xx,z+xx,c+yy,d+yy))
            return True
        return True
    if event.type not in {'MIDDLEMOUSE','WHEELUPMOUSE','WHEELDOWNMOUSE','HOME'} or event.value!='PRESS':return False
    control=next((x for x in reversed(getattr(self,'_graph_controls',[])) if x.get('view_key') is not None and inside(mx,my,x['rect'])),None)
    if not control:return False
    key=control['view_key'];b=control['bounds'];r=control['plot']
    if event.type=='HOME':set_view(self,key,control['initial']);return True
    if event.type=='MIDDLEMOUSE':self._editor_pan=(key,b,r,(mx,my),event.shift,event.ctrl);return True
    factor=.82 if event.type=='WHEELUPMOUSE' else 1/.82
    # Shift: horizontal, Ctrl: vertical; plain wheel both. Timeline lane zoom is independent.
    if control.get('timeline_lanes'):
        fx,fy=(1,factor) if event.ctrl else (factor,1)
    else:fx,fy=(1,factor) if event.ctrl else (factor,1) if event.shift else (factor,factor)
    set_view(self,key,zoom(b,r,mx,my,fx,fy));return True

def zoom(b,r,x,y,fx,fy):
    a,z,c,d=b;u=max(0,min(1,(x-r[0])/max(1,r[2]-r[0])));v=max(0,min(1,(y-r[1])/max(1,r[3]-r[1])))
    def axis(lo,hi,f,t):
        span=max(1e-7,min(1e13,(hi-lo)*f));p=lo+(hi-lo)*t;return p-span*t,p+span*(1-t)
    return (*axis(a,z,fx,u),*axis(c,d,fy,v))

def clip_line(p,q,r):
    # Liang-Barsky: no false lines pinned against viewport edges.
    x,y=p;dx=q[0]-x;dy=q[1]-y;t0,t1=0.,1.
    for a,b in ((-dx,x-r[0]),(dx,r[2]-x),(-dy,y-r[1]),(dy,r[3]-y)):
        if not a:
            if b<0:return None
        else:
            t=b/a
            if a<0:t0=max(t0,t)
            else:t1=min(t1,t)
            if t0>t1:return None
    return x+dx*t0,y+dy*t0,x+dx*t1,y+dy*t1

def segment(line,p,q,r,color,width=1.):
    out=clip_line(p,q,r)
    if out:line(*out,color,width)
def ticks(lo,hi,n):
    raw=(hi-lo)/max(1,n);base=10**math.floor(math.log10(max(raw,1e-12)));step=next((i*base for i in (1,2,5,10) if i*base>=raw),10*base)
    start=math.ceil(lo/step)*step
    for i in range(min(100,max(0,int((hi-start)/step)+1))):yield start+i*step

def grid(r,b,rect,line,text,fit,time=False,ylabels=True):
    x0,y0,x1,y1=r;a,z,c,d=b;rect(*r,(.035,.05,.065,1))
    for x in ticks(a,z,max(2,int((x1-x0)/85))):
        xx,_=coords((x,c),b,r);line(xx,y0,xx,y1,(.15,.20,.25,1));s=('%g s'%(x/1000)) if time else '%.4g'%x;text(max(x0,min(x1-36,xx-12)),y0-13,fit(s,65,9),9)
    for y in ticks(c,d,max(2,int((y1-y0)/38))):
        _,yy=coords((a,y),b,r);line(x0,yy,x1,yy,(.15,.20,.25,1))
        if ylabels:text(x0-43,yy-3,fit('%.4g'%y,40,9),9)
