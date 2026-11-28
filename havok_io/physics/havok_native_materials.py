# SPDX-License-Identifier: MIT
"""Independent WoT Havok <-> Blender material identity and body binding logic.

No Havok SDK code incorporated. The mapper traverses actual TAGFILE ITEM references.
It never guesses material bindings by shape proximity or ITEM numbering.
"""
from .havok_stage6_codec import MeshReader
from .havok_full_graph import read_element

# Scalar fields with verified editable layouts in the local WoT ITEM reflection.
# Material properties are not the same as body gravity/mass. These are the
# reflected hknpMaterial fields which the independent scalar writer can edit.
SURFACE_FIELDS = (
    ('dynamicFriction', 'Dynamic Friction'),
    ('staticFriction', 'Static Friction'),
    ('restitution', 'Restitution'),
    ('weldingTolerance', 'Welding Tolerance'),
    ('frictionCombinePolicy', 'Friction Combine Policy'),
    ('restitutionCombinePolicy', 'Restitution Combine Policy'),
    ('maxContactImpulse', 'Max Contact Impulse'),
    ('fractionOfClippedImpulseToApply', 'Clipped Impulse Fraction'),
    ('softContactForceFactor', 'Soft Contact Force Factor'),
    ('softContactDampFactor', 'Soft Contact Damp Factor'),
    ('massChangerHeavyObjectFactor', 'Heavy Object Mass Factor'),
    ('massChangerCategory', 'Mass Changer Category'),
    ('disablingCollisionsBetweenCvxCvxDynamicObjectsDistance', 'Convex Dynamic Disable Distance'),
    ('triggerType', 'Trigger Type'),
    ('isExclusive', 'Exclusive Material'),
    ('userData', 'User Data'),
)



def _ref(node, name):
    value = node.get(name) if isinstance(node, dict) else None
    return value.get('item_ref', 0) if isinstance(value, dict) else 0


def map_collision_materials(raw):
    """Return physical shapeData ITEM -> (material ITEM, element) iff unambiguous.

    Only a body whose materialId resolves into its system's material ITEM may
    assign a material. Compound shapes are followed through typed instance
    references. Multiple conflicting body bindings are marked ambiguous.
    Non-default primitive data runs are excluded because those may override the
    body material through a shape-tag codec which is not reconstructed yet.
    """
    rd = MeshReader(raw)
    candidates = {}
    systems = []

    def walk_shape(shape_ref, matkey, visited):
        if not shape_ref or shape_ref in visited or len(visited) > 48:
            return
        visited = visited | {shape_ref}
        try:
            it = rd.item(shape_ref)
            elems = rd.read(shape_ref)
        except Exception:
            return
        if it['type'] == 'hknpCompressedMeshShape':
            for shape in elems:
                data_ref = _ref(shape, 'data')
                if data_ref:
                    candidates.setdefault(data_ref, set()).add(matkey)
        elif it['type'] == 'hknpCompoundShape':
            for shape in elems:
                refs = shape.get('instances', {}).get('elements', {})
                inst_ref = refs.get('item_ref',0) if isinstance(refs,dict) else 0
                if inst_ref:
                    try:
                        for instance in rd.read(inst_ref):
                            walk_shape(_ref(instance, 'shape'), matkey, visited)
                    except Exception:
                        pass

    for it in rd.items[1:]:
        if it['type'] != 'hknpPhysicsSystemData':
            continue
        for sys in rd.read(it['index']):
            matitem = _ref(sys, 'materials')
            bodyitem = _ref(sys, 'bodyCinfos')
            if not matitem or not bodyitem:
                continue
            try:
                mats = rd.item(matitem)
                if mats['type'] != 'hknpMaterial':
                    continue
                systems.append((it['index'], matitem, bodyitem))
                for body in rd.read(bodyitem):
                    matid = body.get('materialId', -1)
                    if not isinstance(matid, int) or matid < 0 or matid >= mats['count']:
                        continue
                    walk_shape(_ref(body, 'shape'), (matitem, matid), set())
            except Exception:
                continue

    resolved = {}
    ambiguous = {}
    for mesh in rd.meshes():
        dataref = mesh['data_item']
        choices = candidates.get(dataref, set())
        # A primitive data run with explicit per-primitive data cannot be safely
        # treated as inherited body material without decoding the tag codec.
        runref = mesh['tree'].get('primitiveDataRuns', {}).get('item_ref', 0)
        try:
            runs = rd.read(runref) if runref else []
            overrides = any(int(run.get('value',65535)) != 65535 for run in runs)
        except Exception:
            overrides = True
        if len(choices)==1 and not overrides:
            resolved[dataref] = next(iter(choices))
        else:
            ambiguous[dataref] = {'candidates':sorted(choices),'primitive_overrides':overrides}
    return {'bindings':resolved, 'unresolved':ambiguous,'systems':systems}


def material_records(raw):
    rd=MeshReader(raw)
    records=[]
    for it in rd.items[1:]:
        if it['type']!='hknpMaterial' or not it['count']:
            continue
        for el in range(it['count']):
            fields={f['path']:f for f in read_element(raw,it['index'],el,include_readonly=False)}
            record={'item':it['index'],'element':el,'values':{},'kinds':{}}
            for path,_label in SURFACE_FIELDS:
                f=fields.get(path)
                if f and f.get('editable') and f.get('value') is not None:
                    record['values'][path]=f['value']
                    record['kinds'][path]=f['kind']
            records.append(record)
    return records


def material_changes(material, originals, property_map):
    """Return semantic edits for a Blender Material-like IDProperty mapping."""
    out=[]
    for field, original in originals.items():
        key = property_map[field]
        if key not in material:
            continue
        new = material[key]
        if new != original:
            out.append((field,new))
    return out
