"""Source-independent authoring for migrated rigid Pro imports.

Import is a transaction: materialize semantic settings, check the live graph
against the pre-conversion graph, compile and read back, then commit. There is
no reflection/ITEM lookup on subsequent exports. The Fresh editor and its
original source-free exporter are not modified. Resource roles are retained
because original WoT collision/physics/trigger/dash systems can differ.
"""
import copy
import json
import math
import uuid
from collections import defaultdict
from . import blender_topology as top, blender_surface as sf
from .blender_data import load_native, write_atomic
from .blender_import_model import collect, compiler_profile
from .native_modules import compile_modules, partition_asset, inventory, RESOURCE_NAMES
from .blender_fresh import DEFAULTS, profile

KEY='hk_v99_editable_import'
BODY='hk_v99_body_template'
ROLES='hk_v99_body_roles'
SURFACE='hk_v99_surface_template'
ORDER='hk_v99_surface_order'
ROLE_ORDER=('collision','physics','trigger','dash','destruction')
from . import blender_editable_fracture as fx


def dump(x):return json.dumps(x,allow_nan=False,separators=(',',':'))
def read(o,k,default=None):return json.loads(o[k]) if k in o else copy.deepcopy(default)
def uid():return uuid.uuid4().hex
def kind(o):return o.get('hk_editor_kind')
def ancestor(o,k):
    while o is not None:
        if kind(o)==k:return o
        o=o.parent
    return None


def settings(root):return read(root,KEY)['settings']
def node_id(o):return o.get('hk_author_uuid')


def node_spec(o,required=True):
    t=read(o,top.NODE_KEY,{})
    if kind(o)=='BODY':return t
    if kind(o)=='CONVEX':
        if not t:
            from ..havok_shape_options import fresh_options
            return dict(kind='Convex',mode='solid',flags=DEFAULTS['convex_flags'],**fresh_options(o))
        # Existing shape-specific fields remain semantic inputs, not ITEM refs.
        from ..havok_shape_options import KEY as OPTIONS
        if OPTIONS in o:
            opt=read(o,OPTIONS,{})
            if t.get('kind')=='InternalConvexPart':
                if 'convex_radius' in opt:t['radius']=opt['convex_radius']
                if 'density' in opt and ('density' in t or opt['density']!=1.):t['density']=opt['density']
            else:
                for k,v in opt.items():
                    if k in ('density','convex_radius','max_penetration'):t[k]=v
        return t
    if kind(o)=='COMPOUND_GROUP' and not t and top.NODE_KEY not in o:return {'mass_policy':'sum_nonoverlapping'}
    if not t and required and kind(o) not in top.GROUPS:raise ValueError('Missing editable node settings: '+o.name)
    return t


def skip_node(o,surface_shapes,used):
    # A Region may be deleted or reparented through the Fresh UI. Its old
    # implementation-only Surface INSTANCE must not resurrect the old shape.
    if kind(o)=='SURFACE_GROUP':
        descendants=top.descendants(o)
        if any(not (kind(c)=='SURFACE_GROUP' or c.get('wot_havok_surface_editor')) for c in descendants):raise ValueError('Invalid Surface group: '+o.name)
        used.add(o.as_pointer());return True
    if kind(o)=='INSTANCE' and not o.children and read(o,top.NODE_KEY,{}).get('surface') and o.as_pointer() not in surface_shapes:
        used.add(o.as_pointer());return True
    return False


def _profile(root,o,typ,mt,region=-1):
    from .. import havok_profile_ui as ui
    p=ui.current(root,o,typ,region)
    if p in ('NONE',None):return None,None
    rows=ui.load(root);r=rows.get(p)
    if r is None or r.get('deleted') or r.get('kind')!=typ:raise ValueError('Unknown '+typ+' profile on '+o.name)
    full=read(root,KEY)['profiles'];base=full.get(p) or full.get(r.get('base'))
    vals={k:ui.read_field(root,r,k,v) for k,v in r['values'].items()}
    if base is None:
        defaults=DEFAULTS['fracture' if typ=='DESTRUCTION' else 'motion' if typ=='MOTION' else 'dynamic_contact' if mt else 'static_contact']
        return p,profile(defaults,vals)
    out=copy.deepcopy(base)
    # Hidden fields remain stored in their logical profile. The existing UI
    # exposes only fields it already knows; no new parameter added here.
    for k,v in vals.items():
        key='$.'+k
        if key not in out:raise ValueError('Unmapped profile field '+k)
        old=out[key]
        if isinstance(old,int):
            if int(v)!=v:raise ValueError('Integer required '+k)
            v=int(v)
        else:v=float(v)
        if not math.isfinite(v):raise ValueError('Invalid profile field '+k)
        out[key]=v
    return p,out


def body_spec(root,o,s,a):
    from ..havok_editor_v59_state import get_mode
    from ..havok_body_mass_input import body_mass
    from ..havok_collision_overrides import body_values
    from .blender_scene_export import live_vector
    from .. import havok_editor_ui as ui
    mt=int(ui.motion_type(o));mode=get_mode(o)
    if mt not in (0,1,2):raise ValueError('Invalid Body motion type: '+o.name)
    old=read(o,BODY,{})
    defaults=DEFAULTS['dynamic_body' if mt else 'static_body']
    pos,rot=s['position'],s['rotation']
    s={**copy.deepcopy(defaults),**old,'position':pos,'rotation':rot}
    s.pop('shape',None)
    record=read(o,'hk_editor_record',{});fields=read(o,'hk_editor_fields',{})
    for k in top.BODY_FIELDS:
        if k in fields and fields[k] in o:s[k]=o[fields[k]]
    s.update(body_values(o))
    s['name']=str(o.get('hk_author_label') or record.get('name') or o.name)
    previous=old.get('motionType');s['motionType']=mt
    s.setdefault('body_flags',copy.deepcopy(DEFAULTS['body_flags']))
    if previous!=mt or not old:s['positionW']=1 if mt else 0
    if mt:
        s['mass']=body_mass(o);s['linearVelocity']=list(live_vector(o,'linearVelocity'));s['angularVelocity']=list(live_vector(o,'angularVelocity'))
        if s['mass']<=0:raise ValueError('Moving Body needs positive mass: '+o.name)
    else:
        s['mass']=-1. if previous!=0 else old.get('mass',-1.)
        s['linearVelocity']=[0.,0.,0.] if previous!=0 else list(live_vector(o,'linearVelocity'))
        s['angularVelocity']=[0.,0.,0.] if previous!=0 else list(live_vector(o,'angularVelocity'))
    contact,mat=_profile(root,o,'CONTACT',mt)
    if mat is None:
        # Same precedence as Fresh: explicit Body profile wins; otherwise a
        # single common child profile is allowed (no silent material mixing).
        choices=[]
        for child in top.descendants(o):
            if child.get('wot_havok_surface_editor'):
                pk,pv=_profile(root,child,'CONTACT',mt,int(child['hk_v93_region_id']))
            elif kind(child)=='CONVEX':pk,pv=_profile(root,child,'CONTACT',mt)
            else:continue
            if pv is not None:choices.append((pk,pv))
        if choices:
            contact,mat=choices[0]
            if any(v!=mat for _,v in choices):raise ValueError('Different Contact profiles on one rigid Body: '+o.name)
        elif old and old.get('material') is None:contact=mat=None
        else:contact='default:contact:'+str(mt);mat=copy.deepcopy(DEFAULTS['dynamic_contact' if mt else 'static_contact'])
    s['material']=contact
    if mat is not None:a['materials'][contact]=mat
    motion,mot=_profile(root,o,'MOTION',mt)
    if mt==0:
        # Inactive profile remains available in the editor. Initial native
        # Static profile links (if present) are not silently dropped.
        if previous!=0 or old.get('motion') is None:motion=mot=None
    elif mot is None and not (previous==mt==2 and old.get('allow_imported_null_motion')):
        motion='default:motion';mot=copy.deepcopy(DEFAULTS['motion'])
    s['motion']=motion
    if mot is not None:a['motions'][motion]=mot
    if previous!=mt or motion is not None:s.pop('allow_imported_null_motion',None)
    if previous!=mt and not mt:
        s.pop('auto_drag',None);s.pop('drag',None)
    if 'drag' in s:
        # Explicit semantic drag records are owned by the Body, no ITEM lookup.
        drag=read(o,'hk_v99_drag_profile')
        if drag is None:raise ValueError('Missing semantic drag profile: '+o.name)
        key='drag:'+node_id(o);a.setdefault('drag_profiles',{})[key]=drag;s['drag']=key
    return s


def surface_adapter(root,depsgraph,_model):
    """Rebuild from live mesh face groups in the current parent frame."""
    from ..havok_region_values import decode
    from ..havok_collision_overrides import region_value
    from .havok_io.havok_blender_bridge import havok_xyz
    out=defaultdict(list);used=set()
    for ob in top.descendants(root):
        if not ob.get('wot_havok_surface_editor'):continue
        owner=ancestor(ob,'BODY')
        if owner is not None and needs_fracture(owner):continue
        if ob.type!='MESH' or ob.mode!='OBJECT' or ob.children:raise ValueError('Region must be a leaf mesh in Object Mode: '+ob.name)
        rid=ob.get('hk_v93_region_id');b=ancestor(ob,'BODY')
        if rid is None or b is None:raise ValueError('Unassigned Region: '+ob.name)
        target=ob.parent
        if kind(target)=='SURFACE_GROUP':target=b
        if target!=b and not (kind(target)=='INSTANCE' and read(target,top.NODE_KEY,{}).get('surface')):
            target=b
        ev=ob.evaluated_get(depsgraph);me=ev.to_mesh(preserve_all_data_layers=True,depsgraph=depsgraph)
        if me is None:raise ValueError('Cannot evaluate Region '+ob.name)
        try:
            if len(me.materials):raise ValueError('Use the Contact Material profile selector, not Blender material slots: '+ob.name)
            if not me.polygons:raise ValueError('Empty Region: '+ob.name)
            codes=sf._attr(me,'hk_v93_face_group');vals=[decode(c) for c in codes]
            transform=target.evaluated_get(depsgraph).matrix_world.inverted() @ ev.matrix_world
            det=transform.to_3x3().determinant()
            if not math.isfinite(det) or det==0:raise ValueError('Singular Region transform: '+ob.name)
            opt=read(ob,SURFACE,dict(convex_radius=0.,user_data=0,max_vertex_error=.001,interior_default=0))
            opt.pop('interior_default',None);opt.update(region_value(ob,int(rid)))
            if opt.get('convex_radius',0) and not top.np.allclose(top._matrix(transform)[:3,:3].T@top._matrix(transform)[:3,:3],top.np.eye(3),atol=2e-6,rtol=0):raise ValueError('Scaled rounded Region: '+ob.name)
            g=dict(kind='CompressedMesh',vertices=[],faces=[],tags=[],interior=[],**opt);lookup={}
            def add(i,verts,bits):
                f=[]
                for j in verts:
                    if j not in lookup:lookup[j]=len(g['vertices']);g['vertices'].append(list(havok_xyz(transform @ me.vertices[j].co)))
                    f.append(lookup[j])
                if det>0:f=[f[0]]+f[:0:-1];bits=bits[::-1]
                g['faces'].append(f);g['tags'].append(vals[i][0]);g['interior'].append(bits)
            ambiguous=0
            for i,p in enumerate(me.polygons):
                _,x,y=vals[i];f=list(p.vertices)
                if len(f)==3:add(i,f,[x])
                elif len(f)==4:add(i,f,[x,y])
                if len(f)!=4 and x!=y:ambiguous+=1
            if ambiguous:
                print('[Havok V101] %s: %d non-quad faces carry two interior bits; first bit used (reimport source to retain original split).' % (ob.name,ambiguous))
            me.calc_loop_triangles()
            for t in me.loop_triangles:
                i=t.polygon_index
                if len(me.polygons[i].vertices) not in (3,4):add(i,t.vertices,[vals[i][1]])
            out[target.as_pointer()].append((ob.get(ORDER,'~'+node_id(ob)), 'surface:'+node_id(ob),g));used.add(ob.as_pointer())
        finally:ev.to_mesh_clear()
    return {k:[(sid,g) for _,sid,g in sorted(v,key=lambda r:(r[0],r[1]))] for k,v in out.items()},used


def needs_fracture(body):
    from ..havok_editor_v59_state import get_mode
    return (fx.OWNER in body and bool(read(body,fx.OWNER,{}).get('has_parts') or read(body,fx.OWNER,{}).get('shapeless'))) or get_mode(body)=='FRACTURE'


def allows_shapeless(body):
    return bool(read(body,fx.OWNER,{}).get('shapeless'))


def build_asset(root,depsgraph):
    import sys
    def fracture_adapter(o,bid,s,frame,a,used,seen,view):
        for ch in top.descendants(o):used.add(ch.as_pointer())
        # Convert current logical hierarchy to independent compiler inputs.
        owner,shape,objects=fx.build_owner(root,o,bid,frame,depsgraph,a,_profile,skip_mass=bool(root.get('hk_v100_import_validation')))
        a.setdefault('_fracture_owners',{})[bid]=owner
        # Shapeless original destruction Bodies legitimately use their owner
        # hierarchy rather than a direct hknp Body Shape.
        if allows_shapeless(o):return []
        if shape is None:raise ValueError('Fracture Body has no geometry: '+o.name)
        return [dict(shape=shape,shapeTag=65535,destructionTag=65535)]
    a=top.build_asset(root,depsgraph,surface_adapter=surface_adapter,scene_adapter=sys.modules[__name__],fracture_adapter=fracture_adapter)
    for ob in top.descendants(root):
        if kind(ob)!='BODY' or fx.OWNER not in ob:continue
        bid=node_id(ob)
        if bid not in a.get('_fracture_owners',{}):
            info=read(ob,fx.OWNER,{})
            a.setdefault('_fracture_owners',{})[bid]=dict({k:v for k,v in info.items() if k not in ('connections','debris','shapeless','has_parts','mass_scale')},body=bid,parts=[],connections=[])
    for bid,mass in a.pop('_fracture_mass',{}).items():
        if a['bodies'][bid]['motionType']==2:a['bodies'][bid]['mass']=mass
    # Reuse the working Fresh single-piece visual binding generator for
    # newly bound rigid Bodies. Keep source native owners independent.
    from .native_piece_export import rigid_binding_slots,bound_rigid_module
    for ob in top.descendants(root):
        if kind(ob)!='BODY':continue
        bid=node_id(ob)
        if bid in a.get('_fracture_owners',{}):continue
        own=[c for c in top.descendants(ob) if kind(c)=='CONVEX' and c.get('hk_fresh_bone_index',-2)!=-2]
        meta={node_id(c):(c,int(c['hk_v93_region_id'])) for c in top.descendants(ob) if c.get('wot_havok_surface_editor') and c.get('hk_fresh_surface_bone_%d'%int(c['hk_v93_region_id']),-2)!=-2}
        if not own and not meta:continue
        bone=rigid_binding_slots(own,meta,meta)
        if bone is None:continue
        one=copy.deepcopy(a);one['name']=str(ancestor(ob,'MODULE').get('hk_module_name'));one['bodies']={bid:one['bodies'][bid]}
        d=bound_rigid_module(one,bone)['destruction']['destruction'];o=next(iter(d['owners'].values()))
        p=o['parts'][0];p['id']='bound:'+bid
        a.setdefault('_fracture_owners',{})[bid]=o;a.setdefault('_fracture_materials',{}).update(d['materials'])
        a.setdefault('_rigid_meshes',{})[bid]=[[(bid,p['id']) for _ in mesh] for mesh in d['meshes']]
    return a


def build_modules(root,asset):
    """Current module parent and live Body membership determine resources.
    Original role assignments are semantic, not an old fixed Body list.
    New Bodies use the module's ordinary collision/physics resources.
    """
    meta=read(root,KEY)['modules'];modules=[];by=defaultdict(list)
    asset=copy.deepcopy(asset);rigid_meshes=asset.pop('_rigid_meshes',{});owners=asset.pop('_fracture_owners',{});fracture_materials=asset.pop('_fracture_materials',{});all_nodes={node_id(o):o for o in top.descendants(root) if node_id(o)}
    for ob in top.descendants(root):
        if kind(ob)=='BODY':
            mod=ancestor(ob,'MODULE')
            if mod is None:raise ValueError('Body must belong to a Module: '+ob.name)
            by[mod.as_pointer()].append(ob)
    names=set()
    for mod in [o for o in root.children if kind(o)=='MODULE']:
        name=str(mod.get('hk_module_name',''))
        if not name or name in names:raise ValueError('Invalid or duplicate Module name: '+name)
        names.add(name);bs=by.get(mod.as_pointer(),[])
        if not bs:continue # an empty editor Module emits no native resource
        mm=meta.get(mod.get('hk_v99_module_id'),{});rows=defaultdict(list)
        for b in bs:
            roles=read(b,ROLES)
            if roles is None:roles=[r for r in ('collision','physics') if r in mm] or ['collision','physics']
            if not roles or any(r not in ROLE_ORDER for r in roles):raise ValueError('Unsupported resource role: '+b.name)
            if node_id(b) in owners and 'destruction' not in roles:roles=list(roles)+['destruction']
            for r in roles:rows[r].append(b)
        if not any(r in rows for r in ('collision','physics')):raise ValueError('Module needs a collision or physics Body: '+name)
        result={'name':name}
        for role in ROLE_ORDER:
            if role not in rows:continue
            ordered=sorted(rows[role],key=lambda o:(int(o.get('hk_v99_role_order',2**31)),o.name))
            bids=[node_id(b) for b in ordered]
            part=copy.deepcopy(asset);part['bodies']={bid:part['bodies'][bid] for bid in bids}
            if role=='destruction':
                local={bid:copy.deepcopy(owners[bid]) for bid in bids if bid in owners}
                if not local:raise ValueError('Destruction resource has no live owner: '+name)
                fm=copy.deepcopy(mm.get('fracture',{}));original_materials=fm.pop('materials',[])
                materials={p:fracture_materials[p] for p in original_materials if p in fracture_materials}
                # Preserve explicitly authored, unused material profiles, too.
                full=read(root,KEY)['profiles']
                for p in original_materials:
                    if p in full and p not in materials:materials[p]=full[p]
                for o in local.values():
                    for piece in o['parts']:
                        p=piece['material']
                        if p is not None and p in fracture_materials:materials[p]=fracture_materials[p]
                if not materials:materials={'default:destruction':copy.deepcopy(DEFAULTS['fracture'])}
                fm.setdefault('world',copy.deepcopy(DEFAULTS['world']))
                meshes=fx.palette(local,all_nodes,part['shapes']);debris=[]
                for bid in local:meshes.extend(rigid_meshes.get(bid,[]))
                if any(len(m)>1 and len(set(m))==1 for m in meshes):fm['rigid_multi_bone']=True
                for bid,o in local.items():
                    valid={p['id'] for p in o['parts']}
                    debris.extend(dict(owner=bid,**d) for d in read(all_nodes[bid],fx.OWNER,{}).get('debris',[]) if d['piece'] in valid)
                part['destruction']=dict(fm,owners=local,materials=materials,meshes=meshes,debris=debris)
                part.update(allow_experimental_auto_connection=True,allow_shapeless_system_bounds=True)
            elif role in ('collision','physics'):
                # A new Fracture body uses its current geometry in the usual
                # static collision proxy and its moving state in Destruction.
                for bid in bids:
                    b=all_nodes[bid]
                    if bid in owners and fx.OWNER not in b and part['bodies'][bid]['motionType']!=0:
                        row=part['bodies'][bid];oldrow=row.copy();row.update(copy.deepcopy(DEFAULTS['static_body']));row.update(name=oldrow['name'],shape=oldrow['shape'],material=oldrow['material'],body_flags=oldrow['body_flags'],position=oldrow['position'],rotation=oldrow['rotation'],motionType=0,mass=-1.,motion=None,linearVelocity=[0.,0.,0.],angularVelocity=[0.,0.,0.]);row.pop('drag',None);row.pop('auto_drag',None);row.pop('allow_imported_null_motion',None)
            part=partition_asset(part,[{'name':name,role:bids}])[0][role]
            rs=mm.get(role,{})
            part.update(solver=rs.get('solver',asset['solver']),system_name=rs.get('system_name'))
            for field,link,order in [('materials','material','CONTACT'),('motions','motion','MOTION')]:
                used=list(dict.fromkeys(b[link] for b in part['bodies'].values() if b[link] is not None));ids=[p for p in rs.get(order,[]) if p in used]+[p for p in used if p not in rs.get(order,[])]
                part[field]={p:part[field][p] for p in ids}
            result[role]=part
        authority=result.get('collision',result.get('physics'))
        # Flags are named rows, not Body indices. Preserve source order,
        # follow renamed Bodies and omit rows whose source Body was deleted.
        flags=[];seen=set();source_names={}
        for b in bs:
            old=b.get('hk_v99_flag_source');now=asset['bodies'][node_id(b)]['name']
            if old:source_names.setdefault(old,[]).append(now)
        for f in mm.get('flags',[]):
            old=f['name']
            if old not in source_names:
                if old in mm.get('extra_flags',[]):flags.append(copy.deepcopy(f));seen.add(old)
                continue
            for now in source_names[old]:
                if now not in seen:flags.append(dict(f,name=now));seen.add(now)
        for b in bs:
            row=asset['bodies'][node_id(b)];now=row['name']
            if now not in seen and ('hk_v99_flag_source' not in b or 'hk_v99_body_flags' in b):
                fl=read(b,'hk_v99_body_flags',row['body_flags']);flags.append(dict(fl,name=now));seen.add(now)
        authority['body_flags_rows']=flags
        modules.append(result)
    if not modules:raise ValueError('No editable modules')
    return modules


def _plain(x):
    if hasattr(x,'to_dict'):return x.to_dict()
    if hasattr(x,'to_list'):return x.to_list()
    return x


def _snap(o):
    return (o,{k:_plain(o[k]) for k in o.keys()},o.parent,o.matrix_parent_inverse.copy(),o.matrix_basis.copy(),tuple(o.lock_location),tuple(o.lock_rotation),tuple(o.lock_scale),o.data)


def _restore(s):
    o,props,parent,inv,basis,loc,rot,scale,data=s
    for k in list(o.keys()):
        if k not in props:del o[k]
    for k,v in props.items():o[k]=v
    o.parent=parent;o.matrix_parent_inverse=inv;o.matrix_basis=basis
    o.lock_location=loc;o.lock_rotation=rot;o.lock_scale=scale
    if o.data!=data:o.data=data


def _drop(o,*keys):
    for k in keys:
        if k in o:del o[k]


def _canonical(asset,bid):
    """Resolve semantic shape/profile links, ignoring generated identifiers."""
    shapes=asset['shapes']
    def walk(x):
        if isinstance(x,dict):return {k:walk(shapes[v]) if k=='shape' and isinstance(v,str) and v in shapes else walk(v) for k,v in x.items()}
        if isinstance(x,(list,tuple)):return [walk(v) for v in x]
        return x
    b=copy.deepcopy(asset['bodies'][bid])
    for key,table in [('material','materials'),('motion','motions'),('drag','drag_profiles')]:
        if b.get(key) is not None:b[key]=asset[table][b[key]]
    return walk(b)


def _near(a,b,path=''):
    if isinstance(a,dict) and isinstance(b,dict):
        if set(a)!=set(b):raise ValueError('Conversion changed fields at '+path+': '+str(set(a)^set(b)))
        for k in a:_near(a[k],b[k],path+'/'+str(k))
    elif isinstance(a,(tuple,list)) and isinstance(b,(tuple,list)):
        if len(a)!=len(b):raise ValueError('Conversion changed length at '+path)
        for i,(x,y) in enumerate(zip(a,b)):_near(x,y,path+'/'+str(i))
    elif isinstance(a,(float,int)) and isinstance(b,(float,int)):
        if isinstance(a,int) and isinstance(b,int):ok=a==b
        else:ok=math.isclose(a,b,rel_tol=2e-6,abs_tol=2e-6)
        if not ok:raise ValueError('Conversion changed value at '+path+': '+str(a)+' != '+str(b))
    elif a!=b:raise ValueError('Conversion changed value at '+path)


def _source_layout(root,model,old):
    from .blender_rigid_import import KEY as OLD, values, string
    if OLD in root:return read(root,'hk_v35_module_layout'),read(root,OLD)
    # V34 direct rigid import: reconstruct the module role from decoded resource
    # inventory instead of assuming Collision and Physics are duplicates.
    layout=[];meta={}
    role_for={v:k for k,v in RESOURCE_NAMES.items()}
    for mod in inventory(model):
        name=mod['name'];m={'name':name};mm={};flags=[]
        for res in mod['resources']:
            if res['type']=='HKBodyFlagsData':
                ar=values(model,res['item'])['$.flags_']
                if ar:
                    for j in range(model['records'][ar]['count']):
                        v=values(model,ar,j);flags.append(dict(name=string(model,v['$.name']),**{k:v['$.'+k] for k in ('collisionFlags','normalMatKind','destroyedMatKind')}))
                continue
            role=role_for.get(res['name'])
            if not role or len(res['systems'])!=1:raise ValueError('Unsupported direct resource '+str(res['name']))
            sy=res['systems'][0];v=values(model,sy['item']);ids=[]
            for b in sy['bodies']:
                ob=next((o for o in top.descendants(root) if kind(o)=='BODY' and (read(o,'hk_editor_record',{}).get('item'),read(o,'hk_editor_record',{}).get('element'))==(sy['body_array'],b['element'])),None)
                if ob is None:raise ValueError('Missing direct Body')
                ids.append(ob[top.ID_KEY])
            m[role]=ids;mm[role]=dict(solver=old['solver'],system_name=string(model,v['$.name']),CONTACT=list(old['materials']),MOTION=list(old['motions']))
        mm['flags']=flags;layout.append(m);meta[name]=mm
    return layout,meta


def _surface_plan(root,model,nodes):
    native={};targets={};out=[]
    for b in nodes:
        r=read(b,'hk_editor_record',{})
        if kind(b)=='BODY':native[r.get('item'),r.get('element')]=b
        if kind(b)=='INSTANCE' and read(b,top.NODE_KEY,{}).get('surface'):targets[r.get('shape')]=b
    for ob in nodes:
        if not ob.get('wot_havok_surface_editor'):continue
        rid=ob.get('hk_v93_region_id');rows=read(ob,'hk_editor_section_owners',[])
        keys=list(dict.fromkeys(tuple(r['key'][:2]) for r in rows if r.get('key')))
        if rid is None or len(keys)!=1:raise ValueError('Convert shared Surface to independent Regions first: '+ob.name)
        owners={tuple(r['body'][:2]) for r in rows if r.get('body')}
        if len(owners)!=1 or any(not r.get('body') for r in rows):raise ValueError('Ambiguous Region owner: '+ob.name)
        b=native[next(iter(owners))];sid=read(b,'hk_editor_record')['shape'];target=b;key=keys[0]
        if sf.vals(model,sid).get('$.data')!=key[0]:
            hit=[(s,o) for s,o in targets.items() if sf.vals(model,s).get('$.data')==key[0]]
            if len(hit)!=1:raise ValueError('Ambiguous Region instance: '+ob.name)
            sid,target=hit[0]
        template=sf.source_spec(model,b,key,interior_mapped=bool(ob.get('hk_v37_interior_mapped')),shape_id=sid)
        template.update(read(ob,sf.KEY,{}).get(str(rid),{}))
        out.append((ob,int(rid),b,target,template,ob.get(sf.ID,'')+':'+str(rid)))
    return out


def convert(root,context):
    """Automatic after a successful rigid migration; also usable on an old .blend.
    Fails without altering the original tree if any supported semantic field
    cannot be mapped or the new graph fails validation.
    """
    if KEY in root:return {'already_editable':True}
    if root.get('wot_havok_procedural_no_source'):raise ValueError('Already a Fresh project')
    if top.ROOT_KEY not in root:raise ValueError('Native source did not pass semantic migration')
    from ..havok_axis import KEY as AXIS,VERSION as AXIS_VERSION
    if root.get(AXIS)!=AXIS_VERSION:raise ValueError('Reimport using current Havok axes before conversion')
    import bpy
    from .. import havok_editor_ui as ui,havok_module_editor as modui,havok_profile_ui as profiles
    from ..havok_region_editor import attr
    from ..havok_shape_options import KEY as OPTS
    from ..havok_collision_overrides import BODY_KEY
    from .blender_data import NATIVE_KEY
    context.view_layer.update();deps=context.evaluated_depsgraph_get();nodes=top.descendants(root)
    model=load_native(root);fracture_plans={};fracture_meta={}
    if root.get('hk_v37_rigid_resources_destruction'):
        old,fracture_plans,fracture_meta=fx.source_plan(root,model,deps)
    else:
        if any(kind(o)=='PIECE' for o in nodes):raise ValueError('Incomplete native destruction migration')
        old=sf.build_asset(root,deps,model=model)
    piece_objects={(read(o,'hk_editor_record',{}).get('item'),read(o,'hk_editor_record',{}).get('element')):o for o in nodes if kind(o)=='PIECE'}
    layout,meta=_source_layout(root,model,old);surfaces=_surface_plan(root,model,nodes)
    old_bodies={o[top.ID_KEY]:o for o in nodes if kind(o)=='BODY'}
    if set(old_bodies)!=set(old['bodies']):raise ValueError('Incomplete Body semantic mapping')
    rolemap={bid:(m['name'],role) for m in layout for role in ROLE_ORDER if role in m for bid in m[role]}
    roleorder={bid:i for m in layout for role in ROLE_ORDER if role in m for i,bid in enumerate(m[role])}
    if set(rolemap)!=set(old_bodies):raise ValueError('Incomplete resource role mapping')
    modmap={o.get('hk_module_source_name',o.get('hk_module_name')):o for o in root.children if kind(o)=='MODULE'}
    if set(modmap)!=set(meta):raise ValueError('Incomplete live Module mapping')
    # Read the current profile catalogue, including full native semantic fields.
    view=collect(root,model,resolve_region_contacts=True);catalog=profiles.load(root);oldlinks=profiles.assignments(root)
    ids={p:'EDIT_'+uid() for p,r in catalog.items() if not r.get('deleted')}
    full={ids[p]:copy.deepcopy(old['fracture_materials'][p]) if p in old.get('fracture_materials',{}) else compiler_profile(view,p,model=model) for p in ids}
    # Body motion switches can introduce a compiler default not in the UI table.
    for field in ('materials','motions','fracture_materials'):
        for p,row in old.get(field,{}).items():
            if p not in ids:ids[p]='EDIT_'+uid();full[ids[p]]=copy.deepcopy(row)
    rows={};number=max((p['number'] for p in catalog.values()),default=-1)+1
    for p,new in ids.items():
        if p in catalog:
            r=copy.deepcopy(catalog[p]);r['values']=dict(view['profiles'][p]['values']);_ = r.pop('item',None);_ = r.pop('element',None);r.pop('native_name',None);r.pop('base',None)
        else:
            typ='MOTION' if p in old['motions'] else 'DESTRUCTION' if p in old.get('fracture_materials',{}) else 'CONTACT';r=dict(kind=typ,number=number,label_index=number,name=typ.title(),values={k[2:]:v for k,v in full[new].items() if k.startswith('$.') and isinstance(v,(int,float)) and k[2:] in profiles.native.DEFAULTS[typ]});number+=1
        rows[new]=r
    saved=[_snap(o) for o in [root]+nodes];made_mesh=[];old_mesh=[];body_ids={};links={};regions={};newmeta={}
    try:
        for o in nodes:
            if kind(o) not in ('BODY','CONVEX','INSTANCE','COMPOUND_GROUP','REGION_MESH','MODULE','PIECE','SURFACE_GROUP') and not o.get('wot_havok_surface_editor'):continue
            o['hk_author_uuid']=uid();o[fx.ORIGIN]=node_id(o);o['hk_author_draft']=True;o['hk_profile_object_uuid']=uid()
            if top.ID_KEY in o and kind(o)!='BODY':o[top.ID_KEY]=node_id(o)
            o.lock_location=(False,)*3;o.lock_rotation=(False,)*3;o.lock_scale=(kind(o) in ('BODY','MODULE'),)*3
            if kind(o)=='MODULE':o.lock_location=(True,)*3;o.lock_rotation=(True,)*3
            rec=read(o,'hk_editor_record',{})
            if kind(o)=='BODY':
                oldid=o[top.ID_KEY];body_ids[oldid]=node_id(o);o[top.ID_KEY]=node_id(o);row=copy.deepcopy(old['bodies'][oldid]);src,role=rolemap[oldid]
                if ancestor(o,'MODULE')!=modmap[src]:raise ValueError('Body is not in its source Module: '+o.name)
                o[ROLES]=dump([role]);o['hk_v99_role_order']=roleorder[oldid];o['hk_v99_flag_source']=row['name'];flags=[f for f in meta[src].get('flags',[]) if f['name']==row['name']]
                if flags:o['hk_v99_body_flags']=dump({k:flags[0][k] for k in ('collisionFlags','normalMatKind','destroyedMatKind')})
                o['hk_author_label']=row['name'];o['hk_author_body_mode']='RIGID';o['hk_v59_explicit_motion']=True;o['hk_editor_can_move']=True
                stored=copy.deepcopy(row);stored.pop('shape',None)
                for k in ('material','motion'):
                    if stored.get(k) is not None:stored[k]=ids[stored[k]]
                if stored.get('drag'):stored['drag']='semantic'
                o[BODY]=dump(stored);o[BODY_KEY]=dump({k:row[k] for k in ('collisionCntrl','collisionLookAheadDistance') if k in row})
                if row.get('drag'):o['hk_v99_drag_profile']=dump(old['drag_profiles'][row['drag']])
                for typ,k in [('CONTACT','material'),('MOTION','motion')]:
                    links[profiles.selection_key(o,typ)]=ids[row[k]] if row.get(k) is not None else 'NONE'
                rec.update(name=row['name'],item=-1,element=-1,shape=0,motion_type=row['motionType'],motion_switchable=True);rec.pop('material',None);rec.pop('motion',None)
                rec.setdefault('values',{}).update(mass=row['mass'],motionType=row['motionType'])
                _drop(o,'hk_editor_surface_refs','hk_v61_motion_edit')
            elif kind(o)=='CONVEX':
                t=read(o,top.NODE_KEY,{})
                # Keep imported shape options in the same existing Fresh widgets.
                if t.get('kind') in ('Convex','Triangle','Box','Sphere','Cylinder'):
                    o[OPTS]=dump({k:t[k] for k in ('density','convex_radius','max_penetration') if k in t})
                rec.update(item=-1,element=-1,shape=0)
                o['hk_author_label']=str(o.get('hk_author_label') or rec.get('name') or o.name)
                o['hk_fresh_bone_index']=-2
            elif kind(o) in ('INSTANCE','COMPOUND_GROUP'):
                rec.update(item=-1,element=-1,shape=0)
            if rec:o['hk_editor_record']=dump(rec)
            _drop(o,'hk_editor_transform','hk_v39_section_shape')
        fracture_remaps={}
        for oldid,plan in fracture_plans.items():
            fracture_remaps[oldid]=fx.install(root,old_bodies[oldid],plan,piece_objects,ids,profiles,links)
        for ob in piece_objects.values():
            rec=read(ob,'hk_editor_record',{});rec.update(item=-1,element=-1,shape=0);rec.pop('destruction_material',None);put= dump(rec);ob['hk_editor_record']=put
        # Regions become independent objects with explicit current parent and
        # logical owner; old compressed section/item IDs are no longer needed.
        next_region=max([100000,*[r+1 for _,r,*_ in surfaces]])
        for ob,rid,b,target,template,order in surfaces:
            source_rid=rid
            if str(rid) in regions:
                rid=next_region;next_region+=1
                ob['hk_v93_region_id']=rid
                for prefix in ('hk_pro_surface_mass_','hk_fresh_surface_bonename_'):
                    if prefix+str(source_rid) in ob:ob[prefix+str(rid)]=ob[prefix+str(source_rid)]
                opt=read(ob,'hk_collision_region_penetration',{})
                if str(source_rid) in opt:opt[str(rid)]=opt[str(source_rid)];ob['hk_collision_region_penetration']=dump(opt)
            previous_uuid=next((s[1].get('hk_profile_object_uuid') for s in saved if s[0]==ob),None)
            if previous_uuid:
                p=oldlinks.get('CONTACT:EDITOR:%s:%d'%(previous_uuid,source_rid),'NONE')
                if p in ids:links[profiles.selection_key(ob,'CONTACT',rid)]=ids[p]
            world=ob.matrix_world.copy();ob.parent=target;ob.matrix_world=world
            ob[SURFACE]=dump(template);ob[ORDER]=order;ob['hk_author_label']=str(ob.get('hk_author_label') or ob.name)
            regions[str(rid)]=dict(name=ob['hk_author_label'],owner=node_id(b),group='')
            for key,value in [('hk_fresh_surface_bone_%d'%rid,-2),('hk_pro_surface_mass_%d'%rid,0.)]:
                if key.startswith('hk_fresh_surface_bone_') or key not in ob:ob[key]=value
            old_mesh.append(ob.data);ob.data=ob.data.copy();made_mesh.append(ob.data);ob.data.materials.clear()
            attr(ob.data,'hk_shape_region',[rid]*len(ob.data.polygons))
            attr(ob.data,'hk_normal_section',[0]*len(ob.data.polygons));attr(ob.data,'hk_normal_face_id',[0]*len(ob.data.polygons));ob.data.update()
            _drop(ob,'hk_editor_section_owners','hk_region_contact_map','hk_region_names','wot_havok_normal_meta_text',sf.KEY,sf.ID,'hk_v37_interior_mapped')
        for name,m in modmap.items():
            mid=uid();m['hk_v99_module_id']=mid;mm=copy.deepcopy(meta[name]);body_names={old['bodies'][bid]['name'] for bid,(n,_) in rolemap.items() if n==name}
            mm['extra_flags']=[f['name'] for f in mm.get('flags',[]) if f['name'] not in body_names]
            for role in ROLE_ORDER:
                if role in mm:
                    for typ in ('CONTACT','MOTION'):mm[role][typ]=[ids[p] for p in mm[role].get(typ,[]) if p in ids]
            if name in fracture_meta:
                fm=copy.deepcopy(fracture_meta[name]);fm['materials']=[ids[p] for p in fm.get('materials',[])];mm['fracture']=fm
            newmeta[mid]=mm
        cfg=read(root,top.ROOT_KEY);cfg['materials']={};cfg['motions']={}
        root[KEY]=dump(dict(version=1,settings=cfg,profiles=full,modules=newmeta))
        root['hk_profiles_v43']=dump(rows);root['hk_profile_links_v43']=dump(links);root['hk_author_regions']=dump(regions)
        for p in rows.values():
            if profiles.name_key(p) not in root:root[profiles.name_key(p)]=p['name']
            for k,v in p['values'].items():
                if profiles.field_key(p,k) not in root:profiles.set_field(root,p,k,v)
        root['hk_author_next_region']=max([100000,*[int(r)+1 for r in regions]])
        root['wot_havok_procedural_no_source']=True
        # The reflected snapshot remains available as provenance/backup only;
        # no compiled or edited input looks at it after this transaction.
        if NATIVE_KEY in root:root['hk_v99_source_reflection_backup']=root[NATIVE_KEY]
        _drop(root,top.ROOT_KEY,NATIVE_KEY,'hk_v37_rigid_resources','hk_v35_module_layout','hk_v35_resource_layout','hk_profile_catalog_error','hk_v37_rigid_resources_destruction','hk_v40_destruction_plan')
        root['hk_v100_import_validation']=True
        context.view_layer.update();deps=context.evaluated_depsgraph_get();new=build_asset(root,deps)
        for oldid,newid in body_ids.items():
            _near(_canonical(old,oldid),_canonical(new,newid),'Body '+old['bodies'][oldid]['name'])
        modules=build_modules(root,new)
        if fracture_plans:fx.validate_conversion(fracture_plans,fracture_remaps,body_ids,modules,ids)
        _drop(root,'hk_v100_import_validation')
        for m in modules:
            src=next(n for n,o in modmap.items() if o.get('hk_module_name')==m['name']);mm=meta[src]
            initial=next(x for x in layout if x['name']==src)
            if set(m)-{'name'}!=set(initial)-{'name'}:raise ValueError('Resource roles changed during conversion: '+src)
            for role in set(m)-{'name'}:
                if list(m[role]['bodies'])!=[body_ids[x] for x in initial[role]]:raise ValueError('Body order changed during conversion: '+src+'/'+role)
            _near(mm.get('flags',[]),m.get('collision',m.get('physics'))['body_flags_rows'],'Module flags '+src)
        raw,report=compile_modules(modules)
        from . import WoT_Havok_Serializer_V1 as ser
        decoded=ser.decode(raw)
        if ser.audit(decoded)[2]:raise ValueError('Editable compiler readback has unresolved native data')
        # Compare the original semantic graph first (including native quad
        # representation). Then materialize mixed quads as editable triangles
        # and validate a second real compile before committing the import.
        from ..havok_region_editor import materialize_mixed_interiors,finish_mixed_import
        split_rows=[(ob,materialize_mixed_interiors(ob)) for ob,*_ in surfaces]
        split_count=sum(n for _,n in split_rows)
        if split_count:
            context.view_layer.update()
            raw,report=compile_modules(build_modules(root,build_asset(root,context.evaluated_depsgraph_get())))
            if ser.audit(ser.decode(raw))[2]:raise ValueError('Editable triangle readback has unresolved native data')
            for ob,n in split_rows:
                if n:finish_mixed_import(ob)
            print('[Havok V101] Materialized mixed interior faces:',split_count)
        root['hk_v34_migration_status']='V101 semantic import: comparison + compile + readback PASS'
        root['hk_v99_validation']='PASS';print('[Havok V100] Import:',root.name,len(body_ids),'Bodies',len(surfaces),'Regions')
        return report
    except BaseException:
        for s in saved:_restore(s)
        context.view_layer.update()
        for mesh in made_mesh:
            if mesh.users==0:bpy.data.meshes.remove(mesh)
        raise
    finally:
        # Old mesh datablocks have no scene object after commit; do not remove
        # data still shared by another object/project.
        if KEY in root:
            for mesh in {m.as_pointer():m for m in old_mesh}.values():
                if mesh.users==0:bpy.data.meshes.remove(mesh)


def repair_identities(root):
    """Blender Shift+D/Alt+D copies ID properties. Repair only this imported
    editable project, including region profile selectors and live ownership.
    """
    from .. import havok_profile_ui as profiles
    from ..havok_region_editor import attr
    nodes=top.descendants(root);seen=set();pseen=set();rseen=set();rows={};links=profiles.assignments(root)
    next_r=max([100000,int(root.get('hk_author_next_region',100000)),*[int(o['hk_v93_region_id'])+1 for o in nodes if o.get('hk_v93_region_id') is not None]])
    ordered=sorted(nodes,key=lambda o:(0 if kind(o)=='BODY' else 1,o.name))
    for o in ordered:
        if kind(o) not in ('BODY','CONVEX','INSTANCE','COMPOUND_GROUP','REGION_MESH','MODULE','PIECE','SURFACE_GROUP') and not o.get('wot_havok_surface_editor'):continue
        k=node_id(o);duplicate=bool(k and k in seen)
        if not k or duplicate:k=uid();o['hk_author_uuid']=k
        if top.ID_KEY in o:o[top.ID_KEY]=k
        if duplicate and 'hk_fresh_bone_index' in o and int(o['hk_fresh_bone_index'])>=0:o['hk_fresh_bone_index']=-1
        if duplicate and kind(o)=='BODY':
            o['hk_author_label']=o.name;_drop(o,'hk_v99_role_order')
        seen.add(k)
        prev=o.get('hk_profile_object_uuid');p=prev
        if not p or p in pseen:p=uid();o['hk_profile_object_uuid']=p
        pseen.add(p)
        oldrid=o.get('hk_v93_region_id');rid=oldrid
        if oldrid is not None:
            oldrid=int(oldrid);rid=oldrid
            if rid in rseen:
                rid=next_r;next_r+=1;o['hk_v93_region_id']=rid
                if o.data.users>1:o.data=o.data.copy()
                attr(o.data,'hk_shape_region',[rid]*len(o.data.polygons))
                for prefix in ('hk_fresh_surface_bone_','hk_fresh_surface_bonename_','hk_pro_surface_mass_'):
                    if prefix+str(oldrid) in o:o[prefix+str(rid)]=o[prefix+str(oldrid)]
                opts=read(o,'hk_collision_region_penetration',{})
                if str(oldrid) in opts:opts[str(rid)]=opts[str(oldrid)];o['hk_collision_region_penetration']=dump(opts)
            rseen.add(rid);b=ancestor(o,'BODY');rows[str(rid)]=dict(name=str(o.get('hk_author_label') or o.name),owner=node_id(b) if b is not None else '',group='')
        if prev and (prev!=p or rid!=oldrid):
            for typ in ('CONTACT','MOTION','DESTRUCTION'):
                oldkey='%s:EDITOR:%s:%d'%(typ,prev,oldrid if oldrid is not None else -1);newkey='%s:EDITOR:%s:%d'%(typ,p,rid if rid is not None else -1)
                if oldkey in links:links[newkey]=links[oldkey]
    fx.repair_connections(root)
    # Do not leave stale ownership from deleted objects or a previous parent.
    root['hk_author_regions']=dump(rows);root['hk_author_next_region']=next_r;root['hk_profile_links_v43']=dump(links)


def export(root,context,path):
    repair_identities(root);context.view_layer.update()
    a=build_asset(root,context.evaluated_depsgraph_get());modules=build_modules(root,a)
    raw,report=compile_modules(modules);write_atomic(path,raw)
    report['export_engine']='V100 scene compiler (no source reflection)';return report
