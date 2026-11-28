"""Explicit, transactional conversion of legacy shared Surface meshes to Regions."""
import json,uuid
import bpy,bmesh
from . import havok_region_editor as reg

def candidates(root):
    from . import havok_editor_ui as u
    return [o for o in u.hk_safe_descendants(root) if o.type=='MESH' and o.get('wot_havok_surface_editor') and o.get(reg.RID) is None]

def migrate(root,context):
    from . import havok_editor_ui as u,havok_authoring as author,havok_module_editor as mod
    if context.mode!='OBJECT':raise ValueError('Finish Mesh Edit first')
    old=candidates(root)
    if not old:return 0
    draft=mod.editable_tree(root)
    if not draft and (not root.get('hk_v37_rigid_resources') or root.get('hk_v37_rigid_resources_destruction')):
        raise ValueError('This native source is protected; Region conversion is not verified for its resource layout')
    rows=author.draft_regions(root);saved_rows=root.get('hk_author_regions');plan=[];seen=set()
    for ob in old:
        ids=set(reg.read_attr(ob.data,reg.REGION,0));owners=json.loads(ob.get('hk_editor_section_owners','[]'));keys=list(dict.fromkeys(tuple(r['key'][:2]) for r in owners if r.get('key')))
        if not ids or min(ids)<=0:raise ValueError('Resolve unassigned legacy faces first: '+ob.name)
        for rid in sorted(ids):
            if draft:
                if rid in seen or str(rid) not in rows:raise ValueError('Shared or unknown legacy Region ID: '+str(rid))
                seen.add(rid);entry=rows[str(rid)];owner=entry.get('owner')
                parent=next((b for b in u.hk_safe_descendants(root) if b.get('hk_editor_kind')=='BODY' and b.get('hk_author_uuid',b.name)==owner),root)
                if owner and parent==root:raise ValueError('Missing Body for legacy Region')
                sub=[];entry['group']=''
            else:
                if not 1<=rid<=len(keys):raise ValueError('Unresolved source Region')
                sub=[r for r in owners if r.get('key') and tuple(r['key'][:2])==keys[rid-1]];parent=root
                if keys[rid-1] in seen:raise ValueError('Shared native Region identity')
                seen.add(keys[rid-1])
            plan.append((ob,rid,parent,sub))
    made=[];detached=[]
    try:
        for ob,rid,parent,sub in plan:
            new=ob.copy();new.data=ob.data.copy();ob.users_collection[0].objects.link(new);made.append(new)
            new.name=author.label(ob,rows.get(str(rid),{}).get('name','Region %d'%rid),rid)
            new['hk_author_label']=new.name;world=ob.matrix_world.copy();new.parent=parent;new.matrix_world=world
            if draft:
                new['hk_author_uuid']=uuid.uuid4().hex
                if 'hk_fresh_surface_bone_%d'%rid not in new:new['hk_fresh_surface_bone_%d'%rid]=-1
                if 'hk_pro_surface_mass_%d'%rid not in new:new['hk_pro_surface_mass_%d'%rid]=0.
            else:
                new['hk_v31_surface_uuid']=uuid.uuid4().hex;new['hk_editor_section_owners']=json.dumps(sub)
                templates=json.loads(ob.get('hk_v31_surface_regions','{}'));new['hk_v31_surface_regions']=json.dumps({str(rid):templates[str(rid)]} if str(rid) in templates else {})
            bm=bmesh.new()
            try:
                bm.from_mesh(new.data);layer=bm.faces.layers.int.get(reg.REGION)
                if layer is None:raise ValueError('Legacy Region attribute missing')
                bmesh.ops.delete(bm,geom=[f for f in bm.faces if f[layer]!=rid],context='FACES');bm.to_mesh(new.data);new.data.update()
            finally:bm.free()
            reg.init_region(new,rid,imported=True)
        for ob in old:
            detached.append((ob,ob.parent,ob.matrix_world.copy()));ob.parent=None
        if draft:author.save_regions(root,rows)
        context.view_layer.update()
        if not draft:
            from .native_v28.blender_rigid_import import compile_tree
            compile_tree(root,context.evaluated_depsgraph_get())
    except Exception:
        for ob,parent,world in detached:ob.parent=parent;ob.matrix_world=world
        for ob in made:mod.remove_object(ob)
        if saved_rows is not None:root['hk_author_regions']=saved_rows
        elif 'hk_author_regions' in root:del root['hk_author_regions']
        context.view_layer.update();raise
    for ob in old:mod.remove_object(ob)
    if draft:
        for ob in list(u.hk_safe_descendants(root)):
            if ob.get('hk_editor_kind')=='SURFACE_GROUP' and not ob.children:mod.remove_object(ob)
    context.view_layer.update();return len(made)
