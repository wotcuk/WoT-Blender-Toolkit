"""Semantic constraint collision filter, no imported ITEM ids."""
from .native_motion_model import row_values

def extract_world(model,world):
    world=dict(world);ref=world.get('$.info.collisionFilter',0)
    if not ref:return world,None
    r=model['records'][ref];kind=model['types'][r['type']]['name'];v=row_values(model,ref)
    if kind!='hknpConstraintCollisionFilter' or r['count']!=1 or v!={'$.type':1,'$.childFilter':0}:raise ValueError('Unsupported World collision filter')
    world['$.info.collisionFilter']=0
    return world,{'kind':'constraint','type':1}

def append_filter(b,spec):
    if spec!={'kind':'constraint','type':1}:raise ValueError('Unsupported semantic World collision filter')
    t=b.type('hknpConstraintCollisionFilter')
    if not {'$.type','$.childFilter'}<=set(f[3] for f in b.fields(t)):raise ValueError('Incomplete filter TYPE')
    return b.add(t,[{'$.type':1,'$.childFilter':0}],16)
