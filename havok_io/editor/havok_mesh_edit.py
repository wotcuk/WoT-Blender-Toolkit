"""V63: ordinary mesh editing + explicit region ownership for new Surface faces.
No keymap interception or background topology mutation.
"""
import json
from .havok_mesh_edit_policy import repair_rows, explicit_row, valid_row

REGION='hk_shape_region'; SECTION='hk_normal_section'; TAG='hk_surface_tag'
A='hk_triangle_interior'; B='hk_triangle_interior_second'; FID='hk_normal_face_id'


def _data(ob,bm):
    from . import havok_authoring as author
    from . import havok_editor_ui as u
    root=u.root_of(ob)
    if root is None:raise ValueError('Surface has no Havok asset')
    rows=json.loads(ob.get('hk_editor_section_owners','[]'))
    keys=list(dict.fromkeys(tuple(x['key'][:2]) for x in rows if x.get('key')))
    region_for_key={k:i+1 for i,k in enumerate(keys)}
    sections={i+1:region_for_key[tuple(x['key'][:2])] for i,x in enumerate(rows) if x.get('key')}
    drafts={int(k) for k in author.draft_regions(root)}
    layers=[bm.faces.layers.int.get(k) for k in (REGION,SECTION,TAG,A,B)]
    if any(l is None for l in layers[:3]):raise ValueError('Missing Surface metadata; reimport or recreate the Surface')
    faces=list(bm.faces);ix={f:i for i,f in enumerate(faces)}
    r,s,t,a,b=layers
    values=[(int(f[r]),int(f[s]),int(f[t]),int(f.material_index),int(f[a]) if a else 0,int(f[b]) if b else 0) for f in faces]
    return faces,ix,values,sections,drafts,layers


def plan(ob,bm):
    faces,ix,old,sections,drafts,_=_data(ob,bm)
    # Surface contact materials are Body-level, not independently authored per
    # polygon. Restore the authoritative source slot after Blender additions.
    rowmap=json.loads(ob.get('hk_editor_section_owners','[]'))
    contact=json.loads(ob.get('hk_region_contact_map','{}'));slots={}
    for i,mat in enumerate(ob.data.materials):
        if mat is not None and mat.get('wot_havok_item') is not None:
            slots.setdefault((mat.get('wot_havok_item'),mat.get('wot_havok_element')),[]).append(i)
    canonical={}
    for si,ri in sections.items():
        src=rowmap[si-1]['key'][0];key=contact.get(str(src))
        if key is not None and len(slots.get(tuple(key),[]))==1:canonical[ri]=slots[tuple(key)][0]
    normalized=[(r,s,t,canonical.get(r,m),a,b) if ((s in sections and sections[s]==r) or (r in drafts and s==0)) else (r,s,t,m,a,b) for r,s,t,m,a,b in old]
    # No expensive edge walk for unchanged surfaces.
    if all(valid_row(r,sections,drafts) for r in normalized):return [(faces[i],r) for i,r in enumerate(normalized) if r!=old[i]],[]
    neighbors=[{ix[g] for e in f.edges for g in e.link_faces if g!=f} for f in faces]
    new,bad=repair_rows(normalized,neighbors,sections,drafts,ob.get('hk_author_last_region'))
    return [(faces[i],r) for i,r in enumerate(new) if r!=old[i]], [faces[i] for i in bad]


def _apply(ob,bm,changes,edit):
    if not changes:return 0
    bm.faces.index_update()
    names=(REGION,SECTION,TAG,A,B)
    if edit:
        ls=[bm.faces.layers.int.get(k) for k in names];fid=bm.faces.layers.int.get(FID)
        for face,row in changes:
            r,s,t,m,a,b=row
            for l,v in zip(ls,(r,s,t,a,b)):
                if l is not None:face[l]=v
            face.material_index=m
            if fid is not None:face[fid]=0
        import bmesh
        bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)
    else:
        ls=[ob.data.attributes.get(k) for k in names];fid=ob.data.attributes.get(FID)
        for face,row in changes:
            r,s,t,m,a,b=row;i=face.index
            for l,v in zip(ls,(r,s,t,a,b)):
                if l is not None:l.data[i].value=v
            ob.data.polygons[i].material_index=m
            if fid is not None:fid.data[i].value=0
        ob.data.update()
    from . import havok_editor_ui as u
    u.paint_colors(ob,'REGION')
    return len(changes)


def reconcile(ob,strict=False):
    import bmesh
    edit=ob.mode=='EDIT';bm=bmesh.from_edit_mesh(ob.data) if edit else bmesh.new()
    try:
        if not edit:bm.from_mesh(ob.data)
        changes,bad=plan(ob,bm)
        if strict and bad:
            raise ValueError('%s: %d Surface faces have ambiguous ownership. Select faces, then Assign to Region.'%(ob.name,len(bad)))
        if strict:validate_interior(ob,bm,edit)
        count=_apply(ob,bm,changes,edit)
        return count,len(bad)
    finally:
        if not edit:bm.free()


def assign_selected(ob,region):
    import bmesh
    if ob.mode!='EDIT':raise ValueError('Enter Surface Edit Mode first')
    bm=bmesh.from_edit_mesh(ob.data)
    faces,ix,old,sections,drafts,_=_data(ob,bm)
    selected=[f for f in faces if f.select and not f.hide]
    if not selected:raise ValueError('Select faces to assign')
    active=old[ix[bm.faces.active]] if bm.faces.active in ix else None
    row=explicit_row(old,region,sections,drafts,active)
    changes=[(f,row) for f in selected if old[ix[f]][0]!=region or not valid_row(old[ix[f]],sections,drafts)]
    ob['hk_author_last_region']=region
    return _apply(ob,bm,changes,True)


def prepare_export(root,context):
    """Flush only Havok geometry. The UI export stays Object Mode; native
    callers also get fresh face metadata before reading evaluated meshes."""
    from . import havok_editor_ui as u
    nodes=u.hk_safe_descendants(root)
    for ob in nodes:
        if ob.type=='MESH' and ob.mode=='EDIT':ob.update_from_editmode()
        if ob.get('wot_havok_surface_editor'):
            if ob.get('hk_v93_region_id') is None:reconcile(ob,strict=True)
            elif ob.mode=='OBJECT':
                import bmesh
                from .havok_region_editor import sync_object
                sync_object(ob)
                bm=bmesh.new()
                try:
                    bm.from_mesh(ob.data);validate_interior(ob,bm,False)
                finally:bm.free()
    context.view_layer.update()


def validate_interior(ob,bm,edit):
    """A native quad can have two distinct interior bits on its fixed diagonal.
    Blender topology operations may duplicate both bits to new polygons. Do not
    silently interpret that as a new diagonal: request a uniform assignment.
    """
    la=bm.faces.layers.int.get(A);lb=bm.faces.layers.int.get(B)
    if la is None or lb is None:return
    mixed=[f for f in bm.faces if f[la]!=f[lb]]
    if not mixed:return
    from .havok_editor_ui import root_of
    root=root_of(ob)
    if root is not None and root.get('hk_v99_editable_import'):
        # New imports materialize mixed quads before editing. If a topology
        # operation still copies a mixed code to a non-quad, the live writer
        # uses the first bit and reports the ambiguous faces. Do not block
        # ordinary triangles/n-gons here or touch the live geometry.
        return
    fid=bm.faces.layers.int.get(FID);vid=bm.verts.layers.int.get('wot_havok_origin_id')
    source={}
    if fid is not None and vid is not None and ob.get('wot_havok_normal_meta_text'):
        from .havok_normal import _read_meta
        for row in _read_meta(ob)['rows']:
            for i,poly in zip(row['source_face_ids'],row['original_faces']):
                if len(poly)==4:source[i]=tuple(row['vertex_ids'][j] for j in poly)
    seen=set();bad=0
    for f in mixed:
        ident=int(f[fid]) if fid is not None else 0
        actual=tuple(int(v[vid]) for v in f.verts) if vid is not None else ()
        if ident in seen or not ident or actual!=source.get(ident):bad+=1
        seen.add(ident)
    if bad:raise ValueError('%s: %d edited faces have two different native interior bits. Select them and set Exterior or Interior.'%(ob.name,bad))


def set_selected_interior(ob,value):
    import bmesh
    if ob.mode!='EDIT' or value not in (0,1):raise ValueError('Select Surface faces in Edit Mode')
    bm=bmesh.from_edit_mesh(ob.data);selected=[f for f in bm.faces if f.select and not f.hide]
    if not selected:raise ValueError('Select Surface faces first')
    la=bm.faces.layers.int.get(A) or bm.faces.layers.int.new(A)
    lb=bm.faces.layers.int.get(B) or bm.faces.layers.int.new(B)
    for f in selected:f[la]=value;f[lb]=value
    bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)
    return len(selected)
