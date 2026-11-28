"""Source-independent edits over a migrated imported scene. No bpy dependency."""
import copy,json,math
ROOT='hk_v30_rigid_settings'
NODE='hk_v30_rigid_node'
JOINTS='hk_v61_joint_edits'

def is_live(root):return root is not None and ROOT in root

def fields(ob):return json.loads(ob.get('hk_editor_fields','{}'))

def set_motion(ob,mode):
    mt={'STATIC':0,'KEYFRAMED':1,'DYNAMIC':2}[mode];f=fields(ob)
    if any(k not in f for k in ('motionType','mass',*[v+'[%d]'%i for v in ('linearVelocity','angularVelocity') for i in range(3)])):
        raise ValueError('Body is missing required editable fields')
    if any(c.get('hk_editor_kind')=='PIECE' for c in ob.children_recursive):raise ValueError('Changing a Fracture resource to rigid requires ownership migration')
    mass=float(ob[f['mass']]);updates={f['motionType']:mt}
    if mt and (not math.isfinite(mass) or mass<=0):updates[f['mass']]=1.
    if not mt:
        for v in ('linearVelocity','angularVelocity'):
            for i in range(3):updates[f[v+'[%d]'%i]]=0.
    # Do not rewrite hk_editor_record: it is the native baseline used by collect().
    for k,v in updates.items():ob[k]=v
    ob['hk_v61_motion_edit']=True

def joint_key(owner,c):
    return json.dumps([owner,c.get('source_index'),*c['pieces']],separators=(',',':'))

def connection_override(root,owner,c):
    edits=json.loads(root.get(JOINTS,'{}'));change=edits.get(joint_key(owner,c),{})
    mode=change.get('mode',root.get('hk_author_import_connection_policy','explicit'))
    if mode=='delete':return None,mode
    if mode not in ('explicit','auto'):raise ValueError('Unknown connection mode')
    result=copy.deepcopy(c)
    if mode=='explicit':
        for k in ('pivots',):
            if k in change:result['local_plane'][k]=copy.deepcopy(change[k])
        for k in ('inertia_xx','inertia_yy','angular_elasticities'):
            if k in change:result['explicit_profile'][k]=copy.deepcopy(change[k])
    elif 'half_width' in change:result['auto_physics']['half_width']=change['half_width']
    return result,mode
