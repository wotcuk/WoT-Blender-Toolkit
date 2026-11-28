# -*- coding: utf-8 -*-
from __future__ import annotations
import numpy as np

_BVH = None
_BVH_SIGNATURE = None
_DIRTY = True


def mark_dirty():
    global _DIRTY
    _DIRTY = True


def ensure_collection(name="VFX_Collision"):
    import bpy
    col = bpy.data.collections.get(name)
    if col is None:
        col = bpy.data.collections.new(name)
        bpy.context.scene.collection.children.link(col)
    return col


def _signature(col):
    out = []
    for obj in col.all_objects:
        if obj.type == 'MESH':
            try:
                out.append((obj.name_full, int(obj.as_pointer()), tuple(round(float(x), 5) for row in obj.matrix_world for x in row)))
            except Exception:
                out.append((obj.name_full, 0))
    return tuple(out)


def rebuild(name="VFX_Collision"):
    global _BVH, _BVH_SIGNATURE, _DIRTY
    import bpy
    from mathutils.bvhtree import BVHTree
    col = ensure_collection(name)
    sig = _signature(col)
    verts = []
    faces = []
    depsgraph = bpy.context.evaluated_depsgraph_get()
    for obj in col.all_objects:
        if obj.type != 'MESH':
            continue
        eval_obj = obj.evaluated_get(depsgraph)
        mesh = None
        try:
            mesh = eval_obj.to_mesh()
            base = len(verts)
            mw = eval_obj.matrix_world
            verts.extend([mw @ v.co for v in mesh.vertices])
            faces.extend([[base + i for i in p.vertices] for p in mesh.polygons if len(p.vertices) >= 3])
        finally:
            try:
                if mesh is not None:
                    eval_obj.to_mesh_clear()
            except Exception:
                pass
    _BVH = BVHTree.FromPolygons(verts, faces, all_triangles=False) if verts and faces else None
    _BVH_SIGNATURE = sig
    _DIRTY = False
    return len(verts), len(faces)


def get_bvh(name="VFX_Collision"):
    global _DIRTY
    col = ensure_collection(name)
    sig = _signature(col)
    if _DIRTY or sig != _BVH_SIGNATURE:
        rebuild(name)
    return _BVH


def add_selected_to_collection(name="VFX_Collision"):
    import bpy
    col = ensure_collection(name)
    count = 0
    for obj in bpy.context.selected_objects:
        if obj.type != 'MESH':
            continue
        if obj.name not in col.objects:
            try:
                col.objects.link(obj)
            except Exception:
                continue
        count += 1
    mark_dirty()
    return count


def make_resolver(system):
    settings = getattr(system, "settings_obj", None)
    if settings is None or not bool(settings.get("wot_preview_collision", False)):
        return None

    elasticity = max(0.0, min(1.0, float(settings.get("wot_preview_collision_elasticity", 0.35))))
    offset = float(settings.get("wot_preview_collision_ground_offset", 0.0))
    collection_name = str(settings.get("wot_preview_collision_collection", "VFX_Collision"))
    use_plane = bool(settings.get("wot_preview_collision_ground_plane", False))

    try:
        bvh = get_bvh(collection_name)
    except Exception:
        bvh = None

    def resolve(ps, idx, old_local, new_local, vel_local):
        if len(idx) == 0:
            return
        try:
            m = np.asarray(ps.emitter_matrix(), dtype=np.float64)
            R = m[:3,:3]
            t = m[:3,3]
            invRT = np.linalg.inv(R).T
        except Exception:
            R = np.eye(3); t = np.zeros(3); invRT = np.eye(3)

        if ps.spec.local_particles:
            old_w = old_local @ R.T + t
            new_w = new_local @ R.T + t
            vel_w = vel_local @ R.T
        else:
            old_w = old_local.astype(np.float64, copy=False)
            new_w = new_local.astype(np.float64, copy=False)
            vel_w = vel_local.astype(np.float64, copy=False)
        hit_indices = []
        hit_pos_local = []
        hit_vel_local = []

        # Optional fast Blender Z=0 preview plane.
        if use_plane:
            crossing = (old_w[:,2] > offset) & (new_w[:,2] <= offset)
            for j in np.flatnonzero(crossing):
                a, b = old_w[j], new_w[j]
                dz = b[2] - a[2]
                u = 0.0 if abs(dz) < 1e-9 else (offset - a[2]) / dz
                u = max(0.0, min(1.0, float(u)))
                hp = a + (b-a)*u
                n = np.array([0.0,0.0,1.0])
                v = vel_w[j]
                vn = float(np.dot(v, n))
                if vn < 0.0:
                    v = v - (1.0 + elasticity) * vn * n
                hp[2] = offset
                hit_indices.append(j)
                hit_pos_local.append(((hp - t) @ invRT) if ps.spec.local_particles else hp)
                hit_vel_local.append((v @ invRT) if ps.spec.local_particles else v)

        if bvh is not None:
            from mathutils import Vector
            for j in range(len(idx)):
                a = old_w[j]; b = new_w[j]
                d = b - a
                dist = float(np.linalg.norm(d))
                if dist <= 1e-8:
                    continue
                direction = d / dist
                hit = bvh.ray_cast(Vector(a.tolist()), Vector(direction.tolist()), dist)
                loc, normal, face_idx, hit_dist = hit
                if loc is None or normal is None:
                    continue
                hp = np.asarray(loc[:], dtype=np.float64) + np.asarray(normal[:], dtype=np.float64) * offset
                n = np.asarray(normal[:], dtype=np.float64)
                nlen = np.linalg.norm(n)
                if nlen > 1e-8: n /= nlen
                v = vel_w[j]
                vn = float(np.dot(v, n))
                if vn < 0.0:
                    v = v - (1.0 + elasticity) * vn * n
                hit_indices.append(j)
                hit_pos_local.append(((hp - t) @ invRT) if ps.spec.local_particles else hp)
                hit_vel_local.append((v @ invRT) if ps.spec.local_particles else v)

        if hit_indices:
            # Last hit wins if plane + mesh both triggered for the same particle.
            dedup = {}
            for k, j in enumerate(hit_indices):
                dedup[int(j)] = k
            js = np.asarray(list(dedup.keys()), dtype=np.int64)
            ks = [dedup[int(j)] for j in js]
            particle_idx = idx[js]
            ps.pos[particle_idx] = np.asarray([hit_pos_local[k] for k in ks], dtype=np.float32)
            ps.set_bounced_velocity(particle_idx, np.asarray([hit_vel_local[k] for k in ks], dtype=np.float32))
    return resolve
