# -*- coding: utf-8 -*-
import json
import bpy

from .constants import RAW_TEXT_PREFIX
_RAW_REV_PROP = 'wot_prefab_raw_revision'

from .resource import (
    instance_id, resource_from_object, resource_basename,
    set_raw_text, raw_text, mirror_resource_fields, mirror_scene_graph,
)


def _safe_text_name(instance_id_value, basename):
    return "%s%s::%s" % (RAW_TEXT_PREFIX, instance_id_value[:8], basename)


def store_raw_prefab(root_obj, data, instance_id_value=None, basename=None):
    iid = instance_id_value or instance_id(root_obj)
    col = resource_from_object(root_obj)
    base = basename or resource_basename(col)
    text_name = _safe_text_name(iid, base)
    text = bpy.data.texts.get(text_name) or bpy.data.texts.new(text_name)
    text.clear()
    text.write(json.dumps(data, ensure_ascii=False, indent=2))
    set_raw_text(root_obj, text.name)
    try:
        root_obj[_RAW_REV_PROP] = int(root_obj.get(_RAW_REV_PROP, 0) or 0) + 1
    except Exception:
        pass
    if col is not None:
        mirror_resource_fields(col, data)
    try:
        mirror_scene_graph(root_obj, data)
    except Exception:
        pass
    return text.name


def load_raw_prefab(root_obj):
    text_name = raw_text(root_obj)
    if not text_name:
        raise RuntimeError("Prefab resource has no raw source Text datablock")
    text = bpy.data.texts.get(text_name)
    if text is None:
        raise RuntimeError("Raw prefab Text datablock is missing: %s" % text_name)
    return json.loads(text.as_string())


def update_raw_prefab(root_obj, data):
    text_name = raw_text(root_obj)
    if text_name:
        text = bpy.data.texts.get(text_name)
        if text is not None:
            text.clear()
            text.write(json.dumps(data, ensure_ascii=False, indent=2))
    try:
        root_obj[_RAW_REV_PROP] = int(root_obj.get(_RAW_REV_PROP, 0) or 0) + 1
    except Exception:
        pass
    col = resource_from_object(root_obj)
    if col is not None:
        mirror_resource_fields(col, data)
    try:
        mirror_scene_graph(root_obj, data)
    except Exception:
        pass
