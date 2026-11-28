# -*- coding: utf-8 -*-
"""WoT DDS to a material texture node; never retain a temporary Windows source."""
import os
import tempfile
import bpy

from . import image_editor
from .index import normal_path


def is_dds(path):
    return str(path or '').replace('\\', '/').lower().endswith('.dds')


def _local_dds(source):
    """Import a local Windows DDS as a packed preview with its original format."""
    with open(source, 'rb') as fh:
        raw = fh.read(image_editor.MAX_DDS_BYTES + 1)
    if len(raw) > image_editor.MAX_DDS_BYTES:
        raise ValueError('DDS is too large')
    fmt, mips = image_editor.dds_header(raw)
    with tempfile.TemporaryDirectory(prefix='wot_texture_material_') as tmp:
        out = os.path.join(tmp, 'preview')
        os.makedirs(out)
        preview = None
        for ext in ('tga', 'png'):
            try:
                image_editor._run_converter([image_editor._texconv_path(), '-ft', ext, '-y', '-o', out, source])
                preview = image_editor._converted_file(out, os.path.splitext(os.path.basename(source))[0], '.' + ext)
                break
            except (RuntimeError, FileNotFoundError):
                continue
        if preview is None:
            raise RuntimeError('Failed to decode DDS for Blender')
        image = bpy.data.images.load(preview, check_existing=False)
        try:
            image.pack()
            image.filepath = ''
            image.name = os.path.basename(source)
            image[image_editor.KEY_DDS_FORMAT] = fmt
            image[image_editor.KEY_DDS_MIPS] = int(mips)
            return image
        except Exception:
            bpy.data.images.remove(image)
            raise


def resource_location(source, context=None):
    """Logical directory, DDS source path (if any), independent of UI picker."""
    source = str(source or '').strip().replace('\\', '/')
    if not source:
        return '', ''
    if not is_dds(source):
        return source.rstrip('/'), ''
    from . import import_session
    if os.path.isabs(source):
        staged = import_session.stage_for_path(source)
        if staged is not None and staged[1]:
            source = staged[1]
    return source.rpartition('/')[0], source


def assign_texture(mat, property_name, selected_source, context=None):
    """Set only the WoT virtual folder + packed Blender Image + source DDS format.

    This does not create any new WoT resource. A pure folder selection leaves
    the existing image/format untouched, matching SET FROM BLENDER semantics.
    """
    from ..wot_material_state import texture_node, find_item, add_property_nodes
    resource_dir, texture_source = resource_location(selected_source, context)
    item = find_item(mat, property_name, 'TEXTURE')
    if item is None:
        item = add_property_nodes(mat, 'TEXTURE', property_name)
    if item is None:
        raise ValueError('Texture property does not exist: ' + property_name)
    if not texture_source:
        item.imported_path = resource_dir
        return None

    image = None
    try:
        if os.path.isabs(texture_source):
            if not os.path.isfile(texture_source):
                raise FileNotFoundError(texture_source)
            image = _local_dds(texture_source)
        else:
            from . import _index
            index = _index(context or bpy.context)
            logical = normal_path(texture_source)
            if index.lookup(logical) is None:
                raise FileNotFoundError('WoT DDS not found: ' + logical)
            image = image_editor.open_index_image(index, logical, None, show_paint=False)
            # Export filename always equals original DDS filename (no WoT_ prefix).
            image.name = os.path.basename(logical)
        node = texture_node(mat, property_name)
        if node is None:
            raise RuntimeError('WoT texture node is missing: ' + property_name)
        node.image = image
        item.imported_path = resource_dir
        item.dds_format = str(image[image_editor.KEY_DDS_FORMAT])
        item.dds_auto_format = item.dds_format
        item.texture_fallback_name = os.path.basename(texture_source)
        return image
    except Exception:
        # Do not leak a newly-created Image if the node cannot accept it.
        if image is not None and image.users == 0:
            bpy.data.images.remove(image)
        raise
