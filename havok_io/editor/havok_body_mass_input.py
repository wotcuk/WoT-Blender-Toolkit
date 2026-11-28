"""Single source of truth for authored Body mass, without a Blender dependency."""
import json
import math


def body_mass(body, default=10.0):
    """The mapped live editor value wins over legacy Fresh overrides.

    Old projects without a mapped field retain their legacy override.
    The caller decides whether a nonpositive static sentinel is acceptable.
    """
    fields = json.loads(body.get('hk_editor_fields', '{}'))
    values = json.loads(body.get('hk_editor_record', '{}')).get('values', {})
    key = fields.get('mass')
    if key and key in body:
        value = body[key]
    elif key and 'mass' in values:
        value = values['mass']
    else:
        value = body.get('hk_fresh_mass', values.get('mass', default))
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('Body mass must be finite')
    return value
