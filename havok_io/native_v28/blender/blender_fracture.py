"""V32 opt-in live destruction tree. Draft Body / PIECE / CONVEX only.
No UI hooks. No source native graph fallback. Explicit semantic world, owner,
material and static-shape settings. Group geometry is built from descendants.
Only unrounded solid convex leaf contacts, between sibling leaves. No mesh
bone/debris migration, imported destruction, or cross-group contact inference.
"""
import json, uuid, math, copy
from itertools import combinations
import numpy as np
from . import blender_topology as top
from .blender_mesh_input import extract_objects
from .blender_data import NATIVE_KEY, write_atomic
from .blender_import_model import compiler_profile
from .havok_io.havok_contact_geometry import planar_contact
from .havok_io.havok_fracture_compiler import rotation_matrix

ROOT='hk_v32_fracture_settings'; OWNER='hk_v32_owner'; PIECE='hk_v32_piece'

def _store(ob,key,value):ob[key]=json.dumps(value,allow_nan=False)
def configure(root, *, world, materials, half_width, connection_flags, user_data=0):
    if not math.isfinite(half_width) or half_width<=0:raise ValueError('Positive band half width required')
    if type(connection_flags)!=int or not 0<=connection_flags<=65535 or type(user_data)!=int or not 0<=user_data<=0xffffffff:raise ValueError('Invalid Connection flags/user data')
    if not isinstance(materials,dict) or not materials:raise ValueError('Explicit fracture material profiles required')
    _store(root,ROOT,dict(world=world,materials=materials,half_width=half_width,connection_flags=connection_flags,user_data=user_data))

def configure_owner(body, *, native_uuid, name, flags, user_data=0):
    if body.get('hk_editor_kind')!='BODY':raise ValueError('Expected Body')
    if len(native_uuid)!=4 or any(type(v)!=int or not 0<=v<2**32 for v in native_uuid):raise ValueError('Invalid owner UUID')
    _store(body,OWNER,dict(uuid=list(native_uuid),name=name,flags=flags,userData=user_data,controller=0))

def configure_piece(ob, *, material, static_shape, user_data=0, lod_mask=0, translation_w=0.5, group_compound=None):
    if ob.get('hk_editor_kind')!='PIECE':raise ValueError('Expected Piece')
    if set(static_shape)!={'shape_type','flags','shape_tag','user_data'}:raise ValueError('Explicit StaticShape fields required')
    spec=dict(material=material,static_shape=static_shape,userData=user_data,lodMask=lod_mask,translationW=translation_w)
    if group_compound is not None:
        if set(group_compound)-{'mass_policy','dynamic','mutable','user_data'}:raise ValueError('Unsupported group Compound settings')
        spec['group_compound']=group_compound
    _store(ob,PIECE,spec)
    if not ob.get(top.ID_KEY):ob[top.ID_KEY]=uuid.uuid4().hex

def live_imported_material(view, piece_record):
    """Bridge existing V29 profile selector; not a full imported scene exporter."""
    key=('PIECE',piece_record['item'],piece_record['element']);pid=view['nodes'][key]['links']['DESTRUCTION']
    if pid is None:return None,None
    return pid,compiler_profile(view,pid)

def build_asset(root,depsgraph,*,include_surfaces=False,include_bones=False):
    if NATIVE_KEY in root or any(not o.get('hk_author_draft') for o in top.descendants(root) if o.get('hk_editor_kind') in ('BODY','PIECE','CONVEX')):
        raise ValueError('V32 destruction path is draft-only; imported ownership/resources need explicit migration')
    cfg=json.loads(root[ROOT]);owners={};uuids=set();discovery={}
    materials=cfg['materials'];half=cfg['half_width'];tol=2*half
    meshes=[]
    def adapter(body,bid,bodyspec,bodyframe,asset,used,seen,view):
        if OWNER not in body:raise ValueError('Missing explicit destruction owner settings')
        owner=json.loads(body[OWNER]);uid=tuple(owner['uuid'])
        if uid in uuids:raise ValueError('Duplicate destruction owner UUID')
        uuids.add(uid);parts=[];leafs=[]
        def mark(o):
            if o.get('wot_havok_import_group')!=root.get('wot_havok_import_group'):raise ValueError('Foreign fracture node')
            k=o.get(top.ID_KEY)
            if not isinstance(k,str) or not k or k in seen:raise ValueError('Missing or duplicate fracture node identity')
            seen.add(k);used.add(o.as_pointer());return k
        def transformed_instance(sid,r,t,newid):
            # 159-reference corpus has only 64 (identity) and 66 (translation).
            # Bake rotations into fresh shape geometry rather than guessing flags.
            if not np.allclose(r,np.eye(3),atol=1e-8,rtol=0):
                def bake(src,dst):
                    s=copy.deepcopy(asset['shapes'][src])
                    if s['kind']=='Convex':s['vertices']=(np.asarray(s['vertices'])@r.T).tolist()
                    elif s['kind']=='Compound':
                        s['instances']=[transformed_instance(c['shape'],r,np.asarray(c.get('translation',[0,0,0]))@r.T,dst+':'+str(i)) for i,c in enumerate(s['instances'])]
                    else:raise ValueError('Unsupported rotated fracture geometry')
                    asset['shapes'][dst]=s
                bake(sid,newid);sid=newid
            if np.allclose(t,0,atol=1e-8,rtol=0):return dict(shape=sid)
            return dict(shape=sid,translation=np.asarray(t).tolist(),flags=66)
        def instance(child,parent):
            r=rotation_matrix(parent['rotation']);q=rotation_matrix(child['rotation']);t=r.T@(np.asarray(child['translation'])-parent['translation'])
            return transformed_instance(child['shape'],r.T@q,t,'baked:'+parent['id']+':'+child['id'])
        def walk(ob,parent):
            pid=mark(ob)
            if PIECE not in ob:raise ValueError('Missing explicit Piece settings')
            if ob.mode!='OBJECT':raise ValueError('Piece must be in Object Mode')
            p=json.loads(ob[PIECE]);group=p.pop('group_compound',None);mat=p['material']
            if mat is not None and mat not in materials:raise ValueError('Unknown fracture material')
            frame=ob.evaluated_get(depsgraph).matrix_world;pos,rot=top._rigid(top._matrix(bodyframe.inverted()@frame));sid='piece:'+pid
            p.update(id=pid,parent=parent,shape=sid,rotation=rot,translation=pos);parts.append(p)
            ch=list(ob.children);pieces=[o for o in ch if o.get('hk_editor_kind')=='PIECE']
            if pieces:
                if len(pieces)!=len(ch) or group is None:raise ValueError('Fracture group requires only Piece children and explicit Compound settings')
                children=[walk(o,pid) for o in pieces]
                asset['shapes'][sid]=dict(kind='Compound',instances=[instance(c,p) for c in children],**group)
            else:
                if group is not None or len(ch)!=1 or ch[0].get('hk_editor_kind')!='CONVEX':raise ValueError('Fracture leaf requires exactly one Convex mesh')
                obmesh=ch[0];mark(obmesh)
                if obmesh.type!='MESH' or obmesh.mode!='OBJECT' or obmesh.children:raise ValueError('Fracture Convex must be a leaf mesh in Object Mode')
                s=json.loads(obmesh[top.NODE_KEY]);allowed={'kind','mode','density','max_penetration','convex_radius','flags','user_data'}
                if set(s)-allowed or s.get('kind')!='Convex' or s.get('mode','solid')!='solid' or s.get('convex_radius',0) or 'max_penetration' not in s:raise ValueError('Fracture leaf requires unrounded solid Convex template')
                if mat is None:raise ValueError('Fracture leaf requires material')
                rho=materials[mat]['$.density']
                if not math.isfinite(rho) or rho<=0:raise ValueError('Positive fracture density required')
                s['density']=rho # explicit V32 policy: fracture material drives mass
                g=extract_objects([obmesh],frame,depsgraph,tag_for_polygon=lambda *_:65535,interior_for_triangle=lambda *_:0)
                s['vertices']=g['vertices'];asset['shapes'][sid]=s
                from scipy.spatial import ConvexHull, QhullError
                try:ConvexHull(np.asarray(s['vertices'],float))
                except (ValueError,QhullError) as e:raise ValueError('Invalid solid fracture geometry') from e
                pts=np.asarray(s['vertices'])@rotation_matrix(rot).T+pos
                leafs.append((p,pts))
            return p
        p=walk(next(c for c in body.children if c.get('hk_editor_kind')=='PIECE'),None)
        connections=[];candidates=0;separated=0;no_face=0;cross_group=0
        for (pa,a),(pb,b) in combinations(leafs,2):
            if pa['parent']!=pb['parent']:cross_group+=1;continue
            if np.any(a.max(axis=0)+tol<b.min(axis=0)) or np.any(b.max(axis=0)+tol<a.min(axis=0)):separated+=1;continue
            candidates+=1
            contact=planar_contact(a,b,distance_tolerance=tol)
            if contact is None:no_face+=1;continue
            connections.append(dict(pieces=[pa['id'],pb['id']],auto_contact=True,distance_tolerance=tol,auto_physics=dict(half_width=half,flags=cfg['connection_flags'],user_data=cfg['user_data'])))
        if include_bones:
            # One dense palette per destruction owner, as in the existing editor.
            from .blender_bones import palette
            slots=palette(body,parts,p['id'])
            if slots:meshes.append([(bid,pid) for pid in slots])
        owner.update(body=bid,parts=parts,connections=connections);owners[bid]=owner
        discovery[bid]=dict(leaves=len(leafs),parts=len(parts),candidates=candidates,separated=separated,no_planar_face=no_face,cross_group_excluded=cross_group,connections=len(connections))
        # Root Piece is in its own rigid frame; preserve its offset relative to Body.
        # No duplicate separate body preview geometry. Mass follows leaf tree exactly once.
        if np.allclose(p['translation'],[0,0,0],atol=1e-8,rtol=0) and np.allclose(rotation_matrix(p['rotation']),np.eye(3),atol=1e-8,rtol=0):
            return [dict(shape=p['shape'],shapeTag=65535,destructionTag=65535)]
        sid='body-fracture:'+bid;asset['shapes'][sid]=dict(kind='Compound',mass_policy='sum_nonoverlapping',instances=[transformed_instance(p['shape'],rotation_matrix(p['rotation']),p['translation'],'baked-body:'+bid)]);return [dict(shape=sid,shapeTag=65535,destructionTag=65535)]
    from .blender_surface import surface_adapter
    a=top.build_asset(root,depsgraph,fracture_adapter=adapter,surface_adapter=surface_adapter if include_surfaces else None)
    if not owners:raise ValueError('No fracture owners')
    for o in top.descendants(root):
        if OWNER in o and o.get(top.ID_KEY) not in owners:raise ValueError('Destruction owner has no root Piece')
    a['destruction']=dict(world=cfg['world'],materials=materials,owners=owners)
    if meshes:a['destruction']['meshes']=meshes
    a['allow_experimental_auto_connection']=True
    return a,discovery

def compile_tree(root,depsgraph):
    from .native_asset_compiler import compile_asset
    a,discovery=build_asset(root,depsgraph);raw,report=compile_asset(a);report['contact_discovery']=discovery;return raw,report

def export_tree(root,depsgraph,path):
    raw,report=compile_tree(root,depsgraph);write_atomic(path,raw);return report
