# -*- coding: utf-8 -*-

import bpy
from bpy_extras.io_utils import ExportHelper, ImportHelper

from .exporter import can_export_animation_object, export_bw_animation, resolve_animation_export_target
from .importer import load_bw_animation
from .metadata import (
    PACKAGING_ENUM_ITEMS,
    PROP_HAS_MODEL_REFERENCE,
    PROP_SOURCE_HAS_MODEL_REFERENCE,
    model_path_from_armature,
    recover_source_file_metadata,
    source_model_path_from_action,
)


def _active_action(obj):
    _armature, action = resolve_animation_export_target(obj)
    return action


def _target_armature(obj):
    armature, _action = resolve_animation_export_target(obj)
    return armature


def _strip_anim_extension(name):
    name = str(name or "")
    low = name.lower()
    for ext in (".anim_processed", ".animation"):
        if low.endswith(ext):
            return name[:-len(ext)]
    return name


def _default_export_basename(obj, action):
    """Give manually-authored clips an Armature-specific default filename.

    Blender's default Action names (Action, Action.001, ...) are global and can
    easily be identical-looking across several SEQ models.  The actual export
    target is Armature-local, so reflect that in the suggested filename too.
    Imported clips keep their resource filename when metadata is available.
    """
    for key in ("bw_anim_resource_path", "bw_anim_source_path", "bw_anim_last_export_resource_path", "bw_anim_last_export_path"):
        try:
            value = str(action.get(key, "") or "").replace("\\", "/")
        except Exception:
            value = ""
        if value:
            base = _strip_anim_extension(value.rsplit("/", 1)[-1])
            if base:
                return base

    armature = _target_armature(obj)
    arm_name = str(getattr(armature, "name", "Armature") or "Armature")
    action_name = _strip_anim_extension(str(getattr(action, "name", "Animation") or "Animation")) or "Animation"
    if action_name.lower().startswith(arm_name.lower()):
        return action_name
    return "%s_%s" % (arm_name, action_name)


class WOT_OT_ImportAnimation(bpy.types.Operator, ImportHelper):
    bl_idname = "import_model.bwanim"
    bl_label = "Import BigWorld Animation"
    bl_options = {"UNDO"}

    filename_ext = ""
    filter_glob: bpy.props.StringProperty(default="*.anim*;*.animation", options={"HIDDEN"})

    def execute(self, context):
        try:
            from ..seq_io.resource_paths import logical_resource
            logical = logical_resource(str(self.filepath))
            result = load_bw_animation(str(self.filepath), logical_resource_path=logical)
            if result is None:
                self.report({"ERROR"}, "Unsupported or unreadable BigWorld animation file")
                return {"CANCELLED"}
        except Exception as exc:
            self.report({"ERROR"}, f"Animation import failed: {exc}")
            return {"CANCELLED"}
        return {"FINISHED"}


class WOT_OT_ExportAnimation(bpy.types.Operator, ExportHelper):
    bl_idname = "export_model.bwanim"
    bl_label = "Export BigWorld Animation"
    # No Blender Operator Presets row in the file browser.
    bl_options = set()

    filename_ext = ".anim_processed"
    filter_glob: bpy.props.StringProperty(
        default="*.anim_processed;*.animation",
        options={"HIDDEN"},
    )

    packaging_auto: bpy.props.BoolProperty(
        name="Automatic Packaging",
        description=(
            "Generate and validate all four animation package formats, then export "
            "the one with the smallest final file size"
        ),
        default=True,
        options={"SKIP_SAVE"},
    )

    packaging_format: bpy.props.EnumProperty(
        name="Packaging Format",
        items=PACKAGING_ENUM_ITEMS,
        default="3",
        options={"SKIP_SAVE"},
    )

    export_fps: bpy.props.FloatProperty(
        name="FPS",
        description=(
            "Sampling rate written into the exported animation. This is independent "
            "from Automatic Packaging and may differ from the source animation FPS"
        ),
        default=30.0,
        min=0.001,
        soft_max=240.0,
        precision=3,
        options={"SKIP_SAVE"},
    )

    model_reference: bpy.props.BoolProperty(
        name="Model Reference",
        description="Write the animation's model resource path into the animation header",
        default=True,
        options={"SKIP_SAVE"},
    )

    model_path: bpy.props.StringProperty(
        name="Model Path",
        description="WoT resource path written into the animation header",
        default="",
        options={"SKIP_SAVE"},
    )

    @classmethod
    def poll(cls, context):
        return can_export_animation_object(getattr(context, "active_object", None))

    def invoke(self, context, event):
        obj = context.active_object
        action = _active_action(obj)

        if action is not None:
            # Recover source/model metadata for old Actions if possible, but do
            # not inherit the imported package type. Automatic Packaging is now
            # based only on the smallest validated output.
            recover_source_file_metadata(action)
            self.packaging_format = "3"

            armature = _target_armature(obj) or obj
            self.model_path = model_path_from_armature(armature, action)
            # Each invocation defaults to the source file's model-reference
            # state. This is intentionally independent from Automatic Packaging;
            # the user can still toggle Model Reference off for this export.
            if PROP_SOURCE_HAS_MODEL_REFERENCE in action:
                self.model_reference = bool(action.get(PROP_SOURCE_HAS_MODEL_REFERENCE, False))
            else:
                recovered_source_model = source_model_path_from_action(action)
                if recovered_source_model:
                    self.model_reference = True
                    self.model_path = recovered_source_model
                elif PROP_HAS_MODEL_REFERENCE in action:
                    self.model_reference = bool(action.get(PROP_HAS_MODEL_REFERENCE, False))
                else:
                    self.model_reference = bool(self.model_path)

            if not self.filepath:
                self.filepath = _default_export_basename(obj, action) + self.filename_ext

        # FPS is a normal export parameter, not part of Automatic Packaging.
        # Default to the current Blender scene rate and let the user edit it.
        try:
            base = float(getattr(context.scene.render, "fps_base", 1.0) or 1.0)
            scene_fps = float(context.scene.render.fps) / base
            if scene_fps > 0.0:
                self.export_fps = scene_fps
        except Exception:
            pass

        return ExportHelper.invoke(self, context, event)

    def draw(self, context):
        layout = self.layout
        obj = context.active_object
        action = _active_action(obj)

        box = layout.box()
        box.label(text="Animation Packaging", icon="PACKAGE")
        box.prop(self, "packaging_auto")
        if not self.packaging_auto:
            box.prop(self, "packaging_format")
        else:
            box.label(text="Smallest validated package will be selected", icon="INFO")

        source_box = layout.box()
        source_box.label(text="Resolved Skeletal Source", icon="BONE_DATA")
        armature = _target_armature(obj)
        source_box.label(text="Armature: %s" % (getattr(armature, "name", "<none>") if armature else "<none>"))
        source_box.label(text="Pose Action: %s" % (getattr(action, "name", "<none>") if action else "<none>"))
        source_box.label(text="SEQ object/property Actions are excluded", icon="CHECKMARK")

        box = layout.box()
        box.label(text="Animation Timing", icon="TIME")
        box.prop(self, "export_fps")

        box = layout.box()
        box.label(text="Model Reference", icon="ARMATURE_DATA")
        box.prop(self, "model_reference")
        if self.model_reference:
            from ..wot_vfs.path_picker import draw_operator_path
            draw_operator_path(box, self, 'model_path', kind='MODEL')
        else:
            box.label(text="No model path will be written into the animation", icon="INFO")

    def execute(self, context):
        obj = context.active_object
        try:
            package_flag = None if self.packaging_auto else int(self.packaging_format)
            export_bw_animation(
                obj,
                str(self.filepath),
                packaging_auto=self.packaging_auto,
                package_flag=package_flag,
                output_fps=float(self.export_fps),
                write_model_reference=self.model_reference,
                model_path=self.model_path,
            )
        except Exception as exc:
            self.report({"ERROR"}, f"Animation export failed: {exc}")
            return {"CANCELLED"}
        return {"FINISHED"}


CLASSES = (
    WOT_OT_ImportAnimation,
    WOT_OT_ExportAnimation,
)


def menu_import(self, context):
    self.layout.operator(
        WOT_OT_ImportAnimation.bl_idname,
        text="BigWorld Animation (.anim_processed / .animation)",
        icon="ANIM",
    )


def menu_export(self, context):
    # Always show the exporter. WOT_OT_ExportAnimation.poll() decides whether
    # the current active object/action is a valid anim_processed source.
    self.layout.operator(
        WOT_OT_ExportAnimation.bl_idname,
        text="BigWorld Animation (.anim_processed)",
        icon="ANIM",
    )
