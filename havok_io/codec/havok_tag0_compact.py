# SPDX-License-Identifier: MIT
"""Reflection-guided TAG0 DATA/ITEM compactor (known 2020.2 schema).
No bpy dependency. Reachability-based remapping preserves all native ITEM references.
"""
import struct
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import GrowingTagfile,hdr
from .wot_havok_scanner import all_members
from .havok_editor_graph import ref

def reference_sites(type_info,types,offset=0,depth=0):
    """All u32 ITEM-reference locations described by the full TYPE dictionary."""
    if depth>15:raise ValueError('TYPE recursive nesting unexpectedly deep')
    fmt=type_info.get('resolved_format',0)
    kind=fmt&31; size=type_info.get('resolved_size')
    if not isinstance(size,int) or size<1:raise ValueError('Missing TYPE size')
    if kind in (3,6) or (kind==8 and not(fmt&0x20)):
        if size!=4:raise ValueError('Unexpected item-ref size')
        return [offset]
    if kind in (8,9) and (kind==9 or fmt&0x20):
        subtype=type_info.get('subtype')
        if subtype is None:subtype=type_info.get('resolved_subtype')
        # WOT TST1 resolves subtype by walking type parents.
        if subtype is None:
            cur=type_info;seen=set()
            while cur is not None and cur['index'] not in seen:
                seen.add(cur['index'])
                if 'subtype' in cur:subtype=cur['subtype'];break
                p=cur.get('parent',0);cur=types[p] if 0<p<len(types) else None
        n=fmt>>8
        if subtype is None or n==0:return []
        if not 0<subtype<len(types):raise ValueError('Array subtype missing')
        t=types[subtype];st=t['resolved_size']
        if not isinstance(st,int) or st<=0 or n*st>size:raise ValueError('Invalid reflected inline array')
        return [site for i in range(n) for site in reference_sites(t,types,offset+i*st,depth+1)]
    if kind==7:
        result=[]
        for m in all_members(type_info,types):
            i=m['type_index'];r=m['offset']
            if i<=0:continue
            ty=types[i];s=ty.get('resolved_size')
            if not isinstance(s,int) or s<=0 or r<0 or r+s>size:
                raise ValueError('Invalid reflected class field %s.%s'%(type_info['name'],m['name']))
            result.extend(reference_sites(ty,types,offset+r,depth+1))
        if len(set(result))!=len(result):
            raise ValueError('Overlapping pointer fields in %s'%type_info['name'])
        return sorted(result)
    return []


def all_item_references(rd):
    site_cache={}
    mapping={}
    errors=[]
    for it in rd.items[1:]:
        if it['count']==0:continue
        t=rd.types[it['type_index']]
        if it['type_index'] not in site_cache:
            site_cache[it['type_index']]=reference_sites(t,rd.types)
        sites=site_cache[it['type_index']]
        if sites and max(sites)+4>it['stride_bytes']:raise ValueError('TYPE pointer offset too high')
        per=[]
        for i in range(it['count']):
            base=it['data_offset_absolute']+it['stride_bytes']*i
            for off in sites:
                val=struct.unpack_from('<I',rd.b,base+off)[0]
                if val>=len(rd.items):errors.append((it['index'],i,off,val))
                elif val:per.append((i,off,val))
        mapping[it['index']]=per
    if errors:raise ValueError('Pointer values exceed native ITEM table: %s'%errors[:10])
    return mapping,site_cache


def repack(original, expected_parts=None, physics_only=False):
    rd=MeshReader(original)
    refs,ptrs=all_item_references(rd)
    # Reachability from native hkRootLevelContainer, not all historical items.
    q=[1];seen={1}
    for idx in q:
        for _,_,v in refs.get(idx,[]):
            if v not in seen:seen.add(v);q.append(v)
    if not seen or max(seen)>=len(rd.items):raise ValueError('Invalid reachable ITEM closure')
    # Stable ITEM numbers with root 1, preserves the traversal order from parent.
    order=[1]+sorted(seen-{1})
    forward={old:i+1 for i,old in enumerate(order)}
    data=bytearray()
    newrecords=[(0,0,0)]
    oldsizes={}
    for old in order:
        it=rd.item(old)
        size=it['count']*it['stride_bytes']
        source=bytearray(original[it['data_offset_absolute']:it['data_offset_absolute']+size])
        if len(source)!=size:raise ValueError('Missing ITEM data')
        pointer_offsets=ptrs.get(it['type_index'])
        if pointer_offsets is None:
            pointer_offsets=reference_sites(rd.types[it['type_index']],rd.types)
        for element in range(it['count']):
            for site in pointer_offsets:
                at=element*it['stride_bytes']+site
                target=struct.unpack_from('<I',source,at)[0]
                if target:
                    if target not in forward:raise ValueError('A reachable ITEM refers to orphan %d'%target)
                    struct.pack_into('<I',source,at,forward[target])
        pos=(len(data)+15)&~15
        data.extend(b'\0'*(pos-len(data)))
        data.extend(source)
        newrecords.append(((it['flags']<<24)|it['type_index'],pos,it['count']))
        oldsizes[old]=size
    sec=rd.sections
    src=original
    top=sorted((x for x in sec.values() if x['level']==1),key=lambda x:x['header_offset'])
    assert [x['tag'] for x in top]==['SDKV','DATA','TYPE','INDX']
    idxchunk=bytearray(b''.join(struct.pack('<III',*r) for r in newrecords))
    idx_orig=src[sec['INDX']['header_offset']:sec['INDX']['end_offset']]
    item_orig=src[sec['ITEM']['header_offset']:sec['ITEM']['end_offset']]
    new_item=hdr(item_orig,bytes(idxchunk))
    new_index=hdr(idx_orig,new_item)
    pieces=[]
    for child in top:
        tag=child['tag']
        o=src[child['header_offset']:child['end_offset']]
        if tag=='DATA':pieces.append(hdr(o,bytes(data)))
        elif tag=='INDX':pieces.append(new_index)
        else:pieces.append(o)
    res=hdr(src[:8],b''.join(pieces))
    checked=MeshReader(res)
    if len(checked.items)!=len(order)+1:raise ValueError('Wrong rebuilt ITEM length')
    if len(checked.read(1))!=1:raise ValueError('Root missing')
    refs2,_=all_item_references(checked)
    for old,new in forward.items():
        org=rd.item(old);dst=checked.item(new)
        if (org['type_index'],org['count'],org['flags'])!=(dst['type_index'],dst['count'],dst['flags']):
            raise ValueError('ITEM remap mismatch')
        exp=[(i,off,forward[v]) for i,off,v in refs.get(old,[])]
        actual=refs2.get(new,[])
        if exp!=actual:raise ValueError('ITEM reference contents failed roundtrip %d'%old)
    # Verify we didn't introduce multiple roots or stale physics bodies.
    rootrow=checked.read(1)[0]
    handles=ref(checked.read(ref(checked.read(ref(rootrow,'namedVariants'))[0],'variant'))[0],'resourceHandles')
    if physics_only:
        handle_rows=checked.read(handles)
        if len(handle_rows)!=3:
            raise ValueError('Static-only TAG0 needs exactly three resource handles')
        payloads=[]
        for handle_ref in handle_rows:
            handle=checked.read(handle_ref['item_ref'])[0]
            payloads.append(ref(handle,'variant'))
        resource_types=[checked.item(v)['type'] for v in payloads]
        if resource_types!=['hknpPhysicsSystemData','HKBodyFlagsData','hknpPhysicsSystemData']:
            raise ValueError('Static-only resource handle types mismatch: '+repr(resource_types))
        if any(it['type'].startswith('hknd') for it in checked.items if it['count']):
            raise ValueError('Static-only TAG0 unexpectedly retains destruction records')
        body_shapes=[]
        for sys_id in (payloads[0],payloads[2]):
            sys=checked.read(sys_id)[0]
            sys_bodies=checked.read(ref(sys,'bodyCinfos'))
            if len(sys_bodies)!=1 or int(sys_bodies[0]['motionType'])!=0:
                raise ValueError('Static-only TAG0 must contain one static body per physics resource')
            shape=ref(sys_bodies[0],'shape')
            if not shape or checked.item(shape)['type']!='hknpCompoundShape':
                raise ValueError('Static-only body must reference a compound shape')
            body_shapes.append(shape)
        if body_shapes[0]!=body_shapes[1]:
            raise ValueError('Static collision/physics resource shapes differ')
        if any(it['type']=='hknpPhysicsSceneData' for it in checked.items):
            raise ValueError('Static-only root retained an unreachable dynamic physics scene')
        return res,{'repacked_bytes':len(res),'source_bytes':len(src),
                    'original_items':len(rd.items),'reachable_items':len(order),
                    'removed_items':len(rd.items)-len(checked.items),
                    'body_count':2,'motion_type':0,'destruction_system_count':0,
                    'root_handle_types':resource_types,
                    'pointer_integrity':'All reflected ITEM references remapped and roundtrip-verified',
                    'limit':'Static compound of convex shapes; bundled 2020.2 TYPE/native defaults used'}
    if len(checked.read(handles)) not in (2,5):raise ValueError('Unexpected resource handles')
    graphroot=next(i['index'] for i in checked.items if i['type']=='hkndDestructionSystemData')
    dr=checked.read(graphroot)[0]
    root_item=ref(dr,'bodyCinfos')
    if len(checked.read(root_item))!=1 or checked.read(root_item)[0]['rigidBodyIndex']!=0:raise ValueError('Wrong active Body binding')
    scene=checked.read(ref(dr,'physicsData'))[0]
    si=ref(checked.read(ref(scene,'systemDatas'))[0],'item_ref') if False else None
    rr=checked.read(ref(scene,'systemDatas'))
    system_id=rr[0]['item_ref']
    physics=checked.read(system_id)[0];bodies=checked.read(ref(physics,'bodyCinfos'))
    if len(bodies)!=1:raise ValueError('Extra old physics bodies retained')
    bodyshape=ref(bodies[0],'shape')
    if checked.item(bodyshape)['type']!='hknpCompoundShape':raise ValueError('Root Body lost Compound')
    hierarchy=checked.read(ref(checked.read(ref(dr,'bodyCinfos'))[0],'hInstance'))[0]
    h=checked.read(ref(hierarchy,'hierarchy'))[0]
    piece_id=ref(h,'fracturePieces');connection_id=ref(h,'connections')
    piece=checked.read(piece_id)
    if expected_parts is not None and len(piece)!=expected_parts+1:raise ValueError('Wrong fracture piece count')
    # Only terminal fracture pieces carry breakable connections. Intermediate
    # group nodes are genuine hierarchy entries, not edges in the leaf graph.
    leaves=[i for i,p in enumerate(piece) if i and p['firstChildId']['value']==65535]
    # Some genuine WoT destruction modules contain disconnected leaf clusters;
    # validate the reflected adjacency and linked lists instead of guessing
    # connectivity from edge count.
    from .havok_destruction_graph_export import _edges_from_native
    edges=_edges_from_native(checked,piece_id,piece,connection_id)
    if any(a not in leaves or b not in leaves for a,b in edges):
        raise ValueError('Fracture connection targets a nonterminal group')
    info=next(i for i in checked.items if i['type']=='hkndIntegrationUtil::MeshInfo')
    meshes=checked.read(ref(checked.read(info['index'])[0],'meshes'))
    bones=checked.read(ref(meshes[0],'boneInfos'))
    if expected_parts is not None and len(bones)!=expected_parts:raise ValueError('Wrong bone map length')
    stat={'repacked_bytes':len(res),'source_bytes':len(src),'original_items':len(rd.items),
          'reachable_items':len(order),'removed_items':len(rd.items)-len(checked.items),
          'data_size':len(data),'sdk':res[checked.sections['SDKV']['payload_offset']:checked.sections['SDKV']['end_offset']].decode('ascii','replace'),
          'type_schema_sha256_same': src[sec['TYPE']['header_offset']:sec['TYPE']['end_offset']]==res[checked.sections['TYPE']['header_offset']:checked.sections['TYPE']['end_offset']],
          'root_items':{'hkndDestructionSystemData':graphroot,'fracture_pieces':piece_id,'connections':connection_id,
                        'mesh_bones':len(bones),'body_count':len(bodies),'body_shape':bodyshape},
          'pointer_integrity':'All reflected ITEM-reference sites remapped and roundtrip-verified',
          'producer':'TAG0 DATA/ITEM compactor; TYPE generated from embedded verified schema',
          'limit':'Uses bundled WoT 2020.2 schema and known native-default records; Blender visual must match bone order.'}
    return res,stat

