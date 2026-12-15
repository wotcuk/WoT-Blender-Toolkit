"""V31 explicit static Surface bridge; existing FACE attributes are authoritative.
Region ownership is resolved from the current editor catalog, not section IDs.
Native compressed mesh sections/keys, packed vertices and BVHs are rebuilt.
No UI changes, no implicit material-slot -> shape-tag interpretation.
"""
import json, math, uuid, hashlib
from collections import defaultdict
from . import blender_topology as top
from .blender_import_model import native_row
from .havok_io.havok_blender_bridge import havok_xyz
from .blender_data import write_atomic

REGION='hk_shape_region'; TAG='hk_surface_tag'; INTERIOR='hk_triangle_interior'; INTERIOR_SECOND='hk_triangle_interior_second'
KEY='hk_v31_surface_regions'; ID='hk_v31_surface_uuid'

def configure_surface(ob,regions):
    """region -> {'convex_radius':..., 'user_data':..., 'max_vertex_error':...,
    'interior_default':0, optional 'owner': Body V30 UUID}. Imported regions
    resolve their original owner; draft regions use hk_author_regions live.
    Explicit owner overrides are only permitted for new (unregistered) regions.
    """
    if not ob.get('wot_havok_surface_editor'):raise ValueError('Not a Surface editor mesh')
    ob[KEY]=json.dumps({str(k):v for k,v in regions.items()},allow_nan=False)
    if not ob.get(ID):ob[ID]=uuid.uuid4().hex

def vals(model,i,e=0):return {p:d['value'] for p,d in native_row(model,(i,e)).items()}

def source_spec(model,body,key,*,interior_mapped=False,shape_id=None):
    """Only direct standard triangle-only CompressedMesh, not shared placements,
    special section encodings, connectivity, custom tag codecs, or nonzero
    interior bits without a dedicated migration. Fail closed."""
    rec=json.loads(body['hk_editor_record']);sid=rec['shape'] if shape_id is None else shape_id;s=vals(model,sid)
    if model['types'][model['records'][sid]['type']]['name']!='hknpCompressedMeshShape' or model['records'][sid]['count']!=1:raise ValueError('Surface source must be a direct CompressedMesh')
    if key!=(s['$.data'],0):raise ValueError('Surface source data identity mismatch')
    for k,v in {'$.type':9,'$.dispatchType':3,'$.flags':4,'$.shapeTagCodecInfo':4294967295,'$.numConvexShapes':0,'$.externShapes':0}.items():
        if s[k]!=v:raise ValueError('Unsupported source mesh field '+k)
    d=vals(model,key[0]);sec=d['$.meshTree.sections']
    if any(d[k] for k in ('$.connectivity.headers','$.connectivity.localLinks','$.connectivity.globalLinks')):raise ValueError('Source connectivity unsupported')
    if any(vals(model,sec,i)['$.flags']!=0 for i in range(model['records'][sec]['count'])):raise ValueError('Special source section unsupported')
    words=s['$.triangleIsInterior.words']
    if not interior_mapped and words and any(vals(model,words,i)['$'] for i in range(model['records'][words]['count'])):raise ValueError('Source nonzero interior requires migration')
    from .general_mass import imported_density
    from .blender_destruction_live import rows,typ,property_spec
    out=dict(convex_radius=s['$.convexRadius'],user_data=s['$.userData'],max_vertex_error=.001,interior_default=0,allow_degenerate=True,mass_thickness=.001,mesh_mass_policy='solid_or_surface')
    rho=imported_density(model,sid)
    if rho is not None:out.update(density=rho,shape_mass_cache='geometry',mass_thickness=.001,mesh_mass_policy='solid_or_surface')
    props=[property_spec(model,x['$.object']) for x in rows(model,s['$.properties.properties']) if typ(model,x['$.object'])!='hknpShapeMassProperties']
    if props:out['imported_shape_properties']=props
    return out

def _attr(mesh,name,optional=False):
    a=mesh.attributes.get(name)
    if a is None and optional:return None
    if a is None or a.domain!='FACE' or a.data_type!='INT' or len(a.data)!=len(mesh.polygons):raise ValueError('Missing or invalid FACE integer attribute '+name)
    return [int(x.value) for x in a.data]


def _validate_material_slots(root,ob,body,rid,materials,slots,model):
    """Allow identical native profile aliases across Collision/Physics tables.

    Keep the Body's original profile identity; the live Region selector is
    resolved separately by collect(). No mesh/material/face-tag mutation.
    """
    label='%s / Region %s'%(ob.name,rid)
    if body.get('hk_author_draft'):
        raise ValueError(label+': draft Surface material slot requires Body profile migration')
    rec=json.loads(body['hk_editor_record']);expected=tuple(rec.get('material') or ())
    if len(expected)!=2:raise ValueError(label+': missing native Body contact profile')
    baseline=native_row(model,expected,'hknpMaterial')
    for slot in sorted(slots):
        if not 0<=slot<len(materials) or materials[slot] is None:raise ValueError(label+': invalid Surface material slot')
        mat=materials[slot]
        if mat.get('wot_havok_normal_new') or mat.get('wot_havok_virtual_material') or mat.get('wot_havok_import_group')!=root.get('wot_havok_import_group'):
            raise ValueError(label+': Surface material slot requires Body profile migration')
        ident=(mat.get('wot_havok_item'),mat.get('wot_havok_element'))
        if ident!=expected:
            if any(type(x) is not int for x in ident):raise ValueError(label+': unbound native material slot')
            other=native_row(model,ident,'hknpMaterial')
            # Includes all reflected native fields and reference IDs, not just
            # UI friction/restitution. Only exact aliases can be normalized.
            if baseline!=other:
                raise ValueError(label+': different native contact profiles in material slots; assign one Body contact profile (slot %d)'%slot)
        base=json.loads(mat.get('wot_havok_original_fields_json','{}'))
        if not base:raise ValueError(label+': missing Surface material baseline')
        for name,value in base.items():
            prop='hk_physics_'+name
            if len(prop.encode('utf-8'))>63:prop=prop.encode('utf-8')[:44].decode('utf-8','ignore')+'_'+hashlib.sha256(prop.encode('utf-8')).hexdigest()[:16]
            if mat.get(prop)!=value:raise ValueError(label+': edited Blender material requires Body profile migration: '+name)


def surface_adapter(root,depsgraph,model):
    obs=top.descendants(root);bodies=[o for o in obs if o.get('hk_editor_kind')=='BODY'];bodyids={};native={};authors={}
    for b in bodies:
        for table,k in [(bodyids,b.get(top.ID_KEY)),(authors,b.get('hk_author_uuid'))]:
            if k:
                if k in table:raise ValueError('Duplicate Surface owner identity')
                table[k]=b
        if not b.get('hk_author_draft'):
            r=json.loads(b['hk_editor_record']);k=(r['item'],r['element'])
            if k in native:raise ValueError('Duplicate native Body')
            native[k]=b
    drafts=json.loads(root.get('hk_author_regions','{}'));groups={};used=set();ids=set();source_data=set();source_shapes=set();targets={}
    for ob in obs:
        if ob.get('hk_editor_kind')=='INSTANCE' and top.NODE_KEY in ob and json.loads(ob[top.NODE_KEY]).get('surface'):
            sid=json.loads(ob['hk_editor_record'])['shape']
            if sid in targets:raise ValueError('Shared Surface instance unsupported')
            targets[sid]=ob
    for ob in obs:
        if ob.get('hk_v39_section_shape') is not None and top.NODE_KEY in ob:
            sid=ob['hk_v39_section_shape'];v=vals(model,sid)
            if sid in source_shapes or (v['$.data'],0) in source_data:raise ValueError('Duplicate pure convex section source')
            source_shapes.add(sid);source_data.add((v['$.data'],0))
    for ob in obs:
        if not ob.get('wot_havok_surface_editor'):continue
        if not any(ob in p.children for p in [root]+bodies):raise ValueError('Surface must be directly under Root or Body in V31')
        if ob.type!='MESH' or ob.mode!='OBJECT' or ob.children:raise ValueError('Surface must be a leaf mesh in Object Mode')
        if ob.get('wot_havok_import_group')!=root.get('wot_havok_import_group'):raise ValueError('Foreign Surface')
        uid=ob.get(ID)
        if not uid or uid in ids:raise ValueError('Missing or duplicate Surface identity')
        ids.add(uid);used.add(ob.as_pointer());templates=json.loads(ob.get(KEY,'{}'))
        rows=json.loads(ob.get('hk_editor_section_owners','[]'));keys=list(dict.fromkeys(tuple(r['key'][:2]) for r in rows if r.get('key')))
        src={}
        fixed=ob.get("hk_v93_region_id")
        if fixed is not None and len(keys)>1:raise ValueError("Region has multiple native source keys")
        for rid,key in ([(int(fixed),keys[0])] if fixed is not None and keys else enumerate(keys,1)):
            matches=[r for r in rows if tuple(r['key'][:2])==key];owners={tuple(r['body'][:2]) if r.get('body') else None for r in matches}
            if len(owners)!=1 or None in owners:raise ValueError('Ambiguous imported Surface owner')
            b=native.get(next(iter(owners)))
            if b is None:raise ValueError('Missing imported Surface Body')
            if key in source_data:raise ValueError('Duplicated native Surface source')
            source_data.add(key)
            sid=json.loads(b['hk_editor_record'])['shape'];target=b
            if vals(model,sid).get('$.data')!=key[0]:
                matches=[(i,o) for i,o in targets.items() if vals(model,i).get('$.data')==key[0]]
                if len(matches)!=1:raise ValueError('Missing or ambiguous Surface instance target')
                sid,target=matches[0]
                if target not in top.descendants(b):raise ValueError('Surface instance moved to different Body; owner mapping needs update')
            source_shapes.add(sid);src[rid]=(b,target,source_spec(model,b,key,interior_mapped=bool(ob.get('hk_v37_interior_mapped')),shape_id=sid))
        evaluated=ob.evaluated_get(depsgraph);me=evaluated.to_mesh(preserve_all_data_layers=True,depsgraph=depsgraph)
        if me is None:raise ValueError('Cannot evaluate Surface')
        try:
            regions=_attr(me,REGION);tags=_attr(me,TAG);interior=_attr(me,INTERIOR,not bool(ob.get('hk_v37_interior_mapped')))
            preserve=bool(ob.get('hk_v37_interior_mapped'));second=_attr(me,INTERIOR_SECOND) if preserve else None
            if fixed is not None:
                from ..havok_region_values import decode
                regions=[int(fixed)]*len(me.polygons);decoded=[decode(c) for c in _attr(me,'hk_v93_face_group')]
                tags=[v[0] for v in decoded];interior=[v[1] for v in decoded];second=[v[2] for v in decoded];preserve=True
            if not regions:raise ValueError('Empty Surface')
            # Region ownership is authoritative. Different Blender slot indices
            # may refer to byte-identical native materials in separate systems.
            # Validate every USED slot rather than rejecting the slot count.
            slots=defaultdict(set)
            for i,p in enumerate(me.polygons):slots[regions[i]].add(getattr(p,'material_index',0))
            materials=getattr(me,'materials',())
            specs={}
            for rid in sorted(set(regions)):
                if rid<=0:raise ValueError('Unresolved Surface region')
                explicit=dict(templates.get(str(rid),{}));owner=explicit.pop('owner',None)
                if rid in src:
                    if owner or str(rid) in drafts:raise ValueError('Conflicting imported Surface ownership')
                    b,target,s=src[rid];s=dict(s,**explicit)
                elif str(rid) in drafts:
                    if owner:raise ValueError('Draft Surface uses live editor owner')
                    b=authors.get(drafts[str(rid)]['owner']);target=b;s=explicit
                else:b=bodyids.get(owner);target=b;s=explicit
                if b is None:raise ValueError('Unknown Surface region owner '+str(rid))
                if materials:
                    _validate_material_slots(root,ob,b,rid,materials,slots[rid],model)
                if set(s)-{'convex_radius','user_data','max_vertex_error','interior_default','allow_degenerate','density','shape_mass_cache','mass_thickness','mesh_mass_policy','imported_shape_properties'} or not {'convex_radius','user_data','max_vertex_error','interior_default'}<=set(s):raise ValueError('Missing or unsupported Surface template')
                if type(s['interior_default'])!=int or s['interior_default'] not in (0,1):raise ValueError('Invalid interior default')
                if not math.isfinite(s['max_vertex_error']) or s['max_vertex_error']<=0:raise ValueError('Invalid Surface quantization tolerance')
                # Merge same region across separate objects only for a draft
                # global region identity, with matching physical options.
                ident='draft:'+str(rid) if str(rid) in drafts else uid+':'+str(rid)
                gkey=(target.as_pointer(),ident);frame=target.evaluated_get(depsgraph).matrix_world
                transform=frame.inverted() @ evaluated.matrix_world;det=transform.to_3x3().determinant()
                if not math.isfinite(det) or det==0:raise ValueError('Singular Surface transform')
                if s['convex_radius'] and not top.np.allclose(top._matrix(transform)[:3,:3].T@top._matrix(transform)[:3,:3],top.np.eye(3),atol=2e-6,rtol=0):raise ValueError('Scaled rounded Surface unsupported')
                opt={k:v for k,v in s.items() if k!='interior_default'}
                from ..havok_collision_overrides import region_value
                opt.update(region_value(ob,rid))
                if gkey not in groups:groups[gkey]=(opt,dict(kind='CompressedMesh',vertices=[],faces=[],tags=[],interior=[],**opt))
                prev,g=groups[gkey]
                if prev!=opt:raise ValueError('Conflicting Surface region templates')
                specs[rid]=(g,transform,det>0,s['interior_default'],{})
            # Native quads use a fixed diagonal (0,2); preserve both bits and
            # primitive vertex order. Arbitrary edited n-gons with one uniform
            # bit can be triangulated; nonuniform n-gons require an explicit split.
            def append_face(i,verts,flags):
                g,t,flip,default,lookup=specs[regions[i]];tag=tags[i]
                if not 0<=tag<=65535 or any(flag not in (0,1) for flag in flags):raise ValueError('Invalid Surface tag or interior flag')
                f=[]
                for j in verts:
                    if j not in lookup:lookup[j]=len(g['vertices']);g['vertices'].append(list(havok_xyz(t @ me.vertices[j].co)))
                    f.append(lookup[j])
                if flip:f=[f[0]]+f[:0:-1];flags=flags[::-1]
                g['faces'].append(f);g['tags'].append(tag);g['interior'].append(flags)
            me.calc_loop_triangles()
            if preserve:
                for i,p in enumerate(me.polygons):
                    f=list(p.vertices)
                    if len(f)==3:append_face(i,f,[interior[i]])
                    elif len(f)==4:append_face(i,f,[interior[i],second[i]])
                    elif interior[i]!=second[i]:raise ValueError('Nonuniform interior n-gon must be split explicitly')
            for tri in me.loop_triangles:
                i=tri.polygon_index
                if preserve and len(me.polygons[i].vertices) in (3,4):continue
                default=specs[regions[i]][3];flag=default if interior is None else interior[i]
                append_face(i,tri.vertices,[flag])
        finally:evaluated.to_mesh_clear()
    # Do not discard any source mesh variant outside the supported direct mapping.
    if model is not None:
        for i,r in model['records'].items():
            if model['types'][r['type']]['name']=='hknpCompressedMeshShape':
                if r['count']!=1:raise ValueError('Multiple source shapes in one ITEM unsupported')
                if i not in source_shapes:raise ValueError('Unmapped source Surface')
        expected={(i,e) for i,r in model['records'].items() if model['types'][r['type']]['name']=='hknpCompressedMeshShapeData' for e in range(r['count'])}
        if expected!=source_data:raise ValueError('Incomplete source Surface inventory')
    out=defaultdict(list)
    for (bp,sid),(opt,g) in sorted(groups.items(),key=lambda item:item[0][1]):
        if not g['faces']:raise ValueError('Empty Surface triangulation')
        out[bp].append(('surface:'+sid,g))
    return dict(out),used

def build_asset(root,depsgraph,*,model=None):
    return top.build_asset(root,depsgraph,model=model,surface_adapter=surface_adapter)

def compile_tree(root,depsgraph,*,model=None):
    from .native_asset_compiler import compile_asset
    return compile_asset(build_asset(root,depsgraph,model=model))

def export_tree(root,depsgraph,path,*,model=None):
    raw,info=compile_tree(root,depsgraph,model=model);write_atomic(path,raw);return info
