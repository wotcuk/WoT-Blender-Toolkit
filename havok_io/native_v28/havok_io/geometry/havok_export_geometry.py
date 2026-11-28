"""Pure geometry compiler. No Blender state or SDK dependency.

Convex hull, homogeneous solid integration, packed vector and principal axes.
Packed cache writing is gated by numerical reproduction of the source record.
"""
import math
import struct
import numpy as np


def hull(points):
    """Incremental 3-D hull; discard interior points and merge planar triangles."""
    p=np.unique(np.asarray(points,dtype=np.float32).astype(np.float64),axis=0)
    if p.ndim!=2 or p.shape[1]!=3 or len(p)<4 or len(p)>8192 or not np.isfinite(p).all():
        raise ValueError('Convex geometry needs 4..8192 distinct finite points')
    o=p[0]; scale=float(np.ptp(p,axis=0).max()); eps=max(scale*1e-7,1e-10)
    if scale<=eps:raise ValueError('Empty convex volume')
    b=int(np.argmax(np.linalg.norm(p-o,axis=1))); d=p[b]-o
    c=int(np.argmax(np.linalg.norm(np.cross(p-o,d),axis=1))); n=np.cross(d,p[c]-o)
    if np.linalg.norm(n)<=eps*scale:raise ValueError('Collinear convex geometry')
    dd=np.abs((p-o)@n)/np.linalg.norm(n); e=int(np.argmax(dd))
    if dd[e]<=eps:raise ValueError('Coplanar convex geometry')
    initial=(0,b,c,e); inside=p[list(initial)].mean(axis=0)
    def face(a,b,c):
        n=np.cross(p[b]-p[a],p[c]-p[a]); m=np.linalg.norm(n)
        if m<=eps*eps:raise ValueError('Degenerate hull triangle')
        if n@(inside-p[a])>0:b,c=c,b;n=-n
        return (a,b,c),n/m
    fs=[face(*x) for x in ((0,b,c),(0,e,b),(0,c,e),(b,e,c))]
    for i in range(len(p)):
        if i in initial:continue
        visible=[j for j,(f,n) in enumerate(fs) if n@(p[i]-p[f[0]])>eps]
        if not visible:continue
        edges={}
        for j in visible:
            f=fs[j][0]
            for a,b in zip(f,f[1:]+f[:1]):
                if (b,a) in edges:del edges[b,a]
                else:edges[a,b]=True
        if not edges:raise ValueError('Invalid hull horizon')
        gone=set(visible);fs=[f for j,f in enumerate(fs) if j not in gone]
        fs.extend(face(a,b,i) for a,b in sorted(edges))
    # Merge coplanar triangles into a polygon where possible.
    groups=[]
    for f,n in fs:
        d=-float(n@p[f[0]])
        g=next((g for g in groups if np.linalg.norm(n-g[0])<2e-6 and abs(d-g[1])<eps*4),None)
        if g is None:g=[n,d,[]];groups.append(g)
        g[2].append(f)
    faces=[]
    for n,d,tri in groups:
        ed={}
        for f in tri:
            for a,b in zip(f,f[1:]+f[:1]):
                if (b,a) in ed:del ed[b,a]
                else:ed[a,b]=True
        nxt={a:b for a,b in ed}
        if len(nxt)!=len(ed) or not nxt:faces.extend(tri);continue
        start=min(nxt); cy=[start];cur=nxt[start]
        while cur!=start and cur not in cy and cur in nxt:cy.append(cur);cur=nxt[cur]
        if cur!=start or len(cy)!=len(ed):faces.extend(tri)
        else:faces.append(tuple(cy))
    used=sorted({i for f in faces for i in f}); remap={i:j for j,i in enumerate(used)}
    if len(used)>256:raise ValueError('Native convex vertex limit is 256; simplify this hull or use multiple parts')
    return [tuple(p[i]) for i in used],[tuple(remap[i] for i in f) for f in faces]


def solid_properties(vertices,faces):
    """Volume, centroid, unit-density centroidal inertia via tetra integration."""
    p=np.asarray(vertices,dtype=np.float64);o=p.mean(axis=0);p=p-o
    volume=0.;first=np.zeros(3);second=np.zeros((3,3))
    for f in faces:
        for j in range(1,len(f)-1):
            t=p[[f[0],f[j],f[j+1]]];v=abs(float(np.linalg.det(t)))/6
            s=t.sum(axis=0);volume+=v;first+=v*s/4
            second+=v*(np.outer(s,s)+t.T@t)/20
    if not math.isfinite(volume) or volume<=0:raise ValueError('Invalid convex volume')
    center=first/volume;cov=second-volume*np.outer(center,center)
    inertia=np.trace(cov)*np.eye(3)-cov
    if np.linalg.eigvalsh(inertia).min()<=0:raise ValueError('Invalid convex inertia')
    return volume,center+o,inertia


def unpack_vector(raw):
    a,b,c,e=struct.unpack('<3hH',raw);step=struct.unpack('<f',struct.pack('<I',e<<16))[0]*65536
    if not math.isfinite(step) or step<=0:raise ValueError('Unsupported packed-vector exponent')
    return np.array([a,b,c],dtype=float)*step,step


def pack_vector(v):
    v=np.asarray(v,dtype=float);m=float(np.max(np.abs(v)))
    if not np.isfinite(v).all():raise ValueError('Nonfinite packed vector')
    exponent=math.ceil(math.log2(m/32767)) if m else -30
    step=2.**exponent
    if not -110<=exponent<=100:raise ValueError('Packed vector range exceeded')
    bits=struct.unpack('<I',struct.pack('<f',step/65536))[0]
    if bits&0xffff:raise ValueError('Invalid packed exponent')
    return struct.pack('<3hH',*(int(round(x/step)) for x in v),bits>>16)


def pack_positive_vector(values):
    """Quantize a positive spectrum without creating a singular tensor.
    If one component would round to zero, use the smallest positive mantissa
    at the common exponent. Absolute error stays within one LSB. This is a
    documented authoring policy, not an assertion that Havok uses it.
    """
    import warnings
    v=np.asarray(values,dtype=float)
    if v.shape!=(3,) or not np.isfinite(v).all() or min(v)<=0:raise ValueError('Positive spectrum required')
    raw=pack_vector(v);q,step=unpack_vector(raw)
    if min(q)<=0:
        warnings.warn('Positive spectrum: native common-exponent precision floors small modes to one LSB',RuntimeWarning,stacklevel=2)
        raw=pack_vector(np.maximum(v,step));q,step=unpack_vector(raw)
    if min(q)<=0 or np.max(np.abs(q-v))>step*(1+1e-12):raise ValueError('Positive spectrum precision exceeded')
    return raw


def quat_matrix(q):
    x,y,z,w=q/np.linalg.norm(q)
    return np.array([[1-2*(y*y+z*z),2*(x*y-z*w),2*(x*z+y*w)], [2*(x*y+z*w),1-2*(x*x+z*z),2*(y*z-x*w)],[2*(x*z-y*w),2*(y*z+x*w),1-2*(x*x+y*y)]])


def matrix_quat(m):
    # Eigen formulation, quaternion order x,y,z,w.
    a,b,c=m[0];d,e,f=m[1];g,h,i=m[2]
    k=np.array([[a-e-i,b+d,c+g,h-f],[b+d,e-a-i,f+h,c-g],[c+g,f+h,i-a-e,d-b],[h-f,c-g,d-b,a+e+i]])/3
    _,v=np.linalg.eigh(k);q=v[:,-1];return q if q[3]>=0 else -q


def decode_axes(q):
    signed=np.array([((int(x)&65535)^32768) for x in q],dtype=np.int64)
    signed=np.where(signed>=32768,signed-65536,signed).astype(float)
    if abs(np.linalg.norm(signed)-30000)>12:raise ValueError('Unverified major-axis encoding')
    return quat_matrix(signed)


def pack_axes(matrix):
    q=matrix_quat(matrix);vals=np.rint(q*30000).astype(int)
    return struct.pack('<4H',*((int(x)&65535)^32768 for x in vals))


def mass_record(old,old_v,old_f,new_v,new_f):
    """Radius-zero cache only; require source geometry reproduces all fields.
    Preserve empirically recovered source density and inertia multiplier.
    """
    ov,oc,oi=solid_properties(old_v,old_f);nv,nc,ni=solid_properties(new_v,new_f)
    mv,mm=float(old['volume']),float(old['mass'])
    if mm<=0 or abs(mv-ov)>max(ov*2e-4,1e-9):raise ValueError('Source mass volume includes unknown contributions')
    cp,step=unpack_vector(bytes.fromhex(old['centerOfMass']['opaque_hex']))
    if np.max(np.abs(cp-oc))>max(step*2,1e-6):raise ValueError('Source centroid encoding does not reproduce hull')
    ip,istep=unpack_vector(bytes.fromhex(old['inertia']['opaque_hex']));R=decode_axes(old['majorAxisSpace'])
    source_I=R@np.diag(ip)@R.T;density=mm/mv;expected=oi*density
    mult=float(np.trace(source_I)/np.trace(expected))
    if mult<=0 or not np.allclose(source_I,expected*mult,rtol=0.008,atol=max(istep*4,np.max(ip)*0.002)):
        raise ValueError('Source principal axes or inertia multiplier not reproduced')
    eig,axes=np.linalg.eigh(ni*density*mult);eig=eig[::-1];axes=axes[:,::-1]
    if np.linalg.det(axes)<0:axes[:,2]*=-1
    packed=pack_vector(nc)+pack_vector(eig)+pack_axes(axes)+struct.pack('<2f',nv*density,nv)
    # Validate output independent of writer.
    c2,cs=unpack_vector(packed[:8]);j2,js=unpack_vector(packed[8:16]);r2=decode_axes(struct.unpack('<4h',packed[16:24]));I=r2@np.diag(j2)@r2.T
    if np.max(np.abs(c2-nc))>cs or not np.allclose(I,ni*density*mult,rtol=.008,atol=max(js*4,np.max(j2)*.002)):
        raise ValueError('Mass cache numeric round-trip failed')
    return packed
