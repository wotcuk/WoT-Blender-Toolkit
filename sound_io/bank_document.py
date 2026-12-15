"""Full bank document: preserve chunk order and independent source/media data.
This offline API is intentionally separate from Blender's event extraction exporter.
"""
import hashlib, struct
from collections import Counter
from . import wwise_offline_core as core
from . import v150_full as full
from . import v150_extended as ext

def decode_bank(data):
    b=core.Bank(data);chunks=[]
    for c in b.chunks:
        row={'tag':c.tag}
        if c.tag=='HIRC':
            row['objects']=[full.decode_hirc(o.type_id,o.payload,o.object_id,b) for o in b.hirc_objects()]
            row['original_id_counts']=dict(Counter(str(o.object_id) for o in b.hirc_objects()))
        elif c.tag in ext.CHUNKS:
            d=ext.decode(c.tag,c.payload)
            if not d['complete']:raise ValueError(c.tag+': '+d['error'])
            row['values']=d['values']
        elif c.tag=='BKHD':row['header']=b.header.as_dict()
        elif c.tag=='DIDX':row['entries']=[dict(media_id=x.media_id,offset=x.offset,size=x.size) for x in b.didx_entries()]
        else:row['payload_hex']=c.payload.hex()
        chunks.append(row)
    return dict(version=b.header.version,bank_id=b.header.bank_id,sha256=hashlib.sha256(data).hexdigest(),chunks=chunks)

def encode_bank(doc):
    if doc['version']!=150:raise ValueError('only Wwise v150 supported')
    chunks=[]
    for row in doc['chunks']:
        tag=row['tag']
        if tag=='HIRC':
            objects=[];seen=Counter()
            for i,rec in enumerate(row['objects']):
                oid=rec['object_id']
                seen[str(oid)]+=1
                if seen[str(oid)]>max(1,row.get('original_id_counts',{}).get(str(oid),0)):raise ValueError(f'new duplicate HIRC ID {oid}')
                objects.append(core.HircObject(rec['type_id'],oid,full.encode_hirc(rec),i))
            payload=core.serialize_hirc(objects)
        elif tag=='BKHD':
            h=row['header'];vals=[h['version'],h['bank_id'],h['language_id'],h['alt_values']]
            if h['encrypted']:
                keys=[int(x,16) for x in h['xor_words']];vals=[v^k for v,k in zip(vals,keys)]
            payload=struct.pack('<6I',*vals,h['project_id'],h['bank_type'])+bytes.fromhex(h['bank_hash_hex'])+bytes.fromhex(h['padding_hex'])
        elif tag=='DIDX':payload=b''.join(struct.pack('<III',e['media_id'],e['offset'],e['size']) for e in row['entries'])
        elif 'values' in row:payload=ext.encode(tag,row['values'])
        else:payload=bytes.fromhex(row['payload_hex'])
        chunks.append(core.Chunk(tag,payload,0))
    out=b''.join(c.to_bytes() for c in chunks);b=core.Bank(out);b.hirc_objects();b.media()
    return out
