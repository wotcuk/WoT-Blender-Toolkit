"""Display-only Pro Body colors. Never rewrite face tags, materials or meshes.
Refresh outside panel draw, on ownership/mode changes; disabled mode is O(1).
"""
import colorsys
import bpy
from bpy.app.handlers import persistent

KEY='hk_v96_original_display_color'
SETTING='hk_color_by_body'
_known={}
_palette={}
_state=None
_busy=False
_queued=False


def ui():
    from . import havok_editor_ui
    return havok_editor_ui


def enabled(scene):
    return bool(scene is not None and getattr(scene,SETTING,False))


def pro_root(ob):
    root=ui().root_of(ob)
    return root if root is not None and root.get('wot_havok_import_mode')=='PRO' else None


def geometry(ob):
    return ob.type=='MESH' and (ob.get('hk_editor_kind')=='CONVEX' or ob.get('wot_havok_surface_editor') or ob.get('wot_havok_normal_mesh'))


def normal_edit(context):
    ob=context.object
    return bool(context.mode=='EDIT_MESH' and ob is not None and geometry(ob) and pro_root(ob) is not None)


def equal(a,b):
    return all(abs(float(x)-float(y))<1.e-6 for x,y in zip(a,b))


def restore(ob):
    base=ob.get(KEY)
    if base is not None:
        if not equal(ob.color,base):ob.color=tuple(base)
        del ob[KEY]


def set_base_color(ob,target):
    """Part slot recoloring while Body preview is active updates saved base only."""
    if KEY in ob:
        if not equal(ob[KEY],target):ob[KEY]=list(target)
    elif not equal(ob.color,target):ob.color=target


def override(ob,target):
    if KEY not in ob:ob[KEY]=list(ob.color)
    if not equal(ob.color,target):ob.color=target


def rgba(slot):
    return (*colorsys.hsv_to_rgb((.12+slot*.618033988749895)%1.,.68,.86),1.)


def stamp(ob):
    # No coordinates, faces or mesh evaluation: only ownership inputs.
    return (ob.name,ob.parent.as_pointer() if ob.parent else 0,ob.get('hk_editor_kind'),
            ob.get('hk_author_uuid'),ob.get('hk_editor_surface_refs'),ob.get('hk_editor_section_owners'),
            ob.get('hk_author_regions'),ob.get('hk_v93_region_id'),ob.get('wot_havok_import_mode'),
            ob.get('wot_havok_surface_editor'),ob.get('wot_havok_normal_mesh'),ob.get('hk_editor_record'))


def state(context):
    ob=context.object;scene=context.scene
    return (scene.as_pointer(),len(scene.objects),context.mode,ob.as_pointer() if ob and context.mode=='EDIT_MESH' else 0)


def collect(scene):
    """One scene pass; UI ownership index is scoped to this operation, not stored."""
    u=ui();previous=u._DRAW_CACHE;u._DRAW_CACHE={}
    try:
        entries=[];bodies=[];known={}
        for ob in scene.objects:
            if not (ob.get('wot_havok_root') or ob.get('hk_editor_kind') or geometry(ob)):
                continue
            root=pro_root(ob)
            if root is None:continue
            known[ob.as_pointer()]=stamp(ob)
            if ob.get('hk_editor_kind')=='BODY':bodies.append((root,ob))
            if geometry(ob):entries.append((root,ob))
        colors={b:rgba(i) for i,(_,b) in enumerate(sorted(bodies,key=lambda x:(x[0].name,x[1].name)))}
        desired={}
        for root,ob in entries:
            owner=u.body_of(ob)
            if ob.get('wot_havok_surface_editor') or ob.get('wot_havok_normal_mesh'):
                # Imported Regions may be parented to the root rather than Body.
                owners=u.surface_owners(root,ob)
                if len(owners)==1:owner=owners[0]
                elif len(owners)>1 and owner not in owners:owner=None
            desired[ob]=colors.get(owner)
        return desired,known
    finally:u._DRAW_CACHE=previous


def standard_mode(context):
    ob=context.object;root=pro_root(ob) if ob else None
    if normal_edit(context):return 'OBJECT' if ob.get('hk_editor_kind')=='CONVEX' else 'VERTEX'
    return 'OBJECT' if root is not None and root.get('hk_editor_view','SURFACE')=='CONVEX' else 'VERTEX'


def shade(context,body_mode):
    color_type='OBJECT' if body_mode else standard_mode(context)
    for area in context.screen.areas if context.screen else []:
        if area.type=='VIEW_3D':
            s=area.spaces.active.shading
            if s.type=='SOLID' and s.color_type!=color_type:s.color_type=color_type
            area.tag_redraw()


def sync(context=None,*,restore_all=False):
    global _state,_known,_palette,_busy
    if _busy:return
    c=context or bpy.context;scene=c.scene
    if scene is None:return
    _busy=True
    try:
        on=enabled(scene);editing=normal_edit(c)
        if on and not editing:
            desired,known=collect(scene)
            for ob,target in desired.items():
                if target is None:restore(ob)
                else:override(ob,target)
            # Previously owned meshes that were detached or changed to non-Pro.
            for ob in scene.objects:
                if KEY in ob and ob not in desired:restore(ob)
            _palette={ob.as_pointer():target for ob,target in desired.items() if target is not None}
            _known=known
        else:
            for ob in (bpy.data.objects if restore_all else scene.objects):
                if KEY in ob:restore(ob)
            _palette={};_known={}
        _state=state(c)
        if on or restore_all:shade(c,on and not editing)
    finally:_busy=False


def overlay_color(ob,scene):
    if enabled(scene) and bpy.context.mode!='EDIT_MESH':return _palette.get(ob.as_pointer())
    return None


def request(context=None):
    global _queued
    c=context or bpy.context
    scene=getattr(c,'scene',None)
    if _busy or scene is None or (not enabled(scene) and not _palette) or _queued:return
    if enabled(scene) and normal_edit(c) and state(c)==_state:return
    _queued=True
    if not bpy.app.timers.is_registered(refresh):bpy.app.timers.register(refresh,first_interval=.05)


def refresh():
    global _queued
    _queued=False
    scene=getattr(bpy.context,'scene',None)
    if scene is not None and (enabled(scene) or _palette):sync(restore_all=not enabled(scene))
    return None


def update(self,context):
    if enabled(self):sync(context)
    else:sync(context,restore_all=True)


@persistent
def event(scene,depsgraph):
    if _busy:return
    c=bpy.context
    if getattr(c,'scene',None)!=scene:return
    if not enabled(scene):
        if _palette:request(c)
        return
    if state(c)!=_state:
        request(c);return
    if normal_edit(c):return
    # Transform-only edits keep the same ownership signature. Do not refresh
    # for mouse movement, viewport redraw, mesh vertex changes, or unrelated IDs.
    for change in depsgraph.updates:
        ob=change.id
        if not isinstance(ob,bpy.types.Object):continue
        ob=getattr(ob,'original',ob)
        old=_known.get(ob.as_pointer())
        if old is not None:
            if stamp(ob)!=old:request(c);return
        elif (ob.get('wot_havok_root') or ob.get('hk_editor_kind') or geometry(ob)) and pro_root(ob) is not None:
            request(c);return


@persistent
def history(*args):
    if enabled(getattr(bpy.context,'scene',None)):request()
    elif _palette:sync(restore_all=True)


@persistent
def loaded(*args):
    global _state,_known,_palette,_queued
    _state=None;_known={};_palette={};_queued=False
    if enabled(getattr(bpy.context,'scene',None)):request()
    else:
        # A saved file can contain temporary Object colors; recover original.
        for ob in bpy.data.objects:
            if KEY in ob:restore(ob)


def register():
    for handlers,fn in ((bpy.app.handlers.depsgraph_update_post,event),(bpy.app.handlers.load_post,loaded),
                        (bpy.app.handlers.undo_post,history),(bpy.app.handlers.redo_post,history)):
        if fn not in handlers:handlers.append(fn)
    if enabled(getattr(bpy.context,'scene',None)):request()


def unregister():
    global _state,_known,_palette,_queued
    for handlers,fn in ((bpy.app.handlers.depsgraph_update_post,event),(bpy.app.handlers.load_post,loaded),
                        (bpy.app.handlers.undo_post,history),(bpy.app.handlers.redo_post,history)):
        if fn in handlers:handlers.remove(fn)
    if bpy.app.timers.is_registered(refresh):bpy.app.timers.unregister(refresh)
    for ob in getattr(bpy.data,'objects',()):
        if KEY in ob:restore(ob)
    _state=None;_known={};_palette={};_queued=False
