"""One field contract for imported and newly authored physics profiles."""
import json,math
from pathlib import Path
BASE=json.loads((Path(__file__).parent.parent/'native_v28'/'authoring_defaults.json').read_text())
BASIC={
 'CONTACT':('dynamicFriction','staticFriction','restitution'),
 'MOTION':('gravityFactor','timeFactor','linearDamping','angularDamping','maxLinearSpeed','maxAngularSpeed'),
 'DESTRUCTION':('density','destructionRadius','elasticity','breakingStrength','yieldStrength'),
}
ADVANCED={
 'CONTACT':('frictionCombinePolicy','restitutionCombinePolicy','weldingTolerance','maxContactImpulse','fractionOfClippedImpulseToApply','massChangerCategory','massChangerHeavyObjectFactor','softContactForceFactor','softContactDampFactor','disablingCollisionsBetweenCvxCvxDynamicObjectsDistance'),
 'MOTION':('solverStabilizationSpeedThreshold','solverStabilizationSpeedReduction','deactivationSettings.maxDistSqrd','deactivationSettings.maxRotSqrd','deactivationSettings.invBlockSize','deactivationSettings.numDeactivationFrequencyPasses','fullCastSettings.minSeparation','fullCastSettings.minExtraSeparation','fullCastSettings.toiSeparation','fullCastSettings.toiExtraSeparation','fullCastSettings.toiAccuracy','fullCastSettings.relativeSafeDeltaTime','fullCastSettings.absoluteSafeDeltaTime','fullCastSettings.keepTime','fullCastSettings.keepDistance','fullCastSettings.maxIterations'),
 'DESTRUCTION':(),
}
FIELDS={k:BASIC[k]+ADVANCED[k] for k in BASIC}
BASE_KEY={'CONTACT':'static_contact','MOTION':'motion','DESTRUCTION':'fracture'}
DEFAULTS={k:{f:BASE[BASE_KEY[k]]['$.'+f] for f in fs} for k,fs in FIELDS.items()}
# Preserve established user-facing starter values.
DEFAULTS['DESTRUCTION'].update(density=500.,breakingStrength=1.)
LABELS={
 'frictionCombinePolicy':'Friction combine (native mode)', 'restitutionCombinePolicy':'Restitution combine (native mode)',
 'weldingTolerance':'Welding Tolerance','maxContactImpulse':'Maximum Contact Impulse','fractionOfClippedImpulseToApply':'Clipped Impulse Fraction',
 'massChangerCategory':'Mass Changer Category (native mode)','massChangerHeavyObjectFactor':'Heavy Object Factor',
 'softContactForceFactor':'Soft Contact Force Factor','softContactDampFactor':'Soft Contact Damping Factor',
 'disablingCollisionsBetweenCvxCvxDynamicObjectsDistance':'Dynamic Convex Collision Disable Distance',
 'fullCastSettings.minExtraSeparation':'Full Cast Extra Separation','fullCastSettings.toiExtraSeparation':'TOI Extra Separation',
 'fullCastSettings.relativeSafeDeltaTime':'Relative Safe Delta Time','fullCastSettings.absoluteSafeDeltaTime':'Absolute Safe Delta Time',
}

def coerce(value, exemplar):
    if isinstance(exemplar,bool):
        if value not in (0,1):raise ValueError('Boolean profile value required')
        return bool(value)
    if isinstance(value,bool) or not math.isfinite(float(value)):raise ValueError('Invalid physics profile value')
    if isinstance(exemplar,int):
        if int(value)!=value:raise ValueError('Integer profile value required')
        return int(value)
    return float(value)

# UI-only unlimited sentinel: never serialize -1 to hknpMaterial.
CONTACT_IMPULSE_UNLIMITED=BASE['dynamic_contact']['$.maxContactImpulse']
def impulse_ui(value):
    value=float(value)
    return -1.0 if value==CONTACT_IMPULSE_UNLIMITED else value
def impulse_native(value):
    value=float(value)
    if value==-1.0:return CONTACT_IMPULSE_UNLIMITED
    if not math.isfinite(value) or value<0 or value>3.4028234663852886e38:raise ValueError('Max Contact Impulse must be nonnegative or -1 (Unlimited)')
    return value
def field_ui(field,value):
    return impulse_ui(value) if field=='maxContactImpulse' else value
def field_native(field,value):
    return impulse_native(value) if field=='maxContactImpulse' else value
