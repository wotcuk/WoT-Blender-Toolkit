"""Source-free Easy bone meshes. No automatic fracture or connections.
Legacy callers may still supply a Box or lifetime; the UI exports native physics only.
"""
import copy,json,math,uuid,struct,re
from pathlib import Path
from xml.etree import ElementTree as ET
from .havok_material_templates import TEMPLATES
from .havok_material_names import FRIENDLY_NAMES
from .native_v28.blender_fresh import DEFAULTS as D,profile
from .native_v28.native_modules import compile_modules

CONTACTS={x['id']:x['values'] for x in TEMPLATES if x['type']=='CONTACT' and x['id'] in FRIENDLY_NAMES}
DESTRUCTION={x['id']:x['values'] for x in TEMPLATES if x['type']=='DESTRUCTION' and x['id'] in FRIENDLY_NAMES}

def exported_palette(groups):
    # Identical rule to BigWorldModelExporter; no external XML selection.
    return sorted({str(name) for names in groups for name in names if 'blendbone' in str(name).lower()},reverse=True)

def resolve_palette(groups, bones, attached):
    # Physical ownership is defined by actual collision attachments, not by
    # the naming convention of the ordinary visual exporter. Visual-only
    # bones need not have a collision, and collision-only bones are valid.
    attached=list(attached)
    if not attached:raise ValueError('No collision attached to an armature bone')
    missing=set(attached)-set(bones)
    if missing:raise ValueError('Collision references missing armature bones: '+', '.join(sorted(missing)))
    if len(set(attached))!=len(attached):raise ValueError('Duplicate Easy collision on the same bone')
    return sorted(attached,reverse=True)


def visual_palette(raw):
    xml=raw if hasattr(raw,'findall') else ET.fromstring(raw)
    palettes=[tuple((n.text or '').strip() for n in rs.findall('node')) for rs in xml.findall('.//renderSet')]
    if not palettes or not palettes[0] or len(set(palettes))!=1:raise ValueError('Easy needs one consistent visual renderSet bone palette; use Pro for differing palettes')
    p=list(palettes[0]);ids={str(n.text or '').strip() for n in xml.findall('.//identifier')}
    if len(set(p))!=len(p) or not set(p)<=ids:raise ValueError('Invalid visual bone palette')
    return p

def modules(module,boxes,palette):
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,119}',module):raise ValueError('Enter a valid WoT module name')
    by={b['bone']:b for b in boxes}
    if not boxes or len(by)!=len(boxes) or len(set(palette))!=len(palette) or set(by)!=set(palette):raise ValueError('Each visual palette bone needs exactly one Easy collision box')
    def asset():return dict(name=module,shapes={},bodies={},materials={},motions={},solver=copy.deepcopy(D['solver']),allow_schema_extension=True,allow_experimental_convex_angles=True,use_polygon_hull=True,allow_experimental_rounded_mass=True)
    c=asset();d=asset();owners={};mats={};mesh=[];lifetimes=[]
    for i,bone in enumerate(palette):
        x=by[bone];key='b%d'%i;name=module if len(palette)==1 else bone
        if 'vertices' in x:
            # Region is the default native collision, not a convex approximation.
            # Point-only legacy callers have no topology: reconstruct their hull.
            from .native_v28.general_mass import region_geometry
            vertices,faces=region_geometry(x['vertices'],x.get('faces'))
            shape=dict(kind='CompressedMesh',vertices=vertices,faces=faces,tags=[65535]*len(faces),interior=[[0]*(len(f)-2) for f in faces],max_vertex_error=.001,max_penetration=float(x.get('max_penetration',D['max_penetration'])),convex_radius=float(x.get('radius',0.)),density=1.,mesh_mass_policy='solid_or_hull',mass_thickness=.001)
        else:  # V65 programmatic callers
            shape=dict(kind='Box',center=x['center'],half_extents=x['half_extents'],axes=x['axes'],max_penetration=D['max_penetration'],convex_radius=0.,density=1.)
        mt=int(x['motion_type']);mass=float(x['mass']);life=float(x.get('lifetime',0.))
        if mt not in (0,1,2) or not math.isfinite(mass) or mass<=0 or not math.isfinite(life) or life<0:raise ValueError('Invalid motion, mass or lifetime: '+bone)
        mat=x.get('material','DEFAULT');over={} if mat=='DEFAULT' else CONTACTS[mat].copy();over.update(x.get('contact',{}));mover=x.get('motion',{})
        for a,mt0 in ((c,0),(d,mt)):
            a['shapes'][key]=copy.deepcopy(shape)
            a['materials'][key]=profile(D['static_contact' if mt0==0 else 'dynamic_contact'],over)
            body=dict(D['static_body' if mt0==0 else 'dynamic_body'],name=name,shape=key,material=key,motionType=mt0,mass=-1 if mt0==0 else mass,body_flags=copy.deepcopy(D['body_flags']),motion=None)
            from .havok_collision_overrides import validate_body
            body.update(validate_body(x.get('body_collision',{})))
            if mt0:
                body.update(motion=key,positionW=1,linearVelocity=list(x['linear']),angularVelocity=list(x['angular']));a['motions'][key]=profile(D['motion'],mover)
            a['bodies'][key]=body
        oid='owner:'+key;piece=dict(id='piece',parent=None,shape=key,static_shape=dict(shape_type=0,flags=6,shape_tag=65535,user_data=0),userData=0,material=key,lodMask=0,rotation=[0,0,0,1],translation=[0,0,0],translationW=.5,bone_index=i,bone_count=len(palette),bone_label=bone)
        dm=x.get('destruction_material','DEFAULT');dov={} if dm=='DEFAULT' else DESTRUCTION[dm].copy();dov.update(x.get('destruction',{}))
        mats[key]=profile(D['fracture'],dov);owners[oid]=dict(body=key,uuid=list(struct.unpack('<4I',uuid.uuid5(uuid.NAMESPACE_URL,'easy:'+module+':'+bone).bytes)),name=name,userData=0,flags=0,controller=0,parts=[piece],connections=[])
        mesh.append((oid,'piece'));lifetimes.append(dict(bone=bone,body=name,seconds=life))
    d['destruction']=dict(world=copy.deepcopy(D['world']),materials=mats,owners=owners,meshes=[mesh],shared_bone_palette=True)
    return [dict(name=module,collision=c,physics=copy.deepcopy(c),destruction=d)],lifetimes

def compile_easy(module,boxes,palette):
    specs,lifetimes=modules(module,boxes,palette);raw,report=compile_modules(specs);return raw,report,dict(module=module,cleanup='owner_removeDebris',lifetimes=lifetimes,native_lifetime=False,per_bone_cleanup_supported=False)
