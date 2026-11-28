# -*- coding: utf-8 -*-
import bisect
import bpy
from mathutils import Matrix, Euler, Vector
import math
import json

from .constants import (
    ACTION_MARKER,ACTION_INSTANCE_ID,ACTION_TARGET_UUID,ACTION_SEQUENCE_UUID,
    ACTION_LAYER,ACTION_DURATION,ACTION_TARGET_KIND,NLA_PREFIX,FRAME_ORIGIN,
)
from .schema import layer_name
from .resource import active_state, instance_id, source_path
from .transforms import (
    bw_transform_values,bw_values_to_matrix,bw_matrix_to_bl,bl_matrix_to_bw,
    property_key,bw_rotation_dict,
)


def _action_name(prefab_name, model_or_target, layer, sequence_uuid):
    # State names such as opening/closing/opened are commonly reused by several
    # BW::SequenceComponent owners in the same prefab. Sequence UUID is therefore
    # part of the Blender Action identity; otherwise those independent states
    # overwrite each other's metadata and F-Curves.
    seq_tag = str(sequence_uuid or '')[:8] or 'no-seq'
    return 'PREFAB %s | %s | %s | seq_%s' % (
        prefab_name, model_or_target, layer, seq_tag
    )


def _action(prefab_name,target_name,layer,instance_id,sequence_uuid,target_uuid,duration,kind):
    # First prefer an already-existing Action by its real serialized identity.
    # This also preserves a user-renamed Blender Action.
    for existing in bpy.data.actions:
        try:
            if (
                existing.get(ACTION_MARKER)
                and existing.get(ACTION_INSTANCE_ID) == instance_id
                and existing.get(ACTION_SEQUENCE_UUID) == sequence_uuid
                and existing.get(ACTION_LAYER) == layer
                and existing.get(ACTION_TARGET_UUID) == target_uuid
            ):
                existing.use_fake_user = True
                existing[ACTION_DURATION] = float(duration or 0.0)
                existing[ACTION_TARGET_KIND] = kind
                return existing
        except Exception:
            pass

    base = _action_name(prefab_name,target_name,layer,sequence_uuid)
    name = base
    suffix = 2
    while bpy.data.actions.get(name) is not None:
        name = '%s [%d]' % (base, suffix)
        suffix += 1

    act=bpy.data.actions.new(name=name)
    act.use_fake_user=True
    act[ACTION_MARKER]=True
    act[ACTION_INSTANCE_ID]=instance_id
    act[ACTION_TARGET_UUID]=target_uuid
    act[ACTION_SEQUENCE_UUID]=sequence_uuid
    act[ACTION_LAYER]=layer
    act[ACTION_DURATION]=float(duration or 0.0)
    act[ACTION_TARGET_KIND]=kind
    return act


def _fc(action,path,index):
    c=action.fcurves.find(path,index=index)
    return c or action.fcurves.new(data_path=path,index=index)


def _insert(action,path,idx,frame,value,interp='LINEAR'):
    p=_fc(action,path,idx).keyframe_points.insert(frame,float(value),options={'FAST'})
    p.interpolation=interp
    if interp=='BEZIER':
        p.handle_left_type='AUTO'; p.handle_right_type='AUTO'
    return p


def _key_value(k):
    return k.get('value',{}).get('__cvalue__')


def _interp_name(key_type):
    if key_type=='Step': return 'CONSTANT'
    if key_type=='CubicBezier': return 'BEZIER'
    return 'LINEAR'


def _sorted_scalar_keys(parameter,track_start=0.0):
    out=[]
    for k in parameter.get('keys',[]) or []:
        v=_key_value(k)
        if isinstance(v,(int,float)):
            out.append((float(track_start)+float(k.get('time',0.0) or 0.0),float(v),k.get('type','Linear')))
    out.sort(key=lambda x:x[0]); return out


def _sorted_rotation_keys(parameter,track_start=0.0):
    out=[]
    for k in parameter.get('keys',[]) or []:
        v=bw_rotation_dict(_key_value(k))
        if v is not None:
            out.append((float(track_start)+float(k.get('time',0.0) or 0.0),v,k.get('type','SpecialRotation')))
    out.sort(key=lambda x:x[0]); return out


def _eval_scalar(keys,t,base):
    if not keys: return base
    if t<=keys[0][0]: return keys[0][1] if abs(t-keys[0][0])<1e-6 else base
    if t>=keys[-1][0]: return keys[-1][1]
    times=[x[0] for x in keys]
    i=bisect.bisect_right(times,t)-1
    a=keys[i]; b=keys[i+1]
    if a[2]=='Step' or b[0]<=a[0]: return a[1]
    u=(t-a[0])/(b[0]-a[0])
    return a[1]+(b[1]-a[1])*u


def _eval_rotation(keys,t,base):
    if not keys: return dict(base)
    if t<=keys[0][0]: return dict(keys[0][1] if abs(t-keys[0][0])<1e-6 else base)
    if t>=keys[-1][0]: return dict(keys[-1][1])
    times=[x[0] for x in keys]
    i=bisect.bisect_right(times,t)-1
    a=keys[i]; b=keys[i+1]
    if a[2]=='Step' or b[0]<=a[0]: return dict(a[1])
    u=(t-a[0])/(b[0]-a[0])
    return {k:a[1][k]+(b[1][k]-a[1][k])*u for k in a[1]}


def _track_channels(track,node):
    base=bw_transform_values((node.get('components') or {}).get('cgf::TransformComponent') or {})
    scalar={}; rotation=[]; times=set()
    start=float(track.get('startTime',0.0) or 0.0)
    types_by_time={}
    for p in track.get('parameters',[]) or []:
        if p.get('component')!='cgf::TransformComponent': continue
        pk=property_key(p)
        if pk=='rotation':
            rotation=_sorted_rotation_keys(p,start)
            for t,v,typ in rotation: times.add(t); types_by_time[t]=typ
        elif pk in base:
            ks=_sorted_scalar_keys(p,start); scalar[pk]=ks
            for t,v,typ in ks: times.add(t); types_by_time[t]=typ
    return base,scalar,rotation,sorted(times),types_by_time


def _matrix_at(base,scalar,rotation,t):
    vals=dict(base)
    for k,keys in scalar.items(): vals[k]=_eval_scalar(keys,t,base[k])
    if rotation:
        br={k:base[k] for k in ('rotation.x','rotation.y','rotation.z')}
        vals.update(_eval_rotation(rotation,t,br))
    return bw_values_to_matrix(vals)


def _start_at_node(node):
    return isinstance((node.get('components') or {}).get('BW::StartAtNodeTransformComponent'),dict)


def _matrix_at_from_model_rest(rest_local_bl, base, scalar, rotation, t):
    """Apply only Sequence-authored channels over the model's true node rest transform.

    BW::StartAtNodeTransformComponent means the CGF Transform starts from the model node,
    not from every serialized Transform field.  This matters for F135 lower_support:
    only position.y is animated, so its model-rest rotation must remain intact.
    """
    rest_bw=bl_matrix_to_bw(rest_local_bl)
    loc, quat, scale = rest_bw.decompose()
    loc=Vector(loc); scale=Vector(scale)

    # Override only explicitly animated scalar channels.
    axis_index={'x':0,'y':1,'z':2}
    for key,keys in scalar.items():
        if key.startswith('position.'):
            axis=key.rsplit('.',1)[1]
            loc[axis_index[axis]]=_eval_scalar(keys,t,loc[axis_index[axis]])
        elif key.startswith('scale.'):
            axis=key.rsplit('.',1)[1]
            scale[axis_index[axis]]=_eval_scalar(keys,t,scale[axis_index[axis]])

    # If Sequence explicitly animates rotation, use its editor Euler values.
    # Otherwise preserve the exact model node rest orientation.
    if rotation:
        br={k:base[k] for k in ('rotation.x','rotation.y','rotation.z')}
        rv=_eval_rotation(rotation,t,br)
        rot=Euler((
            __import__('math').radians(rv['rotation.x']),
            __import__('math').radians(rv['rotation.y']),
            __import__('math').radians(rv['rotation.z']),
        ),'XYZ').to_matrix().to_4x4()
    else:
        rot=quat.to_matrix().to_4x4()

    return Matrix.Translation(loc) @ rot @ Matrix.Diagonal((scale.x,scale.y,scale.z,1.0))


def _ensure_nla_library(obj,action,layer):
    if not obj.animation_data: obj.animation_data_create()
    name=NLA_PREFIX+layer
    for tr in obj.animation_data.nla_tracks:
        if tr.name==name and any(s.action==action for s in tr.strips): return
    tr=obj.animation_data.nla_tracks.new(); tr.name=name; tr.mute=True
    try: tr.strips.new(layer,int(FRAME_ORIGIN),action)
    except Exception: pass


def _native_hinge_axis(rotation):
    """Which serialized angle is the authored hinge? None for multi-axis clips."""
    if not rotation:
        return None
    first = rotation[0][1]
    spread = {k: max(abs(float(row[1][k]) - float(first[k])) for row in rotation)
              for k in ('rotation.x', 'rotation.y', 'rotation.z')}
    moving = [k for k in spread if spread[k] > 1.0e-5]
    return moving[0] if len(moving) == 1 else None


def _bone_euler_hinge_keys(rest, base, scalar, rotation, times, use_model_rest):
    """Use original native hinge keys and identify a safe Blender Euler order.

    A fixed 'XZY' order is NOT safe for bones with rotated rest matrices.
    Search Blender's six native Euler orders without adding an intermediate
    keyframe. If none reproduces the sampled authored rotation path reliably,
    return None rather than corrupting the transform.
    """
    native_axis = _native_hinge_axis(rotation)
    if native_axis is None:
        return None
    if len(times) != len(rotation) or any(abs(t - r[0]) > 1.0e-5
                                              for t, r in zip(times, rotation)):
        return None

    inv_rest = rest.inverted()
    def pose_quat(t):
        if use_model_rest:
            bw = _matrix_at_from_model_rest(rest, base, scalar, rotation, t)
        else:
            bw = _matrix_at(base, scalar, rotation, t)
        return (inv_rest @ bw_matrix_to_bl(bw)).decompose()[1]

    best_order = None
    for order in ('XYZ', 'XZY', 'YXZ', 'YZX', 'ZXY', 'ZYX'):
        chosen_keys = []
        error_sum = 0.0
        prev = None
        for index, t in enumerate(times):
            q = pose_quat(t)
            current = q.to_euler(order, prev) if prev is not None else q.to_euler(order)
            current = [float(v) for v in current]
            if prev is None:
                chosen = current
            else:
                a = times[index - 1]
                delta = abs(float(rotation[index][1][native_axis]) -
                            float(rotation[index-1][1][native_axis]))
                limit = min(12, int(math.ceil(delta / 360.0)) + 2)
                best = None
                # Only add whole revolutions to the Euler representation.
                # Quaternion endpoints and original native key times stay fixed.
                options = [tuple(current)]
                for axis in range(3):
                    for turn in range(-limit, limit + 1):
                        if turn:
                            vals = current[:]
                            vals[axis] += turn * 2.0 * math.pi
                            options.append(tuple(vals))
                targets = [(fraction,
                            pose_quat(a + fraction * (t - a)))
                           for fraction in (0.19, 0.37, 0.61, 0.83)]
                for vals in options:
                    err = 0.0
                    for fraction, actual in targets:
                        intermediate = Euler(
                            tuple(prev[j] + fraction * (vals[j] - prev[j])
                                  for j in range(3)), order).to_quaternion()
                        err += 1.0 - min(1.0, abs(intermediate.dot(actual)))
                    dist = sum((vals[j] - prev[j])**2 for j in range(3))
                    rank = (round(err, 12), dist)
                    if best is None or rank < best[0]:
                        best = (rank, vals)
                chosen = list(best[1])
                error_sum += best[0][0]
            chosen_keys.append(chosen)
            prev = Euler(chosen, order)
        if best_order is None or error_sum < best_order[0]:
            best_order = (error_sum, order, chosen_keys)
    # A highly non-Euler-compatible native track should keep its original
    # quaternion import. It cannot be reconstructed exactly from sparse Euler
    # keys without changing the authored animation.
    if best_order is None or best_order[0] > 1.0e-4:
        return None
    return best_order[1], best_order[2]


def _remember_euler_mode(action, prefix, order):
    try:
        raw = action.get('wot_prefab_euler_modes', '{}')
        mapping = json.loads(raw) if isinstance(raw, str) else {}
        if not isinstance(mapping, dict):
            mapping = {}
        mapping[prefix] = order
        action['wot_prefab_euler_modes'] = json.dumps(mapping)
    except Exception:
        pass


def _write_object_action(obj,action,track,node,fps):
    base,scalar,rotation,times,types=_track_channels(track,node)
    if not times: return 0
    # C(X,Y,Z)->(X,Z,Y) changes handedness. Native BW XYZ Euler
    # becomes Blender XZY Euler (-X,-Z,-Y); DO NOT convert via quaternion,
    # as that erases authored +360/-540 turns before Blender can display them.
    obj.rotation_mode = 'XZY' if rotation else 'QUATERNION'
    if rotation:
        _remember_euler_mode(action, '', 'XZY')
    for t in times:
        m=bw_matrix_to_bl(_matrix_at(base,scalar,rotation,t))
        loc,quat,scale=m.decompose()
        frame=FRAME_ORIGIN+t*fps
        typ=_interp_name(types.get(t,'Linear'))
        for i,v in enumerate(loc): _insert(action,'location',i,frame,v,typ)
        if rotation:
            raw = _eval_rotation(rotation, t, rotation[0][1])
            eul = (-math.radians(raw['rotation.x']),
                   -math.radians(raw['rotation.z']),
                   -math.radians(raw['rotation.y']))
            for i,v in enumerate(eul): _insert(action,'rotation_euler',i,frame,v,'LINEAR')
        else:
            for i,v in enumerate((quat.w,quat.x,quat.y,quat.z)):
                _insert(action,'rotation_quaternion',i,frame,v,'LINEAR')
        for i,v in enumerate(scale): _insert(action,'scale',i,frame,v,typ)
    return len(times)


def _bone_rest_local(arm,bone_name):
    b=arm.data.bones.get(bone_name)
    if b is None: return None
    if b.parent: return b.parent.matrix_local.inverted() @ b.matrix_local
    return b.matrix_local.copy()


def _write_bone_action(arm,bone_name,action,track,node,fps):
    pbone=arm.pose.bones.get(bone_name)
    rest=_bone_rest_local(arm,bone_name)
    if pbone is None or rest is None: return 0
    base,scalar,rotation,times,types=_track_channels(track,node)
    if not times: return 0
    use_model_rest = _start_at_node(node)
    euler_result = _bone_euler_hinge_keys(rest, base, scalar, rotation, times,
                                         use_model_rest) if rotation else None
    euler_mode = euler_result[0] if euler_result is not None else None
    euler_keys = euler_result[1] if euler_result is not None else None
    pbone.rotation_mode = euler_mode if euler_mode else 'QUATERNION' 
    qname=bone_name.replace('\\','\\\\').replace('"','\\"')
    prefix='pose.bones["%s"]' % qname
    if euler_mode is not None:
        _remember_euler_mode(action, prefix, euler_mode)
    use_model_rest=_start_at_node(node)
    for t in times:
        if use_model_rest:
            local_bw=_matrix_at_from_model_rest(rest,base,scalar,rotation,t)
        else:
            local_bw=_matrix_at(base,scalar,rotation,t)
        local_bl=bw_matrix_to_bl(local_bw)
        basis=rest.inverted() @ local_bl
        loc,quat,scale=basis.decompose()
        frame=FRAME_ORIGIN+t*fps
        typ=_interp_name(types.get(t,'Linear'))
        for i,v in enumerate(loc): _insert(action,prefix+'.location',i,frame,v,typ)
        if euler_keys is not None:
            values = euler_keys[times.index(t)]
            for i,v in enumerate(values):
                _insert(action,prefix+'.rotation_euler',i,frame,v,'LINEAR')
        else:
            for i,v in enumerate((quat.w,quat.x,quat.y,quat.z)):
                _insert(action,prefix+'.rotation_quaternion',i,frame,v,'LINEAR')
        for i,v in enumerate(scale): _insert(action,prefix+'.scale',i,frame,v,typ)
    return len(times)


def import_sequence(prefab_name,instance_id,sequence_owner,sequence_data,node_index,target_bindings,fps,report):
    sequence_uuid=sequence_owner.get('uuid','')
    created=[]
    for li,layer in enumerate(sequence_data.get('layers',[]) or []):
        lname=layer_name(layer,li); duration=float(layer.get('duration',0.0) or 0.0)
        arm_actions={}; obj_actions={}
        for track in layer.get('tracks',[]) or []:
            uid=track.get('object'); binding=target_bindings.get(uid); node=node_index.get(uid)
            if binding is None or node is None: continue
            if binding['kind']=='bone':
                arm=binding['armature']; bone=binding['bone']
                key=id(arm)
                act=arm_actions.get(key)
                if act is None:
                    act=_action(prefab_name,binding['model_name'],lname,instance_id,sequence_uuid,binding['model_uuid'],duration,'ARMATURE')
                    arm_actions[key]=act
                n=_write_bone_action(arm,bone,act,track,node,fps)
                if n: report.append('ANIM %s: %s.%s (%d keys)'%(lname,binding['model_name'],bone,n))
            elif binding['kind']=='object':
                obj=binding['object']; key=id(obj)
                act=obj_actions.get(key)
                if act is None:
                    act=_action(prefab_name,obj.name,lname,instance_id,sequence_uuid,uid,duration,'OBJECT')
                    obj_actions[key]=act
                n=_write_object_action(obj,act,track,node,fps)
                if n: report.append('ANIM %s: object %s (%d keys)'%(lname,obj.name,n))
        for act in arm_actions.values():
            for b in target_bindings.values():
                if b.get('kind')=='bone' and b.get('armature') is not None and b['armature'].get('wot_prefab_model_owner_uuid')==act.get(ACTION_TARGET_UUID):
                    _ensure_nla_library(b['armature'],act,lname); break
            created.append(act)
        for uid,act in [(a.get(ACTION_TARGET_UUID),a) for a in obj_actions.values()]:
            b=target_bindings.get(uid)
            if b and b.get('object'): _ensure_nla_library(b['object'],act,lname)
            created.append(act)
    return created

# ---------------------------------------------------------------------------
# Live creation/rebinding helpers used by the prefab editor
# ---------------------------------------------------------------------------

def _find_action(instance_id, sequence_uuid, layer, target_uuid):
    for act in bpy.data.actions:
        try:
            if (act.get(ACTION_MARKER) and
                    act.get(ACTION_INSTANCE_ID) == instance_id and
                    act.get(ACTION_SEQUENCE_UUID) == sequence_uuid and
                    act.get(ACTION_LAYER) == layer and
                    act.get(ACTION_TARGET_UUID) == target_uuid):
                return act
        except Exception:
            pass
    return None


def _target_prefix(live):
    if live and live.get('kind') == 'BONE':
        bone = live.get('bone')
        if bone is None:
            return None
        qname = bone.name.replace('\\', '\\\\').replace('"', '\\"')
        return 'pose.bones["%s"]' % qname
    return ''


def _track_absolute_frames(track, fps):
    frames = set()
    start = float(track.get('startTime', 0.0) or 0.0)
    for par in track.get('parameters', []) or []:
        if par.get('component') != 'cgf::TransformComponent':
            continue
        for key in par.get('keys', []) or []:
            frames.add(float(FRAME_ORIGIN) + (start + float(key.get('time', 0.0) or 0.0)) * fps)
    return frames


def _remove_frames_from_action(action, prefix, frames, eps=0.0005):
    if action is None or not frames:
        return 0
    removed = 0
    for fc in list(action.fcurves):
        if prefix and not fc.data_path.startswith(prefix):
            continue
        for kp in list(fc.keyframe_points):
            x = float(kp.co.x)
            if any(abs(x - f) <= eps for f in frames):
                try:
                    fc.keyframe_points.remove(kp)
                    removed += 1
                except Exception:
                    pass
        try:
            fc.update()
        except Exception:
            pass
    return removed


def remove_live_track_keys(root_obj, data, sequence_uuid, layer, track):
    """Remove Blender keys authored by one serialized Transform track.

    This is used before changing a track target. It removes the exact absolute
    key times from the old live target, rather than deleting the whole state
    Action. Therefore another disjoint track can target the same GameObject.
    """
    from .live_edit import resolve_node_binding

    uid = track.get('object') or ''
    live = resolve_node_binding(root_obj, uid)
    if not live:
        return 0

    iid = instance_id(root_obj)
    target_uuid = uid
    if live.get('kind') == 'BONE':
        target_uuid = live.get('model_uuid') or uid
    action = _find_action(iid, sequence_uuid, layer, target_uuid)
    if action is None:
        return 0

    sc = bpy.context.scene
    fps = float(sc.render.fps) / float(sc.render.fps_base or 1.0)
    return _remove_frames_from_action(
        action, _target_prefix(live), _track_absolute_frames(track, fps)
    )


def ensure_live_track(root_obj, sequence_uuid, layer_name_text, track_index):
    """Create/update Blender Action data for one Sequence Transform track.

    A newly-added track no longer stays as ``parameters=[]`` / "animation data
    missing". Once it has Transform parameters this function writes those keys
    into the same Blender Action/NLA representation used by imported tracks.
    """
    import os
    from .raw_storage import load_raw_prefab
    from .schema import find_layer, index_game_objects
    from .live_edit import resolve_node_binding

    data = load_raw_prefab(root_obj)
    layer = find_layer(data, sequence_uuid, layer_name_text)
    if layer is None:
        return 0
    tracks = layer.get('tracks', []) or []
    if track_index < 0 or track_index >= len(tracks):
        return 0
    track = tracks[track_index]
    node = index_game_objects(data['objects']).get(track.get('object'))
    if node is None:
        return 0

    # Only Transform parameters become Blender Action curves. Other component
    # parameters remain editable as Sequence component/property keys in N-panel.
    if not any(p.get('component') == 'cgf::TransformComponent'
               for p in (track.get('parameters') or [])):
        return 0

    live = resolve_node_binding(root_obj, track.get('object'))
    if not live:
        return 0

    sc = bpy.context.scene
    fps = float(sc.render.fps) / float(sc.render.fps_base or 1.0)
    duration = float(layer.get('duration', 0.0) or 0.0)
    iid = instance_id(root_obj)
    source = source_path(root_obj) or ''
    prefab_name = os.path.splitext(os.path.basename(source))[0] or root_obj.name

    if live.get('kind') == 'BONE':
        arm = live.get('armature')
        bone = live.get('bone')
        if arm is None or bone is None:
            return 0
        target_uuid = live.get('model_uuid') or track.get('object')
        action = _find_action(iid, sequence_uuid, layer_name_text, target_uuid)
        if action is None:
            action = _action(
                prefab_name, arm.name, layer_name_text, iid, sequence_uuid,
                target_uuid, duration, 'ARMATURE'
            )
        _remove_frames_from_action(
            action, _target_prefix(live), _track_absolute_frames(track, fps)
        )
        count = _write_bone_action(arm, bone.name, action, track, node, fps)
        _ensure_nla_library(arm, action, layer_name_text)
        active_seq, active_layer = active_state(root_obj)
        if active_seq == sequence_uuid and active_layer == layer_name_text:
            if not arm.animation_data:
                arm.animation_data_create()
            arm.animation_data.action = action
        return count

    obj = live.get('object')
    if obj is None:
        return 0
    target_uuid = track.get('object')
    action = _find_action(iid, sequence_uuid, layer_name_text, target_uuid)
    if action is None:
        action = _action(
            prefab_name, obj.name, layer_name_text, iid, sequence_uuid,
            target_uuid, duration, 'OBJECT'
        )
    _remove_frames_from_action(
        action, '', _track_absolute_frames(track, fps)
    )
    count = _write_object_action(obj, action, track, node, fps)
    _ensure_nla_library(obj, action, layer_name_text)
    active_seq, active_layer = active_state(root_obj)
    if active_seq == sequence_uuid and active_layer == layer_name_text:
        if not obj.animation_data:
            obj.animation_data_create()
        obj.animation_data.action = action
    return count
