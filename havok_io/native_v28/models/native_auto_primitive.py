"""Semantic export prepass; does not alter caller asset or Blender data."""
import json
from pathlib import Path
from .havok_io.havok_auto_primitive import recognize

DEFAULT_PENETRATION=json.loads((Path(__file__).resolve().parent.parent/'authoring_defaults.json').read_text())['max_penetration']

def requires_polygon(asset):
    # Sphere has no polygonal contact/drag representation in the existing compiler.
    return (any(b.get('auto_drag') for b in asset['bodies'].values()) or
            any(c.get('auto_physics') is not None and not c.get('auto_contact') for o in asset.get('destruction',{}).get('owners',{}).values() for c in o.get('connections',[])))

def optimize(asset, *, curved=True, planar=True):
    report={};shapes=dict(asset['shapes'])
    blocked=set()
    def mark(sid):
        if sid in blocked:return
        blocked.add(sid)
        for child in shapes.get(sid,{}).get('instances',[]):mark(child['shape'])
    for parent in shapes.values():
        for inst in parent.get('instances',[]):
            if len(set(inst.get('scale',(1,1,1))))!=1:mark(inst['shape'])
    curved=curved and not requires_polygon(asset)
    # Open planar surface conversion is restricted to static ordinary bodies;
    # destruction and moving bodies retain their original mass/topology path.
    planar=planar and not asset.get('destruction') and not requires_polygon(asset) and all(b['motionType']==0 for b in asset['bodies'].values())
    for sid,s in shapes.items():
        fit=recognize(s,curved=curved and sid not in blocked,planar=planar and sid not in blocked)
        if fit is None:continue
        params,error=fit
        out={k:v for k,v in s.items() if k not in ('kind','mode','vertices','faces','tags','interior','max_vertex_error','allow_degenerate','mesh_mass_policy','flags')}
        out.update(params);out.setdefault('max_penetration',DEFAULT_PENETRATION)
        if out['kind']=='Sphere':out['convex_radius']=out['radius']
        capsule=out['kind']=='Convex' and out.get('mode')=='points'
        if capsule:
            out['mass_thickness']=min(.001,out['convex_radius'])
            if out.get('shape_mass_cache'):out['shape_mass_cache']='geometry'
        # Sphere core policy was not defined for original polygon mesh; geometry
        # mass is the supported analytic equivalent.
        if out.get('shape_mass_cache')=='core' and out['kind']=='Sphere':out['shape_mass_cache']='geometry'
        # Auto contact/connection calculation must see the same pre-optimization
        # polygon core. This semantic-only payload is never serialized.
        if s['kind']=='Convex' and s.get('mode','solid')=='solid':
            out['auto_primitive_contact_source']=s['vertices']
        shapes[sid]=out
        report[sid]={'from':s['kind'],'to':out['kind'],'input_vertices':len(s['vertices']),'max_geometric_error_bound':error,'approximate':out['kind'] in ('Sphere','Cylinder') or capsule, 'representation':'Capsule (rounded Convex)' if capsule else ('Planar Convex' if out.get('mode')=='planar' else out['kind'])}
    if not report:return asset,report
    return dict(asset,shapes=shapes),report
