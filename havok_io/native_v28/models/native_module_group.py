"""Pro module-local palette and independent Body assembly. No Blender mutation."""
import copy,re


def name_of(body):
    node=getattr(body,'parent',None)
    while node is not None:
        if node.get('hk_editor_kind')=='MODULE':return str(node.get('hk_module_name',''))
        node=getattr(node,'parent',None)
    return None


def local_palette(entries,requests,rigid=False):
    """Normalize one Body's global requested slots for the existing local compiler.
    Preserve AUTO as None in requests, then assign at module assembly.
    """
    explicit={};auto=[]
    for p in entries:
        value=p.get('bone_index')
        if value==-2:continue
        if value is None or int(value)<0:auto.append([p]);continue
        idx=int(value)
        if idx!=value:raise ValueError('Bone Index must be an integer')
        if idx in explicit and not rigid:raise ValueError('Duplicate Fracture Bone Index '+str(idx))
        explicit.setdefault(idx,[]).append(p)
    for i,(want,ps) in enumerate(list(sorted(explicit.items()))+[(None,x) for x in auto]):
        requests.append(want)
        for p in ps:p['bone_index']=i
    return entries


def merge_bodies(name,items,append_rigid):
    """One module, one native scene, one global MeshInfo palette. Preserve Body physics.
    items: (compiled semantic module, requested global slots, Body label).
    A single Body uses the old byte-identical path.
    """
    if len(items)==1:return items[0][0]
    if not items:raise ValueError('Empty module '+name)
    mods=[x[0] for x in items];out={'name':name};has_d=any('destruction' in m for m in mods)
    requests=[(i,j,want) for i,(_,req,_) in enumerate(items) for j,want in enumerate(req)]
    explicit=[v for _,_,v in requests if v is not None]
    n=len(requests)
    if len(set(explicit))!=len(explicit):raise ValueError(name+': Bone Index is shared by different Bodies; select Auto or unique module-wide slots')
    if set(explicit)-set(range(n)):raise ValueError(name+': Bone Index must be dense 0..'+str(n-1)+' across the whole module')
    free=iter(sorted(set(range(n))-set(explicit)))
    slots={(i,j):v if v is not None else next(free) for i,j,v in requests}
    palette=[None]*n;owners={};materials={};world=None
    for role in ('collision','physics','destruction'):
        if role=='destruction' and not has_d:continue
        base=next((m[role] for m in mods if role in m),None)
        if base is None:continue
        target=copy.deepcopy(base);target.pop('destruction',None)
        for k in ('shapes','materials','motions','bodies'):target[k]={}
        # Physics scene includes unbound collision-only Bodies too.
        for i,(mod,req,label) in enumerate(items):
            if role in mod:source=copy.deepcopy(mod[role])
            elif role=='destruction':source=copy.deepcopy(mod['physics'])
            else:continue
            prefix='body%d:'%i
            # A module's native body names must be unique even for two Fracture proxies.
            for j,b in enumerate(source['bodies'].values()):b['name']=label if j==0 else label+'_'+str(j)
            for k in ('allow_experimental_auto_connection','pro_piece_metadata','allow_experimental_rounded_mass'):
                if source.get(k):target[k]=True
            append_rigid(target,source,prefix)
            if role!='destruction' or 'destruction' not in source:continue
            d=source['destruction']
            if world is None:world=copy.deepcopy(d['world'])
            elif world!=d['world']:raise ValueError('Incompatible destruction world settings')
            local_meshes=d.get('meshes',[])
            if len(local_meshes)!=(1 if req else 0) or (req and len(local_meshes[0])!=len(req)):raise ValueError('Unexpected local Body palette')
            for k,v in d['materials'].items():materials[prefix+k]=v
            for oid,o in d['owners'].items():
                o['body']=prefix+o['body'];o['name']=label
                for p in o['parts']:
                    if p['shape'] is not None:p['shape']=prefix+p['shape']
                    if p['material'] is not None:p['material']=prefix+p['material']
                    if 'bone_index' in p:
                        old=p['bone_index'];new=sorted(slots[i,j] for j in p.get('bone_indices',[old]))
                        p.update(bone_index=new[0],bone_count=n)
                        if len(new)>1:p['bone_indices']=new
                        else:p.pop('bone_indices',None)
                        if re.fullmatch(r'b\d+_BlendBone',p.get('bone_label','')):p['bone_label']='b%d_BlendBone'%new[0]
                owners[prefix+oid]=o
            for j,(oid,pid) in enumerate(local_meshes[0] if local_meshes else []):palette[slots[i,j]]=(prefix+oid,pid)
        if role=='destruction':
            if any(x is None for x in palette):raise ValueError('Incomplete module bone palette')
            target['destruction']=dict(world=world,materials=materials,owners=owners,meshes=[palette] if palette else [],shared_bone_palette=bool(palette))
            # In a mixed scene only actual fracture owners require extra metadata;
            # do not add V86 metadata to already validated rigid owners.
            target['pro_piece_metadata_owners']=[oid for oid in owners if mods[int(oid.split(':',1)[0][4:])].get('destruction',{}).get('pro_piece_metadata')]
        out[role]=target
    return out
