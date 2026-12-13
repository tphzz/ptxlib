"""Standalone validated bytes-to-bytes ``.ptx`` patch functions."""

from __future__ import annotations

from ._patching.automation import (
    patch_add_automation_point,
    patch_clip_gain_curve,
    patch_clip_gains,
    patch_plugin_automation,
    patch_send_automation,
    patch_track_automation,
)
from ._patching.clips import (
    patch_add_fade,
    patch_clip_attributes,
    patch_rename_clips,
)
from ._patching.document import apply_atomic_ptx_patch
from ._patching.groups import (
    patch_add_group,
    patch_delete_group,
    patch_modify_group,
)
from ._patching.inserts import (
    patch_add_insert,
    patch_clone_insert,
)
from ._patching.layout import (
    patch_add_tracks,
    patch_move_track,
    patch_remove_tracks,
    patch_reorder_tracks,
    patch_set_track_folder,
)
from ._patching.media import (
    patch_import_audio,
    patch_relink_clip,
)
from ._patching.midi import (
    patch_add_midi_clip,
    patch_empty_midi_track,
)
from ._patching.plugin_trim import (
    patch_slot_a_trim_gains,
    select_preferred_slot_a_trim_donor,
)
from ._patching.routing import (
    patch_add_buses,
    patch_clear_track_inputs,
    patch_rename_bus,
    patch_track_io,
    patch_track_sends,
    patch_track_user_delay,
)
from ._patching.session import (
    patch_add_marker,
    patch_delete_marker,
    patch_session_settings,
    patch_window_view,
)
from ._patching.timing import (
    patch_key_signatures,
    patch_meter_map,
    patch_tempo_map,
    patch_timeline_transport,
)
from ._patching.tracks import (
    patch_deselect_all_tracks,
    patch_rename_tracks,
    patch_track_states,
    patch_track_volumes,
)

__all__ = [
    "apply_atomic_ptx_patch",
    "patch_add_automation_point",
    "patch_add_buses",
    "patch_add_fade",
    "patch_add_group",
    "patch_add_insert",
    "patch_add_marker",
    "patch_add_midi_clip",
    "patch_add_tracks",
    "patch_clear_track_inputs",
    "patch_clip_attributes",
    "patch_clip_gain_curve",
    "patch_clip_gains",
    "patch_clone_insert",
    "patch_delete_group",
    "patch_delete_marker",
    "patch_deselect_all_tracks",
    "patch_empty_midi_track",
    "patch_import_audio",
    "patch_key_signatures",
    "patch_meter_map",
    "patch_modify_group",
    "patch_move_track",
    "patch_plugin_automation",
    "patch_relink_clip",
    "patch_remove_tracks",
    "patch_rename_bus",
    "patch_rename_clips",
    "patch_rename_tracks",
    "patch_reorder_tracks",
    "patch_send_automation",
    "patch_session_settings",
    "patch_set_track_folder",
    "patch_slot_a_trim_gains",
    "patch_tempo_map",
    "patch_timeline_transport",
    "patch_track_automation",
    "patch_track_io",
    "patch_track_sends",
    "patch_track_states",
    "patch_track_user_delay",
    "patch_track_volumes",
    "patch_window_view",
    "select_preferred_slot_a_trim_donor",
]
