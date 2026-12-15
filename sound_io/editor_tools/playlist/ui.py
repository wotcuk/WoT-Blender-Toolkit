"""Playlist workspace: references to existing children, never creates audio."""
import copy,re
from .. import viewport as vp


def rows(obj):
    v=obj['codec']['values'];return [(v[f'ranseq.playlist[{i}].id'],v[f'ranseq.playlist[{i}].weight']) for i in range(v['ranseq.playlist_count'])]


def replace(obj,new):
    v=copy.deepcopy(obj['codec']['values']);children={v[f'children[{i}]'] for i in range(v['children.count'])}
    legacy=set(rows(obj));
    if len(new)>65535 or any((i not in children or not 0<=w<=2147483647) and (i,w) not in legacy for i,w in new):raise ValueError('Playlist rows must reference existing children with nonnegative weights')
    for k in list(v):
        if k.startswith('ranseq.playlist['):del v[k]
    v['ranseq.playlist_count']=len(new);v.pop('ranseq.playlist_count.encoding',None)
    for n,(i,w) in enumerate(new):v[f'ranseq.playlist[{n}].id']=i;v[f'ranseq.playlist[{n}].weight']=w
    return v


def move(items,a,b):
    out=list(items);out.insert(b,out.pop(a));return out


def label(host,oid):
    obj=host._bank_action_catalog().get(oid)
    if not obj:return 'Unresolved child'
    name=host._graph_object_label(obj,False)
    # Imported BNK usually has hashes, not authoring names. Preserve real names;
    # show a stable short label when the default technical label includes the hash.
    if name.endswith(' '+str(oid)):
        ch=host._selected_graph_object().get('params',{}).get('children',[])
        if oid in ch:return name.rsplit(' ',1)[0]+' '+str(ch.index(oid)+1)
    return name


def commit(host,obj,new):host._set_field_value(obj,{'path':('codec','values')},replace(obj,new))


def fields(host,obj):
    v=obj['codec']['values'];r=rows(obj);children=[v[f'children[{i}]'] for i in range(v['children.count'])];selected=getattr(host,'_playlist_row',-1)
    result=[dict(kind='playlist_plot',label='Playlist',rows=r,children=children,mode=v['ranseq.mode'],weighted=bool(v['ranseq.flags']&1))]
    result.append(dict(kind='cycle',label='Playback mode',path=('codec','values','ranseq.mode'),options=[(0,'Random'),(1,'Sequence')]))
    if v['ranseq.mode']==0:result.append(dict(kind='toggle',label='Use weights',path=('codec','values','ranseq.flags'),bitmask=1))
    if 0<=selected<len(r) and v['ranseq.mode']==0:
        result.append(dict(kind='text',label='Selected weight',path=('codec','values',f'ranseq.playlist[{selected}].weight'),parse='integer_value',nonnegative=True))
    if children:
        if getattr(host,'_playlist_add_id',0) not in children:host._playlist_add_id=children[0]
        result.append(dict(kind='cycle',label='Existing child',special='playlist_child',options=[(i,label(host,i)) for i in children]))
        result.append(dict(kind='tool',label='Add selected child to playlist',text='ADD ROW',command=('playlist_add',)))
    return result


def draw(host,f,rect,drawrect,line,text,fit):
    x0,y0,x1,y1=rect;w=x1-x0;h=y1-y0;r=f['rows'];seq=f['mode']==1
    text(x0+4,y1-13,fit(('Sequence' if seq else 'Random')+' • drag to reorder • Delete removes row only',w-10,10),10)
    top=y1-38;bottom=y0+5;rh=30 if w>=550 else 25;cap=max(0,int((top-bottom)/rh));scroll=max(0,min(getattr(host,'_playlist_scroll',0),max(0,len(r)-cap)));host._playlist_scroll=scroll
    name_end=x0+w*.55;bar_end=x1-85
    drawrect(x0,top,x1,top+18,(.11,.15,.19,1));text(x0+9,top+5,'# / Sound',10);text(name_end,top+5,'Order' if seq else 'Weight / share',9)
    total=sum(max(0,i[1]) for i in r) if f['weighted'] else len(r);selected=getattr(host,'_playlist_row',-1);drag=getattr(host,'_playlist_drag',None)
    control=dict(kind='playlist_plot',rect=(x0,bottom,x1,top),rows=r,top=top,rh=rh,scroll=scroll,cap=cap)
    host._graph_controls.append(control)
    for k,(oid,weight) in enumerate(r[scroll:scroll+cap],scroll):
        yy=top-(k-scroll+1)*rh;rr=(x0,yy,x1,yy+rh-1)
        drawrect(*rr,(.12,.24,.36,1) if k==selected else (.065,.085,.105,1) if k%2 else (.08,.10,.12,1));text(x0+8,yy+8,str(k+1)+'  ≡',10);text(x0+47,yy+8,fit(label(host,oid),max(5,name_end-x0-53),10),10)
        if seq:text(name_end,yy+8,str(k+1),10)
        else:
            prob=(max(0,weight) if f['weighted'] else 1)/total if total else 0
            if bar_end>name_end+3:
                drawrect(name_end,yy+8,bar_end,yy+rh-8,(.16,.19,.22,1));drawrect(name_end,yy+8,name_end+(bar_end-name_end)*prob,yy+rh-8,(.25,.53,.8,1))
            text(max(name_end,x1-80),yy+8,fit(('%d / %.1f%%'%(weight,prob*100)) if f['weighted'] else '%.1f%%'%(prob*100),83,10),10)
        if drag and drag.get('target')==k:line(x0,yy+rh-1,x1,yy+rh-1,(1,.75,.3,1),2)
    if not r:text(x0+8,top-24,'Empty playlist. Add an existing child below.',10)


def modal(host,obj,e,x,y):
    if getattr(host,'_logic_page',None)!=('playlist',None):return False
    c=next((c for c in host._graph_controls if c['kind']=='playlist_plot'),None)
    if not c:return False
    r=rows(obj);inside=vp.inside(x,y,c['rect']);drag=getattr(host,'_playlist_drag',None)
    def idx():return max(0,min(len(r)-1,c['scroll']+int((c['top']-y)/c['rh'])))
    if drag:
        if e.type=='MOUSEMOVE':drag['target']=idx();return True
        if e.type=='LEFTMOUSE' and e.value=='RELEASE':
            host._playlist_drag=None
            if inside and r and drag['row']!=drag['target']:commit(host,obj,move(r,drag['row'],drag['target']));host._playlist_row=drag['target']
            return True
        if e.type in ('ESC','RIGHTMOUSE') and e.value=='PRESS':host._playlist_drag=None;return True
        return True
    if e.value!='PRESS':return False
    if inside and e.type in ('WHEELUPMOUSE','WHEELDOWNMOUSE'):
        host._playlist_scroll=max(0,min(max(0,len(r)-c['cap']),c['scroll']+(-1 if e.type=='WHEELUPMOUSE' else 1)));return True
    if inside and e.type=='LEFTMOUSE':
        i=idx()
        if r and c['top']-y < min(c['cap'],len(r)-c['scroll'])*c['rh']:host._playlist_row=i;host._playlist_drag=dict(row=i,target=i)
        return True
    if inside and e.type in ('DEL','BACK_SPACE'):
        i=getattr(host,'_playlist_row',-1)
        if 0<=i<len(r):commit(host,obj,r[:i]+r[i+1:]);host._playlist_row=min(i,len(r)-2)
        return True
    return False
