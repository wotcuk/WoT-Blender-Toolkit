#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WoT Havok 2020.2 experimental VARIABLE-SIZE DATA and ITEM writer.

The serialized TYPE and other unknown chunks are retained byte-for-byte.
For safety, editable geometry is restricted to a single, ordinary, independent
hkcdStaticMeshTree Section with packed-only vertices.  The primary output
is a *structurally consistent* .havok; it has NOT been game validated.

New ITEM arrays are moved to an aligned tail of DATA while the original DATA
prefix is retained.  ITEM offsets and counts are replaced, existing indices
stay stable.  This makes shape size changes possible without interpreting or
rewriting unrelated objects or gaps.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import struct
import sys
from .havok_stage6_codec import MeshReader, FormatError, sha, pack_packed, unpack_packed, get_mesh
from .havok_stage8_refit import primitive_aabbs, require
from .havok_stage9_rebuild import build_codec4, verify_tree
from .havok_stage7_bvh import raw_item
from .wot_havok_scanner import all_members

VERSION='10.0 EXPERIMENTAL VARIABLE DATA/ITEM'

def hdr(original, payload):
    assert len(original)>=8
    val=struct.unpack_from('>I',original)[0]
    newsize=8+len(payload)
    require(newsize < 0x40000000, 'Havok section too large')
    return struct.pack('>I', (val & 0xC0000000) | newsize) + original[4:8] + payload

class GrowingTagfile:
    def __init__(self, original):
        self.original=bytes(original)
        self.rd=MeshReader(original)
        s=self.rd.sections
        require(s['TAG0']['header_offset']==0 and s['TAG0']['end_offset']==len(original), 'Unexpected TAG0 layout')
        self.original_data=original[s['DATA']['payload_offset']:s['DATA']['end_offset']]
        self.data=bytearray(self.original_data)
        self.item_overrides={}
        self.added_items=[]
        self.patches=[]
        self.relocations=[]
        self.original_item_len=len(self.rd.items)
        require(s['ITEM']['end_offset']==s['INDX']['end_offset'], 'ITEM must be last INDX child')
        require(s['INDX']['end_offset']==s['TAG0']['end_offset'], 'INDX must be last TAG0 child')
        # The original WoT section order and section hierarchy are retained.
        self._top = sorted((x for x in self.rd.sections.values() if x['level']==1), key=lambda x:x['header_offset'])
        require({'SDKV','DATA','TYPE','INDX'} <= {x['tag'] for x in self._top},'Missing top sections')

    def modify(self, absolute, new, label):
        rel=absolute-self.rd.sections['DATA']['payload_offset']
        require(0<=rel and rel+len(new)<=len(self.original_data), 'Modification outside original DATA')
        before=bytes(self.data[rel:rel+len(new)])
        self.data[rel:rel+len(new)]=new
        self.patches.append({'what':label,'original_absolute':absolute,'before':before.hex(),'after':bytes(new).hex()})

    def allocate(self, raw, align=16):
        require(isinstance(raw,bytes) and len(raw)<=100_000_000,'Invalid new array')
        require(align in (4,8,16),'Invalid DATA alignment')
        pos=(len(self.data)+align-1)&~(align-1)
        self.data.extend(b'\0'*(pos-len(self.data)))
        self.data.extend(raw)
        return pos

    def relocate(self, item_index, new_raw, count):
        it=self.rd.item(item_index)
        stride=it['stride_bytes']
        require(isinstance(stride,int) and stride>0 and count>=0 and len(new_raw)==stride*count,
                'Relocation stride/count disagreement for ITEM %d'%item_index)
        require(item_index not in self.item_overrides,'ITEM relocated twice')
        at=self.allocate(new_raw,16)
        self.item_overrides[item_index]=(at,count)
        self.relocations.append({'item':item_index,'type':it['type'],'old_count':it['count'],
                                 'new_count':count,'old_data_offset':it['data_offset_relative'],
                                 'new_data_offset':at,'bytes':len(new_raw)})
        return at

    def append_item(self,type_index,raw,count,flags=0):
        """Low-level serializer feature: create a new ITEM without changing existing ITEM IDs."""
        t=self.rd.types[type_index]
        stride=t.get('resolved_size')
        require(isinstance(stride,int) and stride>0 and len(raw)==stride*count,'New ITEM stride mismatch')
        require(0<=flags<=255 and 0<type_index<0x1000000,'Invalid ITEM type or flags')
        at=self.allocate(raw)
        idx=self.original_item_len+len(self.added_items)
        self.added_items.append((flags<<24|type_index,at,count))
        return idx

    def produce(self):
        old=self.original;s=self.rd.sections
        newidx=bytearray(old[s['INDX']['payload_offset']:s['INDX']['end_offset']])
        for index,(at,count) in self.item_overrides.items():
            rec=self.rd.items[index]['item_record_offset']-s['INDX']['payload_offset']
            struct.pack_into('<II',newidx,rec+4,at,count)
        for entry in self.added_items:newidx.extend(struct.pack('<III',*entry))
        # Update child ITEM size only if records are newly appended.
        if self.added_items:
            off=s['ITEM']['header_offset']-s['INDX']['payload_offset']
            orighead=struct.unpack_from('>I',old,s['ITEM']['header_offset'])[0]
            struct.pack_into('>I',newidx,off,(orighead&0xC0000000)|(s['ITEM']['size_bytes']+12*len(self.added_items)))
        pieces=[]
        for section in self._top:
            src=old[section['header_offset']:section['end_offset']]
            if section['tag']=='DATA':pieces.append(hdr(src,bytes(self.data)))
            elif section['tag']=='INDX':pieces.append(hdr(src,bytes(newidx)))
            else:pieces.append(src)
        out=hdr(old[:8],b''.join(pieces))
        # Strong checks, not just an able-to-parse assertion.
        verify=MeshReader(out)
        require(len(verify.items)==len(self.rd.items)+len(self.added_items),'ITEM table count incorrect')
        for index,it in enumerate(self.rd.items):
            vt=verify.items[index]
            require(vt['type_index']==it['type_index'] and vt['flags']==it['flags'],'ITEM identity changed')
            newpos,newcount=self.item_overrides.get(index,(it['data_offset_relative'],it['count']))
            require(vt['data_offset_relative']==newpos and vt['count']==newcount,'ITEM record mismatch')
        require(out[verify.sections['TYPE']['header_offset']:verify.sections['TYPE']['end_offset']]==
                old[s['TYPE']['header_offset']:s['TYPE']['end_offset']],'TYPE was changed')
        for x in self._top:
            if x['tag'] in ('DATA','INDX'):continue
            assert out[verify.sections[x['tag']]['header_offset']:verify.sections[x['tag']]['end_offset']]==old[x['header_offset']:x['end_offset']]
        for x in self.patches:
            off=x['original_absolute']-s['DATA']['payload_offset']
            baseline=bytearray(self.original_data)
            # Each check performed after all patches to support independent fields.
            require(self.original_data[off:off+len(bytes.fromhex(x['before']))]==bytes.fromhex(x['before']),
                    'Original DATA patch not recorded truthfully')
            del baseline
        expected_prefix=bytearray(self.original_data)
        for x in self.patches:
            off=x['original_absolute']-s['DATA']['payload_offset']
            expected_prefix[off:off+len(bytes.fromhex(x['after']))]=bytes.fromhex(x['after'])
        require(bytes(expected_prefix)==out[verify.sections['DATA']['payload_offset']:
                    verify.sections['DATA']['payload_offset']+len(self.original_data)],
                'Unknown original DATA bytes changed')
        require(len(out)==len(self.original)+(len(self.data)-len(self.original_data))+12*len(self.added_items),
                'Unexpected file size')
        return out


def u32(x):
    if isinstance(x,bool) or not isinstance(x,int) or x<0 or x>0xffffffff:
        raise FormatError('Invalid uint32')
    return struct.pack('<I',x)


def u8(x):
    if isinstance(x,bool) or not isinstance(x,int) or x<0 or x>255:
        raise FormatError('Invalid uint8')
    return bytes([x])


def check_field(reader,type_name,field_name,expected_offset,expected_type=None):
    matches=[t for t in reader.types if t['name']==type_name and t.get('resolved_size')]
    require(matches, 'Class not defined in TYPE: '+type_name)
    for t in matches:
        fm={f['name']:f for f in all_members(t,reader.types)}
        if field_name in fm and fm[field_name]['offset']==expected_offset:
            return
    raise FormatError('Refusing unknown layout: %s.%s expected +%d'%(type_name,field_name,expected_offset))


def decode_primitives(data):
    if not isinstance(data,list):raise FormatError('primitives must be array')
    require(1<=len(data)<=128,'Section needs 1..128 primitives (Codec4 byte key)')
    words=[];triangles=0
    for row in data:
        require(type(row)==list and len(row)==4 and all(type(v)==int and 0<=v<256 for v in row),
                'Each primitive must be exactly 4 uint8 indices')
        if row==[0xde,0xad,0xde,0xad]:
            words.append(bytes(row))
            continue
        a,b,c,d=row
        require(len({a,b,c})==3, 'Degenerate primitive triangle is unsupported')
        if d!=c: require(len({a,c,d})==3,'Degenerate quad second triangle unsupported')
        tri=1 if d==c else 2
        triangles+=tri
        words.append(bytes(row))
    return b''.join(words),triangles


def export_model(src,data_item,element,section):
    rd=MeshReader(src);mesh=get_mesh(rd,data_item,element)
    require(len(mesh['sections'])==1 and section==0,'Only single-section meshes supported')
    sec=mesh['sections'][0]
    require(sec['flags']==0,'Opaque section flags cannot be edited')
    require(sec['firstPackedVertexIndex']==sec['firstPrimitiveIndex']==0 and sec['firstSharedVertexIndex']==0,
            'Only independent zero-based one-section mesh supported')
    require(mesh['refs']['sharedVertices']==mesh['refs']['sharedVerticesIndex']==0,
            'Shared vertices not yet supported for dynamic resizing')
    pi=rd.item(mesh['refs']['primitives']);vi=rd.item(mesh['refs']['packedVertices'])
    require(pi['count']==sec['numPrimitives'] and vi['count']==sec['numPackedVertices'],
            'Primitive or packed array shared beyond section')
    require(pi['count']<=128 and vi['count']<=255,'Unsupported original section size')
    primitive=[list(src[pi['data_offset_absolute']+k*4:pi['data_offset_absolute']+(k+1)*4]) for k in range(pi['count'])]
    vertex=[list(unpack_packed(struct.unpack_from('<I',src,vi['data_offset_absolute']+k*4)[0])) for k in range(vi['count'])]
    return {'source_sha256':sha(src),'data_item':data_item,'element':element,'section':section,
            'packed_vertices_q':vertex,'primitives':primitive,
            'notes':'Only packed quantized coordinates. Each primitive [a,b,c,c]=triangle; [a,b,c,d]=quad. No more than 128 primitives.'}


def grow_mesh(blob,doc,disable_simd=True):
    require(isinstance(doc,dict) and doc.get('source_sha256')==sha(blob),'Source SHA mismatch')
    rd=MeshReader(blob)
    data_item=int(doc['data_item']);element=int(doc.get('element',0));section=int(doc.get('section',0))
    original=get_mesh(rd,data_item,element)
    # This strict scope excludes complicated multi-section adjustments and
    # different references into parts of one shared array.
    current=export_model(blob,data_item,element,section)
    sec=original['sections'][0];refs=original['refs']
    require(sec['numDataRuns']==1 and sec['firstDataRunIndex']==0,'Unexpected material data runs')
    require('packed_vertices_q' in doc and 'primitives' in doc,'Provide both full arrays')
    verts=doc['packed_vertices_q'];require(isinstance(verts,list) and 3<=len(verts)<=255,'Vertex count 3..255')
    vb=bytearray()
    for q in verts:
        require(type(q)==list and len(q)==3 and all(type(v)==int for v in q),
                'Each packed vertex must be 3 unsigned quantized integers')
        vb+=struct.pack('<I',pack_packed(q))
    prim,pnew=decode_primitives(doc['primitives'])
    for row in doc['primitives']:
        if row==[0xde,0xad,0xde,0xad]:continue
        require(max(row)<len(verts), 'Primitive references missing vertex')
    meshdata=rd.read(data_item)[element]
    require(meshdata['meshTree']['numPrimitiveKeys']>=1,'Missing primitive key count')
    # Mesh owner shapes: important, because numTriangles and triangleIsInterior
    # are per hknpCompressedMeshShape (not hknpCompressedMeshShapeData).
    shapeowners=[]
    for it in rd.items[1:]:
        if it['type']!='hknpCompressedMeshShape':continue
        for ei,shape in enumerate(rd.read(it['index'])):
            if shape.get('data',{}).get('item_ref')==data_item:
                shapeowners.append((it,ei,shape))
    require(shapeowners,'No compressed shape references this mesh data')
    require(len(shapeowners)==1, 'Multiple shape owners; geometry changes may affect unrelated shape metadata')
    shape_it,shape_elem,shape=shapeowners[0]
    pold=shape['numTriangles']
    require(isinstance(pold,int) and pold>=0,'Invalid old triangle count')
    require(pnew<=(1<<shape['numShapeKeyBits'])-1,
            'New triangle count exceeds original shape key bit width')
    original_tombstones=[i for i,row in enumerate(current['primitives']) if row==[0xde,0xad,0xde,0xad]]
    new_tombstones=[i for i,row in enumerate(doc['primitives']) if row==[0xde,0xad,0xde,0xad]]
    require(original_tombstones==new_tombstones,
            'Tombstone key positions changed; relocating opaque keys is unsupported')
    old_tris=0
    for row in current['primitives']:
        if row==[0xde,0xad,0xde,0xad]:continue
        old_tris += 1 if row[2]==row[3] else 2
    require(old_tris==pold,'Original triangle count inconsistent')
    old_numkeys=meshdata['meshTree']['numPrimitiveKeys']
    require(old_numkeys>=pold,'Original primitive-key count is smaller than real triangle count')
    new_numkeys=old_numkeys+(pnew-pold)
    old_max_key=meshdata['meshTree']['maxKeyValue']
    bits_per_key=meshdata['meshTree']['bitsPerKey']
    require(old_max_key>=0,'Invalid maxKeyValue')
    lastrow=doc['primitives'][-1]
    new_max_key=2*(len(doc['primitives'])-1) + (1 if lastrow==[0xde,0xad,0xde,0xad] or lastrow[2]!=lastrow[3] else 0)
    require(new_max_key<0xffffffff,'Primitive key exceeds uint32')
    new_bits_per_key=max(bits_per_key,max(1,new_max_key.bit_length()))
    require(new_bits_per_key<=32,'Primitive key bit width unsupported')
    require(sec['nodes']['item_ref']>0,'Missing Codec4 nodes')
    old_node_item=rd.item(sec['nodes']['item_ref'])
    require(old_node_item['count']==2*len(current['primitives'])-1, 'Nonstandard original Codec4 node count')
    require(meshdata['meshTree']['primitiveDataRuns']['item_ref']>0,
            'Missing primitiveDataRuns')
    dri=rd.item(meshdata['meshTree']['primitiveDataRuns']['item_ref'])
    require(dri['count']==1 and dri['stride_bytes']==4,'Only single primitive material run supported')
    drraw=blob[dri['data_offset_absolute']:dri['data_offset_absolute']+4]
    require(drraw[2]==0 and drraw[3]==len(current['primitives']),
            'PrimitiveDataRun format differs; reject unsafe edit')
    # If the physical vertices are changed, the box and material mass properties
    # remain unchanged; the file is not a validated game asset.
    gw=GrowingTagfile(blob)
    # Verify every touched field layout against embedded TYPE metadata.
    for typ,fields in (
        ('hkcdStaticMeshTree::Section',{'numPackedVertices':88,'numPrimitives':89}),
        ('hkcdStaticMeshTree::Base',{'numPrimitiveKeys':48,'maxKeyValue':56}),
        ('hknpCompressedMeshShape',{'numTriangles':40,'triangleIsInterior':32}),
        ('hknpCompressedMeshShapeData',{'hasSimdTree':116}),
    ):
        for field,off in fields.items():check_field(rd,typ,field,off)
    gw.relocate(refs['primitives'],prim,len(doc['primitives']))
    gw.relocate(refs['packedVertices'],bytes(vb),len(verts))
    gw.relocate(sec['nodes']['item_ref'],b'\0'*(4*(2*len(doc['primitives'])-1)),2*len(doc['primitives'])-1)
    sec_i=rd.item(original['tree']['sections']['item_ref'])
    base_section=sec_i['data_offset_absolute']+96*section
    base_data=rd.item(data_item)['data_offset_absolute']+element*128
    if 'codec_parms' in doc:
        codec=doc['codec_parms']
        require(len(codec)==6 and all(math.isfinite(float(v)) for v in codec),'Invalid adaptive packed codec')
        gw.modify(base_section+48,struct.pack('<6f',*codec),'section.codecParms')
    if 'mesh_domain' in doc:
        from .havok_stage11_requant import _write_aabb, build_codec5
        domain=doc['mesh_domain']
        section_domain=doc.get('section_domain',domain)
        # The new quantized positions can shift by a float32 ULP outside a
        # tight supplied domain. Add conservative room on all three axes.
        allpoints=[]
        from .havok_stage4_mesh import vertex_packed
        if 'codec_parms' in doc:
            allpoints=[vertex_packed(pack_packed(q),doc['codec_parms']) for q in doc['packed_vertices_q']]
        newmin=[];newmax=[]
        for ax in range(3):
            lo=min([domain[0][ax],section_domain[0][ax]]+[p[ax] for p in allpoints]);
            hi=max([domain[1][ax],section_domain[1][ax]]+[p[ax] for p in allpoints]);
            pad=max(0.01,(hi-lo)*0.001)
            newmin.append(lo-pad);newmax.append(hi+pad)
        domain=(newmin,newmax)
        section_domain=domain
        def _aabb_bytes(at,bounds):
            box=bytearray(blob[at:at+32])
            _write_aabb(box,0,bounds)
            return bytes(box)
        gw.modify(base_section+16,_aabb_bytes(base_section+16,section_domain),'section.domain')
        gw.modify(base_data+16,_aabb_bytes(base_data+16,domain),'mesh.domain')
        rootref=meshdata['meshTree']['nodes']['item_ref']
        require(rootref!=0 and rd.item(rootref)['count']==1,'Unsupported variable-sized top BVH')
        rootnode=rd.item(rootref)['data_offset_absolute']
        gw.modify(rootnode,build_codec5([section_domain],domain),'mesh.Codec5Root')
    gw.modify(base_section+88,u8(len(verts)),'numPackedVertices')
    gw.modify(base_section+89,u8(len(doc['primitives'])),'numPrimitives')
    base_data=rd.item(data_item)['data_offset_absolute']+element*128
    gw.modify(base_data+48,u32(new_numkeys),'numPrimitiveKeys')
    gw.modify(base_data+56,u32(new_max_key),'maxKeyValue')
    if new_bits_per_key!=bits_per_key:
        check_field(rd,'hkcdStaticMeshTree::Base','bitsPerKey',52)
        gw.modify(base_data+52,u32(new_bits_per_key),'bitsPerKey')
    base_shape=shape_it['data_offset_absolute']+shape_it['stride_bytes']*shape_elem
    gw.modify(base_shape+40,u32(pnew),'shape.numTriangles')
    # Triangle interior bitmap. Preserve old ordinal flags, add zeros for new
    # faces; caller may provide an exact replacement bit vector for remeshing.
    bf=shape['triangleIsInterior'];bref=bf['words']['item_ref'];nbits=bf['numBits']
    require(bref and nbits>=pold,'Triangle interior bitfield missing')
    bit_item=rd.item(bref)
    raw=blob[bit_item['data_offset_absolute']:bit_item['data_offset_absolute']+bit_item['count']*4]
    bits_int=int.from_bytes(raw,'little')
    explicit=doc.get('triangle_interior_bits')
    if original_tombstones:
        # Bit vector uses primitive-KEY positions, not dense triangle ordinals.
        # Preserve tombstone bits and map physical triangles around key holes.
        old_flags=bits_int
        if explicit is not None:
            require(type(explicit)==list and len(explicit)==pnew and all(v in (0,1) and type(v)==int for v in explicit),
                    'triangle_interior_bits must contain only the REAL triangles')
            flags=iter(explicit)
            bits_int=0
            for pos,row in enumerate(doc['primitives']):
                if row==[0xde,0xad,0xde,0xad]:
                    # Preserve opaque tombstone flags at the same local key.
                    for offset in (0,1):
                        bits_int|=(old_flags>>(2*pos+offset)&1)<<(2*pos+offset)
                else:
                    for offset in range(1 if row[2]==row[3] else 2):
                        bits_int|=next(flags)<<(2*pos+offset)
        else:
            require(doc['primitives'][:len(current['primitives'])]==current['primitives'],
                    'Must supply triangle flags when changing existing faces')
            bits_int=old_flags
        new_bits=new_max_key+1
    else:
        if explicit is not None:
            require(type(explicit)==list and len(explicit)==pnew and all(v in (0,1) and type(v)==int for v in explicit),
                    'triangle_interior_bits needs one 0/1 per triangle')
            bits_int &= ~((1<<min(nbits,len(raw)*8))-1)
            for n,flag in enumerate(explicit):bits_int|=flag<<n
        else:
            require(doc['primitives'][:len(current['primitives'])]==current['primitives'],
                    'For changed/deleted/reordered primitives, explicitly supply triangle_interior_bits')
            for n in range(pold,pnew):bits_int &= ~(1<<n)
        new_bits=nbits+(pnew-pold)
    require(new_bits>0 and new_bits<=1_000_000,'Invalid triangleInterior new bit count')
    new_words=max(1,math.ceil(new_bits/32))
    if pnew<pold:
        bits_int &= (1<<min(new_bits,new_words*32))-1
    gw.relocate(bref,bits_int.to_bytes(new_words*4,'little'),new_words)
    gw.modify(base_shape+36,u32(new_bits),'triangleIsInterior.numBits')
    gw.modify(dri['data_offset_absolute']+3,u8(len(doc['primitives'])),'primitiveDataRun.count')
    # Avoid using stale SIMD acceleration nodes for edited mesh; this is not
    # asserted to be game-runtime-compatible and must be verified externally.
    if meshdata['hasSimdTree']:
        require(disable_simd,'Stale SIMD tree exists; use disable_simd=True or abort')
        gw.modify(base_data+96,u32(0),'simdTree.nodes = null')
        gw.modify(base_data+116,b'\x00','hasSimdTree=false')
    intermediate=gw.produce()
    test_rd=MeshReader(intermediate); m=get_mesh(test_rd,data_item,element)
    if original_tombstones:
        from .havok_stage12_multi_resize import _tombstone_boxes
        old_boxes=_tombstone_boxes(rd,original,0)
    else:old_boxes=None
    boxes,_=primitive_aabbs(test_rd,m,0,old_boxes)
    require(len(boxes)==len(doc['primitives']),'Decoded triangle primitive count changed')
    domain=(m['sections'][0]['domain']['min'][:3],m['sections'][0]['domain']['max'][:3])
    built=build_codec4(boxes,domain)
    require(len(built)==4*(2*len(doc['primitives'])-1),'Builder node count mismatch')
    at=gw.item_overrides[sec['nodes']['item_ref']][0]
    gw.data[at:at+len(built)]=built
    final=gw.produce(); check=MeshReader(final)
    cm=get_mesh(check,data_item,element)
    validated_boxes,_=primitive_aabbs(check,cm,0,old_boxes)
    raw_node,_=raw_item(check,sec['nodes']['item_ref'],4)
    verify_tree(raw_node,validated_boxes,domain)
    require(check.read(shape_it['index'])[shape_elem]['numTriangles']==pnew,'Header triangle count wrong')
    require(check.read(data_item)[element]['meshTree']['numPrimitiveKeys']==new_numkeys,'Primitive key count wrong')
    # No ITEM not explicitly resized was modified (offset/count). All untouched
    # DATA prefix content is the same as the input except known scalar fields.
    return final,{'version':VERSION,'source_sha256':sha(blob),'output_sha256':sha(final),
                  'old_size':len(blob),'new_size':len(final),'delta_bytes':len(final)-len(blob),
                  'old_packed_vertices':len(current['packed_vertices_q']), 'new_packed_vertices':len(verts),
                  'old_primitives':len(current['primitives']),'new_primitives':len(doc['primitives']),
                  'old_triangles':pold,'new_triangles':pnew,
                  'preserved_tombstone_keys':original_tombstones,
                  'old_bvh_nodes':old_node_item['count'],'new_bvh_nodes':len(built)//4,
                  'simd_tree_disabled':bool(meshdata['hasSimdTree']),
                  'relocations':gw.relocations,'fields_modified':gw.patches,
                  'warning':'Experimental: SIMD tree disabled, masses, contacts, connectivity and other caches not rebuilt. No in-game validation.'}


def main():
    ap=argparse.ArgumentParser(description='WoT Havok dynamic DATA/ITEM + packed geometry BVH rebuild')
    sub=ap.add_subparsers(dest='cmd',required=True)
    ex=sub.add_parser('export-json');ex.add_argument('--input',required=True);ex.add_argument('--out',required=True)
    ex.add_argument('--data-item',type=int,required=True);ex.add_argument('--element',type=int,default=0)
    build=sub.add_parser('build');build.add_argument('--input',required=True);build.add_argument('--edit',required=True)
    build.add_argument('--out',required=True);build.add_argument('--manifest')
    args=ap.parse_args()
    try:
        src=Path(args.input);b=src.read_bytes()
        if args.cmd=='export-json':
            doc=export_model(b,args.data_item,args.element,0)
            Path(args.out).write_text(json.dumps(doc,indent=2,ensure_ascii=False),encoding='utf-8')
            print('Exported editable packed mesh',args.out,'vertices',len(doc['packed_vertices_q']),'primitives',len(doc['primitives']))
        else:
            target=Path(args.out);require(src.resolve()!=target.resolve(),'Refusing overwrite original')
            doc=json.loads(Path(args.edit).read_text(encoding='utf-8-sig'))
            candidate,report=grow_mesh(b,doc)
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes(candidate)
            mf=Path(args.manifest) if args.manifest else Path(str(target)+'.json')
            mf.write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf-8')
            print(json.dumps({'out':str(target),'manifest':str(mf),'stats':{k:v for k,v in report.items() if k not in ('relocations','fields_modified')}},indent=2))
    except (ValueError,FormatError,KeyError,IndexError,TypeError,OverflowError,AssertionError) as e:
        print('REJECTED:',e,file=sys.stderr);sys.exit(2)

if __name__=='__main__':main()
