"""Profile catalog and typed native assignments, independent of Blender UI."""
import math, struct
from .havok_editor_graph import inspect, ref, name
from .havok_full_graph import read_layout, read_element, fields_for_element, encode_value
from .havok_native_bodies import MOTION_FIELDS
from .havok_stage10_dynamic import GrowingTagfile
from .wot_havok_scanner import all_members

KINDS={'MOTION':'hknpMotionProperties','CONTACT':'hknpMaterial','DESTRUCTION':'hkFreeListArrayElement<tVALUE_TYPE=hkndMaterial>'}
# Sleep is expressed as native motion deactivation thresholds and pass count.
# The global world enableDeactivation flag is NOT a per-material property.
MOTION_SLEEP_FIELDS=('deactivationSettings.maxDistSqrd','deactivationSettings.maxRotSqrd',
                     'deactivationSettings.invBlockSize','deactivationSettings.numDeactivationFrequencyPasses')
CONTACT_ENUM_FIELDS=('frictionCombinePolicy','restitutionCombinePolicy')
FIELDS={'MOTION':set(dict(MOTION_FIELDS)),
        'CONTACT':{'dynamicFriction','staticFriction','restitution','maxContactImpulse','fractionOfClippedImpulseToApply',*CONTACT_ENUM_FIELDS},
        'DESTRUCTION':{'density','destructionRadius','elasticity','breakingStrength','yieldStrength'}}
DEFAULTS={'MOTION':{'gravityFactor':1.,'timeFactor':1.,'linearDamping':0.,'angularDamping':0.,'maxLinearSpeed':200.,'maxAngularSpeed':100.},'CONTACT':{'dynamicFriction':.5,'staticFriction':.5,'restitution':0.},'DESTRUCTION':{'density':500.,'destructionRadius':0.,'elasticity':200.,'breakingStrength':1.,'yieldStrength':0.}}
# Take the extra defaults from the same native compiler defaults, not guesses.
from pathlib import Path
import json
_native_defaults=json.loads((Path(__file__).parent.parent/'native_v28'/'authoring_defaults.json').read_text(encoding='utf8'))
for _kind,_section,_fields in (('MOTION','motion',MOTION_SLEEP_FIELDS),('CONTACT','dynamic_contact',CONTACT_ENUM_FIELDS+('maxContactImpulse','fractionOfClippedImpulseToApply'))):
    DEFAULTS[_kind].update({k:_native_defaults[_section]['$.'+k] for k in _fields})
INTEGER_FIELDS=frozenset(CONTACT_ENUM_FIELDS+('deactivationSettings.numDeactivationFrequencyPasses','fullCastSettings.maxIterations'))
def pid(kind,item,element):return '%s_%d_%d'%(kind,item,element)
def catalog(raw):
    rd,g=inspect(raw); layout=read_layout(raw); profiles={}; owners={}; libs={}; ambiguous=set()
    def add(kind,i,limit=None):
        if not i:return
        it=rd.item(i)
        if it['signature']!=KINDS[kind]:return
        for e in range(it['count'] if limit is None else limit):
            k=pid(kind,i,e)
            native_name=name(rd,ref(rd.read(i)[e],'name')) if kind=='CONTACT' else ''
            profiles[k]={'kind':kind,'item':i,'element':e,'native_name':native_name,'name':native_name or 'Profile %d'%e,'values':{f['path']:f['value'] for f in read_element(raw,i,e,layout,True) if f['path'] in FIELDS[kind] and f['value'] is not None}}
    for it in rd.items[1:]:
        if it['type']=='hknpPhysicsSystemData':
            for e,s in enumerate(rd.read(it['index'])):
                bi=ref(s,'bodyCinfos');mi=ref(s,'motionProperties');ma=ref(s,'materials')
                add('MOTION',mi);add('CONTACT',ma)
                if bi:
                    if bi in owners or bi in ambiguous:
                        ambiguous.add(bi);owners.pop(bi,None)
                    else:owners[bi]={'system':[it['index'],e],'MOTION':mi,'CONTACT':ma}
        elif it['type']=='hkndMaterialLibrary':
            for e,s in enumerate(rd.read(it['index'])):
                arr=s['materials'];i=ref(arr,'elements');n=arr['numAllocated']
                if i and 0<=n<=rd.item(i)['count'] and (arr['firstFree']==n or (n==rd.item(i)['count'] and arr['firstFree']==-1)):
                    add('DESTRUCTION',i,n);libs[i]=[it['index'],e]
    # Determine piece library even for a compound root with no explicit material.
    for it in rd.items[1:]:
        if it['type']!='hkndDestructionSystemData':continue
        for ds in rd.read(it['index']):
            lib=rd.read(ref(ds,'mtlLibrary'));di=ref(lib[0]['materials'],'elements') if len(lib)==1 else 0
            if di not in libs:continue
            for db in rd.read(ref(ds,'bodyCinfos')):
                for inst in rd.read(ref(db,'hInstance')):
                    for h in rd.read(ref(inst,'hierarchy')):
                        pi=ref(h,'fracturePieces')
                        if pi:owners['P%d'%pi]={'DESTRUCTION':di}
    return rd,g,profiles,owners,libs

def patch_profiles(raw, profiles, bindings, values):
    """bindings: (kind,item,element)->profile key or NONE. Only proven native links."""
    rd,g,original,owners,libs=catalog(raw);layout=read_layout(raw);w=GrowingTagfile(raw); changed=False
    arrays={}; allocated={}; freecounts={}; newmotion={}; target_cache={}; verification=[]
    def desc(i,e,path):
        return next(f for f in fields_for_element(layout,i,e) if f['path']==path)
    def modify(i,e,path,val):
        nonlocal changed
        f=desc(i,e,path);b=encode_value(f,val)
        if raw[f['offset']:f['offset']+len(b)]!=b:w.modify(f['offset'],b,path);changed=True
    def array(i):
        it=rd.item(i);start=it['data_offset_absolute'];return arrays.setdefault(i,bytearray(raw[start:start+it['count']*it['stride_bytes']]))
    def record_bytes(key):
        p=profiles[key];base=original.get(key) or original.get(p.get('base'))
        if not base:raise ValueError('New profile needs a verified source template: '+p['name'])
        i,e=base['item'],base['element'];it=rd.item(i);start=it['data_offset_absolute']+e*it['stride_bytes'];data=bytearray(raw[start:start+it['stride_bytes']])
        for field,val in values[key].items():
            if field not in FIELDS[p['kind']] or not math.isfinite(float(val)):raise ValueError('Invalid profile field '+field)
            if field in {'density','destructionRadius','elasticity','breakingStrength','yieldStrength','dynamicFriction','staticFriction','linearDamping','angularDamping','maxLinearSpeed','maxAngularSpeed'} and val<0:raise ValueError('Negative '+field)
            if field=='restitution' and not 0<=val<=1:raise ValueError('Restitution outside [0,1]')
            f=desc(i,e,field);b=encode_value(f,val);off=f['offset']-start;data[off:off+len(b)]=b
        return base,bytes(data)
    # Existing edits applied to destination arrays before cloning; don't relocate unless necessary.
    for k,p in original.items():
        if k not in profiles:continue
        for field,val in values[k].items():
            if val!=profiles[k]['values'].get(field):
                record_bytes(k) # validate all fields
                modify(p['item'],p['element'],field,val)
    # Material and motion arrays are local to each physics system. Copy records across tables instead of reusing numeric IDs.
    for (kind,i,e),key in bindings.items():
        if kind=='DESTRUCTION':
            dest=owners.get('P%d'%i,{}).get(kind);field='materialId.value';none=0xffffffff
        else:
            dest=owners.get(i,{}).get(kind);field='motionPropertiesId' if kind=='MOTION' else 'materialId';none=65535
        if dest is None:raise ValueError('No verified profile owner for %s %s:%s'%(kind,i,e))
        if key=='NONE':
            if kind=='CONTACT':
                if rd.read(i)[e].get('materialId')==65535:continue
                raise ValueError('Body %d:%d: choose a Contact profile; native None is not verified.'%(i,e))
            if kind=='MOTION' and rd.read(i)[e].get('motionType')!=0:raise ValueError('Body %d:%d: choose Motion profile or switch to Static.'%(i,e))
            if kind=='DESTRUCTION' and rd.read(i)[e].get('parentId',{}).get('value')!=65535:raise ValueError('Piece %d:%d: assign Destruction profile; None on a leaf is not verified.'%(i,e))
            modify(i,e,field,none);verification.append((i,e,field,none));continue
        if key not in profiles or profiles[key]['kind']!=kind:raise ValueError('Invalid profile selection')
        base,data=record_bytes(key);src=base['item'];p=profiles[key]
        if key in original and src==dest:mid=base['element']
        else:
            cache=(kind,dest if dest else tuple(owners[i]['system']),key)
            if cache in target_cache:mid=target_cache[cache]
            elif not dest:
                if kind!='MOTION':raise ValueError('Missing native profile table')
                si,se=owners[i]['system'];system=(si,se);a=newmotion.setdefault(system,{'template':src,'data':bytearray(),'keys':{}})
                if rd.item(src)['type_index']!=rd.item(a['template'])['type_index']:raise ValueError('Motion type mismatch')
                mid=len(a['data'])//len(data);a['data'].extend(data);target_cache[cache]=mid
            else:
                if rd.item(dest)['type_index']!=rd.item(src)['type_index']:raise ValueError('Profile table type mismatch')
                it=rd.item(dest);stride=it['stride_bytes'];a=array(dest)
                if kind=='DESTRUCTION':
                    li,le=libs[dest];lib=rd.read(li)[le]['materials'];mid=freecounts.get(dest,lib['numAllocated'])
                    if mid>=it['count']:
                        if mid!=len(a)//stride:raise ValueError('Invalid destruction library growth')
                        a.extend(data)
                    else:
                        slot=rd.read(dest)[mid];expected=mid+1 if mid+1<it['count'] else 0xffffffff
                        if slot['density']!=-1 or slot['flags']!=expected or lib['firstFree']!=lib['numAllocated']:raise ValueError('Unknown destruction freelist layout')
                        a[mid*stride:(mid+1)*stride]=data
                    freecounts[dest]=mid+1
                else:
                    mid=len(a)//stride
                    if mid>=65535:raise ValueError('Profile table full')
                    a.extend(data)
                target_cache[cache]=mid
        modify(i,e,field,mid);verification.append((i,e,field,mid))
    for dest,n in freecounts.items():
        li,le=libs[dest];modify(li,le,'materials.numAllocated',n);modify(li,le,'materials.firstFree',n if n<len(arrays[dest])//rd.item(dest)['stride_bytes'] else -1)
    for (si,se),a in newmotion.items():
        it=rd.item(a['template']);idx=w.append_item(it['type_index'],bytes(a['data']),len(a['data'])//it['stride_bytes'],it['flags'])
        sysit=rd.item(si);members=[m for m in all_members(rd.types[sysit['type_index']],rd.types) if m['name']=='motionProperties']
        if len(members)!=1:raise ValueError('Motion array pointer not resolved')
        off=sysit['data_offset_absolute']+se*sysit['stride_bytes']+members[0]['offset']
        if struct.unpack_from('<I',raw,off)[0]!=0:raise ValueError('Motion array not empty')
        w.modify(off,struct.pack('<I',idx),'Motion table reference');changed=True
    # Include in-place profile field edits in relocated arrays.
    for i,a in arrays.items():
        it=rd.item(i);base=it['data_offset_absolute'];end=base+it['count']*it['stride_bytes']
        for patch in w.patches:
            off=patch['original_absolute'];b=bytes.fromhex(patch['after'])
            if base<=off<end:a[off-base:off-base+len(b)]=b
        w.relocate(i,bytes(a),len(a)//it['stride_bytes']);changed=True
    out=w.produce() if changed else raw
    _,_,after,_,_=catalog(out);lay=read_layout(out)
    for i,e,field,val in verification:
        f=next(f for f in fields_for_element(lay,i,e) if f['path']==field)
        if out[f['offset']:f['offset']+f['size']]!=encode_value(f,val):raise ValueError('Profile binding round-trip failed')
    return out
