"""V28 explicit Blender-to-compiler bridge; does not replace the old UI exporter.
Profiles are semantic JSON; bound mesh geometry is always read live.
The old UI's properties are not yet mapped to these profiles.
"""
import copy
import uuid
from .blender_data import ASSET_KEY, pack_payload, unpack_payload, store, read, write_atomic
from .blender_mesh_input import extract_objects

PREFIX='hk_v28_mesh_'
SUPPORTED={'Convex','Triangle','CompressedMesh'}


def descendants(root):
    stack=list(root.children); seen=set(); out=[]
    while stack:
        ob=stack.pop(); key=ob.as_pointer()
        if key in seen: raise ValueError('Cycle or duplicate in Havok tree')
        seen.add(key); out.append(ob); stack.extend(ob.children)
    return out


def bind_asset(root, asset, bindings, *, texts=None):
    """bindings: shape ID -> {'objects':[Mesh objects], optional 'frame':Object,
      optional 'tag':int, 'interior':0/1}. Explicit tag/interior are mandatory
      for CompressedMesh in V28; per-face tags will be wired in a later pass.
      Mesh-bound vertices/faces are removed from stored authoring inputs.
      Only descendant objects (or root frame) allowed. No name-based lookup.
    """
    if not bindings: raise ValueError('At least one live Shape binding required')
    a=copy.deepcopy(asset); specs={}; pointers={}; children=descendants(root)
    allowed={o.as_pointer() for o in children}; allowed.add(root.as_pointer())
    for sid,b in bindings.items():
        if set(b)-{'objects','frame','tag','interior'}:raise ValueError('Unknown binding key')
        s=a['shapes'][sid]; kind=s['kind']; obs=list(b['objects']); frame=b.get('frame',root)
        if kind not in SUPPORTED:raise ValueError('Unsupported live Shape: '+kind)
        if not obs or len({o.as_pointer() for o in obs})!=len(obs):raise ValueError('Empty or duplicated mesh binding')
        if frame.as_pointer() not in allowed:raise ValueError('Foreign Shape frame')
        if any(o.type!='MESH' or o.as_pointer() not in allowed or o==root for o in obs):raise ValueError('Foreign or non-mesh object')
        def pointer(ob):
            k=PREFIX+uuid.uuid4().hex; pointers[k]=ob; return k
        row={'objects':[pointer(o) for o in obs], 'frame':pointer(frame)}
        for k in ('vertices','faces','tags','interior'):s.pop(k,None)
        if kind=='CompressedMesh':
            if type(b.get('tag'))!=int or not 0<=b['tag']<=65535 or type(b.get('interior'))!=int or b['interior'] not in (0,1):
                raise ValueError('Explicit uniform native tag and interior are required')
            row.update(tag=b['tag'],interior=b['interior'])
        elif 'tag' in b or 'interior' in b:raise ValueError('Tag/interior only for CompressedMesh')
        specs[sid]=row
    payload=pack_payload('authoring',{'asset':a,'bindings':specs})
    # Validate payload before changing the root. Never resolve names to objects.
    added=[]
    try:
        for k,v in pointers.items(): root[k]=v; added.append(k)
        t=store(root,ASSET_KEY,payload,texts=texts)
    except Exception:
        for k in added:del root[k]
        raise
    # Remove old object links on a successful rebind.
    for k in list(root.keys()):
        if k.startswith(PREFIX) and k not in pointers:del root[k]
    return t


def live_asset(root,depsgraph):
    p=unpack_payload(read(root,ASSET_KEY),'authoring'); a=p['asset']; allowed={o.as_pointer() for o in descendants(root)};allowed.add(root.as_pointer())
    def obj(key):
        o=root.get(key)
        if o is None or not hasattr(o,'as_pointer') or o.as_pointer() not in allowed:
            raise ValueError('Missing or foreign bound object: '+key)
        return o
    for sid,b in p['bindings'].items():
        s=a['shapes'][sid];kind=s['kind']; obs=[obj(k) for k in b['objects']];frame=obj(b['frame'])
        if kind not in SUPPORTED:raise ValueError('Unsupported live Shape: '+kind)
        if any(o.mode!='OBJECT' for o in obs):raise ValueError('Exit Edit Mode before V28 export')
        # Evaluated frame also includes parent transformations.
        frame_matrix=frame.evaluated_get(depsgraph).matrix_world
        if frame_matrix.to_3x3().determinant()==0:raise ValueError('Singular Shape frame')
        g=extract_objects(obs,frame_matrix,depsgraph,tag_for_polygon=lambda *_: b.get('tag',65535),interior_for_triangle=lambda *_: b.get('interior',0),max_vertex_error=s.get('max_vertex_error',.001))
        if not g['vertices']:raise ValueError('Empty bound mesh')
        if kind=='Triangle':
            if len(g['vertices'])!=3 or len(g['faces'])!=1:raise ValueError('Triangle binding requires exactly one triangle')
            s['vertices']=[g['vertices'][i] for i in g['faces'][0]]
        else:
            s['vertices']=g['vertices']
            if kind=='CompressedMesh':
                for k in ('faces','tags','interior','max_vertex_error'):s[k]=g[k]
    return a


def compile_bound_asset(root,depsgraph):
    # Lazy import so NumPy/SciPy absence never breaks regular addon import.
    try:
        from .native_asset_compiler import compile_asset
    except ImportError as e:
        raise RuntimeError('V28 compiler dependency unavailable (requires compatible NumPy/SciPy): '+str(e)) from e
    a=live_asset(root,depsgraph)
    return compile_asset(a)


def export_bound_asset(root,depsgraph,path):
    raw,report=compile_bound_asset(root,depsgraph)
    write_atomic(path,raw)
    return report
