# -*- coding: utf-8 -*-
import uuid

from .constants import ROOT_SERIALIZED_UUID, PROP_SERIALIZED_UUID


def new_uuid():
    """Create a standard RFC 4122 UUID v4 for a NEW prefab GameObject."""
    return str(uuid.uuid4())


def is_uuid(value):
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def ensure_object_uuid(obj, used, is_root=False):
    """
    Keep imported IDs stable. Generate only when missing/duplicated.

    UUID uniqueness is enforced inside one serialized prefab graph. Runtime CGF
    instance handles are a separate concern; the same prefab can be instantiated
    more than once, so serialized IDs must not be treated as global runtime IDs.
    """
    if is_root:
        value = ROOT_SERIALIZED_UUID
        obj[PROP_SERIALIZED_UUID] = value
        used.add(value)
        return value

    value = obj.get(PROP_SERIALIZED_UUID)
    if not value or not is_uuid(value) or value == ROOT_SERIALIZED_UUID or value in used:
        value = new_uuid()
        obj[PROP_SERIALIZED_UUID] = value

    used.add(value)
    return value


def validate_uuid_tree(root_dict):
    seen = set()
    duplicates = []
    invalid = []

    def walk(node):
        value = node.get("uuid")
        if not is_uuid(value):
            invalid.append((node.get("name", ""), value))
        elif value in seen:
            duplicates.append((node.get("name", ""), value))
        else:
            seen.add(value)
        for child in node.get("children", []) or []:
            walk(child)

    walk(root_dict)
    return duplicates, invalid
