"""Full resource migration, limited to shapeless destruction bodies and existing Piece trees.
All original resources must be covered; no synthetic Body or World is used.
"""
import json,copy
from . import blender_topology as top, blender_surface as sf, blender_destruction_import as di, blender_destruction_live as live
from .native_modules import partition_asset
from .native_world_filter import extract_world

def build_modules(root,m,depsgraph):
    modules=di.live(root,m);layout=json.loads(root['hk_v35_module_layout']);bybody={};byname={};owners={};shapes={}
    for mod in modules:
        if set(mod['blockers'])-{'live Bone Index palette rebuild'}:raise ValueError('Unmigrated destruction resources: '+', '.join(mod['blockers']))
        local={};mesh=[];source_parts={};debris=[]
        for o in mod['owners']:
            oid=o['id'];src=o['body_source']
            bid='body:%d:%d'%tuple(src) if src else None
            if not o['parts']:
                local[oid]=dict(name=o['name'],flags=o['flags'],userData=o['userData'],uuid=o['uuid'],body=bid,controller=o.get('controller',0),parts=[],connections=[]);continue
            if not src:raise ValueError('Unowned hierarchy not migrated')
            if bid in bybody:raise ValueError('Duplicate destruction Body owner')
            ss,owner=live.owner_asset(root,m,o,depsgraph=depsgraph,defer_palette=True)
            owner['body']=bid;local[oid]=owner;bybody[bid]=o
            for p in o['parts']:
                for prop in p['properties']:
                    if prop['type']=='hkndDynamicFractureContext':debris.append(dict(owner=oid,piece=p['id'],profile=prop['profile']))
            source_parts.update({tuple(p['source']):p['id'] for p in o['parts']})
            if set(ss)&set(shapes):raise ValueError('Duplicate Piece Shape identifier')
            shapes.update(ss)
        overrides={}
        for ob in top.descendants(root):
            if ob.get('hk_editor_kind')!='PIECE':continue
            rec=json.loads(ob['hk_editor_record']);pid=source_parts.get((rec['item'],rec['element']))
            if pid is not None and 'hk_fresh_bone_index' in ob:overrides[pid]=ob['hk_fresh_bone_index']
        mesh=module_palettes(mod['palettes'],local,overrides)
        world,filt=extract_world(m,mod['world']);byname[mod['name']]=dict(owners=local,materials=mod['materials'],meshes=mesh,world=world,world_filter=filt,debris=debris)
    def adapter(o,bid,s,frame,a,used,seen,view):
        if bid not in bybody:raise ValueError('Unmapped destruction Body')
        for ch in top.descendants(o):
            if ch.get('wot_havok_import_group')!=root.get('wot_havok_import_group'):raise ValueError('Foreign Piece geometry')
            used.add(ch.as_pointer())
        return []
    asset=top.build_asset(root,depsgraph,model=m,surface_adapter=sf.surface_adapter,fracture_adapter=adapter)
    # partition rigid and destruction bodies with no owner metadata, then attach
    # system-local owner/palette/material data explicitly to each destruction job.
    result=[];assigned=set()
    for mod in layout:
        rigid={k:v for k,v in mod.items() if k!='destruction'}
        a=copy.deepcopy(asset);bids={x for k,v in rigid.items() if k!='name' for x in v};a['bodies']={k:v for k,v in a['bodies'].items() if k in bids}
        if assigned&bids:raise ValueError('Repeated Body assignment')
        assigned.update(bids);out=partition_asset(a,[rigid])[0]
        if 'destruction' in mod:
            bids=mod['destruction'];d=copy.deepcopy(asset);d.update(name=mod['name'],bodies={k:d['bodies'][k] for k in bids},shapes={},destruction=byname.pop(mod['name']),allow_experimental_auto_connection=True,allow_shapeless_system_bounds=True)
            if assigned&set(bids):raise ValueError('Repeated Body assignment')
            assigned.update(bids)
            for oid,o in d['destruction']['owners'].items():
                if o['body'] is not None and o['body'] not in bids:raise ValueError('Foreign destruction owner')
                def visit(k):
                    if k in d['shapes']:return
                    spec=shapes.get(k,asset['shapes'].get(k))
                    if spec is None:raise ValueError('Unresolved destruction Shape '+k)
                    d['shapes'][k]=copy.deepcopy(spec)
                    for inst in spec.get('instances',[]):visit(inst['shape'])
                    policy=spec.get('shape_mass_cache')
                    if isinstance(policy,dict):
                        for child in policy.get('sum_parts',[]):visit(child['shape'])
                for p in o['parts']:
                    if p['shape'] is not None:visit(p['shape'])
            for body in d['bodies'].values():
                if body['shape'] is not None:visit(body['shape'])
            out['destruction']=d
        result.append(out)
    if byname or assigned!=set(asset['bodies']):raise ValueError('Incomplete resource assignment')
    return result


def module_palettes(palettes, owners, overrides):
    """Dense unchained mesh palette can span several destruction owners.
    Keep native owner and piece identities, update bindings only on edits.
    """
    by={(oid,p['id']):p for oid,o in owners.items() for p in o['parts']};used=set();result=[]
    for slots in palettes:
        n=len(slots);target=[None]*n
        for old,slot in enumerate(slots):
            key=(slot['owner'],slot['piece']);p=by.get(key)
            if p is None or slot['next_bone']!=[65535]*3 or key in used:raise ValueError('Unsupported imported Bone palette slot')
            used.add(key);props=[x for x in p['imported_piece_properties'] if x['type']=='hkndDestructibleMeshBinding']
            if len(props)!=1 or len(props[0]['bindings'])!=1 or props[0]['bindings'][0]['$.drivenBoneIndex']!=old:raise ValueError('Unsupported original BoneBinding')
            new=overrides.get(key[1],-1)
            if type(new)!=int or not -1<=new<n:raise ValueError('Invalid imported Bone Index')
            if new==-1:new=old
            if target[new] is not None:raise ValueError('Duplicate imported Bone Index')
            target[new]=key
            if new!=old:
                if p['userData']!=0x04002001+old:raise ValueError('Unverified imported Bone userData convention')
                p['userData']=0x04002001+new;props[0]['bindings'][0]['$.drivenBoneIndex']=new
        if not target:raise ValueError('Empty imported Bone palette')
        result.append(target)
    if any(pid not in {k[1] for k in used} and i!=-1 for pid,i in overrides.items()):raise ValueError('Bone Index assigned to unbound Piece')
    return result
