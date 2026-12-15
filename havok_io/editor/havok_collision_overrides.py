"""Optional source-free collision overrides; no default changes to old scenes."""
import math,json
BODY_KEY='hk_collision_body_overrides'
REGION_KEY='hk_collision_region_penetration'
def validate_body(values):
    if set(values)-{'collisionCntrl','collisionLookAheadDistance'}:raise ValueError('Unknown collision override')
    out={}
    if 'collisionCntrl' in values:
        v=values['collisionCntrl']
        if not math.isfinite(float(v)) or int(v)!=v or not 0<=v<=65535:raise ValueError('Collision Control must be uint16')
        out['collisionCntrl']=int(v)
    if 'collisionLookAheadDistance' in values:
        v=float(values['collisionLookAheadDistance'])
        if not math.isfinite(v) or v<0:raise ValueError('Invalid Collision Look-ahead Distance')
        out['collisionLookAheadDistance']=v
    return out
def body_values(ob):return validate_body(json.loads(ob.get(BODY_KEY,'{}')))
def region_value(ob,rid):
    v=json.loads(ob.get(REGION_KEY,'{}')).get(str(rid))
    if v is None:return {}
    v=float(v)
    if not math.isfinite(v) or v<0:raise ValueError('Invalid Maximum Penetration')
    return {'max_penetration':v}

SHAPE_KEY='hk_collision_shape_penetration'
def shape_value(ob):
    node=ob
    while node is not None:
        if SHAPE_KEY in node:
            v=float(node[SHAPE_KEY])
            if not math.isfinite(v) or v<0:raise ValueError('Invalid Maximum Penetration')
            return {'max_penetration':v}
        if node.get('hk_editor_kind') in ('PIECE','BODY'):break
        node=getattr(node,'parent',None)
    return {}
def apply_shape(ob,spec):
    if 'max_penetration' in spec:spec.update(shape_value(ob))
    return spec
