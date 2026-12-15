# SPDX-License-Identifier: MIT
"""Blender-side Fresh TAG0 exporter for N-panel procedurally authored parts.

Source-backed Normal/Pro importers keep their existing code paths unchanged.
No game file scanning, file template prompt, or automatic visual/processed export.
"""
import hashlib
import json
import math
import os
import re
import tempfile
import struct
from xml.etree import ElementTree as ET
from pathlib import Path

from .havok_fresh_graph import build_fresh
from .havok_fresh_static import build_static
from .havok_fresh_profile_bridge import resolved as selected_profile


def _record(ob):
    try:return json.loads(ob.get('hk_editor_record','{}'))
    except (TypeError,ValueError):return {}


def _index_from_record(ob):
    """Read the imported piece binding as a suggestion, not a source dependency."""
    bindings=_record(ob).get('bindings') or []
    ids={int(b['drivenBoneIndex']) for b in bindings if b.get('drivenBoneIndex') is not None}
    return next(iter(ids)) if len(ids)==1 else None


def _hk_safe_tree(root):
    from . import havok_editor_ui as _editor
    return _editor.hk_safe_descendants(root)


def _resolve_body(root, body_override=None):
    from . import havok_editor_ui as ui
    bodies=[o for o in _hk_safe_tree(root) if o.get('hk_editor_kind')=='BODY']
    if body_override is not None:
        if body_override not in bodies or ui.motion_type(body_override)!=2:
            raise ValueError('Multi TAG0 Body override must be a Dynamic Body under Havok root')
        return body_override
    # A multi-variant scene can contain several independent dynamic roots.
    # Do not silently export just the active one and discard the rest.
    dynamic=[o for o in bodies if ui.motion_type(o)==2]
    if len(dynamic)>1:raise ValueError('Fresh TAG0 currently supports one dynamic destruction root; this import contains %d. Multi-resource export is not implemented.'%len(dynamic))
    # ARES ACTIVE AUXILIARY: verified destruction PhysicsSystemData graft
    if str(root.get('hk_fresh_auxiliary_mode', '')).upper() == 'ACTIVE':
        if len(dynamic) != 1:
            raise ValueError('ACTIVE auxiliary needs exactly one Dynamic destruction Body')
        extras = [o for o in bodies if o is not dynamic[0]]
        if len(extras) != 1 or not extras[0].get('hk_fresh_auxiliary_body'):
            raise ValueError('ACTIVE auxiliary needs exactly one additional explicitly tagged helper Body')
        if ui.motion_type(extras[0]) not in (0, 1):
            raise ValueError('ACTIVE auxiliary Body must be Static or Keyframed')
        return dynamic[0]
    chosen=[o for o in bodies if o.get('hk_game_active_body')]
    if len(chosen)>1:raise ValueError('Multiple active Bodies; select just one Body')
    if chosen:body=chosen[0]
    elif len(bodies)==1:body=bodies[0]
    elif bodies:raise ValueError('Select one active Dynamic Body in the N-panel before rebuilding TAG0')
    else:return None
    if ui.motion_type(body) not in (0,2):
        raise ValueError('Fresh TAG0 currently supports Static (0) or Dynamic (2) Bodies only')
    if ui.motion_type(body)==0 and len(bodies)!=1:
        raise ValueError('Static TAG0 cannot silently drop additional Bodies. Use a single-Body scene; multi-Body export is not yet supported.')
    return body


def _owner_body(ob):
    parent=ob
    while parent is not None:
        if parent.get('hk_editor_kind')=='BODY':return parent
        parent=parent.parent
    return None


def _owner_piece(ob):
    parent=ob.parent
    while parent is not None:
        if parent.get('hk_editor_kind')=='PIECE':return parent
        if parent.get('hk_editor_kind')=='BODY':break
        parent=parent.parent
    return None


def _points(root,ob,vertex_ids):
    from .havok_editor_transforms import BASIS
    if ob.mode=='EDIT':ob.update_from_editmode()
    root_inv=root.matrix_world.inverted()
    orient=BASIS.inverted().to_3x3()
    local=root_inv @ ob.matrix_world
    return [tuple(float(x) for x in (orient @ (local @ ob.data.vertices[i].co))) for i in vertex_ids]


def _convex_groups(root,body,*,point_reader=None):
    """Use authored Parts or imported leaf fracture Pieces, never double-count
    duplicate preview hulls under the compound Body and its children.
    """
    candidates=[o for o in _hk_safe_tree(root) if o.type=='MESH' and o.get('hk_editor_kind')=='CONVEX'
                and (_owner_body(o)==body if body else _owner_body(o) is None)]
    # Imported graphs often have one compound preview AND one hull per fracture
    # piece. In a full rebuild the fracture piece is canonical, not both.
    leaves=[]
    for ob in candidates:
        pc=_owner_piece(ob)
        if pc is not None and not any(c.get('hk_editor_kind')=='PIECE' for c in pc.children):
            leaves.append(ob)
    if leaves:candidates=leaves
    if not candidates:
        candidates=[o for o in _hk_safe_tree(root) if o.type=='MESH' and
                    o.get('wot_havok_normal_mesh') and _owner_body(o)==body]
    groups={}
    for ob in candidates:
        owner=_owner_piece(ob) or ob
        groups.setdefault(owner,[]).append(ob)
    def sort_key(tup):
        owner=tup[0];r=_record(owner)
        if isinstance(r.get('element'),int) and r['element']>=0:
            return (0,int(r['element']),owner.name)
        hint=owner.get('hk_fresh_bone_index',_index_from_record(owner))
        return (1,int(hint) if hint is not None and int(hint)>=0 else 9999,owner.name)
    output=[]
    for owner,meshes in sorted(groups.items(),key=sort_key):
        point_list=[]
        for ob in meshes:
            point_list.extend(point_reader(ob) if point_reader is not None else _points(root,ob,range(len(ob.data.vertices))))
        if len(point_list)<4:
            raise ValueError('Part %s needs at least four geometry vertices'%owner.name)
        raw_index=owner.get('hk_fresh_bone_index',None)
        if raw_index is None and len(meshes)==1:raw_index=meshes[0].get('hk_fresh_bone_index')
        if raw_index is None:raw_index=_index_from_record(owner)
        output.append(dict(name=str(owner.get('hk_fresh_part_name') or owner.get('hk_author_label') or _record(owner).get('name') or owner.name),
                           points=point_list, bone_index=raw_index, bone_name=str(owner.get('hk_fresh_bone_name') or ''),source=owner.name,
                           profile_object=owner,profile_region=-1,shape_object=meshes[0] if len(meshes)==1 else None))
    return output



def _piece_hierarchy(root, body, leaves, *, point_reader=None):
    """Keep imported Blender PIECE parent chains in a new hierarchy graph.

    The import UI displays collision hulls for terminal Pieces; group Pieces
    may be EMPTY-only. For a missing group preview, use the convex envelope of
    all descendant leaf vertices rather than copying source TAG0 geometry.
    Root Piece (parentId=65535) represents native hierarchy root and is NOT a
    visual bone or extra collision leaf.
    """
    # Ordinary procedural meshes and flat authored Parts need no rewrite.
    by_owner={p['profile_object']:p for p in leaves}
    if not any(getattr(o,'get',lambda k,d=None:d)('hk_editor_kind')=='PIECE' for o in by_owner):
        return leaves,[]
    all_nodes=set(by_owner)
    implicit_roots=set()
    for obj in list(by_owner):
        ancestor=getattr(obj,'parent',None)
        while ancestor is not None and ancestor!=body:
            if ancestor.get('hk_editor_kind')!='PIECE':
                ancestor=ancestor.parent;continue
            rec=_record(ancestor)
            if rec.get('parent')==65535:
                implicit_roots.add(ancestor)
                break
            all_nodes.add(ancestor)
            ancestor=ancestor.parent
    # A root PIECE may have no explicit native parent metadata in a newly
    # authored scene. Only imported native root parentId=65535 is implicit.
    all_nodes-=implicit_roots
    if not all_nodes:return leaves,[]
    def parent_of(obj):
        node=obj.parent
        while node is not None and node!=body:
            if node in all_nodes:return node
            if node in implicit_roots:return None
            node=node.parent
        return None
    children={x:[] for x in all_nodes}
    roots=[]
    for node in all_nodes:
        parent=parent_of(node)
        (children[parent] if parent is not None else roots).append(node)
    def key(obj):
        rec=_record(obj)
        elem=rec.get('element')
        return (0,elem,obj.name) if type(elem)==int and elem>=0 else (1,obj.name)
    roots.sort(key=key)
    for group in children.values():group.sort(key=key)
    # If there are only terminal Pieces, preserve the established 7-part path
    # (no extra metadata or reorder is necessary).
    if not any(children[k] for k in all_nodes):
        return leaves,[]
    ordered=[];warnings=[];num={}
    def descend(node,parent_id):
        num[node]=len(ordered)+1
        own=by_owner.get(node)
        if own is None:
            # Explicit group-level convex geometry always wins; this permits
            # editing internal group hulls before the later UI redesign.
            group_meshes=[c for c in node.children if c.type=='MESH' and c.get('hk_editor_kind')=='CONVEX']
            if group_meshes:
                geom=[pt for ob in group_meshes for pt in (point_reader(ob) if point_reader is not None else _points(root,ob,range(len(ob.data.vertices))))]
                source=node.name+' [authored group convex]'
            else:
                geom=[]
                def gather(n):
                    for c in children[n]:
                        if c in by_owner:geom.extend(by_owner[c]['points'])
                        gather(c)
                gather(node)
                source=node.name+' [derived group convex]'
                warnings.append('Intermediate Piece '+node.name+': group convex rebuilt as hull of descendant leaf Parts')
            if len(geom)<4:raise ValueError('Intermediate Piece has no convex geometry: '+node.name)
            own=dict(name=str(node.get('hk_fresh_part_name') or node.get('hk_author_label') or _record(node).get('name') or node.name),
                     points=geom,bone_index=node.get('hk_fresh_bone_index',_index_from_record(node)),
                     bone_name=str(node.get('hk_fresh_bone_name') or ''),source=source,
                     profile_object=node,profile_region=-1)
        entry=dict(own);entry['parent']=parent_id;entry['intermediate']=bool(children[node])
        ordered.append(entry)
        for child in children[node]:descend(child,num[node])
    for node in roots:descend(node,0)
    missing=[obj.name for obj in by_owner if obj not in num]
    if missing:raise ValueError('Blender fracture Piece traversal missed: '+repr(missing))
    return ordered,warnings


def _surface_groups(root):
    """Every face region becomes a convex fracture Part. The nonconvex input
    triangles are deliberately convex-hulled by build_fresh; material tags are
    not yet individually serialized. This is independent from visual files.
    """
    output=[]
    meshes=sorted((o for o in _hk_safe_tree(root) if o.type=='MESH' and
                   o.get('wot_havok_surface_editor')),key=lambda x:x.name)
    for ob in meshes:
        if ob.mode=='EDIT':ob.update_from_editmode()
        attr=ob.data.attributes.get('hk_shape_region')
        if attr is not None and (attr.domain!='FACE' or attr.data_type!='INT'):
            raise ValueError('Unsupported Surface region format on '+ob.name)
        grouped={}
        for i,poly in enumerate(ob.data.polygons):
            region=int(attr.data[i].value) if attr is not None else 0
            if region<0:raise ValueError('Unresolved Surface region on '+ob.name)
            group=grouped.setdefault(region,set())
            group.update(poly.vertices)
        for region,vertices in sorted(grouped.items()):
            if len(vertices)<4:
                raise ValueError('Surface %s region %d has less than four vertices'%(ob.name,region))
            raw_index=ob.get('hk_fresh_surface_bone_%d'%region,None)
            output.append(dict(name=str(ob.get('hk_fresh_surface_name_%d'%region) or '%s_region_%d'%(ob.name,region)),
                               points=_points(root,ob,sorted(vertices)),bone_index=raw_index,
                               bone_name=str(ob.get('hk_fresh_surface_bonename_%d'%region,'') or ''),
                               source='%s:region:%d'%(ob.name,region),profile_object=ob,profile_region=region))
    return output


def _assign_bone_slots(parts, *, allow_unbound=False):
    """Allow reordering explicitly on Parts/Surface regions; no Body binding.
    TAG0 BoneInfos are dense 0..N-1. A visual is optional, not consulted.
    """
    if not allow_unbound and any(p.get('bone_index')==-2 for p in parts):raise ValueError('No Visual Binding is supported by the Pro native exporter only')
    visible=[p for p in parts if not (allow_unbound and p.get('bone_index')==-2)]
    explicit=[]
    for p in visible:
        b=p.get('bone_index')
        if b is not None and int(b)>=0:explicit.append(int(b))
    if len(set(explicit))!=len(explicit):
        raise ValueError('Two Parts/Surfaces have the same Bone Index: '+str(explicit))
    expected=set(range(len(visible)))
    if any(b not in expected for b in explicit):
        raise ValueError('Bone Index must be 0..%d (dense palette, visual NOT required)'%(len(visible)-1))
    free=iter(sorted(expected-set(explicit)))
    for p in visible:
        p['bone_index']=int(p['bone_index']) if p.get('bone_index') is not None and int(p['bone_index'])>=0 else next(free)
        if not p.get('bone_name'):p['bone_name']='b%d_BlendBone'%p['bone_index']
    if len({p['bone_name'] for p in visible})!=len(visible):
        raise ValueError('Bone names must be unique; assign distinct names on Parts or Surfaces')
    # Imported Havok pieces often share the same native name. New shapes have
    # unique deterministic names so their UUID and property ownership remain
    # distinct. No original native ITEM names/IDs are reused as an identifier.
    used=set()
    for i,part in enumerate(parts):
        original=str(part['name'])
        name=original
        if name in used:
            name='%s_part_%02d'%(original,i)
            while name in used:name+='X'
        part['name']=name
        used.add(name)
    return parts


def blender_spec(root, body_override=None, *, parts_override=None, native_authoring=False, point_reader=None, bone_policy=None):
    """Full rebuild from current Blender scene; imported source is never read.

    The Body contains mass/motion/graph; the Part (or Surface region) contains
    collision geometry and its independent drivenBoneIndex mapping.
    """
    from . import havok_editor_ui as ui
    from .havok_editor_transforms import BASIS
    body=_resolve_body(root,body_override)
    requested=str(root.get('hk_fresh_export_mode','AUTO')).upper()
    if body_override is not None and requested=='MULTI':requested='DESTRUCTIBLE'
    if requested not in ('AUTO','STATIC','DESTRUCTIBLE'):
        raise ValueError('hk_fresh_export_mode must be AUTO, STATIC, or DESTRUCTIBLE')
    native_motion=ui.motion_type(body) if body is not None else 2
    is_static=(native_motion==0 if requested=='AUTO' else requested=='STATIC')
    if is_static and body is not None and native_motion==2:
        raise ValueError('Static-only export requested for a Dynamic Body; change Body motion type first')
    if not is_static and body is not None and native_motion!=2:
        raise ValueError('Destructible export requires a Dynamic Body')
    mode=str(root.get('hk_fresh_geometry_mode','CONVEX')).upper()
    if mode not in ('CONVEX','SURFACES'):
        raise ValueError('Geometry Source must be CONVEX or SURFACES')
    if root.mode!='OBJECT':
        raise ValueError('Change to Object Mode before exporting Fresh TAG0')
    parts=parts_override if parts_override is not None else (_convex_groups(root,body,point_reader=point_reader) if mode=='CONVEX' else _surface_groups(root))
    hierarchy_warnings=[]
    if mode=='CONVEX' and not is_static:
        parts,hierarchy_warnings=_piece_hierarchy(root,body,parts,point_reader=point_reader)
    leaves=sum(1 for p in parts if not p.get('intermediate'))
    if native_authoring:
        if not 1<=leaves<=len(parts)<=65534:raise ValueError('Fracture hierarchy exceeds uint16 piece index capacity')
    elif not 1<=len(parts)<=48 or not 1<=leaves<=16:
        raise ValueError('%s selected %d fracture nodes, %d physical leaves; supports 1..48 nodes, 1..16 leaves'%(mode,len(parts),leaves))
    if bone_policy is not None:bone_policy(parts)
    _assign_bone_slots(parts,allow_unbound=native_authoring)
    if body is not None:
        values=ui.record(body).get('values',{})
        from .havok_body_mass_input import body_mass
        # Native Fracture mass is a sum of physical leaves; no Body mass is read.
        mass=1.0 if native_authoring and not is_static else body_mass(body)
        graph_mode=str(body.get('hk_author_graph_mode','AUTO')).upper()
        if graph_mode not in ('AUTO','CUSTOM','PRESERVE'):
            raise ValueError('Unknown fracture graph setting '+graph_mode)
        # PRESERVE means use the previous N-panel links if the user supplies
        # them as editable IDs. It never reuses original native ITEM references.
        edges=None
        if graph_mode in ('CUSTOM','PRESERVE'):
            if native_authoring and 'hk_v59_graph_pairs' in body:
                from .havok_editor_v59_state import resolve_pairs
                edges=resolve_pairs(parts,json.loads(body['hk_v59_graph_pairs']))
            else:edges=json.loads(body.get('hk_author_graph_edges_json','[]'))
            if graph_mode=='PRESERVE' and not edges:
                raise ValueError('PRESERVE graph requires custom editable part edges, not original Havok ITEMs')
        def velocity(key):
            v=ui.velocity(body,key)
            if v is None:v=tuple(float(values.get('%s[%d]'%(key,i),0.)) for i in range(3))
            else:v=tuple((-1 if key=='angularVelocity' else 1)*(BASIS.inverted().to_3x3() @ v))
            return v
        linear=velocity('linearVelocity');angular=velocity('angularVelocity')
        name=str(body.get('hk_author_label') or body.name or 'ARES_Fresh')
    else:
        mass=1.0 if native_authoring and not is_static else float(root.get('hk_fresh_mass',10.));edges=None
        linear=angular=(0.,0.,0.)
        name=str(root.get('hk_author_label') or root.name)
    from .havok_part_mass import part_mass
    use_part_masses=native_authoring and not is_static
    if not is_static and not use_part_masses and (not math.isfinite(mass) or mass<=0):
        raise ValueError('Selected Dynamic Body mass must be positive and finite')
    if is_static:
        mass=10.0  # Temporary dynamic builder mass; unreachable in final static TAG0
    # No UI layout change: these are optional native Body custom properties.
    # The exporter reads them when present, otherwise uses documented defaults.
    # They are not copied from the imported Havok ITEMs.
    params_owner=body if body is not None else root
    motion={k:float(params_owner['hk_fresh_'+k]) for k in (
        'gravityFactor','timeFactor','maxLinearSpeed','maxAngularSpeed',
        'linearDamping','angularDamping') if 'hk_fresh_'+k in params_owner}
    fracture_leaf_policy=native_authoring and not is_static
    material={} if fracture_leaf_policy else {k:float(params_owner['hk_fresh_'+k]) for k in (
        'dynamicFriction','staticFriction','restitution') if 'hk_fresh_'+k in params_owner}
    # N-panel profile values are authoritative. Existing legacy hk_fresh_*
    # props remain supported for assets without a selected UI profile.
    selected_motion=selected_profile(root,body,'MOTION')
    # The native Pro Fracture route takes materials only from leaves.
    # Ignore retained Body contact links (even invalid links) after a mode switch.
    if not fracture_leaf_policy:
        selected_contact=selected_profile(root,body,'CONTACT')
        if selected_contact is not None:material.update(selected_contact)
    if selected_motion is not None:motion.update(selected_motion)
    if is_static and (motion or selected_motion):
        raise ValueError('Static-only body cannot use Motion Profile parameters; clear Motion Profile')
    destruction=[];part_contacts=[]
    for part in parts:
        ob=part.get('profile_object')
        reg=part.get('profile_region',-1)
        chosen_destruction=selected_profile(root,ob,'DESTRUCTION',reg)
        if part.get('intermediate') and chosen_destruction is not None:
            raise ValueError('Intermediate fracture Group cannot use a leaf Destruction profile: '+part['source'])
        destruction.append(chosen_destruction)
        contact=None if fracture_leaf_policy and part.get('intermediate') else selected_profile(root,ob,'CONTACT',reg)
        if contact is not None:
            if not native_authoring:
                raise ValueError('Part/Surface Contact profile is not supported by this one-Body TAG0 writer; '+
                                 'set Contact on the Body, or remove Part/region Contact selection: '+part['source'])
            part_contacts.append((part['source'],contact))
    if native_authoring and part_contacts:
        from .native_v28.native_piece_export import common_profile
        from .native_v28.blender_fresh import DEFAULTS
        material=common_profile(material,DEFAULTS['static_contact' if is_static else 'dynamic_contact'],part_contacts,'Contact',name)
    if is_static and any(x is not None for x in destruction):
        raise ValueError('Static-only TAG0 has no Destruction materials; clear Part Destruction profiles')
    data=[{'name':p['name'],'points':p['points'],
           'bone_index':p['bone_index'],'bone_name':p['bone_name'],
           'parent':p.get('parent',0)} for p in parts]
    for out,p in zip(data,parts):
        if 'surface_geometry' in p:out['surface_geometry']=p['surface_geometry']
        elif native_authoring and p.get('shape_object') is not None:
            from .havok_shape_options import fresh_options
            q=fresh_options(p['shape_object']);out['shape_options']={k:q[k] for k in ('convex_radius','max_penetration')}
        elif native_authoring and p.get('profile_region',-1)>=0:
            from .havok_collision_overrides import region_value
            out['shape_options']=region_value(p['profile_object'],p['profile_region'])
    if use_part_masses:
        for out,p in zip(data,parts):
            if not p.get('intermediate'):
                out['mass_kg']=part_mass(p.get('profile_object'),p.get('profile_region',-1))
    # An explicit module key is required for WoT to resolve an exported
    # single-module resource under any name other than the legacy seed key.
    # Do not infer it from geometry, scene label or visual filename.
    requested_module=str((body if body is not None else root).get('hk_fresh_module',
                      (body if body is not None else root).get('hk_author_module','')) or '').strip()
    module_kw={'module':requested_module} if requested_module else {}
    return (dict(parts=data,name=name,mass=mass,edges=edges,export_mode=('STATIC' if is_static else 'DESTRUCTIBLE'),
                 linear_velocity=linear,angular_velocity=angular,
                 motion=motion,material=material,destruction_materials=destruction,
                 pro_piece_mass=use_part_masses,
                 pro_manual_all_pairs=bool(use_part_masses and body is not None and graph_mode=='CUSTOM' and 'hk_v59_graph_pairs' in body),**module_kw),
            dict(mode=mode,fracture_warnings=hierarchy_warnings,
                 parts=[{'source':p['source'],'bone_index':p['bone_index'],
                         'bone_name':p['bone_name'],'name':p['name'],
                         'parent':p.get('parent',0),'intermediate':p.get('intermediate',False)} for p in parts]))


def validate_visual_resources(root, bones):
    """Optional explicit check against the actual processed visual palette.

    This is read-only: we do not edit/reorder visual or primitive assets behind
    the user's back. The known 40-byte skin format stores boneIndex*3.
    """
    import bpy
    result={}
    visual=str(root.get('hk_fresh_visual_path','') or '').strip()
    if visual:
        path=Path(bpy.path.abspath(visual))
        if not path.is_file():raise ValueError('Visual validation file not found: '+str(path))
        data=path.read_bytes()
        try:xml=ET.fromstring(data)
        except ET.ParseError as e:raise ValueError('Visual is not parseable processed XML: '+str(e))
        # Optional visual check only. Havok build NEVER requires a visual.
        # The palette order must match the user-selected Part/Surface indices.
        sets=xml.findall('.//renderSet')
        if len(sets)!=1:
            raise ValueError('Expected exactly one skinned renderSet; got %d'%len(sets))
        palette=[str(x.text or '').strip() for x in sets[0].findall('node')]
        if palette!=bones:
            raise ValueError('Visual renderSet node order differs from Havok bone map: '+str(palette))
        all_ids=[str(x.text or '').strip() for x in xml.findall('.//identifier')]
        absent=[s for s in bones if s not in all_ids]
        if absent:
            raise ValueError('Visual hierarchy missing bound bone nodes: '+str(absent))
        if 'h_0_1' in all_ids:
            raise ValueError('Visual still contains ghost h_0_1 node; remove it as in the tested b6 fix')
        result['visual_checked']=str(path)
        result['visual_palette']=palette
    prim=str(root.get('hk_fresh_primitives_path','') or '').strip()
    if prim:
        path=Path(bpy.path.abspath(prim))
        if not path.is_file():raise ValueError('Primitives validation file not found: '+str(path))
        data=path.read_bytes()
        headers=[]
        sign=b'BPVTxyznuviiiwwtb\0'
        offset=0
        while True:
            k=data.find(sign,offset)
            if k<0:break
            offset=k+len(sign)
            # Verified BigWorld vertex section layout used by the known-good
            # testmodel7 skin. Other layouts need a separate decoder.
            if k+136>len(data) or not data[k+68:k+132].startswith(b'set3/xyznuviiiwwtbpc'):
                continue
            count=struct.unpack_from('<I',data,k+132)[0]
            if count<1 or k+136+count*40>len(data):continue
            headers.append((k,count))
        if len(headers)!=1:
            raise ValueError('Expected one verifiable 40-byte skinned vertex buffer, found %d'%len(headers))
        start,n=headers[0];idxs=set()
        for i in range(n):
            rec=struct.unpack_from('<3fI2f8B2I',data,start+136+i*40)
            skin=rec[6:14]
            if skin[0]%3 or any(skin[j] for j in range(1,7)) or skin[7]!=255:
                raise ValueError('Unsupported skinned vertex weights at %d; only rigid 40-byte skin is validated'%i)
            index=skin[0]//3
            if index>=len(bones):
                raise ValueError('Vertex %d addresses nonexistent BlendBone %d'%(i,index))
            idxs.add(index)
        if idxs!=set(range(len(bones))):
            raise ValueError('One or more bones have zero skinned vertices: '+str(sorted(idxs)))
        result['primitives_checked']=str(path)
        result['skinned_vertex_count']=n
    return result


def export_fresh(root, filepath):
    # Two or more independent Dynamic Bodies are compiled as separate native
    # NamedVariants. Single-body path below stays byte-for-byte unchanged.
    from . import havok_editor_ui as ui
    multi_mode=str(root.get('hk_fresh_export_mode','AUTO')).upper()
    dyn_count=sum(1 for o in _hk_safe_tree(root) if
                  o.get('hk_editor_kind')=='BODY' and ui.motion_type(o)==2)
    if str(root.get('hk_fresh_auxiliary_mode', '')).upper() == 'ACTIVE' and (dyn_count != 1 or multi_mode == 'MULTI'):
        raise ValueError('ACTIVE auxiliary export requires one Dynamic Body and AUTO/DESTRUCTIBLE mode, not MULTI')
    if multi_mode=='MULTI' or (multi_mode=='AUTO' and dyn_count>=2):
        from .havok_fresh_multi import export_multi_blender
        return export_multi_blender(root,filepath)
    spec,scene_map=blender_spec(root)
    bone_names=[p['bone_name'] for p in sorted(spec['parts'],key=lambda p:p['bone_index'])]
    visual_check={} if spec['export_mode']=='STATIC' else validate_visual_resources(root,bone_names)  # Static TAG0 has no BoneBinding
    output=Path(filepath).resolve()
    if output.suffix.lower()!='.havok':
        raise ValueError('Fresh TAG0 output must have .havok extension')
    export_mode=spec.pop('export_mode','DESTRUCTIBLE')
    if export_mode=='STATIC':
        raw,report=build_static(**spec)
    else:
        raw,report=build_fresh(**spec)
        # Imported TAG0 source can contain per-joint *packed* Havok dynamics
        # that cannot be reconstructed from a single fallback connection row.
        # Match source Piece.userData + unchanged convex geometry, and remap
        # the native joint/material records into the freshly written graph.
        # This uses no original ITEM references and does not change the scene.
        # If the imported geometry changed, fail rather than silently export
        # apparently valid but physically incorrect fracture constraints.
        provenance=str(root.get('hk_fresh_physics_mode','AUTO')).upper()
        if provenance not in ('AUTO','REQUIRE_SOURCE','FRESH_DEFAULT'):
            raise ValueError('hk_fresh_physics_mode must be AUTO, REQUIRE_SOURCE, FRESH_DEFAULT')
        if provenance!='FRESH_DEFAULT':
            candidates=[o for o in [root]+list(_hk_safe_tree(root))
                        if o.get('wot_havok_source_sha256') and o.get('wot_havok_stored_source_text')]
            unique_sources={str(o.get('wot_havok_source_sha256')) for o in candidates}
            if len(unique_sources)>1:
                raise ValueError('Fresh physics source ambiguous; select a single imported TAG0')
            if candidates:
                from . import core
                from .havok_fresh_dynamics import transfer
                original=core._load_embedded_source(candidates[0])
                raw,native_report=transfer(original,raw,module=spec.get('module'))
                report['native_fracture_physics']=native_report
            elif provenance=='REQUIRE_SOURCE':
                raise ValueError('No imported original TAG0 for native fracture physical parameters')
            else:
                report['native_fracture_physics']='None: new geometry uses experimental default connection recipe'
        else:
            report['native_fracture_physics']='Explicit FRESH_DEFAULT: experimental connection recipe'
    if str(root.get('hk_fresh_auxiliary_mode', '')).upper() == 'ACTIVE':
        if export_mode != 'DESTRUCTIBLE':
            raise ValueError('ACTIVE helper requires a Destructible Fresh TAG0')
        from .havok_fresh_active_aux import add_active_helper
        other = [o for o in _hk_safe_tree(root) if o.get('hk_editor_kind') == 'BODY'
                 and bool(o.get('hk_fresh_auxiliary_body'))]
        if len(other) != 1:
            raise ValueError('Exactly one Body must have hk_fresh_auxiliary_body=True')
        helper = other[0]
        from . import havok_editor_ui as active_ui
        mt = int(helper.get('hk_fresh_aux_motion_type', active_ui.motion_type(helper)))
        if mt not in (0, 1) or active_ui.motion_type(helper) not in (0, 1):
            raise ValueError('ACTIVE auxiliary motionType must be Static (0) or Keyframed (1)')
        groups = _convex_groups(root, helper)
        if not 1 <= len(groups) <= 16:
            raise ValueError('ACTIVE helper needs 1..16 convex parts')
        # _convex_groups returns points in root-local Havok Y-up axes.
        hulls = [g['points'] for g in groups]
        velocity = tuple(helper.get('hk_fresh_aux_linear_velocity_havok', (0., 0., 0.)))
        angular = tuple(helper.get('hk_fresh_aux_angular_velocity_havok',(0.,0.,0.)))
        raw, aux_report = add_active_helper(raw, hulls, motion_type=mt,
                                           linear_velocity=velocity, angular_velocity=angular)
        aux_report['blender_body'] = helper.name
        aux_report['native_velocity_coordinate_system'] = 'Havok Y-up XYZ'
        report['active_auxiliary'] = aux_report
    report.update(visual_check)
    report.update({'mode':('fresh_2020_2_static_compound' if export_mode=='STATIC' else 'fresh_2020_2_native_destructible_compound'),
                   'has_visual_bindings':export_mode!='STATIC',
                   'producer':'ARES Blender Rebuild TAG0 from scene - no imported ITEM reuse',
                   'visual_bone_palette':([] if export_mode=='STATIC' else bone_names),
                   'bone_assignment':scene_map,
                   'input_part_count':len(spec['parts']),
                   'visual_warning':('Static physics-only TAG0 has no mesh/visual bone bindings' if export_mode=='STATIC' else 'Visual is optional; when used, its palette indexes must match user-selected Part/Surface Bone Index values.')})
    output.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix='.ares_fresh_',suffix='.havok.tmp',dir=str(output.parent))
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(raw);f.flush();os.fsync(f.fileno())
        # Overwrite is explicit through Blender's file picker. Preserve backup
        # for an already existing destination and never touch the source import.
        if output.is_file():
            import shutil
            previous=output.read_bytes();digest=hashlib.sha256(previous).hexdigest()[:12]
            bak=Path(str(output)+'.'+digest+'.bak')
            if not bak.exists():shutil.copy2(output,bak)
        os.replace(tmp,output)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
    Path(str(output)+'.manifest.json').write_text(
        json.dumps(report,indent=2,ensure_ascii=False),encoding='utf8')
    return report
