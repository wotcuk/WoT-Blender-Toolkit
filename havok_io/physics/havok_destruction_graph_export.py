# -*- coding: utf-8 -*-
"""Native WoT 2020.2 hkndConnection adjacency-graph authoring (V5.4).

Rebuilds a fracture hierarchy's connection array and both incident linked lists.
The hkndFracturePiece table, UUIDs, bone bindings, material IDs and shape
records are preserved. Only an already-supported *flat* native hierarchy with
one root and 1..16 child pieces is accepted. NOT a new piece-table serializer.

The native connection joint data is sourced from actual matching WoT records,
with packed pivot reconstructed for changed endpoints. No generic Havok
constraint API assumptions are made, no changes to TYPE dictionaries.
"""
import math
import struct
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import GrowingTagfile
from .havok_destruction_geometry_link import _hierarchy_pieces
from .havok_destruction_compound_export import _locate_destruction_root
from .havok_editor_graph import ref
from .havok_graph_build import _fields, _copy
from .havok_export_geometry import pack_vector, unpack_vector

NO_CONNECTION=0xffffffff


def _graph_context(rd, root_index):
    piece_item, pieces, children = _hierarchy_pieces(rd, root_index)
    if not 1 <= len(children) <= 16:
        raise ValueError('Graph authoring supports 1..16 existing fracture children')
    ds_item, ri, *_ = _locate_destruction_root(rd, root_index)
    db = rd.read(ds_item)[ri]
    instances = rd.read(ref(db, 'hInstance'))
    if len(instances) != 1:
        raise ValueError('Ambiguous destruction hierarchy instance')
    hierarchies = rd.read(ref(instances[0], 'hierarchy'))
    if len(hierarchies) != 1:
        raise ValueError('Ambiguous destruction hierarchy')
    hi = hierarchies[0]
    if ref(hi, 'fracturePieces') != piece_item:
        raise ValueError('Fracture hierarchy references unexpected piece array')
    conn_item = ref(hi, 'connections')
    if not conn_item or rd.item(conn_item)['type'] != 'hkndConnection' or rd.item(conn_item)['stride_bytes'] != 112:
        raise ValueError('Native hkndConnection template is unavailable')
    if (rd.item(piece_item)['stride_bytes'] != 36 or
        _fields(rd, piece_item).get('firstConnectionId') != 20 or
        _fields(rd, conn_item).get('pieces') != 76 or
        _fields(rd, conn_item).get('next') != 88):
        raise ValueError('Unverified hknd piece / connection binary layout')
    if hi['firstFreeConnectionId']['value'] != NO_CONNECTION:
        raise ValueError('Free-list graph is unsupported')
    return piece_item, pieces, children, conn_item


def _edges_from_native(rd, piece_item, pieces, connection_item):
    conn=rd.read(connection_item)
    seen=[]
    per_node={x:[] for x in range(1,len(pieces))}
    for index, row in enumerate(conn):
        pair=tuple(v['value'] for v in row['pieces'])
        if len(pair)!=2 or pair[0] not in per_node or pair[1] not in per_node or pair[0]==pair[1]:
            raise ValueError('Native source has a connection with invalid child endpoints')
        edge=tuple(sorted(pair))
        if edge in seen:raise ValueError('Native source repeats a fracture connection')
        seen.append(edge)
        for slot,node in enumerate(pair):
            per_node[node].append(index)
    for node, row in enumerate(pieces):
        head=row['firstConnectionId']['value']
        if node == 0:
            if head != NO_CONNECTION:raise ValueError('Source root has unexpected direct connection')
            continue
        reachable=[];at=head
        while at!=NO_CONNECTION:
            if at<0 or at>=len(conn) or at in reachable:
                raise ValueError('Broken/cyclic native fracture connection list')
            r=conn[at];pair=[v['value'] for v in r['pieces']]
            if node not in pair:raise ValueError('Connection list points to nonincident edge')
            reachable.append(at)
            at=r['next'][pair.index(node)]['value']
        if sorted(reachable)!=sorted(per_node[node]):
            raise ValueError('Source fracture connections have orphaned/inconsistent indices')
    return seen


def _boxes(rd, children):
    bounds=[]
    for idx, piece in children:
        static_id=ref(piece,'shape')
        if not static_id or rd.item(static_id)['type']!='hkndStaticShape':
            raise ValueError('Child %d has no native StaticShape' % idx)
        shape_id=ref(rd.read(static_id)[0],'physicsShape')
        if not shape_id or rd.item(shape_id)['type']!='hknpConvexShape':
            raise ValueError('Child %d is not a Convex collision shape' % idx)
        convex=rd.read(shape_id)[0]
        pts=rd.read(ref(convex['hull'],'vertices'))
        points=[tuple(float(v[k]) for k in ('x','y','z')) for v in pts]
        if not points or any(not all(math.isfinite(x) for x in p) for p in points):
            raise ValueError('Child %d has invalid hull vertices' % idx)
        lo=tuple(min(p[i] for p in points) for i in range(3))
        hi=tuple(max(p[i] for p in points) for i in range(3))
        bounds.append((lo,hi))
    return bounds


def _distance(a,b):
    # Distances between two axis-aligned convex bounding boxes.
    return math.sqrt(sum(max(a[0][i]-b[1][i],b[0][i]-a[1][i],0.)**2 for i in range(3)))


def auto_edges(bounds, max_edges=32):
    """Spatially built connectivity: nearest-neighbour MST plus short contacts.

    A spanning tree prevents orphaned fragments; supplemental short links
    are bounded by graph degree (<=4) and number of edges. This heuristic is
    deterministic and editable through the explicit graph_edges override.
    """
    n=len(bounds)
    if not 1<=n<=16:raise ValueError('Expected 1..16 part boxes')
    if n==1:return []
    mid=[tuple((lo[i]+hi[i])*.5 for i in range(3)) for lo,hi in bounds]
    diag=[math.sqrt(sum((hi[k]-lo[k])**2 for k in range(3))) for lo,hi in bounds]
    scale=max(sum(diag)/n,0.001)
    candidates=[]
    for i in range(n):
        for j in range(i+1,n):
            gap=_distance(bounds[i],bounds[j])
            center=math.dist(mid[i],mid[j])
            candidates.append((gap,center,i+1,j+1))
    candidates.sort()
    parent=list(range(n+1));degree=[0]*(n+1)
    def find(k):
        while parent[k]!=k:
            parent[k]=parent[parent[k]];k=parent[k]
        return k
    edges=[];added=set()
    for gap,center,i,j in candidates:
        a,b=find(i),find(j)
        if a!=b:
            parent[a]=b
            edges.append((i,j));added.add((i,j));degree[i]+=1;degree[j]+=1
            if len(edges)==n-1:break
    # Supplement only near contacts, never make a dense complete graph.
    for gap,center,i,j in candidates:
        if len(edges)>=max_edges:break
        if (i,j) in added or degree[i]>=4 or degree[j]>=4:continue
        if gap<=max(.035,scale*.055) and center<=scale*1.5:
            edges.append((i,j));degree[i]+=1;degree[j]+=1
    return sorted(edges)


def _validate_edges(edges,n):
    if not isinstance(edges,(list,tuple)):
        raise ValueError('Graph edges must be a list of two-element child index pairs')
    if len(edges)>64:raise ValueError('Graph exceeds 64 edges')
    clean=[]
    for item in edges:
        if not isinstance(item,(list,tuple)) or len(item)!=2 or any(type(v)!=int for v in item):
            raise ValueError('Graph edges must be pairs of integer fracture IDs')
        a,b=item
        if not 1<=a<=n or not 1<=b<=n or a==b:raise ValueError('Graph edges must connect distinct children 1..%d'%n)
        pair=tuple(sorted((a,b)))
        if pair in clean:raise ValueError('Duplicate fracture graph edge: %r'%(pair,))
        clean.append(pair)
    return sorted(clean)


def _pivot(box_a,box_b):
    a0,a1=box_a;b0,b1=box_b
    # Closest point between bounding boxes, centered in overlap when present.
    p=[]
    for k in range(3):
        if a1[k]<b0[k]:p.append((a1[k]+b0[k])*.5)
        elif b1[k]<a0[k]:p.append((b1[k]+a0[k])*.5)
        else:p.append((max(a0[k],b0[k])+min(a1[k],b1[k]))*.5)
    return tuple(p)


def rebuild_graph_connections(raw,root_index=0,edges=None,mode='AUTO'):
    """Replace one native hknd connection graph without changing piece identities.

    mode AUTO: mesh proximity graph; PRESERVE: native edges; CUSTOM: supplied
    1-based pairs. Returns (new TAG0 bytes, manifest). No Blender dependency.
    """
    rd=MeshReader(raw)
    piece_item,pieces,children,conn_item=_graph_context(rd,root_index)
    old_edges=_edges_from_native(rd,piece_item,pieces,conn_item)
    boxes=_boxes(rd,children)
    mode=str(mode).upper()
    if mode=='AUTO':desired=auto_edges(boxes)
    elif mode=='PRESERVE':desired=sorted(old_edges)
    elif mode=='CUSTOM':desired=_validate_edges(edges,len(children))
    else:raise ValueError('Graph mode must be AUTO, PRESERVE or CUSTOM')
    desired=_validate_edges(desired,len(children))
    # Native donor for the joint's other reflected fields. Prefer a matching
    # original edge, then the closest original joint in physical space.
    old_data=rd.read(conn_item)
    first={idx:NO_CONNECTION for idx in range(len(pieces))}
    per_node={idx:[] for idx in range(1,len(pieces))}
    conndata=bytearray()
    centers={}
    for id1,id2 in desired:
        pivot=_pivot(boxes[id1-1],boxes[id2-1])
        exact=next((k for k,edge in enumerate(old_edges) if edge==(id1,id2)),None)
        if exact is None:
            donor_index=min(range(len(old_data)),key=lambda k:sum((float(x)-float(y))**2 for x,y in zip(unpack_vector(
                rd.b[rd.item(conn_item)['data_offset_absolute']+k*112:rd.item(conn_item)['data_offset_absolute']+k*112+8])[0],pivot))) if old_data else None
        else:donor_index=exact
        if donor_index is None:raise ValueError('Native graph needs at least one connection template')
        b=_copy(rd,conn_item,donor_index)
        # Native joint orientation/elasticity fields are stored per endpoint.
        # Retain the source's endpoint order for a matching edge: the auto
        # graph's canonical sorted order is NOT a license to swap them.
        native_pair=tuple(v['value'] for v in old_data[donor_index]['pieces']) if exact is not None else (id1,id2)
        struct.pack_into('<HH',b,76,*native_pair)
        struct.pack_into('<II',b,88,NO_CONNECTION,NO_CONNECTION)
        # Reusing a connection with changed endpoints requires its pivot to
        # match current geometry. hkPackedVector3 is an independently verified
        # 8-byte encoding; native connection stores the pivot twice.
        if mode!='PRESERVE' or exact is None:
            pv=pack_vector(pivot);b[0:8]=pv;b[8:16]=pv
        cindex=len(conndata)//112
        conndata.extend(b)
        per_node[native_pair[0]].append((cindex,0));per_node[native_pair[1]].append((cindex,1))
        centers[(id1,id2)]=[float(x) for x in pivot]
    for node,incident in per_node.items():
        if incident:first[node]=incident[0][0]
        for k,(ci,slot) in enumerate(incident):
            target=incident[k+1][0] if k+1<len(incident) else NO_CONNECTION
            struct.pack_into('<I',conndata,ci*112+88+slot*4,target)
    if mode=='PRESERVE' and sorted(old_edges)==desired:return raw, {'mode':'PRESERVE','root_index':root_index,'edges':desired,'source_edges':len(old_edges),'new_edges':len(desired),'unchanged':True}
    writer=GrowingTagfile(raw)
    if not conndata:
        # A single-piece graph can legitimately have no connections.
        writer.relocate(conn_item,b'',0)
    else:writer.relocate(conn_item,bytes(conndata),len(desired))
    it=rd.item(piece_item);f=_fields(rd,piece_item)
    for j in range(len(pieces)):
        at=it['data_offset_absolute']+j*it['stride_bytes']+f['firstConnectionId']
        writer.modify(at,struct.pack('<I',first[j]),'fracture piece %d first connection' % j)
    out=writer.produce()
    check=MeshReader(out)
    chk_pieces=check.read(piece_item)
    if len(chk_pieces)!=len(pieces) or [ref(x,'shape') for x in chk_pieces]!=[ref(x,'shape') for x in pieces]:
        raise ValueError('Graph rewrite changed Piece identity or Shape references')
    chk_edges=_edges_from_native(check,piece_item,chk_pieces,conn_item)
    if sorted(chk_edges)!=desired:raise ValueError('Graph adjacency failed native roundtrip')
    if len(check.read(conn_item))!=len(desired):raise ValueError('Connection count failed roundtrip')
    return out, {'mode':mode,'root_index':root_index,'piece_count':len(pieces),'edges':desired,
                 'old_edges':sorted(old_edges),'new_edges':len(desired),'connection_item':conn_item,
                 'piece_item':piece_item,'joint_pivots':centers,
                 'preserved':'piece identity, UUID, material, geometry and bone bindings'}
