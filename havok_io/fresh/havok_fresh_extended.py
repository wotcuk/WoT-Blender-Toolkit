# SPDX-License-Identifier: MIT
"""2020.2 extended-source TAG0 export protection for WoT/ARES.

Uses the existing *source-backed Normal* writer when exact native collision
structures cannot be synthesized by the convex-only Fresh writer. Preserves
compressed mesh trees, compound child instances, static/keyframed/other Body
records and unknown ITEMs. Does not claim independent compressed-mesh synthesis.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from .havok_stage6_codec import MeshReader
from .havok_editor_graph import ref
from .havok_tag0_compact import all_item_references


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _shape_graph(rd, shape_id, visiting=None, depth=0):
    """Conservative typed shape traversal: never infer missing native pointers."""
    if not shape_id:
        return {"kind": "NULL", "children": []}
    if depth > 64:
        raise ValueError('Havok shape nesting exceeds safety limit')
    if visiting is None:
        visiting = frozenset()
    if shape_id in visiting:
        raise ValueError('Cyclic collision shape reference: %d' % shape_id)
    if not 0 < shape_id < len(rd.items):
        raise ValueError('Collision shape ITEM outside bounds: %d' % shape_id)
    item = rd.item(shape_id)
    if item['count'] != 1:
        raise ValueError('Collision shape ITEM must contain one object: %d' % shape_id)
    name = item['type']
    row = rd.read(shape_id)[0]
    children = []
    if name == 'hknpCompoundShape':
        instances = ref(row.get('instances', {}), 'elements')
        if instances:
            for instance in rd.read(instances):
                child = ref(instance, 'shape')
                if child:
                    children.append(_shape_graph(rd, child, visiting | {shape_id}, depth+1))
    elif name == 'hknpCompressedMeshShape':
        # Codec4/BVH state is opaque native data and must NEVER be rewritten
        # through the Fresh convex-hull serializer.
        data = ref(row, 'data')
        if not data or not 0 < data < len(rd.items):
            raise ValueError('Compressed mesh lacks shapeData ITEM: %d' % shape_id)
    return {'kind': name, 'children': children}


def inventory(raw):
    """Read *all* physics systems and live body->collision-shape chains."""
    rd = MeshReader(raw)
    all_item_references(rd)  # TYPE-driven validation of ALL ITEM pointers
    root = rd.read(1)
    if rd.item(1)['type'] != 'hkRootLevelContainer' or len(root) != 1:
        raise ValueError('Not a canonical WoT TAG0 root')
    entries = ref(root[0], 'namedVariants')
    modules = len(rd.read(entries)) if entries else 0
    physics = []
    shape_counts = {}
    body_count = 0
    for item in rd.items[1:]:
        if item['type'] != 'hknpPhysicsSystemData':
            continue
        for elem, system in enumerate(rd.read(item['index'])):
            bodies_ref = ref(system, 'bodyCinfos')
            bodies = rd.read(bodies_ref) if bodies_ref else []
            details = []
            for i, body in enumerate(bodies):
                shape = _shape_graph(rd, ref(body, 'shape'))
                mt = int(body.get('motionType', -1))
                details.append({'index': i, 'motion_type': mt, 'shape': shape})
                body_count += 1
                def count_shapes(s):
                    shape_counts[s['kind']] = shape_counts.get(s['kind'], 0)+1
                    for sub in s['children']:
                        count_shapes(sub)
                count_shapes(shape)
            physics.append({'system_item': item['index'], 'system_element': elem,
                            'body_array': bodies_ref, 'bodies': details})
    if not physics:
        raise ValueError('No native hknpPhysicsSystemData found')
    return {'sha256': _sha(raw), 'bytes': len(raw),
            'type_chunk_sha256': _sha(raw[rd.sections['TYPE']['header_offset']:rd.sections['TYPE']['end_offset']]),
            'module_count': modules, 'physics_systems': physics,
            'physics_system_count': len(physics), 'body_count': body_count,
            'shape_type_counts': shape_counts,
            'compressed_mesh_records': sum(1 for it in rd.items if it['type']=='hknpCompressedMeshShape' and it['count']),
            'collision_meshes': sum(1 for _ in rd.meshes())}


def verify_preservation(original, exported):
    """Reject dropped Bodies, changed collision shape types or broken references.

    Normal can edit scalar physics values and rebuild supported mesh vertices,
    so compressed mesh *contents* are not compared byte-for-byte. Identity and
    hierarchy of existing Body/shape TYPE records must survive, however.
    """
    before = inventory(original)
    after = inventory(exported)
    if before['type_chunk_sha256'] != after['type_chunk_sha256']:
        raise ValueError('Extended export unexpectedly changed TAG0 TYPE schema')
    if before['module_count'] != after['module_count']:
        raise ValueError('Extended export lost a named Havok module')
    before_sys = {(s['system_item'], s['system_element']): s for s in before['physics_systems']}
    after_sys = {(s['system_item'], s['system_element']): s for s in after['physics_systems']}
    for key, old in before_sys.items():
        current = after_sys.get(key)
        if current is None:
            raise ValueError('Extended export removed physics system '+repr(key))
        if len(current['bodies']) < len(old['bodies']):
            raise ValueError('Extended export dropped native Body in system '+repr(key))
        for idx, prev in enumerate(old['bodies']):
            now = current['bodies'][idx]
            if prev['motion_type'] != now['motion_type']:
                raise ValueError('Motion type changed without verified converter: '+repr((key,idx)))
            if prev['shape'] != now['shape']:
                raise ValueError('Source collision shape topology changed: '+repr((key,idx)))
    if after['collision_meshes'] < before['collision_meshes']:
        raise ValueError('Native compressed collision mesh inventory shrank')
    if after['compressed_mesh_records'] < before['compressed_mesh_records']:
        raise ValueError('Native hknpCompressedMeshShape ITEM was discarded')
    return {'source_sha256': before['sha256'], 'output_sha256': after['sha256'],
            'source_physics_systems': before['physics_system_count'],
            'output_physics_systems': after['physics_system_count'],
            'source_bodies': before['body_count'], 'output_bodies': after['body_count'],
            'source_compressed_shapes': before['compressed_mesh_records'],
            'output_compressed_shapes': after['compressed_mesh_records'],
            'shape_types': after['shape_type_counts'],
            'preservation': 'TYPE pointers, module count, Body types, shape topology and collision mesh counts checked',
            'limitation': ('SOURCE_EXTENDED preserves imported native structures. Does not create '
                           'new CompressedMeshShape BVH, nor convert a Body to keyframed motion type.')}


def export_source_extended(root, filepath):
    """Opt-in Blender path for complex native resources, safe-commit on success.

    Runs the existing full source-backed Normal builder in a temporary output,
    validates every old Body/shape, then commits atomically. It does not call
    build_fresh() or flatten imported collision meshes into convex Part hulls.
    """
    from . import core, havok_normal
    child_meshes = [o for o in root.children if o.type == 'MESH' and o.get('wot_havok_normal_mesh')]
    if len(child_meshes) > 1:
        raise ValueError('Source Extended export: ambiguous Normal collision mesh')
    source_owner = child_meshes[0] if child_meshes else root
    if not source_owner.get('wot_havok_stored_source_text'):
        raise ValueError('SOURCE_EXTENDED requires a genuine imported Havok with preserved native source. '
                         'Use Fresh for purely authored convex models.')
    original = core._load_embedded_source(source_owner)
    before = inventory(original)
    target = Path(filepath).resolve()
    if target.suffix.lower() != '.havok':
        raise ValueError('Extended TAG0 output must end in .havok')
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.ares_ext_', suffix='.havok', dir=str(target.parent))
    os.close(fd)
    temp_meta = Path(temporary+'.manifest.json')
    try:
        # Existing native writer handles compressed BVH refit, scalar editor
        # profiles and ordinary convex edits while retaining other ITEMs.
        manifest = havok_normal.export_normal(root, temporary)
        generated = Path(temporary).read_bytes()
        validation = verify_preservation(original, generated)
        if target.is_file():
            digest = _sha(target.read_bytes())[:12]
            backup = Path(str(target)+'.'+digest+'.bak')
            if not backup.exists():
                shutil.copy2(str(target),str(backup))
        os.replace(temporary, str(target))
        manifest['extended_native'] = validation
        manifest['export_mode'] = 'SOURCE_EXTENDED'
        Path(str(target)+'.manifest.json').write_text(json.dumps(manifest, indent=2, ensure_ascii=False),encoding='utf8')
        return manifest
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
        if temp_meta.is_file():
            temp_meta.unlink()
