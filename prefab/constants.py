# -*- coding: utf-8 -*-
PREFAB_RAW_TYPE = "cgf::PrefabResource::RawData"
CURRENT_KNOWN_VERSION = 5
ROOT_SERIALIZED_UUID = "00000000-0000-0000-0000-000000000000"

PROP_IS_ROOT = "wot_prefab_root"
PROP_IS_GO = "wot_prefab_go"
PROP_INSTANCE_ID = "wot_prefab_instance_id"
PROP_SERIALIZED_UUID = "wot_prefab_uuid"
PROP_SOURCE_PATH = "wot_prefab_source_path"
PROP_RAW_TEXT = "wot_prefab_raw_text"
PROP_VERSION = "wot_prefab_version"
PROP_VERSION_MODULES = "wot_prefab_version_modules_json"
PROP_ACTIVE_LAYER = "wot_prefab_active_layer"
PROP_ACTIVE_SEQUENCE = "wot_prefab_active_sequence_uuid"
PROP_DYNAMIC_MODEL = "wot_prefab_dynamic_model"
PROP_MODEL_OWNER_UUID = "wot_prefab_model_owner_uuid"
PROP_MODEL_ROLE = "wot_prefab_model_state_role"
PROP_COMPONENT_TYPES = "wot_prefab_component_types"
PROP_SELECTED_CONTENT = "wot_prefab_selected_content"
PROP_UI_EXPAND_PREFIX = "wot_prefab_ui_expand_"

PROP_PREVIEW_ACTIVE = "wot_prefab_preview_active"
PROP_PLAYBACK_STOP_PENDING = "wot_prefab_playback_stop_pending"
PROP_PLAYBACK_LAST_FRAME = "wot_prefab_playback_last_frame"
PROP_UI_SCHEMA_EXPANDED = "wot_prefab_ui_schema_expanded"
PROP_LIVE_REGISTRY = "wot_prefab_live_registry_json"
PROP_SYNC_GUARD = "wot_prefab_sync_guard"

# Hidden Blender-native proxy datablocks used by the N-panel editor.
# They are not linked to scene collections, so they do not clutter Outliner/viewport.
PROP_PROXY = "wot_prefab_proxy"
PROP_PROXY_KIND = "wot_prefab_proxy_kind"
PROP_PROXY_SEQUENCE = "wot_prefab_proxy_sequence"
PROP_PROXY_LAYER = "wot_prefab_proxy_layer"
PROP_PROXY_TRACK_INDEX = "wot_prefab_proxy_track_index"
PROP_PROXY_OBJECT_UUID = "wot_prefab_proxy_object_uuid"
PROP_PROXY_LOCK = "wot_prefab_proxy_lock"
PROP_PROXY_COMPONENT = "wot_prefab_proxy_component"
PROP_PROXY_LAYER_INDEX = "wot_prefab_proxy_layer_index"

ACTION_MARKER = "wot_prefab_action"
ACTION_INSTANCE_ID = "wot_prefab_instance_id"
ACTION_TARGET_UUID = "wot_prefab_target_uuid"
ACTION_SEQUENCE_UUID = "wot_prefab_sequence_uuid"
ACTION_LAYER = "wot_prefab_layer"
ACTION_DURATION = "wot_prefab_layer_duration"
ACTION_TARGET_KIND = "wot_prefab_target_kind"

CONSTRAINT_PREFIX = "WOT_PREFAB_LOOKAT::"

RAW_TEXT_PREFIX = "WOT_PREFAB_RAW::"
NLA_PREFIX = "PREFAB_STATE::"
FRAME_ORIGIN = 0.0
