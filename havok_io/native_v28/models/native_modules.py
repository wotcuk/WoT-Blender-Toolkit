"""WoT module/resource packing. All input graphs are compiled from semantic data.
No source ITEMs are copied. System-local body and material indices stay local.
"""
import copy
from . import WoT_Havok_Serializer_V1 as ser
from .native_motion_model import row_values
from .native_asset_compiler import compile_asset, choose_schema
from .native_body_model import wrap_resources
from .native_reference_validate import validate_references

ROLES=('collision','physics','trigger','dash','destruction')
RESOURCE_NAMES={'collision':'Collision Physics Data','physics':'Physics Physics Data','trigger':'Trigger Physics Data','dash':'Dash Physics Data'}


def inventory(m):
    def row(i,e=0):return row_values(m,i,e)
    def typ(i):return m['types'][m['records'][i]['type']]['name']
    def rows(i):return [row(i,e) for e in range(m['records'][i]['count'])] if i else []
    def text(i):return bytes(x['$']&255 for x in rows(i)).rstrip(b'\0').decode('utf8','surrogateescape') if i else ''
    out=[]
    if typ(1)!='hkRootLevelContainer':raise ValueError('Unexpected resource root')
    for variant in rows(row(1)['$.namedVariants']):
        c=row(variant['$.variant']);resources=[]
        for h in rows(c['$.resourceHandles']):
            a=row(h['$']);i=a['$.variant'];t=typ(i);s=[]
            if t=='hknpPhysicsSystemData':s=[i]
            elif t=='hkndDestructionSystemData':s=[r['$'] for r in rows(row(row(i)['$.physicsData'])['$.systemDatas'])]
            systems=[]
            for j in s:
                b=row(j)['$.bodyCinfos'];systems.append(dict(item=j,body_array=b,bodies=[dict(element=e,name=text(x['$.name']),shape=x['$.shape'],motion_type=x['$.motionType']) for e,x in enumerate(rows(b))]))
            resources.append(dict(name=text(a['$.name']),type=t,item=i,systems=systems))
        out.append(dict(name=text(variant['$.name']),resources=resources))
    return out


def compile_modules(modules):
    """List of {name, collision?, physics?, destruction?} semantic assets.
    collision or physics is required to provide HKBodyFlagsData; the collision
    system is authoritative if both are present. Destruction uses its own scene.
    Module and resource labels follow the observed WoT root convention.
    """
    modules=list(modules);names=[x['name'] for x in modules]
    if not names or len(set(names))!=len(names) or any(not isinstance(n,str) or not n or '\0' in n for n in names):raise ValueError('Invalid/duplicate module names')
    original_modules=modules
    from .native_auto_primitive import optimize,requires_polygon
    modules=[];primitive_reports={}
    for mod in original_modules:
        curved=not any(requires_polygon(mod[r]) for r in ROLES if r in mod)
        planar=not any(mod[r].get('destruction') or any(b['motionType']!=0 for b in mod[r]['bodies'].values()) for r in ROLES if r in mod)
        new=dict(mod)
        for role in ROLES:
            if role in mod:
                new[role],primitive_reports[mod['name'],role]=optimize(mod[role],curved=curved,planar=planar)
        modules.append(new)
    return _compile_modules(modules, names, primitive_reports, original_modules)


def _compile_modules(modules,names,primitive_reports,original_modules):
    jobs=[];union={'shapes':{},'bodies':{},'allow_schema_extension':True}
    for mod in modules:
        if set(mod)-({'name'}|set(ROLES)) or not ('collision' in mod or 'physics' in mod):raise ValueError('Module requires collision or physics resource')
        for role in ROLES:
            if role not in mod:continue
            a=mod[role]
            if bool(a.get('destruction'))!=(role=='destruction'):raise ValueError('Incorrect resource role '+role)
            if 'schema' in a:raise ValueError('Module packer chooses shared schema')
            idx=len(jobs);jobs.append((mod['name'],role,a))
            union['shapes'].update({(idx,k):v for k,v in a['shapes'].items()});union['bodies'].update({(idx,k):v for k,v in a['bodies'].items()})
            if a.get('drag_profiles'):union['drag_profiles']=True
            if a.get('pro_piece_metadata'):union['pro_piece_metadata']=True
            if a.get('destruction'):
                d=union.setdefault('destruction',{'owners':{}});d['owners'].update({(idx,k):v for k,v in a['destruction']['owners'].items()})
                for key in ('meshes','debris','world_filter'):
                    if a['destruction'].get(key):d[key]=True
    try:schema=choose_schema(union,with_report=True)
    except ValueError:
        if any(primitive_reports.values()):
            print('[Havok Auto Primitive] Conversion skipped: shared native TYPE schema unavailable; preserving original shapes.')
            return _compile_modules(original_modules,names,{},original_modules)
        raise
    combined=None;by={n:{} for n in names};reports={n:{} for n in names}
    for name,role,a in jobs:
        raw,report=compile_asset(a,_shared_schema=schema);report['auto_primitives']=primitive_reports.get((name,role),{});m=ser.decode(raw);src=inventory(m)
        if len(src)!=1:raise ValueError('Expected one compiled variant')
        if combined is None:combined={k:copy.deepcopy(m[k]) for k in ('types','meta','layouts')};combined.update(records={},order=[])
        # All graphs use the identical TYPE declaration set, and only ITEM refs
        # are rebased; never rebase body ordinals or other domain indices.
        if ser.schema_encode(m['types'],m['meta'])!=ser.schema_encode(combined['types'],combined['meta']):raise ValueError('Shared TYPE mismatch')
        offset=len(combined['records']);mapping={i:offset+j+1 for j,i in enumerate(sorted(m['records']))}
        combined['layouts'].update(m['layouts'])
        for i in m['order']:
            r=copy.deepcopy(m['records'][i]);
            for f,c in zip(m['layouts'][r['type']],r['columns']):
                if f[2].endswith('_ref'):c[:]=[mapping[x] if x else 0 for x in c]
            combined['records'][mapping[i]]=r;combined['order'].append(mapping[i])
        by[name][role]={r['type']:mapping[r['item']] for r in src[0]['resources']};reports[name][role]=report
    variants=[]
    for name in names:
        r=by[name];flags=r.get('collision',r.get('physics'))['HKBodyFlagsData'];handles=[]
        if 'collision' in r:handles.append(('Collision Physics Data',r['collision']['hknpPhysicsSystemData']))
        handles.append(('HKBodyFlagsData',flags))
        for role in ('physics','trigger','dash'):
            if role in r:handles.append((RESOURCE_NAMES[role],r[role]['hknpPhysicsSystemData']))
        if 'destruction' in r:
            d=r['destruction'];handles.append(('hkndDestructionSystemData',d['hkndDestructionSystemData']))
            if 'hkndIntegrationUtil::MeshInfo' in d:handles.append(('hkndIntegrationUtil::MeshInfo',d['hkndIntegrationUtil::MeshInfo']))
        variants.append(dict(name=name,resources=handles))
    packed,_=wrap_resources(combined,variants);raw=ser.encode(packed);check=ser.decode(raw)
    if ser.encode(check)!=raw:raise ValueError('Module round-trip failed')
    from .native_piece_export import validate_generated_bindings
    bindings=validate_generated_bindings(check,modules)
    from .native_pro_piece_metadata import verify_piece_metadata
    piece_metadata=verify_piece_metadata(check,modules)
    return raw,dict(piece_metadata_verified=piece_metadata,modules=inventory(check),reports=reports,items=len(check['records']),reference_count=validate_references(check),bone_bindings_verified=bindings,runtime_verified=False)


def inventory_reader(rd):
    """Fast existing MeshReader import path, no second full DATA reflection."""
    def ref(o,k):return rd.ref(o,k)
    def text(i):
        if not i:return ''
        v=rd.read(i)
        if isinstance(v,bytes):return v.rstrip(b'\0').decode('utf8','surrogateescape')
        return bytes((x&255 for x in v)).rstrip(b'\0').decode('utf8','surrogateescape')
    def arr(i):return rd.read(i) if i else []
    def typ(i):return rd.item(i)['type']
    out=[]
    for variant in arr(ref(rd.read(1)[0],'namedVariants')):
        c=rd.read(ref(variant,'variant'))[0];resources=[]
        for hp in arr(ref(c,'resourceHandles')):
            h=rd.read(hp['item_ref'])[0];i=ref(h,'variant');t=typ(i);systems=[]
            ids=[i] if t=='hknpPhysicsSystemData' else [x['item_ref'] for x in arr(ref(rd.read(ref(rd.read(i)[0],'physicsData'))[0],'systemDatas'))] if t=='hkndDestructionSystemData' else []
            for j in ids:
                b=ref(rd.read(j)[0],'bodyCinfos');systems.append(dict(item=j,body_array=b,bodies=[dict(element=e,name=text(ref(x,'name')),shape=ref(x,'shape'),motion_type=x['motionType']) for e,x in enumerate(arr(b))]))
            resources.append(dict(name=text(ref(h,'name')),type=t,item=i,systems=systems))
        out.append(dict(name=text(ref(variant,'name')),resources=resources))
    return out


def partition_asset(asset, layout):
    """Explicit live Body-to-resource assignments. A Body is assigned once.
    No guessing from names, and no importing source ITEM IDs into a new graph.
    """
    assigned=set();result=[];d=asset.get('destruction',{});assigned_owners=set()
    for module in layout:
        out={'name':module['name']}
        if set(module)-({'name'}|set(ROLES)):raise ValueError('Unknown module layout key')
        for role in ROLES:
            if role not in module:continue
            bids=module[role]
            if not bids or len(set(bids))!=len(bids) or set(bids)&assigned or not set(bids)<=set(asset['bodies']):raise ValueError('Duplicate, empty or unknown Body assignment')
            assigned.update(bids);a=copy.deepcopy(asset);a['name']=module['name'];a['bodies']={k:a['bodies'][k] for k in bids};a.pop('destruction',None)
            owners={k:v for k,v in d.get('owners',{}).items() if v['body'] in bids}
            if role=='destruction':
                if not owners:raise ValueError('Destruction resource has no owner')
                a['destruction']=dd=copy.deepcopy(d);dd['owners']=copy.deepcopy(owners);assigned_owners.update(owners)
                dd['meshes']=[]
                for mesh in d.get('meshes',[]):
                    present=[oid in owners for oid,pid in mesh]
                    if any(present) and not all(present):raise ValueError('Bone palette crosses resources')
                    if all(present):dd['meshes'].append(mesh)
                dd['debris']=[c for c in d.get('debris',[]) if c['owner'] in owners]
            elif owners:raise ValueError('Fracture Body assigned outside destruction resource')
            keep=set()
            def visit(sid):
                if sid in keep:return
                keep.add(sid);s=a['shapes'][sid]
                for instance in s.get('instances',[]):visit(instance['shape'])
                policy=s.get('shape_mass_cache')
                if isinstance(policy,dict):
                    for child in policy.get('sum_parts',[]):visit(child['shape'])
            for b in a['bodies'].values():
                if b.get('shape') is not None:visit(b['shape'])
            for o in owners.values():
                for p in o['parts']:
                    if p['shape'] is not None:visit(p['shape'])
            a['shapes']={k:v for k,v in a['shapes'].items() if k in keep};out[role]=a
        result.append(out)
    if assigned!=set(asset['bodies']) or assigned_owners!=set(d.get('owners',{})):raise ValueError('Unassigned Body or destruction owner')
    return result
