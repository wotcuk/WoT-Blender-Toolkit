# -*- coding: utf-8 -*-
"""Vehicle descriptor transforms and collision-client resource discovery.

No Blender dependency: both the placement and discovery rules are testable.
The original *.havok bytes remain untouched; transforms belong to the imported
armature, not to any packed collision vertex.
"""
import os
import re

_NUMBER = re.compile(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?')
_EXTRA_TOKENS = ('track', 'tread', 'caterpillar', 'belt', 'sprocket', 'idler', 'roadwheel', 'road_wheel', 'wheel', 'roller')


def _vector3(text):
    numbers = _NUMBER.findall(str(text or '').replace(',', ' '))
    if len(numbers) < 3:
        return None
    return tuple(float(x) for x in numbers[:3])


def _node_values(root, path):
    node = root.find(path) if root is not None else None
    if node is None:
        return ()
    # Unpacked WoT XML can express an array as text or child elements.
    values = [float(x) for x in _NUMBER.findall(' '.join(node.itertext()).replace(',', ' '))]
    return tuple(tuple(values[i:i+3]) for i in range(0, len(values)-2, 3))


def descriptor_offsets(root, chassis_name, turret_name, gun_name, turret_slot=0):
    """Return cumulative (hull, turret, gun) XYZ in WoT descriptor space.

    The selected turret's gunPosition (NOT guns/<gun>/position) is the
    gun attachment coordinate. The latter is absent in normal WoT XML.
    """
    zero=(0.0,0.0,0.0)
    def add(a,b):return tuple(a[i]+b[i] for i in range(3))
    def get(path):
        vs=_node_values(root,path)
        return vs[0] if vs else None
    hull=get('chassis/%s/hullPosition' % chassis_name) or zero
    positions=_node_values(root,'hull/turretPositions')
    turret=positions[min(max(int(turret_slot),0),len(positions)-1)] if positions else zero
    tp='turrets0/%s/'%turret_name
    # WoT field is turret.gunPosition, independent of selected gun model.
    gun=(get(tp+'gunPosition') or
         get(tp+'guns/%s/gunPosition'%gun_name) or
         get(tp+'guns/%s/position'%gun_name) or zero)
    return hull,add(hull,turret),add(add(hull,turret),gun)


def is_track_resource(filename):
    """Conservative filename classification, NOT a claim about file existence."""
    stem=os.path.splitext(os.path.basename(str(filename)))[0].casefold()
    return any(token in stem for token in _EXTRA_TOKENS)


def discovered_track_paths(rows, prefix, excluded=()):
    """Keep only .havok tracks/wheels found in the virtual collision folder.

    Alternately named Turret_XX/Gun_XX/Chassis_XX variants are not imported.
    """
    base=prefix.rstrip('/')+'/'
    out=[]
    seen={str(x).casefold() for x in excluded}
    for row in rows:
        if row.get('is_dir'):continue
        path=str(row.get('path','')).replace('\\','/')
        if not path.casefold().startswith(base.casefold()) or not path.casefold().endswith('.havok'):
            continue
        rel=path[len(base):]
        if not is_track_resource(rel):continue
        key=path.casefold()
        if key not in seen:
            out.append(path);seen.add(key)
    return sorted(out, key=str.casefold)


TANK_PARTS = ('Chassis', 'Hull', 'Turret', 'Gun')

def selected_tank_parts(scene):
    return {p for p in TANK_PARTS if getattr(scene, 'wot_havok_import_'+p.lower(), True)}


def chassis_candidates(rows, prefix, model='', variant=0):
    """Exact descriptor variant or a numbered split chassis.

    WoT uses unpadded suffixes (Chassis_0, Chassis_1, ...) for independent
    collision resources, and padded suffixes (Chassis_01, ...) for selected
    variants. Never import every padded variant as a split chassis.
    """
    base=prefix.rstrip('/')+'/'
    available={}
    for row in rows:
        if row.get('is_dir'):continue
        path=str(row.get('path','')).replace('\\','/')
        if not path.casefold().startswith(base.casefold()):continue
        rel=path[len(base):]
        if '/' in rel or not rel.casefold().endswith('.havok'):continue
        available[rel[:-6].casefold()]=path
    model=str(model or '').strip().casefold()
    # If a specific descriptor model is available, it is authoritative,
    # except an explicitly numbered member of a known unpadded split set.
    def split(stem):
        pat=re.compile(re.escape(stem)+r'_(0|[1-9][0-9]*)$')
        matches=[(int(m.group(1)),path) for key,path in available.items() if (m:=pat.fullmatch(key))]
        return [path for _,path in sorted(matches)]
    if model and model in available:
        m=re.fullmatch(r'(.+)_(0|[1-9][0-9]*)',model)
        if m:
            parts=split(m.group(1))
            if len(parts)>1 and (m.group(1)+'_0') in available:return parts
        return [available[model]]
    for stem in dict.fromkeys(x for x in (model,'chassis') if x):
        if stem in available:return [available[stem]]
        parts=split(stem)
        if parts:return parts
        key=stem+'_%02d'%(int(variant)+1)
        if key in available:return [available[key]]
    return []
