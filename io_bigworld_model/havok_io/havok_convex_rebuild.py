"""Rebuild the six reflected hknpConvexHull arrays.

Native write is deliberately limited to direct, unencumbered convex shapes.
Mass cache and compound BVH updates are not yet implemented. No shape radius,
material, destruction records or unknown flags are fabricated.
"""
import math, struct
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import GrowingTagfile
from .havok_editor_graph import ref, convex

def dot(a,b):return sum(x*y for x,y in zip(a,b))
def sub(a,b):return tuple(x-y for x,y in zip(a,b))
def cross(a,b):return (a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0])

def build_arrays(vertices,faces):
    v=[tuple(struct.unpack('<3f',struct.pack('<3f',*p))) for p in vertices]
    if not 4<=len(v)<=256 or not 4<=len(faces)<=65535 or not all(math.isfinite(x) for p in v for x in p):raise ValueError('Convex needs 4..256 finite vertices and a closed hull')
    if len(set(v))!=len(v):raise ValueError('Merge duplicate convex vertices')
    center=tuple(sum(p[k] for p in v)/len(v) for k in range(3));size=max(max(p[k] for p in v)-min(p[k] for p in v) for k in range(3));tol=max(size*2e-6,1e-7)
    if size<=tol:raise ValueError('Degenerate convex volume')
    normals=[];poly=[];planes=[];edges={};vertex_edges={};count=0
    for fi,face in enumerate(faces):
        f=list(face)
        if not 3<=len(f)<=255 or len(f)!=len(set(f)) or min(f)<0 or max(f)>=len(v):raise ValueError('Invalid convex polygon')
        # Newell normal relative to a local point, fix incoming winding.
        a=v[f[0]];n=[0.,0.,0.]
        for x,y in zip(f,f[1:]+f[:1]):
            c=cross(sub(v[x],a),sub(v[y],a));n=[i+j for i,j in zip(n,c)]
        mag=math.sqrt(dot(n,n))
        if mag<=tol*tol:raise ValueError('Degenerate convex polygon')
        n=tuple(x/mag for x in n)
        if dot(n,sub(center,a))>0:n=tuple(-x for x in n);f.reverse()
        d=-dot(n,a)
        if any(abs(dot(n,sub(v[x],a)))>tol for x in f):raise ValueError('Non-planar face: use a planar convex hull')
        if any(dot(n,sub(x,a))>tol for x in v):raise ValueError('Non-convex geometry: use convex hull or split into parts')
        if dot(n,sub(center,a))>=-tol:raise ValueError('Zero-thickness or degenerate hull')
        for x,y,z in zip(f,f[1:]+f[:1],f[2:]+f[:2]):
            if dot(n,cross(sub(v[y],v[x]),sub(v[z],v[y]))) < -tol*size:raise ValueError('Concave polygon')
        poly.append(f);normals.append(n);planes.append((*n,d));count+=len(f)
        for ei,(x,y) in enumerate(zip(f,f[1:]+f[:1])):
            if (x,y) in edges:raise ValueError('Non-manifold or duplicated hull edge')
            edges[x,y]=(fi,ei);vertex_edges.setdefault(x,(fi,ei))
    if count>65535 or len(vertex_edges)!=len(v) or any((y,x) not in edges for x,y in edges):raise ValueError('Hull must be closed and use every vertex')
    if len(v)-count//2+len(poly)!=2:raise ValueError('Hull topology is not a closed polyhedron')
    indices=bytearray();face_data=bytearray();links=bytearray()
    for fi,f in enumerate(poly):
        adj=[edges[y,x] for x,y in zip(f,f[1:]+f[:1])]
        # Conservative half-angle code, derived from reflected source normal pairs.
        half=min(math.acos(max(-1.,min(1.,dot(normals[fi],normals[j])))) for j,_ in adj)
        code=max(0,min(255,int(half*255/math.pi)))
        face_data.extend(struct.pack('<HBB',len(indices),len(f),code));indices.extend(f)
        for j,k in adj:links.extend(struct.pack('<HH',j,k))
    return {'vertices':b''.join(struct.pack('<3f',*p) for p in v),'planes':b''.join(struct.pack('<4f',*p) for p in planes),'faces':bytes(face_data),'indices':bytes(indices),'faceLinks':bytes(links),'vertexEdges':b''.join(struct.pack('<HH',*vertex_edges[i]) for i in range(len(v)))}

SCHEMA={'vertices':('hkFloat3',12),'planes':('hkVector4',16),'faces':('hknpConvexHull::Face',4),'indices':('hkUint8',1),'faceLinks':('hknpConvexHull::Edge',4),'vertexEdges':('hknpConvexHull::Edge',4)}

def plan(raw,shape_id,vertices,faces):
    rd=MeshReader(raw);it=rd.item(shape_id)
    if it['type']!='hknpConvexShape' or it['count']!=1:raise ValueError('Only native hknpConvexShape has this hull layout')
    s=rd.read(shape_id)[0];arrays=build_arrays(vertices,faces);refs={}
    for k,(typ,stride) in SCHEMA.items():
        i=ref(s['hull'],k);a=rd.item(i)
        if a['type']!=typ or a['stride_bytes']!=stride:raise ValueError('Unrecognized hull array '+k)
        refs[k]=i
    if len(set(refs.values()))!=6:raise ValueError('Shared hull tables require cloning')
    return rd,s,arrays,refs

def dependency_reason(rd,shape_id,s):
    if ref(s.get('properties',{}),'properties'):
        return 'shape properties (cached mass/inertia or destruction data) require rebuild'
    # Restrict to a shape referenced by ordinary BodyCinfo, rather than trying
    # to refit unknown compound or destruction trees.
    direct=0
    for it in rd.items[1:]:
        if it['type'] not in {'hknpPhysicsSystemData::ExtendedBodyCinfo','hkndStaticShape','hknpCompoundShape','hknpConvexShape'}:continue
        for r in rd.read(it['index']):
            if it['type']=='hknpPhysicsSystemData::ExtendedBodyCinfo' and ref(r,'shape')==shape_id:
                direct+=1
                if r.get('motionType')!=0 or ref(r,'massDistribution'):return 'dynamic body mass distribution requires rebuild'
            if it['type']=='hkndStaticShape' and ref(r,'physicsShape')==shape_id:return 'destruction piece caches require rebuild'
            if it['type']=='hknpCompoundShape' and any(ref(x,'shape')==shape_id for x in rd.read(ref(r.get('instances',{}),'elements'))):return 'compound AABB / BVH requires rebuild'
            if it['type']=='hknpConvexShape' and it['index']!=shape_id and any(ref(r.get('hull',{}),k)==ref(s['hull'],k) for k in SCHEMA):return 'shared hull data requires cloning'
    if not direct:return 'no direct static body owner found'
    return ''

def rebuild(raw,shape_id,vertices,faces):
    rd,s,arrays,refs=plan(raw,shape_id,vertices,faces)
    reason=dependency_reason(rd,shape_id,s)
    if reason:raise ValueError('Convex ITEM %d: %s'%(shape_id,reason))
    w=GrowingTagfile(raw)
    for k,a in arrays.items():w.relocate(refs[k],a,len(a)//SCHEMA[k][1])
    out=w.produce();r=MeshReader(out);shape=r.read(shape_id)[0];v,f=convex(r,shape)
    if len(v)!=len(vertices) or len(f)!=len(faces):raise ValueError('Hull counts did not round-trip')
    for k,a in arrays.items():
        it=r.item(refs[k]);off=it['data_offset_absolute']
        if out[off:off+len(a)]!=a:raise ValueError('Hull array round-trip failed: '+k)
    return out
