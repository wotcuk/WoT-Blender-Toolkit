"""Validated fixed-width edits of live destruction-material records."""
import math
from .havok_full_graph import read_layout, fields_for_element, encode_value
from .havok_editor_graph import inspect

FIELDS=('density','destructionRadius','elasticity','breakingStrength','yieldStrength')

def patch_materials(raw, changes):
    if not changes:return raw
    _, graph=inspect(raw)
    live={(d['item'],d['element']):d['values'] for p in graph['pieces'] if (d:=p.get('destruction_material'))}
    layout=read_layout(raw);out=bytearray(raw)
    for key, values in changes.items():
        if key not in live:raise ValueError('Destruction material is not a verified live record: '+str(key))
        item,element=key
        if layout['items'][item]['signature']!='hkFreeListArrayElement<tVALUE_TYPE=hkndMaterial>':raise ValueError('Wrong destruction material type')
        desc={f['path']:f for f in fields_for_element(layout,item,element)}
        for k,v in values.items():
            if k not in FIELDS or k not in live[key] or not math.isfinite(float(v)) or v<0:raise ValueError('Invalid destruction field '+k)
            f=desc[k]
            if f['kind']!='float' or f['size']!=4:raise ValueError('Unexpected destruction field layout')
            out[f['offset']:f['offset']+4]=encode_value(f,v)
    result=bytes(out)
    _, after=inspect(result)
    current={(d['item'],d['element']):d['values'] for p in after['pieces'] if (d:=p.get('destruction_material'))}
    for key,values in changes.items():
        for k,v in values.items():
            if key not in current or not math.isclose(current[key][k],v,rel_tol=1e-6,abs_tol=1e-8):raise ValueError('Destruction material round-trip failed')
    return result


def patch_names(raw,changes):
    """Repoint existing named-record string pointers to new char ITEMs.

    Never relocate the original shared string. Shape data and Piece UUIDs stay
    intact. Only existing reflected hkStringPtr members are changed.
    """
    if not changes:return raw
    import struct
    from .havok_editor_graph import ref,name
    from .havok_stage10_dynamic import GrowingTagfile
    from .wot_havok_scanner import all_members
    rd,graph=inspect(raw);writer=GrowingTagfile(raw)
    pieces={(p['item'],p['element']):p for p in graph['pieces']}
    bodies={(p['item'],p['element']):p for p in graph['bodies']}
    def piece_name_items(p):
        row=rd.read(p['item'])[p['element']]
        return [i for pr in rd.read(ref(row.get('properties',{}),'entries')) if (i:=ref(pr,'object')) and rd.item(i)['type']=='hknpDestructionShapeName']
    seen={}
    for (kind,item,elem),newname in changes.items():
        payload=newname.encode('utf8')+b'\0'
        if not newname or '\0' in newname or len(payload)>4096:raise ValueError('Invalid Havok name')
        if kind=='BODY':
            if (item,elem) not in bodies:raise ValueError('Body name record unresolved')
            target,telem,field=item,elem,'name'
        elif kind=='PIECE':
            if (item,elem) not in pieces:raise ValueError('Piece name record unresolved')
            ids=piece_name_items(pieces[item,elem])
            if len(ids)!=1:raise ValueError('Piece name source ambiguous')
            target,telem,field=ids[0],0,'string'
            if sum(target in piece_name_items(p) for p in pieces.values())!=1:raise ValueError('Shared destruction-name object: cannot independently rename')
        else:raise ValueError('Only named Body/Piece records have native names')
        it=rd.item(target);r=rd.read(target)[telem];old=ref(r,field)
        if not old or rd.item(old)['type']!='char':raise ValueError('No existing name string pointer')
        if name(rd,old)==newname:continue
        members=[m for m in all_members(rd.types[it['type_index']],rd.types) if m['name']==field and m['type']=='hkStringPtr']
        if len(members)!=1:raise ValueError('Unknown string pointer layout')
        off=it['data_offset_absolute']+telem*it['stride_bytes']+members[0]['offset']
        if struct.unpack_from('<I',raw,off)[0]!=old:raise ValueError('String reference encoding mismatch')
        if off in seen:raise ValueError('Shared string pointer edit')
        seen[off]=newname
        char=rd.item(old);new=writer.append_item(char['type_index'],payload,len(payload),char['flags'])
        writer.modify(off,struct.pack('<I',new),'Native name '+newname)
    if not seen:return raw
    result=writer.produce();_,g=inspect(result)
    after={(kind,r['item'],r['element']):r['name'] for kind,rows in [('BODY',g['bodies']),('PIECE',g['pieces'])] for r in rows}
    for k,v in changes.items():
        if after.get(k)!=v:raise ValueError('Havok name round-trip mismatch')
    return result
