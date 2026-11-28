"""Pro draft mass policy: 0 = automatic, positive = explicit kg."""
import math

def part_mass(ob,region=-1):
    key='hk_pro_part_mass' if region<0 else 'hk_pro_surface_mass_%d'%region
    value=float(ob.get(key,0.0)) if ob is not None else 0.0
    if not math.isfinite(value) or value<0:raise ValueError('Part mass must be finite and nonnegative (0 = Auto): '+getattr(ob,'name',''))
    return value
