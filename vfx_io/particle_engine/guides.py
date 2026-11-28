# -*- coding: utf-8 -*-
from __future__ import annotations
import math

# Current Unified enum names are not published. Value 1 is kept as BOX because
# the existing exporter used 1 as its default volume. Other mappings are a
# preview interpretation only; the raw vt.ui_volume_type is always preserved.
AUTO_SHAPE_BY_VOLUME_TYPE = {
    0: 'POINT',
    1: 'BOX',
    2: 'SPHERE',
    3: 'CYLINDER',
    4: 'CONE',
    5: 'DISC',
    6: 'LINE',
}

SHAPES = ('AUTO', 'POINT', 'BOX', 'SPHERE', 'CYLINDER', 'CONE', 'DISC', 'LINE')


def resolved_shape(obj):
    manual = str(obj.get('wot_emitter_shape_override', 'AUTO')).upper() if obj else 'AUTO'
    if manual in SHAPES and manual != 'AUTO':
        return manual
    try:
        vt = int(obj.get('vt.ui_volume_type', 1))
    except Exception:
        vt = 1
    return AUTO_SHAPE_BY_VOLUME_TYPE.get(vt, 'BOX')


def _ring(z, rx=0.5, ry=0.5, segments=16):
    verts = []
    for i in range(segments):
        a = 2.0 * math.pi * i / segments
        verts.append((rx * math.cos(a), ry * math.sin(a), z))
    return verts


def _wire_geometry(shape):
    shape = shape.upper()
    if shape == 'POINT':
        s = 0.08
        verts = [(-s,0,0),(s,0,0),(0,-s,0),(0,s,0),(0,0,-s),(0,0,s)]
        return verts, [(0,1),(2,3),(4,5)]

    if shape == 'BOX':
        v = [(-.5,-.5,-.5),(.5,-.5,-.5),(.5,.5,-.5),(-.5,.5,-.5),
             (-.5,-.5,.5),(.5,-.5,.5),(.5,.5,.5),(-.5,.5,.5)]
        e = [(0,1),(1,2),(2,3),(3,0),(4,5),(5,6),(6,7),(7,4),(0,4),(1,5),(2,6),(3,7)]
        return v,e

    if shape == 'SPHERE':
        verts=[]; edges=[]
        seg=20
        for plane in range(3):
            base=len(verts)
            for i in range(seg):
                a=2*math.pi*i/seg; c=.5*math.cos(a); s=.5*math.sin(a)
                if plane==0: verts.append((c,s,0))
                elif plane==1: verts.append((c,0,s))
                else: verts.append((0,c,s))
            edges += [(base+i, base+(i+1)%seg) for i in range(seg)]
        return verts,edges

    if shape in ('CYLINDER','DISC'):
        seg=20
        zs = (0.0,) if shape=='DISC' else (-.5,.5)
        verts=[]; edges=[]; rings=[]
        for z in zs:
            base=len(verts); verts += _ring(z, .5, .5, seg); rings.append(base)
            edges += [(base+i, base+(i+1)%seg) for i in range(seg)]
        if shape=='CYLINDER':
            for i in (0,5,10,15): edges.append((rings[0]+i,rings[1]+i))
        else:
            c=len(verts); verts.append((0,0,0));
            for i in (0,5,10,15): edges.append((c,rings[0]+i))
        return verts,edges

    if shape == 'CONE':
        seg=20
        verts=_ring(-.5,.5,.5,seg); apex=len(verts); verts.append((0,0,.5))
        edges=[(i,(i+1)%seg) for i in range(seg)]
        for i in (0,4,8,12,16): edges.append((i,apex))
        return verts,edges

    if shape == 'LINE':
        return [(0,0,-.5),(0,0,.5)], [(0,1)]

    return _wire_geometry('BOX')


def apply_emitter_guide(obj, hide_default=False):
    if obj is None or obj.type != 'MESH':
        return
    # Preserve world dimensions while replacing filled cube with edge-only guide.
    try: dims = tuple(float(x) for x in obj.dimensions)
    except Exception: dims = (1.0,1.0,1.0)
    shape = resolved_shape(obj)
    verts, edges = _wire_geometry(shape)
    mesh = obj.data
    mesh.clear_geometry()
    mesh.from_pydata(verts, edges, [])
    mesh.update()
    try:
        obj.dimensions = dims
    except Exception:
        pass
    obj.display_type = 'WIRE'
    obj.show_in_front = True
    obj.hide_render = True
    obj['wot_emitter_guide_shape'] = shape
    if 'wot_emitter_shape_override' not in obj:
        obj['wot_emitter_shape_override'] = 'AUTO'
    if hide_default:
        try: obj.hide_set(True)
        except Exception: pass


def set_shape_override(obj, shape):
    if obj is None:
        return
    shape = str(shape).upper()
    if shape not in SHAPES:
        shape = 'AUTO'
    obj['wot_emitter_shape_override'] = shape
    apply_emitter_guide(obj, hide_default=False)
