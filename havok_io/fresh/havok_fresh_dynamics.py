# -*- coding: utf-8 -*-
"""ARES Fresh TAG0 / fracture physics transfer -- OFFLINE test implementation.

Preserve native hkndConnection data and hkndMaterial with a verified matching
fracture tree. Match Piece IDs by stable userData, never by record position.
Rebuild all hkndConnection adjacency chains and remap material IDs. Native
fields that cannot be encoded from first principles are *not* guessed.

This is a staging tool, not an automatic Blender addon patch. Tested with
World of Tanks 2020.2 TAG0 layouts via bundled havok_io reader only.
"""
from __future__ import print_function
import argparse
import hashlib
import json
import math
import struct
import sys
from collections import defaultdict
from pathlib import Path

from .havok_stage6_codec import MeshReader
from .havok_editor_graph import ref
from .havok_graph_build import _fields

NIL=0xffffffff
PIECE_INVALID=65535
MATERIAL_ROW_BYTES=32
CONNECTION_ROW_BYTES=112


def value(x):
    return x['value'] if isinstance(x,dict) and 'value' in x else x


def itempos(rd,item,element=0):
    it=rd.item(item)
    return it['data_offset_absolute']+element*it['stride_bytes']


def obj_state(raw, module=None):
    rd=MeshReader(raw)
    roots=rd.read(1)
    if len(roots)!=1:raise ValueError('Unsupported TAG0 root')
    vids=rd.read(ref(roots[0],'namedVariants'))
    variants=[]
    for v in vids:
        name_ref=ref(v,'name')
        chars=rd.read(name_ref)
        variants.append(''.join(chr(x) if isinstance(x,int) else x for x in chars).rstrip('\x00'))
    if module and module not in variants:raise ValueError('Module %r not present in TAG0 %r'%(module,variants))
    if module and variants[0]!=module:
        raise ValueError('Only first destruction variant is currently supported; requested %r but first is %r'%(module,variants[0]))
    # This tool intentionally only handles one independent module per source
    # for now; compacted Fresh outputs may contain additional modules.
    dsid=next(x['index'] for x in rd.items[1:] if x['type']=='hkndDestructionSystemData')
    ds=rd.read(dsid)[0]
    libid=ref(ds,'mtlLibrary'); lib=rd.read(libid)[0]
    matid=ref(lib['materials'],'elements');mats=rd.read(matid)
    bodies=rd.read(ref(ds,'bodyCinfos'))
    hi=rd.read(ref(bodies[0],'hInstance'))[0]
    hier=rd.read(ref(hi,'hierarchy'))[0]
    pi=ref(hier,'fracturePieces');ci=ref(hier,'connections')
    pieces=rd.read(pi);conns=rd.read(ci)
    if len(pieces)>65535:raise ValueError('Oversized fracture graph')
    if rd.item(pi)['stride_bytes']!=36 or rd.item(ci)['stride_bytes']!=CONNECTION_ROW_BYTES:
        raise ValueError('Unsupported hkndFracturePiece/hkndConnection ABI')
    if rd.item(matid)['stride_bytes']!=MATERIAL_ROW_BYTES:
        raise ValueError('Unsupported hkndMaterial ABI')
    fields={'piece':_fields(rd,pi),'connection':_fields(rd,ci),'material':_fields(rd,matid),'library':_fields(rd,libid)}
    assert fields['connection']['pieces']==76 and fields['connection']['next']==88
    assert fields['piece']['materialId']==16 and fields['piece']['firstConnectionId']==20
    ids=[int(x['userData']) for x in pieces]
    if len(ids)!=len(set(ids)):raise ValueError('Piece.userData identities not unique')
    if ids[0]!=0:raise ValueError('Expected root fracture userData=0')
    per_id={u:i for i,u in enumerate(ids)}
    return dict(raw=raw,rd=rd,dsid=dsid,ds=ds,libid=libid,lib=lib,matid=matid,mats=mats,
                pi=pi,ci=ci,pieces=pieces,conns=conns,fields=fields,ids=ids,per_id=per_id,variants=variants)


def _geom(rd,p):
    stat=ref(p,'shape')
    if not stat:return None
    s=rd.read(stat)
    if len(s)!=1:return None
    shape=ref(s[0],'physicsShape')
    if not shape or rd.item(shape)['type']!='hknpConvexShape':return None
    v=rd.read(ref(rd.read(shape)[0]['hull'],'vertices'))
    return frozenset(tuple(round(float(vertex[k]),6) for k in ('x','y','z')) for vertex in v)


def _ancestor_signature(s,p):
    parent=value(p['parentId'])
    if parent==PIECE_INVALID:return None
    return s['ids'][parent]


def _validate_identity(source,target):
    a=source['per_id'];b=target['per_id']
    if a.keys()!=b.keys():raise ValueError('Different Piece identities; source profile cannot be applied')
    for ident in a:
        pa=source['pieces'][a[ident]]; pb=target['pieces'][b[ident]]
        if _ancestor_signature(source,pa)!=_ancestor_signature(target,pb):
            raise ValueError('Fracture parent hierarchy mismatch at userData=%08X'%ident)
        if ident==0:
            continue  # Original root may be a visual-only proxy; no direct joint attached
        vg=_geom(source['rd'],pa);fg=_geom(target['rd'],pb)
        if (vg is None)!=(fg is None) or (vg is not None and vg!=fg):
            raise ValueError('Convex geometry mismatch for userData=%08X; not safe to reuse native joint inertia'%ident)
    if len(source['conns'])!=len(target['conns']):
        raise ValueError('Connection count changed; a source-only native profile cannot be reused')
    def edges(s):
        return [frozenset(s['ids'][value(q)] for q in c['pieces']) for c in s['conns']]
    ea=edges(source);eb=edges(target)
    if len(ea)!=len(set(ea)) or set(ea)!=set(eb):
        raise ValueError('Connection endpoints changed; physics profile needs new joint calculations')


def _traversal(s):
    # Return exact per-node adjacency order; detect circular/omitted connections.
    conn=s['conns'];out={}
    incident=defaultdict(set)
    for ci,c in enumerate(conn):
        endpoints=[value(v) for v in c['pieces']]
        if len(endpoints)!=2 or endpoints[0]==endpoints[1] or any(x>=len(s['pieces']) for x in endpoints):
            raise ValueError('Invalid source connection endpoints')
        for n in endpoints:incident[n].add(ci)
    for i,p in enumerate(s['pieces']):
        q=value(p['firstConnectionId']);seq=[]
        while q!=NIL:
            if q<0 or q>=len(conn) or q in seq:raise ValueError('Broken connection linked list')
            nodes=[value(x) for x in conn[q]['pieces']]
            if i not in nodes:raise ValueError('Connection adjacency belongs to another Piece')
            seq.append(q);q=value(conn[q]['next'][nodes.index(i)])
        if set(seq)!=incident[i]:raise ValueError('Orphaned source connection adjacency for piece %d'%i)
        out[i]=seq
    return out


def transfer(source_raw,fresh_raw,module=None):
    """Return corrected Fresh TAG0 bytes + report. No Blender dependency.

    Uses source only for opaque fields physically tied to same convex geometry.
    The Fresh TAG0 geometry, transforms, names, UUIDs and TYPE dictionary are
    preserved. Newly authored geometry MUST NOT silently inherit source joints.
    """
    src=obj_state(source_raw,module);dst=obj_state(fresh_raw,module)
    _validate_identity(src,dst)
    order=_traversal(src); _traversal(dst)
    out=bytearray(fresh_raw)
    edits=[]
    def put(off,blob,what):
        blob=bytes(blob)
        if off<0 or off+len(blob)>len(out):raise ValueError('Patch outside data '+what)
        for off2,size,_ in edits:
            if max(off,off2)<min(off+len(blob),off2+size):raise ValueError('Overlapping patch: '+what)
        out[off:off+len(blob)]=blob
        edits.append((off,len(blob),what))

    # Material table in the native source may include free-list records. Respect
    # actual native row count and free-list headers instead of inventing numbers.
    if len(src['mats'])>len(dst['mats']):
        raise ValueError('Fresh hkndMaterial array lacks reserved slots (%d < %d)'%(len(dst['mats']),len(src['mats'])))
    nmat=len(src['mats'])
    put(itempos(dst['rd'],dst['matid']),source_raw[itempos(src['rd'],src['matid']):itempos(src['rd'],src['matid'])+nmat*MATERIAL_ROW_BYTES], 'native hkndMaterial rows')
    for key in ('firstFree','numAllocated'):
        delta=4 if key=='firstFree' else 8
        put(itempos(dst['rd'],dst['libid'])+dst['fields']['library']['materials']+delta,
            struct.pack('<i',int(src['lib']['materials'][key])), 'native material library '+key)
    for uid,si in src['per_id'].items():
        ti=dst['per_id'][uid]
        mat=value(src['pieces'][si]['materialId'])
        put(itempos(dst['rd'],dst['pi'],ti)+dst['fields']['piece']['materialId'],struct.pack('<I',mat),'material of Piece %08X'%uid)

    # Copy exact source physical joint attributes, but match by userData pair,
    # NOT by absolute fracture Piece ordering. A source joint may be oriented
    # in either order; its endpoints and chain references are rebuilt below.
    lookup={}
    for i,c in enumerate(dst['conns']):
        e=frozenset(dst['ids'][value(x)] for x in c['pieces'])
        if e in lookup:raise ValueError('Duplicate target joint')
        lookup[e]=i
    src_to_dst={};mapping={}
    for i,c in enumerate(src['conns']):
        source_nodes=[value(x) for x in c['pieces']]
        userids=tuple(src['ids'][k] for k in source_nodes)
        target_idx=lookup[frozenset(userids)]
        src_to_dst[i]=target_idx
        target_nodes=tuple(dst['per_id'][k] for k in userids)
        src_off=itempos(src['rd'],src['ci'],i)
        joint=bytearray(source_raw[src_off:src_off+CONNECTION_ROW_BYTES])
        struct.pack_into('<2H',joint,src['fields']['connection']['pieces'],*target_nodes)
        # Rebuild the two next links, so no accidental source-item indices remain.
        struct.pack_into('<2I',joint,src['fields']['connection']['next'],NIL,NIL)
        mapping[target_idx]=(joint,target_nodes)
    for si,connection_indices in order.items():
        ti=dst['per_id'][src['ids'][si]]
        newseq=[src_to_dst[c] for c in connection_indices]
        put(itempos(dst['rd'],dst['pi'],ti)+dst['fields']['piece']['firstConnectionId'],
            struct.pack('<I',newseq[0] if newseq else NIL),'first connection Piece %08X'%src['ids'][si])
        for k,ci in enumerate(newseq):
            row,nodes=mapping[ci];side=nodes.index(ti)
            nxt=newseq[k+1] if k+1<len(newseq) else NIL
            struct.pack_into('<I',row,dst['fields']['connection']['next']+4*side,nxt)
    for i in sorted(mapping):
        put(itempos(dst['rd'],dst['ci'],i),bytes(mapping[i][0]),'native connection matched %d'%i)
    fixed=bytes(out)
    now=obj_state(fixed,module)
    _validate_identity(src,now)
    _traversal(now)
    for key in ('firstFree','numAllocated'):
        if now['lib']['materials'][key]!=src['lib']['materials'][key]:raise ValueError('Library '+key+' mismatch')
    if now['mats'][:nmat]!=src['mats'][:nmat]:raise ValueError('Native destruction materials changed')
    for ident,si in src['per_id'].items():
        if value(src['pieces'][si]['materialId'])!=value(now['pieces'][now['per_id'][ident]]['materialId']):
            raise ValueError('Piece material ID mismatch')
    # Verify joint physics by stable undirected Piece identities, excluding
    # graph endpoint indices and sibling adjacency references.
    def physics(s):
        d={}
        for i,c in enumerate(s['conns']):
            key=frozenset(s['ids'][value(x)] for x in c['pieces'])
            start=itempos(s['rd'],s['ci'],i)
            row=s['raw'][start:start+CONNECTION_ROW_BYTES]
            d[tuple(sorted(key))]=row[:76]+row[80:88]+row[96:112]
        return d
    if physics(src)!=physics(now):raise ValueError('Native joint physical records differ')
    allowed=set()
    for pos,length,_ in edits:allowed.update(range(pos,pos+length))
    delta={i for i,(a,b) in enumerate(zip(fresh_raw,fixed)) if a!=b}
    if len(fixed)!=len(fresh_raw) or not delta<=allowed:raise ValueError('Unexpected changes outside verified slots')
    report={'mode':'fresh plus exact native fracture physics matched by Piece.userData',
            'module':module or src['variants'][0], 'total_nodes':len(src['pieces']),
            'matched_connections':len(src['conns']),'native_material_records':nmat,
            'live_materials':src['lib']['materials']['numAllocated'],
            'changed_byte_count':len(delta),'sha256':hashlib.sha256(fixed).hexdigest(),
            'fresh_base_sha256':hashlib.sha256(fresh_raw).hexdigest(),
            'source_sha256':hashlib.sha256(source_raw).hexdigest(),
            'geometry_match':'All convex vertex positions match by userData, irrespective of vertex order',
            'blender_changed':False,'in_game_verified':False}
    return fixed,report


def main():
    p=argparse.ArgumentParser(description='Preserve exact native fracture physics in Fresh TAG0 when geometry matches')
    p.add_argument('--native-source',required=True)
    p.add_argument('--fresh',required=True)
    p.add_argument('--out',required=True)
    p.add_argument('--module',default='n_stone0_1_5')
    args=p.parse_args()
    content,report=transfer(Path(args.native_source).read_bytes(),Path(args.fresh).read_bytes(),args.module)
    target=Path(args.out);target.parent.mkdir(parents=True,exist_ok=True)
    target.write_bytes(content)
    print(json.dumps(report,ensure_ascii=False,indent=2))

if __name__=='__main__':main()
