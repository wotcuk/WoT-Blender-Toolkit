"""Source-backed Havok editor data. No Blender dependency.
Raw primitive tags are not interpreted as armour thickness or contact material IDs.
"""
import struct
from collections import defaultdict
from .havok_stage6_codec import MeshReader
from .havok_full_graph import read_layout, read_element, fields_for_element
from .havok_stage10_dynamic import GrowingTagfile
from .havok_native_bodies import BODY_FIELDS, MOTION_FIELDS


def ref(o,k):
    v=o.get(k,{})
    return v.get('item_ref',0) if isinstance(v,dict) else 0


def name(rd,i):
    if not i:return ''
    if rd.item(i)['type']!='char':return ''
    return bytes(x&255 for x in rd.read(i)).split(b'\0',1)[0].decode('utf8','replace')


def section_tags(rd,m,si):
    s=m['sections'][si]; n=s['numPrimitives']; r=ref(m['tree'],'primitiveDataRuns')
    if not r or not s['numDataRuns']:return None
    if rd.item(r)['type']!='hkcdDefaultStaticMeshTree::PrimitiveDataRun':return None
    runs=rd.read(r); start=s['firstDataRunIndex']; count=s['numDataRuns']
    if start<0 or start+count>len(runs):return None
    tags=[None]*n
    for run in runs[start:start+count]:
        v,a,b=(run[k] for k in ('value','index','count'))
        if not 0<=v<=65535 or not 0<=a<a+b<=n or any(x is not None for x in tags[a:a+b]):return None
        tags[a:a+b]=[v]*b
    return tags if all(x is not None for x in tags) else None


def all_tags(rd):
    result={}
    for m in rd.meshes():
        for si in range(len(m['sections'])):
            key=(m['data_item'],m['element'],si)
            try:result[key]=section_tags(rd,m,si)
            except (ValueError,TypeError,KeyError,IndexError,RuntimeError):result[key]=None
    return result


def rewrite_tags(raw, changes):
    """Only existing raw tags from the same mesh; append independent run ranges.
    Changes keyed by (data ITEM, element, section) with full primitive tag arrays.
    No geometry or shape-tag codec tables are modified.
    """
    if not changes:return raw
    rd=MeshReader(raw);layout=read_layout(raw);gw=GrowingTagfile(raw)
    meshes={(m['data_item'],m['element']):m for m in rd.meshes()}
    tables={}; touched=set()
    for key, tags in sorted(changes.items()):
        m=meshes[key[:2]]; si=key[2]; s=m['sections'][si]
        old=section_tags(rd,m,si)
        if old is None or len(tags)!=len(old):raise ValueError('Unknown or changed primitive tag layout')
        if list(tags)==old:continue
        allowed={t for j in range(len(m['sections'])) for t in (section_tags(rd,m,j) or [])}
        if any(type(t)!=int or t not in allowed for t in tags):raise ValueError('Use an existing raw tag from this collision mesh')
        runref=ref(m['tree'],'primitiveDataRuns'); secitem=m['refs']['sections']
        it=rd.item(runref)
        if it['stride_bytes']!=4:raise ValueError('Unsupported run stride')
        fields={f['path']:f for f in fields_for_element(layout,runref,0)}
        base=it['data_offset_absolute']
        if any(fields[k]['offset']-base!=off or fields[k]['size']!=size for k,off,size in [('value',0,2),('index',2,1),('count',3,1)]):raise ValueError('Unsupported run reflection')
        arr=tables.setdefault(runref,bytearray(raw[base:base+it['count']*4]))
        first=len(arr)//4; new=[]; p=0
        while p<len(tags):
            end=p+1
            while end<len(tags) and tags[end]==tags[p]:end+=1
            new.append(struct.pack('<HBB',tags[p],p,end-p));p=end
        arr.extend(b''.join(new))
        if (secitem,si) in touched:raise ValueError('Shared section record')
        # Shared section arrays must not be altered for another mesh.
        if sum(x['refs']['sections']==secitem for x in meshes.values())!=1:raise ValueError('Shared section table')
        touched.add((secitem,si))
        desc={f['path']:f for f in fields_for_element(layout,secitem,si)}
        for k,v in [('firstDataRunIndex',first),('numDataRuns',len(new))]:
            d=desc[k];gw.modify(d['offset'],v.to_bytes(d['size'],'little'),k)
    if not touched:return raw
    for i,arr in tables.items():gw.relocate(i,bytes(arr),len(arr)//4)
    out=gw.produce(); tags_after=all_tags(MeshReader(out)); tags_before=all_tags(rd)
    for key,old in tags_before.items():
        if tags_after[key] != (list(changes[key]) if key in changes else old):
            raise ValueError('Primitive tag roundtrip failed: '+str(key))
    return out


def convex(rd,shape):
    h=shape.get('hull',{}); v=rd.read(ref(h,'vertices')); fs=rd.read(ref(h,'faces')); ix=rd.read(ref(h,'indices'))
    vertices=[tuple(p[k] for k in ('x','y','z')) if isinstance(p,dict) else tuple(p[:3]) for p in v]
    faces=[tuple(ix[f['firstIndex']:f['firstIndex']+f['numIndices']]) for f in fs]
    if not vertices or not faces or any(len(f)<3 or len(set(f))!=len(f) or min(f)<0 or max(f)>=len(vertices) for f in faces):raise ValueError('Unsupported convex hull')
    return vertices,faces


def inspect(raw):
    rd=MeshReader(raw);layout=read_layout(raw); bodies={};motions={};materials={};pieces=[];warnings=[]
    def fields(i,e,allowed):
        return {f['path']:f['value'] for f in read_element(raw,i,e,layout,False) if f['path'] in allowed and f['value'] is not None}
    bodyfields={'mass', 'collisionFilterInfo', 'collisionLookAheadDistance','collisionCntrl','qualityId','activationPriority','extraFlags'} | {k for k,_ in BODY_FIELDS if k.startswith(('linearVelocity[','angularVelocity['))} # structural motion type and quality remain read-only
    motionfields={k for k,_ in MOTION_FIELDS}
    system_bodies=defaultdict(set)
    for it in rd.items[1:]:
        if it['type']!='hknpPhysicsSystemData':continue
        for sys in rd.read(it['index']):
            bi,mi,ma=(ref(sys,k) for k in ('bodyCinfos','motionProperties','materials'))
            if bi:system_bodies[it['index']].add(bi)
            for e,b in enumerate(rd.read(bi)):
                mid=b.get('motionPropertiesId',-1); maid=b.get('materialId',-1)
                motion=(mi,mid) if mi and isinstance(mid,int) and 0<=mid<rd.item(mi)['count'] else None
                material=(ma,maid) if ma and isinstance(maid,int) and 0<=maid<rd.item(ma)['count'] else None
                entry={'item':bi,'element':e,'name':name(rd,ref(b,'name')),'shape':ref(b,'shape'),'motion':motion,'material':material,
                       'position':b.get('position',[0,0,0,0]),'orientation':b.get('orientation',[0,0,0,1]),'motion_type':b.get('motionType'),'shape_type':rd.item(ref(b,'shape'))['type'] if ref(b,'shape') else '',
                       'values':fields(bi,e,bodyfields)}
                bodies[(bi,e)]=entry
                if motion and motion not in motions:motions[motion]={'item':mi,'element':mid,'values':fields(mi,mid,motionfields)}
                if material and material not in materials:materials[material]={'item':ma,'element':maid,'values':fields(ma,maid,{'dynamicFriction','staticFriction','restitution'})}
    # Resolve the destruction system's actual physics scene and body index.
    for it in rd.items[1:]:
        if it['type']!='hkndDestructionSystemData':continue
        for ds in rd.read(it['index']):
            # Separate destruction material namespace, not hknpMaterial.
            library=rd.read(ref(ds,'mtlLibrary')); library_item=0; library_values=[]; active_limit=0
            if len(library)==1:
                arr=library[0].get('materials',{})
                library_item=ref(arr,'elements')
                if library_item and rd.item(library_item).get('signature')=='hkFreeListArrayElement<tVALUE_TYPE=hkndMaterial>':
                    library_values=rd.read(library_item); active_limit=arr.get('numAllocated',0)
            scene=rd.read(ref(ds,'physicsData')); sysrefs=[]
            for sc in scene:
                for item in rd.read(ref(sc,'systemDatas')):
                    if isinstance(item,dict):sysrefs.append(item.get('item_ref',0))
            # Some reflection readers return wrapper refs; no guessing on ambiguity.
            brefs={bi for i in sysrefs for bi in system_bodies.get(i,())}
            for asset_id,db in enumerate(rd.read(ref(ds,'bodyCinfos'))):
                bodykey=(next(iter(brefs)),db['rigidBodyIndex']) if len(brefs)==1 else None
                if bodykey not in bodies:bodykey=None
                for inst in rd.read(ref(db,'hInstance')):
                    transforms=rd.read(ref(inst,'hierarchyFromPieceTransforms'))
                    for hierarchy in rd.read(ref(inst,'hierarchy')):
                        pi=ref(hierarchy,'fracturePieces')
                        for j,p in enumerate(rd.read(pi)):
                            label='Piece %d'%j; uuid=None; bindings=[]
                            for prop in rd.read(ref(p.get('properties',{}),'entries')):
                                obj=ref(prop,'object'); typ=rd.item(obj)['type'] if obj else ''
                                for val in rd.read(obj):
                                    if typ=='hknpDestructionShapeName':label=name(rd,ref(val,'string')) or label
                                    elif typ=='hknpDestructionShapeUuid' and prop.get('key')==3:uuid=val.get('uuid',{}).get('data')
                                    elif typ=='hkndDestructibleMeshBinding':bindings.extend(rd.read(ref(val,'boneBindings')))
                            ss=rd.read(ref(p,'shape')); shape=ref(ss[0],'physicsShape') if len(ss)==1 else 0
                            mid=p.get('materialId',{}).get('value'); destruction_material=None
                            # Only resolve contiguous, demonstrably live entries. Free-list slots
                            # can contain tombstones; never infer a contact material from this ID.
                            if (type(mid)==int and 0<=mid<active_limit<=len(library_values)
                                    and (library[0].get('materials',{}).get('firstFree')==active_limit or (active_limit==len(library_values) and library[0].get('materials',{}).get('firstFree')==-1))
                                    and library_values[mid].get('density',-1)>=0):
                                destruction_material={'item':library_item,'element':mid,'values':{k:library_values[mid][k] for k in ('density','destructionRadius','elasticity','breakingStrength','yieldStrength') if isinstance(library_values[mid].get(k),(float,int))}}
                            pieces.append({'item':pi,'element':j,'asset':asset_id,'body':bodykey,'name':label,'uuid':uuid,'bindings':bindings,
                                           'parent':p.get('parentId',{}).get('value',65535),'shape':shape,
                                           'material_id':mid,'destruction_material':destruction_material,
                                           'transform':transforms[j] if j<len(transforms) else None})
    def dynamic_convex(shape_id, visited=frozenset()):
        if not shape_id or shape_id in visited:return False
        it=rd.item(shape_id)
        if it['count']!=1:return False
        s=rd.read(shape_id)[0]
        if it['type']=='hknpCompoundShape':
            children=[ref(x,'shape') for x in rd.read(ref(s.get('instances',{}),'elements')) if ref(x,'shape')]
            return bool(children) and all(dynamic_convex(x,visited|{shape_id}) for x in children)
        if it['type'] not in {'hknpConvexShape','hknpBoxShape'}:return False
        # The engine can derive body mass distribution from a native convex with
        # existing shape mass properties. Do not assume this for mesh/trigger shapes.
        return any(rd.item(ref(x,'object'))['type']=='hknpShapeMassProperties' for x in rd.read(ref(s.get('properties',{}),'properties')) if ref(x,'object'))
    for key,b in bodies.items():
        owned=[p for p in pieces if p['body']==key and p['parent']==65535 and p['shape']]
        destruction=(b['motion'] in motions and b['values'].get('mass',0)>0 and bool(owned) and not b['shape'])
        normal=bool(b['shape']) and dynamic_convex(b['shape'])
        allowed=b['motion_type'] in (0,2) and (destruction or normal)
        b['motion_switchable']=bool(allowed)
        if allowed:
            desc=fields(b['item'],b['element'],{'motionType'})
            b['motion_switchable']='motionType' in desc
            if b['motion_switchable']:b['values'].update(desc)
        if not b['motion_switchable']:
            b['motion_lock_reason']='No supported dynamic collision shape (compressed mesh or no shape)' if b['shape'] or not owned else 'Destruction body lacks a valid mass/motion setup'
    return rd,{'bodies':list(bodies.values()),'motions':list(motions.values()),'materials':list(materials.values()),'pieces':pieces,'warnings':warnings}
