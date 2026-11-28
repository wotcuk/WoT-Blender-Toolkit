"""V73: visual/physics resource export for an explicitly linked visual armature.
No guessed module labels or changes to physics or animation data.  A fragment
is emitted only when a single destruction module drives the exported palette.
"""
from pathlib import Path
from xml.etree import ElementTree as ET
import os, re, shutil, tempfile
from contextlib import contextmanager

def visual_armature(ob):
    from . import havok_easy_ui as easy
    root=easy.native_easy_root(ob)
    if root is not None:
        arm=getattr(root,'hk_easy_visual_owner',None)
        return arm if arm is not None and easy.linked_pro(arm)==root else None
    return easy.armature(ob)


def linked_armature(ob):
    from . import havok_easy_ui as easy
    arm=visual_armature(ob)
    return arm if arm is not None and (easy.linked_pro(arm) is not None or easy.boxes(arm)) else None


def stem_of(path):
    name=Path(path).name
    for ext in ('.temp_model','.visual_processed','.primitives_processed','.model','.havok'):
        if name.lower().endswith(ext):
            name=name[:-len(ext)];break
    return safe_name(name)


def safe_name(name):
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,119}',name) or name.endswith('.') or name in ('.','..'):
        raise ValueError('Invalid resource name: '+str(name))
    if name.split('.')[0].upper() in ('CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))):
        raise ValueError('Reserved Windows resource name: '+name)
    return name


def clean_resource_dir(value):
    value=str(value).replace('\\','/').strip()
    if value.startswith('/') or ':' in value or any(c in value for c in '<>"|?*\x00'):
        raise ValueError('Resource directory must be relative to WoT res/res_mods')
    parts=value.rstrip('/').split('/') if value.rstrip('/') else []
    if any(p in ('','.','..') or p.endswith((' ','.')) for p in parts):
        raise ValueError('Invalid resource directory: '+value)
    return '/'.join(parts)


def resource_dir(path, override=''):
    if override.strip():return clean_resource_dir(override)
    folder=str(Path(path).parent).replace('\\','/').rstrip('/')
    parts=folder.split('/');low=[p.lower() for p in parts]
    if 'res_mods' in low:
        idx=len(low)-1-low[::-1].index('res_mods')
        return clean_resource_dir('/'.join(parts[idx+2:]))
    if 'res' in low:
        idx=len(low)-1-low[::-1].index('res')
        return clean_resource_dir('/'.join(parts[idx+1:]))
    # Same convention as existing manual visual export outside the game tree.
    return clean_resource_dir(parts[-1]) if parts and parts[-1] else ''


def resource_ref(folder,name):
    return '/'.join(x for x in (folder,name) if x)


def fragment_base(stem,module):
    return 'havok/'+safe_name(stem)+'__'+safe_name(module)+'.hkt'


def visual_palette(path):
    root=ET.parse(path).getroot()
    sets=[tuple((n.text or '').strip() for n in rs.findall('node')) for rs in root.findall('renderSet')]
    if not sets or not sets[0] or len(set(sets))!=1:
        raise ValueError('Automatic HKT export needs one common visual bone palette')
    if len(set(sets[0]))!=len(sets[0]):raise ValueError('Duplicate visual bone names')
    return sets[0]


def physics_binding(raw):
    from .native_v28 import WoT_Havok_Serializer_V1 as ser
    from .native_v28.blender_destruction_import import inspect
    from .native_v28.native_modules import inventory
    model=ser.decode(raw)
    modules=inventory(model)
    plans=[p for p in inspect(model) if p['palettes']]
    if len(modules)!=1 or len(plans)!=1 or len(plans[0]['palettes'])!=1:
        raise ValueError('Automatic HKT export needs a single module with one bound visual mesh. Export complex modules separately.')
    p=plans[0];labels=[]
    pieces={x['id']:x for o in p['owners'] for x in o['parts']}
    for i,slot in enumerate(p['palettes'][0]):
        piece=pieces.get(slot['piece'])
        if not piece or i not in piece['bone_indices']:
            raise ValueError('Unresolved native visual bone slot '+str(i))
        names=[x['name'] for x in piece['properties'] if x['type']=='hknpDestructionShapeName' and x.get('name')]
        if len(names)!=1:raise ValueError('Native bone name is missing or ambiguous at slot '+str(i))
        labels.append(names[0])
    return safe_name(p['name']),tuple(labels)


def make_fragment(stage,stem,module,folder,expected_palette):
    """Write a real HKT-named visual pair, not a dangling .model reference."""
    stage=Path(stage);base=fragment_base(stem,module)
    model=ET.parse(stage/(stem+'.model')).getroot()
    main_ref=resource_ref(folder,stem)
    if model.findtext('nodefullVisual')!=main_ref:
        raise ValueError('Main model resource path mismatch')
    if tuple(visual_palette(stage/(stem+'.visual_processed')))!=tuple(expected_palette):
        raise ValueError('Exported visual bone palette differs from native Havok binding')
    target=stage/base;target.parent.mkdir(parents=True,exist_ok=True)
    frag=ET.Element('root');ET.SubElement(frag,'nodefullVisual').text=resource_ref(folder,base)
    bounds=model.find('visibilityBox')
    if bounds is not None:frag.append(bounds)
    ET.ElementTree(frag).write(str(target)+'.model',encoding='utf-8',xml_declaration=True)
    v=ET.parse(stage/(stem+'.visual_processed'))
    v.getroot().tag=target.name+'.visual_processed'
    # Keep renderSets, skeleton, texture resource paths and section IDs exactly as exported.
    v.write(str(target)+'.visual_processed',encoding='utf-8',xml_declaration=True)
    shutil.copyfile(stage/(stem+'.primitives_processed'),str(target)+'.primitives_processed')
    return [base+ext for ext in ('.model','.visual_processed','.primitives_processed')]


def publish(stage,output,relpaths):
    """Publish only listed files; restore existing files if replacement fails."""
    stage=Path(stage);output=Path(output);done=[]
    backup=stage/'_backup';backup.mkdir()
    for rel in relpaths:
        if not (stage/rel).is_file():raise ValueError('Missing staged file '+rel)
        p=output/rel
        if p.exists() and not p.is_file():raise ValueError('Not a file: '+str(p))
    try:
        for i,rel in enumerate(relpaths):
            dest=output/rel;dest.parent.mkdir(parents=True,exist_ok=True)
            old=backup/str(i) if dest.exists() else None
            if old is not None:os.replace(dest,old)
            done.append((dest,old))
            os.replace(stage/rel,dest)
    except BaseException:
        for dest,old in reversed(done):
            if old is not None:os.replace(old,dest)
            elif dest.exists():dest.unlink()
        raise


def export_physics(context,arm,path):
    from . import havok_easy_ui as easy, export_armature
    from .native_v28.blender_data import write_atomic
    from .havok_timeline_motion import require_stopped
    require_stopped()
    if context.mode!='OBJECT':raise ValueError('Exit Edit/Pose Mode before export')
    linked=easy.linked_pro(arm)
    if linked is not None:
        return export_armature(context,linked,file_path=str(path))
    raw,report,count=easy.build(context,arm)
    write_atomic(path,raw)
    return report


def bound_bone_indices(palette, bones):
    """Map real armature bones to their nearest physical ancestor (including self)."""
    index={name:i for i,name in enumerate(palette)}
    names=set(bones.keys())
    out={}
    for name in names:
        bone=bones[name]
        while bone is not None:
            if bone.name in index:
                out[name]=index[bone.name];break
            bone=bone.parent
    return out


def physical_vertex_weights(groups, group_map, rigid_slot=None):
    """Combine mapped group influences, preserving relative weights. No fake slot zero."""
    weights={}
    for group in groups:
        slot=group_map.get(group.group)
        if slot is not None and group.weight>0:
            weights[slot]=weights.get(slot,0.)+float(group.weight)
    if not weights:
        return [(rigid_slot,1.)] if rigid_slot is not None else []
    best=sorted(weights.items(),key=lambda x:(-x[1],x[0]))[:3]
    total=sum(w for _,w in best)
    return [(i,w/total) for i,w in best]


def physical_nodes(palette):
    """HKT skin driven by the native palette, not by the tank animation tree.
    Generated Easy bodies and pieces use identity bind transforms. Their
    coordinates are already expressed in the common physics asset frame.
    """
    def identity():
        return [[1.,0.,0.,0.],[0.,1.,0.,0.],[0.,0.,1.,0.],[0.,0.,0.,1.]]
    root_name='Scene Root'
    while root_name in palette:root_name='_'+root_name
    return {root_name: {'matrix':identity(), 'children': {
        name:{'matrix':identity(),'children':{}} for name in palette}}}

@contextmanager
def rest_export_pose(context, arm):
    """Evaluate both collision and render meshes in the same reference pose.
    Do not modify actions, keyframes, NLA, bone matrices or modifiers.
    Restore the setting even if compilation or texture export fails.
    """
    old=arm.data.pose_position
    try:
        if old!='REST':arm.data.pose_position='REST'
        context.view_layer.update()
        yield
    finally:
        if arm.data.pose_position!=old:arm.data.pose_position=old
        context.view_layer.update()


def export_dynamic_visual(context,arm,meshes,filepath,export_info):
    """Export one named Havok and its actual HKT-named visual/primitives pair.
    The chosen directory is the parent of havok/, not havok/ itself.
    Existing files are only replaced after all core validation succeeds.
    """
    from ..export_bw_primitives import BigWorldModelExporter
    from .havok_timeline_motion import require_stopped
    require_stopped()
    if context.mode!='OBJECT':raise ValueError('Exit Edit/Pose Mode before export')
    if not meshes:raise ValueError('No visual meshes on the linked armature')
    stem=stem_of(filepath);output=Path(filepath).resolve().parent
    folder=resource_dir(output/(stem+'.havok'))
    frag_folder=resource_ref(folder,'havok')
    output.mkdir(parents=True,exist_ok=True)
    with rest_export_pose(context,arm), tempfile.TemporaryDirectory(prefix='.hk_dynamic_',dir=output) as tmp:
        stage=Path(tmp);havok=stage/(stem+'.havok')
        report=export_physics(context,arm,havok)
        if report.get('compatibility_warning'):
            raise ValueError('Dynamic Visual export needs native Havok: '+report['compatibility_warning'])
        module,palette=physics_binding(havok.read_bytes())
        if len(palette)>86:raise ValueError('HKT 8-bit skin indices support at most 86 physical bones per render palette')
        binding=bound_bone_indices(palette,arm.data.bones)
        warnings=export_info.setdefault('wot_hkt_warnings',[])
        unbound=sorted(set(arm.data.bones.keys())-set(binding))
        no_visual=sorted(set(palette)-set(arm.data.bones.keys()))
        if unbound:warnings.append('Visual bones without physics binding (unused nodes omitted): '+', '.join(unbound))
        if no_visual:warnings.append('Physics slots with no matching visual bone (kept in palette): '+', '.join(no_visual))
        base=fragment_base(stem,module);target=stage/base
        target.parent.mkdir(parents=True,exist_ok=True)
        # Export under the final HKT name from the start, including primitive
        # container name, visual XML root and resource references.
        from . import havok_easy_ui as easy
        physical_root=easy.linked_pro(arm)
        if physical_root is None:physical_root=arm
        root_matrix=physical_root.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
        info=dict(export_info,export_models=True,export_textures=True,
                  nodes=physical_nodes(palette),wot_hkt_root_matrix=root_matrix,
                  wot_hkt_armature=arm,
                  wot_hkt_native_basis=False,
                  wot_hkt_warnings=export_info.setdefault("wot_hkt_warnings",[]),
                  wot_bundle_resource_dir=frag_folder,
                  wot_texture_resource_dir=frag_folder,
                  wot_texture_output_dir=str(target.parent),
                  wot_hkt_palette=palette,wot_hkt_bone_indices=binding)
        BigWorldModelExporter().export(meshes,str(target)+'.temp_model',info)
        vp=Path(str(target)+'.visual_processed');mp=Path(str(target)+'.model')
        pp=Path(str(target)+'.primitives_processed')
        if not pp.is_file() or not pp.stat().st_size:raise ValueError('Missing HKT primitives')
        if visual_palette(vp)!=palette:raise ValueError('Exported visual bone palette differs from native Havok binding')
        model=ET.parse(mp).getroot();expected=resource_ref(folder,base)
        if model.findtext('nodefullVisual')!=expected:raise ValueError('HKT model resource path mismatch')
        # Native fragment descriptor: keep nodefullVisual and visibilityBox,
        # not the ordinary tank model flag / LOD fields.
        frag=ET.Element('root');ET.SubElement(frag,'nodefullVisual').text=expected
        bounds=model.find('visibilityBox')
        if bounds is not None:frag.append(bounds)
        ET.ElementTree(frag).write(mp,encoding='utf-8',xml_declaration=True)
        paths=[stem+'.havok']+[base+ext for ext in ('.model','.visual_processed','.primitives_processed')]
        # Textures created by the existing exporter use the same final resource
        # folder. Do not overwrite unrelated imported texture directories.
        paths.extend(sorted(p.relative_to(stage).as_posix() for p in target.parent.glob('*.dds') if p.is_file()))
        publish(stage,output,paths)
    return paths
