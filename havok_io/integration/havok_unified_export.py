"""V34 one File export entry point; transitional compatibility route is explicit.
Legacy projects are not silently presented as migrated. Configured new compiler
errors never invoke the legacy writer. The compatibility writer is Fresh only.
"""
ROOT_KEY='hk_v30_rigid_settings'


def _report_primitives(report):
    rows=[('',report)]
    for module,roles in report.get('reports',{}).items():
        for role,entry in roles.items():rows.append((module+'/'+role,entry))
    for label,entry in rows:
        for sid,fit in entry.get('auto_primitives',{}).items():
            print('[Havok Auto Primitive]',label,sid,fit['from'],'->',fit.get('representation',fit['to']),
                  'vertices=%d'%fit['input_vertices'],'error<=%.8g'%fit['max_geometric_error_bound'])
    return report


def export(root,context,path,*,legacy=None,native=None):
    from .havok_axis import require_current
    require_current(root)
    editable_import='hk_v99_editable_import' in root
    if editable_import:
        from .native_v28 import blender_editable_import as live_import
    # V63: native and legacy paths share the same Surface metadata preflight.
    if hasattr(context, "view_layer"):
        from .havok_timeline_motion import require_stopped
        require_stopped()
        if editable_import:live_import.repair_identities(root)
        from .havok_mesh_edit import prepare_export
        prepare_export(root,context)
    if editable_import:
        return _report_primitives(live_import.export(root,context,path))
    if ROOT_KEY in root:
        if native is None:
            from .native_v28.blender_unified import export_tree as native
        return _report_primitives(native(root,context.evaluated_depsgraph_get(),path))
    if root.get('wot_havok_procedural_no_source'):
        from .native_v28.blender_scene_export import export as fresh_native
        return _report_primitives(fresh_native(root,context,path))
    if legacy is None:
        from .havok_fresh_export import export_fresh as legacy
    # Keep the old geometry selection only as an existing authoring property:
    # normal import can have a convex preview AND an independent Surface mesh.
    # No UI mode selectors in the File dialog; do not guess which old geometry
    # the author intended when both are present. Preserve historical default.
    nodes=list(root.children_recursive)
    has_convex=any(o.get('hk_editor_kind')=='CONVEX' for o in nodes)
    has_surface=any(o.get('wot_havok_surface_editor') for o in nodes)
    geometry=root.get('hk_fresh_geometry_mode','CONVEX' if has_convex or not has_surface else 'SURFACES')
    updates={'hk_fresh_export_mode':'AUTO','hk_fresh_geometry_mode':geometry,
             'hk_fresh_physics_mode':'FRESH_DEFAULT','hk_fresh_visual_path':'',
             'hk_fresh_primitives_path':'','hk_source_extended_native':False}
    missing=object();before={k:root.get(k,missing) for k in updates}
    try:
        for k,v in updates.items():root[k]=v
        report=legacy(root,path)
        report['export_engine']='Legacy Fresh compatibility (NOT V34 semantic compiler)'
        report['compatibility_warning']='Existing project is not migrated; old geometry/physics recipe used, no native source transfer.'
        return report
    finally:
        for k,v in before.items():
            if v is missing:
                if k in root:del root[k]
            else:root[k]=v
