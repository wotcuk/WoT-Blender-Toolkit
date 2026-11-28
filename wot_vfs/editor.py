# -*- coding: utf-8 -*-
"""WoT virtual resource Text Editor integration.

Resources stay in archives. Editor data lives in bpy.data.texts; only explicit
Save to res_mods writes on disk. No persistent extraction directories.
"""
import io
import os
import re
import tempfile
import hashlib
import xml.etree.ElementTree as ET

import bpy
from bpy.props import StringProperty

from ..common.XmlUnpacker import XmlUnpacker
from ..seq_io.codec import packed_xml_bytes

MAX_EDITOR_BYTES = 24 * 1024 * 1024
TEXT_EXTENSIONS = frozenset(('.xml', '.model', '.visual', '.visual_processed',
                             '.vfx', '.vfxbin', '.eff', '.effbin', '.prefab', '.seq', '.pyc'))
KEY_PATH = 'wot_vfs_resource_path'
KEY_SOURCE = 'wot_vfs_origin'
KEY_FORMAT = 'wot_vfs_format'
KEY_ARCHIVE = 'wot_vfs_archive'
KEY_GAME = 'wot_vfs_game_path'
KEY_BASE_HASH = 'wot_vfs_original_sha256'
KEY_OPEN_TEXT_HASH = 'wot_vfs_editor_initial_text_sha256'


def supported(path):
    return os.path.splitext(path)[1].lower() in TEXT_EXTENSIONS


def _xml_string(root):
    try:
        ET.indent(root, space='    ')
    except AttributeError:
        pass
    return ET.tostring(root, encoding='unicode')


def decode_resource(path, data):
    """Return (editor string, serialization marker); fail closed on unknown binary."""
    if len(data) > MAX_EDITOR_BYTES:
        raise ValueError('Text resource exceeds 24 MiB editor safety limit')
    ext = os.path.splitext(path)[1].lower()
    if ext not in TEXT_EXTENSIONS:
        raise ValueError('Unsupported text resource type: ' + ext)
    if ext == '.pyc':
        from . import pyc_editor
        return pyc_editor.decode_py27(data), 'PYC27'
    if ext == '.effbin':
        from ..vfx_io import eff_codec
        return _xml_string(eff_codec.build_canonical_eff(eff_codec.unpack_effbin(data))), 'EFFBIN'
    if ext == '.vfxbin':
        from ..vfx_io import core_vfx_unpacker
        with tempfile.TemporaryDirectory(prefix='wot_editor_vfx_') as folder:
            src = os.path.join(folder, 'resource.vfxbin')
            dest = os.path.join(folder, 'resource.vfx')
            with open(src, 'wb') as stream:
                stream.write(data)
            core_vfx_unpacker.unpack_single_vfxbin(src, dest)
            with open(dest, 'r', encoding='utf-8-sig') as stream:
                return stream.read(), 'VFXBIN'
    if data[:4] == b'EN\xa1b':  # BigWorld 0x62a14e45 in little endian
        # xml unpacker maps DataSection elements into ElementTree; preserve
        # binary format when saving rather than writing loose .model XML.
        from .packed_xml_roundtrip import editor_text_from_binary
        return editor_text_from_binary(data), 'PACKED_XML'
    try:
        content = data.decode('utf-8-sig')
        if '\x00' in content:
            raise ValueError('Unrecognized binary resource (contains NUL bytes)')
        return content, 'TEXT'
    except UnicodeDecodeError:
        raise ValueError('Resource is binary but no supported XML decoder recognizes it')


def _links_from_xml(xml_string):
    from ..vfx_io import eff_codec
    root = ET.fromstring(xml_string)
    links = []
    for inf in root.findall('influx'):
        node = inf.find('./Actions/Influx')
        if node is None:
            continue
        links.append(eff_codec.InfluxLink(
            (node.findtext('fn_influx_effect_forward') or '').strip(),
            (node.findtext('fn_influx_effect_deferred') or '').strip()))
    if root.tag != 'root':
        raise ValueError('EFFBIN must have a root element')
    if root.findall('influx') and not links:
        raise ValueError('EFFBIN influx entries lack Actions/Influx blocks')
    return links


def encode_resource(text, marker, original_data=None):
    if marker == 'EFFBIN':
        from ..vfx_io import eff_codec
        return eff_codec.pack_effbin(_links_from_xml(text))
    if marker == 'VFXBIN':
        from ..vfx_io import core_vfx_packer
        # Reuse existing WoT binary compiler, not a generic XML encoder.
        ET.fromstring(text)
        with tempfile.TemporaryDirectory(prefix='wot_editor_vfx_pack_') as folder:
            source = os.path.join(folder, 'resource.vfx')
            dest = os.path.join(folder, 'resource.vfxbin')
            with open(source, 'w', encoding='utf-8') as stream:
                stream.write(text)
            core_vfx_packer.pack_vfx_to_vfxbin(source, dest)
            with open(dest, 'rb') as stream:
                return stream.read()
    if marker == 'PYC27':
        from . import pyc_editor
        return pyc_editor.compile_py27(text)
    if marker == 'PACKED_XML':
        from .packed_xml_roundtrip import pack_edited
        if original_data is None:
            raise ValueError('Original Packed XML binary is required for safe typed re-packing')
        return pack_edited(original_data, text)
    if marker == 'TEXT':
        # Text .prefab may not be XML; do not reject non-XML prefab.
        return text.encode('utf-8')
    raise ValueError('Unknown original resource encoding: ' + str(marker))


def _choose_text_space(window):
    """Activate the Scripting-layout workspace without modifying Layout panels.

    UI translations affect visible labels; detect the standard Scripting layout
    by editor types (Text Editor + Python Console), falling back to its
    original workspace identifier. Never turn a Properties area into a Text
    Editor in whatever workspace happens to be active.
    """
    candidates=[]
    for workspace in bpy.data.workspaces:
        for screen in getattr(workspace,'screens',[]):
            types={area.type for area in screen.areas}
            if 'TEXT_EDITOR' not in types:
                continue
            score=(100 if 'CONSOLE' in types else 0)
            if workspace.name.casefold().startswith('scripting'):
                score+=50
            # Favor a complete text/console workspace over Layout whose
            # Properties editor was accidentally converted earlier.
            if 'PROPERTIES' in types and 'CONSOLE' not in types:
                score-=70
            candidates.append((score,workspace))
    if not candidates:
        raise RuntimeError('Scripting workspace with a Text Editor not found; original layout left unchanged')
    workspace=max(candidates,key=lambda item:item[0])[1]
    window.workspace=workspace
    for area in window.screen.areas:
        if area.type=='TEXT_EDITOR':
            return area.spaces.active
    raise RuntimeError('Selected Scripting workspace has no active Text Editor')


def _editor_text_name(logical):
    """Make an extensionless Text ID so Blender's built-in highlighting works.

    Text names ending in .model/.visual_processed/.vfxbin etc. are not
    recognized by Blender's built-in text-format selector. The real resource
    name and extension are NOT changed; they live in the Text ID properties.
    Blender-generated numerical suffixes (.001) are also highlightable.
    """
    basename = os.path.basename(logical.replace('\\', '/'))
    stem, extension = os.path.splitext(basename)
    stem = re.sub(r'[^\w-]+', '_', stem, flags=re.UNICODE).strip('_') or 'Resource'
    extension = re.sub(r'[^\w-]+', '_', extension.lstrip('.'), flags=re.UNICODE)
    return 'WoT_%s_%s' % (stem, extension) if extension else 'WoT_%s' % stem


def open_index_resource(idx, logical, window, archive=None):
    record = idx.lookup_from_archive(logical, archive) if archive else idx.lookup(logical)
    if record is None:
        raise FileNotFoundError(logical)
    if not supported(logical):
        raise ValueError('Cannot edit this file as text: ' + logical)
    data = idx.read_record_bytes(record, max_bytes=MAX_EDITOR_BYTES)
    content, marker = decode_resource(logical, data)
    # Each open creates a distinct Text datablock; metadata cannot outlive it.
    text = bpy.data.texts.new(_editor_text_name(logical))
    text.from_string(content)
    text[KEY_PATH] = logical
    text[KEY_SOURCE] = record['source']
    text[KEY_FORMAT] = marker
    text[KEY_ARCHIVE] = record.get('archive', '')
    text[KEY_GAME] = idx.game_path
    text[KEY_BASE_HASH] = hashlib.sha256(data).hexdigest()
    text[KEY_OPEN_TEXT_HASH] = hashlib.sha256(content.encode('utf-8')).hexdigest()
    # Never give it a temporary Windows filename which Blender might save to.
    text.filepath = ''
    text.use_fake_user = False
    space = _choose_text_space(window)
    space.text = text
    # Syntax highlighting is a SpaceTextEditor setting, not an XML declaration.
    # Extensionless text IDs use Blender's built-in generic/Python highlighter.
    # Do not enable live Python execution for an XML document.
    space.show_syntax_highlight = True
    space.use_live_edit = False
    return text


def _read_original_resource(idx, logical, text):
    """Read the precise VFS layer that created this Text datablock.

    The current overlay can already have a higher-priority res_mods override.
    Original types must NEVER be inferred from an unrelated layer.
    """
    source = str(text.get(KEY_SOURCE, '') or '')
    archive = str(text.get(KEY_ARCHIVE, '') or '')
    record = idx.lookup(logical)
    if not (record and record.get('source') == source and
            (source == 'RES_MODS' or str(record.get('archive') or '') == archive)):
        if source not in ('PKG', 'WOTMOD') or not archive:
            raise ValueError('Original source is no longer accessible')
        row = idx.db.execute(
            'SELECT physical_entry,size FROM files WHERE logical_key=? AND source=? AND archive=? LIMIT 1',
            (logical.casefold(), source, archive)).fetchone()
        if row is None:
            raise ValueError('Original Packed XML archive source has changed')
        record = {'source': source, 'archive': archive, 'entry': row[0], 'size': row[1]}
    data = idx.read_record_bytes(record, max_bytes=MAX_EDITOR_BYTES)
    expected = str(text.get(KEY_BASE_HASH, '') or '')
    if expected and hashlib.sha256(data).hexdigest() != expected:
        raise ValueError('Source changed since this Text was opened; refusing unsafe re-pack')
    return data


class WOTVFS_OT_SaveText(bpy.types.Operator):
    bl_idname = 'wot_vfs.save_text'
    bl_label = 'Save WoT resource to res_mods'
    bl_description = 'Serialize to original WoT format and save under the virtual resource path in res_mods'
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        text = getattr(getattr(context, 'space_data', None), 'text', None)
        return bool(text and text.get(KEY_PATH) and text.get(KEY_FORMAT))

    def execute(self, context):
        text = context.space_data.text
        try:
            from . import _index
            idx = _index(context)
            if os.path.normcase(os.path.abspath(idx.game_path)) != os.path.normcase(os.path.abspath(text[KEY_GAME])):
                raise ValueError('Text belongs to a different WoT installation')
            logical = str(text[KEY_PATH])
            marker = str(text[KEY_FORMAT])
            original_data = _read_original_resource(idx, logical, text) if marker in ('PACKED_XML', 'PYC27') else None
            edited_content = text.as_string()
            if (marker == 'PYC27' and original_data is not None and
                    hashlib.sha256(edited_content.encode('utf-8')).hexdigest() ==
                    str(text.get(KEY_OPEN_TEXT_HASH, ''))):
                # Never recompile a decompiled but unmodified .pyc: exact
                # original game bytecode is safer and byte-for-byte identical.
                data = original_data
            else:
                data = encode_resource(edited_content, marker, original_data=original_data)
            target = idx.target_in_res_mods(logical)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            # Atomic replacement prevents corruption on compiler/save failure.
            with tempfile.NamedTemporaryFile(mode='wb', prefix='.wot_vfs_',
                                             dir=os.path.dirname(target), delete=False) as out:
                temp_path = out.name
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            try:
                os.replace(temp_path, target)
            finally:
                if os.path.exists(temp_path):
                    os.unlink(temp_path)
            idx.scan_res_mods()
            text[KEY_SOURCE] = 'RES_MODS'
            text[KEY_ARCHIVE] = ''
            text[KEY_BASE_HASH] = hashlib.sha256(data).hexdigest()
            text[KEY_OPEN_TEXT_HASH] = hashlib.sha256(edited_content.encode('utf-8')).hexdigest()
            text['wot_vfs_saved_to'] = target
            self.report({'INFO'}, 'Saved into res_mods: '+logical)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, 'WoT save failed: '+str(exc))
            return {'CANCELLED'}


def draw_text_save(self, context):
    text = getattr(getattr(context, 'space_data', None), 'text', None)
    if text is not None and text.get(KEY_PATH):
        self.layout.operator('wot_vfs.save_text',text='Save to res_mods',icon='FILE_TICK')
        if text.get(KEY_FORMAT) == 'PYC27':
            self.layout.operator('wot_vfs.pyc_setup',text='',icon='PREFERENCES')


def register():
    bpy.utils.register_class(WOTVFS_OT_SaveText)
    bpy.types.TEXT_HT_header.append(draw_text_save)


def unregister():
    try:
        bpy.types.TEXT_HT_header.remove(draw_text_save)
    except Exception:
        pass
    bpy.utils.unregister_class(WOTVFS_OT_SaveText)
