"""Build fresh reflected Shape subgraphs; no world/resource owner yet."""
import math,struct
from .native_mesh_model import Builder
from .native_compound_model import attach_mass_property
from .havok_io.havok_primitive_compiler import mass_from_geometry
TYPES={'Convex':(0,2371),'Sphere':(1,273),'Cylinder':(3,2499),'Triangle':(4,963),'Box':(5,2499)}

def append_primitive(model,kind,g,*,max_penetration,convex_radius=0.,user_data=0,flags=None,density=None,rounded_mass=False):
    b=Builder(model);b.m=model;tid=b.type('hknp'+kind+'Shape');typ,default_flags=TYPES[kind]
    if not math.isfinite(max_penetration) or max_penetration<0:raise ValueError('Explicit nonnegative penetration required')
    if not math.isfinite(convex_radius) or convex_radius<0:raise ValueError('Invalid convex radius')
    if kind=='Sphere':convex_radius=g['radius']
    if kind=='Cylinder' and convex_radius!=g['convex_radius']:raise ValueError('Cylinder geometry/radius mismatch')
    if kind=='Convex' and g.get('planar'):
        if density is not None:raise ValueError('Planar convex is not a closed solid')
        default_flags=67
    if kind=='Convex' and g.get('point_only'):
        if flags not in (None,1):raise ValueError('Point-only convex requires flags=1')
        default_flags=1
        if density is not None:raise ValueError('Point-only convex mass requires separate solid hull')
    if density is not None and kind!='Sphere' and convex_radius and (not rounded_mass or kind not in ('Box','Cylinder','Convex')):raise ValueError('Rounded solid mass requires explicit experimental opt-in for Box/Cylinder/Convex')
    if density is not None and kind=='Triangle':raise ValueError('No solid mass for a triangle')
    if density is not None:
        if convex_radius and rounded_mass and kind=='Convex':
            from .havok_io.havok_rounded_convex import rounded_convex
            mass=rounded_convex(g['vertices'],g['polygons'],convex_radius,density)
        elif convex_radius and rounded_mass and kind in ('Box','Cylinder'):
            from .havok_io.havok_rounded_mass import rounded_box,rounded_polygon_cylinder
            if kind=='Box':
                o=g['obb'];mass=rounded_box([o[3],o[7],o[11]],convex_radius,density,o[12:15],[o[0:3],o[4:7],o[8:11]])
            else:mass=rounded_polygon_cylinder(g['a'][:3],g['b'][:3],g['a'][3],convex_radius,density)
        else:mass=mass_from_geometry(kind,g,density)
    effective_flags=default_flags if flags is None else flags
    # Native general Convex uses padded vertexEdges for SIMD layouts.
    # Reference corpus: flags 323/2371/2115, every padding entry equals
    # the last actual incident edge. Flags 67 (unoptimized) stay unpadded.
    # Do this at the serialization boundary, not in the geometric hull.
    edges=list(g['vertexEdges'])
    if kind=='Convex' and edges and effective_flags & (256|2048):
        if len(edges)!=len(g['vertices']):raise ValueError('Unexpected Convex vertexEdges length')
        edges.extend([edges[-1]]*((-len(edges))%4))
    # The two original unrounded Box records with flags 2243 use 128,
    # unlike the normal 2499 layout (127). Preserve that imported variant.
    faces=[(i,n,128) for i,n,_ in g['faces']] if kind=='Box' and effective_flags==2243 else g['faces']
    rows={
      'vertices':[dict(zip(('$.x','$.y','$.z'),v)) for v in g['vertices']],
      'planes':[{'$[%d]'%i:x for i,x in enumerate(v)} for v in g['planes']],
      'faces':[dict(zip(('$.firstIndex','$.numIndices','$.minHalfAngle'),v)) for v in faces],
      'indices':[{'$':v} for v in g['indices']],
      **{k:[dict(zip(('$.faceIndex','$.edgeIndex'),v)) for v in (edges if k=='vertexEdges' else g[k])] for k in ('faceLinks','vertexEdges')}}
    row={'$.type':typ,'$.dispatchType':2,'$.flags':effective_flags,'$.numShapeKeyBits':0,'$.convexRadius':convex_radius,'$.userData':user_data,'$.properties.properties':0,'$.maxAllowedPenetration':max_penetration}
    for k,v in rows.items():row['$.hull.'+k]=b.array(tid,'$.hull.'+k,v)
    for k in ('obb','a','b'):
        if k in g:row.update({'$.%s[%d]'%(k,i):v for i,v in enumerate(g[k])})
    # hkHalf16 is packed by Builder V3.
    sid=b.add(tid,[row],16)
    if density is not None:attach_mass_property(model,sid,mass)
    return sid
