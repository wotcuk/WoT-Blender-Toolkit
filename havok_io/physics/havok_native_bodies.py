# SPDX-License-Identifier: MIT
"""Independent binding of WoT Havok BodyCinfo and MotionProperties to Blender objects.

Only direct typed graph links from hknpPhysicsSystemData are accepted. An
ambiguous collision mesh is left unbound instead of assigned a guessed body.
"""
from .havok_stage6_codec import MeshReader
from .havok_full_graph import read_element

BODY_FIELDS = (
    ('mass', 'Mass (kg)'),
    ('motionType', 'Motion Type'),
    ('collisionCntrl', 'Collision Control'),
    ('collisionFilterInfo', 'Collision Filter Info'),
    ('qualityId', 'Quality ID'),
    ('collisionLookAheadDistance', 'Collision Look-ahead Distance'),
    ('activationPriority', 'Activation Priority'),
    ('linearVelocity[0]', 'Linear Velocity X'),
    ('linearVelocity[1]', 'Linear Velocity Y'),
    ('linearVelocity[2]', 'Linear Velocity Z'),
    ('angularVelocity[0]', 'Angular Velocity X'),
    ('angularVelocity[1]', 'Angular Velocity Y'),
    ('angularVelocity[2]', 'Angular Velocity Z'),
)
MOTION_FIELDS = (
    ('gravityFactor', 'Gravity Factor'),
    ('timeFactor', 'Time Factor'),
    ('linearDamping', 'Linear Damping'),
    ('angularDamping', 'Angular Damping'),
    ('maxLinearSpeed', 'Max Linear Speed'),
    ('maxAngularSpeed', 'Max Angular Speed'),
    ('solverStabilizationSpeedThreshold', 'Solver Stabilization Speed Threshold'),
    ('solverStabilizationSpeedReduction', 'Solver Stabilization Speed Reduction'),
    ('deactivationSettings.maxDistSqrd', 'Deactivation Distance²'),
    ('deactivationSettings.maxRotSqrd', 'Deactivation Rotation²'),
    ('deactivationSettings.invBlockSize', 'Deactivation Inverse Block Size'),
    ('deactivationSettings.numDeactivationFrequencyPasses', 'Deactivation Passes'),
    ('fullCastSettings.minSeparation', 'Full Cast Minimum Separation'),
    ('fullCastSettings.toiSeparation', 'Time-of-Impact Separation'),
    ('fullCastSettings.toiAccuracy', 'Time-of-Impact Accuracy'),
    ('fullCastSettings.keepTime', 'Contact Keep Time'),
    ('fullCastSettings.keepDistance', 'Contact Keep Distance'),
    ('fullCastSettings.maxIterations', 'Full Cast Max Iterations'),
)


def _ref(entry, key):
    val = entry.get(key, {})
    return val.get('item_ref', 0) if isinstance(val, dict) else 0


def map_collision_bodies(raw):
    """Map compressed shapeData ITEM to unambiguous body and motion identity."""
    rd = MeshReader(raw)
    choices={}

    def walk_shape(shape_ref, bodyident, visited):
        if not shape_ref or shape_ref in visited or len(visited)>48:
            return
        visited=visited|{shape_ref}
        try:
            item=rd.item(shape_ref)
            entries=rd.read(shape_ref)
        except Exception:
            return
        if item['type']=='hknpCompressedMeshShape':
            for e in entries:
                dataref=_ref(e,'data')
                if dataref:
                    choices.setdefault(dataref,set()).add(bodyident)
        elif item['type']=='hknpCompoundShape':
            for e in entries:
                # Older reader uses {instances: {elements:{item_ref:N}}}.
                val=e.get('instances',{}).get('elements',{})
                ref=val.get('item_ref',0) if isinstance(val,dict) else 0
                if ref:
                    try:
                        for inst in rd.read(ref):
                            walk_shape(_ref(inst,'shape'),bodyident,visited)
                    except Exception:
                        pass

    for it in rd.items[1:]:
        if it['type']!='hknpPhysicsSystemData':continue
        try:systems=rd.read(it['index'])
        except Exception:continue
        for system in systems:
            bref=_ref(system,'bodyCinfos')
            mref=_ref(system,'motionProperties')
            if not bref:continue
            try:bodies=rd.read(bref)
            except Exception:continue
            try:motions=rd.read(mref) if mref else []
            except Exception:motions=[]
            for bi,body in enumerate(bodies):
                mid=body.get('motionPropertiesId',65535)
                bound_motion=(mref,int(mid)) if isinstance(mid,int) and 0<=mid<len(motions) else (0,-1)
                ident=(int(bref),bi,bound_motion[0],bound_motion[1])
                walk_shape(_ref(body,'shape'),ident,set())
    unique={k:next(iter(v)) for k,v in choices.items() if len(v)==1}
    return {'bindings':unique,'ambiguous':{k:sorted(v) for k,v in choices.items() if len(v)!=1}}


def editable_fields(raw,item,element,field_descriptors):
    if not item or element<0:return {}
    fields={f['path']:f for f in read_element(raw,item,element,include_readonly=False) if f.get('editable')}
    return {name:fields[name]['value'] for name,_ in field_descriptors if name in fields and fields[name].get('value') is not None}
