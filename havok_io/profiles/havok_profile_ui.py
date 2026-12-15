"""Contextual profile selectors. A profile is shared within one Havok asset."""
import json
import bpy
from bpy.props import StringProperty, IntProperty, EnumProperty, BoolProperty
from . import havok_profiles as native
from .havok_profile_fields import field_ui,field_native
from bpy.app.handlers import persistent

def ui():
    from . import havok_editor_ui
    return havok_editor_ui

def load(root):return json.loads(root.get('hk_profiles_v43','{}'))
def save(root,rows):root['hk_profiles_v43']=json.dumps(rows)
def assignments(root):return json.loads(root.get('hk_profile_links_v43','{}'))
def field_key(p,k):return 'hk43_%s_%s'%(p['number'],k)
def set_field(root,p,k,value):
    key=field_key(p,k);root[key]=field_ui(k,value)
    if k=='maxContactImpulse':root.id_properties_ui(key).update(min=-1.,soft_min=-1.,soft_max=100000.,description='-1 = Unlimited (native maximum); 0 = zero impulse limit')
def read_field(root,p,k,value):return field_native(k,root.get(field_key(p,k),value))
@persistent
def migrate_impulse_ui(_unused=None):
    for root in getattr(bpy.data,'objects',()):
        if 'hk_profiles_v43' not in root or root.library:continue
        for p in load(root).values():
            if 'maxContactImpulse' in p['values'] and not p.get('deleted'):
                k='maxContactImpulse';set_field(root,p,k,root.get(field_key(p,k),p['values'][k]))
def name_key(p):return 'hk43_name_%s'%p['number']
def init(root,raw):
    _,_,rows,_,_=native.catalog(raw)
    counters={}
    for n,(key,p) in enumerate(rows.items()):
        idx=counters.get(p['kind'],0);counters[p['kind']]=idx+1
        p['number']=n;p['label_index']=idx;p['name']=p.get('native_name') or 'Profile %d'%idx;root[name_key(p)]=p['name']
        for k,v in p['values'].items():set_field(root,p,k,v)
    save(root,rows)

def selection_key(ob,kind,region=-1):
    u=ui();r=u.record(ob)
    if not ob.get('hk_author_draft') and ob.get('hk_editor_kind') in {'BODY','PIECE'}:
        return '%s:%s:%s:%s'%(kind,ob.get('hk_editor_kind'),r.get('item'),r.get('element'))
    import uuid
    if 'hk_profile_object_uuid' not in ob:ob['hk_profile_object_uuid']=uuid.uuid4().hex
    return '%s:EDITOR:%s:%d'%(kind,ob['hk_profile_object_uuid'],region)

def current(root,ob,kind,region=-1):
    u=ui();r=u.record(ob);typ=ob.get('hk_editor_kind')
    # No drawing-time mutations (Blender forbids ID writes from panel draw).
    if not ob.get('hk_author_draft') and typ in {'BODY','PIECE'}:
        key='%s:%s:%s:%s'%(kind,typ,r.get('item'),r.get('element'))
    else:key='%s:EDITOR:%s:%d'%(kind,ob.get('hk_profile_object_uuid',''),region)
    links=assignments(root)
    if key in links:return links[key] if not load(root).get(links[key],{}).get('deleted') else 'NONE'
    if typ=='BODY' and kind in {'CONTACT','MOTION'}:
        ident=r.get('material' if kind=='CONTACT' else 'motion')
        if ident:
            k=native.pid(kind,*ident);return 'NONE' if load(root).get(k,{}).get('deleted') else k
    if typ=='PIECE' and kind=='DESTRUCTION':
        d=r.get('destruction_material')
        if d:
            k=native.pid(kind,d['item'],d['element']);return 'NONE' if load(root).get(k,{}).get('deleted') else k
    return 'NONE'

def profile_name(root,p):return str(root.get(name_key(p),p['name']))
_ENUM_CACHE=[]
_ENUM_STRINGS={}

def items(self,context):
    global _ENUM_CACHE
    ob=context.scene.objects.get(self.target) if context and context.scene else None
    root=ui().root_of(ob) if ob else None
    result=[('NONE','None','No assigned profile'),('NEW','New Profile','Create an editable profile')]
    if root:
        for key,p in sorted(load(root).items(),key=lambda kv:kv[1].get('label_index',kv[1].get('element',0))):
            if p['kind']==self.kind and not p.get('deleted'):result.append((key,profile_name(root,p),'Native %s:%s'%(p.get('item','new'),p.get('element','new'))))
    _ENUM_CACHE=[tuple(_ENUM_STRINGS.setdefault(v,v) for v in row) for row in result]
    return _ENUM_CACHE

class HK_OT_profile_select(bpy.types.Operator):
    bl_idname='object.hk_profile_select';bl_label='Select profile';bl_options={'UNDO'}
    target:StringProperty(options={'HIDDEN'});kind:StringProperty(options={'HIDDEN'});region:IntProperty(default=-1,options={'HIDDEN'})
    choice:StringProperty(options={'HIDDEN'})
    direct:BoolProperty(default=False,options={'HIDDEN','SKIP_SAVE'})
    bl_property='choice'
    def invoke(self,context,event):
        target,kind,region,opts=self.target,self.kind,self.region,list(items(self,context))
        def draw(menu,ctx):
            menu.layout.operator_context='EXEC_DEFAULT'
            for key,label,desc in opts:
                op=menu.layout.operator('object.hk_profile_select',text=label,icon='ADD' if key=='NEW' else 'NONE',emboss=False);op.target=target;op.kind=kind;op.region=region;op.choice=key;op.direct=True
        if self.direct:return self.execute(context)
        context.window_manager.popup_menu(draw,title='Select Profile');return {'FINISHED'}
    def execute(self,context):
        u=ui();ob=context.scene.objects.get(self.target);root=u.root_of(ob) if ob else None
        if not root or root not in u.roots_of(context.object):return {'CANCELLED'}
        rows=load(root);key=self.choice
        if key=='NEW':
            candidates=[(k,p) for k,p in rows.items() if p['kind']==self.kind and 'item' in p]
            old=current(root,ob,self.kind,self.region)
            base=next(((k,p) for k,p in candidates if k==old),candidates[0] if candidates else (None,None))
            n=max((p['number'] for p in rows.values()),default=-1)+1
            index=max((p.get('label_index',p.get('element',-1)) for p in rows.values() if p['kind']==self.kind),default=-1)+1
            p={'kind':self.kind,'number':n,'label_index':index,'name':'Profile %d'%index,'base':base[0], 'values':dict(base[1]['values'] if base[1] else native.DEFAULTS[self.kind])}
            key='NEW_%d'%n;rows[key]=p;root[name_key(p)]=p['name']
            for k,v in p['values'].items():set_field(root,p,k,root.get(field_key(base[1],k),v) if base[1] and not base[1].get('deleted') else v)
            save(root,rows)
        if key!='NONE' and (key not in rows or rows[key]['kind']!=self.kind or rows[key].get('deleted')):return {'CANCELLED'}
        if key==current(root,ob,self.kind,self.region):return {'FINISHED'}
        links=assignments(root);links[selection_key(ob,self.kind,self.region)]=key;root['hk_profile_links_v43']=json.dumps(links)
        if self.kind=='MOTION' and ob.get('hk_author_draft') and ob.get('hk_editor_kind')=='BODY':
            u._hk_motion_from_inputs(ob)
        u.redraw();return {'FINISHED'}

class HK_OT_profile_expand(bpy.types.Operator):
    bl_idname='object.hk_profile_expand';bl_label='Edit profile';bl_options={'UNDO'}
    target:StringProperty(options={'HIDDEN'});key:StringProperty(options={'HIDDEN'})
    def execute(self,context):
        ob=context.scene.objects.get(self.target);root=ui().root_of(ob) if ob else None
        if not root:return {'CANCELLED'}
        for p in load(root).values():
            if 'maxContactImpulse' in p['values'] and not p.get('deleted'):
                k='maxContactImpulse';set_field(root,p,k,root.get(field_key(p,k),p['values'][k]))
        opened=json.loads(ob.get('hk_profile_expanded','{}'));opened[self.key]=not opened.get(self.key,False);ob['hk_profile_expanded']=json.dumps(opened);ui().redraw();return {'FINISHED'}


class HK_OT_profile_complete_fields(bpy.types.Operator):
    bl_idname='object.hk_profile_complete_fields';bl_label='Add Missing Profile Settings';bl_options={'UNDO'}
    target:StringProperty(options={'HIDDEN'});key:StringProperty(options={'HIDDEN'})
    def execute(self,context):
        ob=context.scene.objects.get(self.target);root=ui().root_of(ob) if ob else None
        if root is None or not root.get('wot_havok_procedural_no_source'):return {'CANCELLED'}
        rows=load(root);p=rows.get(self.key)
        if not p or p.get('deleted') or 'item' in p:return {'CANCELLED'}
        for k,v in native.DEFAULTS[p['kind']].items():
            if k not in p['values']:
                p['values'][k]=v
                set_field(root,p,k,root.get(field_key(p,k),v))
        save(root,rows);ui().redraw();return {'FINISHED'}


def panel(layout,root,ob,kind,title,region=-1,body=None):
    box=layout.box();box.label(text=title)
    if root.get('hk_profile_catalog_error'):
        box.label(text='Profile table unresolved; original data preserved.',icon='ERROR');return
    if 'hk_profiles_v43' not in root and not root.get('wot_havok_procedural_no_source'):
        box.label(text='Reimport this Havok to initialize profiles.',icon='INFO');return
    rows=load(root);key=current(root,ob,kind,region);p=rows.get(key)
    row=box.row();row.operator_context='INVOKE_DEFAULT';op=row.operator('object.hk_profile_select',text=profile_name(root,p) if p else 'None',icon='DOWNARROW_HLT');op.target=ob.name;op.kind=kind;op.region=region
    if kind=='CONTACT' and body and body!=ob:
        inherited=rows.get(current(root,body,'CONTACT'));box.label(text='Body default: '+(profile_name(root,inherited) if inherited else 'None'));box.label(text='Change default in Body panel.',icon='INFO')
    typ=ob.get('hk_editor_kind')
    verified=(kind in {'CONTACT','MOTION'} and typ=='BODY') or (kind=='DESTRUCTION' and typ=='PIECE')
    if not verified and p:box.label(text='Assignment draft: native link not resolved.',icon='INFO')
    if key=='NONE' and verified and kind=='CONTACT' and typ=='BODY' and ui().record(ob).get('material'):
        box.label(text='No native None value verified; export will stop.',icon='INFO')
    if not p:
        if root.get('wot_havok_procedural_no_source'):box.label(text='Choose New Profile to edit settings.',icon='INFO')
        if kind=='MOTION' and typ=='BODY' and ui().motion_type(ob) in (1,2):box.label(text='Default motion profile' if root.get('wot_havok_procedural_no_source') else 'No assigned Motion profile',icon='INFO')
        if kind=='DESTRUCTION' and typ=='PIECE' and ui().record(ob).get('destruction_material') and ui().record(ob).get('parent')!=65535:box.label(text='Leaf requires a verified Destruction profile.',icon='INFO')
        return
    expand_key=kind+':'+str(region);opened=json.loads(ob.get('hk_profile_expanded','{}')).get(expand_key,False)
    op=box.operator('object.hk_profile_expand',text='Edit Profile',icon='TRIA_DOWN' if opened else 'TRIA_RIGHT',emboss=False);op.target=ob.name;op.key=expand_key
    if opened:
        box.prop(root,'["'+name_key(p)+'"]',text='Name')
        box.label(text='Name is a Blender profile label.')
        if 'item' in p:box.label(text='Native [%d:%d]'%(p['item'],p['element']))
        else:box.label(text='New profile (assigned on export)')
        from .havok_native_bodies import MOTION_FIELDS
        labels=dict(MOTION_FIELDS);labels.update(dynamicFriction='Dynamic Friction',staticFriction='Static Friction',restitution='Restitution',density='Density',elasticity='Elasticity',breakingStrength='Breaking Strength',yieldStrength='Yield Strength',destructionRadius='Destruction Radius')
        labels.update(maxContactImpulse='Max Contact Impulse (-1 Unlimited)',fractionOfClippedImpulseToApply='Clipped Impulse Fraction')
        labels.update(restitution='Restitution (Bounce)',elasticity='Elasticity (Fracture)',
                      frictionCombinePolicy='Friction Combine Policy (Integer)',restitutionCombinePolicy='Bounce Combine Policy (Integer)',
                      **{'deactivationSettings.maxDistSqrd':'Sleep Distance Squared',
                         'deactivationSettings.maxRotSqrd':'Sleep Rotation Squared',
                         'deactivationSettings.invBlockSize':'Sleep Inverse Block Size',
                         'deactivationSettings.numDeactivationFrequencyPasses':'Sleep Frequency Passes'})
        if root.get('wot_havok_procedural_no_source') and 'item' not in p and set(native.DEFAULTS[kind])-set(p['values']):
            op=box.operator('object.hk_profile_complete_fields',text='Add Missing Profile Settings',icon='ADD');op.target=ob.name;op.key=key
        regular=[k for k in p['values'] if not k.startswith('deactivationSettings.')]
        sleep=[k for k in p['values'] if k.startswith('deactivationSettings.')]
        for k in regular:box.prop(root,'["'+field_key(p,k)+'"]',text=labels.get(k,k))
        if sleep:
            section=box.box();section.label(text='Sleep / Deactivation')
            for k in sleep:section.prop(root,'["'+field_key(p,k)+'"]',text=labels.get(k,k))
            section.label(text='Motion thresholds, not debris lifetime.',icon='INFO')
        box.label(text='Shared profile: all linked users change.',icon='LINKED')
        op=box.operator('object.hk_profile_delete',text='Delete Profile',icon='TRASH');op.target=ob.name;op.key=key


def export(root,raw):
    rows=load(root)
    if not rows:return raw
    links=assignments(root);bindings={}
    for target,key in links.items():
        kind,typ,i,e=target.split(':')
        if typ=='EDITOR' or (typ=='PIECE' and kind!='DESTRUCTION') or (typ=='BODY' and kind not in {'CONTACT','MOTION'}):
            if key!='NONE':raise ValueError('Profile assignment requires unresolved shape/surface codec or new graph: '+target)
            continue
        bindings[kind,int(i),int(e)]=key
    # Deleted profiles remain hidden tombstones so a template and stable native IDs survive.
    _,g,_,_,_=native.catalog(raw)
    for b in g['bodies']:
        for kind,field in [('CONTACT','material'),('MOTION','motion')]:
            ident=b.get(field)
            if ident and rows.get(native.pid(kind,*ident),{}).get('deleted'):
                bindings.setdefault((kind,b['item'],b['element']),'NONE')
    for p in g['pieces']:
        d=p.get('destruction_material')
        if d and rows.get(native.pid('DESTRUCTION',d['item'],d['element']),{}).get('deleted'):
            bindings.setdefault(('DESTRUCTION',p['item'],p['element']),'NONE')
    values={key:{k:read_field(root,p,k,v) if not p.get('deleted') else v for k,v in p['values'].items()} for key,p in rows.items()}
    # Unassigned new profiles have no native table destination and remain in the .blend.
    return native.patch_profiles(raw,rows,bindings,values)

class HK_OT_profile_delete(bpy.types.Operator):
    bl_idname='object.hk_profile_delete';bl_label='Delete Profile';bl_options={'UNDO'}
    target:StringProperty(options={'HIDDEN'});key:StringProperty(options={'HIDDEN'})
    def invoke(self,context,event):return context.window_manager.invoke_confirm(self,event)
    def execute(self,context):
        ob=context.scene.objects.get(self.target);root=ui().root_of(ob) if ob else None
        if not root or root not in ui().roots_of(context.object):return {'CANCELLED'}
        rows=load(root);p=rows.get(self.key)
        if not p or p.get('deleted'):return {'CANCELLED'}
        links=assignments(root)
        for k,v in list(links.items()):
            if v==self.key:links[k]='NONE'
        # Explicitly clear every implicit source assignment, not just selection.
        for node in ui().hk_safe_descendants(root):
            for kind in (p['kind'],):
                if node.get('hk_editor_kind') not in {'BODY','PIECE'}:continue
                if current(root,node,kind)==self.key:links[selection_key(node,kind)]='NONE'
        p['deleted']=True;save(root,rows);root['hk_profile_links_v43']=json.dumps(links)
        ui().redraw();return {'FINISHED'}

CLASSES=(HK_OT_profile_select,HK_OT_profile_expand,HK_OT_profile_delete,HK_OT_profile_complete_fields)
