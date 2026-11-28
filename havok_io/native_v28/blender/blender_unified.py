"""Single live compiler dispatch. Existing legacy projects remain separate.
No fallback after a native compiler error. No source binary export in this path.
"""
import json, copy
from . import blender_topology as top
from . import blender_surface as surface
from . import blender_fracture as fracture
from .native_asset_compiler import compile_asset
from .blender_data import write_atomic


def build_asset(root, depsgraph, *, model=None):
    if top.ROOT_KEY not in root:
        raise ValueError('Scene has not been migrated to the V34 semantic model')
    has_pieces=any(o.get('hk_editor_kind')=='PIECE' for o in top.descendants(root))
    if has_pieces or fracture.ROOT in root:
        if fracture.ROOT not in root:raise ValueError('Missing Fracture settings')
        asset,discovery=fracture.build_asset(root,depsgraph,include_surfaces=True,include_bones=True)
    else:
        asset=surface.build_asset(root,depsgraph,model=model);discovery={}
    # Explicit semantic debris property on a Piece; never retain a native ITEM ID.
    for ob in top.descendants(root):
        if 'hk_v35_debris_profile' not in ob:continue
        pid=ob.get(top.ID_KEY);d=asset.get('destruction',{});owners=[oid for oid,o in d.get('owners',{}).items() if any(p['id']==pid for p in o['parts'])]
        if ob.get('hk_editor_kind')!='PIECE' or len(owners)!=1:raise ValueError('Debris profile requires an owned Piece')
        d.setdefault('debris',[]).append(dict(owner=owners[0],piece=pid,profile=json.loads(ob['hk_v35_debris_profile'])))
    return asset,discovery


def compile_tree(root,depsgraph,*,model=None):
    from . import blender_rigid_import as migrated
    if migrated.KEY in root:return migrated.compile_tree(root,depsgraph,model=model)
    asset,discovery=build_asset(root,depsgraph,model=model)
    if 'hk_v35_module_layout' in root:
        from .native_modules import compile_modules,partition_asset
        raw,report=compile_modules(partition_asset(asset,json.loads(root['hk_v35_module_layout'])))
    else:raw,report=compile_asset(asset)
    report['contact_discovery']=discovery
    report['export_engine']='V35 semantic compiler'
    return raw,report


def export_tree(root,depsgraph,path,*,model=None):
    raw,report=compile_tree(root,depsgraph,model=model)
    write_atomic(path,raw)
    return report
