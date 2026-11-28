"""Draft Pro Part display colors, independent of surface/material tags."""
import colorsys
SLOT='hk_pro_part_color_slot'

def rgba(slot):
    return (*colorsys.hsv_to_rgb((.29+int(slot)*.618033988749895)%1.,.62,.86),1.)

def assign_parts(objects):
    parts=sorted((o for o in objects if o.get('hk_editor_kind')=='CONVEX' and o.get('hk_author_draft')),key=lambda o:o.name)
    used=set();pending=[]
    for ob in parts:
        slot=ob.get(SLOT)
        if type(slot) is int and slot>=0 and slot not in used:used.add(slot)
        else:pending.append(ob)
    slot=0
    for ob in pending:
        while slot in used:slot+=1
        ob[SLOT]=slot;used.add(slot)
    for ob in parts:
        target=rgba(ob[SLOT])
        from .havok_body_colors import set_base_color
        set_base_color(ob,target)


_COLOR='HK Convex Color'
_edit_signatures={}
_warned=False

def paint_edit_part(ob,bm):
    """BMesh edit-data only. Never touch Surface region attributes or topology."""
    layer=bm.loops.layers.float_color.get(_COLOR)
    changed=layer is None
    if layer is None:layer=bm.loops.layers.float_color.new(_COLOR)
    from .havok_body_colors import KEY
    target=tuple(ob.get(KEY,ob.color))
    for face in bm.faces:
        for loop in face.loops:
            if any(abs(float(a)-b)>1e-5 for a,b in zip(loop[layer],target)):
                loop[layer]=target;changed=True
    return changed


def edit_color_tick():
    import bpy,bmesh,time
    from . import havok_editor_ui as ui
    global _warned
    try:
        active=bpy.context.object
        root=ui.root_of(active)
        # Explicitly exclude Easy, Normal, Surface and non-Havok edits.
        if (active is None or active.mode!='EDIT' or active.get('hk_editor_kind')!='CONVEX'
                or not active.get('hk_author_draft') or root is None
                or root.get('wot_havok_import_mode')!='PRO' or root.get('hk_editor_view')!='CONVEX'):
            _edit_signatures.clear();return .4
        # Reassert object-color mode while editing a Pro Part, including new
        # faces before corner attribute synchronization. Selection tint is Blender's.
        screen=bpy.context.screen
        if screen:
            for area in screen.areas:
                if area.type=='VIEW_3D':
                    sh=area.spaces.active.shading
                    if sh.type=='SOLID' and sh.color_type!='OBJECT':sh.color_type='OBJECT';area.tag_redraw()
        objects=[o for o in bpy.context.objects_in_mode if o.type=='MESH' and o.get('hk_editor_kind')=='CONVEX' and o.get('hk_author_draft') and ui.root_of(o)==root]
        live=set();now=time.monotonic()
        for ob in objects:
            # Shared mesh data can have different per-object colors; object
            # shading already covers this case without writing conflicting data.
            if ob.data.users>1:continue
            bm=bmesh.from_edit_mesh(ob.data);key=ob.as_pointer();live.add(key)
            sig=(ob.data.as_pointer(),len(bm.verts),len(bm.edges),len(bm.faces),tuple(ob.color))
            previous=_edit_signatures.get(key)
            # Equal vertex/edge/face counts can still hide a replaced face.
            # Recheck periodically even then; no BMesh update if already uniform.
            if previous and previous[0]==sig and now-previous[1]<1.0:continue
            if paint_edit_part(ob,bm):bmesh.update_edit_mesh(ob.data,loop_triangles=False,destructive=False)
            _edit_signatures[key]=(sig,now)
        for key in set(_edit_signatures)-live:_edit_signatures.pop(key,None)
    except (ReferenceError,RuntimeError,AttributeError,TypeError) as exc:
        _edit_signatures.clear()
        if not _warned:print('[Havok Pro] Edit color sync:',exc);_warned=True
    return .25


def register_edit_colors():
    import bpy
    if not bpy.app.timers.is_registered(edit_color_tick):bpy.app.timers.register(edit_color_tick,first_interval=.4,persistent=True)


def unregister_edit_colors():
    import bpy
    if bpy.app.timers.is_registered(edit_color_tick):bpy.app.timers.unregister(edit_color_tick)
    _edit_signatures.clear()
