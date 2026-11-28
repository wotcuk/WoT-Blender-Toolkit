"""Shared Blender <-> WoT visual/physics coordinate convention (V77).
The map swaps Y and Z, is its own inverse, and has determinant -1.
Linear quantities are polar vectors; angular velocity is an axial vector.
Native-only records and compiler geometry are already in resource coordinates.
"""
import json
BASIS3=((1,0,0),(0,0,1),(0,1,0))
BASIS4=((1,0,0,0),(0,0,1,0),(0,1,0,0),(0,0,0,1))
VERSION='VISUAL_XZY_V77'
KEY='hk_axis_convention'

def polar(v):return (float(v[0]),float(v[2]),float(v[1]))
def axial(v):return tuple(-x for x in polar(v))
def face(v):return tuple(v[:1])+tuple(reversed(v[1:]))

def mark(root):root[KEY]=VERSION

def migrate_draft(root):
    """Preserve Blender-visible speed of pre-V77 source-free draft bodies.
    Never reinterpret or rewrite native imported records as if they were drafts.
    """
    if root.get(KEY)==VERSION:return
    if not root.get('wot_havok_procedural_no_source'):return
    for ob in root.children_recursive:
        if ob.get('hk_editor_kind')!='BODY':continue
        rec=json.loads(ob.get('hk_editor_record','{}'));values=rec.get('values',{});fields=json.loads(ob.get('hk_editor_fields','{}'))
        for key,signs,aux in [('linearVelocity',(1,1,-1),'hk_fresh_aux_linear_velocity_havok'),('angularVelocity',(-1,-1,1),'hk_fresh_aux_angular_velocity_havok')]:
            for i,sign in enumerate(signs):
                path='%s[%d]'%(key,i)
                if path in values:values[path]=float(values[path])*sign
                prop=fields.get(path)
                if prop and prop in ob:ob[prop]=float(ob[prop])*sign
            if aux in ob:ob[aux]=tuple(float(v)*s for v,s in zip(ob[aux],signs))
        ob['hk_editor_record']=json.dumps(rec,separators=(',',':'))
    mark(root)

def require_current(root):
    migrate_draft(root)
    if root.get(KEY)!=VERSION and root.get('wot_havok_stored_source_text'):
        raise ValueError('Pre-V77 Havok import uses legacy axes. Reimport the original .havok before editing/exporting with V77; old scene data is unchanged.')
