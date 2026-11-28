"""Fresh native hierarchy and instance; caller provides shapes/material library.
Unknown physical connection coefficients must be supplied explicitly.
"""
from .native_mesh_model import Builder
from .havok_io.havok_fracture_compiler import topology,local_pivots,NIL16,NIL32,point3,rotation_matrix

def append_hierarchy(model,parts,connections,material_library):
    parts=list(parts);connections=list(connections);b=Builder(model);b.m=model;t=topology(parts,connections);by={p['id']:p for p in parts};hid=b.type('hkndHierarchy');iid=b.type('hkndHierarchyInstance')
    def require(ref,kind=None):
        r=model['records'].get(ref)
        if not r or (kind is not None and model['types'][r['type']]['name']!=kind):raise ValueError('Bad reference '+str(ref))
    require(material_library,'hkndMaterialLibrary');pieces=[];trans=[];joints=[]
    for a,links in zip(t['order'],t['pieces']):
        p=by[a];props=p.get('properties',0)
        if p['shape']:require(p['shape'],'hkndStaticShape')
        if props:require(props)
        # All physically meaningful values are explicit inputs.
        row={'$.userData':p['userData'],'$.shape':p['shape'],'$.properties.entries':props,'$.materialId.value':p['materialId'],'$.simulationProxyPieceId.value':t['index'][p['proxy']] if p.get('proxy') is not None else NIL16,'$.nextDrivenPieceId.value':t['index'][p['nextDriven']] if p.get('nextDriven') is not None else NIL16,'$.lodMask':p['lodMask']}
        row.update({'$.'+k+'.value':v for k,v in links.items()});pieces.append(row)
        q=p['rotation'];v=p['translation'];rotation_matrix(q);point3(v)
        trans.append({**{'$.rotation[%d]'%j:x for j,x in enumerate(q)},**{'$.translation[%d]'%j:x for j,x in enumerate([*v,p['translationW']])}})
    for c,links in zip(connections,t['connections']):
        if 'local_pivots' in c:
            import struct
            from .havok_io.havok_export_geometry import pack_vector
            if len(c['local_pivots'])!=2:raise ValueError('Two local pivots required')
            piv=[struct.unpack('<4h',pack_vector(point3(v))) for v in c['local_pivots']]
        else:piv=local_pivots(c['point'],[by[a] for a in c['pieces']])
        row=dict(c['physical_fields'])
        for j in range(2):
            for k in range(4):row['$.pivot[%d].values[%d]'%(j,k)]=piv[j][k]
            row['$.pieces[%d].value'%j]=links['pieces'][j];row['$.next[%d].value'%j]=links['next'][j]
        joints.append(row)
    h=b.add(hid,[{'$.mtlLibrary':material_library,'$.fracturePieces':b.array(hid,'$.fracturePieces',pieces),'$.connections':b.array(hid,'$.connections',joints),'$.firstFreeConnectionId.value':NIL32,'$.firstFreePieceId':NIL16,'$.numLods':1,'$.isBaked':1}],16)
    i=b.add(iid,[{'$.hierarchyFromPieceTransforms':b.array(iid,'$.hierarchyFromPieceTransforms',trans),'$.hierarchy':h,'$.isBaked':1}],16)
    return i,h,t


def append_material_library(model,materials):
    b=Builder(model);b.m=model;tid=b.type('hkndMaterialLibrary');materials=list(materials)
    if not materials:raise ValueError('Material library requires explicit materials')
    return b.add(tid,[{'$.materials.elements':b.array(tid,'$.materials.elements',materials),'$.materials.firstFree':-1,'$.materials.numAllocated':len(materials)}],16)


def append_static_shape(model,physics_shape,*,shape_type,flags,shape_tag,user_data):
    b=Builder(model);b.m=model;tid=b.type('hkndStaticShape');rec=model['records'].get(physics_shape)
    if rec is None or rec['count']!=1:raise ValueError('Missing physics shape')
    t=rec['type'];seen=set()
    while t and t not in seen:
        seen.add(t);t=model['types'][t].get('parent',0)
    if not any(model['types'][i]['name']=='hknpShape' for i in seen):raise ValueError('Invalid physics Shape')
    return b.add(tid,[{'$.type':shape_type,'$.flags':flags,'$.physicsShape':physics_shape,'$.shapeTag':shape_tag,'$.userData':user_data}],16)


def append_mesh_info(model,meshes,hierarchies):
    """Simple one-to-one mesh bone mapping, no chained bone instances.
    Mesh entries are ordered bone slots, each with semantic body and piece IDs.
    Multiple meshes/body IDs allowed; unbound or chained bones not implemented.
    """
    b=Builder(model);b.m=model;tid=b.type('hkndIntegrationUtil::MeshInfo');mt=b.ref_type(tid,'$.meshes');rows=[]
    for bones in meshes:
        entries=[]
        for body,piece in bones:
            if not isinstance(body,int) or not 0<=body<len(hierarchies) or piece not in hierarchies[body]['index']:raise ValueError('Unknown bone target')
            entries.append({'$.assetBodyId':body,'$.pieceId':hierarchies[body]['index'][piece],'$.nextBoneId.meshIndex':NIL16,'$.nextBoneId.instanceIndex':NIL16,'$.nextBoneId.boneIndex':NIL16})
        if len(entries)>NIL16:raise ValueError('Too many bones')
        rows.append({'$.boneInfos':b.array(mt,'$.boneInfos',entries),'$.numBones':len(entries)})
    if not rows:raise ValueError('No meshes')
    return b.add(tid,[{'$.meshes':b.add(mt,rows)}],16)
