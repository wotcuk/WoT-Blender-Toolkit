# -*- coding: utf-8 -*-
"""WoT segmented chassis subsystem."""

import bpy

from .data import WOTSegmentTrackSettings
from .physical import (
    WOTPhysicalTrackSettings,
    REPRESENTATION_ITEMS,
    REP_SPLINE,
    representation_update,
    property_classes as physical_property_classes,
    operator_classes as physical_operator_classes,
    register_runtime as register_physical_runtime,
    unregister_runtime as unregister_physical_runtime,
)
from .operators import classes as operator_classes
from .ui import classes as ui_classes
from .sync import register_handler, unregister_handler

classes = (
    WOTSegmentTrackSettings,
) + tuple(physical_property_classes) + (
    WOTPhysicalTrackSettings,
) + tuple(operator_classes) + tuple(physical_operator_classes) + tuple(ui_classes)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.wot_segment_track = bpy.props.PointerProperty(type=WOTSegmentTrackSettings)
    bpy.types.Object.wot_physical_track = bpy.props.PointerProperty(type=WOTPhysicalTrackSettings)
    bpy.types.Object.wot_track_representation = bpy.props.EnumProperty(
        name='Track Representation',
        items=REPRESENTATION_ITEMS,
        default=REP_SPLINE,
        update=representation_update,
    )
    register_handler()
    register_physical_runtime()


def unregister():
    unregister_physical_runtime()
    unregister_handler()
    for attr in ('wot_track_representation', 'wot_physical_track', 'wot_segment_track'):
        try:
            delattr(bpy.types.Object, attr)
        except Exception:
            pass
    for cls in reversed(classes):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass


from .importer import parse_chassis_spline_desc, build_segmented_chassis_tracks
from .physical import parse_chassis_physical_tracks
