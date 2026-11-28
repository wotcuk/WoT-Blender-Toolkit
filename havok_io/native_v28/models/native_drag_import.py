"""Source Drag convention validation. Source coefficients are never used as output.
Only shaped solid polygonal Body geometry with a verified native mass frame is
eligible for automatic migration. Shape-less fracture bodies need another policy.
"""
import numpy as np
from .native_motion_model import row_values as val, drag_row
from .havok_io.havok_drag_profile import drag_profile
from .havok_io.havok_export_geometry import decode_axes
from .havok_io.havok_fracture_compiler import rotation_matrix


def source_parts(m,sid,ancestors=frozenset()):
    from .blender_destruction_live import rows,typ
    from .blender_primitive_import import points
    if not sid or sid in ancestors:raise ValueError('Missing or cyclic Drag shape')
    v=val(m,sid);t=typ(m,sid)
    if t=='hknpCompoundShape':
        out=[]
        for p in rows(m,v['$.instances.elements']):
            R=rotation_matrix([p['$.rotation[%d]'%j] for j in range(4)])
            tr=np.array([p['$.translation.'+k] for k in 'xyz']);sc=np.array([p['$.scale.'+k] for k in 'xyz'])
            if np.any(sc<=0) or not np.isfinite(sc).all():raise ValueError('Invalid Drag instance scale')
            for q in source_parts(m,p['$.shape'],ancestors|{sid}):
                out.append(dict(vertices=(np.asarray(q['vertices'])*sc)@R.T+tr,polygons=q['polygons']))
        if not out:raise ValueError('Empty Drag Compound')
        return out
    if t not in ('hknpConvexShape','hknpBoxShape','hknpCylinderShape'):raise ValueError('Unsupported Drag geometry '+t)
    ix=[p['$'] for p in rows(m,v['$.hull.indices'])];faces=[ix[f['$.firstIndex']:f['$.firstIndex']+f['$.numIndices']] for f in rows(m,v['$.hull.faces'])]
    if not faces:raise ValueError('No solid source polygon topology')
    return [dict(vertices=points(m,sid),polygons=faces)]


def source_errors(m,sid,drag):
    from .blender_destruction_live import source_mass,rows,typ
    if not sid:raise ValueError('Shapeless Body needs fracture context')
    if not drag or typ(m,drag)!='hknpRefDragProperties' or m['records'][drag]['count']!=1:raise ValueError('Invalid source Drag record')
    q,_=source_mass(m,sid);s=val(m,sid)
    c=next(val(m,p['$.object']) for p in rows(m,s['$.properties.properties']) if typ(m,p['$.object'])=='hknpShapeMassProperties')
    R=decode_axes([c['$.compressedMassProperties.majorAxisSpace[%d]'%j] for j in range(4)])
    p=drag_profile(source_parts(m,sid),R,q['center']);p=drag_row({k:p[k] for k in ('centerAndOffset','angularEffectsAndArea','armUVs')});target=val(m,drag)
    if target['$.propertyKey']!=p['$.propertyKey']:raise ValueError('Unsupported Drag property key')
    errors={}
    for field in ('centerAndOffset','angularEffectsAndArea','armUVs'):
        a=np.array([v for k,v in p.items() if field in k]);t=np.array([target[k] for k in p if field in k])
        if not np.isfinite(t).all():raise ValueError('Nonfinite source Drag coefficient')
        errors[field]=float(np.linalg.norm(a-t)/max(np.linalg.norm(t),1e-30))
    return errors


def validate_source_drag(m,sid,drag):
    errors=source_errors(m,sid,drag)
    if max(errors.values())>.05:raise ValueError('Unverified geometric Drag convention: '+str(errors))
    return errors


def explicit_profile(m,drag):
    v=val(m,drag)
    if v['$.propertyKey']!=61460:raise ValueError('Unknown Drag property key')
    out={}
    for k,shape in [('centerAndOffset',(3,4)),('angularEffectsAndArea',(6,4)),('armUVs',(12,))]:
        a=np.empty(shape,float)
        for ix in np.ndindex(shape):a[ix]=v['$.dragProperties.'+k+''.join('[%d]'%i for i in ix)]
        if not np.isfinite(a).all():raise ValueError('Invalid explicit Drag profile')
        out[k]=a.tolist()
    return out
