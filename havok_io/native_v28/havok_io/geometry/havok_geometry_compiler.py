"""Experimental geometry-only compressed mesh compiler for WoT 2020.2.
No bpy, original DATA, ITEM or donor mesh. Produces typed field values and
calculated caches; native shape/world integration and game validation separate.
Input vertices in Havok local coordinates, triangles or quads (native diagonal 0–2).
"""
import math
import struct
from collections import Counter
from .havok_stage6_codec import pack_packed, pack_shared
from .havok_stage4_mesh import vertex_packed, vertex_shared
from .havok_stage8_refit import points_box, union, topology, inside
from .havok_stage9_rebuild import build_codec4, verify_tree
from .havok_stage11_requant import build_codec5
from .havok_stage7_bvh import decode_child_aabb


def f32(v):
    return struct.unpack('<f',struct.pack('<f',float(v)))[0]


def require(ok,msg):
    if not ok: raise ValueError(msg)


def domain(points, fraction=1e-5):
    lo,hi=points_box(points)
    # Pad beyond float32 rounding even for a constant coordinate.
    for k in range(3):
        pad=max(1e-6,(hi[k]-lo[k])*fraction,max(abs(lo[k]),abs(hi[k]))*2e-7)
        lo[k]=f32(lo[k]-pad);hi[k]=f32(hi[k]+pad)
        require(math.isfinite(lo[k]) and math.isfinite(hi[k]) and lo[k]<hi[k], 'Invalid float32 domain')
    return lo,hi


def nondegenerate(a,b,c):
    u=[b[k]-a[k] for k in range(3)];v=[c[k]-a[k] for k in range(3)]
    cross=[u[1]*v[2]-u[2]*v[1],u[2]*v[0]-u[0]*v[2],u[0]*v[1]-u[1]*v[0]]
    return sum(x*x for x in cross)>0



def build_simd(primitive_boxes):
    """Generate compact four-lane SIMD tree. Node 0 sentinel, root node 1.
    Leaf payload is the first triangle key of a primitive (quad occupies two).
    Empty branch lanes have index 0, empty leaf lanes 0xffffffff.
    The source corpus validates topology/key convention, not game execution.
    """
    require(bool(primitive_boxes),'Empty SIMD tree')
    empty=f32(3.402820018375656e38)
    def blank(leaf):
        return {**{a:[empty if a[0]=='l' else -empty]*4 for a in ('lx','hx','ly','hy','lz','hz')},'data':[0xffffffff if leaf else 0]*4,'isLeaf':bool(leaf)}
    def lane(node,j,key,box):
        node['data'][j]=key
        for k,ax in enumerate('xyz'):
            node['l'+ax][j]=box[0][k];node['h'+ax][j]=box[1][k]
    nodes=[blank(False)]
    # All leaf bounds rounded conservatively to float32 before unions.
    boxes={k:domain([b[0],b[1]]) for k,b in primitive_boxes.items()}
    def emit(keys,force_internal=False):
        i=len(nodes);leaf=len(keys)<=4 and not force_internal;node=blank(leaf);nodes.append(node)
        if leaf:
            for j,k in enumerate(keys):lane(node,j,k,boxes[k])
        else:
            axis=max(range(3),key=lambda a:max((boxes[k][0][a]+boxes[k][1][a])*.5 for k in keys)-min((boxes[k][0][a]+boxes[k][1][a])*.5 for k in keys))
            keys=sorted(keys,key=lambda k:((boxes[k][0][axis]+boxes[k][1][axis])*.5,k))
            count=min(4,max(1,math.ceil(len(keys)/4)))
            for j in range(count):
                sub=keys[j*len(keys)//count:(j+1)*len(keys)//count];require(sub,'Empty SIMD branch')
                child=emit(sub);lane(node,j,child,union([boxes[k] for k in sub]))
        return i
    require(emit(sorted(boxes),True)==1,'SIMD root index')
    return nodes

def compile_mesh(vertices,faces,*,tags=None,interior=None,max_primitives=128,max_vertex_error=0.001,allow_degenerate=False):
    """Fresh packed/shared quantization, section partition, material runs,
    triangle-key bitmap, Codec4 + Codec5. Interior flags per face (one per triangle).
    Explicit failure on degenerate geometry/limits, no silent dropping.
    """
    require(type(max_primitives)==int and 1<=max_primitives<=128,'max_primitives must be 1..128')
    require(math.isfinite(max_vertex_error) and max_vertex_error>0,'max_vertex_error must be positive')
    vertices=[tuple(f32(x) for x in p) for p in vertices];faces=[tuple(f) for f in faces]
    require(vertices and faces and all(len(p)==3 and all(map(math.isfinite,p)) for p in vertices),'Invalid or empty geometry')
    require(all(len(f) in (3,4) and all(type(i)==int and 0<=i<len(vertices) for i in f) for f in faces),'Only indexed triangles/quads supported')
    tags=list(tags) if tags is not None else [65535]*len(faces)
    interior=list(interior) if interior is not None else [[0]*(len(f)-2) for f in faces]
    require(len(tags)==len(interior)==len(faces),'Per-face metadata length mismatch')
    require(all(type(t)==int and 0<=t<=65535 for t in tags),'Shape tags must be uint16')
    require(all(len(b)==len(f)-2 and all(x in (0,1) for x in b) for b,f in zip(interior,faces)),'Invalid interior flags')
    # Weld exact duplicate coordinates for shared section boundaries only.
    unique=[];lookup={};remap={}
    for i,p in enumerate(vertices):
        if p not in lookup:lookup[p]=len(unique);unique.append(p)
        remap[i]=lookup[p]
    # Native WoT also uses a four-slot quad to store opposite-winding
    # triangles: its second and fourth vertices can have identical coordinates,
    # but must remain different indices or the primitive becomes a triangle
    # after decoding. Preserve that narrow valid case during exact welding.
    welded=[]
    for f in faces:
        row=[remap[i] for i in f]
        if len(set(row))!=len(row):
            require(len(f)==4 and len(set(f))==4 and row[1]==row[3] and len(set(row))==3,
                    'Degenerate input face')
            row[3]=len(unique);unique.append(unique[row[1]])
        welded.append(tuple(row))
    vertices=unique;faces=welded
    def face_valid(f,coords):
        return [nondegenerate(*(coords[i] for i in f[:3]))]+([nondegenerate(*(coords[i] for i in (f[0],f[2],f[3])))] if len(f)==4 else [])
    valid_input=[face_valid(f,vertices) for f in faces]
    for f,ok in zip(faces,valid_input):
        require(len(set(f))==len(f) and (allow_degenerate or all(ok)), 'Degenerate input face')
    # Deterministic spatial partition, with an independent native uint8 vertex limit.
    groups=[];centers=[tuple(sum(vertices[i][k] for i in f)/len(f) for k in range(3)) for f in faces]
    def split(ids):
        used={i for j in ids for i in faces[j]}
        if len(ids)<=max_primitives and len(used)<=255:
            groups.append(ids);return
        axis=max(range(3),key=lambda k:max(centers[j][k] for j in ids)-min(centers[j][k] for j in ids))
        ids=sorted(ids,key=lambda j:(centers[j][axis],j));mid=len(ids)//2
        split(ids[:mid]);split(ids[mid:])
    split(list(range(len(faces))))
    require(len(groups)<=32767,'Codec5 section limit')
    usage=Counter(i for g in groups for i in {v for j in g for v in faces[j]})
    root_domain=domain([vertices[i] for i in usage],0.002);shared_ids=sorted(i for i,c in usage.items() if c>1)
    require(len(shared_ids)<=65536,'Shared vertex lookup exceeds uint16')
    shared_map={i:j for j,i in enumerate(shared_ids)};shared=[]
    def shared_word(i):
        p=vertices[i];return pack_shared([int(round((p[k]-root_domain[0][k])/(root_domain[1][k]-root_domain[0][k])*mx)) for k,mx in enumerate((2097151,2097151,4194303))])
    shared=[shared_word(i) for i in shared_ids]
    packed=[];shared_lookup=[];primitives=[];runs=[];sections=[];key_info=[];primitive_boxes={};max_error=0.
    # Section key field uses a fixed number of low bits, two per primitive.
    key_stride=1<<max(1,(2*max(map(len,groups))-1).bit_length())
    for si,g in enumerate(groups):
        used=sorted({i for j in g for i in faces[j]});local_p=[i for i in used if i not in shared_map];local_s=[i for i in used if i in shared_map]
        def quantize(pids,sids):
            if pids:
                lo,hi=domain([vertices[i] for i in pids]);sc=[f32((hi[k]-lo[k])/mx) for k,mx in enumerate((2047,2047,1023))];codec=lo+sc
                words=[pack_packed([int(round((vertices[i][k]-lo[k])/sc[k])) for k in range(3)]) for i in pids]
            else:codec=[0.,0.,0.,1.,1.,1.];words=[]
            coords={i:vertex_packed(w,codec) for i,w in zip(pids,words)}
            coords.update({i:vertex_shared(shared[shared_map[i]],*root_domain) for i in sids})
            return codec,words,coords
        codec,words,coords=quantize(local_p,local_s)
        # Upgrade insufficiently precise packed slots to shared encoding.
        # This also avoids large errors for meshes with a wide section domain.
        while True:
            promote=[i for i in local_p if math.dist(vertices[i],coords[i])>max_vertex_error]
            if not promote:break
            for i in promote:
                require(len(shared)<65536,'Shared vertex lookup exceeds uint16')
                shared_map[i]=len(shared);shared.append(shared_word(i))
            moved=set(promote);local_p=[i for i in local_p if i not in moved];local_s=sorted(local_s+promote)
            codec,words,coords=quantize(local_p,local_s)
        def valid():
            return all(all(not was or now for was,now in zip(valid_input[j],face_valid(faces[j],coords))) for j in g)
        # Promote this section to high-precision shared encoding if low-precision
        # quantization collapses a triangle. Existing shared positions never change.
        if not valid():
            for i in local_p:
                require(len(shared)<65536,'Shared vertex lookup exceeds uint16')
                shared_map[i]=len(shared);shared.append(shared_word(i))
            local_p=[];local_s=used;codec,words,coords=quantize(local_p,local_s)
            require(valid(),'Triangle collapses even in shared quantization')
        section_error=max(math.dist(vertices[i],coords[i]) for i in used)
        require(section_error<=max_vertex_error,'Quantization precision exceeds requested tolerance')
        max_error=max(max_error,section_error)
        local={i:k for k,i in enumerate(local_p+local_s)};boxes=[];start_run=len(runs)
        sec={'firstPackedVertexIndex':len(packed),'firstSharedVertexIndex':len(shared_lookup),'firstPrimitiveIndex':len(primitives),'firstDataRunIndex':start_run,'numPackedVertices':len(local_p),'numPrimitives':len(g),'page':0,'layerData':0,'flags':0,'codecParms':codec}
        packed.extend(words);shared_lookup.extend(shared_map[i] for i in local_s)
        for j,fi in enumerate(g):
            face=faces[fi];row=[local[i] for i in face];row=row if len(row)==4 else row+[row[-1]]
            primitives.append(row);boxes.append(points_box([coords[i] for i in face]));primitive_boxes[si*key_stride+2*j]=boxes[-1]
            if len(runs)>start_run and runs[-1]['value']==tags[fi]:runs[-1]['count']+=1
            else:runs.append({'value':tags[fi],'index':j,'count':1})
            for ti,flag in enumerate(interior[fi]):key_info.append((si*key_stride+2*j+ti,int(flag),fi,ti))
        sec['numDataRuns']=len(runs)-start_run;sec['domain']=domain(list(coords.values()))
        # Section bounds can extend past the initial root pad; final root must
        # also contain section domains. Shared quantization uses root domain,
        # so instead clamp section bounds to root, which already encloses coords.
        sec['domain']=([max(sec['domain'][0][k],root_domain[0][k]) for k in range(3)],[min(sec['domain'][1][k],root_domain[1][k]) for k in range(3)])
        require(inside(union(boxes),sec['domain'],0),'Quantized geometry outside root domain')
        sec['nodes']=build_codec4(boxes,sec['domain']);verify_tree(sec['nodes'],boxes,sec['domain']);sections.append(sec)
    boxes=[s['domain'] for s in sections];nodes=build_codec5(boxes,root_domain)
    todo=[(0,root_domain)];tree=topology(nodes,5,len(sections))
    while todo:
        i,parent=todo.pop();child=decode_child_aabb(nodes[5*i:5*i+3],*parent);n=tree[i]
        if n['children']:todo.extend((j,child) for j in n['children'])
        else:
            k=n['key'];require(inside(boxes[k],child,1e-6),'Root BVH clipping');sections[k]['leafIndex']=i
    max_key=max(k for k,_,_,_ in key_info);num_bits=max_key+1;bits=max(1,max_key.bit_length())
    words=[0]*((num_bits+31)//32)
    for k,v,_,_ in key_info:
        if v:words[k//32]|=1<<(k%32)
    return {'domain':root_domain,'nodes':nodes,'sections':sections,'packedVertices':packed,'sharedVertices':shared,'sharedVerticesIndex':shared_lookup,'primitives':primitives,'primitiveDataRuns':runs,'numPrimitiveKeys':len(key_info),'bitsPerKey':bits,'maxKeyValue':max_key,'numTriangles':len(key_info),'triangleIsInterior':words,'triangleIsInteriorNumBits':num_bits,'faceKeys':key_info,'maxVertexError':max_error,'sectionKeyStride':key_stride,'simdNodes':build_simd(primitive_boxes)}
