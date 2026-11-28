"""Independent structural/geometry checks for the experimental internal convex codec.
The decoded coordinates are a hypothesis, not an independently known source mesh.
"""
import math
from .havok_convex_sections import decode_internal,leaf_boxes
from .havok_stage7_bvh import raw_item,decode_child_aabb
from .havok_stage8_refit import topology,inside,points_box
from .havok_geometry_compiler import require


def simd_boxes(nodes):
    require(len(nodes)>=2 and not nodes[0]['isLeaf'] and nodes[0]['data']==[0]*4,'Invalid SIMD sentinel')
    seen=set();leaves={};todo=[(1,None)]
    while todo:
        i,parent=todo.pop();require(0<i<len(nodes) and i not in seen,'Invalid SIMD child');seen.add(i);n=nodes[i]
        for j,key in enumerate(n['data']):
            box=([n['l'+a][j] for a in 'xyz'],[n['h'+a][j] for a in 'xyz'])
            require(all(math.isfinite(v) for side in box for v in side),'Nonfinite SIMD bounds')
            if any(a>b for a,b in zip(*box)):
                require(key==(0xffffffff if n['isLeaf'] else 0),'Invalid empty SIMD lane');continue
            if parent is not None:require(inside(box,parent,1e-6),'SIMD child outside parent')
            if n['isLeaf']:
                require(key not in leaves,'Duplicate SIMD key');leaves[key]=box
            else:todo.append((key,box))
    require(seen==set(range(1,len(nodes))),'Unreachable SIMD node')
    return leaves


def overflow(box,outer):
    return max(0.,*(outer[0][k]-box[0][k] for k in range(3)),*(box[1][k]-outer[1][k] for k in range(3)))


def audit_internal(reader,mesh,shape,*,strict=False,expected=None,tolerance=.001):
    """Check native key/tree/span coverage and candidate geometry bounds. If expected
    is supplied, map (section,primitive) to (authored points, radius, tag)."""
    es=decode_internal(reader,mesh,shape);d=reader.read(mesh['data_item'])[mesh['element']];tr=mesh['tree'];ss=mesh['sections'];require(d['hasSimdTree'] and d['simdTree']['isCompact'],'Missing compact SIMD')
    sb=simd_boxes(reader.read(reader.ref(d['simdTree'],'nodes')))
    stride=1<<max(1,(2*max(s['numPrimitives'] for s in ss)-1).bit_length())
    keymap={(e['section'],e['primitive']):e['section']*stride+2*e['primitive'] for e in es};require(set(keymap.values())==set(sb),'Internal SIMD key coverage')
    require(tr['numPrimitiveKeys']==len(es) and tr['maxKeyValue']==max(sb),'Internal key count mismatch')
    domain=lambda s:(s['domain']['min'][:3],s['domain']['max'][:3]);root=domain(tr);raw,_=raw_item(reader,reader.ref(tr,'nodes'),5);tree=topology(raw,5,len(ss));todo=[(0,root)]
    while todo:
        i,parent=todo.pop();b=decode_child_aabb(raw[5*i:5*i+3],*parent);n=tree[i]
        if n['children']:todo.extend((j,b) for j in n['children'])
        else:
            s=ss[n['key']];require(s['leafIndex']==i and inside(domain(s),b,1e-6),'Codec5 section mismatch')
    leaves={};tags={};runs=reader.read(reader.ref(tr,'primitiveDataRuns'))
    for si,s in enumerate(ss):
        raw,_=raw_item(reader,reader.ref(s,'nodes'),4)
        leaves[si]=leaf_boxes(raw,domain(s),s['numPrimitives']);start=s['firstDataRunIndex'];end=start+s['numDataRuns'];require(end<=len(runs),'Run range invalid');local={}
        for a in runs[start:end]:
            for j in range(a['index'],a['index']+a['count']):
                require(j not in local,'Overlapping tags');local[j]=a['value']
        require(set(local)==set(range(s['numPrimitives'])),'Incomplete tag coverage');tags[si]=local
    out=[]
    for e in es:
        ij=(e['section'],e['primitive']);b=leaves[ij[0]][ij[1]][1];sim=sb[keymap[ij]];p=e['candidate_vertices'];r=e['candidate_radius'];require(math.isfinite(r) and r>=0,'Invalid candidate radius');core=points_box(p);expanded=([v-r for v in core[0]],[v+r for v in core[1]])
        row=dict(section=ij[0],primitive=ij[1],vertices=len(p),candidate_radius=r,codec4_core_overflow=overflow(core,b),simd_core_overflow=overflow(core,sim),codec4_radius_overflow=overflow(expanded,b),simd_radius_overflow=overflow(expanded,sim))
        if expected is not None:
            pp,rr,tag=expected[ij];require(len(pp)==len(p),'Vertex count mismatch');row['vertex_error']=max(math.dist(a,b) for a,b in zip(pp,p));row['radius_error']=abs(r-rr);require(row['vertex_error']<=tolerance and row['radius_error']<=tolerance,'Internal quantization error');require(tags[ij[0]][ij[1]]==tag,'Internal tag mismatch');orig=points_box(pp);ob=([v-rr for v in orig[0]],[v+rr for v in orig[1]]);require(inside(ob,b,1e-6) and inside(ob,sim,1e-6),'Authored geometry clips BVH')
        if strict:require(max(row[k] for k in ('codec4_core_overflow','simd_core_overflow','codec4_radius_overflow','simd_radius_overflow'))<=1e-6,'Candidate geometry clips BVH')
        out.append(row)
    if expected is not None:require(set(expected)==set(keymap),'Missing authored convex')
    return out
