"""Scrollable table workspace. All cells use the host's codec transaction."""
import math
from . import model
from .. import inspector,tables,viewport as vp


def reset(host):
    host._table_sheet=None;host._table_row=-1;host._table_scroll=0;host._table_col=0;host._table_picker=None;host._table_group=None


def build_fields(host,obj,arg,groups):
    if getattr(host,'_logic_page',None) and host._logic_page[0]=='blend':
        return inline_fields(host,obj,arg,groups)
    sheets=model.sheets(obj,arg,groups)
    token=(obj['object_id'],arg)
    if getattr(host,'_table_group',None)!=token:reset(host);host._table_group=token
    key=getattr(host,'_table_sheet',None);active=next((i for i,s in enumerate(sheets) if s['key']==key),0)
    if not sheets:return []
    host._table_sheet=sheets[active]['key']
    return [dict(kind='table_plot',label=arg,sheets=sheets,active=active)]


def inline_fields(host,obj,arg,groups):
    # Blend owns the large plot; keep a compact setup below it without a second plot.
    arrays=[(p,v,c,r,d) for p,v in inspector.sources(obj['codec']) for c,r,d in tables.resize_rules(v,arg)]
    fields=[];used=set()
    if arrays:
        ai=getattr(host,'_logic_array',0)%len(arrays);path,values,count,prefix,defaults=arrays[ai];n=int(values[count]);host._logic_row=getattr(host,'_logic_row',0)%max(1,n)
        fields.append(dict(kind='tool',label=model.title(prefix)+' (%d/%d)'%(ai+1,len(arrays)),text='NEXT ARRAY',command=('array',1)))
        fields.append(dict(kind='tool',label='Row %d / %d'%(host._logic_row+1 if n else 0,n),text='NEXT ROW',command=('row',1)))
        for op in ('add','remove'):
            fields.append(dict(kind='tool',label=model.title(prefix),text=op.upper()+' ROW',command=('row_edit',path,count,prefix,defaults,op)))
        if n:
            stem=prefix.format(i=host._logic_row)
            for f in groups.get(arg,[]):
                p=tuple(f.get('path',()))
                if p and p[:-1]==path and (p[-1]==stem or p[-1].startswith(stem+'.')):
                    fields.append(f);used.add(p)
    return fields+[f for f in groups.get(arg,[]) if tuple(f.get('path',())) not in used and not (f.get('kind')=='info' and tables.structural(f.get('label','')))]


def _fmt(host,obj,f):
    if not f:return '—'
    if f['kind']=='info':return str(f.get('text',''))
    v=host._field_value(obj,f)
    if f['kind']=='toggle':return 'ON' if v else 'OFF'
    if f.get('parse')=='zstring':
        try:return bytes.fromhex(v).rstrip(b'\0').decode('utf8','replace')
        except Exception:return str(v)
    if isinstance(v,float):return '%.7g'%v
    return str(v)


def ref_types(f):
    k=str((f.get('path') or ('',))[-1]);p=f.get('path',())
    if k.startswith(('fx[','busfx[','metadata[','busmeta[')) and k.endswith('.id'):return {16,17}
    if k.startswith('bus.duck[') and k.endswith('.id'):return {8,18}
    if k.startswith('action.exception[') and k.endswith('.id'):return {2,5,6,7,8,9,10,11,12,13,18}
    if k=='audio_node_id' or k.startswith('playlist[') and k.endswith('.segment'):return {2,5,6,7,9,10,11,12,13}
    if k.startswith(('transition[','stinger[')) and k.endswith('.segment'):return {10}
    return None


def name_field(f):
    k=str((f.get('path') or ('',))[-1])
    return (k.startswith('state.group') and k.endswith('.id') and '.prop' not in k) or k.startswith('stinger[') and k.endswith('.trigger')


def _button(host,drawrect,text,fit,rect,label,command,active=True):
    if rect[2]-rect[0]<12:return
    drawrect(*rect,(.13,.22,.30,1) if active else (.07,.09,.11,1));text(rect[0]+5,rect[1]+6,fit(label,rect[2]-rect[0]-9,10),10)
    if active:host._graph_controls.append(dict(kind='table_command',rect=rect,command=command))


def _layout(rect,ncols):
    x0,y0,x1,y1=rect;w=x1-x0;h=y1-y0;rh=23 if w<700 else 27
    top=y1-58;bottom=y0+28;cap=max(0,int((top-bottom)/rh));capacity=max(1,int((w-40)/115));return top,bottom,rh,cap,min(max(1,ncols),capacity)


def draw(host,f,rect,drawrect,line,text,fit):
    x0,y0,x1,y1=rect;w=x1-x0;h=y1-y0;s=f['sheets'][f['active']];rows=s['rows'];cols=s['cols'];obj=host._selected_graph_object();n=len(rows)
    if w<240 or h<110:
        text(x0+4,y1-13,fit('Enlarge editor to view table',w-8,10),10);return
    drawrect(*rect,(.035,.048,.061,1));top,bottom,rh,cap,nc=_layout(rect,len(cols));
    scroll=max(0,min(getattr(host,'_table_scroll',0),max(0,n-cap)));host._table_scroll=scroll
    offset=max(0,min(getattr(host,'_table_col',0),max(0,len(cols)-nc)));host._table_col=offset
    row=getattr(host,'_table_row',-1)
    if row>=n:host._table_row=row=n-1
    header=y1-25;tw=min(27,w*.08);add=26;title_end=x1-tw-4
    _button(host,drawrect,text,fit,(x0+2,header,x0+tw,header+21),'‹',('sheet',-1),len(f['sheets'])>1)
    _button(host,drawrect,text,fit,(title_end,header,x1-2,header+21),'›',('sheet',1),len(f['sheets'])>1)
    _button(host,drawrect,text,fit,(x0+tw+3,header,title_end-3,header+21),'%s   %d/%d  •  %d rows'%(s['label'],f['active']+1,len(f['sheets']),n),('sheet_picker',0),len(f['sheets'])>1)
    if len(f['sheets'])==1:text(x0+tw+6,header+6,fit(s['label']+' • '+str(n)+' rows',title_end-x0-tw-9,11),11)
    drawrect(x0,top,x1,top+24,(.10,.15,.20,1));text(x0+5,top+8,'#',10)
    gridx=x0+34;gridend=x1-5;visible=cols[offset:offset+nc]
    # A settings sheet has a wider label column; other columns have equal width.
    weights=[.60,.40] if visible==['parameter','value'] else [1/len(visible)]*len(visible)
    edges=[gridx]
    for weight in weights:edges.append(edges[-1]+(gridend-gridx)*weight)
    for j,k in enumerate(visible):text(edges[j]+5,top+8,fit(k.replace('_',' ').replace('.',' / ').capitalize(),edges[j+1]-edges[j]-10,10),10)
    catalog=None
    control=dict(kind='table_plot',rect=rect,sheet=s,sheets=f['sheets'],active=f['active'],cap=cap,columns=nc,top=top,rh=rh,scroll=scroll)
    host._graph_controls.append(control)
    for i in range(scroll,min(n,scroll+cap)):
        yy=top-(i-scroll+1)*rh;rr=(x0,yy,x1,yy+rh-1);drawrect(*rr,(.11,.23,.34,1) if i==row else (.06,.08,.10,1) if i%2 else (.075,.095,.115,1));text(x0+5,yy+7,str(i+1),10)
        host._graph_controls.append(dict(kind='table_command',rect=(x0,yy,gridx,yy+rh-1),command=('select',i)))
        for j,k in enumerate(visible):
            field=rows[i].get(k);cr=(edges[j]+2,yy+2,edges[j+1]-2,yy+rh-3);line(edges[j],yy,edges[j],yy+rh,(.13,.18,.23,1),1)
            if not field:continue
            field=dict(field);kind=field['kind'];field['_field_id']=repr(('table',field.get('path')));field['table_row']=i
            if kind=='toggle' and host._field_value(obj,field):drawrect(*cr,(.18,.43,.67,1))
            types=ref_types(field) if kind!='info' else None
            if types:
                if catalog is None:catalog=host._bank_action_catalog()
                target=catalog.get(host._field_value(obj,field));label=host._graph_object_label(target,False) if target else ('None' if not host._field_value(obj,field) else 'External / '+str(host._field_value(obj,field)))
                field['kind']='table_ref';field['types']=types
            else:label=_fmt(host,obj,field)
            if kind!='info' and name_field(field):label=(obj.get('editor_names') or {}).get('state:'+str(host._field_value(obj,field)),label)
            active=bool(host._graph_text_control and host._graph_text_control.get('_field_id')==field['_field_id'])
            if active:drawrect(*cr,(.17,.25,.35,1));label=host._graph_text_buffer
            text(cr[0]+4,yy+7,fit(label,cr[2]-cr[0]-8,10),10)
            if kind!='info':
                if name_field(field):field['parse']='named_id'
                host._graph_controls.append(dict(field,rect=cr))
            else:host._graph_controls.append(dict(kind='table_command',rect=cr,command=('select',i)))
    if not rows:text(x0+7,top-20,fit('Empty list — use + to add a row' if s['defaults'] is not None else 'No parameters in this section',w-14,10),10)
    # Fixed footer with separate buttons; no hit target is outside the plot.
    by=y0+3;hh=21;bw=24;editable=s['defaults'] is not None
    for j,(label,cmd,on) in enumerate([('+',('edit','add'),editable),('−',('edit','remove'),editable and row>=0),('↑',('edit','up'),editable and row>0),('↓',('edit','down'),editable and 0<=row<n-1)]):
        _button(host,drawrect,text,fit,(x0+2+j*(bw+3),by,x0+2+j*(bw+3)+bw,by+hh),label,cmd,on)
    _button(host,drawrect,text,fit,(x1-56,by,x1-31,by+hh),'‹',('column',-1),offset>0)
    _button(host,drawrect,text,fit,(x1-28,by,x1-3,by+hh),'›',('column',1),offset+nc<len(cols))
    if w>340:text(x0+140,by+6,fit('Wheel: rows · Shift wheel: columns · Del: remove',max(0,w-202),9),9)
    picker=getattr(host,'_table_picker',None)
    if picker:_draw_picker(host,picker,rect,drawrect,text,fit)


def _options(host,types):
    return sorted([(int(oid),host._graph_object_label(o,False),int(o.get('type_id',0))) for oid,o in host._bank_action_catalog().items() if int(o.get('type_id',0)) in types],key=lambda x:(x[1].casefold(),x[0]))


def _open_picker(host,types,field=None,sheet=None):
    options=_options(host,types)
    key=sheet['prefix'] if sheet else str((field.get('path') or ('',))[-1])
    if key.startswith(('fx[','busfx[')):
        catalog=host._bank_action_catalog();options=[o for o in options if int(catalog[o[0]].get('params',{}).get('plugin_id',0))&15==3]
    host._table_picker=dict(options=options,query='',scroll=0,field=field,sheet=sheet)


def _draw_picker(host,p,r,rect,text,fit):
    x0,y0,x1,y1=r;rr=(x0+6,y0+6,x1-6,y1-6);rect(*rr,(.05,.075,.10,1));text(rr[0]+7,rr[3]-19,fit(('Select table' if 'sheet_choices' in p else 'Select existing object')+' · Esc: cancel',rr[2]-rr[0]-14,11),11)
    text(rr[0]+7,rr[3]-40,fit(('Name: ' if p.get('name_entry') else 'Search: ')+p['query'],rr[2]-rr[0]-14,10),10)
    if p.get('name_entry'):
        text(rr[0]+7,rr[3]-62,fit('Enter: create named State / Group · Esc: cancel',rr[2]-rr[0]-14,10),10);p['hits']=[];return
    opts=[o for o in p['options'] if p['query'].casefold() in (o[1]+' '+str(o[0])).casefold()];top=rr[3]-51;cap=max(0,int((top-rr[1])/23));p['scroll']=max(0,min(p['scroll'],max(0,len(opts)-cap)));p['hits']=[];p['cap']=cap
    for i,o in enumerate(opts[p['scroll']:p['scroll']+cap]):
        yy=top-(i+1)*23;q=(rr[0]+4,yy,rr[2]-4,yy+22);rect(*q,(.10,.17,.24,1));text(q[0]+5,yy+6,fit(o[1],q[2]-q[0]-10,10),10);p['hits'].append((q,o))
    if not opts:text(rr[0]+7,top-18,'No matching objects',10)


def _commit_row(host,obj,s,op,initial=None):
    values=host._path_get(obj,s['path'],{});i=getattr(host,'_table_row',-1)
    if op=='remove' and i<0:return
    new=model.edit(values,s,op,i,initial);host._set_field_value(obj,{'path':s['path']},new)
    n=new[s['count']];host._table_row=n-1 if op=='add' else min(max(0,i+(-1 if op=='up' else 1 if op=='down' else 0)),n-1)
    if op=='add':host._table_scroll=max(0,n-1)


def _add(host,obj,s):
    p=s['prefix'];v=host._path_get(obj,s['path'],{});n=v[s['count']]
    types={16,17} if p in ('fx[{i}]','busfx[{i}]','metadata[{i}]','busmeta[{i}]') else {8,18} if p=='bus.duck[{i}]' else {2,5,6,7,8,9,10,11,12,13,18} if p=='action.exception[{i}]' else None
    if types:_open_picker(host,types,sheet=s);return
    # New state/group identity needs a real name/hash; let the user edit the new row.
    # Avoid duplicate zero identities when adding another row.
    initial={}
    if p=='state.group{i}' or p=='fxobj.state.group{i}' or p.endswith('.state{i}'):
        host._table_picker=dict(options=[],query='',scroll=0,field=None,sheet=s,name_entry=True);return
    if 'id' in s['defaults']:
        used={v.get(p.format(i=j)+'.id') for j in range(n)}
        if p=='state.prop{i}':
            available=[i for i in (0,1,2,3,5,8,12,34,43,304) if i not in used]
            if not available:raise ValueError('All known State property IDs are present')
            initial={'id':available[0]}
        elif p.endswith('.prop{i}'):
            available=[v['state.prop%d.id'%i] for i in range(v.get('state.property_count',0)) if v['state.prop%d.id'%i] not in used]
            if not available:raise ValueError('Add a property in State properties before adding an override')
            initial={'id':available[0]}
        elif 0 in used:raise ValueError('Set the name / ID of the existing new row first')
    _commit_row(host,obj,s,'add',initial)


def _accept(host,obj,p,entry):
    oid,_,tid=entry;s=p['sheet'];f=p['field']
    if 'sheet_choices' in p:
        host._table_sheet=p['sheet_choices'][oid]['key'];host._table_row=-1;host._table_scroll=host._table_col=0;host._table_picker=None;return
    if s:
        values=host._path_get(obj,s['path'],{});n=values[s['count']];prefix=s['prefix'];initial={'id':oid}
        if prefix=='action.exception[{i}]':initial['is_bus']=int(tid in (8,18))
        if 'index' in s['defaults']:
            used={values.get(prefix.format(i=j)+'.index') for j in range(n)};initial['index']=next((i for i in range(255) if i not in used),-1)
            if initial['index']<0:raise ValueError('No free slot')
        _commit_row(host,obj,s,'add',initial)
    elif f:
        path=tuple(f['path']);key=str(path[-1])
        if key.startswith('action.exception[') and key.endswith('.id'):
            v=dict(host._path_get(obj,path[:-1],{}));v[key]=oid;v[key[:-3]+'.is_bus']=int(tid in (8,18));host._set_field_value(obj,{'path':path[:-1]},v)
        else:host._set_field_value(obj,f,oid)
    host._table_picker=None


def modal(host,obj,e,x,y):
    if not getattr(host,'_logic_page',None) or host._logic_page[0]!='table':return False
    p=getattr(host,'_table_picker',None)
    if p:
        if e.value!='PRESS':return True
        if e.type in ('ESC','RIGHTMOUSE'):host._table_picker=None
        elif e.type in ('WHEELUPMOUSE','WHEELDOWNMOUSE'):p['scroll']=max(0,p['scroll']+(-1 if e.type=='WHEELUPMOUSE' else 1))
        elif e.type in ('RET','NUMPAD_ENTER') and p.get('name_entry'):
            name=p['query'].strip()
            if not name:raise ValueError('Enter a State / Group name')
            from ...wwise_offline_core import fnv1_32
            oid=fnv1_32(name);s=p['sheet'];values=host._path_get(obj,s['path'],{});prefix=s['prefix']
            if oid in {values.get(prefix.format(i=i)+'.id') for i in range(values[s['count']])}:raise ValueError('Name already exists in this list')
            _commit_row(host,obj,s,'add',{'id':oid});obj.setdefault('editor_names',{})['state:'+str(oid)]=name;host._table_picker=None
        elif e.type=='LEFTMOUSE':
            for r,entry in p.get('hits',[]):
                if vp.inside(x,y,r):_accept(host,obj,p,entry);break
        elif e.type=='BACK_SPACE':p['query']=p['query'][:-1];p['scroll']=0
        elif getattr(e,'ascii','') and e.ascii.isprintable():p['query']+=e.ascii;p['scroll']=0
        return True
    c=next((v for v in host._graph_controls if v['kind']=='table_plot'),None)
    if not c or e.value!='PRESS' or not vp.inside(x,y,c['rect']):return False
    s=c['sheet'];n=len(s['rows']);delta=-1 if e.type=='WHEELUPMOUSE' else 1
    if e.type in ('WHEELUPMOUSE','WHEELDOWNMOUSE'):
        if e.shift:host._table_col=max(0,min(max(0,len(s['cols'])-c['columns']),host._table_col+delta))
        else:host._table_scroll=max(0,min(max(0,n-c['cap']),host._table_scroll+delta))
        return True
    if e.type in ('DEL','BACK_SPACE') and s['defaults'] is not None:
        _commit_row(host,obj,s,'remove');return True
    if e.type=='LEFTMOUSE':
        control=next((v for v in reversed(host._graph_controls) if v['kind']!='table_plot' and vp.inside(x,y,v.get('rect',(0,0,0,0)))),None)
        if not control:return True
        if control.get('table_row') is not None:host._table_row=control['table_row']
        kind=control['kind']
        if kind=='table_ref':_open_picker(host,control['types'],field=control);return True
        if kind=='text':host._begin_graph_text_field(obj,control);return True
        if kind=='toggle':host._set_field_value(obj,control,not bool(host._field_value(obj,control)));return True
        if kind!='table_command':return True
        op,a=control['command']
        if op=='sheet':host._table_sheet=c['sheets'][(c['active']+a)%len(c['sheets'])]['key'];host._table_row=-1;host._table_scroll=host._table_col=0
        elif op=='sheet_picker':host._table_picker=dict(options=[(i,q['label'],0) for i,q in enumerate(c['sheets'])],query='',scroll=0,sheet_choices=c['sheets'],field=None,sheet=None)
        elif op=='column':host._table_col=max(0,min(max(0,len(s['cols'])-c['columns']),host._table_col+a))
        elif op=='select':host._table_row=a
        elif op=='edit':
            if a=='add':_add(host,obj,s)
            else:_commit_row(host,obj,s,a)
        return True
    return False
