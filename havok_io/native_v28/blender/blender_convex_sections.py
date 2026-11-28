"""V33 pure Internal/External Convex groups, opt-in, no UI registration.
Source inspection returns semantic preview records, NOT a full scene migration.
"""
import math
import numpy as np
from scipy.spatial import ConvexHull, QhullError
from .blender_mesh_input import extract_objects
from .havok_io.havok_stage6_codec import MeshReader
from .havok_io.havok_convex_sections import decode_internal
from .havok_io.havok_external_convex import decode_external


def internal_part(ob,s,frame,depsgraph):
    from .blender_topology import _matrix
    if ob.type!='MESH' or ob.mode!='OBJECT' or ob.children:raise ValueError('Internal part must be a leaf mesh in Object Mode')
    if set(s)-{'kind','radius','tag','density','grid_domain'} or s.get('kind')!='InternalConvexPart' or not {'radius','tag'}<=set(s):raise ValueError('Invalid InternalConvexPart template')
    r=s['radius'];tag=s['tag'];rho=s.get('density')
    if not math.isfinite(r) or r<0 or type(tag)!=int or not 0<=tag<=65535 or (rho is not None and (not math.isfinite(rho) or rho<=0)):raise ValueError('Invalid Internal part radius/tag/density')
    rel=_matrix(frame.inverted() @ ob.evaluated_get(depsgraph).matrix_world)[:3,:3]
    if r and not np.allclose(rel.T@rel,np.eye(3),atol=2e-6,rtol=0):raise ValueError('Scaled rounded Internal Convex unsupported')
    g=extract_objects([ob],frame,depsgraph,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0)
    v=np.unique(np.asarray(g['vertices'],dtype=float).reshape(-1,3),axis=0)
    if len(v)<3 or not np.isfinite(v).all():raise ValueError('Invalid Internal Convex points')
    rank=np.linalg.matrix_rank(v-v[0])
    if rank==3:
        try:v=v[ConvexHull(v).vertices]
        except QhullError as e:raise ValueError('Invalid Internal Convex hull') from e
    elif rank!=2:raise ValueError('Internal part must have at least two dimensions')
    if len(v)>255:raise ValueError('Internal Convex hull exceeds 255 vertices')
    return dict(vertices=v.tolist(),**{k:v for k,v in s.items() if k!='kind'})


def group_shape(kind, options, children, frame, depsgraph, *, check, ident, spec, geometry, asset):
    if not children:raise ValueError('Empty convex section group')
    if any(c.get('hk_editor_kind')!='CONVEX' for c in children):raise ValueError('Convex section group requires direct Convex children')
    if kind=='InternalConvex':
        if set(options)-{'user_data','max_vertex_error','precision_policy','external_max_penetration','mass_policy','density','shape_mass_cache','imported_shape_properties'}:raise ValueError('Unsupported Internal Convex group options')
        parts=[]
        for c in children:
            check(c);ident(c);parts.append(internal_part(c,spec(c),frame,depsgraph))
        return dict(kind=kind,parts=parts,**options)
    if set(options)-{'user_data','mass_policy','shape_mass_cache','imported_shape_properties'}:raise ValueError('Unsupported External Convex group options')
    # Each child is built in the body frame; native instances are identity.
    rows=[]
    for c in children:
        if c.get('hk_v39_section_template'):
            from .blender_topology import _matrix,_rigid
            local=c.evaluated_get(depsgraph).matrix_world;pos,rot=_rigid(_matrix(frame.inverted()@local));row=geometry(c,local)
            from .native_compound_model import rigid_instance_fields
            row.update(rigid_instance_fields(rot,pos))
            rows.append(row)
        else:rows.append(geometry(c,frame))
    if any(asset['shapes'][r['shape']]['kind'] not in ('Convex','Triangle','Box','Sphere','Cylinder') for r in rows):raise ValueError('External group requires standalone Convex shapes')
    return dict(kind=kind,instances=rows,**options)


def _tags(rd,m,si):
    s=m['sections'][si];n=s['numPrimitives'];ref=rd.ref(m['tree'],'primitiveDataRuns');rows=rd.read(ref);a=s['firstDataRunIndex'];b=a+s['numDataRuns'];out=[None]*n
    if not 0<=a<=b<=len(rows):raise ValueError('Invalid source tag range')
    for r in rows[a:b]:
        x=r['index'];y=x+r['count'];v=r['value']
        if not 0<=x<y<=n or not 0<=v<=65535 or any(t is not None for t in out[x:y]):raise ValueError('Invalid source tag run')
        out[x:y]=[v]*(y-x)
    if None in out:raise ValueError('Incomplete source tag coverage')
    return out


def source_sections(raw, *, shape_ids=None):
    """Decode pure convex compressed meshes, including per-part tags and external
    instance placement. Coordinates are in native shape frame for Internal,
    child frame for External. Preserve source IDs only as import diagnostics.
    Unsupported source variant raises; mixed triangle/convex is excluded.
    """
    rd=MeshReader(raw);meshes={m['data_item']:m for m in rd.meshes() if m['element']==0 and rd.item(m['data_item'])['count']==1}
    for it in rd.items[1:]:
        if it['type']!='hknpCompressedMeshShape' or (shape_ids is not None and it['index'] not in shape_ids):continue
        for elem,s in enumerate(rd.read(it['index'])):
            if not s['numConvexShapes'] or s['numTriangles']:continue
            m=meshes.get(rd.ref(s,'data'))
            if m is None:raise ValueError('Unsupported source data array')
            tags=[_tags(rd,m,i) for i in range(len(m['sections']))];ex=rd.ref(s,'externShapes');parts=[]
            if ex:
                instances=rd.read(ex)
                for si,j,k in decode_external(rd,m,s):
                    inst=instances[k];child=rd.ref(inst,'shape');cit=rd.item(child);cs=rd.read(child)[0]
                    if cit['count']!=1 or cit['type'] not in ('hknpConvexShape','hknpTriangleShape','hknpBoxShape','hknpSphereShape','hknpCylinderShape'):raise ValueError('Unsupported external child type')
                    h=cs['hull'];v=rd.read(rd.ref(h,'vertices'));vertices=[list(p[:3]) if not isinstance(p,dict) else [p[x] for x in 'xyz'] for p in v]
                    if not vertices or not np.isfinite(vertices).all():raise ValueError('Invalid external child points')
                    parts.append(dict(section=si,primitive=j,instance=k,child_type=cit['type'],vertices=vertices,radius=cs['convexRadius'],tag=tags[si][j],shapeTag=inst['shapeTag'],destructionTag=inst['destructionTag'],flags=inst['flags'],rotation=inst['rotation'],translation=[inst['translation'][a] for a in 'xyz'],scale=[inst['scale'][a] for a in 'xyz'],max_penetration=cs['maxAllowedPenetration'],user_data=cs['userData']))
            else:
                for e in decode_internal(rd,m,s):
                    parts.append(dict(section=e['section'],primitive=e['primitive'],vertices=np.unique(np.asarray(e['candidate_vertices']),axis=0).tolist(),radius=e['candidate_radius'],grid_domain=e['grid_domain'],tag=tags[e['section']][e['primitive']]))
            yield dict(shape_item=it['index'],element=elem,kind='ExternalConvex' if ex else 'InternalConvex',user_data=s['userData'],parts=parts,coordinates_experimental=not bool(ex))


def semantic_section(raw,model,sid,child_shape):
    """Decode a pure native convex section into editable semantic inputs.
    child_shape is a logical shape builder, never a source record copy.
    """
    from .blender_rigid_import import values
    from .general_mass import imported_density
    from .native_compound_model import rigid_instance_fields,validate_source_rigid_instance
    from .blender_destruction_live import rows,typ,property_spec
    v=values(model,sid)
    if v['$.numTriangles'] or v['$.shapeTagCodecInfo']!=4294967295:raise ValueError('Mixed or custom-codec CompressedMesh')
    d=values(model,v['$.data'])
    if any(d[k] for k in ('$.connectivity.headers','$.connectivity.localLinks','$.connectivity.globalLinks')):raise ValueError('Pure section connectivity not migrated')
    r=next(source_sections(raw,shape_ids={sid}),None)
    if r is None:raise ValueError('Missing pure Convex section')
    s=dict(kind=r['kind'],user_data=r['user_data'],mass_policy='sum_nonoverlapping')
    rho=imported_density(model,sid)
    props=[property_spec(model,x['$.object']) for x in rows(model,v['$.properties.properties']) if typ(model,x['$.object'])!='hknpShapeMassProperties']
    if props:s['imported_shape_properties']=props
    if r['kind']=='InternalConvex':
        s.update(parts=[dict(vertices=p['vertices'],radius=p['radius'],tag=p['tag'],density=rho or 1.,grid_domain=p['grid_domain']) for p in r['parts']],density=rho or 1.,max_vertex_error=.001,precision_policy='external')
        if rho is not None:s['shape_mass_cache']='geometry'
    else:
        s['instances']=[]
        for p in sorted(r['parts'],key=lambda p:p['instance']):
            if p['tag']!=p['shapeTag']:raise ValueError('External primitive and instance tag mismatch')
            a=values(model,v['$.externShapes'],p['instance']);f=validate_source_rigid_instance(a)
            s['instances'].append(dict(shape=child_shape(a['$.shape']),shapeTag=p['shapeTag'],destructionTag=p['destructionTag'],**rigid_instance_fields(p['rotation'],p['translation'],f)))
        if rho is not None:s['shape_mass_cache']='geometry'
    return s
