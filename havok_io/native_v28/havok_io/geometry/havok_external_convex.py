"""WoT compressed-mesh flags=1 external-convex primitive index codec.
This is the external instance lookup only, not the internal convex vertex codec.
"""

def decode_external(reader,mesh,shape):
    """Return section/primitive -> externShapes element, verified on reference corpus."""
    ex=reader.ref(shape,'externShapes');items=reader.read(ex) if ex else []
    if not items or shape['numTriangles']!=0 or shape['numConvexShapes']!=len(items):raise ValueError('Not pure external-convex mesh')
    words=reader.array(mesh['refs']['primitives'],4);lookup=reader.array(mesh['refs']['sharedVerticesIndex'],2);out=[]
    for si,s in enumerate(mesh['sections']):
        if s['flags']!=1:raise ValueError('Mixed section mode not supported')
        for j,w in enumerate(words[s['firstPrimitiveIndex']:s['firstPrimitiveIndex']+s['numPrimitives']]):
            a,b,c,d=w.to_bytes(4,'little');off=s['firstSharedVertexIndex']+a;v=lookup[off:off+4]
            if a!=b or a!=d or c!=4 or a%4 or len(v)!=4 or v[0]!=146 or v[1]!=0 or v[3]!=0 or v[2]>=len(items):raise ValueError('Unrecognized external-convex primitive')
            out.append((si,j,v[2]))
    if sorted(k for _,_,k in out)!=list(range(len(items))):raise ValueError('External instance coverage mismatch')
    return out


def encode_external_groups(groups):
    """Fresh primitive/lookup arrays from dense external instance IDs.
    Groups chosen by geometry compiler; max 64 per section from u8 offsets.
    No original arrays retained. Does not generate the bounds/BVH yet.
    """
    groups=[list(x) for x in groups];flat=[k for g in groups for k in g]
    if not groups or sorted(flat)!=list(range(len(flat))) or len(flat)>65536:raise ValueError('Dense unique uint16 external instance IDs required')
    pri=[];lookup=[];sections=[]
    for g in groups:
        if not 1<=len(g)<=64:raise ValueError('External section must have 1..64 primitives')
        sections.append(dict(flags=1,firstSharedVertexIndex=len(lookup),firstPrimitiveIndex=len(pri),numPrimitives=len(g),numPackedVertices=0))
        for j,k in enumerate(g):
            a=4*j;pri.append(a|(a<<8)|(4<<16)|(a<<24));lookup.extend((146,0,k,0))
    return dict(primitives=pri,sharedVerticesIndex=lookup,sections=sections)
