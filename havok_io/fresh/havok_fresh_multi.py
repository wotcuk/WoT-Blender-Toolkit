# SPDX-License-Identifier: MIT
"""ARES experimental multi-module WoT 2020.2 TAG0 native compiler.

Each NamedVariant has an independent, rebuilt 5-resource destruction graph.
All ITEM references are rebased through the verified TYPE reflection map, and
unreachable source containers are discarded. No game-path or donor .havok IO.
"""
import hashlib
import re
import struct

from .havok_fresh_graph import build_fresh
from .havok_stage6_codec import MeshReader
from .havok_stage10_dynamic import GrowingTagfile, hdr
from .havok_tag0_compact import all_item_references, reference_sites
from .havok_editor_graph import ref

_MODULE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_]{0,119}$')
_HANDLES = ('hknpPhysicsSystemData', 'HKBodyFlagsData',
            'hknpPhysicsSystemData', 'hkndDestructionSystemData',
            'hkndIntegrationUtil::MeshInfo')


def _variant_rows(rd):
    roots=rd.read(1)
    if len(roots)!=1 or rd.item(1)['type']!='hkRootLevelContainer':
        raise ValueError('Not a canonical single hkRootLevelContainer')
    item=ref(roots[0], 'namedVariants')
    if rd.item(item)['type']!='hkRootLevelContainer::NamedVariant':
        raise ValueError('Unexpected NamedVariant type')
    return item,rd.read(item)


def _handles(rd, variant):
    cont=ref(variant,'variant')
    if rd.item(cont)['type']!='hkMemoryResourceContainer':
        raise ValueError('NamedVariant is not a native resource container')
    h=ref(rd.read(cont)[0],'resourceHandles')
    rows=rd.read(h)
    targets=[]
    for row in rows:
        handle=rd.read(row['item_ref'])[0]
        target=ref(handle,'variant')
        targets.append(rd.item(target)['type'])
    if tuple(targets)!=_HANDLES:
        raise ValueError('Unexpected resources for destructible variant: '+repr(targets))
    return h,targets


def _item_bytes(rd, item):
    return rd.b[item['data_offset_absolute']:item['data_offset_absolute']+item['count']*item['stride_bytes']]


def _name_bytes(rd, refid):
    if not refid or rd.item(refid)['type']!='char':
        raise ValueError('Expected a native TAG0 character array')
    return bytes(rd.read(refid)).split(b'\0',1)[0]


def _merged_native(blobs, names):
    if len(blobs)<2 or len(blobs)!=len(names):
        raise ValueError('Multi TAG0 needs at least two named variants')
    rd0=MeshReader(blobs[0]);nv0,rows0=_variant_rows(rd0)
    if len(rows0)!=1:raise ValueError('Single-module input is not a single variant')
    _handles(rd0,rows0[0])
    wr=GrowingTagfile(blobs[0])
    typechunk0=blobs[0][rd0.sections['TYPE']['header_offset']:rd0.sections['TYPE']['end_offset']]
    # Preserve the verified source className item and class/type indices.
    row_type=rd0.item(nv0)['type_index'];row_flags=rd0.item(nv0)['flags']
    row_size=rd0.item(nv0)['stride_bytes']
    if row_size!=12:raise ValueError('Unexpected NamedVariant native ABI')
    class_name=ref(rows0[0],'className')
    if _name_bytes(rd0,class_name)!=b'hkResourceContainer':
        raise ValueError('Unknown variant container class name')
    char_source=ref(rows0[0],'name')
    char_type=rd0.item(char_source)['type_index'];char_flags=rd0.item(char_source)['flags']
    raw_rows=[]
    variant_ids=[ref(rows0[0],'variant')]
    imported_items=0
    for data in blobs[1:]:
        rd=MeshReader(data)
        chunk=data[rd.sections['TYPE']['header_offset']:rd.sections['TYPE']['end_offset']]
        if chunk!=typechunk0:
            raise ValueError('Cannot merge distinct Havok TYPE schemas')
        _,rows=_variant_rows(rd)
        if len(rows)!=1:raise ValueError('Variant input is not independently compiled')
        _handles(rd,rows[0])
        # The entire second module has a disjoint set of ITEM references.
        # Appended ITEM identities are assigned deterministically in old order.
        first=len(rd0.items)+len(wr.added_items)
        mapping={old:first+old-1 for old in range(1,len(rd.items))}
        for item in rd.items[1:]:
            blob=bytearray(_item_bytes(rd,item));stride=item['stride_bytes']
            sites=reference_sites(rd.types[item['type_index']],rd.types)
            for k in range(item['count']):
                for site in sites:
                    at=k*stride+site
                    target=struct.unpack_from('<I',blob,at)[0]
                    if target:
                        if target not in mapping:
                            raise ValueError('Unmapped native ITEM %d in source module'%target)
                        struct.pack_into('<I',blob,at,mapping[target])
            produced=wr.append_item(item['type_index'],bytes(blob),item['count'],item['flags'])
            if produced!=mapping[item['index']]:
                raise ValueError('Native ITEM rebase identity mismatch')
            imported_items+=1
        variant_ids.append(mapping[ref(rows[0],'variant')])
    for mod,var in zip(names,variant_ids):
        label=mod.encode('ascii')+b'\0'
        nameid=wr.append_item(char_type,label,len(label),char_flags)
        r=bytearray(_item_bytes(rd0,rd0.item(nv0))[:row_size])
        struct.pack_into('<III',r,0,nameid,class_name,var)
        raw_rows.append(r)
    wr.relocate(nv0,b''.join(raw_rows),len(names))
    raw=wr.produce()
    return raw,imported_items


def _compact_all_variants(raw):
    """Keep only hkRootLevelContainer reachable ITEMS, with strict pointer remap."""
    rd=MeshReader(raw)
    refs,_=all_item_references(rd)
    q=[1];reachable={1}
    for n in q:
        for _,_,dest in refs.get(n,()):
            if dest not in reachable:
                reachable.add(dest);q.append(dest)
    order=[1]+sorted(reachable-{1})
    remap={old:i+1 for i,old in enumerate(order)}
    data=bytearray();records=[(0,0,0)]
    for old in order:
        item=rd.item(old)
        blob=bytearray(_item_bytes(rd,item));stride=item['stride_bytes']
        sites=reference_sites(rd.types[item['type_index']],rd.types)
        for k in range(item['count']):
            for site in sites:
                off=k*stride+site
                target=struct.unpack_from('<I',blob,off)[0]
                if target:
                    if target not in remap:
                        raise ValueError('Unreachable ITEM referenced in multi TAG0')
                    struct.pack_into('<I',blob,off,remap[target])
        pos=(len(data)+15)&~15
        data.extend(b'\0'*(pos-len(data)));data.extend(blob)
        records.append(((item['flags']<<24)|item['type_index'],pos,item['count']))
    sec=rd.sections
    idx=raw[sec['INDX']['header_offset']:sec['INDX']['end_offset']]
    itm=raw[sec['ITEM']['header_offset']:sec['ITEM']['end_offset']]
    newidx=hdr(idx,hdr(itm,b''.join(struct.pack('<III',*r) for r in records)))
    sections=sorted((x for x in sec.values() if x['level']==1),key=lambda x:x['header_offset'])
    if [s['tag'] for s in sections]!=['SDKV','DATA','TYPE','INDX']:
        raise ValueError('Unexpected TAG0 section order')
    payload=[]
    for s in sections:
        orig=raw[s['header_offset']:s['end_offset']]
        if s['tag']=='DATA':payload.append(hdr(orig,bytes(data)))
        elif s['tag']=='INDX':payload.append(newidx)
        else:payload.append(orig)
    output=hdr(raw[:8],b''.join(payload))
    verify=MeshReader(output)
    after,_=all_item_references(verify)
    if len(verify.items)!=len(records):raise ValueError('Native multi compaction item count mismatch')
    for old,new in remap.items():
        beforeitem=rd.item(old);afteritem=verify.item(new)
        if (beforeitem['type_index'],beforeitem['count'],beforeitem['flags'])!=(afteritem['type_index'],afteritem['count'],afteritem['flags']):
            raise ValueError('Multi compaction changed native ITEM descriptor')
        if [(e,p,remap[r]) for e,p,r in refs.get(old,())]!=after.get(new,[]):
            raise ValueError('Multi compaction lost pointer in ITEM %d'%old)
    return output,{'removed_unreachable_items':len(rd.items)-len(verify.items),
                   'reachable_items':len(verify.items)-1,'all_item_references_verified':True}


def _verify_output(blob,names,counts):
    rd=MeshReader(blob)
    _,rows=_variant_rows(rd)
    if len(rows)!=len(names):raise ValueError('Wrong native root variant count')
    used=set();seen_handles=set();seen_payloads=set();actual=[]
    for i,(row,name,count) in enumerate(zip(rows,names,counts)):
        stored=_name_bytes(rd,ref(row,'name')).decode('ascii')
        if stored!=name:raise ValueError('Module name mismatch: '+name)
        cont=ref(row,'variant')
        if cont in used:raise ValueError('Two variants share resource container')
        used.add(cont)
        _handles(rd,row)
        h=ref(rd.read(cont)[0],'resourceHandles')
        if h in seen_handles:raise ValueError('Native variants share handle arrays')
        seen_handles.add(h)
        handles=rd.read(h)
        targets=[ref(rd.read(t['item_ref'])[0],'variant') for t in handles]
        if any(t in seen_payloads for t in targets):
            raise ValueError('Native variants share an independent physics/destruction payload')
        seen_payloads.update(targets)
        sys=rd.read(targets[3])[0]
        hkinst=ref(rd.read(ref(sys,'bodyCinfos'))[0],'hInstance')
        hierarchy=rd.read(ref(rd.read(hkinst)[0],'hierarchy'))[0]
        pieces=rd.read(ref(hierarchy,'fracturePieces'))
        if len(pieces)!=count+1:raise ValueError('Module %s has wrong fracture pieces'%name)
        meshinfo=rd.read(targets[4])[0]
        mesh=rd.read(ref(meshinfo,'meshes'))[0]
        boneinfo=rd.read(ref(mesh,'boneInfos'))
        if len(boneinfo)!=count:raise ValueError('Module %s has wrong bone palette'%name)
        physique=rd.read(ref(sys,'physicsData'))[0]
        syref=rd.read(ref(physique,'systemDatas'))[0]['item_ref']
        bodies=rd.read(ref(rd.read(syref)[0],'bodyCinfos'))
        if len(bodies)!=1 or bodies[0]['motionType']!=2:
            raise ValueError('Expected one independent dynamic rigid Body in '+name)
        actual.append({'module':name,'parts':count,'body_count':1,'bone_count':len(boneinfo)})
    expected={'hkndDestructionSystemData':len(names),'hkndIntegrationUtil::MeshInfo':len(names)}
    for kind,count in expected.items():
        n=sum(item['count'] for item in rd.items if item['type']==kind)
        if n!=count:raise ValueError('Unexpected native count %s (%d)'%(kind,n))
    return actual


def build_multi(modules, *, compact=True):
    """Build one WoT .havok with 2..12 independently-authored destruction modules.

    Each element has a `module` name and the ordinary `build_fresh` kwargs.
    A per-module bone palette starts at zero; no cross-module bone assignments.
    """
    if not isinstance(modules,(tuple,list)) or not 2<=len(modules)<=12:
        raise ValueError('Multi TAG0 supports 2..12 independent modules')
    if not compact:
        raise ValueError('Multi TAG0 requires native reachable-ITEM compaction')
    names=[];blobs=[];counts=[];subreports=[]
    for i,src in enumerate(modules):
        if not isinstance(src,dict):raise ValueError('Module %d must be dictionary'%i)
        spec=src.copy()
        mod=spec.pop('module',None)
        if not isinstance(mod,str) or not _MODULE_RE.fullmatch(mod):
            raise ValueError('Invalid WoT module name %r (ASCII letters, digits, underscore)'%mod)
        if mod in names:raise ValueError('Duplicate native module name '+mod)
        names.append(mod)
        # Give every independently generated BODY, shape, property, UUID and
        # fracture identity its own stable module-specific namespace.
        spec['name']=mod
        spec['compact']=True
        raw,report=build_fresh(**spec)
        blobs.append(raw);subreports.append(report);counts.append(len(spec['parts']))
    merged,imported=_merged_native(blobs,names)
    output,stats=_compact_all_variants(merged)
    verified=_verify_output(output,names,counts)
    return output,{'format':'TAG0/2020.2','mode':'fresh_multi_destructible',
                   'variant_count':len(names),'variants':verified,
                   'native_items_added_before_compaction':imported,
                   'module_reports':subreports,'source_game_assets_read':False,
                   'native_schema':'embedded reference-derived TYPE and verified defaults',
                   'generated_bytes':len(output),'sha256':hashlib.sha256(output).hexdigest(),
                   'game_test':'UNTESTED - requires WoT comparison with known-good module',**stats}


def export_multi_blender(root, filepath):
    """Rebuild one independent destruction resource per Blender Dynamic Body.

    This is native multi *variant* export: static Body nodes from an imported
    multi-Body file are not currently authored as separate editable bodies.
    Refuse to silently drop those inputs.
    """
    import json
    import os
    import tempfile
    from pathlib import Path
    from . import havok_editor_ui as ui
    from .havok_fresh_export import blender_spec

    if root.mode!='OBJECT':
        raise ValueError('Switch Havok root to Object Mode for Multi export')
    if str(root.get('hk_fresh_geometry_mode','CONVEX')).upper()!='CONVEX':
        raise ValueError('Multi TAG0 currently requires CONVEX/Part geometry; region ownership for SURFACES is not implemented')
    for prop in ('hk_fresh_visual_path','hk_fresh_primitives_path'):
        if str(root.get(prop,'') or '').strip():
            raise ValueError('Multi TAG0 does not yet validate multiple visual palettes; clear root '+prop+' and validate each module separately')
    allb=[o for o in root.children_recursive if o.get('hk_editor_kind')=='BODY']
    bodies=[o for o in allb if ui.motion_type(o)==2]
    unsupported=[o.name for o in allb if ui.motion_type(o)!=2]
    if unsupported:
        raise ValueError('Multi TAG0 cannot serialize extra independent Static/Kinematic Blender Bodies yet; no body will be dropped silently: '+', '.join(unsupported[:12]))
    if not 2<=len(bodies)<=12:
        raise ValueError('Multi TAG0 needs 2..12 Dynamic Bodies; found %d'%len(bodies))
    modules=[];scenes=[]
    for i,body in enumerate(sorted(bodies,key=lambda x:x.name)):
        spec,scene=blender_spec(root,body_override=body)
        if spec.pop('export_mode')!='DESTRUCTIBLE':
            raise ValueError('Multi TAG0 requires Dynamic Body for every module')
        mod=str(body.get('hk_fresh_module') or body.get('hk_author_module') or '').strip()
        if not mod:
            candidate=str(body.get('hk_author_label') or body.name).strip()
            mod=candidate if _MODULE_RE.fullmatch(candidate) else 'ares_module_%02d'%(i+1)
        spec['module']=mod
        modules.append(spec)
        scenes.append({'body':body.name,'module':mod,'parts':scene['parts']})
    raw,report=build_multi(modules)
    report['blender_bodies']=scenes
    report['limits']=[
        'Each Dynamic Body becomes one independent NamedVariant with five native resources',
        '2..12 independent Dynamic Bodies, 1..16 convex Parts per Body',
        'Per-module flat fracture graph and separate 0..N-1 BoneInfo palette',
        'Extra authored Static/Kinematic Bodies are rejected, not discarded',
        'Visual/primitives are not authored or validated for multiple variants',
        'Embedded Havok 2020.2 TYPE/native-default recipes remain necessary',
        'Game runtime loading not yet validated for generated multi-module TAG0',
    ]
    output=Path(filepath).resolve()
    if output.suffix.lower()!='.havok':
        raise ValueError('Multi TAG0 output must have a .havok extension')
    output.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix='.ares_multi_',suffix='.havok.tmp',dir=str(output.parent))
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(raw);f.flush();os.fsync(f.fileno())
        if output.is_file():
            import shutil
            old=output.read_bytes()
            backup=Path(str(output)+'.'+hashlib.sha256(old).hexdigest()[:12]+'.bak')
            if not backup.exists():shutil.copy2(output,backup)
        os.replace(tmp,output)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
    Path(str(output)+'.manifest.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf8')
    return report
