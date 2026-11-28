# -*- coding: utf-8 -*-
"""Non-destructive WoT VFS DDS <-> Blender Texture Paint bridge.

Only `Save to res_mods` writes resource files. Archives are read-only.
Binary DDS pixel format, source layer and virtual path are stored in each Image ID.
Neither a temporary Windows path nor an XML marker is persisted as a source path.
"""
import os
import struct
import subprocess
import tempfile

import bpy


KEY_PATH = 'wot_vfs_resource_path'
KEY_GAME = 'wot_vfs_game_path'
KEY_ORIGIN = 'wot_vfs_origin'
KEY_ARCHIVE = 'wot_vfs_archive'
KEY_ENTRY = 'wot_vfs_archive_entry'
KEY_DDS_FORMAT = 'wot_vfs_dds_format'
KEY_DDS_MIPS = 'wot_vfs_dds_mips'
KEY_ENCODED_ONCE = 'wot_vfs_dds_edited_and_encoded'
KEY_IMAGE_KIND = 'wot_vfs_image_kind'  # 'PNG' or 'DDS'
MAX_DDS_BYTES = 256 * 1024 * 1024
MAX_IMAGE_BUFFER_BYTES = 512 * 1024 * 1024

# Explicit DXGI -> texconv formats. Unknown formats are NEVER silently BC1.
DXGI_FORMATS = {
    28:'R8G8B8A8_UNORM', 29:'R8G8B8A8_UNORM_SRGB',
    61:'R8_UNORM',
    71:'BC1_UNORM', 72:'BC1_UNORM_SRGB',
    74:'BC2_UNORM', 75:'BC2_UNORM_SRGB',
    77:'BC3_UNORM', 78:'BC3_UNORM_SRGB',
    80:'BC4_UNORM', 81:'BC4_SNORM',
    83:'BC5_UNORM', 84:'BC5_SNORM',
    87:'B8G8R8A8_UNORM', 88:'B8G8R8X8_UNORM', 91:'B8G8R8A8_UNORM_SRGB',
    98:'BC7_UNORM', 99:'BC7_UNORM_SRGB',
}
LEGACY_FOURCC = {
    b'DXT1':'BC1_UNORM', b'DXT3':'BC2_UNORM', b'DXT5':'BC3_UNORM',
    b'ATI1':'BC4_UNORM', b'BC4U':'BC4_UNORM',
    b'ATI2':'BC5_UNORM', b'BC5U':'BC5_UNORM',
}


def supported(logical):
    return os.path.splitext(logical)[1].lower() in ('.dds', '.png')


def dds_header(data):
    """Determine actual on-disk 2D format/mips without changing image data."""
    if len(data) < 128 or data[:4] != b'DDS ':
        raise ValueError('DDS magic/header missing')
    if struct.unpack_from('<I', data, 4)[0] != 124:
        raise ValueError('DDS header length is not 124 bytes')
    height, width = struct.unpack_from('<2I', data, 12)
    # DDS_HEADER: height @12, width @16, depth @24, mip count @28.
    depth = struct.unpack_from('<I', data, 24)[0]
    mips = struct.unpack_from('<I', data, 28)[0] or 1
    if not (width and height) or (depth not in (0,1)):
        raise ValueError('Only 2D DDS textures can be edited in Texture Paint')
    if width * height * 16 > MAX_IMAGE_BUFFER_BYTES:
        raise ValueError('DDS dimensions exceed the safe Texture Paint memory limit')
    caps2 = struct.unpack_from('<I', data, 112)[0]
    if caps2 & 0x00000200:  # DDSCAPS2_CUBEMAP
        raise ValueError('Cube map DDS cannot be edited as a single 2D image')
    pf_flags = struct.unpack_from('<I', data, 80)[0]
    fourcc = data[84:88]
    fmt = None
    if pf_flags & 0x4:
        if fourcc == b'DX10':
            if len(data) < 148:
                raise ValueError('Truncated DDS DX10 header')
            dxgi, dimension, misc_flag, array_size = struct.unpack_from('<4I', data, 128)
            if dimension != 3 or array_size != 1 or (misc_flag & 0x4):
                raise ValueError('Array, 3D and cube DDS cannot be edited as single images')
            fmt = DXGI_FORMATS.get(dxgi)
        else:
            fmt = LEGACY_FOURCC.get(fourcc)
    elif pf_flags & 0x40:
        bits = struct.unpack_from('<I', data, 88)[0]
        red, green, blue, alpha = struct.unpack_from('<4I', data, 92)
        if bits == 32 and (red,green,blue,alpha) == (0x00ff0000,0x0000ff00,0x000000ff,0xff000000):
            fmt = 'B8G8R8A8_UNORM'
        elif bits == 32 and (red,green,blue,alpha) == (0x000000ff,0x0000ff00,0x00ff0000,0xff000000):
            fmt = 'R8G8B8A8_UNORM'
        elif bits == 8 and red == 0xff:
            fmt = 'R8_UNORM'
    if not fmt:
        raise ValueError('DDS pixel format is not supported for loss-safe re-export: %r' % fourcc)
    return fmt, mips



def png_header(data):
    if len(data) < 33 or data[:8] != b'\x89PNG\r\n\x1a\n':
        raise ValueError('Invalid PNG image header')
    if data[12:16] != b'IHDR':
        raise ValueError('PNG IHDR missing')
    width, height = struct.unpack_from('>2I', data, 16)
    if not width or not height or width * height * 16 > MAX_IMAGE_BUFFER_BYTES:
        raise ValueError('PNG image dimensions exceed safe limits')
    return width, height


def _open_png(index, logical, window, archive=None, show_paint=True):
    record = index.lookup_from_archive(logical, archive) if archive else index.lookup(logical)
    if not record:
        raise FileNotFoundError(logical)
    raw = index.read_record_bytes(record, max_bytes=MAX_DDS_BYTES)
    png_header(raw)
    # Blender needs a real path to load the file; the temporary path is NEVER
    # stored in the Image datablock or written into any WoT resource field.
    with tempfile.TemporaryDirectory(prefix='wot_vfs_png_view_') as temp:
        src = os.path.join(temp, 'resource.png')
        with open(src, 'wb') as stream:
            stream.write(raw)
        image = bpy.data.images.load(src, check_existing=False)
        try:
            image.pack()
            image.filepath = ''
            image.name = 'WoT_' + os.path.basename(logical)
            image[KEY_PATH] = logical
            image[KEY_GAME] = index.game_path
            image[KEY_ORIGIN] = record['source']
            image[KEY_ARCHIVE] = record.get('archive', '')
            image[KEY_ENTRY] = record.get('entry', '') if record['source'] in ('PKG','WOTMOD') else ''
            image[KEY_IMAGE_KIND] = 'PNG'
            image[KEY_ENCODED_ONCE] = False
            if show_paint:
                _choose_image_area(window, image)
            return image
        except Exception:
            bpy.data.images.remove(image)
            raise


def _original_png(index, image, logical):
    archive = str(image.get(KEY_ARCHIVE, '') or '')
    origin = str(image.get(KEY_ORIGIN, '') or '')
    if origin in ('PKG', 'WOTMOD'):
        entry = str(image.get(KEY_ENTRY, '') or '')
        if not archive or not entry:
            raise FileNotFoundError('Original PNG archive entry is missing')
        record = {'source': origin, 'archive': archive, 'entry': entry, 'size': 0}
    elif origin == 'RES_MODS':
        record = {'source':'RES_MODS','entry':index.target_in_res_mods(logical),'size':0}
    else:
        raise ValueError('Unknown PNG source')
    raw = index.read_record_bytes(record, max_bytes=MAX_DDS_BYTES)
    png_header(raw)
    return raw


def _encode_png(image):
    with tempfile.TemporaryDirectory(prefix='wot_vfs_png_save_') as folder:
        temporary = os.path.join(folder, 'edited.png')
        old_path = image.filepath_raw
        old_format = image.file_format
        try:
            image.filepath_raw = temporary
            image.file_format = 'PNG'
            image.save(filepath=temporary)
        finally:
            image.filepath_raw = old_path
            image.file_format = old_format
        with open(temporary, 'rb') as stream:
            raw = stream.read()
        png_header(raw)
        return raw

def _texconv_path():
    converter = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'texconv.exe')
    if not os.path.isfile(converter):
        raise FileNotFoundError('texconv.exe is missing from io_bigworld_model')
    return converter


def _run_converter(args):
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, timeout=180, creationflags=flags)
    if result.returncode:
        raise RuntimeError('texconv failed: ' + (result.stdout or '')[-900:])


def _converted_file(directory, stem, ext):
    for name in os.listdir(directory):
        if os.path.splitext(name)[0].lower() == stem.lower() and name.lower().endswith(ext):
            return os.path.join(directory,name)
    raise RuntimeError('texconv did not generate a %s output' % ext)


def _texture_workspace_target(window):
    """Find a TEXTURE PAINT workspace/screen pair without reading ui_mode.

    Blender does not necessarily update ``window.screen`` synchronously with
    ``window.workspace`` when switching from a modal popup. The selected
    workspace's saved ``screen`` is the reliable target for its Image Editor.
    This function never repurposes a Layout/Properties editor.
    """
    candidates = []
    for workspace in bpy.data.workspaces:
        name = workspace.name.casefold().replace(' ', '').replace('_', '')
        named_paint = ('texturepaint' in name or
                       ('texture' in name and 'paint' in name))
        for screen in getattr(workspace, 'screens', ()):
            areas = tuple(getattr(screen, 'areas', ()))
            images = [area for area in areas if area.type == 'IMAGE_EDITOR']
            if not images:
                continue
            has_view = any(area.type == 'VIEW_3D' for area in areas)
            # Prefer the named Texture Paint workspace, but support translated
            # or renamed workspaces with the characteristic editor layout.
            if not named_paint and not has_view:
                continue
            leftmost = min(images, key=lambda area: area.x)
            score = (200 if named_paint else 0)
            score += (80 if has_view else 0)
            score += (15 if leftmost.x < 100 else 0)
            if workspace == window.workspace:
                score += 5
            candidates.append((score, workspace, screen, leftmost))
    if not candidates:
        raise RuntimeError('No Texture Paint workspace with an Image Editor exists. '
                           'Restore the Texture Paint workspace or add an Image Editor there.')
    _, workspace, screen, area = max(candidates, key=lambda item: item[0])
    return workspace, screen, area


def _choose_image_area(window, image):
    """Show Image in the target workspace, including deferred screen switches.

    No UI modes are forced: Blender 4.3 can have invalid/intermediate
    SpaceImageEditor.ui_mode values while an area changes. Displaying an Image
    only requires SpaceImageEditor.image and optionally pinning that image.
    """
    workspace, target_screen, target_area = _texture_workspace_target(window)

    def bind(area):
        if area.type != 'IMAGE_EDITOR':
            return False
        space = area.spaces.active
        space.image = image
        try:
            space.use_image_pin = True
        except (AttributeError, TypeError):
            pass
        try:
            area.tag_redraw()
        except (AttributeError, RuntimeError):
            pass
        return True

    # Populate the stored target screen *before* switching workspaces. This
    # handles the case where the workspace switch is delayed by a VFS dialog.
    bind(target_area)
    window.workspace = workspace

    # Blender may still report the previous window.screen this same tick.
    # Never take that as evidence that the target has no Image Editor.
    try:
        active_screen = window.screen
        if active_screen == target_screen:
            areas = [a for a in active_screen.areas if a.type == 'IMAGE_EDITOR']
            if areas:
                bind(min(areas, key=lambda a: a.x))
    except (AttributeError, RuntimeError):
        pass

    # A single deferred rebind after Blender completes the workspace switch.
    # Unlike polling, this does not install a persistent timer/CPU loop.
    def after_switch():
        try:
            if image.name not in bpy.data.images:
                return None
            if window.workspace != workspace:
                return None
            screen = window.screen
            areas = [a for a in screen.areas if a.type == 'IMAGE_EDITOR']
            if areas:
                bind(min(areas, key=lambda a: a.x))
        except (ReferenceError, AttributeError, RuntimeError):
            pass
        return None

    bpy.app.timers.register(after_switch, first_interval=0.10)
    return target_area.spaces.active


def open_index_image(index, logical, window, archive=None, *, show_paint=True):
    """Read DDS from overlay, convert a temporary preview and pack into Blender."""
    if not supported(logical):
        raise ValueError('Not a WoT texture: '+logical)
    if os.path.splitext(logical)[1].lower() == '.png':
        return _open_png(index, logical, window, archive, show_paint=show_paint)
    record=index.lookup_from_archive(logical,archive) if archive else index.lookup(logical)
    if not record:
        raise FileNotFoundError(logical)
    raw=index.read_record_bytes(record,max_bytes=MAX_DDS_BYTES)
    fmt,mips=dds_header(raw)
    texconv=_texconv_path()
    # Validate the destination workspace before allocating a new Image ID.
    # This is read-only; do not switch layouts if preview decoding fails.
    with tempfile.TemporaryDirectory(prefix='wot_vfs_dds_view_') as temp:
        source=os.path.join(temp,'resource.dds')
        output=os.path.join(temp,'preview')
        os.makedirs(output)
        with open(source,'wb') as stream:stream.write(raw)
        preview=None
        for extension in ('tga','png'):
            try:
                _run_converter([texconv,'-ft',extension,'-y','-o',output,source])
                preview=_converted_file(output,'resource','.'+extension)
                break
            except (RuntimeError, FileNotFoundError):
                continue
        if preview is None:
            raise RuntimeError('DDS decode failed (TGA and PNG). Texture not imported')
        image=bpy.data.images.load(preview,check_existing=False)
        try:
            image.pack()
            image.filepath=''
            image.name='WoT_'+os.path.basename(logical)
            image[KEY_PATH]=logical
            image[KEY_GAME]=index.game_path
            image[KEY_ORIGIN]=record['source']
            image[KEY_ARCHIVE]=record.get('archive','')
            image[KEY_ENTRY]=record.get('entry','') if record['source'] in ('PKG','WOTMOD') else ''
            image[KEY_IMAGE_KIND]='DDS'
            image[KEY_DDS_FORMAT]=fmt
            image[KEY_DDS_MIPS]=int(mips)
            image[KEY_ENCODED_ONCE]=False
            if show_paint:
                _choose_image_area(window, image)
            return image
        except Exception:
            bpy.data.images.remove(image)
            raise


def _encode_image(index,image):
    original_fmt=str(image[KEY_DDS_FORMAT])
    original_mips=int(image[KEY_DDS_MIPS])
    with tempfile.TemporaryDirectory(prefix='wot_vfs_dds_save_') as temp:
        png=os.path.join(temp,'edited.png')
        outdir=os.path.join(temp,'output')
        os.makedirs(outdir)
        old_path=image.filepath_raw
        old_fmt=image.file_format
        try:
            image.filepath_raw=png
            image.file_format='PNG'
            image.save(filepath=png)
        finally:
            image.filepath_raw=old_path
            image.file_format=old_fmt
        if not os.path.isfile(png):
            raise RuntimeError('Cannot render edited texture as temporary PNG')
        # Specify exact original DXGI format and mip count. No automatic BC1/BC3 fallback.
        _run_converter([_texconv_path(),'-y','-sepalpha','-f',original_fmt,
                        '-m',str(original_mips),'-o',outdir,png])
        out=_converted_file(outdir,'edited','.dds')
        with open(out,'rb') as stream: payload=stream.read()
        fmt,mips=dds_header(payload)
        if fmt != original_fmt or mips != original_mips:
            raise ValueError('DDS format/mip mismatch (%s/%s -> %s/%s)'%(
                original_fmt,original_mips,fmt,mips))
        return payload


class WOTVFS_OT_SaveDDS(bpy.types.Operator):
    bl_idname='wot_vfs.save_dds'
    bl_label='Save WoT image to res_mods'
    bl_description='Save WoT PNG unchanged/edited as PNG, or save DDS with the original DDS format'
    bl_options={'REGISTER'}

    @classmethod
    def poll(cls,context):
        image=getattr(getattr(context,'space_data',None),'image',None)
        return bool(image and image.get(KEY_PATH) and
                    (image.get(KEY_IMAGE_KIND) == 'PNG' or image.get(KEY_DDS_FORMAT)))

    def execute(self,context):
        image=context.space_data.image
        try:
            from . import _index, _GLOBAL_RESULTS_CACHE
            idx=_index(context)
            if os.path.normcase(os.path.abspath(idx.game_path)) != os.path.normcase(os.path.abspath(image[KEY_GAME])):
                raise ValueError('Texture belongs to a different WoT installation')
            logical=str(image[KEY_PATH])
            if image.get(KEY_IMAGE_KIND) == 'PNG' or logical.lower().endswith('.png'):
                if not image.is_dirty and not image.get(KEY_ENCODED_ONCE, False):
                    payload = _original_png(idx, image, logical)
                    reencoded = False
                else:
                    payload = _encode_png(image)
                    reencoded = True
                suffix = '.png'
            else:
                payload, reencoded = _save_dds_payload(idx, image, logical)
                suffix = '.dds'
            target=idx.target_in_res_mods(logical)
            os.makedirs(os.path.dirname(target),exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='wb',prefix='.wot_vfs_',suffix=suffix,
                                             dir=os.path.dirname(target),delete=False) as stream:
                staging=stream.name
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.replace(staging,target)
            finally:
                if os.path.exists(staging):os.unlink(staging)
            if reencoded:
                image[KEY_ENCODED_ONCE]=True
            image['wot_vfs_saved_to']=logical
            idx.scan_res_mods()
            _GLOBAL_RESULTS_CACHE.clear()
            self.report({'INFO'},'Image saved to res_mods: '+logical)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},'WoT image save failed: '+str(exc))
            return {'CANCELLED'}


def _save_dds_payload(idx, image, logical):
    # An untouched source may retain the original byte-for-byte DDS.
    # Once encoded after painting, always encode again rather than
    # accidentally restoring original .pkg bytes from an old archive.
    if not image.is_dirty and not image.get(KEY_ENCODED_ONCE,False):
        archive=str(image.get(KEY_ARCHIVE,'') or '')
        origin=str(image.get(KEY_ORIGIN,'') or '')
        if origin in ('PKG','WOTMOD'):
            entry=str(image.get(KEY_ENTRY,'') or '')
            if not archive or not entry:
                raise FileNotFoundError('Original DDS archive entry metadata is missing')
            source={'source':origin,'archive':archive,'entry':entry,'size':0}
        elif origin == 'RES_MODS':
            source={'source':'RES_MODS','entry':idx.target_in_res_mods(logical),'size':0}
        else:
            raise ValueError('Unknown original texture source')
        payload=idx.read_record_bytes(source,max_bytes=MAX_DDS_BYTES)
        fmt,mips=dds_header(payload)
        if fmt != image[KEY_DDS_FORMAT] or mips != image[KEY_DDS_MIPS]:
            raise ValueError('Original DDS format changed since import')
        reencoded=False
    else:
        payload=_encode_image(idx,image)
        reencoded=True
    return payload, reencoded

def _draw_image_save(self,context):
    space=getattr(context,'space_data',None)
    image=getattr(space,'image',None)
    if image and image.get(KEY_PATH) and (image.get(KEY_IMAGE_KIND) == 'PNG' or image.get(KEY_DDS_FORMAT)):
        self.layout.operator('wot_vfs.save_dds',text='Save to res_mods',icon='FILE_TICK')


def register():
    bpy.utils.register_class(WOTVFS_OT_SaveDDS)
    bpy.types.IMAGE_HT_header.append(_draw_image_save)


def unregister():
    try:bpy.types.IMAGE_HT_header.remove(_draw_image_save)
    except Exception:pass
    bpy.utils.unregister_class(WOTVFS_OT_SaveDDS)
