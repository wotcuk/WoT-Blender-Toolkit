"""Fresh pure external convex sections; internal convex decoding is experimental.
No original DATA or source BVH used in the producer. Mixed triangle/convex not supported.
"""
import math, struct
from .havok_geometry_compiler import domain,require,build_simd,f32
from .havok_stage9_rebuild import build_codec4,verify_tree
from .havok_stage11_requant import build_codec5
from .havok_stage8_refit import union,topology,inside
from .havok_stage7_bvh import decode_child_aabb
from .havok_stage4_mesh import vertex_packed
from .havok_stage6_codec import pack_packed
from .havok_stage7_bvh import raw_item
from .havok_external_convex import encode_external_groups


def external_mesh(bounds, tags=None, *, groups=None, section_domains=None):
    bounds=[(list(lo),list(hi)) for lo,hi in bounds]
    n=len(bounds);require(1<=n<=65536,'External instance count')
    require(all(len(lo)==len(hi)==3 and all(math.isfinite(x) for x in lo+hi) and all(a<=b for a,b in zip(lo,hi)) for lo,hi in bounds),'Invalid external bounds')
    tags=[65535]*n if tags is None else list(tags)
    require(len(tags)==n and all(type(x)==int and 0<=x<=65535 for x in tags),'Invalid material tags')
    supplied_groups=groups
    groups=[]
    def split(ids):
        if len(ids)<=64:groups.append(ids);return
        ax=max(range(3),key=lambda a:max(bounds[i][0][a]+bounds[i][1][a] for i in ids)-min(bounds[i][0][a]+bounds[i][1][a] for i in ids))
        ids=sorted(ids,key=lambda i:(bounds[i][0][ax]+bounds[i][1][ax],i));mid=len(ids)//2;split(ids[:mid]);split(ids[mid:])
    if supplied_groups is None:split(list(range(n)))
    else:groups=[list(g) for g in supplied_groups]
    g=encode_external_groups(groups);stride=1<<max(1,(2*max(map(len,groups))-1).bit_length());runs=[];keys={};boxes=[]
    maxf=f32(3.402820018375656e38)
    for si,(sec,ids) in enumerate(zip(g['sections'],groups)):
        bb=[bounds[i] for i in ids];ds=domain([p for b in bb for p in b]) if section_domains is None else section_domains[si];boxes.append(ds);start=len(runs)
        for j,i in enumerate(ids):
            keys[si*stride+2*j]=bb[j]
            if len(runs)>start and runs[-1]['value']==tags[i]:runs[-1]['count']+=1
            else:runs.append(dict(value=tags[i],index=j,count=1))
        sec.update(firstPackedVertexIndex=0,firstDataRunIndex=start,numDataRuns=len(runs)-start,page=0,layerData=0,codecParms=[maxf]*3+[-math.inf]*3,domain=ds,nodes=build_codec4(bb,ds))
        verify_tree(sec['nodes'],bb,ds)
    root=domain([p for b in boxes for p in b]);nodes=build_codec5(boxes,root);tree=topology(nodes,5,len(boxes));todo=[(0,root)]
    while todo:
        i,parent=todo.pop();child=decode_child_aabb(nodes[5*i:5*i+3],*parent);nd=tree[i]
        if nd['children']:todo.extend((j,child) for j in nd['children'])
        else:
            k=nd['key'];require(inside(boxes[k],child,1e-6),'Root BVH clips section');g['sections'][k]['leafIndex']=i
    maxkey=max(keys);num=maxkey+1
    g.update(domain=root,nodes=nodes,packedVertices=[],sharedVertices=[],primitives=[list(w.to_bytes(4,'little')) for w in g['primitives']],primitiveDataRuns=runs,numPrimitiveKeys=n,bitsPerKey=max(1,maxkey.bit_length()),maxKeyValue=maxkey,numTriangles=0,numConvexShapes=n,triangleIsInterior=[0]*((num+31)//32),triangleIsInteriorNumBits=num,sectionKeyStride=stride,simdNodes=build_simd(keys),groups=groups)
    return g


def leaf_boxes(nodes, section_domain, count):
    tree=topology(nodes,4,count);todo=[(0,section_domain)];out={}
    while todo:
        i,parent=todo.pop();b=decode_child_aabb(nodes[4*i:4*i+3],*parent);nd=tree[i]
        if nd['children']:todo.extend((j,b) for j in nd['children'])
        else:out[nd['key']]=(i,b)
    return out


def decode_internal(reader,mesh,shape):
    """Experimental leaf-local 32-bit decoder, revised with V23 expanded corpus.
    Verified: high header byte counts 32-bit words, ceil(n/2) uint64 span;
    primitive byte 1/3 is the Codec4 leaf index. Evidence supports high-word-first uint64 packing (odd low word is unused).
    Hypothesis: 11/11/10
    quantization against leaf domain, optional high-f32 radius (0x52).
    Do not treat coordinates/radius as validated source geometry.
    """
    require(shape['numTriangles']==0 and not reader.ref(shape,'externShapes'),'Not pure internal convex')
    shared=reader.array(mesh['refs']['sharedVertices'],8); lookup=reader.array(mesh['refs']['sharedVerticesIndex'],2); pri=reader.array(mesh['refs']['primitives'],4);out=[]
    for si,s in enumerate(mesh['sections']):
        require(s['flags']==1 and s['numPackedVertices']==0,'Unsupported mixed or packed internal convex')
        raw,_=raw_item(reader,reader.ref(s,'nodes'),4);leaf=leaf_boxes(raw,(s['domain']['min'][:3],s['domain']['max'][:3]),s['numPrimitives'])
        for j,w in enumerate(pri[s['firstPrimitiveIndex']:s['firstPrimitiveIndex']+s['numPrimitives']]):
            a,b,c,d=w.to_bytes(4,'little');off=s['firstSharedVertexIndex']+a
            require(c==3 and b==d and off+1<len(lookup) and leaf[j][0]==b,'Unsupported internal primitive header/leaf')
            h,start=lookup[off:off+2];kind=h&255;n=h>>8;count=(n+1)//2
            require(kind in (0x12,0x52) and n>=3 and start+count<=len(shared),'Unsupported internal span')
            width=3 if kind==0x52 else 2;require(off+width<=len(lookup),'Internal header overflow')
            word=lookup[off+2] if width==3 else None;radius=struct.unpack('<f',struct.pack('<I',(word or 0)<<16))[0]
            lo,hi=leaf[j][1];codec=list(lo)+[(hi[k]-lo[k])/mx for k,mx in enumerate((2047,2047,1023))]
            words=[v for q in shared[start:start+count] for v in (q>>32,q&0xffffffff)][:n]
            vertices=[vertex_packed(q,codec) for q in words];margin=min(min(p[k]-lo[k],hi[k]-p[k]) for p in vertices for k in range(3))
            out.append(dict(section=si,primitive=j,lookup=off,header=h,start=start,count=count,aux_index=b,word=word,candidate_vertices=vertices,grid_domain=[list(lo),list(hi)],candidate_radius=radius,candidate_radius_check=margin+max(codec[3:])>=radius,width=width))
    require(len(out)==shape['numConvexShapes'],'Internal shape count mismatch')
    offsets=[i for e in out for i in range(e['lookup'],e['lookup']+e['width'])];spans=[i for e in out for i in range(e['start'],e['start']+e['count'])]
    require(sorted(offsets)==list(range(len(lookup))) and sorted(spans)==list(range(len(shared))),'Internal span coverage mismatch')
    return out


class InternalPrecisionError(ValueError):
    """Requested geometry cannot fit the internal vertex lattice."""


def experimental_internal_mesh(points, radii=None, tags=None, *, max_vertex_error=.001, grid_domains=None):
    """Adaptive section partition; optional decoded coordinate lattice, never raw source records."""
    import numpy as np
    points=[[tuple(f32(v) for v in p) for p in pp] for pp in points];radii=[0.]*len(points) if radii is None else list(radii)
    hints=[None]*len(points) if grid_domains is None else list(grid_domains)
    require(len(points)==len(radii)==len(hints) and math.isfinite(max_vertex_error) and max_vertex_error>0,'Invalid radii/tolerance')
    bounds=[];core_bounds=[];radius_words=[]
    for p,r in zip(points,radii):
        require(3<=len(p)<=255 and len(set(p))==len(p) and all(len(v)==3 and all(map(math.isfinite,v)) for v in p),'Internal convex: 3..255 unique finite points')
        require(np.linalg.matrix_rank(np.array(p)-p[0])>=2,'Internal convex must have at least two dimensions')
        require(math.isfinite(r) and r>=0,'Invalid convex radius');bits=int.from_bytes(struct.pack('<f',r),'little');w=(bits+0x7fff+((bits>>16)&1))>>16;rq=struct.unpack('<f',struct.pack('<I',w<<16))[0];require(math.isfinite(rq),'Internal convex radius exceeds finite encoding');radius_words.append(w)
        core_bounds.append(([min(v[k] for v in p)-max(r,rq) for k in range(3)],[max(v[k] for v in p)+max(r,rq) for k in range(3)]))
        margin=max(r,rq)+max_vertex_error
        bounds.append(([min(v[k] for v in p)-margin for k in range(3)],[max(v[k] for v in p)+margin for k in range(3)]))
    def encode(i,box):
        lo,hi=box;steps=[(hi[k]-lo[k])/mx for k,mx in enumerate((2047,2047,1023))];codec=list(lo)+steps
        if any(not math.isfinite(x) or x<0 for x in steps):return None
        words=[];err=0.
        for v in points[i]:
            indices=[int(round((v[k]-lo[k])/steps[k])) if steps[k] else 0 for k in range(3)]
            if any(not 0<=x<=mx for x,mx in zip(indices,(2047,2047,1023))):return None
            q=pack_packed(indices);words.append(q);err=max(err,math.dist(v,vertex_packed(q,codec)))
        if len(set(words))!=len(words) or err>max_vertex_error:return None
        rq=struct.unpack('<f',struct.pack('<I',radius_words[i]<<16))[0];decoded=[vertex_packed(q,codec) for q in words]
        if not inside(([min(v[k] for v in decoded)-rq for k in range(3)],[max(v[k] for v in decoded)+rq for k in range(3)]),box,1e-7):return None
        return words,err
    def singleton(i):
        hint=hints[i]
        if hint is not None:
            h=np.asarray(hint,dtype=float)
            if h.shape==(2,3) and np.isfinite(h).all() and np.all(h[1]>=h[0]):
                lo=np.asarray(h[0],dtype=np.float32);hi=np.asarray(h[1],dtype=np.float32)
                lo=np.where(lo>h[0],np.nextafter(lo,np.float32(-np.inf)),lo);hi=np.where(hi<h[1],np.nextafter(hi,np.float32(np.inf)),hi)
                ds=(lo.astype(float).tolist(),hi.astype(float).tolist())
                if inside(core_bounds[i],ds,1e-7) and encode(i,ds) is not None:return ds
        return domain(bounds[i])
    base=external_mesh(bounds,tags);groups=[];domains=[]
    def split(ids):
        ds=singleton(ids[0]) if len(ids)==1 else domain([p for i in ids for p in bounds[i]])
        raw=bytes(4) if len(ids)==1 else build_codec4([bounds[i] for i in ids],ds)
        leaves=leaf_boxes(raw,ds,len(ids))
        if all(encode(i,leaves[j][1]) is not None for j,i in enumerate(ids)):
            groups.append(ids);domains.append(ds);return
        if len(ids)==1:raise InternalPrecisionError('Internal codec precision limit: use External Convex for geometry beyond the native grid resolution')
        mid=len(ids)//2;split(ids[:mid]);split(ids[mid:])
    for ids in base['groups']:split(ids)
    tree_bounds=list(bounds)
    for ids,ds in zip(groups,domains):
        if len(ids)==1:tree_bounds[ids[0]]=ds
    g=external_mesh(tree_bounds,tags,groups=groups,section_domains=domains);g['sharedVertices']=[];g['sharedVerticesIndex']=[];g['primitives']=[];g['primitiveStoresIsFlatConvex']=0;err=0.
    for sec,ids in zip(g['sections'],groups):
        leaves=leaf_boxes(sec['nodes'],sec['domain'],len(ids));sec['firstSharedVertexIndex']=len(g['sharedVerticesIndex']);sec['firstPrimitiveIndex']=len(g['primitives'])
        for j,i in enumerate(ids):
            p=points[i];leaf,box=leaves[j];w=radius_words[i];a=len(g['sharedVerticesIndex'])-sec['firstSharedVertexIndex'];start=len(g['sharedVertices'])
            require(a<=255 and start<=65535 and leaf<=255,'Internal offset limit')
            g['sharedVerticesIndex'].extend(((len(p)<<8)|(0x52 if w else 0x12),start))
            if w:g['sharedVerticesIndex'].append(w)
            result=encode(i,box);require(result is not None,'Internal codec precision limit after section generation');words,e=result;err=max(err,e)
            if len(words)%2:words.append(0)
            g['sharedVertices'].extend((words[k]<<32)|words[k+1] for k in range(0,len(words),2));g['primitives'].append([a,leaf,3,leaf])
    require(len(g['sharedVertices'])<=65536,'Internal offset limit');g['maxVertexError']=err
    return g
