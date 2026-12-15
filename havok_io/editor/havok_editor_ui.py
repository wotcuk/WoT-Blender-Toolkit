"""Normal Havok source editor. Visual model exporters are intentionally untouched."""
import colorsys
import json
import hashlib
import math
import bpy
from bpy.props import IntProperty, EnumProperty, BoolProperty, FloatProperty, FloatVectorProperty, StringProperty
from mathutils import Matrix, Quaternion, Vector
from . import core, havok_authoring as author, havok_profile_ui as profiles
from . import havok_module_editor as modui
from . import havok_body_colors as body_colors
from . import havok_motion_handles as motion_handles, havok_timeline_motion as timeline
from .havok_preview_axis import (HK_OT_clear_preview,
    HK_OT_legacy_axis_correct, HK_OT_legacy_axis_revert)
from .havok_editor_graph import inspect, ref, convex, all_tags, rewrite_tags
from .havok_blender_bridge import blender_xyz, havok_xyz, havok_angular, blender_angular, reverse_face as face
from .havok_axis import migrate_draft, KEY as AXIS_KEY, VERSION as AXIS_VERSION
from .havok_stage6_codec import MeshReader
from .havok_native_bodies import map_collision_bodies

TAG='hk_surface_tag'
COLOR='HK Surface IDs'
REGION='HK Shape Regions'
REGION_ID='hk_shape_region'
from .havok_axis import BASIS4
BASIS=Matrix(BASIS4)



# HAVOK EDITOR: preview, axis and velocity UI correction 2026-11-23
_HK_SAFE_WARNED=set()
# V94: only the Havok panel draw owns this cache. Never use cached geometry
# or ownership during operator execution, import or export.
_DRAW_CACHE=None

def _draw_scope(fn):
    from functools import wraps
    @wraps(fn)
    def wrapped(*args,**kwargs):
        global _DRAW_CACHE
        previous=_DRAW_CACHE
        _DRAW_CACHE={}
        try:return fn(*args,**kwargs)
        finally:_DRAW_CACHE=previous
    return wrapped

def _draw_value(fn,*args,**kwargs):
    if _DRAW_CACHE is None:return fn(*args,**kwargs)
    key=(fn,args,tuple(sorted(kwargs.items())))
    if key not in _DRAW_CACHE:_DRAW_CACHE[key]=fn(*args,**kwargs)
    return _DRAW_CACHE[key]

def _draw_memo(fn):
    from functools import wraps
    @wraps(fn)
    def wrapped(*args,**kwargs):return _draw_value(fn,*args,**kwargs)
    return wrapped


def _ui_children(ob):
    if _DRAW_CACHE is None:return ob.children
    # Object.children scans the entire Blender object collection. Index it
    # once lazily, preserving Blender's datablock order and parent pointers.
    if 'children' not in _DRAW_CACHE:
        from collections import defaultdict
        children=defaultdict(list)
        for obj in bpy.data.objects:
            parent=obj.parent
            if parent is not None:children[parent].append(obj)
        _DRAW_CACHE['children']=children
    return _DRAW_CACHE['children'].get(ob,())

def _ui_all_children(ob):
    if _DRAW_CACHE is None:return ob.children_recursive
    return _draw_value(_indexed_descendants,ob)

def _indexed_descendants(ob):
    # No UI tree truncation for eligibility checks.
    pending=list(_ui_children(ob));result=[];seen=set()
    while pending:
        child=pending.pop()
        if child in seen:continue
        seen.add(child);result.append(child);pending.extend(_ui_children(child))
    return result

@_draw_memo
def hk_safe_descendants(root):
    """Nonrecursive Blender descendant traversal; protects UI from deep hierarchies."""
    pending=list(_ui_children(root))
    seen=set();result=[]
    while pending and len(result)<10000:
        ob=pending.pop()
        ident=ob.as_pointer()
        if ident in seen:continue
        seen.add(ident)
        result.append(ob)
        pending.extend(_ui_children(ob))
    if pending and root.as_pointer() not in _HK_SAFE_WARNED:
        _HK_SAFE_WARNED.add(root.as_pointer())
        print('[HAVOK EDITOR] WARNING: Hierarchy exceeds 10,000 objects; truncating UI tree')
    return result

# Only one Body in a given Havok resource can drive the verified
# Destruction root[0]. Blender's checkbox is an exclusive radio-like choice.
def _game_body_get(ob):
    return bool(ob.get('hk_game_active_body', False))


def _game_body_set(ob, value):
    if ob.get('hk_editor_kind') != 'BODY':return
    root=root_of(ob)
    if root is None:return
    if not value:
        # A known native root always needs exactly one active Body. Change
        # selection by checking a different Body, rather than clearing this one.
        return
    for other in hk_safe_descendants(root):
        if other.get('hk_editor_kind')=='BODY':
            other['hk_game_active_body'] = (other==ob)
    redraw()


def _fresh_bone_get(ob):
    """One binding per Part, never per Body. -1 means automatic index."""
    if 'hk_fresh_bone_index' in ob:return int(ob['hk_fresh_bone_index'])
    try:
        rec=json.loads(ob.get('hk_editor_record','{}'))
        ids={int(row['drivenBoneIndex']) for row in rec.get('bindings',[])
             if row.get('drivenBoneIndex') is not None}
        if len(ids)==1:return next(iter(ids))
    except (TypeError,ValueError,KeyError):pass
    return -1


def _fresh_bone_set(ob,value):
    ob['hk_fresh_bone_index']=int(value)
    redraw()


def selected_game_body(root):
    chosen=[ob for ob in hk_safe_descendants(root)
            if ob.get('hk_editor_kind')=='BODY' and ob.get('hk_game_active_body',False)]
    if len(chosen)>1:
        raise ValueError('Multiple active game Bodies in this Havok resource')
    return chosen[0] if chosen else None


def init_game_body_selection(root, graph_data, body_objects):
    """Reflect the original game root[0] selection on Normal Import."""
    root['hk_game_root0_available']=False
    root['hk_game_root0_body_item']=-1
    for ob in body_objects.values():ob['hk_game_active_body']=False
    try:
        from .havok_destruction_compound_export import _locate_destruction_root
        reader,_graph=graph_data
        _ds, _root_id, body_item, body_index, _system=_locate_destruction_root(reader,0)
    except (ValueError,IndexError,KeyError,TypeError):
        return
    chosen=body_objects.get((body_item,body_index))
    if chosen is not None:
        chosen['hk_game_active_body']=True
        root['hk_game_root0_available']=True
        root['hk_game_root0_body_item']=body_item


@_draw_memo
def root_of(ob):
    while ob is not None:
        if ob.get('wot_havok_root'):return ob
        ob=ob.parent
    return None


def tagged(ob,root):
    ob['wot_havok_editor_node']=True
    ob['wot_havok_import_mode']='PRO'
    ob['wot_havok_source_sha256']=root['wot_havok_source_sha256']
    ob['wot_havok_import_group']=root['wot_havok_import_group']


def color(t):
    if t<0:return (0.22,0.22,0.22,1)
    if t==65535:return (0.45,0.45,0.45,1)
    return (*colorsys.hsv_to_rgb((t*0.61803398875)%1,0.66,0.85),1)


def face_tags(ob):
    if ob.mode=='EDIT':
        import bmesh
        bm=bmesh.from_edit_mesh(ob.data);bm.faces.ensure_lookup_table();bm.faces.index_update()
        layer=bm.faces.layers.int.get(TAG)
        return [int(f[layer]) for f in bm.faces] if layer is not None else None
    a=ob.data.attributes.get(TAG)
    return [int(x.value) for x in a.data] if a else None


@_draw_memo
def region_rows(root, mesh):
    """One row per original compressed geometry, never infer owner from color/name."""
    from collections import Counter
    if mesh.get('hk_v93_region_id') is not None:
        rid=int(mesh['hk_v93_region_id'])
        return [(rid,author.label(mesh,mesh.name),surface_owners(root,mesh),len(mesh.data.polygons))]
    names=json.loads(mesh.get('hk_region_names','{}'))
    keys=list(dict.fromkeys(tuple(r['key'][:2]) for r in json.loads(mesh.get('hk_editor_section_owners','[]')) if r.get('key')))
    rows=json.loads(mesh.get('hk_editor_section_owners','[]'))
    bodies=surface_owners(root,mesh)
    counts=Counter(face_values(mesh,REGION_ID))
    result=[]
    fixed=mesh.get("hk_v93_region_id")
    for rid,key in ([(int(fixed),keys[0])] if fixed is not None and len(keys)==1 else enumerate(keys,1)):
        refs={tuple(r['body'][:2]) for r in rows if tuple(r.get('key',[])[:2])==key and r.get('body')}
        owners=[b for b in bodies if (record(b).get('item'),record(b).get('element')) in refs or key[0] in json.loads(b.get('hk_editor_surface_refs','[]'))]
        if counts.get(rid,0):result.append((rid,author.label(mesh,names.get(str(rid),'Region %d'%rid),rid),owners,counts[rid]))
    draft=_draw_value(author.draft_regions,root)
    for rid,n in sorted(counts.items()):
        if str(rid) not in draft or not n:continue
        info=draft[str(rid)];own=[b for b in hk_safe_descendants(root) if b.get('hk_editor_kind')=='BODY' and b.get('hk_author_uuid',b.name)==info.get('owner')]
        result.append((rid,author.label(mesh,info['name'],rid),own,n))
    return result


@_draw_memo
def face_values(ob, attr, selected=False):
    if attr==REGION_ID and ob.get('hk_v93_region_id') is not None:
        rid=int(ob['hk_v93_region_id'])
        if ob.mode=='EDIT':
            import bmesh
            return [rid for f in bmesh.from_edit_mesh(ob.data).faces if not selected or (f.select and not f.hide)]
        return [rid]*len(ob.data.polygons) if not selected else []
    if ob.mode=='EDIT':
        import bmesh
        bm=bmesh.from_edit_mesh(ob.data);layer=bm.faces.layers.int.get(attr)
        if layer is None:return []
        predicted=author.resolved_edit_regions(ob,bm) if attr==REGION_ID else {}
        return [int(predicted.get(f,f[layer])) for f in bm.faces if not selected or (f.select and not f.hide)]
    a=ob.data.attributes.get(attr)
    return [int(x.value) for x in a.data] if a is not None and not selected else []


def select_surface_faces(context, ob, region=-1, tag=-1):
    import bmesh
    if context.object!=ob or ob.mode!='EDIT' or len(context.objects_in_mode)>1:
        if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
        old=context.object
        if old and old!=ob and old.get('hk_editor_kind') in {'BODY','PIECE','INSTANCE','GROUP','MATERIAL','MOTION','COMPOUND_GROUP','SURFACE_GROUP','MODULE'}:old.hide_set(True)
        root=root_of(ob)
        if root.get('hk_editor_view')=='CONVEX':apply_view(context,root,'SURFACE')
        select_obj(context,ob)
        bpy.ops.object.mode_set(mode='EDIT')
    author.reconcile_surface(ob)
    if region>=0:ob['hk_author_last_region']=region
    bm=bmesh.from_edit_mesh(ob.data)
    rl=bm.faces.layers.int.get(REGION_ID);tl=bm.faces.layers.int.get(TAG)
    if (region>=0 and rl is None) or (tag>=0 and tl is None):raise ValueError('Missing face attributes; reimport asset')
    context.tool_settings.mesh_select_mode=(False,False,True);bm.select_mode={'FACE'}
    bm.select_history.clear()
    for f in bm.faces:f.select_set(False)
    for e in bm.edges:e.select_set(False)
    for v in bm.verts:v.select_set(False)
    for f in bm.faces:
        if not f.hide and (region<0 or f[rl]==region) and (tag<0 or f[tl]==tag):f.select_set(True)
    bm.select_flush_mode();bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)
    if tag>=0:ob.hk_surface_choice=tag
    paint_colors(ob);show_surface_colors(context);redraw()


class HK_OT_surface_region(bpy.types.Operator):
    bl_idname='object.hk_surface_region';bl_label='Select collision region faces';bl_options={'UNDO'}
    target: StringProperty()
    region: IntProperty(default=-1)
    tag: IntProperty(default=-1)
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode in {'OBJECT','EDIT_MESH'}
    def execute(self,context):
        ob=context.scene.objects.get(self.target)
        if not ob or not ob.get('wot_havok_surface_editor') or root_of(ob) not in roots_of(context.object):return {'CANCELLED'}
        try:select_surface_faces(context,ob,self.region,self.tag)
        except Exception as e:self.report({'ERROR'},str(e));return {'CANCELLED'}
        return {'FINISHED'}


def paint_colors(ob, mode=None):
    if ob.get('hk_v93_region_id') is not None:return
    mesh=ob.data
    mode='REGION'  # Shape regions are the only editor display mode; retain native tags internally.
    ob['hk_color_mode']=mode
    attr_name, color_name = (REGION_ID, REGION) if mode=='REGION' else (TAG, COLOR)
    if ob.mode=='EDIT':
        import bmesh
        bm=bmesh.from_edit_mesh(mesh); layer=bm.faces.layers.int.get(attr_name)
        if layer is None:return
        c=bm.loops.layers.float_color.get(color_name) or bm.loops.layers.float_color.new(color_name)
        for f in bm.faces:
            rgba=color(int(f[layer]))
            for loop in f.loops:loop[c]=rgba
        bmesh.update_edit_mesh(mesh,loop_triangles=False,destructive=False)
    else:
        attr=mesh.attributes.get(attr_name)
        if not attr:return
        ca=mesh.color_attributes.get(color_name) or mesh.color_attributes.new(name=color_name,type='FLOAT_COLOR',domain='CORNER')
        for p in mesh.polygons:
            rgba=color(int(attr.data[p.index].value))
            for lp in p.loop_indices:ca.data[lp].color=rgba
    # Use the attribute for Solid shading. Real native material slots stay intact.
    for i,a in enumerate(mesh.color_attributes):
        if a.name==color_name:mesh.color_attributes.active_color_index=i;break


def install_surface(ob, raw, graph=None):
    from . import havok_normal
    meta=havok_normal._read_meta(ob)
    tags=all_tags(MeshReader(raw))
    owner_map=map_collision_bodies(raw)['bindings']
    from .havok_native_materials import map_collision_materials
    material_map=map_collision_materials(raw)['bindings']
    ob['hk_region_contact_map']=json.dumps({str(k):list(v) for k,v in material_map.items()})
    ob['hk_editor_section_owners']=json.dumps([{'key':row['key'],'body':owner_map.get(row['key'][0],None)} for row in meta['rows']])
    values=[-1]*len(ob.data.polygons)
    regions=[0]*len(ob.data.polygons)
    region_names={}; region_ids={}
    body_names={(b['item'],b['element']):b['name'] for b in (graph or {}).get('bodies',[])}
    for row in meta['rows']:
        data=tags.get(tuple(row['key']))
        key=tuple(row['key'][:2])
        if key not in region_ids:
            rid=len(region_ids)+1;region_ids[key]=rid
            owner=owner_map.get(key[0]);label=body_names.get(tuple(owner[:2])) if owner else None
            region_names[str(rid)]=(label+' | ' if label else '')+'Shape %d:%d'%key
        for fid in row['source_face_ids']:regions[fid-1]=region_ids[key]
        if data is None:continue
        # Face IDs are one-based, primitive positions include reserved slots.
        for fid,idx in zip(row['source_face_ids'],row.get('primitive_positions',[])):
            values[fid-1]=data[idx]
    core._face_int_attribute(ob.data,TAG,values)
    core._face_int_attribute(ob.data,REGION_ID,regions)
    ob['hk_region_names']=json.dumps(region_names)
    ob['wot_havok_surface_editor']=True
    # Default to distinct region colors when all native tags are identical.
    paint_colors(ob,'REGION')


def surface_plan(ob, raw, snaps):
    """Do not let topology changes silently transfer heterogeneous tags."""
    from . import havok_normal
    from .havok_stage6_codec import MeshReader
    meta=havok_normal._read_meta(ob); current=face_tags(ob)
    if current is None:
        if ob.get('wot_havok_surface_editor'):raise ValueError('Missing surface tag attribute; reimport')
        return {}  # legacy blend
    verts,polys,ids,sections,face_ids,mat_ids=havok_normal._geometry(ob)
    tags=all_tags(MeshReader(raw)); plan={}
    rows=meta['rows']; snapshots={tuple(s[k] for k in ('data_item','element','section')):s for s in snaps}
    assoc=havok_normal._assign_faces(rows,verts,polys,ids,sections,face_ids,mat_ids,list(ob.data.materials))
    for ri,row in enumerate(rows,1):
        key=tuple(row['key']); old=tags.get(key); snap=snapshots[key]
        source_ids=row['source_face_ids']; positions=row.get('primitive_positions',[])
        entries=sorted(assoc.get(ri,[])); new_ids=[face_ids[i] for i,_ in entries]
        same_topology=(new_ids==source_ids and snap['vertex_orig_ids']==list(range(1,len(row['vertex_ids'])+1)) and [list(f) for f in snap['faces']]==row['original_faces'])
        if old is None:
            if any(current[i]!=-1 for i,_ in entries) or not same_topology:raise ValueError('Unresolved surface tag layout; only original topology can be preserved: '+str(key))
            continue
        if len(positions)!=len(source_ids):raise ValueError('Missing primitive mapping; reimport Havok')
        if not same_topology:
            if len(set(old))!=1 or any(current[i]!=old[0] and not (current[i]==0 and face_ids[i] not in source_ids) for i,_ in entries):
                raise ValueError('Tagged or reassigned faces require unchanged primitive topology: '+str(key))
            continue  # original one-run writer preserves the uniform tag
        new=list(old)
        for (i,_),p in zip(entries,positions):new[p]=current[i]
        if new!=old:plan[key]=new
    return plan


def _transform(pos,rot,scale=(1,1,1)):
    p=Vector(pos[:3]); q=Quaternion((rot[3],rot[0],rot[1],rot[2]))
    if sum(x*x for x in q)<1e-16:raise ValueError('Invalid quaternion')
    q.normalize()
    return BASIS @ Matrix.LocRotScale(p,q,Vector(scale)) @ BASIS.inverted()


def _empty(collection,root,parent,name,kind,record):
    ob=bpy.data.objects.new(name,None);collection.objects.link(ob);ob.parent=parent
    ob.empty_display_type='PLAIN_AXES';ob.empty_display_size=.12
    tagged(ob,root);ob['hk_editor_kind']=kind
    ob['hk_editor_record']=json.dumps(record,separators=(',',':'))
    ob.lock_location=(True,)*3;ob.lock_rotation=(True,)*3;ob.lock_scale=(True,)*3
    fields={}
    for i,(path,value) in enumerate(record.get('values',{}).items()):
        k='hk_value_%02d'%i; ob[k]=value;fields[path]=k
        ob.id_properties_ui(k).update(description=path)
    ob['hk_editor_fields']=json.dumps(fields)
    return ob


def _preview_signature(ob):
    payload=[[[float(x) for x in r] for r in ob.matrix_basis], [list(v.co) for v in ob.data.vertices], [list(p.vertices) for p in ob.data.polygons]]
    return hashlib.sha256(json.dumps(payload,separators=(',',':')).encode()).hexdigest()


def build_graph(root, collection, raw, made, graph_data=None, compressed_owners=None):
    rd,g=graph_data or inspect(raw);body_objs={};piece_objs={};preview_count=0
    compressed_owners=compressed_owners or {}
    def make(parent,label,kind,rec):
        ob=_empty(collection,root,parent,label,kind,rec);made.append(ob);return ob
    def hull(parent,shape_ref,label,depth=0):
        nonlocal preview_count
        if not shape_ref or depth>24:return
        it=rd.item(shape_ref)
        if it['count']!=1:return
        s=rd.read(shape_ref)[0]
        if it['type']=='hknpCompoundShape':
            for i,inst in enumerate(rd.read(ref(s.get('instances',{}),'elements'))):
                child=ref(inst,'shape')
                # Free slots are not live shape instances.
                if not child:continue
                p=inst.get('translation');sc=inst.get('scale');rot=inst.get('rotation')
                if not isinstance(p,dict) or not isinstance(sc,dict) or not rot:continue
                tr=make(parent,'Instance %d'%i,'INSTANCE',{'shape':child,'shape_tag':inst.get('shapeTag'),'instance_index':i,'parent_shape':shape_ref})
                tr.matrix_basis=_transform([p[k] for k in 'xyz'],rot,[sc[k] for k in 'xyz'])
                hull(tr,child,label,depth+1)
        elif it['type'] in ('hknpConvexShape','hknpBoxShape','hknpTriangleShape','hknpSphereShape','hknpCylinderShape') and 'hull' in s:
            try:
                if it['type']=='hknpTriangleShape':
                    v=[tuple(x[k] for k in 'xyz') if isinstance(x,dict) else tuple(x[:3]) for x in rd.read(ref(s['hull'],'vertices'))]
                    if len(v)!=3:return
                    f=[(0,1,2)]
                else:
                    try:v,f=convex(rd,s)
                    except ValueError:
                        if it['type'] not in ('hknpSphereShape','hknpConvexShape'):raise
                        v=[tuple(x[k] for k in 'xyz') if isinstance(x,dict) else tuple(x[:3]) for x in rd.read(ref(s['hull'],'vertices'))]
                        if not v or (it['type']=='hknpConvexShape' and s.get('flags') not in (1,67)):raise
                        f=[]
            except ValueError:return
            mesh=bpy.data.meshes.new(label+' Hull');mesh.from_pydata([blender_xyz(p) for p in v],[],[face(row) for row in f]);mesh.update()
            ob=bpy.data.objects.new(label+' | Convex preview',mesh);collection.objects.link(ob);ob.parent=parent;made.append(ob)
            tagged(ob,root);ob['hk_editor_kind']='CONVEX';tag=record(parent).get('shape_tag')
            from .havok_convex_rebuild import dependency_reason
            reason=dependency_reason(rd,shape_ref,s) if it['type']=='hknpConvexShape' else 'special shape subtype'
            ob['hk_editor_record']=json.dumps({'shape':shape_ref,'shape_type':it['type'],'shape_tag':tag,'rebuild_dependency':reason})
            ob['hk_editor_preview_hash']=_preview_signature(ob);ob['hk_editor_preview_id']='%d'%preview_count
            ob.hide_render=True;ob.display_type='SOLID';ob.color=color(tag) if isinstance(tag,int) and tag!=65535 else (*colorsys.hsv_to_rgb((preview_count*.61803398875)%1,.58,.8),1)
            ca=mesh.color_attributes.new(name='HK Convex Color',type='FLOAT_COLOR',domain='CORNER')
            ca.data.foreach_set('color',list(ob.color)*len(mesh.loops))
            mesh.color_attributes.active_color_index=0
            ob.lock_location=(False,)*3;ob.lock_rotation=(False,)*3;ob.lock_scale=(False,)*3
            preview_count+=1
    for r in g['bodies']:
        # Retain the placeholder record, but do not pretend it is a dynamic body.
        ob=make(root,'Body %s [%d:%d]'%(r['name'] or 'unnamed',r['item'],r['element']),'BODY',r)
        ob['hk_editor_surface_refs']=json.dumps(sorted(compressed_owners.get((r['item'],r['element']),())))
        ob.matrix_basis=_transform(r['position'],r['orientation']);body_objs[(r['item'],r['element'])]=ob
        # Move only dynamic, non-compressed bodies. Compressed geometry is a merged
        # editable mesh with independent placement frames; moving its body alone is unsafe.
        if r.get('motion_switchable') and (r['item'],r['element']) not in compressed_owners and (r['shape'] or any(p.get('body') and tuple(p['body'])==(r['item'],r['element']) for p in g['pieces'])):
            ob['hk_editor_can_move']=True;ob.lock_location=(False,)*3;ob.lock_rotation=(False,)*3
            ob.rotation_mode='QUATERNION'
        ob.empty_display_size=.07
        if r['shape']:hull(ob,r['shape'],r['name'] or 'Body')
    for kind,key in [('MOTION','motions'),('MATERIAL','materials')]:
        if not g[key]:continue
        group=make(root,'Shared '+key,'GROUP',{})
        for r in g[key]:
            ob=make(group,'%s %d:%d'%(kind.title(),r['item'],r['element']),kind,r)
            ob.empty_display_size=.04
    # Hierarchy transforms are explicitly hierarchy-relative, not parent-local.
    for r in g['pieces']:
        parent=body_objs.get(tuple(r['body'] or ()),root)
        if r['parent']!=65535:parent=piece_objs.get((r['item'],r['parent']),parent)
        ob=make(parent,r['name'],'PIECE',r);piece_objs[(r['item'],r['element'])]=ob
        if r['transform']:
            t=r['transform'];mat=_transform(t['translation'],t['rotation'])
            if parent.get('hk_editor_kind')=='PIECE':
                p=json.loads(parent['hk_editor_record']).get('transform')
                if p:mat=_transform(p['translation'],p['rotation']).inverted() @ mat
            ob.matrix_basis=mat
        # Compound root duplicates its children; don't display it a second time.
        if not any(x['item']==r['item'] and x['parent']==r['element'] for x in g['pieces']):hull(ob,r['shape'],r['name'])
    init_game_body_selection(root,(rd,g),body_objs)
    author.init_destruction(root,g)
    try:profiles.init(root,raw)
    except Exception as exc:
        root['hk_profile_catalog_error']=str(exc)
        print('[Havok V4.4] Profile catalog unavailable:',exc)
    root['hk_editor_preview_count']=preview_count
    root['hk_editor_graph_count']=len(g['bodies'])+len(g['motions'])+len(g['materials'])+len(g['pieces'])
    for ob in made:
        if ob.get('wot_havok_editor_node') and ob.type=='EMPTY':
            ob['hk_editor_transform']=json.dumps([list(r) for r in ob.matrix_basis])


def collect_convex_changes(root):
    """Mesh and local Object transforms are baked into native hull coordinates."""
    changes={};all_instances={}
    for ob in hk_safe_descendants(root):
        if ob.get('hk_editor_kind')!='CONVEX' or ob.get('hk_author_draft'):continue
        sid=record(ob).get('shape')
        if not sid:continue
        changed=_preview_signature(ob)!=ob.get('hk_editor_preview_hash')
        all_instances.setdefault(sid,[]).append((ob,changed))
    for sid,instances in all_instances.items():
        if not any(hit for _,hit in instances):continue
        if len(instances)!=1:raise ValueError('Convex ITEM %d is shared; instance-specific native cloning is required'%sid)
        ob=instances[0][0]
        if ob.mode=='EDIT':ob.update_from_editmode()
        transform=BASIS.inverted() @ ob.matrix_basis
        verts=[tuple(transform @ v.co) for v in ob.data.vertices]
        faces=[face(tuple(p.vertices)) for p in ob.data.polygons]
        changes[sid]=(verts,faces)
    return changes

def collect_edits(root):
    edits=[];seen=set();preview_ids=set(); record_ids=set(); count=0
    for ob in hk_safe_descendants(root):
        if ob.get('hk_author_draft'):continue  # exported by native graph builder, not an imported record
        if not ob.get('wot_havok_editor_node'):continue
        if ob.get('wot_havok_import_group')!=root.get('wot_havok_import_group'):raise ValueError('Foreign Havok graph object')
        kind=ob.get('hk_editor_kind')
        if kind=='CONVEX':
            if ob.mode=='EDIT':raise ValueError('Exit convex preview Edit Mode before export')
            # Geometry changes are handled by the dedicated native convex writer below.
            ident=ob.get('hk_editor_preview_id')
            if ident in preview_ids:raise ValueError('Duplicated convex preview')
            preview_ids.add(ident);continue
        saved=ob.get('hk_editor_transform')
        rec=json.loads(ob.get('hk_editor_record','{}')); fields=json.loads(ob.get('hk_editor_fields','{}'))
        if saved and any(abs(a-b)>1e-6 for ra,rb in zip(json.loads(saved),ob.matrix_basis) for a,b in zip(ra,rb)):
            old=Matrix(json.loads(saved));new=ob.matrix_basis
            if kind!='BODY' or not ob.get('hk_editor_can_move'):
                raise ValueError('Unsupported physics node transform: '+ob.name)
            # Body transforms are rigid. Shape scale must be rebuilt, not stored in a quaternion.
            m=new.to_3x3(); gram=m.transposed() @ m
            if abs(m.determinant()-1)>1e-5 or any(abs(gram[i][j]-(1 if i==j else 0))>1e-5 for i in range(3) for j in range(3)):
                raise ValueError('Body must have unit scale and no shear: '+ob.name)
            if (new.translation-old.translation).length>1e-6:
                xyz=BASIS.inverted().to_3x3() @ new.translation
                for i,v in enumerate(xyz):
                    if not math.isfinite(v):raise ValueError('Invalid body position')
                    edits.append({'item':rec['item'],'element':rec['element'],'path':'position[%d]'%i,'value':float(v)})
            if any(abs(old[i][j]-new[i][j])>1e-6 for i in range(3) for j in range(3)):
                q=(BASIS.inverted() @ new @ BASIS).to_quaternion();q.normalize()
                src=rec['orientation'];before=Quaternion((src[3],src[0],src[1],src[2]))
                if q.dot(before)<0:q.negate()
                for i,v in enumerate((q.x,q.y,q.z,q.w)):
                    edits.append({'item':rec['item'],'element':rec['element'],'path':'orientation[%d]'%i,'value':float(v)})
        if kind in ('BODY','MOTION','MATERIAL','PIECE'):
            ident=(kind,rec.get('item'),rec.get('element'),rec.get('asset'))
            if ident in record_ids:raise ValueError('Duplicated Havok physics node: '+ob.name)
            record_ids.add(ident);count+=1
        for path,k in fields.items():
            orig=rec['values'][path];val=ob.get(k,orig)
            if val==orig:continue
            if not isinstance(val,(int,float)) or not math.isfinite(val):raise ValueError('Invalid '+path)
            if path=='motionType' and (not rec.get('motion_switchable') or type(val)!=int or val not in (0,2)):
                raise ValueError('Unsupported motion type conversion: '+ob.name)
            if path=='mass' and val<=0 and (motion_type(ob)==2 or val!=orig):raise ValueError('Body mass must be positive')
            if path in ('linearDamping','angularDamping','dynamicFriction','staticFriction') and val<0:raise ValueError('Negative '+path)
            if path=='restitution' and not 0<=val<=1:raise ValueError('Restitution outside [0,1]')
            ident=(rec['item'],rec['element'],path)
            if ident in seen:raise ValueError('Duplicated editor field '+str(ident))
            seen.add(ident);edits.append({'item':ident[0],'element':ident[1],'path':path,'value':val})
    if len(preview_ids)!=root.get('hk_editor_preview_count',0) or count!=root.get('hk_editor_graph_count',0):raise ValueError('Missing or duplicated Havok graph records; reimport')
    return edits


class HK_OT_surface_bone_init(bpy.types.Operator):
    bl_idname='object.hk_surface_bone_init'
    bl_label='Enable Surface Bone Mapping'
    bl_description='Create the per-region bone slot only when clicked; -1 is automatic'
    bl_options={'REGISTER','UNDO'}
    target: StringProperty()
    region_id: IntProperty(default=0,min=0)

    @classmethod
    def poll(cls,context):
        return editor_poll(context) and context.mode in {'OBJECT','EDIT_MESH'}

    def execute(self,context):
        ob=context.scene.objects.get(self.target)
        if ob is None or not ob.get('wot_havok_surface_editor'):
            self.report({'ERROR'},'Surface mesh not found');return {'CANCELLED'}
        if root_of(ob) not in roots_of(context.object):
            self.report({'ERROR'},'Surface mesh belongs to another Havok resource');return {'CANCELLED'}
        regions=sorted(set(face_values(ob,REGION_ID)))[:16]
        if self.region_id not in regions:
            self.report({'ERROR'},'Surface region not found');return {'CANCELLED'}
        key='hk_fresh_surface_bone_%d'%self.region_id
        if key not in ob:
            ob[key]=-1
            ob.id_properties_ui(key).update(min=-1,max=15,description='Driven bone palette index; -1 = auto')
        redraw()
        return {'FINISHED'}


class HK_OT_pro_surface_mass_init(bpy.types.Operator):
    bl_idname='object.hk_pro_surface_mass_init'
    bl_label='Enable Surface Region Mass'
    bl_options={'REGISTER','UNDO'}
    target: StringProperty()
    region_id: IntProperty(default=0,min=0)
    def execute(self,context):
        ob=context.scene.objects.get(self.target)
        if ob is None or not ob.get('wot_havok_surface_editor') or root_of(ob) not in roots_of(context.object) or self.region_id not in set(face_values(ob,REGION_ID)):
            self.report({'ERROR'},'Surface region not found');return {'CANCELLED'}
        key='hk_pro_surface_mass_%d'%self.region_id
        if key not in ob:
            ob[key]=0.0;ob.id_properties_ui(key).update(min=0.0,description='Region mass in kg; 0 = automatic from density and hull volume')
        redraw();return {'FINISHED'}


class HK_OT_surface_view(bpy.types.Operator):
    bl_idname='object.hk_surface_view';bl_label='Show Shape Region Colors'
    @classmethod
    def poll(cls,context):
        return bool(context.object and context.object.get('wot_havok_surface_editor'))
    def execute(self,context):
        paint_colors(context.object)
        show_surface_colors(context)
        return {'FINISHED'}


class HK_OT_surface_assign(bpy.types.Operator):
    bl_idname='object.hk_surface_assign';bl_label='Assign Existing Surface Tag';bl_options={'UNDO','REGISTER'}
    def execute(self,context):
        import bmesh
        from . import havok_normal
        from .havok_stage6_codec import MeshReader
        ob=context.object
        try:
            if ob.mode!='EDIT':raise ValueError('Select faces in Edit Mode')
            bm=bmesh.from_edit_mesh(ob.data);a=bm.faces.layers.int.get(TAG);s=bm.faces.layers.int.get('hk_normal_section')
            if a is None or s is None:raise ValueError('Missing source face attributes')
            if ob.get('hk_author_draft'):
                for f in bm.faces:
                    if f.select and not f.hide:f[a]=int(ob.hk_surface_choice)
                paint_colors(ob,'TAG');show_surface_colors(context);return {'FINISHED'}
            rows=havok_normal._read_meta(ob)['rows'];tag=int(ob.hk_surface_choice)
            allsrc=all_tags(MeshReader(core._load_embedded_source(ob)))
            selected=[f for f in bm.faces if f.select and not f.hide]
            if not selected:raise ValueError('No selected faces')
            for f in selected:
                ri=int(f[s])-1
                if not 0<=ri<len(rows):raise ValueError('Face has no source section')
                key=tuple(rows[ri]['key'])
                if allsrc.get(key) is None or tag not in {v for k,vs in allsrc.items() if k[:2]==key[:2] for v in (vs or [])}:raise ValueError('Tag is not an existing tag of this collision mesh')
            for f in selected:f[a]=tag
            paint_colors(ob,'TAG');show_surface_colors(context);return {'FINISHED'}
        except Exception as e:self.report({'ERROR'},str(e));return {'CANCELLED'}


def show_surface_colors(context, mode=None):
    if mode is None:
        root=root_of(context.object)
        mode=root.get('hk_editor_view','SURFACE') if root is not None else 'SURFACE'
    # Parts use object colors: new Edit Mode faces are colored without changing
    # BMesh data, undo, native topology, or the Surface region attributes.
    for area in (context.screen.areas if context.screen else []):
        if area.type=='VIEW_3D':
            shading=area.spaces.active.shading
            shading.type='SOLID';shading.color_type='OBJECT' if mode=='CONVEX' or (body_colors.enabled(context.scene) and not body_colors.normal_edit(context)) else 'VERTEX'
            area.spaces.active.overlay.show_relationship_lines=False
            area.tag_redraw()


def roots_of(ob):
    if not ob:return []
    root=root_of(ob)
    if root and root.get('wot_havok_import_mode') in ('NORMAL','PRO'):return [root]
    if ob.get('wot_havok_tank_root'):
        return [o for o in ob.children if o.get('wot_havok_root') and o.get('wot_havok_import_mode') in ('NORMAL','PRO')]
    return []


def editor_poll(context):
    ob=context.object
    return bool(ob and (context.mode!='OBJECT' or ob.select_get()) and roots_of(ob))


@_draw_memo
def record(ob):return json.loads(ob.get('hk_editor_record','{}'))


@_draw_memo
def body_of(ob):
    while ob:
        if ob.get('hk_editor_kind')=='BODY':return ob
        ob=ob.parent
    return None


def ancestor_of_kind(ob,kind):
    while ob:
        if ob.get('hk_editor_kind')==kind:return ob
        ob=ob.parent
    return None


@_draw_memo
def piece_of(ob):return ancestor_of_kind(ob,'PIECE')


@_draw_memo
def piece_shapes(piece):
    # A child piece has its own binding, not its parent's binding.
    return [o for o in hk_safe_descendants(piece) if o.get('hk_editor_kind')=='CONVEX' and piece_of(o)==piece]


class HK_OT_related(bpy.types.Operator):
    bl_idname='object.hk_related';bl_label='Select associated Havok object'
    target: StringProperty()
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode=='OBJECT'
    def execute(self,context):
        ob=context.scene.objects.get(self.target)
        if ob is None or root_of(ob) not in roots_of(context.object):return {'CANCELLED'}
        root=root_of(ob)
        if ob.get('hk_editor_kind')=='CONVEX' and root.get('hk_editor_view')!='CONVEX':apply_view(context,root,'CONVEX')
        elif ob.get('hk_editor_kind')=='PIECE' and root.get('hk_editor_view')=='SURFACE':apply_view(context,root,'CONVEX')
        elif ob.get('wot_havok_surface_editor'):apply_view(context,root,'SURFACE')
        if ob.get('hk_editor_kind')=='BODY':context.scene.hk_editor_tab='BODIES'
        elif ob.get('wot_havok_surface_editor'):context.scene.hk_editor_tab='SURFACES'
        elif ob.get('hk_editor_kind') in {'CONVEX','PIECE','INSTANCE'}:context.scene.hk_editor_tab='PARTS'
        old=context.object
        if old!=ob and old and old.get('hk_editor_kind') in {'BODY','PIECE','INSTANCE','GROUP','MATERIAL','MOTION','COMPOUND_GROUP','SURFACE_GROUP','MODULE'}:old.hide_set(True)
        select_obj(context,ob);return {'FINISHED'}


def related_button(layout,ob,text,icon='OBJECT_DATA'):
    row=layout.row();row.enabled=bpy.context.mode=='OBJECT'
    row.operator('object.hk_related',text=text,icon=icon).target=ob.name


def velocity(ob, key):
    root=root_of(ob)
    fields=json.loads(ob.get('hk_editor_fields','{}'))
    keys=[fields.get('%s[%d]'%(key,i)) for i in range(3)]
    if not all(keys):return None
    x,y,z=(float(ob[k]) for k in keys)
    if root is not None and root.get(AXIS_KEY)!=AXIS_VERSION:return Vector((x,-z,y))
    return Vector(blender_angular((x,y,z)) if key=='angularVelocity' else blender_xyz((x,y,z)))


def _hk_motion_from_inputs(ob):
    """Draft only. Motion profile -> Dynamic, no profile+velocity -> Keyframed,
    no profile+zero velocity -> Static. Imported Body never altered.
    """
    if not ob.get('hk_author_draft') or ob.get('hk_editor_kind')!='BODY':return
    if ob.get('hk_v59_explicit_motion'):return  # Motion is a user choice, not inferred from speed/profile.
    root=root_of(ob)
    if not root:return
    try:has_profile=profiles.current(root,ob,'MOTION')!='NONE'
    except (KeyError,ValueError):has_profile=False
    v=velocity(ob,'linearVelocity')
    w=velocity(ob,'angularVelocity')
    moving=bool((v and v.length>1.e-8) or (w and w.length>1.e-8))
    target=2 if has_profile else (1 if moving else 0)
    r=record(ob)
    r['motion_type']=target
    r.setdefault('values',{})['motionType']=target
    ob['hk_editor_record']=json.dumps(r,separators=(',',':'))
    ob['hk_fresh_aux_motion_type']=target
    if target in (0,1):
        ob['hk_fresh_aux_linear_velocity_havok']=tuple(float(x) for x in (BASIS.inverted().to_3x3() @ (v if v is not None else Vector((0,0,0)))))
        ob['hk_fresh_aux_angular_velocity_havok']=havok_angular(w if w is not None else (0,0,0))
    bodies=[b for b in hk_safe_descendants(root) if b.get('hk_editor_kind')=='BODY']
    dyn=[b for b in bodies if motion_type(b)==2]
    extras=[b for b in bodies if b is not dyn[0]] if len(dyn)==1 else []
    if len(bodies)==2 and len(dyn)==1 and len(extras)==1 and motion_type(extras[0]) in (0,1):
        extras[0]['hk_fresh_auxiliary_body']=True
        root['hk_fresh_auxiliary_mode']='ACTIVE'
    elif str(root.get('hk_fresh_auxiliary_mode','')).upper()=='ACTIVE':
        if 'hk_fresh_auxiliary_mode' in root:del root['hk_fresh_auxiliary_mode']
        for b in bodies:
            if b.get('hk_fresh_auxiliary_body'):
                del b['hk_fresh_auxiliary_body']


def set_velocity(ob,key,value):
    root=root_of(ob)
    if root is not None:migrate_draft(root)
    if ob.get('hk_editor_kind')=='BODY' and not ob.get('hk_author_draft') and not v61.is_live_body(ob):
        return
    if v61.is_live_body(ob) and motion_type(ob)==0:return
    if ob.get('hk_v59_explicit_motion') and motion_type(ob)==0:return
    fields=json.loads(ob.get('hk_editor_fields','{}'))
    v=(float(value[0]),float(value[2]),-float(value[1])) if root is not None and root.get(AXIS_KEY)!=AXIS_VERSION else (havok_angular(value) if key=='angularVelocity' else havok_xyz(value))
    if not all(math.isfinite(x) for x in v):raise ValueError('Velocity must be finite')
    for i,x in enumerate(v):
        k=fields.get('%s[%d]'%(key,i))
        if k is not None:ob[k]=x
    _hk_motion_from_inputs(ob)
    redraw()


def angular_spherical(ob):
    w=velocity(ob,'angularVelocity')
    if w is not None and w.length>1e-8:
        return w.length, (math.atan2(w.y,w.x) if math.hypot(w.x,w.y)>1e-8 else float(ob.get('hk_spin_phi_hint',0.))), math.acos(max(-1.,min(1.,w.z/w.length)))
    return 0.,float(ob.get('hk_spin_phi_hint',0.)),float(ob.get('hk_spin_theta_hint',0.))


def set_angular_spherical(ob,index,value):
    vals=list(angular_spherical(ob));vals[index]=float(value)
    speed,phi,theta=vals
    ob['hk_spin_phi_hint']=phi;ob['hk_spin_theta_hint']=theta
    set_velocity(ob,'angularVelocity',(speed*math.sin(theta)*math.cos(phi),speed*math.sin(theta)*math.sin(phi),speed*math.cos(theta)))


def redraw():
    body_colors.request()
    wm=bpy.context.window_manager
    if wm:
        for w in wm.windows:
            for area in w.screen.areas:
                if area.type=='VIEW_3D':area.tag_redraw()


def _redraw_update(self, context):
    redraw()

def _advanced_update(self, context):
    if not self.hk_editor_advanced:
        self.hk_editor_material_open=False
        self.hk_editor_motion_open=False
    redraw()


def view_nodes(root):return list(hk_safe_descendants(root))


def apply_view(context,root,mode):
    root['hk_editor_view']=mode
    if mode=='CONVEX' and root.get('wot_havok_import_mode')=='PRO':
        from .havok_part_colors import assign_parts
        assign_parts(hk_safe_descendants(root))
    current=context.object
    for ob in view_nodes(root):
        kind=ob.get('hk_editor_kind')
        if kind=='CONVEX':
            ob.hide_set(mode!='CONVEX')
        elif ob.get('wot_havok_surface_editor') or ob.get('wot_havok_normal_mesh'):
            ob.hide_set(mode=='CONVEX')
            if ob.get('wot_havok_surface_editor') and ob.get('hk_color_mode')!='REGION':paint_colors(ob,'REGION')
        elif kind in {'MODULE','GROUP','MATERIAL','MOTION','INSTANCE','PIECE','BODY','COMPOUND_GROUP','SURFACE_GROUP'}:
            ob.hide_set(ob!=current)
    show_surface_colors(context,mode)
    redraw()


def prepare_view(context,root):
    has_surface=any(o.get('wot_havok_normal_mesh') for o in hk_safe_descendants(root))
    apply_view(context,root,'SURFACE' if has_surface else 'CONVEX')
    show_surface_colors(context)


def select_obj(context,ob):
    if context.mode!='OBJECT':raise ValueError('Exit Edit Mode first')
    for o in list(context.selected_objects):o.select_set(False)
    ob.hide_set(False);ob.select_set(True);context.view_layer.objects.active=ob
    redraw()


class HK_OT_graph_view(bpy.types.Operator):
    bl_idname='object.hk_graph_view';bl_label='Havok View'
    action: EnumProperty(items=[(x,x.title(),'') for x in ('SURFACE','CONVEX','OVERLAY','ROOT','HIDE','SHOW')])
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode=='OBJECT'
    def execute(self,context):
        roots=roots_of(context.object)
        action={'HIDE':'SURFACE','SHOW':'OVERLAY'}.get(self.action,self.action)
        if action=='ROOT':select_obj(context,roots[0]);return {'FINISHED'}
        if action in {'SURFACE','CONVEX'}:context.scene.hk_editor_tab='SURFACES' if action=='SURFACE' else 'PARTS'
        active=context.object
        for r in roots:apply_view(context,r,action)
        if len(roots)==1:
            root=roots[0]
            if action=='SURFACE':
                found=next((o for o in hk_safe_descendants(root) if o.get('wot_havok_normal_mesh') or o.get('wot_havok_surface_editor')),None)
                if found:select_obj(context,found)
                else:select_obj(context,root);self.report({'INFO'},'No compressed mesh in this file')
            elif active is None or active.hide_get():select_obj(context,root)
        show_surface_colors(context);return {'FINISHED'}


_SEARCH_ITEMS=[]
def search_nodes(self,context):
    global _SEARCH_ITEMS
    _SEARCH_ITEMS=[]
    for root in roots_of(context.object):
        for ob in hk_safe_descendants(root):
            kind=ob.get('hk_editor_kind')
            if kind==self.kind or (self.kind=='PART' and (kind=='PIECE' or (kind=='CONVEX' and piece_of(ob) is None))):
                r=record(ob);label=r.get('name') or ob.name
                if self.kind=='PART':label+='  |  '+('Piece' if kind=='PIECE' else 'Shape')
                if self.kind=='BODY':
                    if root.get('wot_havok_procedural_no_source') and v59.get_mode(ob)=='FRACTURE':
                        label+='  |  Part mass total'
                    else:label+='  |  '+str(r.get('values',{}).get('mass','?'))+' kg'
                _SEARCH_ITEMS.append((ob.name,label,root.name+' / '+ob.name))
    return _SEARCH_ITEMS


class HK_OT_pick(bpy.types.Operator):
    bl_idname='object.hk_pick';bl_label='Find Havok Object';bl_property='target'
    kind: EnumProperty(items=[(k,k.title(),'') for k in ('BODY','CONVEX','PIECE','PART','MATERIAL','MOTION')])
    target: EnumProperty(items=search_nodes)
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode=='OBJECT'
    def invoke(self,context,event):
        if not search_nodes(self,context):self.report({'INFO'},'No records of this type');return {'CANCELLED'}
        context.window_manager.invoke_search_popup(self);return {'RUNNING_MODAL'}
    def execute(self,context):
        ob=bpy.data.objects.get(self.target)
        if ob is None or root_of(ob) not in roots_of(context.object):return {'CANCELLED'}
        root=root_of(ob)
        if ob.get('hk_editor_kind')=='CONVEX':apply_view(context,root,'CONVEX')
        elif context.object!=ob and context.object and context.object.get('hk_editor_kind') not in {None,'CONVEX'}:context.object.hide_set(True)
        select_obj(context,ob);return {'FINISHED'}


# Presentation tree only. Native records and export ownership remain unchanged.
def physics_tree(root, include_surfaces=True):
    surfaces=[o for o in hk_safe_descendants(root) if (o.get('wot_havok_surface_editor') or o.get('wot_havok_normal_mesh')) and o.get('hk_v93_region_id') is None] if include_surfaces else []
    owners=[(mesh,region_rows(root,mesh)) for mesh in surfaces]
    def region_node(mesh,rid,name,ms,n):
        return (mesh,name+' | %d faces'%n,'REGION',[],rid)
    def branch(ob,depth=0):
        if depth>56:return []
        kind=ob.get('hk_editor_kind')
        kids=[]
        for child in _ui_children(ob):kids.extend(branch(child,depth+1))
        rec=record(ob)
        if kind=='COMPOUND_GROUP':return [(ob,author.label(ob,ob.name),'COMPOUND',kids)]
        if kind=='PIECE':
            label=author.label(ob,rec.get('name') or ob.name)
            if len(kids)==1 and kids[0][2]=='GEOMETRY':kids=[]
            if kids and ob.parent and ob.parent.get('hk_editor_kind')=='BODY' and record(ob.parent).get('name')==label:
                label='Destruction root (%d)'%len(kids)
            return [(ob,label,'COMPOUND' if kids else 'PART',kids)]
        if kind=='CONVEX':
            label=author.label(ob,ob.name.rsplit(' | Convex preview',1)[0])
            if ob.parent and ob.parent.get('hk_editor_kind')=='INSTANCE':
                label=ob.parent.name+' | '+label
            return [(ob,label,'GEOMETRY',[])]
        if kind=='INSTANCE':
            if len(kids)==1 and kids[0][2]=='GEOMETRY':return kids
            return [(ob,ob.name,'COMPOUND',kids)] if kids else []
        if kind=='MODULE':return kids
        if kind=='BODY':
            for mesh,regions in owners:
                for rid,name,ms,n in regions:
                    if len(ms)==1 and ms[0]==ob:kids.append(region_node(mesh,rid,name,ms,n))
            label,typ=body_label(ob)
            # Native identifiers are retained to distinguish equal names.
            return [(ob,label,'BODY',kids)]
        return []
    result=[]
    for ob in _ui_children(root):result.extend(branch(ob))
    # A combined editor is not a new native shape instance. Never duplicate it
    # under multiple owners and never invent ownership when mapping is absent.
    for mesh,regions in owners:
        unresolved=[region_node(mesh,rid,name,ms,n) for rid,name,ms,n in regions if len(ms)!=1]
        if unresolved or not regions:
            result.append((mesh,'Shared / unresolved mesh regions','SURFACE',unresolved))
    return result


# Havok Editor V2: Body tree is the authoritative presentation of fracture ownership.
# No new native Group shape is invented: existing PIECE nodes are fracture groups.
def body_hierarchy_tree(root):
    """Show authoritative ownership, including the native PIECE root and its descendants.

    Imported native parent=65535 is an implementation root, not an exported
    fracture leaf; it is rendered as an explicit Compound Root for clarity.
    COMPOUND_GROUP is one top-level object, its internal Parts aren't peers.
    """
    from collections import defaultdict
    bodies=[o for o in hk_safe_descendants(root) if o.get('hk_editor_kind')=='BODY']
    all_meshes=[o for o in hk_safe_descendants(root) if o.get('wot_havok_surface_editor')]
    def branch(ob,depth=0):
        if depth>56:return []
        kind=ob.get('hk_editor_kind')
        if kind=='PIECE':
            # A leaf PIECE already represents its Convex. Do not show its
            # preview mesh again as a second, misleading Part.
            nested=[sub for c in _ui_children(ob) if c.get('hk_editor_kind')=='PIECE'
                    for sub in branch(c,depth+1)]
            if _hier_native_root(ob):
                return [(ob,'Compound Root | '+(record(ob).get('name') or ob.name),'COMPOUND_ROOT',nested)]
            label=author.label(ob,record(ob).get('name') or ob.name)
            is_group=bool(nested) or bool(ob.get('hk_author_fracture_group'))
            return [(ob,label,'FRACTURE_GROUP' if is_group else 'PART',nested)]
        if kind=='COMPOUND_GROUP':
            return [(ob,author.label(ob,ob.name),'COMPOUND',[])]
        if kind=='REGION_MESH':
            return [(ob,author.label(ob,ob.name),'REGION_MESH',[])]
        if kind=='CONVEX':
            return [(ob,author.label(ob,ob.name.rsplit(' | Convex preview',1)[0]),'PART',[])]
        if kind=='SURFACE_GROUP':
            return [(ob,author.surface_group_label(ob,ob.name),'SURFACE_GROUP',[])]
        if kind=='INSTANCE':
            return [n for c in _ui_children(ob) for n in branch(c,depth+1)]
        return []
    # Each mesh is resolved once, not once for every Body. Keep mesh order,
    # shared native ownership and legacy group order identical to V93.
    direct_by_body=defaultdict(list);legacy_by_body=defaultdict(list)
    for mesh in all_meshes:
        if mesh.get('hk_v93_region_id') is not None:
            owners=set(surface_owners(root,mesh))
            actual=body_of(mesh)
            if actual is not None:owners.add(actual)
            for body in owners:
                if mesh.parent!=body:direct_by_body[body].append(mesh)
            continue
        for rid,name,owners,num_faces in region_rows(root,mesh):
            if len(owners)==1:
                legacy_by_body[owners[0]].append((mesh,rid,name,owners,num_faces))
    result=[]
    for body in bodies:
        nodes=[n for c in _ui_children(body) for n in branch(c,1)]
        grouped=defaultdict(list)
        nodes.extend((mesh,author.label(mesh,mesh.name),'REGION_MESH',[]) for mesh in direct_by_body.get(body,()))
        for mesh,rid,name,owners,num_faces in legacy_by_body.get(body,()):
            node=(mesh,name+' | %d faces'%num_faces,'REGION',[],rid)
            group=author.surface_group_for(root,mesh,rid,owners)
            grouped[group if group is not body else None].append(node)
        for group,regions in grouped.items():
            if group is None:nodes.extend(regions)
            else:
                match=next((i for i,n in enumerate(nodes) if n[0]==group),None)
                if match is None:
                    nodes.append((group,author.surface_group_label(group,group.name),'SURFACE_GROUP',regions))
                else:
                    prev=nodes[match]
                    nodes[match]=(prev[0],prev[1],prev[2],regions)
        label,_=body_label(body)
        result.append((body,label,'BODY',nodes))
    grouped=[];by={b[0]:b for b in result};seen=set()
    for module in modui.modules(root):
        kids=[by[c] for c in _ui_children(module) if c in by]
        seen.update(c[0] for c in kids)
        grouped.append((module,str(module.get(modui.MN,module.name)),'MODULE',kids))
    # An unsupported imported membership or pre-migration scene remains visible.
    grouped.extend(b for b in result if b[0] not in seen)
    return grouped


@_draw_memo
def shared_shape_users(root,ob):
    if ob.get('hk_editor_kind')!='CONVEX':return []
    sid=record(ob).get('shape')
    if not sid:return []
    return [o for o in hk_safe_descendants(root) if o!=ob and o.get('hk_editor_kind')=='CONVEX' and record(o).get('shape')==sid]


class HK_OT_tree_node(bpy.types.Operator):
    bl_idname='object.hk_tree_node';bl_label='Select or expand Havok part'
    target: StringProperty()
    action: EnumProperty(items=[('EXPAND','Expand',''),('COLLAPSE','Collapse',''),('SELECT','Select part',''),('GROUP','Select and expand group','')])
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode in {'OBJECT','EDIT_MESH'}
    def execute(self,context):
        ob=context.scene.objects.get(self.target)
        if ob is None or root_of(ob) not in roots_of(context.object):return {'CANCELLED'}
        if self.action in {'EXPAND','COLLAPSE'}:
            ob['hk_tree_open']=self.action=='EXPAND';_TREE_OPEN[(root_of(ob).as_pointer(),ob.name)]=self.action=='EXPAND';redraw();return {'FINISHED'}
        if self.action=='GROUP':
            ob['hk_tree_open']=True;_TREE_OPEN[(root_of(ob).as_pointer(),ob.name)]=True
        # Selecting the same Part row must not interrupt its Edit Mode.
        if context.mode=='EDIT_MESH' and (ob==context.object or (ob.get('hk_editor_kind')=='PIECE' and piece_shapes(ob)==[context.object])):return {'FINISHED'}
        if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
        root=root_of(ob);old=context.object
        k=ob.get('hk_editor_kind')
        if self.action=='SELECT' and k=='PIECE' and context.scene.hk_editor_tab!='BODIES':
            shapes=piece_shapes(ob)
            if len(shapes)==1:ob=shapes[0]
        if context.scene.hk_editor_tab=='SURFACES' and k in {'BODY','SURFACE_GROUP'} and root.get('hk_editor_view')=='CONVEX':apply_view(context,root,'SURFACE')
        elif ob.get('hk_editor_kind') in {'CONVEX','PIECE','INSTANCE','COMPOUND_GROUP'} and root.get('hk_editor_view')!='CONVEX':apply_view(context,root,'CONVEX')
        elif ob.get('wot_havok_normal_mesh') or ob.get('wot_havok_surface_editor'):
            if root.get('hk_editor_view')=='CONVEX':apply_view(context,root,'SURFACE')
        if old!=ob and old and old.get('hk_editor_kind') in {'BODY','PIECE','INSTANCE','GROUP','MATERIAL','MOTION','COMPOUND_GROUP','SURFACE_GROUP','MODULE'}:old.hide_set(True)
        select_obj(context,ob);return {'FINISHED'}


_TREE_ACTIVE={}
_TREE_OPEN={}

def display_tree(root, tab):
    if tab=='BODIES':
        return body_hierarchy_tree(root)
    if tab=='PARTS':
        nodes=physics_tree(root, include_surfaces=False)
        def clean(n,depth=0):
            if depth>56:return []
            if n[2] in {'REGION','SURFACE'}:return []
            kids=[c for k in n[3] for c in clean(k,depth+1)]
            if n[2]=='BODY':return kids
            label=n[1]
            if n[2]=='COMPOUND' and n[0].get('hk_editor_kind')=='PIECE':
                label=author.label(n[0],record(n[0]).get('name') or n[0].name)+' (%d)'%len(kids)
            return [(n[0],label,n[2],kids)]
        return [c for n in nodes for c in clean(n)]
    # V93 Regions are one mesh each. Keep old source/shared imports visible.
    if root.get('wot_havok_import_mode')=='PRO':
        direct=[(o,author.label(o,o.name),'REGION_MESH',[]) for o in hk_safe_descendants(root) if o.get('hk_v93_region_id') is not None]
    else:direct=[]
    # Surface groups are presentation/authoring containers. A native owner body
    # can serve as an implicit group; its group label is independent of body name.
    groups={o:[] for o in hk_safe_descendants(root) if o.get('hk_editor_kind')=='SURFACE_GROUP'}
    standalone=[]
    for mesh in hk_safe_descendants(root):
        if not mesh.get('wot_havok_surface_editor') or mesh.get('hk_v93_region_id') is not None:continue
        for rid,name,owners,n in region_rows(root,mesh):
            node=(mesh,name+' | %d faces'%n,'REGION',[],rid)
            group=author.surface_group_for(root,mesh,rid,owners)
            if group is None:standalone.append(node)
            else:groups.setdefault(group,[]).append(node)
    result=[]
    for group,kids in groups.items():
        if not kids and root.get('wot_havok_import_mode')=='PRO':continue
        label=body_label(group)[0] if group.get('hk_editor_kind')=='BODY' else group.name
        result.append((group,author.surface_group_label(group,label),'SURFACE_GROUP',kids))
    return direct+result+standalone


def draw_parent_button(row,root,ob,region=-1):
    control=row.row(align=True);control.enabled=modui.can_pick_source(root,ob,region)
    parent=modui.parent_group(root,ob,region)
    op=control.operator('object.hk_v92_parent_pick',text='',icon='LINKED' if parent is not None else 'UNLINKED')
    op.action='DETACH' if parent is not None else 'START';op.target=ob.name;op.region=region


@_draw_memo
def _draw_add_targets(root):
    return [b for b in hk_safe_descendants(root) if v61.can_add(root,b,'PARTS',False)]


def _draw_can_move(root,ob):
    if not _draw_value(v61.can_remove,root,ob,-1):return False
    current=body_of(ob)
    return any(b!=current for b in _draw_add_targets(root))


def draw_physics_tree(layout,root,active,tab):
    """Draw single authoritative Lists tree. Selection mode is per-Havok root."""
    key=root.as_pointer()
    current=(tab,active.name,tuple(sorted(set(face_values(active,REGION_ID,True))))) if active and active.get('wot_havok_surface_editor') else (tab,active.name if active else '')
    changed=_TREE_ACTIVE.get(key)!=current
    _TREE_ACTIVE[key]=current
    pick=str(root.get('hk_v3_pick_target',''))
    picking=bool(pick)
    parent_pick=modui.pick_state(root)
    if parent_pick:tab=parent_pick.get('tab',tab)
    def matches(ob):
        return ob==active or (ob.get('hk_editor_kind')=='PIECE' and active is not None and active.get('hk_editor_kind')=='CONVEX' and piece_of(active)==ob and len(piece_shapes(ob))==1)
    selected_regions=set(face_values(active,REGION_ID,True)) if active and active.get('wot_havok_surface_editor') else set()
    def contains(node,depth=0):
        if depth>56:return False
        return ((node[0]==active and node[4] in selected_regions) if node[2]=='REGION' else matches(node[0])) or any(contains(c,depth+1) for c in node[3])
    def draw_node(node,depth):
        if depth>56:return
        ob,label,kind,kids=node[:4]
        row=layout.row(align=True)
        for _ in range(min(depth,6)):row.label(text='',icon='BLANK1')
        state=ob.get('hk_tree_open',None)
        expanded=_TREE_OPEN.get((key,ob.name),bool(state) if state is not None else tab in {'PARTS','SURFACES','BODIES'})
        if changed and any(contains(c) for c in kids):
            expanded=True;_TREE_OPEN[(key,ob.name)]=True
        if kids and kind!='REGION':
            exp=row.operator('object.hk_tree_node',text='',icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT',emboss=False)
            exp.target=ob.name;exp.action='COLLAPSE' if expanded else 'EXPAND'
        else:row.label(text='',icon='BLANK1')
        icon={'MODULE':'OUTLINER_COLLECTION','BODY':'OBJECT_DATA','COMPOUND':'OUTLINER_OB_EMPTY','COMPOUND_ROOT':'OUTLINER_OB_EMPTY',
              'PART':'MESH_DATA','GEOMETRY':'MESH_DATA','SURFACE':'OUTLINER_OB_MESH',
              'SURFACE_GROUP':'OUTLINER_OB_EMPTY','FRACTURE_GROUP':'OUTLINER_OB_EMPTY','REGION':'FACESEL','REGION_MESH':'OUTLINER_OB_MESH'}[kind]
        if kind=='BODY':
            mt=motion_type(ob)
            if ob.get('hk_author_draft'):mode=v59.get_mode(ob)
            elif mt==2:
                mode='FRACTURE' if any(c.get('hk_editor_kind')=='PIECE' and (any(x.get('hk_editor_kind')=='PIECE' for x in hk_safe_descendants(c))) for c in _ui_children(ob)) else 'DYNAMIC'
            else:mode='KEYFRAMED' if mt==1 else 'STATIC'
            icon={'STATIC':'LOCKED','KEYFRAMED':'KEYFRAME_HLT','DYNAMIC':'PHYSICS','FRACTURE':'MOD_EXPLODE'}.get(mode,'OBJECT_DATA')
        if parent_pick:
            source=bpy.data.objects.get(parent_pick.get('source',''));rid=parent_pick.get('region',-1)
            if kind in {'COMPOUND','SURFACE_GROUP'} and modui.can_parent(root,source,rid,ob):
                op=row.operator('object.hk_v92_parent_pick',text=label,icon=icon);op.target=ob.name;op.action='COMMIT'
            else:
                quiet=row.row();quiet.enabled=False;quiet.label(text=label,icon=icon)
            if kids and expanded:
                for child in kids:draw_node(child,depth+1)
            return
        if picking and tab in {'PARTS','SURFACES'}:
            permitted,reason,as_link=_hk_pick_eligibility(root,ob,kind,depth,node[4] if kind=='REGION' else -1)
            if permitted:
                op=row.operator('object.hk_v3_pick_link',text=label,icon=icon)
                op.action='COMMIT';op.target=ob.name;op.region=node[4] if kind=='REGION' else -1
                if as_link:row.label(text='Linked copy',icon='LINKED')
            else:
                quiet=row.row();quiet.enabled=False;quiet.label(text=label,icon=icon)
                if reason:row.label(text=reason,icon='LOCKED')
            if kids and expanded:
                for child in kids:draw_node(child,depth+1)
            return
        if kind=='REGION':
            op=row.operator('object.hk_surface_region',text=label,icon=icon,depress=ob==active and node[4] in selected_regions)
            op.target=ob.name;op.region=node[4]
            if tab=='BODIES':
                rm=row.operator('object.hk_v3_pick_link',text='',icon='REMOVE')
                rm.action='DETACH';rm.target=ob.name;rm.region=node[4]
            else:
                if tab=='SURFACES':draw_parent_button(row,root,ob,node[4])
                author.row_tools(row,ob,node[4])
            return
        op=row.operator('object.hk_tree_node',text=label,icon=icon,depress=matches(ob))
        op.target=ob.name;op.action='GROUP' if kids else 'SELECT'
        if kind=='MODULE':
            controls=row.row(align=True);controls.operator_context='INVOKE_DEFAULT'
            for action,ico in (('RENAME','GREASEPENCIL'),('ADD_BODY','ADD'),('DELETE','REMOVE')):
                control=controls.row(align=True)
                control.enabled=(modui.editable_tree(root) or (action=='RENAME' and 'hk_v37_rigid_resources' in root))
                op=control.operator('object.hk_v92_module',text='',icon=ico);op.action=action;op.target=ob.name
        if (tab=='BODIES' and kind=='BODY') or (tab=='PARTS' and kind in {'PART','COMPOUND','GEOMETRY'}):
            if tab=='PARTS' and kind in {'PART','GEOMETRY','COMPOUND'}:draw_parent_button(row,root,ob)
            author.row_tools(row,ob)
        if tab=='SURFACES' and kind=='REGION_MESH':author.row_tools(row,ob)
        if tab=='SURFACES' and kind=='SURFACE_GROUP':author.row_tools(row,ob,-2)
        if tab=='BODIES' and kind in {'BODY','FRACTURE_GROUP'}:
            add=row.operator('object.hk_v3_pick_link',text='',icon='ADD')
            add.action='START';add.target=ob.name
        if tab=='BODIES' and kind in {'PART','COMPOUND','SURFACE_GROUP','FRACTURE_GROUP','REGION_MESH'}:
            if ob.get('hk_author_draft') and not v61.is_live(root) and kind not in {'COMPOUND_ROOT'}:
                minus=row.operator('object.hk_v3_pick_link',text='',icon='REMOVE')
                minus.action='DETACH';minus.target=ob.name
            elif _draw_value(v61.can_remove,root,ob,-1):
                controls=row.row(align=True);controls.operator_context='INVOKE_DEFAULT'
                rm=controls.operator('object.hk_list_edit',text='',icon='REMOVE');rm.action='DELETE';rm.target=ob.name
                if _draw_can_move(root,ob):
                    move=row.operator('object.hk_v61_move',text='',icon='FILE_PARENT');move.part=ob.name
            else:
                row.label(text='',icon='LOCKED')
        if tab=='BODIES' and kind=='COMPOUND_ROOT':
            row.label(text='Native root',icon='LOCKED')
        if kids and expanded:
            for child in kids:draw_node(child,depth+1)
    nodes=display_tree(root,tab)
    if not nodes:
        layout.label(text=('No Bodies in this Havok resource; use + Module' if tab=='BODIES' else 'Empty list'),icon='INFO')
    for node in nodes:draw_node(node,0)



@_draw_memo
def motion_type(ob):
    rec=record(ob);key=json.loads(ob.get('hk_editor_fields','{}')).get('motionType')
    return int(ob.get(key,rec.get('motion_type',-1))) if key else rec.get('motion_type',-1)


@_draw_memo
def body_label(ob):
    r=record(ob); kind=r.get('shape_type') or ('Destruction' if any(c.get('hk_editor_kind')=='PIECE' for c in _ui_children(ob)) else 'No direct shape')
    kind={'hknpCompressedMeshShape':'Mesh','hknpCompoundShape':'Compound','hknpConvexShape':'Convex'}.get(kind,kind)
    return (author.label(ob,r.get('name') or 'Unnamed') if ob.get('hk_author_draft') else '%s [%s:%s]'%(author.label(ob,r.get('name') or 'Unnamed'),r.get('item'),r.get('element'))), kind


@_draw_memo
def _surface_owner_index(root):
    from collections import defaultdict
    bodies=[o for o in hk_safe_descendants(root) if o.get('hk_editor_kind')=='BODY']
    refs=defaultdict(set);data=defaultdict(set);uuids=defaultdict(set)
    for i,o in enumerate(bodies):
        r=record(o);refs[(r.get('item'),r.get('element'))].add(i)
        for sid in json.loads(o.get('hk_editor_surface_refs','[]')):data[sid].add(i)
        uuids[o.get('hk_author_uuid',o.name)].add(i)
    return bodies,refs,data,uuids,_draw_value(author.draft_regions,root)

def _surface_owners_uncached(root,mesh):
    refs={tuple(row['body'][:2]) for row in json.loads(mesh.get('hk_editor_section_owners','[]')) if row.get('body')}
    # Additional shared references from typed traversal (including ambiguous placements).
    data_ids={row['key'][0] for row in json.loads(mesh.get('hk_editor_section_owners','[]')) if row.get('key')}
    live={int(mesh['hk_v93_region_id'])} if mesh.get('hk_v93_region_id') is not None else set(face_values(mesh,REGION_ID)); dr=author.draft_regions(root); draft_owners={dr[str(r)]['owner'] for r in live if str(r) in dr}
    return [o for o in hk_safe_descendants(root) if o.get('hk_editor_kind')=='BODY' and ((record(o).get('item'),record(o).get('element')) in refs or data_ids.intersection(json.loads(o.get('hk_editor_surface_refs','[]'))) or o.get('hk_author_uuid',o.name) in draft_owners)]


@_draw_memo
def surface_owners(root,mesh):
    if _DRAW_CACHE is None:return _surface_owners_uncached(root,mesh)
    rows=json.loads(mesh.get('hk_editor_section_owners','[]'))
    refs={tuple(row['body'][:2]) for row in rows if row.get('body')}
    data_ids={row['key'][0] for row in rows if row.get('key')}
    live={int(mesh['hk_v93_region_id'])} if mesh.get('hk_v93_region_id') is not None else set(face_values(mesh,REGION_ID))
    bodies,by_ref,by_data,by_uuid,dr=_surface_owner_index(root)
    draft_owners={dr[str(r)]['owner'] for r in live if str(r) in dr}
    found=set()
    for ref in refs:found.update(by_ref.get(ref,()))
    for sid in data_ids:found.update(by_data.get(sid,()))
    for uid in draft_owners:found.update(by_uuid.get(uid,()))
    return [bodies[i] for i in sorted(found)]


def draw_body_geometry(layout,root,ob):
    r=record(ob)
    roots=[c for c in _ui_children(ob) if c.get('hk_editor_kind')=='PIECE']
    hulls=[c for c in hk_safe_descendants(ob) if c.get('hk_editor_kind')=='CONVEX' and piece_of(c) is None]
    for piece in roots:
        related_button(layout,piece,'Root: '+(record(piece).get('name') or piece.name),'OUTLINER_OB_EMPTY')
    if hulls:
        layout.label(text='%d direct convex instances'%len(hulls))
        if len(hulls)==1:related_button(layout,hulls[0],'Collision geometry','MESH_DATA')
    for mesh in hk_safe_descendants(root):
        if mesh.get('wot_havok_surface_editor') and ob in surface_owners(root,mesh):
            related_button(layout,mesh,'Compressed mesh (shared editor)','MESH_DATA')
    if r.get('shape'):
        layout.label(text='Shape ITEM %s'%r['shape'])
        peers=[o for o in hk_safe_descendants(root) if o!=ob and o.get('hk_editor_kind')=='BODY' and record(o).get('shape')==r['shape']]
        if peers:layout.label(text='Same shape data: %d other bodies'%len(peers),icon='LINKED')
    elif not roots:layout.label(text='No direct shape or resolved pieces',icon='INFO')


class HK_OT_motion_type(bpy.types.Operator):
    bl_idname='object.hk_motion_type';bl_label='Set Body Motion Type';bl_options={'UNDO'}
    mode: EnumProperty(items=[('STATIC','Static','No motion'),('DYNAMIC','Dynamic','Physical simulation'),
                             ('KEYFRAMED','Keyframed','Externally driven kinematic movement')])
    @classmethod
    def poll(cls,context):
        ob=context.object
        return bool(ob and ob.get('hk_editor_kind')=='BODY' and
                    (ob.get('hk_author_draft') or record(ob).get('motion_switchable')) and context.mode=='OBJECT')
    def execute(self,context):
        ob=context.object;root=root_of(ob)
        mt={'STATIC':0,'KEYFRAMED':1,'DYNAMIC':2}[self.mode]
        if not ob.get('hk_author_draft'):
            self.report({'ERROR'},'Native motion conversion is experimental. Use Fresh rebuild for independent geometry.');return {'CANCELLED'}
        # Imported Body changes must NOT mutate old hk_editor_fields scalar
        # values before Normal export. Native patching happens at final commit.
        if not ob.get('hk_author_draft') and self.mode in {'STATIC','DYNAMIC'}:
            rec=record(ob)
            if not rec.get('item') or type(rec.get('element'))!=int:
                self.report({'ERROR'},'Imported Body has no native BodyCinfo record');return {'CANCELLED'}
            shape_type=str(rec.get('shape_type') or '')
            if shape_type=='hknpCompressedMeshShape' or not rec.get('shape'):
                self.report({'ERROR'},'Native conversion requires Convex/Compound collision. Rebuild compressed or fracture-only shapes with Fresh geometry first.');return {'CANCELLED'}
            if mt==2:
                if 'hk_native_dynamic_mass' not in ob:
                    mass=float(rec.get('values',{}).get('mass',10.))
                    ob['hk_native_dynamic_mass']=mass if mass>0 else 10.0
            ob['hk_native_motion_target']=mt
            root['hk_source_extended_native']=True
            self.report({'INFO'},'Source Extended native Body conversion selected; export to a new .havok')
            redraw();return {'FINISHED'}
        r=record(ob);mapping=json.loads(ob.get('hk_editor_fields','{}'))
        key=mapping.get('motionType')
        if key:ob[key]=mt
        r['motion_type']=mt
        r.setdefault('values',{})['motionType']=mt
        if mt==2:
            mass_key=mapping.get('mass')
            mass=float(ob.get(mass_key,r['values'].get('mass',1.))) if mass_key else float(r['values'].get('mass',1.))
            if mass<=0:
                r['values']['mass']=1.0
                if mass_key:ob[mass_key]=1.0
            # Imported native Dynamics require a valid motion profile.
            if not ob.get('hk_author_draft') and profiles.current(root,ob,'MOTION')=='NONE':
                self.report({'WARNING'},'Assign a Motion Profile for imported Dynamic Bodies before export')
        ob['hk_editor_record']=json.dumps(r,separators=(',',':'))
        if mt in (0,1):
            ob['hk_fresh_aux_motion_type']=mt
        elif 'hk_fresh_aux_motion_type' in ob:
            del ob['hk_fresh_aux_motion_type']
        if mt==0:
            set_velocity(ob,'linearVelocity',(0,0,0));set_velocity(ob,'angularVelocity',(0,0,0))
            ob['hk_fresh_aux_linear_velocity_havok']=(0.,0.,0.)
        if mt==2 and ob.get('hk_fresh_auxiliary_body'):
            del ob['hk_fresh_auxiliary_body']
        # One Dynamic + one Static/Keyframed is the verified helper configuration.
        bodies=[b for b in hk_safe_descendants(root) if b.get('hk_editor_kind')=='BODY']
        dynamics=[b for b in bodies if motion_type(b)==2]
        auxiliary=[b for b in bodies if b is not dynamics[0]] if len(dynamics)==1 else []
        if len(bodies)==2 and len(dynamics)==1 and len(auxiliary)==1 and motion_type(auxiliary[0]) in (0,1):
            auxiliary[0]['hk_fresh_auxiliary_body']=True
            auxiliary[0]['hk_fresh_aux_motion_type']=motion_type(auxiliary[0])
            root['hk_fresh_auxiliary_mode']='ACTIVE'
        elif str(root.get('hk_fresh_auxiliary_mode','')).upper()=='ACTIVE':
            # Keep invalid multi-Body configurations visible; never export a
            # helper silently if the scene no longer matches the verified path.
            if 'hk_fresh_auxiliary_mode' in root:del root['hk_fresh_auxiliary_mode']
        redraw()
        return {'FINISHED'}


class HK_OT_velocity_action(bpy.types.Operator):
    bl_idname='object.hk_velocity_action';bl_label='Initial velocity';bl_options={'UNDO','REGISTER'}
    action: EnumProperty(items=[('CURSOR','Aim Linear Velocity at Cursor',''),('ZERO','Zero Linear Velocity',''),('SPIN_ZERO','Zero Angular Velocity','')])
    def execute(self,context):
        ob=body_of(context.object)
        if ob is None:return {'CANCELLED'}
        if self.action=='CURSOR':
            v=velocity(ob,'linearVelocity');d=context.scene.cursor.location-ob.matrix_world.translation
            if v is None or d.length<1e-8:self.report({'WARNING'},'Move the 3D cursor away from the body');return {'CANCELLED'}
            # Stored vectors are in asset coordinates, not in body-local axes.
            d=root_of(ob).matrix_world.to_3x3().inverted_safe()@d
            set_velocity(ob,'linearVelocity',d.normalized()* (v.length or 1.0))
        else:set_velocity(ob,'angularVelocity' if self.action=='SPIN_ZERO' else 'linearVelocity',(0,0,0))
        return {'FINISHED'}


class HK_OT_color_mode(bpy.types.Operator):
    bl_idname='object.hk_color_mode';bl_label='Surface Colors';bl_options={'UNDO'}
    mode: EnumProperty(items=[('TAG','Raw Surface Tags',''),('REGION','Shape Regions','')])
    def execute(self,context):
        for r in roots_of(context.object):
            for ob in hk_safe_descendants(r):
                if ob.get('wot_havok_surface_editor'):paint_colors(ob,self.mode)
        show_surface_colors(context);return {'FINISHED'}


class HK_OT_tag_select(bpy.types.Operator):
    bl_idname='object.hk_tag_select';bl_label='Select Faces with Tag';bl_options={'UNDO'}
    def execute(self,context):
        import bmesh
        ob=context.object
        if not ob or ob.mode!='EDIT':return {'CANCELLED'}
        bm=bmesh.from_edit_mesh(ob.data); layer=bm.faces.layers.int.get(TAG)
        if layer is None:return {'CANCELLED'}
        context.tool_settings.mesh_select_mode=(False,False,True)
        bm.select_mode={'FACE'}
        for f in bm.faces:f.select_set(not f.hide and f[layer]==ob.hk_surface_choice)
        bm.select_flush_mode();bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)
        return {'FINISHED'}


class HK_OT_choose_tag(bpy.types.Operator):
    bl_idname='object.hk_choose_tag';bl_label='Choose surface tag';bl_options={'UNDO'}
    tag: IntProperty(min=0,max=65535)
    region: IntProperty(default=-1)
    @classmethod
    def poll(cls,context):return bool(context.object and context.object.get('wot_havok_surface_editor'))
    def execute(self,context):
        ob=context.object;ob.hk_surface_choice=self.tag
        try:select_surface_faces(context,ob,region=self.region,tag=self.tag)
        except Exception as e:self.report({'ERROR'},str(e));return {'CANCELLED'}
        return {'FINISHED'}


def draw_fields(layout,ob,r,paths=None):
    from .havok_native_bodies import BODY_FIELDS,MOTION_FIELDS
    names=dict(BODY_FIELDS+MOTION_FIELDS)
    names.update(dynamicFriction='Dynamic Friction',staticFriction='Static Friction',restitution='Restitution')
    fields=json.loads(ob.get('hk_editor_fields','{}'))
    for path in (paths if paths is not None else fields):
        if path not in fields:continue
        row=layout.row();row.enabled=not(path=='mass' and r['values'][path]<=0 and not r.get('motion_switchable') and not v61.is_live_body(ob))
        row.prop(ob,'["'+fields[path]+'"]',text=names.get(path,path))


def profile_panel(layout, target, root, ident, key, title, scene, note=''):
    kind='MATERIAL' if key=='material' else 'MOTION'
    toggle='hk_body_material_open' if kind=='MATERIAL' else 'hk_body_motion_open'
    box=layout.box(); expanded=getattr(target,toggle)
    box.prop(target,toggle,text=title,icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT',emboss=False)
    if not expanded:return
    if note:box.label(text=note,icon='INFO')
    if not ident:box.label(text='No resolved profile',icon='INFO');return
    candidate=next((o for o in hk_safe_descendants(root) if o.get('hk_editor_kind')==kind and [record(o).get('item'),record(o).get('element')]==list(ident)),None)
    if not candidate:box.label(text='Profile record unresolved',icon='ERROR');return
    rec=record(candidate)
    users=[node for node in hk_safe_descendants(root) if node.get('hk_editor_kind')=='BODY' and record(node).get(key)==list(ident)]
    box.label(text='Profile %s:%s | %d body refs'%(ident[0],ident[1],len(users)),icon='LINKED')
    box.label(text='Edits change the shared native record.')
    if len(users)>1:box.label(text='Other linked bodies also change.',icon='INFO')
    main=('dynamicFriction','staticFriction','restitution') if kind=='MATERIAL' else ('gravityFactor','linearDamping','angularDamping','maxLinearSpeed','maxAngularSpeed')
    draw_fields(box,candidate,rec,None if scene.hk_editor_advanced else main)


def linked_profiles(layout,ob,r,scene):
    root=root_of(ob)
    profiles.panel(layout,root,ob,'MOTION','Motion Profile')
    profiles.panel(layout,root,ob,'CONTACT','Default Contact Material')


def surface_contact_panel(layout,root,ob,scope,scoped,scene):
    if scope<0:
        layout.label(text='Select one Region to assign profiles.',icon='INFO');return
    owners=next((owners for rid,_,owners,_ in region_rows(root,ob) if rid==scope),[])
    body=owners[0] if len(owners)==1 else None
    if root.get('wot_havok_procedural_no_source') and body is not None and v59.get_mode(body)!='FRACTURE':
        if profiles.current(root,body,'CONTACT')!='NONE':
            layout.label(text='Contact Material inherited from Body',icon='INFO')
        else:
            profiles.panel(layout,root,ob,'CONTACT','Contact Material (fallback)',scope)
        return
    profiles.panel(layout,root,ob,'CONTACT','Contact Material',scope, None if root.get('wot_havok_procedural_no_source') else body)
    profiles.panel(layout,root,ob,'DESTRUCTION','Destruction Material',scope)


def piece_material_panel(layout,root,ob,piece,body,scene):
    target=piece or ob
    if root.get('wot_havok_procedural_no_source') and body is not None and v59.get_mode(body)!='FRACTURE':
        if profiles.current(root,body,'CONTACT')!='NONE':
            layout.label(text='Contact Material inherited from Body',icon='INFO')
        else:
            profiles.panel(layout,root,target,'CONTACT','Contact Material (fallback)')
        layout.label(text='Sleep: Body > Motion Profile',icon='INFO')
        return
    profiles.panel(layout,root,target,'CONTACT','Contact Material',body=None if root.get('wot_havok_procedural_no_source') else body)
    if root.get('wot_havok_procedural_no_source') and body is not None:
        layout.label(text='Contact profile must be shared by Fracture leaves.',icon='INFO')
    profiles.panel(layout,root,target,'DESTRUCTION','Destruction Material (Elasticity / Strength)')
    if piece:layout.label(text='Breaking / yield strength: edit Destruction profile.',icon='INFO')


def _arrow(points,start,v,head):
    if v.length<1e-7:return
    end=start+v;axis=v.normalized();side=axis.cross(Vector((0,0,1)))
    if side.length<.01:side=axis.cross(Vector((0,1,0)))
    side.normalize();other=axis.cross(side).normalized()
    h=min(head,v.length*.35)
    points.extend((start,end))
    for normal in (side,-side,other,-other):points.extend((end,end-axis*h+normal*h*.45))


def draw_motion_axes(draw,p,basis,v,w,scale):
    import gpu
    line=[];spin=[]
    if v is not None:_arrow(line,p,basis@v*scale,.25)
    if w is not None and w.length>1e-7:
        # Spherical direction in asset axes: phi from +X, theta from +Z.
        speed=w.length;phi=math.atan2(w.y,w.x);theta=math.acos(max(-1.,min(1.,w.z/speed)))
        frame=basis.normalized();rad=max(.16,min(2.0,speed*scale))
        unit=Vector((math.sin(theta)*math.cos(phi),math.sin(theta)*math.sin(phi),math.cos(theta)))
        axis=(frame@unit).normalized()
        u=axis.cross(Vector((0,0,1)))
        if u.length<.01:u=axis.cross(Vector((0,1,0)))
        u.normalize();v2=axis.cross(u)
        grid=[];angles=[]
        def polyline(dst,pts):
            for a,b in zip(pts,pts[1:]):dst.extend((a,b))
        for plane in ((0,1),(0,2),(1,2)):
            pts=[]
            for j in range(49):
                t=j*math.tau/48;vec=Vector((0,0,0));vec[plane[0]]=math.cos(t);vec[plane[1]]=math.sin(t);pts.append(p+frame@vec*rad)
            polyline(grid,pts)
        polyline(angles,[p+frame@Vector((math.cos(phi*j/24),math.sin(phi*j/24),0))*rad for j in range(25)])
        polyline(angles,[p+frame@Vector((math.sin(theta*j/24)*math.cos(phi),math.sin(theta*j/24)*math.sin(phi),math.cos(theta*j/24)))*rad for j in range(25)])
        for latitude in (-.55,0,.55):
            rr=rad*math.sqrt(1-latitude**2);center=p+axis*rad*latitude
            for j in range(3):
                t0=j*math.tau/3
                pts=[center+(u*math.cos(t0+t*1.6/12)+v2*math.sin(t0+t*1.6/12))*rr for t in range(13)]
                polyline(spin,pts);_arrow(spin,pts[-2],pts[-1]-pts[-2],rad*.15)
        _arrow(spin,p,frame@w*scale,.22)
        draw('LINES',grid,(.65,.65,.65,.40));draw('LINES',angles,(.88,.84,.3,.9))
    gpu.state.line_width_set(2.5);draw('LINES',line,(.15,.9,1,1));draw('LINES',spin,(1,.5,.1,1))


def draw_overlay():
    context=bpy.context;scene=context.scene
    if scene is None or not getattr(context,'space_data',None) or not context.space_data.overlay.show_overlays:return
    from . import havok_easy_ui as easy
    motion_owner=motion_handles.selected_owner(context)
    active_object=motion_owner or context.object
    roots=roots_of(active_object) if motion_owner or editor_poll(context) else []
    easy_arm=easy.armature(active_object) if not roots and (motion_owner or easy.selection_visible(context)) else None
    if easy.linked_pro(easy_arm):easy_arm=None
    if not roots and not easy_arm:return
    import gpu
    from gpu_extras.batch import batch_for_shader
    shader=gpu.shader.from_builtin('UNIFORM_COLOR')
    def draw(typ,pts,rgba):
        if not pts:return
        shader.bind();shader.uniform_float('color',rgba)
        batch_for_shader(shader,typ,{'pos':pts}).draw(shader)
    try:
        gpu.state.blend_set('ALPHA');gpu.state.depth_test_set('LESS_EQUAL');gpu.state.depth_mask_set(False)
        if easy_arm and scene.hk_show_velocity and not timeline.active(scene):
            gpu.state.depth_test_set('NONE')
            active=easy.collision_of(active_object)
            for ob in ([active] if active else easy.boxes(easy_arm)):
                if ob.hk_easy.motion_type=='0' or ob.hide_get():continue
                draw_motion_axes(draw,ob.matrix_world.translation,easy_arm.matrix_world.to_3x3(),Vector(ob.hk_easy.linear),Vector(ob.hk_easy.angular),scene.hk_velocity_scale)
            gpu.state.depth_test_set('LESS_EQUAL')
        for root in roots:
            if root.get('hk_editor_view')=='OVERLAY':
                alpha=scene.hk_hull_alpha
                # The underlying convex meshes are hidden in this mode; this is a
                # transparent visual overlay, not a second editable geometry copy.
                gpu.state.depth_test_set('NONE' if scene.hk_overlay_xray else 'LESS_EQUAL')
                use_body_colors=body_colors.enabled(scene) and context.mode!='EDIT_MESH'
                batches={};triangles=[]
                for ob in hk_safe_descendants(root):
                    if ob.get('hk_editor_kind')!='CONVEX':continue
                    mesh=ob.data;mesh.calc_loop_triangles();mat=ob.matrix_world
                    pts=[mat@v.co for v in mesh.vertices]
                    if use_body_colors:
                        rgba=body_colors.overlay_color(ob,scene) or (.96,.55,.12,1.)
                        batches.setdefault(tuple(rgba[:3])+(alpha,),[]).extend(pts[i] for tri in mesh.loop_triangles for i in tri.vertices)
                    else:triangles.extend(pts[i] for tri in mesh.loop_triangles for i in tri.vertices)
                if use_body_colors:
                    for rgba,points in batches.items():draw('TRIS',points,rgba)
                else:draw('TRIS',triangles,(.96,.55,.12,alpha))
                gpu.state.depth_test_set('LESS_EQUAL')
            if not scene.hk_show_velocity or timeline.active(scene):continue
            selected=body_of(active_object)
            bodies=[selected] if selected and root_of(selected)==root else ([] if selected else [o for o in hk_safe_descendants(root) if o.get('hk_editor_kind')=='BODY' and record(o).get('values',{}).get('mass',0)>0])
            gpu.state.depth_test_set('NONE')
            for body in bodies:
                p=body.matrix_world.translation;basis=root.matrix_world.to_3x3()
                v=velocity(body,'linearVelocity');w=velocity(body,'angularVelocity')
                draw_motion_axes(draw,p,basis,v,w,scene.hk_velocity_scale)
            gpu.state.depth_test_set('LESS_EQUAL')
        if not timeline.active(scene):motion_handles.draw_points(context,draw)
    finally:
        gpu.state.line_width_set(1);gpu.state.depth_mask_set(True);gpu.state.depth_test_set('NONE');gpu.state.blend_set('NONE')


# V59 authoring workspace. Existing imported scenes keep their native bindings.
from . import havok_editor_v59_state as v59
from . import havok_editor_v61_live as v61

_BODY_PRESETS=[('STATIC','Static','Stationary collision'),('KEYFRAMED','Keyframed','Velocity-driven body'),
               ('DYNAMIC','Dynamic','Moving, non-breakable body'),('FRACTURE','Fracture','Dynamic, breakable body')]

class HK_OT_v59_body_mode(bpy.types.Operator):
    bl_idname='object.hk_v59_body_mode';bl_label='Body type';bl_options={'UNDO'}
    mode:EnumProperty(items=_BODY_PRESETS)
    @classmethod
    def poll(cls,context):
        ob=context.object;root=root_of(ob)
        return bool(root and 'hk_v30_rigid_settings' not in root and root.get('wot_havok_procedural_no_source') and ob.get('hk_editor_kind')=='BODY' and ob.get('hk_author_draft') and context.mode=='OBJECT')
    def execute(self,context):
        try:v59.set_mode(context.object,self.mode)
        except (ValueError,KeyError) as e:self.report({'ERROR'},str(e));return {'CANCELLED'}
        redraw();return {'FINISHED'}


def create_starter(context,mode,geometry='CONVEX',root=None):
    from . import havok_primitives
    if root is None:root=havok_primitives.add_empty_asset(context)
    if not root.get('wot_havok_procedural_no_source'):raise ValueError('Starter Bodies require a new source-free asset')
    if geometry=='SURFACE' and mode!='STATIC':raise ValueError('Surface starter is Static only')
    select_obj(context,root)
    body=author.add(context,root,'BODIES');v59.set_mode(body,mode)
    body['hk_author_label']=body.name
    context.view_layer.update()
    parts=[]
    for i in range(2 if mode=='FRACTURE' else 1):
        select_obj(context,body)
        part=author.add(context,root,'SURFACES' if geometry=='SURFACE' else 'PARTS')
        part.location=(i-.5 if mode=='FRACTURE' else 0.,0.,0.)
        parts.append(part)
    select_obj(context,body);context.scene.hk_editor_tab='BODIES';context.view_layer.update()
    return root,body,parts


class HK_OT_v59_starter(bpy.types.Operator):
    bl_idname='object.hk_v59_starter';bl_label='Create Havok Body';bl_options={'UNDO'}
    mode:EnumProperty(items=_BODY_PRESETS)
    geometry:EnumProperty(items=[('CONVEX','Convex','Editable solid collision'),('SURFACE','Surface','Editable triangle collision')],default='CONVEX')
    new_asset:BoolProperty(default=True)
    @classmethod
    def poll(cls,context):return context.mode=='OBJECT'
    def execute(self,context):
        root=None if self.new_asset else root_of(context.object)
        if not self.new_asset and root is None:return {'CANCELLED'}
        try:create_starter(context,self.mode,self.geometry,root)
        except Exception as e:self.report({'ERROR'},str(e)[:230]);return {'CANCELLED'}
        self.report({'INFO'},'Body created. Edit its collision geometry in the viewport.');return {'FINISHED'}


class HK_OT_v59_connection(bpy.types.Operator):
    bl_idname='object.hk_v59_connection';bl_label='Edit fracture pairs';bl_options={'UNDO'}
    action:EnumProperty(items=[('ADD','Connect selected Parts',''),('REMOVE','Remove pair','')])
    index:IntProperty(default=-1)
    @classmethod
    def poll(cls,context):
        root=root_of(context.object);body=body_of(context.object)
        return bool(root and root.get('wot_havok_procedural_no_source') and body and v59.get_mode(body)=='FRACTURE' and context.mode=='OBJECT')
    def execute(self,context):
        from .havok_fresh_export import _convex_groups,_piece_hierarchy
        body=body_of(context.object);root=root_of(body)
        try:
            pairs=json.loads(body.get('hk_v59_graph_pairs','[]'))
            if self.action=='REMOVE':
                if not 0<=self.index<len(pairs):raise ValueError('Pair no longer exists')
                pairs.pop(self.index)
            else:
                if 'hk_v59_graph_pairs' not in body and body.get('hk_author_graph_mode','AUTO') in ('CUSTOM','PRESERVE') and json.loads(body.get('hk_author_graph_edges_json','[]')):
                    raise ValueError('Existing legacy custom links: clear them before using manual Part pairs')
                owners=[]
                for ob in context.selected_objects:
                    if ob.get('hk_editor_kind') not in {'CONVEX','PIECE','REGION_MESH'}:continue
                    if body_of(ob)!=body:raise ValueError('Select Parts belonging to the same Fracture Body')
                    owner=piece_of(ob) or ob
                    if owner not in owners:owners.append(owner)
                if len(owners)<2:raise ValueError('Select at least two collision Parts in the viewport')
                # Pair identity and sibling ownership are independent of physical contact.
                deps=context.evaluated_depsgraph_get();frame=root.evaluated_get(deps).matrix_world
                from .native_v28.blender_scene_export import root_point_reader
                read=root_point_reader(frame,deps)
                from .native_v28.blender_scene_export import surface_shapes,fracture_inputs
                from .havok_fresh_profile_bridge import resolved
                obs=[o for o in hk_safe_descendants(root) if o.get('wot_havok_surface_editor') and (body_of(o)==body or o.get('hk_v93_region_id') is None)]
                bodies=[o for o in hk_safe_descendants(root) if o.get('hk_editor_kind')=='BODY']
                regions,meta=surface_shapes(root,obs,bodies,deps,resolved,motion_type,frame=frame)
                parts=fracture_inputs(root,body,regions.get(body.as_pointer(),{}),meta,read)
                parts,_=_piece_hierarchy(root,body,parts,point_reader=read)
                leaves=[p['profile_object'] for p in parts if not p.get('intermediate')]
                if any(o not in leaves for o in owners):raise ValueError('Select leaf Parts, not groups')
                pairs,added,_=v59.connect_selected(parts,pairs,owners)
                self.report({'INFO'},'%d new pair(s); every selected Part is linked to every other selected Part'%added)
            body['hk_v59_graph_pairs']=json.dumps(pairs);body['hk_author_graph_mode']='CUSTOM'
            redraw();return {'FINISHED'}
        except Exception as e:self.report({'ERROR'},str(e)[:230]);return {'CANCELLED'}


class HK_OT_v59_check(bpy.types.Operator):
    bl_idname='object.hk_v59_check';bl_label='Validate Export'
    bl_description='Compile and read back a temporary Havok; no game file is modified'
    @classmethod
    def poll(cls,context):return editor_poll(context) and len(roots_of(context.object))==1 and context.mode=='OBJECT'
    def execute(self,context):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from .havok_unified_export import export
        from .native_v28 import WoT_Havok_Serializer_V1 as ser
        root=roots_of(context.object)[0]
        motion_handles.flush()
        try:
            with TemporaryDirectory(prefix='ares_havok_check_') as folder:
                path=Path(folder)/'check.havok';report=export(root,context,str(path));ser.decode(path.read_bytes())
            result='PASS: compiled and read back ('+str(report.get('export_engine','native'))+')'
            if report.get('compatibility_warning'):result+=' | '+report['compatibility_warning']
            root['hk_v59_validation']=result;self.report({'INFO'},result[:230]);return {'FINISHED'}
        except Exception as e:
            import traceback;traceback.print_exc();root['hk_v59_validation']='FAIL: '+str(e);self.report({'ERROR'},str(e)[:230]);return {'CANCELLED'}


def draw_starters(layout,new_asset):
    for a,b in ((('STATIC','Static'),('DYNAMIC','Dynamic')),(('KEYFRAMED','Keyframed'),('FRACTURE','Fracture'))):
        row=layout.row(align=True)
        for mode,label in (a,b):
            op=row.operator('object.hk_v59_starter',text=label,icon='ADD');op.mode=mode;op.new_asset=new_asset
    op=layout.operator('object.hk_v59_starter',text='Static Triangle Mesh',icon='MESH_DATA');op.mode='STATIC';op.geometry='SURFACE';op.new_asset=new_asset


def shape_options_source(ob):
    root=root_of(ob);body=body_of(ob)
    if ob.get('hk_editor_kind')!='CONVEX' or not root or body is None:return None
    if root.get('wot_havok_procedural_no_source') and ob.get('hk_author_draft') :
        from .havok_shape_options import fresh_options
        return ('fresh',fresh_options(ob))
    if v61.rigid_root(root) and v61.state.NODE in ob and ob.get('hk_v39_section_shape') is None:
        t=v61.spec(ob)
        if t.get('kind')=='Convex' and t.get('mode','solid')=='solid' and t.get('shape_mass_cache') in (None,'geometry'):
            return ('native',t)
    return None

def _region_pen_id(ob):
    rid=ob.get('hk_v93_region_id')
    if rid is not None:return int(rid)
    selected=set(face_values(ob,REGION_ID,True));all_ids=set(face_values(ob,REGION_ID))
    return next(iter(selected)) if len(selected)==1 else (next(iter(all_ids)) if len(all_ids)==1 else -1)
def _region_pen_get(ob):
    from .havok_collision_overrides import region_value
    from .havok_shape_options import DEFAULTS
    return region_value(ob,_region_pen_id(ob)).get('max_penetration',DEFAULTS['max_penetration'])
def _region_pen_set(ob,v):
    from .havok_collision_overrides import REGION_KEY
    rid=_region_pen_id(ob)
    if rid<0:return
    rows=json.loads(ob.get(REGION_KEY,'{}'));rows[str(rid)]=float(v);ob[REGION_KEY]=json.dumps(rows)
def _part_pen_get(ob):
    from .havok_collision_overrides import shape_value
    from .havok_shape_options import DEFAULTS,fresh_options
    explicit=shape_value(ob)
    if explicit:return explicit['max_penetration']
    meshes=piece_shapes(ob) if ob.get('hk_editor_kind')=='PIECE' else [ob]
    for mesh in meshes:
        explicit=shape_value(mesh)
        if explicit:return explicit['max_penetration']
        root=root_of(mesh)
        if root is not None and root.get('wot_havok_procedural_no_source'):return fresh_options(mesh)['max_penetration']
        spec=v61.spec(mesh)
        if 'max_penetration' in spec:return spec['max_penetration']
        # Imported destruction leaves may store the value only in the native record.
        try:
            from .native_v28.blender_rigid_import import load_native,values
            return values(load_native(root),record(mesh)['shape'])['$.maxAllowedPenetration']
        except (KeyError,TypeError,ValueError,AttributeError):pass
    return DEFAULTS['max_penetration']
def _part_pen_set(ob,v):
    from .havok_collision_overrides import SHAPE_KEY
    ob[SHAPE_KEY]=float(v)
    if ob.get('hk_editor_kind')=='PIECE':
        for mesh in piece_shapes(ob):
            # Earlier popup overrides on a child must not shadow the new Part value.
            if SHAPE_KEY in mesh:del mesh[SHAPE_KEY]

class HK_OT_collision_overrides(bpy.types.Operator):
    bl_idname='object.hk_collision_overrides';bl_label='Collision Settings';bl_options={'UNDO'}
    region:IntProperty(default=-1,options={'HIDDEN'})
    native_shape:BoolProperty(default=False,options={'HIDDEN'})
    collision_control:IntProperty(name='Collision Control (native flags)',min=0,max=65535)
    look_ahead:FloatProperty(name='Collision Look-ahead Distance',min=0.)
    penetration:FloatProperty(name='Maximum Penetration',min=0.,precision=6)
    def invoke(self,context,event):
        from .havok_collision_overrides import body_values,region_value
        from .havok_shape_options import DEFAULTS
        ob=context.object
        if self.region>=0:self.penetration=region_value(ob,self.region).get('max_penetration',DEFAULTS['max_penetration'])
        elif self.native_shape:
            from .havok_collision_overrides import SHAPE_KEY
            from .native_v28.blender_rigid_import import load_native,values
            try:
                self.penetration=ob.get(SHAPE_KEY,values(load_native(root_of(ob)),record(ob)['shape'])['$.maxAllowedPenetration'])
            except Exception as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        else:
            v=body_values(ob);self.collision_control=v.get('collisionCntrl',0);self.look_ahead=v.get('collisionLookAheadDistance',0.)
        return context.window_manager.invoke_props_dialog(self,width=390)
    def draw(self,context):
        if self.native_shape:self.layout.prop(self,'penetration')
        elif self.region>=0:
            self.layout.prop(self,'penetration');self.layout.label(text='Applies only if exported as a native convex primitive.',icon='INFO')
        else:
            self.layout.prop(self,'collision_control');self.layout.prop(self,'look_ahead')
    def execute(self,context):
        from .havok_collision_overrides import BODY_KEY,REGION_KEY,validate_body
        ob=context.object
        if not ob or not root_of(ob):return {'CANCELLED'}
        root=root_of(ob)
        if not (root.get('wot_havok_procedural_no_source') or v61.is_live(root)):return {'CANCELLED'}
        if self.region>=0:
            if not ob.get('wot_havok_surface_editor'):return {'CANCELLED'}
            rows=json.loads(ob.get(REGION_KEY,'{}'));rows[str(self.region)]=self.penetration;ob[REGION_KEY]=json.dumps(rows)
        elif self.native_shape:
            from .havok_collision_overrides import SHAPE_KEY
            if ob.get('hk_editor_kind')!='CONVEX' or not v61.is_live(root):return {'CANCELLED'}
            ob[SHAPE_KEY]=self.penetration
        else:
            if ob.get('hk_editor_kind')!='BODY' or not root.get('wot_havok_procedural_no_source'):return {'CANCELLED'}
            ob[BODY_KEY]=json.dumps(validate_body(dict(collisionCntrl=self.collision_control,collisionLookAheadDistance=self.look_ahead)))
        redraw();return {'FINISHED'}

class HK_OT_v62_shape_options(bpy.types.Operator):
    bl_idname='object.hk_v62_shape_options';bl_label='Solid Convex Properties';bl_options={'UNDO'}
    density:FloatProperty(name='Relative Mass Density',min=0.000001,default=1.)
    convex_radius:FloatProperty(name='Collision Radius (m)',min=0.,precision=5)
    max_penetration:FloatProperty(name='Maximum Penetration (m)',min=0.,precision=5,default=.01)
    @classmethod
    def poll(cls,context):return context.mode=='OBJECT' and context.object is not None and shape_options_source(context.object) is not None
    def invoke(self,context,event):
        _,t=shape_options_source(context.object)
        self.density=t.get('density',1.);self.convex_radius=t.get('convex_radius',0.);self.max_penetration=t.get('max_penetration',.01)
        return context.window_manager.invoke_props_dialog(self,width=380)
    def draw(self,context):
        body=body_of(context.object)
        if not (body and v59.get_mode(body)=='FRACTURE'):self.layout.prop(self,'density')
        self.layout.prop(self,'convex_radius')
        self.layout.label(text='Body mass remains the user-defined total.',icon='INFO')
        self.layout.label(text='Nonzero radius: validate after geometry edits.')
    def execute(self,context):
        from .havok_shape_options import validate,KEY
        try:
            ob=context.object;src,t=shape_options_source(ob)
            q=validate({k:getattr(self,k) for k in ('density','convex_radius','max_penetration')})
            if src=='fresh':ob[KEY]=json.dumps(q)
            else:
                t.update(q);ob[v61.state.NODE]=json.dumps(t,allow_nan=False)
                if q['convex_radius']:
                    root=root_of(ob);settings=json.loads(root[v61.state.ROOT]);settings['allow_experimental_rounded_mass']=True;root[v61.state.ROOT]=json.dumps(settings)
        except Exception as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        redraw();return {'FINISHED'}

# V63 mesh tools: do not replace Blender shortcuts or mesh menus.
class HK_OT_v63_mesh_edit(bpy.types.Operator):
    bl_idname='object.hk_v63_mesh_edit';bl_label='Edit Collision Mesh';bl_options={'UNDO'}
    target:StringProperty(options={'HIDDEN'})
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode in {'OBJECT','EDIT_MESH'}
    def execute(self,context):
        ob=context.scene.objects.get(self.target)
        if ob is None or ob.type!='MESH' or root_of(ob) not in roots_of(context.object):return {'CANCELLED'}
        if not (ob.get('hk_editor_kind')=='CONVEX' or ob.get('wot_havok_surface_editor')):return {'CANCELLED'}
        if context.object==ob and context.mode=='EDIT_MESH':
            bpy.ops.object.mode_set(mode='OBJECT')
            if ob.get('wot_havok_surface_editor') and ob.get('hk_v93_region_id') is None:
                from .havok_mesh_edit import reconcile
                try:
                    _,bad=reconcile(ob)
                    if bad:self.report({'WARNING'},'%d faces need a Region assignment'%bad)
                except ValueError as e:self.report({'WARNING'},str(e))
            return {'FINISHED'}
        if context.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
        surface=bool(ob.get('wot_havok_surface_editor'))
        if ob.get('hk_v93_region_id') is not None and ob in context.selected_objects:
            from . import havok_region_editor as redit
            selected=[o for o in context.selected_objects if o.type=='MESH']
            if any(not redit.pro_region(o) for o in selected):
                self.report({'WARNING'},'Select Regions only for multi-object editing');return {'CANCELLED'}
            if len(selected)>1:
                context.view_layer.objects.active=ob
                context.scene.hk_editor_tab='SURFACES'
                bpy.ops.object.mode_set(mode='EDIT');return {'FINISHED'}
        apply_view(context,root_of(ob),'SURFACE' if surface else 'CONVEX')
        select_obj(context,ob);ob.hide_select=False
        context.scene.hk_editor_tab='SURFACES' if surface else 'PARTS'
        bpy.ops.object.mode_set(mode='EDIT');return {'FINISHED'}


class HK_OT_v63_quads(bpy.types.Operator):
    bl_idname='mesh.hk_v63_quads';bl_label='Join Coplanar Triangles';bl_options={'UNDO'}
    bl_description='Join selected coplanar Part triangles into quads for loop cuts; does not move vertices'
    @classmethod
    def poll(cls,context):return context.mode=='EDIT_MESH' and context.object and context.object.get('hk_editor_kind')=='CONVEX' and len(context.objects_in_mode)==1
    def execute(self,context):
        # Native Convex stores its hull, not the authoring mesh's diagonals.
        # Do not use this operation on Surface polygons with separate metadata.
        return bpy.ops.mesh.tris_convert_to_quads(angle_face_threshold=0.0001,angle_shape_threshold=math.pi/2)


def v63_can_promote(ob):
    if ob is None or ob.type!='MESH' or ob.get('hk_editor_kind')!='CONVEX' or not v61.is_live(root_of(ob)):return False
    template=v61.spec(ob)
    kind=template.get('kind')
    if kind in ('Box','Cylinder','Triangle') or (kind=='Convex' and template.get('mode')=='points'):return True
    return record(ob).get('shape_type') in ('hknpBoxShape','hknpCylinderShape','hknpTriangleShape')


class HK_OT_v63_promote(bpy.types.Operator):
    bl_idname='object.hk_v63_promote';bl_label='Edit as Convex';bl_options={'UNDO'}
    bl_description='Use the edited mesh hull instead of forcing the original primitive type'
    @classmethod
    def poll(cls,context):return v63_can_promote(context.object)
    def execute(self,context):
        ob=context.object;ob['hk_v63_edit_as_convex']=True
        self.report({'INFO'},'Export will use a generic Convex hull. Concave or disconnected parts need separate Shapes.')
        redraw();return {'FINISHED'}


class HK_OT_v63_region_sync(bpy.types.Operator):
    bl_idname='mesh.hk_v63_region_sync';bl_label='Update Surface Regions';bl_options={'UNDO'}
    @classmethod
    def poll(cls,context):return context.object and context.object.get('wot_havok_surface_editor') and context.object.get('hk_v93_region_id') is None and context.mode in {'OBJECT','EDIT_MESH'}
    def execute(self,context):
        from .havok_mesh_edit import reconcile
        try:
            n,bad=reconcile(context.object);paint_colors(context.object,'REGION')
            self.report({'WARNING'} if bad else {'INFO'},'%d faces updated; %d need explicit region assignment'%(n,bad));redraw();return {'FINISHED'}
        except ValueError as e:self.report({'ERROR'},str(e));return {'CANCELLED'}


_V63_REGIONS=[]
def _v63_region_items(self,context):
    global _V63_REGIONS
    ob=context.object if context else None
    if ob is None:return [('NONE','No Region','')]
    rows=region_rows(root_of(ob),ob)
    known={int(k):v for k,v in json.loads(ob.get('hk_region_names','{}')).items()}
    known.update({int(r):name for r,name,_,_ in rows if r>0})
    _V63_REGIONS=[(str(r),str(name),'Assign selected faces') for r,name in sorted(known.items())] or [('NONE','No Region','')]
    return _V63_REGIONS


class HK_OT_v63_region_assign(bpy.types.Operator):
    bl_idname='mesh.hk_v63_region_assign';bl_label='Assign Selected Faces to Region';bl_options={'UNDO'}
    region:EnumProperty(name='Region',items=_v63_region_items)
    @classmethod
    def poll(cls,context):return context.mode=='EDIT_MESH' and context.object and context.object.get('wot_havok_surface_editor') and context.object.get('hk_v93_region_id') is None and len(context.objects_in_mode)==1
    def invoke(self,context,event):
        items=_v63_region_items(self,context)
        if items[0][0]=='NONE':self.report({'ERROR'},'No available Surface Region');return {'CANCELLED'}
        last=str(context.object.get('hk_author_last_region',''))
        self.region=last if any(x[0]==last for x in items) else items[0][0]
        return context.window_manager.invoke_props_dialog(self,title='Assign Selected Faces',width=400)
    def draw(self,context):
        self.layout.prop(self,'region');self.layout.label(text='Changes ownership of selected faces only.')
    def execute(self,context):
        from .havok_mesh_edit import assign_selected
        try:n=assign_selected(context.object,int(self.region));self.report({'INFO'},'%d faces assigned'%n);redraw();return {'FINISHED'}
        except ValueError as e:self.report({'ERROR'},str(e));return {'CANCELLED'}


class HK_OT_v63_surface_interior(bpy.types.Operator):
    bl_idname='mesh.hk_v63_surface_interior';bl_label='Set Surface Face Interior';bl_options={'UNDO'}
    interior:BoolProperty(default=False)
    @classmethod
    def poll(cls,context):return context.mode=='EDIT_MESH' and context.object and context.object.get('wot_havok_surface_editor') and context.object.get('hk_v93_region_id') is None and len(context.objects_in_mode)==1
    def execute(self,context):
        from .havok_mesh_edit import set_selected_interior
        try:n=set_selected_interior(context.object,int(self.interior));self.report({'INFO'},'%d faces updated'%n);return {'FINISHED'}
        except ValueError as e:self.report({'ERROR'},str(e));return {'CANCELLED'}


_V63_CLASSES=(HK_OT_v63_mesh_edit,HK_OT_v63_quads,HK_OT_v63_promote,HK_OT_v63_region_sync,HK_OT_v63_region_assign,HK_OT_v63_surface_interior)


class HK_PT_v59_start(bpy.types.Panel):
    bl_label='Havok Pro';bl_idname='VIEW3D_PT_hk_v59_start';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Havok'
    @classmethod
    def poll(cls,context):
        ob=context.object
        return bool(ob and not editor_poll(context) and (root_of(ob) or ob.get('wot_havok_tank_root')) and (context.mode!='OBJECT' or ob.select_get()))
    def draw(self,context):
        l=self.layout;l.label(text='Simple Havok: read-only geometry',icon='INFO')
        op=l.operator('import_scene.bigworld_havok',text='Open in Pro',icon='IMPORT');op.import_mode='PRO'


class HK_PT_editor(bpy.types.Panel):
    bl_label='Havok Pro | V96';bl_idname='VIEW3D_PT_hk_source_editor';bl_options={'DEFAULT_CLOSED'};bl_order=20
    bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Havok'
    @classmethod
    def poll(cls,context):return editor_poll(context)
    def draw(self,context):
        # Blender RNA checks co_argcount, not functools.wraps/__signature__.
        # Keep this callback explicit; scope all memoized reads to this call.
        global _DRAW_CACHE
        previous=_DRAW_CACHE
        _DRAW_CACHE={}
        try:
            return self._draw_impl(context)
        finally:
            _DRAW_CACHE=previous

    def _draw_impl(self,context):
        ob=context.object;l=self.layout;sc=context.scene;roots=roots_of(ob)
        from . import havok_region_editor as redit
        if redit.session(context):redit.draw(l,context);return
        if context.mode=='EDIT_MESH' and redit.pro_region(ob):
            l.label(text='Exit mixed Region/Part Edit Mode',icon='ERROR');return
        if not roots:return
        root=roots[0];kind=ob.get('hk_editor_kind');r=record(ob)
        l.label(text=root.name if len(roots)==1 else '%d Havok resources'%len(roots),icon='FILE_3D')
        procedural=bool(root.get('wot_havok_procedural_no_source'))
        if len(roots)==1:
            if procedural:
                l.label(text='New asset / live geometry',icon='MESH_DATA')

            else:
                if v61.is_live(root):
                    l.label(text='Imported asset / live native editing',icon='CHECKMARK')
                    l.operator('object.hk_v61_unlock',text='Enable viewport transforms',icon='UNLOCKED')
                    if root.get('hk_v99_validation','').startswith('NOT CONVERTED'):
                        l.label(text='Native import incomplete (see console)',icon='INFO')
                else:
                    l.label(text='Import adapter not migrated',icon='ERROR')
                    why=str(root.get('hk_v34_migration_status') or root.get('hk_v28_capture_status') or 'Reimport using Pro Import')
                    import textwrap
                    for line in textwrap.wrap(why,42):l.label(text=line)
                    l.label(text='Resolve import error, then reimport.',icon='INFO')
        view=l.box();view.prop(sc,'hk_v59_view_open',text='Viewport & Preview',toggle=True)
        if sc.hk_v59_view_open:
            controls=view.column(align=True);controls.enabled=context.mode=='OBJECT'
            row=controls.row(align=True)
            for a,t in [('SURFACE','Mesh'),('CONVEX','Convex'),('OVERLAY','Overlay')]:
                row.operator('object.hk_graph_view',text=t,depress=all(o.get('hk_editor_view')==a for o in roots)).action=a
            controls.prop(sc,'hk_color_by_body',text='Color by Body')
            if any(o.get('hk_editor_view')=='OVERLAY' for o in roots):
                row=view.row(align=True);row.prop(sc,'hk_hull_alpha',text='Shape Alpha',slider=True);row.prop(sc,'hk_overlay_xray',text='X-Ray')
            if context.mode=='OBJECT':
                timeline.draw(view,sc)
                if any(o.get('hk_preview_20261123')==sc.name for o in sc.objects):
                    view.operator('object.hk_clear_preview',text='Remove old Bullet preview',icon='X')
                if root.get('wot_havok_source_sha256') and not procedural:
                    if root.get('hk_legacy_axis_corrected'):
                        view.operator('object.hk_legacy_axis_revert',text='Revert Legacy Axis Fix',icon='LOOP_BACK')
                    else:
                        view.operator('object.hk_legacy_axis_correct',text='Fix Legacy Z-up Collision...',icon='ORIENTATION_GIMBAL')

        tree=l.box();parent_pick=modui.pick_state(root)
        tabs=tree.row(align=True);tabs.enabled=not bool(parent_pick);tabs.prop(sc,'hk_editor_tab',expand=True)
        tree.enabled=context.mode in {'OBJECT','EDIT_MESH'}
        if root.get('hk_v3_pick_target') or parent_pick:
            notice=tree.box()
            if parent_pick:
                notice.label(text='Choose Compound parent' if parent_pick.get('tab')=='PARTS' else 'Choose Region parent',icon='LINKED')
                notice.label(text=str(parent_pick.get('source','')))
                notice.label(text='Cancel also available in F3: Cancel Havok Selection')
            else:
                notice.label(text='Attach to: '+str(root.get('hk_v3_pick_target')),icon='LINKED')
                notice.label(text='Choose a top-level parent in Parts or Surfaces')
            notice.operator('object.hk_v92_cancel_pick',text='Cancel Selection',icon='CANCEL')
        for source in roots:
            if len(roots)>1:tree.label(text=source.name)
            header=tree.row(align=True)
            tab=parent_pick.get('tab',sc.hk_editor_tab) if parent_pick else sc.hk_editor_tab
            header.enabled=not (source.get('hk_v3_pick_target') or parent_pick)
            if tab=='SURFACES' and source.get('wot_havok_import_mode')=='PRO':
                op=header.operator('object.hk_list_edit',text='Region',icon='ADD');op.action='ADD';op.target=source.name;op.tab=tab
                if any(o.get('wot_havok_surface_editor') and o.get('hk_v93_region_id') is None for o in hk_safe_descendants(source)):
                    header.operator('object.hk_v93_migrate_regions',text='Convert Legacy',icon='FILE_REFRESH').target=source.name
            elif tab in {'PARTS','SURFACES'}:
                group=header.operator('object.hk_list_edit',text='Compound' if tab=='PARTS' else 'Region',icon='ADD')
                group.action='ADD_GROUP';group.target=source.name;group.tab=tab
                op=header.operator('object.hk_list_edit',text='Part' if tab=='PARTS' else 'Surface',icon='ADD')
                op.action='ADD';op.target=source.name;op.tab=tab
            else:
                controls=header.row();controls.enabled=modui.editable_tree(source)
                op=controls.operator('object.hk_v92_module',text='Module',icon='ADD');op.action='ADD';op.target=source.name
                if any(o.get('hk_editor_kind')=='BODY' and modui.module_of(o) is None for o in hk_safe_descendants(source)):
                    op=header.operator('object.hk_v92_module',text='Organize Modules',icon='FILE_REFRESH');op.action='MIGRATE';op.target=source.name
            if tab=='BODIES' and source.get('hk_v3_pick_target'):
                locked=tree.column();locked.enabled=False;draw_physics_tree(locked,source,ob,tab)
            else:draw_physics_tree(tree,source,ob,tab)
        # Module has no physical parameters. During parent picks do not expose
        # detail operations that could invalidate the target.
        if kind=='MODULE' or parent_pick:return


        l.prop(sc,'hk_editor_advanced',text='Advanced',toggle=True)
        if sc.hk_editor_advanced and len(roots)==1:
            shared_box=l.box();shared_box.label(text='Shared native data (this file)',icon='LINKED')
            from collections import Counter
            ids=Counter(record(o).get('shape') for o in hk_safe_descendants(root) if o.get('hk_editor_kind')=='CONVEX' and record(o).get('shape'))
            repeated={sid:n for sid,n in ids.items() if n>1}
            shared_box.label(text='%d reused convex shape references'%len(repeated))
            for sid,n in sorted(repeated.items())[:12]:shared_box.label(text='Shape %s | %d instances'%(sid,n))
            shared_box.label(text='Edit profiles under their owning Body.')
        if root.get('hk_editor_ambiguous_placements'):
            l.label(text='Shared source shapes: fresh export builds new hulls',icon='INFO')


        if len(roots)>1:
            l.label(text='Select a body or part to edit an individual file.');return
        if redit.is_region(ob):
            rid=int(ob[redit.RID]);box=l.box();box.label(text=author.label(ob,ob.name),icon='OUTLINER_OB_MESH')
            body=body_of(ob);owners=surface_owners(root,ob) if body is None else []
            if body is None and len(owners)==1:body=owners[0]
            key='hk_fresh_surface_bone_%d'%rid
            if key in ob:box.prop(ob,'hk_pro_region_bone_slot',text='Bone Index (-1 Auto, -2 None)')
            else:
                op=box.operator('object.hk_surface_bone_init',text='Bone Index (Auto)');op.target=ob.name;op.region_id=rid
            key='hk_pro_surface_mass_%d'%rid
            if key in ob:box.prop(ob,'["'+key+'"]',text='Region Mass (kg, 0 Auto)')
            else:box.label(text='Region Mass: Auto')
            penrow=box.row();penrow.enabled=procedural or v61.is_live(root);penrow.prop(ob,'hk_pro_region_pen_ui',text='Max Penetration (m)')
            if body and v59.get_mode(body)!='FRACTURE':box.label(text='Body mass takes priority',icon='INFO')
            box.label(text='Auto primitive / CompressedMesh collision',icon='MESH_DATA')
            
            op=box.operator('object.hk_v63_mesh_edit',text='Edit Surfaces',icon='EDITMODE_HLT');op.target=ob.name
            box.operator('object.hk_v93_deselect_region',text='Deselect',icon='X')
            if body and procedural and v59.get_mode(body)=='FRACTURE':box.operator('object.hk_v59_connection',text='Connect Selected Parts / Regions',icon='LINKED').action='ADD'
            surface_contact_panel(l,root,ob,rid,{},sc)
            return
        if ob.get('wot_havok_surface_editor'):
            from collections import Counter
            box=l.box();box.label(text='Shape Regions',icon='MESH_DATA')
            regions=face_values(ob,REGION_ID);counts=Counter(regions)
            selected=set(face_values(ob,REGION_ID,True))
            scope=next(iter(selected)) if len(selected)==1 else (next(iter(counts)) if len(counts)==1 else -1)
            box.label(text='%d regions | %d faces'%(len(counts),len(regions)))
            if scope>=0:box.label(text='Selected region: %d'%scope,icon='FACESEL')
            box.label(text='Select regions from the Surfaces list.')
            op=box.operator('object.hk_v63_mesh_edit',text='Finish Mesh Edit' if ob.mode=='EDIT' else 'Edit Mesh',icon='EDITMODE_HLT');op.target=ob.name
            box.label(text='Standard Blender mesh tools (Shift+A, Ctrl+R, E).')
            box.operator('mesh.hk_v63_region_sync',icon='FILE_REFRESH')
            if ob.mode=='EDIT':
                box.operator('mesh.hk_v63_region_assign',icon='FACESEL')
                if sc.hk_editor_advanced:
                    row=box.row(align=True);row.operator('mesh.hk_v63_surface_interior',text='Exterior').interior=False;row.operator('mesh.hk_v63_surface_interior',text='Interior').interior=True
            if counts.get(0,0):box.label(text='New faces need a region assignment',icon='ERROR')
            # Each Surface region can independently drive a bone slot.
            # An index is the palette slot, not a Body property. -1 = auto.
            mapping=box.box();mapping.label(text='Fresh TAG0 Surface / Bone mapping')
            for region_id in ([scope] if scope>=0 else []):
                key='hk_fresh_surface_bone_%d'%int(region_id)
                row=mapping.row(align=True)
                if key in ob:
                    row.prop(ob,'["'+key+'"]',text='Region %d bone'%region_id)
                else:
                    row.label(text='Region %d: Auto (-1)'%region_id)
                    op=row.operator('object.hk_surface_bone_init',text='Edit',icon='ADD')
                    op.target=ob.name;op.region_id=int(region_id)
            if procedural and scope>=0:
                key='hk_pro_surface_mass_%d'%scope
                massrow=mapping.row(align=True)
                owners=next((owners for rid,_,owners,_ in region_rows(root,ob) if rid==scope),[])
                owner=owners[0] if len(owners)==1 else None
                if owner is not None and v59.get_mode(owner)!='FRACTURE':mapping.label(text='Region mass retained; Body mass takes priority.',icon='INFO')
                if key in ob:massrow.prop(ob,'["'+key+'"]',text='Region Mass (kg, 0 Auto)')
                else:
                    massrow.label(text='Region Mass: Auto');op=massrow.operator('object.hk_pro_surface_mass_init',text='Edit',icon='ADD');op.target=ob.name;op.region_id=int(scope)
            if scope>=0:
                penrow=mapping.row();penrow.enabled=procedural or v61.is_live(root);penrow.prop(ob,'hk_pro_region_pen_ui',text='Max Penetration (m)')
            if scope<0:mapping.label(text='Select one region to edit its bone mapping.',icon='INFO')
            surface_contact_panel(l,root,ob,scope,{},sc)
            return
        if kind in {'COMPOUND_GROUP','SURFACE_GROUP'}:
            box=l.box()
            is_surface=kind=='SURFACE_GROUP'
            box.label(text=author.surface_group_label(ob,ob.name) if is_surface else author.label(ob,ob.name),icon='OUTLINER_OB_EMPTY')
            box.label(text='Surface region parent' if is_surface else 'Compound parent (not a fracture group)')
            owner=body_of(ob)
            box.label(text='Body: '+owner.name if owner else 'Not attached to a Body')
            if ob.get('hk_author_draft'):
                op=box.operator('object.hk_list_edit',text='Rename Group',icon='GREASEPENCIL')
                op.action='RENAME';op.target=ob.name;op.region=-2 if is_surface else -1
            box.label(text='%d child object(s)'%len(ob.children))
            return
        body=body_of(ob);piece=piece_of(ob)
        if piece or kind in {'CONVEX','INSTANCE'}:
            box=l.box();pr=record(piece) if piece else r
            box.label(text=author.label(piece or ob,pr.get('name') or ob.name),icon='MESH_DATA')
            if piece:
                is_group=bool(piece.get('hk_author_fracture_group')) or any(c.get('hk_editor_kind')=='PIECE' for c in piece.children)
                box.label(text='Fracture Group' if is_group else 'Part / collision geometry')
                if not _hier_native_root(piece):
                    box.prop(piece,'hk_fracture_label_ui',text='Fracture Label')
                    box.label(text='Parent: '+(_hier_nearest_parent(piece).name if _hier_nearest_parent(piece) else 'Body'))
                    op=box.operator('object.hk_hier_reparent',text='Change Fracture Parent',icon='FILE_PARENT')
                    op.target=piece.name
                if is_group:
                    op=box.operator('object.hk_v3_pick_link',text='Add Existing Part to Group',icon='LINKED')
                    op.action='START';op.target=piece.name
                for b in pr.get('bindings',[]):box.label(text='Driven bone index: '+str(b.get('drivenBoneIndex')))
                shapes=piece_shapes(piece)
                for sh in shapes:
                    sr=record(sh);box.label(text='Geometry: '+sr.get('shape_type','Convex'))
                if ob==piece and len(shapes)>1:
                    for sh in shapes:related_button(box,sh,sh.name,'MESH_DATA')
            # Part-level mapping. PIECE is preferred over its shape preview.
            # A compound of several convex meshes still drives one bone.
            mapped=piece or ob
            box.label(text='Fresh TAG0: Part / bone binding',icon='BONE_DATA')
            box.prop(mapped,'hk_fresh_bone_slot',text='Bone Index (-1 Auto, -2 None)')
            if procedural and not (piece and is_group):
                massrow=box.row()
                massrow.prop(mapped,'hk_pro_part_mass_ui',text='Part Mass (kg, 0 Auto)')
                box.prop(mapped,'hk_pro_part_pen_ui',text='Max Penetration (m)')
                if body is not None and v59.get_mode(body)!='FRACTURE':
                    box.label(text='Part mass retained; Body mass takes priority (Static: inactive).',icon='INFO')
                else:box.label(text='0 = density x hull volume',icon='INFO')
            elif procedural and piece and is_group:
                box.label(text='Group mass = sum of physical child Part masses',icon='INFO')
            elif not (piece and is_group):
                penrow=box.row();penrow.enabled=v61.is_live(root);penrow.prop(mapped,'hk_pro_part_pen_ui',text='Max Penetration (m)')
            if kind=='CONVEX':
                box.label(text='Convex collision mesh',icon='MESH_DATA')
                op=box.operator('object.hk_v63_mesh_edit',text='Finish Mesh Edit' if ob.mode=='EDIT' else 'Edit Mesh',icon='EDITMODE_HLT');op.target=ob.name
                box.label(text='Standard Blender mesh tools. Export rebuilds hull.')
                if ob.mode=='EDIT':box.operator('mesh.hk_v63_quads',icon='FACESEL')
                if v63_can_promote(ob):
                    if ob.get('hk_v63_edit_as_convex'):box.label(text='Exports as generic Convex',icon='CHECKMARK')
                    else:box.operator('object.hk_v63_promote',icon='MOD_PHYSICS')
                box.label(text='Concave geometry: use separate Parts.',icon='INFO')
                peers=shared_shape_users(root,ob)
                if peers:box.label(text='Native shape shared by %d instances'%(len(peers)+1),icon='LINKED')
                if sc.hk_editor_advanced:
                    box.label(text='Shape ITEM: '+str(r.get('shape','?')))
                    for peer in peers:related_button(box,peer,peer.name,'LINKED')
            if sc.hk_editor_advanced and kind=='CONVEX':
                opts=shape_options_source(ob)
                if opts:
                    _,values=opts;shape_box=box.box();shape_box.label(text='Solid Convex Physics',icon='MOD_PHYSICS')
                    shape_box.label(text='Radius %.5g m | Density %.5g'%(values.get('convex_radius',0.),values.get('density',1.)))
                    row=shape_box.row();row.operator_context='INVOKE_DEFAULT';row.operator('object.hk_v62_shape_options',text='Edit Collision Properties',icon='PREFERENCES')
            box.label(text='Local transform')
            col=box.column();col.enabled=kind=='CONVEX' or bool(ob.get('hk_author_draft')) or v61.can_transform(ob);col.prop(ob,'location',text='');col.prop(ob,'rotation_quaternion' if ob.rotation_mode=='QUATERNION' else 'rotation_euler',text='Rotation')
            if kind=='CONVEX' and not ob.get('hk_author_draft'):
                reason=r.get('rebuild_dependency','Native hull dependencies not checked; reimport')
                box.label(text='Hull rebuild available' if not reason else 'Rebuild also needs: '+reason,icon='INFO')
            if body:
                box.label(text='Owner body: '+(record(body).get('name') or body.name))
                related_button(box,body,'Edit owner body (moves all its parts)')
                if _draw_can_move(root,ob):
                    op=box.operator('object.hk_v61_move',text='Move Part to Body',icon='FILE_PARENT');op.part=ob.name
                if procedural and v59.get_mode(body)=='FRACTURE':
                    box.label(text='Shift-select two or more Parts in the viewport')
                    box.operator('object.hk_v59_connection',text='Connect Selected Parts',icon='LINKED').action='ADD'
            if not (piece and is_group):piece_material_panel(l,root,ob,piece,body,sc)
            else:box.label(text='Group geometry derives from its leaves; assign destruction profiles to leaf Parts')
            return
        if kind=='BODY':
            br=r
            box=l.box()
            box.label(text=author.label(ob,br.get('name') or ob.name),icon='OBJECT_DATA')
            mt=motion_type(ob)
            drafting=bool(ob.get('hk_author_draft'))
            desc={0:'Static (stationary)',1:'Kinematic (velocity-driven)',2:'Dynamic (motion profile)'}.get(mt,'Unknown motion type')
            box.label(text='Motion: '+desc,icon='MOD_PHYSICS')
            explicit=procedural and drafting
            live=v61.is_live_body(ob)
            fracture=any(c.get('hk_editor_kind')=='PIECE' for c in ob.children) if live else mt==2 and (not explicit or v59.get_mode(ob)=='FRACTURE')
            if explicit:
                box.label(text='Body Type',icon='MOD_PHYSICS')
                for pair in (_BODY_PRESETS[:2],_BODY_PRESETS[2:]):
                    row=box.row(align=True);row.enabled=context.mode=='OBJECT'
                    for ident,label,_ in pair:
                        op=row.operator('object.hk_v59_body_mode',text=label,depress=v59.get_mode(ob)==ident);op.mode=ident
                if mt==2:
                    box.label(text='Fracture: breakable Parts and debris graph' if fracture else 'Dynamic: one unbreakable rigid body',icon='INFO')
                if fracture:
                    box.label(text='Mass is calculated from Parts at export',icon='INFO')
                elif mt in (1,2):draw_fields(box,ob,br,('mass',))
                else:box.label(text='Static: no simulated mass / velocity')
                if mt==0 and profiles.current(root,ob,'MOTION')!='NONE':box.label(text='Motion profile retained, inactive while Static',icon='INFO')
            elif live:
                if v61.can_switch(ob):
                    row=box.row(align=True);row.enabled=context.mode=='OBJECT'
                    for ident,label,_ in _BODY_PRESETS[:3]:
                        op=row.operator('object.hk_v61_motion',text=label,depress=mt==v59.MODES[ident][0]);op.mode=ident
                if mt!=0:
                    if not (procedural and fracture):draw_fields(box,ob,br,('mass',))
                    if ob.get('hk_v61_motion_edit') and profiles.current(root,ob,'MOTION')=='NONE':box.label(text='Default Motion profile used on export',icon='INFO')
                if fracture:v61.draw_connections(box,root,ob)
            elif not drafting:
                box.label(text='Imported Body: native migration required.',icon='LOCKED')
            else:
                box.label(text='Legacy motion profile / speed policy',icon='INFO')
            if fracture and not live:
                n,g,leaves=_hier_node_summary(ob)
                box.label(text='Fracture: %d nodes / %d leaves'%(n,leaves),icon='MOD_PHYSICS')
                if procedural:
                    op=box.operator('object.hk_add_fracture_group',text='Fracture Group',icon='ADD');op.target=ob.name
                box.prop(ob,'hk_fresh_graph_mode',text='Connections')
                if ob.hk_fresh_graph_mode=='CUSTOM':
                    if explicit and 'hk_v59_graph_pairs' in ob:
                        by={p.get('hk_author_uuid'):p for p in hk_safe_descendants(ob) if p.get('hk_author_uuid')}
                        for i,pair in enumerate(json.loads(ob['hk_v59_graph_pairs'])):
                            row=box.row(align=True);row.label(text=' / '.join(by[u].name if u in by else 'Missing Part' for u in pair),icon='LINKED')
                            op=row.operator('object.hk_v59_connection',text='',icon='REMOVE');op.action='REMOVE';op.index=i
                        box.label(text='Manual pairs include non-contact links',icon='INFO')
                    else:
                        box.label(text='Select two or more Parts to connect every pair')
                        if not explicit or sc.hk_editor_advanced:box.prop(ob,'hk_fresh_graph_edges',text='Legacy pairs (JSON)')
                if not explicit and not procedural:draw_fields(box,ob,br,('mass',))
            # Transforms are edited in the 3D viewport by G/R; no duplicate
            # Location/Rotation controls in the Body panel.
            box.label(text='Transform: use G / R in 3D View')
            speed=box.box()
            speed.prop(sc,'hk_show_velocity',text='Show Velocity / Spin (global)')
            if sc.hk_show_velocity:speed.prop(sc,'hk_velocity_scale',text='Display Scale')
            motion_handles.draw_controls(speed,context)
            speed.label(text='Initial Linear Velocity (Blender XYZ, m/s)')
            linear=speed.column(align=True)
            linear.enabled=(drafting and (not explicit or mt!=0)) or (live and mt!=0)
            linear.prop(ob,'hk_linear_velocity',text='XYZ')
            if drafting:
                row=linear.row(align=True)
                row.operator('object.hk_velocity_action',text='Aim at Cursor').action='CURSOR'
                row.operator('object.hk_velocity_action',text='Zero').action='ZERO'
            speed.label(text='Initial Angular Velocity')
            spin=speed.column(align=True)
            spin.enabled=(drafting and (not explicit or mt!=0)) or (live and mt!=0)
            spin.prop(ob,'hk_spin_speed',text='Speed (rad/s)')
            spin.prop(ob,'hk_spin_phi',text='Phi (azimuth)')
            spin.prop(ob,'hk_spin_theta',text='Theta (from +Z)')
            spin.operator('object.hk_v68_reverse_spin',text='Reverse Spin',icon='ARROW_LEFTRIGHT')
            if drafting:
                spin.operator('object.hk_velocity_action',text='Zero Spin').action='SPIN_ZERO'
            if sc.hk_editor_advanced:
                speed.prop(ob,'hk_angular_velocity',text='Angular XYZ (rad/s)')
                draw_fields(box,ob,br,('collisionFilterInfo','collisionLookAheadDistance','collisionCntrl','qualityId','activationPriority','extraFlags'))
                if procedural:
                    row=box.row();row.operator_context='INVOKE_DEFAULT';row.operator('object.hk_collision_overrides',text='Body Collision Settings',icon='PREFERENCES')
            if (drafting or mt==2 or (live and mt==1)) and (not explicit or mt!=0):
                profiles.panel(l,root,ob,'MOTION','Motion Profile')
            if not (procedural and v59.get_mode(ob)=='FRACTURE'):
                profiles.panel(l,root,ob,'CONTACT','Contact Material')
            else:
                l.label(text='Materials: assign on Parts / Surfaces.',icon='INFO')
            if mt in (0,1) and ob.get('hk_fresh_auxiliary_body'):
                l.label(text='Active helper collision Body (Fresh)',icon='CHECKMARK')
            elif mt==1:
                l.label(text='Velocity only; Blender animation curves are not TAG0 tracks.',icon='INFO')
        elif kind in {'MATERIAL','MOTION'}:
            l.label(text='Shared profile (this Havok file)',icon='LINKED')
            l.label(text='Edit this profile from its Body or Part panel.')
        else:l.label(text='Pick a Body, Part or Surface from the lists to edit.')



# ---- ARES Nested Fracture UI v1 (authoring only; physics writer untouched) ----
_HIER_MODES=('AUTO','DESTRUCTIBLE','MULTI','STATIC')


def _hier_export_get(ob):
    mode=str(ob.get('hk_fresh_export_mode','AUTO')).upper()
    return _HIER_MODES.index(mode) if mode in _HIER_MODES else 0


def _hier_export_set(ob,index):
    ob['hk_fresh_export_mode']=_HIER_MODES[int(index)]
    redraw()


def _hier_module_get(ob):
    return str(ob.get('hk_fresh_module','') or '')


def _hier_module_set(ob,value):
    ob['hk_fresh_module']=str(value).strip()
    redraw()


def _hier_label_get(ob):
    return str(ob.get('hk_fresh_part_name','') or '')


def _hier_label_set(ob,value):
    ob['hk_fresh_part_name']=str(value)
    redraw()


def _hier_body(ob):
    node=ob
    while node is not None:
        if node.get('hk_editor_kind')=='BODY':return node
        node=node.parent
    return None


def _hier_native_root(piece):
    if piece is None or piece.get('hk_editor_kind')!='PIECE':return False
    # A native parentId=0xFFFF is the implementation-only root, NOT an
    # additional exported Piece. Keep it intact when editing imported assets.
    return record(piece).get('parent')==65535


def _hier_piece_nodes(body):
    if body is None:return []
    return [p for p in hk_safe_descendants(body) if p.get('hk_editor_kind')=='PIECE'
            and not _hier_native_root(p)]


def _hier_nearest_parent(piece):
    parent=piece.parent
    while parent is not None and parent.get('hk_editor_kind') not in {'BODY','PIECE'}:
        parent=parent.parent
    return parent


def _hier_node_summary(body):
    nodes=_hier_piece_nodes(body)
    groups=sum(1 for p in nodes if any(c.get('hk_editor_kind')=='PIECE'
                                            and not _hier_native_root(c) for c in _ui_children(p)))
    if nodes:
        leaves=len(nodes)-groups
    else:
        # New flat convex Parts may be authored without PIECE empties.
        leaves=sum(1 for ob in hk_safe_descendants(body) if ob.get('hk_editor_kind') in {'CONVEX','REGION_MESH'}
                   and ob.type=='MESH') if body else 0
    return len(nodes),groups,leaves


def _hier_reparent_items(self,context):
    target=bpy.data.objects.get(self.target)
    if target is None or target.get('hk_editor_kind')!='PIECE':
        return [('NONE','No Piece selected','')]
    body=_hier_body(target)
    if body is None:return [('NONE','No owning Body','')]
    live=v61.is_live(root_of(body))
    if live and (not target.parent or sum(c.get('hk_editor_kind')=='PIECE' for c in target.parent.children)<=1):
        return [('NONE','Current group must keep a child','')]
    rows=[] if live else [('__BODY__','Body / top-level Piece','Make this a top-level fracture Piece')]
    descendants=set(hk_safe_descendants(target))
    candidates=[p for p in hk_safe_descendants(body) if p.get('hk_editor_kind')=='PIECE' and any(c.get('hk_editor_kind')=='PIECE' for c in p.children)] if live else _hier_piece_nodes(body)
    for candidate in sorted(candidates, key=lambda p:p.name):
        if candidate==target or candidate in descendants:continue
        rows.append((candidate.name,candidate.name,'Parent fracture group under same Body'))
    return rows or [('NONE','No compatible parent group','')]


class HK_OT_hier_reparent(bpy.types.Operator):
    bl_idname='object.hk_hier_reparent'
    bl_label='Change Fracture Parent'
    bl_description='Move a fracture Piece to another group under the same Body; preserve world transform'
    bl_options={'REGISTER','UNDO'}
    target: StringProperty()
    new_parent: EnumProperty(name='Fracture Parent',items=_hier_reparent_items)

    @classmethod
    def poll(cls,context):return context.mode=='OBJECT' and editor_poll(context)

    def invoke(self,context,event):
        if not self.target and context.object:self.target=context.object.name
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self,context):
        child=bpy.data.objects.get(self.target)
        if child is None or child.get('hk_editor_kind')!='PIECE' or _hier_native_root(child):
            self.report({'ERROR'},'Choose a non-root fracture Piece');return {'CANCELLED'}
        body=_hier_body(child)
        if body is None:
            self.report({'ERROR'},'Piece has no owning Body');return {'CANCELLED'}
        options={key for key,_,_ in _hier_reparent_items(self,context)}
        if self.new_parent not in options or self.new_parent=='NONE':
            self.report({'ERROR'},'Invalid parent, cross-Body move or hierarchy cycle');return {'CANCELLED'}
        parent=body if self.new_parent=='__BODY__' else bpy.data.objects.get(self.new_parent)
        if parent is None or parent==child or parent in hk_safe_descendants(child):
            self.report({'ERROR'},'Fracture parent would create a cycle');return {'CANCELLED'}
        transform=child.matrix_world.copy()
        child.parent=parent
        child.matrix_world=transform
        redraw()
        self.report({'INFO'},'Fracture parent updated: '+child.name)
        return {'FINISHED'}


class HK_OT_hier_validate(bpy.types.Operator):
    bl_idname='object.hk_hier_validate'
    bl_label='Check Fracture Hierarchy'
    bl_description='Check visible Blender hierarchy, bone slots and export limits; no TAG0 files are changed'
    bl_options={'REGISTER'}

    @classmethod
    def poll(cls,context):return editor_poll(context)

    def execute(self,context):
        root=root_of(context.object)
        if root is None:return {'CANCELLED'}
        bodies=[p for p in hk_safe_descendants(root) if p.get('hk_editor_kind')=='BODY']
        issues=[];total=0
        if not bodies:issues.append('No Body under Havok root')
        seen_modules=set()
        for body in bodies:
            if motion_type(body)!=2 or (root.get('wot_havok_procedural_no_source') and v59.get_mode(body)!='FRACTURE'):continue
            n,g,l=_hier_node_summary(body);total+=n
            if not root.get('wot_havok_procedural_no_source'):
                if n and n>48:issues.append(body.name+': legacy limit 48 fracture nodes')
                if l>16:issues.append(body.name+': legacy limit 16 physical leaves')
            elif max(n,l)>65534:issues.append(body.name+': native piece index capacity exceeded')
            if n and not l:issues.append(body.name+': no physical leaf')
            module=str(body.get('hk_fresh_module','') or '').strip()
            if module:
                if '/' in module or '\\' in module or '\0' in module:
                    issues.append(body.name+': invalid module name')
                if module in seen_modules:issues.append('Repeated module '+module)
                seen_modules.add(module)
            nodes=_hier_piece_nodes(body)
            used=set()
            for piece in nodes:
                explicit=piece.get('hk_fresh_bone_index',None)
                if explicit is None:continue
                idx=int(explicit)
                if idx<0:continue
                if idx>=len(nodes) or idx in used:
                    issues.append(body.name+': invalid/duplicate bone slot '+str(idx))
                used.add(idx)
            if str(body.get('hk_author_graph_mode','AUTO')).upper()=='CUSTOM':
                try:
                    val=json.loads(str(body.get('hk_author_graph_edges_json','[]')))
                    if not isinstance(val,list) or any(not isinstance(x,list) or len(x)!=2 for x in val):
                        raise ValueError('Expected [[part1,part2], ...]')
                except (TypeError,ValueError) as exc:
                    issues.append(body.name+': custom links JSON: '+str(exc))
        mode=str(root.get('hk_fresh_export_mode','AUTO')).upper()
        dynamics=[b for b in bodies if motion_type(b)==2]
        if mode=='MULTI' and len(dynamics)<2:
            issues.append('MULTI requires 2+ Dynamic Bodies')
        if mode=='DESTRUCTIBLE' and len(dynamics)!=1:
            issues.append('DESTRUCTIBLE expects 1 Dynamic Body')
        report='; '.join(issues[:8]) if issues else 'Hierarchy check passed: %d Dynamic Body(s), %d Piece node(s)'%(len(dynamics),total)
        root['hk_fracture_ui_report']=report
        if issues:self.report({'WARNING'},report[:240])
        else:self.report({'INFO'},report)
        redraw()
        return {'FINISHED'}


class HK_PT_fracture_hierarchy(bpy.types.Panel):
    bl_label='Fracture Hierarchy'
    bl_idname='VIEW3D_PT_hk_fracture_hierarchy'
    bl_space_type='VIEW_3D'
    bl_region_type='UI'
    bl_category='Havok'
    bl_parent_id='VIEW3D_PT_hk_source_editor'
    bl_options={'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls,context):return editor_poll(context)

    def draw(self,context):
        ob=context.object
        root=root_of(ob)
        if root is None:return
        layout=self.layout
        layout.prop(root,'hk_fracture_export_ui',text='Export mode')
        bodies=[x for x in hk_safe_descendants(root) if x.get('hk_editor_kind')=='BODY' and motion_type(x)==2]
        layout.label(text='%d Dynamic Body module(s)'%len(bodies),icon='MOD_PHYSICS')
        if len(bodies)>12:layout.label(text='Limit: 12 Dynamic modules',icon='ERROR')
        if not bodies:return
        body=_hier_body(ob)
        if body is None or motion_type(body)!=2:body=next((b for b in bodies if b.get('hk_game_active_body')),bodies[0])
        n,g,leaves=_hier_node_summary(body)
        box=layout.box();box.label(text='Body: '+body.name,icon='OBJECT_DATA')
        box.prop(body,'hk_fracture_module_ui',text='Module name')
        row=box.row(align=True)
        row.label(text='Nodes: %d'%n)
        row.label(text='Leaves: %d'%leaves)
        box.label(text='%d intermediate group(s)'%g,icon='OUTLINER_OB_EMPTY')
        if max(n,leaves)>65534:box.label(text='Native piece index capacity exceeded',icon='ERROR')
        box.prop(body,'hk_fresh_graph_mode',text='Connections')
        if body.hk_fresh_graph_mode=='CUSTOM':
            box.prop(body,'hk_fresh_graph_edges',text='Leaf edges (JSON)')
            box.label(text='Indices follow export order; leaf-only links',icon='INFO')
        else:box.label(text='AUTO: adjacent leaves connected by generator')
        piece=ob if ob.get('hk_editor_kind')=='PIECE' else piece_of(ob)
        if piece is not None and _hier_body(piece)==body:
            is_root=_hier_native_root(piece)
            group=any(c.get('hk_editor_kind')=='PIECE' for c in piece.children)
            detail=layout.box()
            detail.label(text=('Native Root (locked)' if is_root else ('Group' if group else 'Leaf'))+': '+piece.name,
                         icon='OUTLINER_OB_EMPTY' if group or is_root else 'MESH_DATA')
            if not is_root:
                detail.prop(piece,'hk_fracture_label_ui',text='Part label')
                detail.prop(piece,'hk_fresh_bone_slot',text='Driven bone')
                parent=_hier_nearest_parent(piece)
                detail.label(text='Parent: '+(parent.name if parent else 'unresolved'))
                op=detail.operator('object.hk_hier_reparent',text='Change parent',icon='FILE_PARENT')
                op.target=piece.name
                detail.label(text='Group: descendants / Leaf: collision',icon='INFO')
        layout.label(text='Material & bond parameters may differ from native',icon='INFO')
# ---- end ARES Nested Fracture UI v1 ----

# Native sources retain their original Body ownership; only new authoring
# roots can be relinked. This prevents a UI drag from corrupting TAG0 records.
def _hk_body_target(root,target):
    ob=bpy.data.objects.get(target)
    if ob is None or root_of(ob)!=root:return None
    if ob.get('hk_editor_kind')=='BODY':return ob
    if ob.get('hk_editor_kind')=='PIECE' and (ob.get('hk_author_fracture_group') or any(c.get('hk_editor_kind')=='PIECE' for c in ob.children)):
        return ob
    return None

def _hk_available_parents(root,target):
    # Only top-level Parts / Surfaces from their own lists are attachable.
    dest=_hk_body_target(root,target)
    if dest is None:return []
    entries=[]
    for node in display_tree(root,'PARTS'):
        obj,label,typ=node[:3]
        if obj.get('hk_editor_kind') not in {'CONVEX','COMPOUND_GROUP','PIECE'}:continue
        if not obj.get('hk_author_draft'):continue
        owner=body_of(obj)
        if dest.get('hk_editor_kind')=='BODY':
            if owner is not None:continue
        else:
            # A group may adopt either an unowned parent or a direct Part of
            # the *same* Body. Moving an imported native Part stays forbidden.
            parent_body=body_of(dest)
            if owner is not None and (owner!=parent_body or obj.parent!=parent_body):continue
            if obj.get('hk_editor_kind')=='COMPOUND_GROUP':continue
        entries.append(('PART|'+obj.name,'Part: '+label,'Link top-level Part / Compound parent'))
    if dest.get('hk_editor_kind')=='BODY':
        drafts=author.draft_regions(root)
        # Surface groups are selectable top-level parents; linking one attaches
        # all its draft regions without exposing individual children as peers.
        for node in display_tree(root,'SURFACES'):
            grp,label,kind,kids=node[:4]
            if kind!='SURFACE_GROUP' or grp.get('hk_editor_kind')!='SURFACE_GROUP':continue
            if not grp.get('hk_author_draft') or not kids:continue
            if all(str(child[4]) in drafts and not drafts[str(child[4])].get('owner') for child in kids):
                entries.append(('SURFACE_GROUP|'+grp.name,'Surface Group: '+label,
                                'Attach all child regions as one top-level group'))
        for mesh in hk_safe_descendants(root):
            if not mesh.get('wot_havok_surface_editor'):continue
            for rid,label,owners,n in region_rows(root,mesh):
                if str(rid) not in drafts or owners:continue
                if author.surface_group_for(root,mesh,rid,owners) is not None:continue
                entries.append(('SURFACE|'+mesh.name+'|'+str(rid),
                                'Surface: '+label,'Link one ungrouped draft Surface region'))
    return entries

def _hk_available_enum(self,context):
    root=root_of(context.object) if context.object else None
    choices=_hk_available_parents(root,self.target) if root else []
    return choices if choices else [('NONE','No unassigned top-level parents','Create a Part or Surface in its list first')]

class HK_OT_attach_existing(bpy.types.Operator):
    bl_idname='object.hk_attach_existing'
    bl_label='Attach Existing Part or Surface'
    bl_description='Attach an unassigned top-level Part or Surface to this Body; never rewrite imported native owners'
    bl_options={'REGISTER','UNDO'}
    target:StringProperty(options={'HIDDEN'})
    candidate:EnumProperty(name='Existing parent',items=_hk_available_enum)
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode=='OBJECT'
    def invoke(self,context,event):
        root=root_of(context.object)
        dest=_hk_body_target(root,self.target)
        if dest is None:
            self.report({'WARNING'},'Select a Body or Fracture Group first');return {'CANCELLED'}
        if not _hk_available_parents(root,self.target):
            self.report({'INFO'},'No unassigned top-level Part/Surface parents; create them in Parts or Surfaces first')
            return {'CANCELLED'}
        return context.window_manager.invoke_search_popup(self)
    def execute(self,context):
        root=root_of(context.object);dest=_hk_body_target(root,self.target)
        valid={item[0] for item in _hk_available_parents(root,self.target)}
        if not dest or self.candidate not in valid:
            self.report({'ERROR'},'Unavailable parent; imported native ownership cannot be reassigned');return {'CANCELLED'}
        kind,_,name=self.candidate.partition('|')
        if kind=='PART':
            part=bpy.data.objects.get(name)
            if not part or not part.get('hk_author_draft'):return {'CANCELLED'}
            owner=body_of(part)
            if owner is not None and not (dest.get('hk_editor_kind')=='PIECE' and
                                          owner==body_of(dest) and part.parent==owner):
                return {'CANCELLED'}
            transform=part.matrix_world.copy()
            if dest.get('hk_editor_kind')=='PIECE' and part.get('hk_editor_kind')=='CONVEX':
                # A leaf PIECE wrapper is required by the native fracture
                # hierarchy builder. A bare convex under a group would be
                # mistaken for group-level collision geometry.
                group=_empty(root.users_collection[0],root,dest,part.name+' Fracture Part','PIECE',
                             {'name':part.name,'item':-1,'element':-1,'bindings':[]})
                group['hk_author_draft']=True
                group['hk_author_fracture_leaf']=True
                parent=group
            else:parent=dest
            part.parent=parent;part.matrix_world=transform
        elif kind=='SURFACE_GROUP':
            group=bpy.data.objects.get(name)
            if group is None or dest.get('hk_editor_kind')!='BODY':return {'CANCELLED'}
            rows=author.draft_regions(root)
            children=[]
            for node in display_tree(root,'SURFACES'):
                if node[0]==group:
                    children=node[3]
                    break
            if not children or any(str(n[4]) not in rows or rows[str(n[4])].get('owner') for n in children):
                self.report({'ERROR'},'Surface group includes imported or assigned regions');return {'CANCELLED'}
            if not dest.get('hk_author_uuid'):
                import uuid
                dest['hk_author_uuid']=uuid.uuid4().hex
            for n in children:rows[str(n[4])]['owner']=dest['hk_author_uuid']
            author.save_regions(root,rows)
            transform=group.matrix_world.copy()
            group.parent=dest;group.matrix_world=transform
        elif kind=='SURFACE':
            meshname,sep,rid_text=name.rpartition('|')
            mesh=bpy.data.objects.get(meshname);rid=int(rid_text)
            if not mesh or dest.get('hk_editor_kind')!='BODY':return {'CANCELLED'}
            rows=author.draft_regions(root);info=rows.get(str(rid))
            if info is None or info.get('owner'):
                self.report({'ERROR'},'Only unassigned draft surface regions can be relinked');return {'CANCELLED'}
            if not dest.get('hk_author_uuid'):
                import uuid
                dest['hk_author_uuid']=uuid.uuid4().hex
            info['owner']=dest['hk_author_uuid']
            author.save_regions(root,rows)
        dest['hk_tree_open']=True
        _TREE_OPEN[(root.as_pointer(),dest.name)]=True
        redraw()
        self.report({'INFO'},'Parent linked to '+dest.name+'. Verify exporter mode before saving.')
        return {'FINISHED'}

class HK_OT_add_fracture_group(bpy.types.Operator):
    bl_idname='object.hk_add_fracture_group'
    bl_label='Add Fracture Group'
    bl_description='Create a selectable intermediate PIECE node under the selected Body'
    bl_options={'REGISTER','UNDO'}
    target:StringProperty(options={'HIDDEN'})
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode=='OBJECT'
    def execute(self,context):
        root=root_of(context.object)
        body=_hk_body_target(root,self.target)
        if body is None or body.get('hk_editor_kind')!='BODY':
            self.report({'ERROR'},'Select a Body first');return {'CANCELLED'}
        group=_empty(root.users_collection[0],root,body,'Fracture Group','PIECE',
                     {'name':'Fracture Group','item':-1,'element':-1,'bindings':[]})
        group['hk_author_draft']=True
        group['hk_author_fracture_group']=True
        group['hk_tree_open']=True
        body['hk_tree_open']=True
        _TREE_OPEN[(root.as_pointer(),body.name)]=True
        select_obj(context,group);redraw()
        self.report({'INFO'},'Group created; attach fracture Parts to it. Empty groups are not exported.')
        return {'FINISHED'}

def _hk_key_speed_get(body):
    v=body.get('hk_fresh_aux_linear_velocity_havok',(0.,0.,0.))
    try:return tuple(float(v[i]) for i in range(3))
    except (TypeError,IndexError,ValueError):return (0.,0.,0.)

def _hk_key_speed_set(body,v):
    if any(not math.isfinite(float(x)) for x in v):raise ValueError('Finite keyframed speed required')
    body['hk_fresh_aux_linear_velocity_havok']=tuple(float(x) for x in v)



# HAVOK EDITOR V3: linked authoring picks, explicit Body roots and detach controls.

def _hk_pick_eligibility(root, ob, kind, depth, region):
    """Returns (allowed, UI-reason, reuse-as-linked-copy). No hidden ownership changes."""
    if depth>0:return False,'Child of parent',False
    if kind=='REGION_MESH':
        if not ob.get('hk_author_draft'):return False,'Imported native',False
        if body_of(ob) is not None:return False,'Already owned',False
        return True,'',False
    if kind=='REGION':
        if root.get('wot_havok_import_mode')=='PRO':return False,'Convert to Region mesh first',False
        rows=author.draft_regions(root)
        info=rows.get(str(region))
        if info is None:return False,'Imported native',False
        if info.get('group'):return False,'Region group child',False
        owner=info.get('owner')
        if owner:
            name=next((b.name for b in hk_safe_descendants(root) if b.get('hk_editor_kind')=='BODY'
                       and b.get('hk_author_uuid',b.name)==owner),'another Body')
            return False,'Owned: '+name,False
        return True,'',False
    if kind=='SURFACE_GROUP':
        if root.get('wot_havok_import_mode')=='PRO':return False,'Convert to Region mesh first',False
        if ob.get('hk_editor_kind')!='SURFACE_GROUP':return False,'Implicit native group',False
        rows=author.draft_regions(root)
        group=ob.get('hk_author_uuid')
        covered=[(rid,entry) for rid,entry in rows.items() if entry.get('group')==group]
        if not ob.get('hk_author_draft') or not covered:return False,'Imported or empty',False
        used={entry.get('owner') for rid,entry in covered if entry.get('owner')}
        if used:return False,'Already owned',False
        return True,'',False
    if kind not in {'PART','COMPOUND','GEOMETRY'}:return False,'Not a parent',False
    if _hier_native_root(ob):return False,'Native root',False
    if not ob.get('hk_author_draft'):
        owner=body_of(ob)
        return False,('Native: '+owner.name if owner else 'Imported native'),False
    # Draft Parts may be linked to multiple Bodies through distinct Blender
    # object instances sharing the SAME mesh datablock. Native imported nodes
    # cannot be copied this way, since their ITEM/shape references differ.
    owner=body_of(ob)
    return True,'',bool(owner)

def _hk_v3_reparent_preserve(ob,parent):
    world=ob.matrix_world.copy()
    ob.parent=parent
    ob.matrix_world=world

def _hk_v3_clone_linked(root,source,dest):
    """Linked Blender object copy; each Body gets its own collision instance."""
    import uuid
    collection=source.users_collection[0] if source.users_collection else root.users_collection[0]
    def clone(ob,parent):
        if not ob.get('hk_author_draft'):
            raise ValueError('Cannot link-copy imported native child: '+ob.name)
        fresh=ob.copy()  # linked mesh datablock for MESH objects; independent transform
        collection.objects.link(fresh)
        world=ob.matrix_world.copy()
        fresh.parent=parent
        fresh.matrix_world=world
        fresh['hk_author_draft']=True
        fresh['hk_author_uuid']=uuid.uuid4().hex
        if 'hk_fresh_bone_index' in fresh:
            del fresh['hk_fresh_bone_index']  # target Body needs its own bone binding
        for sub in ob.children:
            if sub.get('hk_editor_kind') in {'CONVEX','COMPOUND_GROUP','PIECE','INSTANCE'}:
                clone(sub,fresh)
        return fresh
    return clone(source,dest)

class HK_OT_v3_pick_link(bpy.types.Operator):
    bl_idname='object.hk_v3_pick_link'
    bl_label='Pick or Unlink Body Geometry'
    bl_description='Choose an existing parent from Parts/Surfaces; linked draft Parts may be instanced into multiple Bodies'
    bl_options={'REGISTER','UNDO'}
    action:EnumProperty(items=[('START','Start',''),('COMMIT','Attach',''),('CANCEL','Cancel',''),('DETACH','Detach','')])
    target:StringProperty(default='')
    region:IntProperty(default=-1)
    @classmethod
    def poll(cls,context):return editor_poll(context) and context.mode=='OBJECT'
    def execute(self,context):
        root=root_of(context.object)
        if root is None:return {'CANCELLED'}
        if self.action=='CANCEL':
            if 'hk_v3_pick_target' in root:del root['hk_v3_pick_target']
            redraw();return {'FINISHED'}
        obj=bpy.data.objects.get(self.target)
        if obj is None or root_of(obj)!=root:
            self.report({'ERROR'},'Target is outside current Havok resource');return {'CANCELLED'}
        if self.action=='START':
            if obj.get('hk_editor_kind') not in {'BODY','PIECE'}:
                self.report({'ERROR'},'Select a Body or Fracture Group');return {'CANCELLED'}
            if obj.get('hk_editor_kind')=='PIECE' and not obj.get('hk_author_fracture_group'):
                self.report({'ERROR'},'Only a fracture Group can accept child Parts');return {'CANCELLED'}
            root['hk_v3_pick_target']=obj.name
            context.scene.hk_editor_tab='PARTS'
            redraw()
            self.report({'INFO'},'Choose a top-level Part/Compound or switch to Surfaces. Cancel button aborts.')
            return {'FINISHED'}
        if self.action=='DETACH':
            if self.region>=0:
                rows=author.draft_regions(root);entry=rows.get(str(self.region))
                if not entry or not entry.get('owner'):
                    self.report({'ERROR'},'Imported or unassigned Surface cannot be detached');return {'CANCELLED'}
                entry['owner']='';author.save_regions(root,rows)
            elif obj.get('hk_author_draft') and obj.get('hk_editor_kind')=='REGION_MESH':
                rows=author.draft_regions(root);entry=rows.get(str(obj['hk_v93_region_id']))
                if entry is not None:entry['owner']='';entry['group']='';author.save_regions(root,rows)
                _hk_v3_reparent_preserve(obj,root)
                modui.prune_pairs(root,{obj.get('hk_author_uuid')})
            elif obj.get('hk_author_draft') and obj.get('hk_editor_kind') in {'CONVEX','COMPOUND_GROUP','SURFACE_GROUP','PIECE'}:
                if obj.get('hk_editor_kind')=='SURFACE_GROUP':
                    rows=author.draft_regions(root)
                    ident=obj.get('hk_author_uuid')
                    for entry in rows.values():
                        if entry.get('group')==ident:entry['owner']=''
                    author.save_regions(root,rows)
                _hk_v3_reparent_preserve(obj,root)
            else:
                self.report({'ERROR'},'Native Body relationships cannot yet be detached safely');return {'CANCELLED'}
            redraw();return {'FINISHED'}
        dest=bpy.data.objects.get(str(root.get('hk_v3_pick_target','')))
        if dest is None or root_of(dest)!=root or dest.get('hk_editor_kind') not in {'BODY','PIECE'}:
            self.report({'ERROR'},'Pick destination expired; press + again');return {'CANCELLED'}
        tab=context.scene.hk_editor_tab
        candidate=None
        for n in display_tree(root,tab):
            if n[0]==obj and (self.region<0 or (n[2]=='REGION' and n[4]==self.region)):
                candidate=n;break
        if candidate is None:
            self.report({'ERROR'},'Only top-level parents can be attached');return {'CANCELLED'}
        allowed,reason,linked=_hk_pick_eligibility(root,obj,candidate[2],0,self.region)
        if not allowed:
            self.report({'ERROR'},reason or 'Parent cannot be linked');return {'CANCELLED'}
        if dest.get('hk_editor_kind')=='PIECE':
            if candidate[2] not in {'PART','GEOMETRY'}:
                self.report({'ERROR'},'Fracture Group accepts only Parts, not Compound/Surfaces');return {'CANCELLED'}
            if body_of(obj) is not None and body_of(obj)!=body_of(dest):
                self.report({'ERROR'},'Cross-Body fracture group assignment is not supported');return {'CANCELLED'}
        try:
            if candidate[2] in {'PART','COMPOUND','GEOMETRY'}:
                target_parent=dest
                if dest.get('hk_editor_kind')=='PIECE' and obj.get('hk_editor_kind')=='CONVEX':
                    # Native fracture grouping requires a PIECE leaf wrapper.
                    import uuid
                    leaf=_empty(root.users_collection[0],root,dest,obj.name+' Fracture Part','PIECE',
                                {'name':obj.name,'item':-1,'element':-1,'bindings':[]})
                    leaf['hk_author_draft']=True
                    leaf['hk_author_fracture_leaf']=True
                    leaf['hk_author_uuid']=uuid.uuid4().hex
                    target_parent=leaf
                if linked:
                    result=_hk_v3_clone_linked(root,obj,target_parent)
                    self.report({'INFO'},'Linked mesh instance: '+result.name+' (source geometry is shared)')
                else:_hk_v3_reparent_preserve(obj,target_parent)
            elif candidate[2]=='REGION_MESH':
                if dest.get('hk_editor_kind')!='BODY':raise ValueError('Region attaches to a Body')
                rows=author.draft_regions(root);entry=rows.get(str(obj['hk_v93_region_id']))
                if entry is None:raise ValueError('Missing Region ownership record')
                if not dest.get('hk_author_uuid'):
                    import uuid
                    dest['hk_author_uuid']=uuid.uuid4().hex
                entry['owner']=dest['hk_author_uuid'];entry['group']='';author.save_regions(root,rows)
                _hk_v3_reparent_preserve(obj,dest)
            elif candidate[2]=='SURFACE_GROUP':
                if dest.get('hk_editor_kind')!='BODY':raise ValueError('Surface groups attach to a Body')
                rows=author.draft_regions(root)
                if not dest.get('hk_author_uuid'):
                    import uuid
                    dest['hk_author_uuid']=uuid.uuid4().hex
                for entry in rows.values():
                    if entry.get('group')==obj.get('hk_author_uuid'):
                        if entry.get('owner'):raise ValueError('Some Surface regions are already assigned')
                        entry['owner']=dest['hk_author_uuid']
                author.save_regions(root,rows)
                _hk_v3_reparent_preserve(obj,dest)
            elif candidate[2]=='REGION':
                if dest.get('hk_editor_kind')!='BODY':raise ValueError('Surface region attaches to a Body')
                rows=author.draft_regions(root);entry=rows.get(str(self.region))
                if entry is None or entry.get('owner'):raise ValueError('Surface region no longer free')
                if not dest.get('hk_author_uuid'):
                    import uuid
                    dest['hk_author_uuid']=uuid.uuid4().hex
                entry['owner']=dest['hk_author_uuid'];author.save_regions(root,rows)
            else:raise ValueError('Unsupported geometry parent')
        except Exception as exc:
            self.report({'ERROR'},str(exc));return {'CANCELLED'}
        dest['hk_tree_open']=True
        _TREE_OPEN[(root.as_pointer(),dest.name)]=True
        del root['hk_v3_pick_target']
        context.scene.hk_editor_tab='BODIES'
        redraw()
        return {'FINISHED'}

_CLASSES=author.CLASSES+modui.CLASSES+profiles.CLASSES+v61.CLASSES+_V63_CLASSES+(HK_OT_surface_bone_init,HK_OT_pro_surface_mass_init,HK_OT_surface_view,HK_OT_graph_view,HK_OT_pick,HK_OT_velocity_action,HK_OT_related,HK_OT_tree_node,HK_OT_motion_type,HK_OT_surface_region,HK_OT_v59_body_mode,HK_OT_v59_starter,HK_OT_v59_connection,HK_OT_v59_check,HK_OT_v62_shape_options,HK_OT_collision_overrides,HK_PT_v59_start,HK_PT_editor,HK_OT_hier_reparent,HK_OT_hier_validate,HK_OT_attach_existing,HK_OT_add_fracture_group,HK_OT_v3_pick_link,HK_OT_clear_preview,HK_OT_legacy_axis_correct,HK_OT_legacy_axis_revert)
_HANDLER=None

def register():
    global _HANDLER
    bpy.types.Object.hk_keyframed_velocity=FloatVectorProperty(name='Initial Keyframed Velocity (Havok)',size=3,subtype='XYZ',precision=3,get=_hk_key_speed_get,set=_hk_key_speed_set)
    bpy.types.Object.hk_piece_material_open=BoolProperty(default=False)
    bpy.types.Object.hk_body_material_open=BoolProperty(default=False)
    bpy.types.Object.hk_body_motion_open=BoolProperty(default=False)
    bpy.types.Object.hk_fresh_geometry_source=EnumProperty(
        name='Fresh Geometry Source',items=[('CONVEX','Parts / Convex','Use authored Parts or imported fracture Piece hulls'),
        ('SURFACES','Surfaces / Regions','Generate a convex collision Part per surface region')],
        get=lambda ob:1 if ob.get('hk_fresh_geometry_mode','CONVEX')=='SURFACES' else 0,
        set=lambda ob,v:ob.__setitem__('hk_fresh_geometry_mode','SURFACES' if v else 'CONVEX'))
    bpy.types.Object.hk_pro_part_pen_ui=FloatProperty(name='Max Penetration (m)',min=0.,precision=6,description='Native convex penetration limit in meters',get=_part_pen_get,set=_part_pen_set)
    bpy.types.Object.hk_pro_region_pen_ui=FloatProperty(name='Max Penetration (m)',min=0.,precision=6,description='Used when Region exports as native convex; CompressedMesh has no such field',get=_region_pen_get,set=_region_pen_set)
    if profiles.migrate_impulse_ui not in bpy.app.handlers.load_post:bpy.app.handlers.load_post.append(profiles.migrate_impulse_ui)
    profiles.migrate_impulse_ui()
    bpy.types.Object.hk_pro_part_mass_ui=FloatProperty(name='Part Mass',min=0.0,precision=5,description='Independent Fracture Part mass in kg; 0 = automatic from density and hull volume',get=lambda ob:float(ob.get('hk_pro_part_mass',0.0)),set=lambda ob,v:ob.__setitem__('hk_pro_part_mass',float(v)))
    bpy.types.Object.hk_fresh_bone_slot=IntProperty(
        name='Driven Bone Index',description='0-based visual palette index; -1 = automatic; -2 = no visual binding (Pro native export)',
        min=-2,max=47,get=_fresh_bone_get,set=_fresh_bone_set)
    bpy.types.Object.hk_pro_region_bone_slot=IntProperty(
        name='Region Bone Index',min=-2,max=65534,description='-1 = automatic; -2 = no visual binding (Pro native export)',
        get=lambda ob:int(ob.get('hk_fresh_surface_bone_%d'%int(ob.get('hk_v93_region_id',0)),-1)),
        set=lambda ob,v:ob.__setitem__('hk_fresh_surface_bone_%d'%int(ob.get('hk_v93_region_id',0)),int(v)))
    bpy.types.Object.hk_fresh_visual_path=StringProperty(
        name='Visual (optional)',subtype='FILE_PATH',
        description='Optional XML visual_processed; validate exact BlendBone order and hierarchy',
        get=lambda ob:str(ob.get('hk_fresh_visual_path','')),
        set=lambda ob,value:ob.__setitem__('hk_fresh_visual_path',value))
    bpy.types.Object.hk_fresh_primitives_path=StringProperty(
        name='Primitives (optional)',subtype='FILE_PATH',
        description='Optional 40-byte skinned primitives_processed: verify every vertex uses a valid bone',
        get=lambda ob:str(ob.get('hk_fresh_primitives_path','')),
        set=lambda ob,value:ob.__setitem__('hk_fresh_primitives_path',value))
    bpy.types.Object.hk_fresh_graph_mode=EnumProperty(
        name='Fresh Fracture Graph',items=[('AUTO','Auto','Build native connected links automatically'),
        ('CUSTOM','Custom','Use manually provided JSON edges, 1-based')],
        get=lambda ob:1 if ob.get('hk_author_graph_mode','AUTO')=='CUSTOM' else 0,
        set=lambda ob,value:ob.__setitem__('hk_author_graph_mode','CUSTOM' if value else 'AUTO'))
    bpy.types.Object.hk_fresh_graph_edges=StringProperty(
        name='Fracture Connections',description='JSON pairs of 1-based Part indices',
        get=lambda ob:str(ob.get('hk_author_graph_edges_json','[]')),
        set=lambda ob,value:ob.__setitem__('hk_author_graph_edges_json',value))
    bpy.types.Object.hk_fracture_export_ui=EnumProperty(name='TAG0 Export Mode',
        items=[('AUTO','Auto','Choose based on Body layout'),
               ('DESTRUCTIBLE','One dynamic','One destructible Dynamic Body'),
               ('MULTI','Multiple modules','Independent module per Dynamic Body'),
               ('STATIC','Static','One Static Body (separate export mode)')],
        get=_hier_export_get,set=_hier_export_set)
    bpy.types.Object.hk_fracture_module_ui=StringProperty(name='Module Name',
        description='TAG0 NamedVariant for this Body; e.g. n_stone0_1_5',
        get=_hier_module_get,set=_hier_module_set)
    bpy.types.Object.hk_fracture_label_ui=StringProperty(name='Part Label',
        description='Optional authoring label for this fracture Piece',
        get=_hier_label_get,set=_hier_label_set)
    bpy.types.Object.hk_game_active_body=BoolProperty(name='Active Physics Root Body',description='Physical owner for mass/motion and root compound; bone binding belongs to Parts/Surfaces, not this Body.',get=_game_body_get,set=_game_body_set)
    bpy.types.Object.hk_tag_page=IntProperty(name='Tag page',default=0,min=0)
    bpy.types.Object.hk_surface_choice=IntProperty(name='Surface Tag',default=65535,min=0,max=65535)
    bpy.types.Object.hk_linear_velocity=FloatVectorProperty(name='Initial Linear Velocity',size=3,subtype='XYZ',get=lambda ob:tuple(velocity(ob,'linearVelocity') or (0,0,0)),set=lambda ob,v:set_velocity(ob,'linearVelocity',v))
    bpy.types.Object.hk_angular_velocity=FloatVectorProperty(name='Initial Angular Velocity',size=3,subtype='XYZ',get=lambda ob:tuple(velocity(ob,'angularVelocity') or (0,0,0)),set=lambda ob,v:set_velocity(ob,'angularVelocity',v))
    bpy.types.Object.hk_spin_speed=FloatProperty(name='Spin Speed',min=0,get=lambda ob:angular_spherical(ob)[0],set=lambda ob,v:set_angular_spherical(ob,0,v))
    bpy.types.Object.hk_spin_phi=FloatProperty(name='Phi',subtype='ANGLE',get=lambda ob:angular_spherical(ob)[1],set=lambda ob,v:set_angular_spherical(ob,1,v))
    bpy.types.Object.hk_spin_theta=FloatProperty(name='Theta',subtype='ANGLE',min=0,max=math.pi,get=lambda ob:angular_spherical(ob)[2],set=lambda ob,v:set_angular_spherical(ob,2,v))
    bpy.types.Scene.hk_v59_view_open=BoolProperty(default=False)
    bpy.types.Scene.hk_v59_add_open=BoolProperty(default=False)
    bpy.types.Scene.hk_tree_show=BoolProperty(default=True)
    bpy.types.Scene.hk_editor_tab=EnumProperty(items=[('BODIES','Bodies','Physical movement'),('PARTS','Parts','Compound roots and collision pieces'),('SURFACES','Surfaces','Mesh regions and owners')],default='BODIES',update=_redraw_update)
    bpy.types.Scene.hk_editor_material_open=BoolProperty(default=False)
    bpy.types.Scene.hk_editor_motion_open=BoolProperty(default=False)
    bpy.types.Scene.hk_show_velocity=BoolProperty(default=False,update=_redraw_update)
    bpy.types.Scene.hk_velocity_scale=FloatProperty(default=.2,min=.001,max=10,update=_redraw_update)
    bpy.types.Scene.hk_hull_alpha=FloatProperty(default=.22,min=.03,max=.85,subtype='FACTOR',update=_redraw_update)
    bpy.types.Scene.hk_overlay_xray=BoolProperty(default=True,update=_redraw_update)
    bpy.types.Scene.hk_color_by_body=BoolProperty(name='Color by Body',description='Show all collision geometry owned by each Body in one color; Edit Mode retains original colors',default=False,update=body_colors.update)
    bpy.types.Scene.hk_editor_advanced=BoolProperty(default=False,update=_advanced_update)
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    _HANDLER=bpy.types.SpaceView3D.draw_handler_add(draw_overlay,(),'WINDOW','POST_VIEW')
    motion_handles.register()
    timeline.register()
    from . import havok_part_colors
    havok_part_colors.register_edit_colors()
    modui.register()
    from . import havok_region_editor
    havok_region_editor.register()
    body_colors.register()

def unregister():
    if profiles.migrate_impulse_ui in bpy.app.handlers.load_post:bpy.app.handlers.load_post.remove(profiles.migrate_impulse_ui)
    global _HANDLER
    from . import havok_part_colors
    from . import havok_region_editor
    for cleanup in (body_colors.unregister,havok_region_editor.unregister,modui.unregister,
                    havok_part_colors.unregister_edit_colors,timeline.unregister,
                    motion_handles.unregister):
        try:cleanup()
        except Exception:
            import traceback
            traceback.print_exc()
    _TREE_OPEN.clear();_TREE_ACTIVE.clear()
    if _HANDLER is not None:bpy.types.SpaceView3D.draw_handler_remove(_HANDLER,'WINDOW');_HANDLER=None
    for cls in reversed(_CLASSES):
        if getattr(cls, "is_registered", False):
            bpy.utils.unregister_class(cls)
    for owner,keys in [(bpy.types.Object,('hk_keyframed_velocity','hk_piece_material_open','hk_body_material_open','hk_body_motion_open','hk_fresh_geometry_source','hk_pro_part_mass_ui','hk_pro_part_pen_ui','hk_pro_region_pen_ui','hk_fresh_bone_slot','hk_pro_region_bone_slot','hk_fracture_export_ui','hk_fracture_module_ui','hk_fracture_label_ui','hk_fresh_graph_mode','hk_fresh_graph_edges','hk_fresh_visual_path','hk_fresh_primitives_path','hk_game_active_body','hk_tag_page','hk_surface_choice','hk_linear_velocity','hk_angular_velocity','hk_spin_speed','hk_spin_phi','hk_spin_theta')),(bpy.types.Scene,('hk_v59_view_open','hk_v59_add_open','hk_tree_show','hk_editor_tab','hk_show_velocity','hk_velocity_scale','hk_hull_alpha','hk_overlay_xray','hk_color_by_body','hk_editor_advanced','hk_editor_material_open','hk_editor_motion_open'))]:
        for k in keys:
            if hasattr(owner,k):delattr(owner,k)
