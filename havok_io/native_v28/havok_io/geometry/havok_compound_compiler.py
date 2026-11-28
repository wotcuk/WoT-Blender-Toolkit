"""Geometry-only compound acceleration data for WoT 2020.2.
Native dynamic Codec32 uses two packed integer words in AABB.w lanes.
No source allocation, offsets, tree or donor bytes used by the compiler.
"""
import math, struct
from .havok_geometry_compiler import build_simd, domain, require
from .havok_stage8_refit import union, inside


def bits_float(x): return struct.unpack('<f', struct.pack('<I',x))[0]
def float_bits(x): return struct.unpack('<I', struct.pack('<f',x))[0]

def instance_bounds(vertices, rotation=(0,0,0,1), translation=(0,0,0), scale=(1,1,1), radius=0):
    """Havok-space local vertices; quaternion xyzw, scale then rotate then translate.
    radius is local collision margin; nonuniform scale uses conservative max scale.
    """
    q=tuple(map(float,rotation));t=tuple(map(float,translation));s=tuple(map(float,scale));r=float(radius)
    require(len(q)==4 and len(t)==len(s)==3 and all(map(math.isfinite,q+t+s+(r,))) and r>=0 and all(x!=0 for x in s),'Invalid instance transform')
    require(abs(sum(x*x for x in q)-1)<1e-5,'Unit quaternion required')
    x,y,z,w=q; R=((1-2*(y*y+z*z),2*(x*y-z*w),2*(x*z+y*w)),(2*(x*y+z*w),1-2*(x*x+z*z),2*(y*z-x*w)),(2*(x*z-y*w),2*(y*z+x*w),1-2*(x*x+y*y)))
    points=[]
    for p in vertices:
        require(len(p)==3 and all(map(math.isfinite,p)),'Invalid vertex')
        points.append(tuple(sum(R[i][j]*s[j]*p[j] for j in range(3))+t[i] for i in range(3)))
    require(bool(points),'Empty shape'); margin=r*max(map(abs,s))
    lo=[min(p[i] for p in points)-margin for i in range(3)]; hi=[max(p[i] for p in points)+margin for i in range(3)]
    return domain([lo,hi])


def empty_simd():
    return build_simd({0:([0,0,0],[1,1,1])})[0]


def build_dynamic(boxes):
    """Balanced binary tree. index 0 null, 1 root, final slot free.
    Codec32 parent word = 0x3f000000 | parent; low half of max.w = child0,
    upper half = child1 or instance ID if low half is zero.
    16383 instances chosen as conservative limit to keep packed words finite.
    """
    n=len(boxes);require(1<=n<=16383,'Dynamic tree: 1..16383 instances (conservative encoding limit)')
    nodes=[{'min':[0.]*4,'max':[0.]*4}];leaves={}
    def emit(ids,parent):
        i=len(nodes); b=union([boxes[k] for k in ids]);row={'min':list(b[0])+[bits_float(0x3f000000|parent)],'max':list(b[1])+[0.]};nodes.append(row)
        if len(ids)==1:
            k=ids[0];leaves[k]=i;row['max'][3]=bits_float(k<<16)
        else:
            axis=max(range(3),key=lambda a:max((boxes[k][0][a]+boxes[k][1][a])*.5 for k in ids)-min((boxes[k][0][a]+boxes[k][1][a])*.5 for k in ids))
            ids=sorted(ids,key=lambda k:((boxes[k][0][axis]+boxes[k][1][axis])*.5,k));mid=len(ids)//2
            l=emit(ids[:mid],i);r=emit(ids[mid:],i);row['max'][3]=bits_float(l|(r<<16))
        return i
    root=emit(list(range(n)),0);free=len(nodes);nodes.append({'min':[0.]*4,'max':[0.]*4})
    return dict(nodes=nodes,root=root,firstFree=free,numLeaves=n,path=0),leaves


def read_dynamic(tree, leaf_indices, boxes=None, eps=1e-6):
    """Independent traversal and validation, including native packed link words."""
    nodes=tree['nodes'];n=tree['numLeaves'];root=tree['root'];seen=set();keys={};stack=[(root,0,None)];
    while stack:
        i,parent,b=stack.pop();require(0<i<len(nodes) and i not in seen,'Invalid/cyclic dynamic link');seen.add(i);row=nodes[i];lo,hi=row['min'],row['max'];bb=(lo[:3],hi[:3]);require(all(math.isfinite(x) for x in lo[:3]+hi[:3]) and all(a<=b for a,b in zip(*bb)),'Invalid AABB')
        if b is not None:require(inside(bb,b,eps),'Child outside parent')
        require(float_bits(lo[3])==0x3f000000|parent,'Invalid parent link')
        word=float_bits(hi[3]);l=word&65535;r=word>>16
        if l:require(r>0,'Missing right child');stack.extend([(r,i,bb),(l,i,bb)])
        else:
            require(r not in keys and 0<=r<len(leaf_indices) and leaf_indices[r]==i,'Invalid leaf mapping');keys[r]=i
            if boxes is not None:require(inside(boxes[r],bb,eps),'Leaf clips instance')
    require(len(keys)==n and len(seen)==2*n-1,'Wrong dynamic tree size');return keys


def read_compact(nodes, leaf_indices, boxes=None, eps=1e-6):
    seen=set();keys={};stack=[(1,None)]
    while stack:
        i,parent=stack.pop();require(0<i<len(nodes) and i not in seen,'Invalid/cyclic compact link');seen.add(i);node=nodes[i];children=[]
        for j,k in enumerate(node['data']):
            b=([node['l'+a][j] for a in 'xyz'],[node['h'+a][j] for a in 'xyz'])
            if any(a>c for a,c in zip(*b)):continue
            if parent is not None:require(inside(b,parent,eps),'Child outside parent')
            if node['isLeaf']:
                require(0<=k<len(leaf_indices) and k not in keys and leaf_indices[k] in (65535,len(keys)),'Invalid compact leaf mapping');keys[k]=len(keys)
                if boxes is not None:require(inside(boxes[k],b,eps),'Leaf clips instance')
            else:children.append((k,b))
        stack.extend(reversed(children))
    require(seen==set(range(1,len(nodes))),'Unreachable compact nodes');return keys


def compile_compound(bounds, *, dynamic=False, track_leaf_indices=True):
    """Input bounds from transformed collision geometry. Generate either native tree.
    Only dense active instance arrays; free instance slots and velocity metadata handled separately.
    """
    boxes=[]
    for lo,hi in bounds:
        require(len(lo)==len(hi)==3 and all(math.isfinite(x) for x in tuple(lo)+tuple(hi)) and all(a<=b for a,b in zip(lo,hi)),'Invalid instance bounds');boxes.append(domain([lo,hi]))
    n=len(boxes);require(1<=n<=65535,'Compound instance limit')
    if dynamic:
        tree,leaves=build_dynamic(boxes);simd=[empty_simd(),empty_simd()];read_dynamic(tree,leaves,boxes);typ=1
    else:
        simd=build_simd(dict(enumerate(boxes)));tree=dict(nodes=[],root=0,firstFree=0,numLeaves=0,path=0);leaves=read_compact(simd,[65535]*n,boxes);typ=2
        if not track_leaf_indices:leaves={i:65535 for i in range(n)}
        read_compact(simd,leaves,boxes)
    aabb=union(boxes);radius=math.sqrt(sum(max(abs(a),abs(b))**2 for a,b in zip(*aabb)))
    return dict(aabb=aabb,boundingRadius=radius,instanceLeafIndices=[leaves[i] for i in range(n)],aabbTree=tree,simdTree={'nodes':simd,'isCompact':not dynamic},type=typ,instanceKeyBits=n.bit_length(),instanceCount=n)
