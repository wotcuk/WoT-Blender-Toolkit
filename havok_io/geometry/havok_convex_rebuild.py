"""Rebuild the six reflected hknpConvexHull arrays.

Geometry compilation, verified radius-zero mass caches and simple compact
compound BVH refitting. Destruction caches and unsupported layouts are not
modified. Native game validation is still required.
"""
import math, struct
import numpy as np
from .havok_export_geometry import hull, mass_record
from .wot_havok_scanner import all_members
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

def member(rd,item_id,key):
    it=rd.item(item_id)
    fields=[m for m in all_members(rd.types[it['type_index']],rd.types) if m['name']==key]
    if it['count']!=1 or len(fields)!=1:raise ValueError('Unrecognized native field '+key)
    return it['data_offset_absolute']+fields[0]['offset']


def bounds(vertices):
    a=np.asarray(vertices,dtype=float);return a.min(axis=0),a.max(axis=0)


def compound_plan(rd,shape_id,compound_id,old_v,new_v):
    """Verified compact, immutable, single-instance SIMD tree layout only."""
    c=rd.read(compound_id)[0];ins=c['instances'];rows=rd.read(ref(ins,'elements'))
    data=c['boundingVolumeData'];sim=data['simdTree'];ti=ref(sim,'nodes');nodes=rd.read(ti)
    if (c['isMutable'] or ref(c['properties'],'properties') or ref(c,'instanceVelocities') or
        ins['numAllocated']!=1 or ins['firstFree']!=-1 or len(rows)!=1 or
        c['convexRadius']!=0 or data['type']!=2 or not sim['isCompact'] or
        ref(data['aabbTree'],'nodes') or len(nodes)!=3):raise ValueError('Compound is not the verified single-instance layout')
    x=rows[0]
    if (ref(x,'shape')!=shape_id or x['rotation']!=[0.,0.,0.,1.] or
        any(x['translation'][k]!=0 or x['scale'][k]!=1 for k in 'xyz')):
        raise ValueError('Compound instance transform requires another refit path')
    if [n['isLeaf'] for n in nodes]!=[False,False,True] or [n['data'] for n in nodes]!=[[0,0,0,0],[2,0,0,0],[0,4294967295,4294967295,4294967295]]:
        raise ValueError('Unexpected compact SIMD tree topology')
    lo,hi=bounds(old_v);newlo,newhi=bounds(new_v)
    if not np.allclose(c['aabb']['min'][:3],lo,atol=1e-6,rtol=1e-6) or not np.allclose(c['aabb']['max'][:3],hi,atol=1e-6,rtol=1e-6):raise ValueError('Compound cached AABB does not match source shape')
    if not math.isclose(c['boundingRadius'],float(np.linalg.norm(hi-lo)/2),rel_tol=2e-5,abs_tol=1e-6):raise ValueError('Compound bounding radius convention not verified')
    it=rd.item(ti);fields={m['name']:m['offset'] for m in all_members(rd.types[it['type_index']],rd.types)}
    writes=[]
    for j,k in enumerate('xyz'):
        for prefix,old,new in [('l',lo[j],newlo[j]),('h',hi[j],newhi[j])]:
            field=prefix+k
            for ni,n in enumerate(nodes):
                vals=n[field];sentinel=1e30 if prefix=='l' else -1e30
                if any((v<sentinel if prefix=='l' else v>sentinel) for v in (vals if ni==0 else vals[1:])):raise ValueError('Unexpected active SIMD lane')
                if ni!=0:
                    if not math.isclose(vals[0],float(old),rel_tol=1e-6,abs_tol=1e-6):raise ValueError('SIMD cached bounds mismatch')
                    writes.append((it['data_offset_absolute']+ni*it['stride_bytes']+fields[field],struct.pack('<f',new),'SIMD '+field))
    aabb=member(rd,compound_id,'aabb');writes.extend([(aabb,struct.pack('<3f',*newlo),'Compound minimum'),(aabb+16,struct.pack('<3f',*newhi),'Compound maximum'),(member(rd,compound_id,'boundingRadius'),struct.pack('<f',np.linalg.norm(newhi-newlo)/2),'Compound radius')])
    return writes


def dependencies(rd,shape_id,s,old_v,old_f,new_v,new_f):
    writes=[];roots=[];direct=[];mass_id=0
    props=ref(s.get('properties',{}),'properties')
    if props:
        rows=rd.read(props)
        if len(rows)!=1:raise ValueError('Multiple convex shape properties require separate cache handling')
        mass_id=ref(rows[0],'object')
        if rd.item(mass_id)['type']!='hknpShapeMassProperties' or s['convexRadius']!=0:
            raise ValueError('Only verified radius-zero mass caches may be rebuilt')
        cache=rd.read(mass_id)[0]['compressedMassProperties']
        writes.append((member(rd,mass_id,'compressedMassProperties'),mass_record(cache,old_v,old_f,new_v,new_f),'Shape mass cache'))
    elif s['convexRadius']!=0:
        raise ValueError('Nonzero convex radius cache handling is not verified')
    for it in rd.items[1:]:
        typ=it['type'];i=it['index']
        if typ not in {'hknpPhysicsSystemData::ExtendedBodyCinfo','hkndStaticShape','hknpCompoundShape','hknpConvexShape','hknpShapeProperties::Entry'}:continue
        for r in rd.read(i):
            if typ=='hkndStaticShape' and ref(r,'physicsShape')==shape_id:raise ValueError('Destruction piece caches require rebuild')
            if typ=='hknpCompoundShape' and any(ref(x,'shape')==shape_id for x in rd.read(ref(r.get('instances',{}),'elements'))):roots.append(i)
            if typ=='hknpConvexShape' and i!=shape_id and (any(ref(r.get('hull',{}),k)==ref(s['hull'],k) for k in SCHEMA) or (props and ref(r.get('properties',{}),'properties')==props)):
                raise ValueError('Shared hull or property data requires cloning')
            if typ=='hknpShapeProperties::Entry' and i!=props and mass_id and ref(r,'object')==mass_id:raise ValueError('Shared mass property requires cloning')
            if typ=='hknpPhysicsSystemData::ExtendedBodyCinfo' and ref(r,'shape')==shape_id:direct.append(r)
    compound_owners=[]
    for root in roots:
        for it in rd.items[1:]:
            if it['type']=='hknpCompoundShape' and any(ref(x,'shape')==root for r in rd.read(it['index']) for x in rd.read(ref(r.get('instances',{}),'elements'))):raise ValueError('Nested compound requires recursive refit')
            if it['type']=='hkndStaticShape' and any(ref(r,'physicsShape')==root for r in rd.read(it['index'])):raise ValueError('Destruction compound requires rebuild')
            if it['type']=='hknpPhysicsSystemData::ExtendedBodyCinfo':compound_owners.extend(r for r in rd.read(it['index']) if ref(r,'shape')==root)
        writes.extend(compound_plan(rd,shape_id,root,old_v,new_v))
    if not direct and not compound_owners:raise ValueError('No ordinary body owner found')
    for r in direct+compound_owners:
        if ref(r,'massDistribution') or r['motionType'] not in (0,2) or (r['motionType']==2 and not mass_id):raise ValueError('Body mass distribution requires separate rebuild')
    return writes


def rebuild(raw,shape_id,vertices,faces):
    # User edit mesh may contain interior points, nonplanar or concave polygons.
    # A convex shape is compiled from its point cloud, not raw Blender faces.
    vertices,faces=hull(vertices)
    rd,s,arrays,refs=plan(raw,shape_id,vertices,faces)
    old_v,old_f=hull(convex(rd,s)[0])
    writes=dependencies(rd,shape_id,s,old_v,old_f,vertices,faces)
    w=GrowingTagfile(raw)
    for k,a in arrays.items():w.relocate(refs[k],a,len(a)//SCHEMA[k][1])
    for off,a,label in writes:w.modify(off,a,label)
    out=w.produce();r=MeshReader(out);shape=r.read(shape_id)[0];v,f=convex(r,shape)
    if len(v)!=len(vertices) or len(f)!=len(faces):raise ValueError('Hull counts did not round-trip')
    for k,a in arrays.items():
        it=r.item(refs[k]);off=it['data_offset_absolute']
        if out[off:off+len(a)]!=a:raise ValueError('Hull array round-trip failed: '+k)
    for off,a,label in writes:
        if out[off:off+len(a)]!=a:raise ValueError('Cache round-trip failed: '+label)
    return out


def dependency_reason(rd,shape_id,s):
    """Keep V4.4 importer API intact; diagnostic only, no mutation."""
    try:
        v,f=hull(convex(rd,s)[0]);dependencies(rd,shape_id,s,v,f,v,f)
        return ''
    except (ValueError,KeyError,TypeError,IndexError,OverflowError,struct.error,np.linalg.LinAlgError) as exc:
        return str(exc)
