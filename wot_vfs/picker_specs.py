# -*- coding: utf-8 -*-
"""Explicit, auditable mapping of Blender file operators to WoT VFS paths.

Do NOT guess the file type from substring matches in bl_idname: the word
'prefab' in 'wot_prefab.add_dynamic_model' does not make the requested
resource a .prefab.  Keep this module Blender-independent for regression tests.

Tuple: (purpose, VFS filter, folder_only).
"""

_SPEC = {
    'import_model.ctree_model':         ('IMPORT', 'CTREE', False),
    'import_model.bwmodel':             ('IMPORT', 'MODEL', False),
    'import_scene.bigworld_havok':      ('IMPORT', 'HAVOK', False),
    'export_scene.bigworld_havok':      ('EXPORT', 'HAVOK', False),
    'export_model.bwmodel':             ('EXPORT', 'MODEL_EXPORT', False),
    'wot_segment.import_segment_model':('IMPORT', 'SEGMENT_MODEL', False),
    'import_model.bwanim':              ('IMPORT', 'ANIM', False),
    'export_model.bwanim':              ('EXPORT', 'ANIM', False),
    'import_scene.wot_sequence':        ('IMPORT', 'SEQ', False),
    'export_scene.wot_sequence':        ('EXPORT', 'SEQ', False),
    'import_scene.wot_prefab':          ('IMPORT', 'PREFAB', False),
    'wot_prefab.add_dynamic_model':     ('IMPORT', 'DYNAMIC_MODEL', False),
    'wot_prefab.export_resource':       ('EXPORT', 'PREFAB', False),
    'import_model.bweff':               ('IMPORT', 'EFF_ONLY', False),
    'import_model.bw_vfx_new':          ('IMPORT', 'VFX_ONLY', False),
    'export_model.bw_vfx_new':          ('EXPORT', 'VFX_ONLY', False),
    'export_model.bw_eff_new':          ('EXPORT', 'EFF_ONLY', False),
    'wot_bnk.import_bank':              ('IMPORT', 'BNK', False),
    'wot_bnk.export_bank':              ('EXPORT', 'BNK', False),
    'wot_sound.import_direct':          ('IMPORT', 'AUDIO', False),
    'wot_sound.add_variant':            ('IMPORT', 'AUDIO', False),
    'export_scene.wot_sound_bank':      ('EXPORT', 'BNK', False),
    'wot_seq.export_sound_bank':        ('EXPORT', 'BNK', False),
    # Directory-only pickers (no actual input-file requirement):
    'material.wot_select_texture_imported_path': ('RESOURCE', 'TEXTURE', False),
    'wot_segment.choose_track_folder': ('EXPORT', 'ANY', True),
}

# bpy.types.Operator subclasses are sometimes exposed to the File Browser
# as a dynamically-generated RNA wrapper without the Python bl_idname.
# These are their actual registered class names, NOT guessed folder types.
_RNA_ALIAS = {
    'import_from_ctreefile':       'import_model.ctree_model',
    'import_from_modelfile':       'import_model.bwmodel',
    'import_ot_bigworld_havok':    'import_scene.bigworld_havok',
    'export_ot_bigworld_havok':    'export_scene.bigworld_havok',
    'export_modelfile':            'export_model.bwmodel',
    'wot_seg_ot_import_segment_model': 'wot_segment.import_segment_model',
    'wot_ot_importanimation':      'import_model.bwanim',
    'wot_ot_exportanimation':      'export_model.bwanim',
    'wot_ot_importsequence':       'import_scene.wot_sequence',
    'wot_ot_exportsequence':       'export_scene.wot_sequence',
    'import_ot_wot_prefab':        'import_scene.wot_prefab',
    'prefab_ot_add_dynamic_model': 'wot_prefab.add_dynamic_model',
    'prefab_ot_export_resource':   'wot_prefab.export_resource',
    'import_efffile':             'import_model.bweff',
    'import_vfxfile':             'import_model.bw_vfx_new',
    'export_vfxfile':             'export_model.bw_vfx_new',
    'export_efffile':             'export_model.bw_eff_new',
    'wot_bnk_ot_import':          'wot_bnk.import_bank',
    'wot_bnk_ot_export':          'wot_bnk.export_bank',
    'wot_sound_ot_import_direct': 'wot_sound.import_direct',
    'wot_sound_ot_add_variant':   'wot_sound.add_variant',
    'wot_sound_ot_export_bank_file': 'export_scene.wot_sound_bank',
    'wot_ot_seqsoundexportbank':  'wot_seq.export_sound_bank',
    'wot_ot_selecttextureimportedpath': 'material.wot_select_texture_imported_path',
    'wot_seg_ot_choose_track_folder': 'wot_segment.choose_track_folder',
    'wotvfs_ot_pickpath':         'wot_vfs.pick_path',
}


def is_set_from_blender(value):
    """This marker denotes an OUTPUT FOLDER, never an input file.

    Some older dialogs spell it with spaces, others with underscores.
    Only the last path component is considered; do not make a name guess
    based on unrelated parent directories.
    """
    if not value:
        return False
    name = str(value).replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]
    return name.replace('_', ' ').casefold().strip() == 'set from blender'


def _is_folder_marker_in_native_operator(op):
    return any(is_set_from_blender(getattr(op, field, ''))
               for field in ('filename', 'filepath'))


def _identifier_candidates(op):
    if op is None:
        return
    for value in (getattr(op, 'bl_idname', None),
                  getattr(getattr(op, 'rna_type', None), 'identifier', None),
                  getattr(getattr(op, 'bl_rna', None), 'identifier', None)):
        if isinstance(value, str) and value:
            raw = value.casefold()
            yield raw
            # Blender's FILE_BROWSER active_operator can report an RNA id
            # such as IMPORT_MODEL_OT_bwmodel instead of import_model.bwmodel.
            if '_ot_' in raw:
                yield raw.replace('_ot_', '.', 1)


def native_picker_spec(op):
    """Return a VFS spec for known Blender file pickers; unknown -> None.

    Unknown file operators intentionally do not receive a misleading VFS
    button until their input semantics are explicitly reviewed.
    """
    for identifier in _identifier_candidates(op):
        canonical = _RNA_ALIAS.get(identifier, identifier)
        if canonical == 'wot_vfs.pick_path':
            purpose = getattr(op, 'vfs_purpose', 'RESOURCE')
            kind = getattr(op, 'filter_kind', 'ANY')
            folder = bool(getattr(op, 'choose_directory', False))
            return (purpose, kind, folder)
        spec = _SPEC.get(canonical)
        if spec is not None:
            purpose, kind, folder_only = spec
            # All native pickers with a genuine SET FROM BLENDER marker
            # request a *folder*.  This rule does not affect wot_vfs.pick_path:
            # its helper may show a synthetic marker even for resource files,
            # and that case is handled explicitly above via choose_directory.
            # The texture Imported Path operator intentionally uses a native
            # filename placeholder even though a DDS may now be selected.
            # It is the only explicit exception to the folder-marker rule.
            if canonical != 'material.wot_select_texture_imported_path' and _is_folder_marker_in_native_operator(op):
                return ('EXPORT', kind, True)
            return spec
    return None


def known_file_operators():
    return dict(_SPEC)
