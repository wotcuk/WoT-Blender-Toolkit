"""V29 live semantic inventory of Normal Import editor records.
No bpy dependency. No source file or raw DATA access. Not an export operator.

Read existing UI properties, preserving complete reflected rows alongside the
logical profile links. Geometry/ownership edits are collected as pending, not
silently serialized. The snapshot is never mutated; values are read on demand.
"""
import json
import math
import struct
from .blender_data import load_native
from .blender_authoring import descendants

NODE_TYPES = {'BODY':'hknpPhysicsSystemData::ExtendedBodyCinfo',
              'MOTION':'hknpMotionProperties','MATERIAL':'hknpMaterial',
              'PIECE':'hkndFracturePiece'}
PROFILE_TYPES = {'CONTACT':'hknpMaterial','MOTION':'hknpMotionProperties','DESTRUCTION':'hkFreeListArrayElement'}
PROFILE_FIELDS = {'CONTACT':{'dynamicFriction','staticFriction','restitution'},
                  'DESTRUCTION':{'density','destructionRadius','elasticity','breakingStrength','yieldStrength'}}
NONNEGATIVE = {'density','destructionRadius','elasticity','breakingStrength','yieldStrength',
               'dynamicFriction','staticFriction','linearDamping','angularDamping','maxLinearSpeed','maxAngularSpeed'}

def identity(item, element):
    if type(item) is not int or type(element) is not int or item<=0 or element<0:
        raise ValueError('Invalid native row identity')
    return item,element

def native_row(model, ident, expected=None):
    i,e=ident;r=model['records'].get(i)
    if r is None or not 0<=e<r['count']:raise ValueError('Missing native row %s'%(ident,))
    typ=model['types'][r['type']]['name']
    if expected and typ!=expected:raise ValueError('Unexpected native row type %s for %s'%(typ,ident))
    out={}
    for (_,w,k,p,sub),col in zip(model['layouts'][r['type']],r['columns']):
        if col is None:continue
        v=col[e];name=model['types'][sub]['name'];signed=k=='int' and bool(model['types'][sub]['resolved_format']&512)
        value=v
        if k=='float_bits':
            if w==2 and name in ('hkHalf','hkHalf16'):value=struct.unpack('<f',struct.pack('<I',v<<16))[0]
            elif w in (4,8):value=struct.unpack('<f' if w==4 else '<d',v.to_bytes(w,'little'))[0]
            else:value=None
            if value is not None and not math.isfinite(value):value=None
        elif k=='bool':value=bool(v)
        out[p]={'kind':k,'type':name,'width':w,'signed':signed,'value':value,'bits':v}
    return out

def field_bits(desc,value):
    k,w=desc['kind'],desc['width']
    if k=='bool':
        if type(value) is not bool:raise ValueError('Boolean required')
        return int(value)
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value):raise ValueError('Invalid scalar value')
    if k=='int':
        if int(value)!=value:raise ValueError('Integral value required')
        return int.from_bytes(int(value).to_bytes(w,'little',signed=desc['signed']),'little',signed=desc['signed'])
    if k=='float_bits':
        if w==2 and desc['type'] in ('hkHalf','hkHalf16'):return int.from_bytes(struct.pack('<f',value)[2:],'little')
        if w in (4,8):return int.from_bytes(struct.pack('<f' if w==4 else '<d',value),'little')
    raise ValueError('Unsupported scalar field kind '+k)

def _json(ob,key,default):return json.loads(ob.get(key,default))

def _id(key):return '%d:%d'%key

def _value(row,path):return row['$.'+path]['value']

def collect(root,model=None,*,resolve_region_contacts=False):
    """Return live rows, logical profile assignments and pending edits.
    The result is an intermediate inventory, not native_asset_compiler input.
    Unknown native fields retain exact bits; UI fields are overlays, not copies.
    """
    if model is None:model=load_native(root)
    nodes={}; profiles={}; pending=[]; changes={}; shapes=[]; surfaces=[]; groups=[]
    def warn(code,**fields):pending.append(dict(code=code,**fields))
    def overlay(ident,row,path,base,now,where):
        p='$.'+path;d=row.get(p)
        if d is None or d['kind'] not in ('int','bool','float_bits'):
            raise ValueError('Unmapped editor field %s %s'%(ident,path))
        if field_bits(d,base)!=d['bits']:raise ValueError('Editor baseline differs from native %s %s'%(ident,path))
        if now==base:return
        if path in NONNEGATIVE and now<0:raise ValueError('Negative '+path)
        if path=='restitution' and not 0<=now<=1:raise ValueError('Restitution outside [0,1]')
        if path=='mass' and now<=0:raise ValueError('Body mass must be positive')
        bits=field_bits(d,now);key=(*ident,p)
        if key in changes and changes[key]['bits']!=bits:raise ValueError('Conflicting editor values for %s %s'%(ident,path))
        changes[key]={'item':ident[0],'element':ident[1],'path':p,'value':now,'bits':bits,'source':where}
    def read_node(ob,kind,rec):
        ident=identity(rec.get('item'),rec.get('element'));key=(kind,*ident)
        if key in nodes:raise ValueError('Duplicated native node '+str(key))
        row=native_row(model,ident,NODE_TYPES[kind]);values=rec.get('values',{});fields=_json(ob,'hk_editor_fields','{}')
        if set(fields)!=set(values):raise ValueError('Editor field map differs from baseline '+str(key))
        for path,prop in fields.items():
            if prop not in ob:raise ValueError('Missing live editor property '+prop)
            now=ob[prop]
            if path=='motionType' and now!=values[path]:
                if not (root.get('hk_v30_rigid_settings') and ob.get('hk_v61_motion_edit') and type(now)==int and now in (0,1,2)) and (not rec.get('motion_switchable') or type(now)!=int or now not in (0,2)):
                    raise ValueError('Unsupported motion conversion')
            overlay(ident,row,path,values[path],now,'node')
        saved=ob.get('hk_editor_transform')
        if saved and hasattr(ob,'matrix_basis'):
            current=[list(r) for r in ob.matrix_basis];previous=json.loads(saved)
            if current!=previous:warn('transform_pending',node=list(key),matrix=current)
        if ob.get('hk_author_label') is not None:warn('name_pending',node=list(key))
        nodes[key]={'id':_id(ident),'kind':kind,'name':rec.get('name',''),'row':row,'links':{},'record':rec}
        return key
    obs=descendants(root)
    for ob in obs:
        kind=ob.get('hk_editor_kind')
        if not ob.get('wot_havok_editor_node') and not ob.get('wot_havok_surface_editor'):continue
        if ob.get('wot_havok_import_group')!=root.get('wot_havok_import_group'):raise ValueError('Foreign editor object')
        if ob.get('hk_author_draft'):
            warn('draft_pending',name=ob.name,kind=kind);continue
        rec=_json(ob,'hk_editor_record','{}')
        if kind in NODE_TYPES:read_node(ob,kind,rec)
        elif kind=='CONVEX':
            sid=rec.get('shape')
            if sid not in model['records']:raise ValueError('Missing native Shape')
            shapes.append({'item':sid,'type':model['types'][model['records'][sid]['type']]['name'],'object':ob,'record':rec})
        elif kind in ('INSTANCE','COMPOUND_GROUP','SURFACE_GROUP'):groups.append({'kind':kind,'object':ob,'record':rec})
        if ob.get('wot_havok_surface_editor'):
            surfaces.append({'object':ob,'sections':_json(ob,'hk_editor_section_owners','[]')})
    if len(nodes)!=root.get('hk_editor_graph_count',len(nodes)):warn('node_count_changed',expected=root.get('hk_editor_graph_count'),actual=len(nodes))
    if len(shapes)!=root.get('hk_editor_preview_count',len(shapes)):warn('shape_count_changed',expected=root.get('hk_editor_preview_count'),actual=len(shapes))
    catalog=_json(root,'hk_profiles_v43','{}');links=_json(root,'hk_profile_links_v43','{}')
    if root.get('hk_profile_catalog_error'):warn('profile_catalog_unresolved',message=root['hk_profile_catalog_error'])
    if not catalog and nodes:warn('profile_catalog_empty')
    numbers=set()
    for pid,p in catalog.items():
        kind=p['kind'];num=p['number']
        if kind not in PROFILE_TYPES or type(num) is not int or num in numbers:raise ValueError('Invalid profile catalog identity')
        numbers.add(num)
        if p.get('deleted'):continue
        from ..havok_profile_fields import field_native
        values={k:field_native(k,root.get('hk43_%s_%s'%(num,k),v)) for k,v in p['values'].items()}
        base=p if 'item' in p else catalog.get(p.get('base'))
        ident=None;row=None
        if base and 'item' in base:
            ident=identity(base['item'],base['element']);row=native_row(model,ident,PROFILE_TYPES[kind])
            if kind=='DESTRUCTION' and not {'$.density','$.elasticity'}<=set(row):raise ValueError('Wrong destruction material row')
            if 'item' in p:
                for path,now in values.items():overlay(ident,row,path,p['values'][path],now,'profile:'+pid)
            else:warn('new_profile_pending',profile=pid)
        else:warn('untemplated_profile_pending',profile=pid)
        profiles[pid]={'kind':kind,'native':list(ident) if ident else None,'new':'item' not in p,'name':str(root.get('hk43_name_%s'%num,p.get('name',''))),'values':values,'row':row}
    for key,n in nodes.items():
        kind=key[0];rec=n['record'];row=n['row'];ident=key[1:]
        defaults={}
        if kind=='BODY':
            defaults={'CONTACT':rec.get('material'),'MOTION':rec.get('motion')}
            n['shape']=_value(row,'shape') or None
            if n['shape']!= (rec.get('shape') or None):raise ValueError('Body Shape baseline mismatch')
        elif kind=='PIECE':
            d=rec.get('destruction_material');defaults={'DESTRUCTION':[d['item'],d['element']] if d else None}
            if d:
                di=identity(d['item'],d['element']);dr=native_row(model,di,'hkFreeListArrayElement')
                for path,base in d['values'].items():overlay(di,dr,path,base,root.get('hk_dm_%d_%d_%s'%(*di,path),base),'destruction')
            n['body']=list(rec['body']) if rec.get('body') else None;n['shape']=rec.get('shape') or None
        for pk,default in defaults.items():
            target='%s:%s:%d:%d'%(pk,kind,*ident);implicit='%s_%d_%d'%(pk,*default) if default else 'NONE'
            chosen=links.get(target,implicit)
            if catalog.get(chosen,{}).get('deleted'):chosen='NONE'
            if chosen!='NONE' and (chosen not in profiles or profiles[chosen]['kind']!=pk):
                warn('unresolved_profile',target=target,profile=chosen)
            n['links'][pk]=None if chosen=='NONE' else chosen
            if chosen!=implicit:warn('profile_assignment_pending',target=target,profile=chosen)
    # Migrated rigid Surface export consumes the same Region contact selector
    # as the UI. Resolve only a live, uniquely owned source region; never guess
    # the owner from its name or a Blender material slot.
    handled=set()
    if resolve_region_contacts:
        handled=_resolve_region_contacts(obs,links,catalog,profiles,nodes,model,warn)
    for target,chosen in links.items():
        if target in handled:continue
        parts=target.split(':')
        if len(parts)!=4:raise ValueError('Invalid profile assignment key')
        pk,kind,i,e=parts
        if kind not in ('BODY','PIECE') or (kind,int(i),int(e)) not in nodes or pk not in nodes[(kind,int(i),int(e))]['links']:
            warn('unsupported_profile_target',target=target,profile=chosen)
    # A single live view of edits shared by old node and root profile widgets.
    # Keep original bits in the native snapshot; annotate current values here.
    def apply(ident,row):
        for p,d in row.items():
            edit=changes.get((*ident,p))
            if edit:d['current_value']=edit['value'];d['current_bits']=edit['bits']
    for key,n in nodes.items():apply(key[1:],n['row'])
    for p in profiles.values():
        if p['row'] is not None:
            if not p['new']:
                apply(tuple(p['native']),p['row'])
                for path in p['values']:
                    d=p['row'].get('$.'+path,{})
                    if 'current_value' in d:p['values'][path]=d['current_value']
            else:
                # A new profile has its own explicit values, not edits to its base.
                for path,value in p['values'].items():
                    d=p['row'].get('$.'+path)
                    if d is None:raise ValueError('Unmapped new profile field '+path)
                    d['current_bits']=field_bits(d,value);d['current_value']=value
    return {'nodes':nodes,'profiles':profiles,'changes':list(changes.values()),'pending':pending,
            'shapes':shapes,'surfaces':surfaces,'groups':groups,'export_ready':False}



def _resolve_region_contacts(obs,links,catalog,profiles,nodes,model,warn):
    """Map Region contact selection to its native Body (None = inherit).

    Native direct compressed meshes have one Body contact material. Compound
    subshapes with different requested profiles need a shape-tag codec, not a
    silent Body-wide overwrite. Leave those edits unresolved.
    """
    from collections import defaultdict
    owners=defaultdict(list);by_uuid=defaultdict(list);handled=set()
    for ob in obs:
        if not ob.get('wot_havok_surface_editor'):continue
        uid=ob.get('hk_profile_object_uuid')
        if uid:by_uuid[uid].append(ob)
        rows=_json(ob,'hk_editor_section_owners','[]')
        keys=list(dict.fromkeys(tuple(r['key'][:2]) for r in rows if r.get('key')))
        fixed=ob.get('hk_v93_region_id')
        if fixed is not None and len(keys)!=1:continue
        for rid,key in ([(int(fixed),keys[0])] if fixed is not None else enumerate(keys,1)):
            matches=[r for r in rows if tuple(r.get('key',[])[:2])==key]
            ids={tuple(r['body'][:2]) if r.get('body') else None for r in matches}
            if len(ids)!=1 or None in ids:continue
            body=('BODY',*next(iter(ids)))
            if body not in nodes:continue
            target='CONTACT:EDITOR:%s:%d'%(uid,rid) if uid else None
            owners[body].append((ob,target,key))
    for body,regions in owners.items():
        n=nodes[body];default=n['links'].get('CONTACT');requested=[];targets=[]
        for ob,target,key in regions:
            chosen=links.get(target,'NONE') if target else 'NONE'
            if target in links:
                uid=ob.get('hk_profile_object_uuid')
                if len(by_uuid[uid])!=1:continue
                if catalog.get(chosen,{}).get('deleted'):chosen='NONE'
                if chosen!='NONE' and (chosen not in profiles or profiles[chosen]['kind']!='CONTACT'):
                    warn('unresolved_profile',target=target,profile=chosen);handled.add(target);continue
                targets.append(target)
            requested.append(default if chosen=='NONE' else chosen)
        if not targets:continue
        # All represented regions must agree; if not, keep the explicit edits
        # pending instead of changing unrelated geometry on the same Body.
        if len(requested)!=len(regions) or len(set(requested))!=1:continue
        chosen=requested[0]
        if chosen!=default:
            sid=n.get('shape');record=model['records'].get(sid)
            if record is None or model['types'][record['type']]['name']!='hknpCompressedMeshShape':continue
            if len(regions)!=1:continue
            shape=native_row(model,(sid,0));data=shape.get('$.data',{}).get('value')
            if regions[0][2]!=(data,0):continue
            n['links']['CONTACT']=chosen
            warn('profile_assignment_pending',target=targets[0],profile=chosen)
        handled.update(targets)
    return handled


def compiler_profile(view,pid,*,model=None):
    """Return a complete profile map for the new compiler when representable.
    Refuse unresolved referenced objects (including native names) until logical
    reference import/export is wired. No source ITEM numbers escape this API.
    No default values invented for nonfinite/unknown fields.
    """
    p=view['profiles'][pid];row=p['row']
    if row is None:
        if not p['new']:raise ValueError('Profile has no complete native definition: '+pid)
        from .blender_fresh import profile,DEFAULTS
        from ..havok_profile_fields import BASE_KEY
        return profile(DEFAULTS[BASE_KEY[p['kind']]],p['values'])
    result={}
    for path,d in row.items():
        val=d.get('current_value',d['value']);kind=d['kind']
        if kind.endswith('_ref'):
            if val:
                if model is not None and p['kind']=='CONTACT' and path=='$.name':
                    from .blender_rigid_import import string
                    val=string(model,val)
                else:raise ValueError('Profile reference needs logical mapping: '+path)
        elif kind=='opaque' or val is None:raise ValueError('Unsupported profile field: '+path)
        if kind=='bool':val=int(val)
        result[path]=val
    return result
