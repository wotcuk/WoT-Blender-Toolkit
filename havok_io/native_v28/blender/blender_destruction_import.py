"""Imported destruction semantic topology preparation; not export-ready.
Source indices are lookup provenance, never fresh native references.
"""
import json, struct
import numpy as np
from .havok_io.havok_export_geometry import unpack_vector, decode_axes
from .havok_io.havok_fracture_compiler import rotation_matrix
from .native_modules import inventory
from .native_motion_model import row_values as value
from .native_fracture_materials import inspect_library
from .havok_io.havok_fracture_compiler import validate, topology, NIL16, NIL32
from .blender_import_model import collect, compiler_profile
from .blender_data import load_native
KEY='hk_v40_destruction_plan'

def inspect(model):
    def rows(i):return [value(model,i,j) for j in range(model['records'][i]['count'])] if i else []
    def typ(i):return model['types'][model['records'][i]['type']]['name'] if i else None
    def label(i):return bytes(x['$']&255 for x in rows(i)).rstrip(b'\0').decode('utf8','surrogateescape') if i else ''
    def idx(i,n,nil):
        if i==nil:return None
        if not 0<=i<n:raise ValueError('Invalid destruction index %s / %s'%(i,n))
        return i
    result=[]
    for module in inventory(model):
        ds=[r for r in module['resources'] if r['type']=='hkndDestructionSystemData']
        if not ds:continue
        if len(ds)!=1:raise ValueError('Multiple destruction resources in one module')
        resource=ds[0];d=value(model,resource['item']);owners=[];blockers=[]
        lib=d['$.mtlLibrary'];ar,n,cap=inspect_library(model,lib)
        materials={f'DESTRUCTION_{ar}_{i}':v for i,v in enumerate(rows(ar)[:n])}
        w=value(model,d['$.physicsData'])['$.worldCinfo'];world=value(model,w) if w else None
        if len(resource['systems'])!=1:blockers.append('multiple destruction physics systems')
        if d['$.bodyClones']:blockers.append('body clones')
        if d['$.triSourceManager'] and value(model,d['$.triSourceManager'])['$.triSources']:blockers.append('triangle sources')
        for oi,o in enumerate(rows(d['$.bodyCinfos'])):
            oid=f'{module["name"]}:owner:{oi}';bi=o['$.rigidBodyIndex'];body=None
            if bi>=0 and len(resource['systems'])==1:
                sy=resource['systems'][0];idx(bi,len(sy['bodies']),-1);body=[sy['body_array'],bi]
            owner=dict(id=oid,body_source=body,name=label(o['$.name']),flags=o['$.flags'],userData=o['$.userData'],controller=int(o['$.controller']),uuid=[o[f'$.uuid.data[{i}]'] for i in range(4)],parts=[],connections=[])
            owners.append(owner)
            if not o['$.hInstance']:
                continue
            inst=value(model,o['$.hInstance']);h=value(model,inst['$.hierarchy']);pa=h['$.fracturePieces'];pr=rows(pa);tr=rows(inst['$.hierarchyFromPieceTransforms']);cr=rows(h['$.connections']);count=len(pr)
            if len(tr)!=count or h['$.mtlLibrary']!=lib:raise ValueError('Invalid hierarchy transforms/library')
            if h['$.firstFreePieceId']!=NIL16 or h['$.firstFreeConnectionId.value']!=NIL32 or h['$.numLods']!=1:blockers.append('hierarchy freelist or multiple LODs')
            rawparts=[{k:p['$.'+k+'.value'] for k in ('parentId','firstChildId','nextSiblingId','firstConnectionId')} for p in pr]
            rawconnections=[dict(pieces=[c[f'$.pieces[{j}].value'] for j in range(2)],next=[c[f'$.next[{j}].value'] for j in range(2)]) for c in cr]
            validate(rawparts,rawconnections)
            ids=[f'{oid}:part:{j}' for j in range(count)]
            def piece(i):return ids[idx(i,count,NIL16)] if i!=NIL16 else None
            for j,(p,t) in enumerate(zip(pr,tr)):
                mid=idx(p['$.materialId.value'],n,NIL32);ss=value(model,p['$.shape']) if p['$.shape'] else None;sid=ss['$.physicsShape'] if ss else 0
                properties=[];bones=[]
                for prop in rows(p['$.properties.entries']):
                    obj=prop['$.object'];kind=typ(obj);entry={'key':prop['$.key'],'type':kind}
                    if kind=='hkndDestructibleMeshBinding':
                        val=value(model,obj);entry['partId']=val['$.partId'];entry['bindings']=rows(val['$.boneBindings']);bones.extend(b['$.drivenBoneIndex'] for b in entry['bindings'])
                    elif kind=='hknpDestructionShapeName':entry['name']=label(value(model,obj)['$.string'])
                    elif kind=='hknpDestructionShapeUuid':entry['uuid']=[value(model,obj)[f'$.uuid.data[{i}]'] for i in range(4)]
                    elif kind=='hkndDynamicFractureContext':
                        from .native_debris_model import import_profile
                        if prop['$.key']!=200:raise ValueError('Unsupported Debris property key')
                        entry['profile']=import_profile(model,obj,resource['item'],oi)
                    else:blockers.append('piece property '+str(kind))
                    properties.append(entry)
                owner['parts'].append(dict(id=ids[j],source=[pa,j],parent=piece(p['$.parentId.value']),proxy=piece(p['$.simulationProxyPieceId.value']),nextDriven=piece(p['$.nextDrivenPieceId.value']),shape_source=sid,shape_type=typ(sid),material=f'DESTRUCTION_{ar}_{mid}' if mid is not None else None,static_shape={k:ss['$.'+v] for k,v in [('shape_type','type'),('flags','flags'),('shape_tag','shapeTag'),('user_data','userData')]} if ss else None,userData=p['$.userData'],lodMask=p['$.lodMask'],rotation=[t[f'$.rotation[{i}]'] for i in range(4)],translation=[t[f'$.translation[{i}]'] for i in range(3)],translationW=t['$.translation[3]'],bone_indices=bones,properties=properties))
            for connection_index,c in enumerate(cr):
                # The original plane is an explicit placement hint, not a cached
                # area, stiffness, moment or angular elasticity coefficient.
                pivots=[unpack_vector(struct.pack('<4H',*(int(c[f'$.pivot[{side}].values[{i}]'])&65535 for i in range(4))))[0].tolist() for side in range(2)]
                frames=[decode_axes([c[f'$.orientation[{4*side+i}]'] for i in range(4)]).tolist() for side in range(2)]
                endpoints=[idx(c[f'$.pieces[{j}].value'],count,NIL16) for j in range(2)]
                connection=dict(source_index=connection_index,pieces=[ids[j] for j in endpoints],local_plane=dict(pivots=pivots,frames=frames),auto_physics=dict(half_width=.001,flags=c['$.flags'],user_data=c['$.userData']))
                # Native authored links can have independent anchor frames and physical inputs.
                connection['explicit_profile']=dict(
                    elasticity_frames=[decode_axes([c[f'$.elasticitySpace[{4*side+i}]'] for i in range(4)]).tolist() for side in range(2)],
                    angular_elasticities=[unpack_vector(struct.pack('<4H',*(int(c[f'$.angElasticity[{side}].values[{i}]'])&65535 for i in range(4))))[0].tolist() for side in range(2)],
                    opaque_data=[int(c[f'$.data[{j}].value'])&65535 for j in range(4)],
                    inertia_xx=c['$.inertiaXx'],inertia_yy=c['$.inertiaYy'],flags=c['$.flags'],user_data=c['$.userData'])
                # Numerical source noise below relative float32 resolution is
                # physically zero; do not permit negative authored inertia.
                profile=connection['explicit_profile'];mom=[profile['inertia_xx'],profile['inertia_yy']]
                scale=max(abs(x) for x in mom)
                if np.isfinite(mom).all() and max(mom)>0:
                    for key in ('inertia_xx','inertia_yy'):
                        if -scale*np.finfo(np.float32).eps<=profile[key]<0:
                            import warnings
                            warnings.warn('Imported joint inertia below float32 relative resolution normalized to zero',RuntimeWarning,stacklevel=2)
                            profile[key]=0.
                # These values are used only to select a reproducible geometry
                # convention from the ORIGINAL scene, never exported as coefficients.
                target=[struct.unpack('<e',struct.pack('<H',int(c[f'$.data[{j}].value'])&65535))[0] for j in (2,3)]+sorted([c['$.inertiaXx'],c['$.inertiaYy']])
                material_keys=[owner['parts'][j]['material'] for j in endpoints]
                if all(k in materials for k in material_keys) and np.isfinite(target).all() and min(target)>0:
                    connection['source_check']=dict(target=target,elasticities=[materials[k]['$.elasticity'] for k in material_keys])
                owner['connections'].append(connection)
            rebuilt=topology(owner['parts'],owner['connections']);assert len(rebuilt['pieces'])==count and len(rebuilt['connections'])==len(cr)
        palettes=[]
        for rr in module['resources']:
            if rr['type']!='hkndIntegrationUtil::MeshInfo':continue
            for mesh in rows(value(model,rr['item'])['$.meshes']):
                slots=[]
                for b in rows(mesh['$.boneInfos']):
                    ai=idx(b['$.assetBodyId'],len(owners),NIL16)
                    pi=idx(b['$.pieceId'],len(owners[ai]['parts']),NIL16) if ai is not None else None
                    slots.append(dict(owner=owners[ai]['id'] if ai is not None else None,piece=owners[ai]['parts'][pi]['id'] if pi is not None else None,next_bone=[b['$.nextBoneId.'+k] for k in ('meshIndex','instanceIndex','boneIndex')]))
                if len(slots)!=mesh['$.numBones']:raise ValueError('MeshInfo count mismatch')
                palettes.append(slots)
        result.append(dict(name=module['name'],owners=owners,materials=materials,world=world,palettes=palettes,blockers=sorted(set(blockers))))
    return result

def live(root,model=None):
    if model is None:model=load_native(root)
    modules=inspect(model);view=collect(root,model);expected=set()
    from .blender_topology import descendants
    objects={}
    for ob in descendants(root):
        if ob.get('hk_editor_kind')=='PIECE' and not ob.get('hk_author_draft'):
            rec=json.loads(ob['hk_editor_record']);objects[('PIECE',rec['item'],rec['element'])]=ob
    for module in modules:
        for owner in module['owners']:
            for p in owner['parts']:
                k=('PIECE',*p['source']);expected.add(k);node=view['nodes'].get(k)
                if node is None:raise ValueError('Missing imported Piece '+str(k))
                if (node['shape'] or 0)!=p['shape_source'] or node['body']!=owner['body_source']:raise ValueError('Piece provenance mismatch '+str(k))
                ob=objects[k]
                if 'hk_fresh_bone_index' in ob:
                    override=ob['hk_fresh_bone_index']
                    if type(override)!=int or override < -1 or override>=NIL16:raise ValueError('Invalid live Bone Index')
                    p['bone_index_override']=override
                    if 'live Bone Index palette rebuild' not in module['blockers']:module['blockers'].append('live Bone Index palette rebuild')
                mat=node['links']['DESTRUCTION'];p['material']=mat
                if mat is not None:module['materials'][mat]=compiler_profile(view,mat,model=model)
    if expected!={k for k in view['nodes'] if k[0]=='PIECE'}:raise ValueError('Incomplete imported Piece coverage')
    return modules

def prepare(root,model=None):
    plan=live(root,model);root[KEY]=json.dumps(plan,separators=(',',':'),allow_nan=False)
    return dict(modules=len(plan),owners=sum(len(m['owners']) for m in plan),parts=sum(len(o['parts']) for m in plan for o in m['owners']),connections=sum(len(o['connections']) for m in plan for o in m['owners']))


def connection_input(connection, parts, *, policy="auto"):
    """Convert an imported local plane hint to a fresh compiler input.
    parts is a logical id -> CURRENT hierarchy-space rigid transform mapping.
    Auto mode recomputes from geometry. Explicit mode retains the two local
    anchors and user-editable numerical joint coefficients, no source ITEMs.
    """
    p=[parts[k] for k in connection['pieces']];local=connection['local_plane']
    if policy=='explicit':
        import copy
        return dict(pieces=list(connection['pieces']),local_link=dict(pivots=copy.deepcopy(local['pivots']),frames=copy.deepcopy(local['frames']),profile=copy.deepcopy(connection['explicit_profile'])))
    if policy!='auto':raise ValueError('Unknown Connection policy')
    r=[rotation_matrix(t['rotation']) for t in p]
    points=[R@np.asarray(v)+np.asarray(t['translation']) for R,v,t in zip(r,local['pivots'],p)]
    frames=[R@np.asarray(v) for R,v in zip(r,local['frames'])]
    # Opposite local frames are not silently averaged; first-side convention
    # is the one used by the validated V24 band calculation.
    return dict(pieces=list(connection['pieces']),point=((points[0]+points[1])/2).tolist(),frame=frames[0].tolist(),auto_physics=dict(connection['auto_physics']))
