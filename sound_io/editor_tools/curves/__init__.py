"""Curve editor: exact v150 points, including RTPC, attenuation and automation."""
import math,re,copy

def discover(values,path):
    for key,n in values.items():
        if not key.endswith('.point_count') or not isinstance(n,int):continue
        prefix=key[:-12]
        if not ('.rtpc[' in prefix or prefix.startswith('rtpc[') or prefix.startswith('atten.curve[') or '.assoc[' in prefix or prefix.startswith('automation[')):
            continue
        style='indexed' if prefix+'.point[0].from' in values or prefix.startswith('automation[') else 'plain'
        yield dict(path=path,prefix=prefix,count=key,style=style,label=prefix)

def point_key(curve,i,axis):
    if curve['style']=='indexed':return f"{curve['prefix']}.point[{i}]."+('interpolation' if axis=='interp' else axis)
    return f"{curve['prefix']}.p{i}."+axis

def points(values,curve):
    return [tuple(values[point_key(curve,i,k)] for k in ('from','to','interp')) for i in range(values[curve['count']])]

def replace_points(values,curve,rows):
    rows=[(float(x),float(y),int(k)) for x,y,k in rows]
    if len(rows)>65535 or any(not math.isfinite(x) or math.isnan(y) or not 0<=k<=9 for x,y,k in rows):raise ValueError('Invalid curve points')
    if any(rows[i][0]>rows[i+1][0] for i in range(len(rows)-1)):raise ValueError('X coordinates must be in ascending order')
    result=copy.deepcopy(values)
    for i in range(values[curve['count']]):
        for axis in ('from','to','interp'):
            key=point_key(curve,i,axis);result.pop(key,None);result.pop(key+'.encoding',None)
    result[curve['count']]=len(rows)
    result.pop(curve['count']+'.encoding',None)
    for i,row in enumerate(rows):
        for axis,val in zip(('from','to','interp'),row):
            key=point_key(curve,i,axis);result[key]=val
            # Preserve exact encodings when a point is unchanged.
            if key+'.encoding' in values and values.get(key)==val:result[key+'.encoding']=values[key+'.encoding']
    return result

def add_point(rows,index):
    rows=list(rows)
    if not rows:return [(0.,0.,4)],0
    index=max(0,min(len(rows)-1,index));x,y,k=rows[index]
    if index+1<len(rows):
        xx,yy,_=rows[index+1];new=((x+xx)/2,(y+yy)/2 if math.isfinite(y) and math.isfinite(yy) else y,k)
    else:new=(x+max(1.,abs(x)*.1),y,k)
    rows.insert(index+1,new);return rows,index+1

def bounds(rows):
    if not rows:return (0.,1.,0.,1.)
    x=[r[0] for r in rows];y=[r[1] for r in rows if math.isfinite(r[1])] or [0.]
    lo,hi=min(x),max(x);bot,top=min(y),max(y)
    dx=max(hi-lo,1e-3);dy=max(top-bot,1e-3)
    if hi==lo:dx=max(1.,abs(lo)*.1)
    if top==bot:dy=max(1.,abs(bot)*.1)
    return lo-dx*.08,hi+dx*.08,bot-dy*.15,top+dy*.15
