# SPDX-License-Identifier: MIT
"""Section-spanning Havok vertex identity and consistent Blender snapshot edits.

Only *same underlying ITEM array element* means shared. Coincident positions do
not imply sharing. No bpy dependency. This module does not create new Havok shapes.
"""
from collections import defaultdict
from .havok_blender_bridge import extract_section, f32
from .havok_stage6_codec import MeshReader


def source_aliases(raw):
    reader = MeshReader(raw)
    out = {}
    for m in reader.meshes():
        for si in range(len(m['sections'])):
            try:
                section = extract_section(reader, m, si)
                slots = list(reader.slots(m, si))
            except (ValueError, RuntimeError):
                continue
            key = (m['data_item'], m['element'], si)
            out[key] = {
                'aliases': [(s['ref_item'], s['index']) for s in slots],
                'vertices': section['vertices'],
            }
    return out


def reconcile(raw, snapshots, tolerance=0.00001):
    """Mirror moves/deletions of an originally shared physical vertex.

    snap['vertex_orig_ids'] contains 1-based vertex identity in imported section,
    or 0 for a newly created vertex. Updates only duplicates *present in the
    exported scene*. Shared deletions require every source owner to be present.
    """
    original = source_aliases(raw)
    docs = {(int(o['data_item']), int(o['element']), int(o['section'])): o
            for o in snapshots}
    if len(docs) != len(snapshots):
        raise ValueError('A source section occurs more than once in export')
    grouped = defaultdict(list)
    for key, spec in original.items():
        for ix, alias in enumerate(spec['aliases']):
            grouped[alias].append((key, ix, spec['vertices'][ix]))
    # Aliases with one usage cannot propagate, even if geometrically coincident.
    linked = {a: users for a, users in grouped.items() if len(users) > 1}
    decisions = {}
    for alias, users in linked.items():
        present = []; deleted = []
        for key, ix, baseline in users:
            snap = docs.get(key)
            if snap is None:
                continue
            ids = snap.get('vertex_orig_ids')
            if ids is None:
                # Old .blend files may not have original-vertex identity. These
                # can only export unchanged vertex counts without safe alias delete.
                if len(snap['vertices']) != len(original[key]['vertices']):
                    raise ValueError('Reimport this Havok before deleting shared vertices (stable vertex IDs missing)')
                ids = list(range(1, len(snap['vertices']) + 1))
            where = {val:i for i,val in enumerate(ids) if val > 0}
            if ix+1 not in where:
                deleted.append(key)
                continue
            cur = snap['vertices'][where[ix+1]]
            if any(abs(f32(cur[k]) - baseline[k]) > tolerance for k in range(3)):
                present.append((key, where[ix+1], tuple(float(x) for x in cur), True))
            else:
                present.append((key, where[ix+1], tuple(float(x) for x in cur), False))
        if deleted:
            # Avoid changing a shared pool if an owning section was never imported.
            absent = [key for key,_,_ in users if key not in docs]
            if absent:
                raise ValueError('Shared vertex was deleted but owning sections are not exported: '+str(absent[:3]))
            decisions[alias] = ('delete', None)
            continue
        edited = [rec for rec in present if rec[3]]
        if not edited:
            continue
        desired = edited[0][2]
        for _,_,pt,_ in edited[1:]:
            if any(abs(pt[k]-desired[k]) > tolerance for k in range(3)):
                raise ValueError('Conflicting positions for a shared physical Havok vertex: ITEM %d index %d' % alias)
        decisions[alias] = ('move', desired)
    deletion_count = 0; move_count = 0
    # Apply deletions by index descending, and remap face indices. Deleting an
    # orphaned vertex in Blender also deletes polygons containing it.
    for key, snap in docs.items():
        aliases = original.get(key, {}).get('aliases', [])
        ids = snap.get('vertex_orig_ids')
        if ids is None:
            ids = list(range(1, len(snap['vertices'])+1))
            snap['vertex_orig_ids'] = ids
        id_to_current = {val: i for i,val in enumerate(ids) if val > 0}
        removed = {id_to_current[orig_ix+1]
                   for orig_ix, alias in enumerate(aliases)
                   if alias in decisions and decisions[alias][0]=='delete'
                   and orig_ix+1 in id_to_current}
        needs_prune = bool(removed) or any(alias in decisions and decisions[alias][0]=='delete' for alias in aliases)
        if needs_prune:
            old_to_new={}; verts=[]; newids=[]
            for i, pos in enumerate(snap['vertices']):
                if i not in removed:
                    old_to_new[i]=len(verts);verts.append(pos);newids.append(ids[i])
            faces=[tuple(old_to_new[v] for v in face)
                   for face in snap['faces'] if all(v in old_to_new for v in face)]
            if len(faces)==0:
                raise ValueError('Shared vertex deletion would empty section %s; empty sections not supported yet' % (key,))
            # Removing polygons may orphan previously used local slots. A
            # Havok section exposes only slots referenced by its primitives.
            # Discard orphaned local vertices when a section is structurally
            # resized; this is also what Blender's Delete Vertices does.
            referenced={v for face in faces for v in face}
            dense={old:new for new,old in enumerate(sorted(referenced))}
            snap['vertices']=[verts[i] for i in sorted(referenced)]
            snap['vertex_orig_ids']=[newids[i] for i in sorted(referenced)]
            snap['faces']=[tuple(dense[v] for v in face) for face in faces]
            deletion_count+=len(removed)
        id_to_current={val:i for i,val in enumerate(snap['vertex_orig_ids']) if val>0}
        for orig_ix,alias in enumerate(aliases):
            action=decisions.get(alias)
            if action is None or action[0]!='move':continue
            index=id_to_current.get(orig_ix+1)
            if index is not None:
                snap['vertices'][index]=action[1]
                move_count+=1
    return {'linked_storage_records':len(linked), 'synchronized_vertex_occurrences':move_count,
            'removed_vertex_occurrences':deletion_count, 'shared_movements':sum(x[0]=='move' for x in decisions.values()),
            'shared_deletions':sum(x[0]=='delete' for x in decisions.values())}
