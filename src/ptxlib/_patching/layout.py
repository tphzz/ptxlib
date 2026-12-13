"""Unified 7-chunk track lifecycle kernel (add, remove, move, reorder, and folder reparenting)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import struct
from typing import Any, Literal

from .document import (
    UNSET as _UNSET,
    PtxBuffer,
    assemble_top_chunks,
    resolve_track,
    run_validated_bytes_patch,
)
from .._core.codec import build_zchunk, iter_top_chunk_headers, normalize_ptx_uuid16
from .._core.models import (
    PtxCorruptFileError,
    PtxSessionLike,
    PtxTrack,
    PtxValidationError,
    TrackRef,
)
from .._writing.blueprints import resolve_track_format_codes
from .._writing.chunks import serialize_directory_tree_103a
from .._writing.index import apply_rebuilt_index_0002, build_index_0002_from_scratch
from .._writing.media_mutations import (
    mutate_1015_and_1054_media,
    mutate_1058_midi_tracks,
    plan_existing_media_survival,
    plan_existing_midi_survival,
)
from .._writing.primitives import (
    generate_ptx_uuid,
    parse_index_0002,
    replace_index_0002_chunk,
    serialize_folder_tree_210c,
)
from .._writing.specs import (
    OfflineAudioTrackRequest,
    OfflineNonAudioTrackRequest,
    resolve_output_bus,
)
from .._writing.track_mutations import (
    NewTrackSpec,
    TrackSlotOp,
    mutate_202b_groups_for_track_map,
    mutate_2030_markers_for_track_map,
    mutate_210c_folders,
    mutate_2107_tracks,
    mutate_2519_tracks,
    mutate_2587_ui_state,
    mutate_2624_mixer,
)

_FOLDER_TRACK_TYPES = frozenset({"RoutingFolder", "BasicFolder"})
_TRACK_TYPE_CANON: dict[str, str] = {
    "audio": "Audio",
    "aux": "Aux",
    "routingfolder": "RoutingFolder",
    "routing_folder": "RoutingFolder",
    "basicfolder": "BasicFolder",
    "basic_folder": "BasicFolder",
    "midi": "Midi",
    "instrument": "Instrument",
    "vca": "Vca",
    "master": "Master",
}


def empty_optional_chunk(tag: int) -> bytes:
    """Synthesize a canonical empty optional top-level Z-chunk for *tag*."""
    if tag == 0x0F3D:
        return build_zchunk(0x0F3D, struct.pack("<I", 0), version=1)
    if tag == 0x1004:
        empty_103a = serialize_directory_tree_103a([], version=1)
        return build_zchunk(0x1004, struct.pack("<I", 0) + empty_103a + struct.pack("<I", 0) + empty_103a, version=3)
    if tag == 0x2637:
        return build_zchunk(0x2637, struct.pack("<I", 0), version=1)
    if tag == 0x262A:
        return build_zchunk(0x262A, struct.pack("<I", 0), version=1)
    if tag == 0x1054:
        return build_zchunk(0x1054, struct.pack("<I", 0) + build_zchunk(0x4828, b"\x00\x00\x00\x00", version=2), version=2)
    if tag == 0x1015:
        return build_zchunk(0x1015, struct.pack("<I", 0) + build_zchunk(0x4829, b"\x00\x00\x00\x00", version=2), version=2)
    if tag == 0x1058:
        return build_zchunk(0x1058, struct.pack("<I", 0), version=1)
    if tag == 0x2030:
        return build_zchunk(0x2030, struct.pack("<I", 0) + (b"\x00" * 8), version=5)
    if tag == 0x210C:
        return serialize_folder_tree_210c([], version=1)
    raise PtxValidationError(f"Unsupported synthesized chunk tag 0x{tag:04x}")


@dataclass(frozen=True)
class _LayoutNode:
    key: str
    slot: TrackSlotOp
    uuid16: bytes
    is_folder: bool


def _insert_anchored_siblings(
    sib_list: list[_LayoutNode],
    anchored: list[tuple[NewTrackSpec, _LayoutNode]],
) -> None:
    """Insert anchored sibling nodes into *sib_list*, preserving declaration order and chained ``insert_after`` groups."""
    after_cursor: dict[str, str] = {}
    remaining = list(anchored)
    while remaining:
        progressed = False
        next_rem: list[tuple[NewTrackSpec, _LayoutNode]] = []
        for spec, node in remaining:
            is_before = spec.insert_before_name is not None
            anc_raw = spec.insert_before_name if is_before else spec.insert_after_name
            if anc_raw is None:
                continue
            anc_key = anc_raw.lower()
            target_key = anc_key
            if not is_before:
                seen_cur: set[str] = set()
                while target_key in after_cursor and target_key not in seen_cur:
                    seen_cur.add(target_key)
                    target_key = after_cursor[target_key]
            pos = next((i for i, n in enumerate(sib_list) if n.key == target_key), -1)
            if pos < 0:
                next_rem.append((spec, node))
                continue
            sib_list.insert(pos if is_before else pos + 1, node)
            if not is_before:
                after_cursor[anc_key] = node.key
            progressed = True
        if not progressed:
            names = [s.track_name for s, _ in next_rem]
            raise PtxValidationError(f"Could not place anchored tracks {names}; check anchor/folder references")
        remaining = next_rem


def _resolve_new_spec_parents(
    new_specs: Sequence[NewTrackSpec],
    existing_parent: Mapping[str, bytes | None],
) -> dict[str, bytes | None]:
    spec_by_key = {s.track_name.lower(): s for s in new_specs}
    resolved: dict[str, bytes | None] = dict(existing_parent)

    def _get(key: str, visiting: set[str]) -> bytes | None:
        if key in resolved:
            return resolved[key]
        if key in visiting:
            raise PtxValidationError(f"Cycle detected in track placement anchors involving {key!r}")
        if key not in spec_by_key:
            raise PtxValidationError(f"Anchor track {key!r} not found in session or track batch")
        spec = spec_by_key[key]
        anc_raw = spec.insert_before_name if spec.insert_before_name is not None else spec.insert_after_name
        if anc_raw is None:
            resolved[key] = spec.parent_folder_uuid16
            return spec.parent_folder_uuid16
        anc_parent = _get(anc_raw.lower(), visiting | {key})
        if spec.parent_folder_uuid16 is not None and spec.parent_folder_uuid16 != anc_parent:
            raise PtxValidationError(f"Track {spec.track_name!r}: parent_folder conflicts with anchor {anc_raw!r}")
        resolved[key] = anc_parent
        return anc_parent

    for spec in new_specs:
        _get(spec.track_name.lower(), set())
    return resolved


def _build_surviving_track_tree(
    session: PtxSessionLike,
    delete_lc: set[str],
) -> tuple[dict[bytes | None, list[_LayoutNode]], dict[str, bytes | None], set[bytes], set[bytes], list[str]]:
    deleted_uuids: set[bytes] = set()
    deleted_actual: list[str] = []
    surviving_folders: set[bytes] = set()
    for trk in session.tracks:
        t_uuid = bytes.fromhex(trk.uuid_hex) if trk.uuid_hex else b""
        if trk.name.lower() in delete_lc:
            if t_uuid:
                deleted_uuids.add(t_uuid)
            deleted_actual.append(trk.name)
        elif trk.track_type in _FOLDER_TRACK_TYPES and t_uuid:
            surviving_folders.add(t_uuid)

    siblings: dict[bytes | None, list[_LayoutNode]] = {}
    existing_parent: dict[str, bytes | None] = {}
    for old_idx, trk in enumerate(session.tracks):
        if trk.name.lower() in delete_lc:
            continue
        t_uuid = bytes.fromhex(trk.uuid_hex) if trk.uuid_hex else b""
        p_uid: bytes | None = None
        if trk.parent_folder_uuid:
            try:
                cand = normalize_ptx_uuid16(trk.parent_folder_uuid)
                if cand in surviving_folders:
                    p_uid = cand
            except ValueError:
                p_uid = None
        key = trk.name.lower()
        existing_parent[key] = p_uid
        siblings.setdefault(p_uid, []).append(
            _LayoutNode(key=key, slot=TrackSlotOp(old_index=old_idx), uuid16=t_uuid, is_folder=trk.track_type in _FOLDER_TRACK_TYPES)
        )
    return siblings, existing_parent, surviving_folders, deleted_uuids, deleted_actual


def _flatten_layout_tree(
    siblings: Mapping[bytes | None, Sequence[_LayoutNode]],
    surviving_folders: set[bytes],
    expected_new_count: int,
) -> tuple[tuple[TrackSlotOp, ...], dict[int, int], dict[bytes, list[bytes]]]:
    layout: list[TrackSlotOp] = []
    old_to_new: dict[int, int] = {}
    ordered_folder_children: dict[bytes, list[bytes]] = {f_uid: [] for f_uid in surviving_folders}
    placed_new: set[bytes] = set()

    def _emit(parent_uid: bytes | None, stack: set[bytes]) -> None:
        children = siblings.get(parent_uid, ())
        if parent_uid is not None:
            ordered_folder_children[parent_uid] = [c.uuid16 for c in children if c.uuid16]
        for child in children:
            if child.slot.old_index is not None:
                old_to_new[child.slot.old_index] = len(layout)
            else:
                placed_new.add(child.uuid16)
            layout.append(child.slot)
            if child.is_folder and child.uuid16:
                if child.uuid16 in stack:
                    raise PtxValidationError(f"Cycle detected in folder hierarchy at {child.key!r}")
                _emit(child.uuid16, stack | {child.uuid16})

    _emit(None, set())
    if len(placed_new) != expected_new_count:
        raise PtxValidationError(f"Placed {len(placed_new)}/{expected_new_count} requested tracks; check parent folder references")
    return tuple(layout), old_to_new, ordered_folder_children


def compute_unified_layout(
    session: PtxSessionLike,
    new_specs: Sequence[NewTrackSpec],
    delete_names: Sequence[str] = (),
) -> tuple[
    tuple[TrackSlotOp, ...],
    dict[int, int],
    dict[bytes, list[bytes]],
    dict[bytes, list[bytes]],
    frozenset[bytes],
    tuple[str, ...],
]:
    """Build final tree-ordered track slots, old->new map, folder insertions, exact 0x210C order, and deleted UUIDs."""
    siblings, existing_parent, surviving_folders, deleted_uuids, deleted_actual = _build_surviving_track_tree(
        session, {n.lower() for n in delete_names},
    )
    eff_parents = _resolve_new_spec_parents(new_specs, existing_parent)
    by_start: dict[bytes | None, list[_LayoutNode]] = {}
    by_end: dict[bytes | None, list[_LayoutNode]] = {}
    by_anchored: dict[bytes | None, list[tuple[NewTrackSpec, _LayoutNode]]] = {}
    folder_insertions: dict[bytes, list[bytes]] = {}
    for spec in new_specs:
        p_uid = eff_parents[spec.track_name.lower()]
        node = _LayoutNode(
            key=spec.track_name.lower(), slot=TrackSlotOp(new_track=spec),
            uuid16=spec.track_uuid16, is_folder=spec.track_type in _FOLDER_TRACK_TYPES,
        )
        if p_uid is not None:
            folder_insertions.setdefault(p_uid, []).append(spec.track_uuid16)
        if spec.insert_before_name is not None or spec.insert_after_name is not None:
            by_anchored.setdefault(p_uid, []).append((spec, node))
        elif p_uid is not None and spec.folder_position == "start":
            by_start.setdefault(p_uid, []).append(node)
        else:
            by_end.setdefault(p_uid, []).append(node)

    for p_uid in set(siblings) | set(by_start) | set(by_end) | set(by_anchored):
        sib_list = siblings.setdefault(p_uid, [])
        if p_uid in by_start:
            sib_list[:0] = by_start[p_uid]
        if p_uid in by_end:
            sib_list.extend(by_end[p_uid])
        if p_uid in by_anchored:
            _insert_anchored_siblings(sib_list, by_anchored[p_uid])

    layout, old_to_new, ordered_folder_children = _flatten_layout_tree(siblings, surviving_folders, len(new_specs))
    return layout, old_to_new, folder_insertions, ordered_folder_children, frozenset(deleted_uuids), tuple(deleted_actual)


def apply_track_layout_replacements(
    by_tag: Mapping[int, bytes],
    *,
    old_track_count: int,
    layout: Sequence[TrackSlotOp],
    old_to_new: Mapping[int, int],
    folder_insertions: Mapping[bytes, Sequence[bytes]] = {},
    ordered_folder_children: Mapping[bytes, Sequence[bytes]] | None = None,
    deleted_uuids: frozenset[bytes] | set[bytes] = frozenset(),
    old_playlist_to_new: Mapping[int, int] | None = None,
    old_midi_to_new: Mapping[int, int] | None = None,
) -> dict[int, bytes]:
    """Mutate the 7 core track-layout chunks (``2519/2107/210C/2587/2624/202B/2030``) in one unified pass."""
    replacements: dict[int, bytes] = {}
    if 0x2519 in by_tag:
        replacements[0x2519] = mutate_2519_tracks(by_tag[0x2519], layout, expected_old_count=old_track_count)
    if 0x2107 in by_tag:
        replacements[0x2107] = mutate_2107_tracks(by_tag[0x2107], layout, expected_old_count=old_track_count)
    has_folders = bool(folder_insertions) or (ordered_folder_children is not None and any(ordered_folder_children.values()))
    if 0x210C in by_tag or has_folders:
        base_210c = by_tag.get(0x210C) or empty_optional_chunk(0x210C)
        replacements[0x210C] = mutate_210c_folders(
            base_210c, folder_insertions, set(deleted_uuids), ordered_folder_children=ordered_folder_children,
        )
    if 0x2587 in by_tag:
        replacements[0x2587] = mutate_2587_ui_state(by_tag[0x2587], layout, expected_old_count=old_track_count)
    if 0x2624 in by_tag:
        replacements[0x2624] = mutate_2624_mixer(
            by_tag[0x2624], layout, expected_old_count=old_track_count,
            old_playlist_to_new=old_playlist_to_new, old_midi_to_new=old_midi_to_new,
        )
    if 0x202B in by_tag:
        replacements[0x202B] = mutate_202b_groups_for_track_map(by_tag[0x202B], old_to_new, len(layout))
    if 0x2030 in by_tag:
        remapped_2030 = mutate_2030_markers_for_track_map(by_tag[0x2030], old_to_new)
        if remapped_2030 != by_tag[0x2030]:
            replacements[0x2030] = remapped_2030
    return replacements


def _commit_layout_buffer(
    ptx_buf: PtxBuffer,
    replacements: Mapping[int, bytes],
    *,
    force_scratch_index: bool = False,
) -> None:
    old_dec = bytes(ptx_buf.data)
    existing_tags = {tag for _o, _v, _s, tag in iter_top_chunk_headers(old_dec, strict=True)}
    synthesized = any(tag not in existing_tags for tag in replacements)
    template_idx = parse_index_0002(old_dec)
    out = assemble_top_chunks(old_dec, replacements, insert_missing_canonical=True)
    if template_idx is not None:
        if force_scratch_index or synthesized:
            replace_index_0002_chunk(out, build_index_0002_from_scratch(out))
        else:
            apply_rebuilt_index_0002(out, template_idx, old_dec)
    ptx_buf.replace_data(out)


@dataclass(frozen=True)
class _ParsedAddItem:
    track_name: str
    track_type: str
    channels: int | None
    track_format: str | None
    output_bus_name: str | None
    color_index: int
    is_folder_open: bool
    parent_folder_name: str | None
    parent_folder_uuid_hex: str | None
    insert_before: str | None
    insert_after: str | None
    folder_position: Literal["start", "end"]
    track_uuid_hex: str | None


def _normalize_add_item(
    raw: OfflineAudioTrackRequest | OfflineNonAudioTrackRequest | Mapping[str, Any],
    *,
    default_before: str | None,
    default_after: str | None,
    default_folder: str | None,
    default_folder_position: Literal["start", "end"],
) -> _ParsedAddItem:
    if isinstance(raw, OfflineAudioTrackRequest):
        return _ParsedAddItem(
            track_name=raw.track_name.strip(), track_type="Audio",
            channels=raw.channels, track_format=raw.track_format,
            output_bus_name=raw.output_bus_name, color_index=raw.color_index,
            is_folder_open=True, parent_folder_name=raw.parent_folder_name or default_folder,
            parent_folder_uuid_hex=raw.parent_folder_uuid_hex,
            insert_before=raw.insert_before or default_before,
            insert_after=raw.insert_after or default_after,
            folder_position=raw.folder_position, track_uuid_hex=None,
        )
    if isinstance(raw, OfflineNonAudioTrackRequest):
        return _ParsedAddItem(
            track_name=raw.track_name.strip(), track_type=raw.track_type,
            channels=raw.channels, track_format=raw.track_format,
            output_bus_name=raw.output_bus_name, color_index=raw.color_index,
            is_folder_open=raw.is_folder_open, parent_folder_name=raw.parent_folder_name or default_folder,
            parent_folder_uuid_hex=raw.parent_folder_uuid_hex,
            insert_before=raw.insert_before or default_before,
            insert_after=raw.insert_after or default_after,
            folder_position=raw.folder_position, track_uuid_hex=raw.track_uuid_hex,
        )
    name = str(raw.get("track_name", raw.get("name", ""))).strip()
    raw_tt = str(raw.get("track_type", "Audio")).strip()
    canon_tt = _TRACK_TYPE_CANON.get(raw_tt.lower())
    if canon_tt is None:
        raise PtxValidationError(f"Unsupported track_type: {raw_tt!r}")
    fpos = raw.get("folder_position", default_folder_position)
    if fpos not in ("start", "end"):
        raise PtxValidationError(f"folder_position must be 'start' or 'end', got {fpos!r}")
    out_bus = raw.get("output_bus_name", raw.get("output_bus", raw.get("output")))
    p_folder = raw.get("parent_folder_name", raw.get("folder", default_folder))
    ins_before = raw.get("insert_before", raw.get("before", default_before))
    ins_after = raw.get("insert_after", raw.get("after", default_after))
    return _ParsedAddItem(
        track_name=name, track_type=canon_tt,
        channels=raw.get("channels"), track_format=raw.get("track_format", raw.get("format")),
        output_bus_name=str(out_bus) if out_bus is not None else None,
        color_index=int(raw.get("color_index", 0xFFFE)),
        is_folder_open=bool(raw.get("is_folder_open", True)),
        parent_folder_name=str(p_folder) if p_folder is not None else None,
        parent_folder_uuid_hex=raw.get("parent_folder_uuid_hex"),
        insert_before=str(ins_before) if ins_before is not None else None,
        insert_after=str(ins_after) if ins_after is not None else None,
        folder_position=fpos,
        track_uuid_hex=raw.get("track_uuid_hex"),
    )


def _build_new_track_specs(
    session: PtxSessionLike,
    items: Sequence[_ParsedAddItem],
    base_lane: int,
    base_playlist: int,
    base_midi: int,
) -> tuple[NewTrackSpec, ...]:
    existing_lc = {t.name.lower() for t in session.tracks}
    folder_uuids: dict[str, bytes] = {
        t.name.lower(): bytes.fromhex(t.uuid_hex)
        for t in session.tracks
        if t.track_type in _FOLDER_TRACK_TYPES and t.uuid_hex
    }
    preassigned: dict[int, bytes] = {}
    batch_lc: set[str] = set()
    for idx, it in enumerate(items):
        if not it.track_name or "\x00" in it.track_name:
            raise PtxValidationError(f"Invalid track name: {it.track_name!r}")
        low = it.track_name.lower()
        if low in existing_lc or low in batch_lc:
            raise PtxValidationError(f"Track {it.track_name!r} already exists")
        batch_lc.add(low)
        uid = normalize_ptx_uuid16(it.track_uuid_hex) if it.track_uuid_hex else generate_ptx_uuid()
        preassigned[idx] = uid
        if it.track_type in _FOLDER_TRACK_TYPES:
            folder_uuids[low] = uid

    specs: list[NewTrackSpec] = []
    next_lane, next_pl, next_midi = base_lane, base_playlist, base_midi
    for idx, it in enumerate(items):
        if it.insert_before is not None and it.insert_after is not None:
            raise PtxValidationError(f"Track {it.track_name!r}: specify either before or after, not both")
        out_bus = resolve_output_bus(session, it.output_bus_name) if it.output_bus_name else None
        p_uid: bytes | None = None
        if it.parent_folder_uuid_hex is not None:
            p_uid = normalize_ptx_uuid16(it.parent_folder_uuid_hex)
        elif it.parent_folder_name is not None:
            p_uid = folder_uuids.get(it.parent_folder_name.strip().lower())
            if p_uid is None:
                raise PtxValidationError(f"Parent folder {it.parent_folder_name!r} not found or is not a folder")
        if it.track_type == "Audio":
            _lw, _mw, _ew, ch = resolve_track_format_codes(it.channels, it.track_format)
            lanes = tuple(range(next_lane, next_lane + ch))
            next_lane += ch
            pl_idx = next_pl
            next_pl += 1
            specs.append(NewTrackSpec(
                track_name=it.track_name, track_uuid16=preassigned[idx], playlist_uuid16=generate_ptx_uuid(),
                channels=ch, parent_folder_uuid16=p_uid, output_bus=out_bus, color_index=it.color_index,
                clip_indices=(), lane_indices=lanes, playlist_index=pl_idx, track_type="Audio",
                track_format=it.track_format, insert_before_name=it.insert_before,
                insert_after_name=it.insert_after, folder_position=it.folder_position,
            ))
        else:
            ch = 1 if it.track_type in ("Vca", "BasicFolder", "Midi") else resolve_track_format_codes(it.channels, it.track_format)[3]
            midi_idx: int | None = None
            midi_uid = b"\x00" * 16
            if it.track_type in ("Midi", "Instrument"):
                midi_idx = next_midi
                next_midi += 1
                midi_uid = generate_ptx_uuid()
            specs.append(NewTrackSpec(
                track_name=it.track_name, track_uuid16=preassigned[idx], playlist_uuid16=b"\x00" * 16,
                channels=ch, parent_folder_uuid16=p_uid, output_bus=out_bus, color_index=it.color_index,
                clip_indices=(), lane_indices=(), playlist_index=0, track_type=it.track_type,
                is_folder_open=it.is_folder_open, track_format=it.track_format,
                midi_index=midi_idx, midi_uuid16=midi_uid, insert_before_name=it.insert_before,
                insert_after_name=it.insert_after, folder_position=it.folder_position,
            ))
    return tuple(specs)


def patch_add_tracks_on_buffer(
    ptx_buf: PtxBuffer,
    tracks: Sequence[OfflineAudioTrackRequest | OfflineNonAudioTrackRequest | Mapping[str, Any]],
    *,
    at_index: int | None = None,
    before: TrackRef | None = None,
    after: TrackRef | None = None,
    folder: TrackRef | None = None,
    folder_position: Literal["start", "end"] = "end",
) -> list[dict[str, Any]]:
    """Add one or more tracks (all 8 Pro Tools track types) cleanly across all ``.ptx`` chunks."""
    if not tracks:
        raise PtxValidationError("tracks must be non-empty")
    if before is not None and after is not None:
        raise PtxValidationError("Specify either before or after, not both")
    if folder_position not in ("start", "end"):
        raise PtxValidationError(f"folder_position must be 'start' or 'end', got {folder_position!r}")
    sess = ptx_buf.session
    def_before = resolve_track(ptx_buf, before).name if before is not None else None
    def_after = resolve_track(ptx_buf, after).name if after is not None else None
    if at_index is not None:
        if isinstance(at_index, bool) or not isinstance(at_index, int) or not (0 <= at_index <= len(sess.tracks)):
            raise PtxValidationError(f"at_index {at_index!r} out of range (0..{len(sess.tracks)})")
        if def_before is None and def_after is None and at_index < len(sess.tracks):
            def_before = sess.tracks[at_index].name
    def_folder: str | None = None
    if folder is not None:
        f_trk = resolve_track(ptx_buf, folder)
        if not f_trk.is_folder:
            raise PtxValidationError(f"Track {f_trk.name!r} is not a folder ({f_trk.track_type})")
        def_folder = f_trk.name

    parsed_items = [
        _normalize_add_item(
            t, default_before=def_before, default_after=def_after,
            default_folder=def_folder, default_folder_position=folder_position,
        )
        for t in tracks
    ]
    by_tag = {tag: ch.raw for tag, ch in sess.chunk_map.items()}
    c2624_raw = by_tag.get(0x2624)
    if c2624_raw is None:
        raise PtxCorruptFileError("Missing 0x2624 mixer chunk")
    c1015_raw = by_tag.get(0x1015) or empty_optional_chunk(0x1015)
    c1054_raw = by_tag.get(0x1054) or empty_optional_chunk(0x1054)
    c1058_raw = by_tag.get(0x1058) or empty_optional_chunk(0x1058)
    survival = plan_existing_media_survival(c1015_raw, c1054_raw, (), c2624_raw=c2624_raw, deleted_old_indices=())
    midi_survival = plan_existing_midi_survival(c1058_raw, c2624_raw, ())
    new_specs = _build_new_track_specs(
        sess, parsed_items, len(survival.lanes), len(survival.playlists), len(midi_survival.entries),
    )
    layout, old_to_new, folder_ins, ordered_folders, deleted_uuids, _ = compute_unified_layout(sess, new_specs)
    replacements = apply_track_layout_replacements(
        by_tag, old_track_count=len(sess.tracks), layout=layout, old_to_new=old_to_new,
        folder_insertions=folder_ins, ordered_folder_children=ordered_folders, deleted_uuids=deleted_uuids,
        old_playlist_to_new=survival.old_playlist_to_new, old_midi_to_new=midi_survival.old_midi_to_new,
    )
    if any(s.track_type == "Audio" for s in new_specs):
        replacements[0x1015], replacements[0x1054] = mutate_1015_and_1054_media(
            c1015_raw, c1054_raw, new_specs, survival=survival,
        )
    if any(s.track_type in ("Midi", "Instrument") for s in new_specs):
        replacements[0x1058] = mutate_1058_midi_tracks(c1058_raw, new_specs, midi_survival=midi_survival)
    _commit_layout_buffer(ptx_buf, replacements)
    new_pos_by_uid = {
        op.new_track.track_uuid16: idx
        for idx, op in enumerate(layout)
        if op.new_track is not None
    }
    return [
        {"name": s.track_name, "track_type": s.track_type, "index": new_pos_by_uid[s.track_uuid16], "channels": s.channels}
        for s in new_specs
    ]


def patch_add_tracks(
    ptx_raw: bytes,
    tracks: Sequence[OfflineAudioTrackRequest | OfflineNonAudioTrackRequest | Mapping[str, Any]],
    *,
    at_index: int | None = None,
    before: TrackRef | None = None,
    after: TrackRef | None = None,
    folder: TrackRef | None = None,
    folder_position: Literal["start", "end"] = "end",
) -> tuple[bytes, list[dict[str, Any]]]:
    """Add one or more tracks cleanly to a ``.ptx`` session."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_add_tracks_on_buffer(
            buf, tracks, at_index=at_index, before=before, after=after,
            folder=folder, folder_position=folder_position,
        ),
        allow_track_count_change=True,
    )


def patch_remove_tracks_on_buffer(
    ptx_buf: PtxBuffer,
    track_refs: Sequence[TrackRef],
    *,
    cascade_folder_children: bool = False,
) -> list[str]:
    """Remove tracks cleanly across ``0x2519``, ``0x2107``, ``0x210C``, ``0x2587``, ``0x2624``, ``0x202B``, ``0x2030``."""
    if not track_refs:
        raise PtxValidationError("track_refs must be non-empty")
    sess = ptx_buf.session
    to_remove: set[int] = {resolve_track(ptx_buf, r).index for r in track_refs}
    if cascade_folder_children:
        changed = True
        while changed:
            changed = False
            rem_uuids = {sess.tracks[i].uuid_braced for i in to_remove} | {sess.tracks[i].uuid_hex for i in to_remove}
            for trk in sess.tracks:
                if trk.index not in to_remove and trk.parent_folder_uuid in rem_uuids:
                    to_remove.add(trk.index)
                    changed = True
    else:
        rem_uuids = {sess.tracks[i].uuid_braced for i in to_remove} | {sess.tracks[i].uuid_hex for i in to_remove}
        for trk in sess.tracks:
            if trk.index not in to_remove and trk.parent_folder_uuid in rem_uuids:
                raise PtxValidationError(
                    f"Cannot remove folder containing {trk.name!r}; pass cascade_folder_children=True"
                )

    layout = [TrackSlotOp(old_index=t.index) for t in sess.tracks if t.index not in to_remove]
    old_to_new = {op.old_index: new_i for new_i, op in enumerate(layout) if op.old_index is not None}
    deleted_uuids = frozenset(bytes.fromhex(sess.tracks[i].uuid_hex) for i in to_remove)
    removed_names = [sess.tracks[i].name for i in sorted(to_remove)]
    deleted_indices = sorted(to_remove)

    by_tag = {tag: ch.raw for tag, ch in sess.chunk_map.items()}
    extra_replacements: dict[int, bytes] = {}
    old_pl_map: Mapping[int, int] | None = None
    old_midi_map: Mapping[int, int] | None = None
    c2624_raw = by_tag.get(0x2624)
    if c2624_raw is not None:
        if 0x1015 in by_tag and 0x1054 in by_tag:
            survival = plan_existing_media_survival(
                by_tag[0x1015], by_tag[0x1054], removed_names, c2624_raw=c2624_raw, deleted_old_indices=deleted_indices,
            )
            extra_replacements[0x1015], extra_replacements[0x1054] = mutate_1015_and_1054_media(
                by_tag[0x1015], by_tag[0x1054], (), survival=survival,
            )
            old_pl_map = survival.old_playlist_to_new
        if 0x1058 in by_tag:
            midi_surv = plan_existing_midi_survival(by_tag[0x1058], c2624_raw, deleted_indices)
            extra_replacements[0x1058] = mutate_1058_midi_tracks(by_tag[0x1058], (), midi_survival=midi_surv)
            old_midi_map = midi_surv.old_midi_to_new

    replacements = apply_track_layout_replacements(
        by_tag, old_track_count=len(sess.tracks), layout=layout, old_to_new=old_to_new,
        deleted_uuids=deleted_uuids, old_playlist_to_new=old_pl_map, old_midi_to_new=old_midi_map,
    )
    replacements.update(extra_replacements)
    _commit_layout_buffer(ptx_buf, replacements, force_scratch_index=True)
    return removed_names


def patch_remove_tracks(
    ptx_raw: bytes,
    track_refs: Sequence[TrackRef],
    *,
    cascade_folder_children: bool = False,
) -> tuple[bytes, list[str]]:
    """Remove tracks cleanly from a ``.ptx`` session."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_remove_tracks_on_buffer(buf, track_refs, cascade_folder_children=cascade_folder_children),
        allow_track_count_change=True,
    )


def _apply_track_permutation_on_buffer(
    ptx_buf: PtxBuffer,
    new_order_indices: Sequence[int],
    ordered_folder_children: Mapping[bytes, Sequence[bytes]],
) -> list[str]:
    """Rewrite track tables, folder hierarchy, mixer ordinals, groups, and markers for a track permutation."""
    sess = ptx_buf.session
    layout = [TrackSlotOp(old_index=i) for i in new_order_indices]
    old_to_new = {old_i: new_i for new_i, old_i in enumerate(new_order_indices)}
    by_tag = {tag: ch.raw for tag, ch in sess.chunk_map.items()}
    replacements = apply_track_layout_replacements(
        by_tag, old_track_count=len(sess.tracks), layout=layout, old_to_new=old_to_new,
        ordered_folder_children=ordered_folder_children,
    )
    _commit_layout_buffer(ptx_buf, replacements)
    return [sess.tracks[i].name for i in new_order_indices]


def _build_session_folder_tree(
    tracks: Sequence[PtxTrack],
) -> tuple[dict[bytes | None, list[int]], dict[int, bytes | None], dict[int, bytes], set[bytes]]:
    folder_uuids: set[bytes] = set()
    uuid_by_idx: dict[int, bytes] = {}
    for trk in tracks:
        uid = bytes.fromhex(trk.uuid_hex) if trk.uuid_hex else b""
        uuid_by_idx[trk.index] = uid
        if trk.is_folder and uid:
            folder_uuids.add(uid)
    siblings: dict[bytes | None, list[int]] = {}
    parent_of: dict[int, bytes | None] = {}
    for trk in tracks:
        p_uid: bytes | None = None
        if trk.parent_folder_uuid:
            try:
                cand = normalize_ptx_uuid16(trk.parent_folder_uuid)
                if cand in folder_uuids:
                    p_uid = cand
            except ValueError:
                p_uid = None
        parent_of[trk.index] = p_uid
        siblings.setdefault(p_uid, []).append(trk.index)
    return siblings, parent_of, uuid_by_idx, folder_uuids


def _collect_subtree_indices(
    root_idx: int,
    siblings: Mapping[bytes | None, Sequence[int]],
    uuid_by_idx: Mapping[int, bytes],
) -> set[int]:
    out = {root_idx}
    stack = [root_idx]
    while stack:
        cur = stack.pop()
        uid = uuid_by_idx.get(cur, b"")
        for child_idx in siblings.get(uid, ()):
            if child_idx not in out:
                out.add(child_idx)
                stack.append(child_idx)
    return out


def _flatten_session_folder_tree(
    siblings: Mapping[bytes | None, Sequence[int]],
    uuid_by_idx: Mapping[int, bytes],
    folder_uuids: set[bytes],
    tracks: Sequence[PtxTrack],
) -> tuple[list[int], dict[bytes, list[bytes]]]:
    order: list[int] = []
    folder_children: dict[bytes, list[bytes]] = {f: [] for f in folder_uuids}

    def _emit(parent_uid: bytes | None, seen: set[bytes]) -> None:
        kids = siblings.get(parent_uid, ())
        if parent_uid is not None:
            folder_children[parent_uid] = [uuid_by_idx[i] for i in kids if uuid_by_idx[i]]
        for idx in kids:
            order.append(idx)
            uid = uuid_by_idx[idx]
            if tracks[idx].is_folder and uid:
                if uid in seen:
                    raise PtxValidationError(f"Cycle detected in folder hierarchy at {tracks[idx].name!r}")
                _emit(uid, seen | {uid})

    _emit(None, set())
    if len(order) != len(tracks):
        raise PtxCorruptFileError(
            f"Folder tree flattening placed {len(order)}/{len(tracks)} tracks; session 0x210C may contain a cycle"
        )
    return order, folder_children


def patch_set_track_folder_on_buffer(
    ptx_buf: PtxBuffer, track_ref: TrackRef, folder_name: str | None,
) -> dict[str, Any]:
    """Reparent an existing track into *folder_name* (or top-level when ``None``), maintaining folder contiguity."""
    res = patch_move_track_on_buffer(ptx_buf, track_ref, folder=folder_name)
    return {"track": res["track"], "folder": res["folder"]}


def patch_set_track_folder(
    ptx_raw: bytes, track_ref: TrackRef, folder_name: str | None,
) -> tuple[bytes, dict[str, Any]]:
    """Reparent an existing track into or out of a folder."""
    return run_validated_bytes_patch(ptx_raw, lambda buf: patch_set_track_folder_on_buffer(buf, track_ref, folder_name))


def patch_move_track_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    *,
    before: TrackRef | None = None,
    after: TrackRef | None = None,
    folder: TrackRef | None = _UNSET,
    folder_position: Literal["start", "end"] = "end",
) -> dict[str, Any]:
    """Move an existing track (and its entire subtree if a folder) to a new position and/or parent folder."""
    if before is not None and after is not None:
        raise PtxValidationError("Specify either before or after, not both")
    if folder_position not in ("start", "end"):
        raise PtxValidationError(f"folder_position must be 'start' or 'end', got {folder_position!r}")
    if before is None and after is None and folder is _UNSET:
        raise PtxValidationError("Specify before, after, or folder when moving a track")

    sess = ptx_buf.session
    trk = resolve_track(ptx_buf, track_ref)
    siblings, parent_of, uuid_by_idx, folder_uuids = _build_session_folder_tree(sess.tracks)
    subtree = _collect_subtree_indices(trk.index, siblings, uuid_by_idx)

    explicit_folder_uid: bytes | None = None
    has_explicit_folder = folder is not _UNSET
    if has_explicit_folder and folder is not None:
        f_trk = resolve_track(ptx_buf, folder)
        if not f_trk.is_folder:
            raise PtxValidationError(f"Track {f_trk.name!r} is not a folder ({f_trk.track_type})")
        if f_trk.index in subtree:
            raise PtxValidationError(f"Folder cycle detected: cannot move {trk.name!r} into itself or its descendant {f_trk.name!r}")
        explicit_folder_uid = uuid_by_idx[f_trk.index]
        if not explicit_folder_uid:
            raise PtxCorruptFileError(f"Folder track {f_trk.name!r} is missing a valid UUID")

    anchor_ref = before if before is not None else after
    if anchor_ref is not None:
        anc = resolve_track(ptx_buf, anchor_ref)
        if anc.index in subtree:
            raise PtxValidationError(f"Cannot anchor {trk.name!r} relative to itself or its descendant {anc.name!r}")
        dest_parent = parent_of[anc.index]
        if has_explicit_folder and explicit_folder_uid != dest_parent:
            raise PtxValidationError(f"Move target folder conflicts with anchor {anc.name!r}")
        if dest_parent is not None and not uuid_by_idx[trk.index]:
            raise PtxCorruptFileError(f"Track {trk.name!r} is missing a valid UUID for folder placement")
        siblings[parent_of[trk.index]].remove(trk.index)
        dest_list = siblings.setdefault(dest_parent, [])
        pos = dest_list.index(anc.index)
        dest_list.insert(pos if before is not None else pos + 1, trk.index)
    else:
        dest_parent = explicit_folder_uid
        if dest_parent is not None and not uuid_by_idx[trk.index]:
            raise PtxCorruptFileError(f"Track {trk.name!r} is missing a valid UUID for folder placement")
        siblings[parent_of[trk.index]].remove(trk.index)
        dest_list = siblings.setdefault(dest_parent, [])
        dest_list.insert(0, trk.index) if folder_position == "start" else dest_list.append(trk.index)

    new_order, folder_children = _flatten_session_folder_tree(siblings, uuid_by_idx, folder_uuids, sess.tracks)
    _apply_track_permutation_on_buffer(ptx_buf, new_order, folder_children)
    dest_folder_name = next((t.name for t in sess.tracks if uuid_by_idx[t.index] == dest_parent), None) if dest_parent else None
    return {"track": trk.name, "new_index": new_order.index(trk.index), "folder": dest_folder_name}


def patch_move_track(
    ptx_raw: bytes,
    track_ref: TrackRef,
    *,
    before: TrackRef | None = None,
    after: TrackRef | None = None,
    folder: TrackRef | None = _UNSET,
    folder_position: Literal["start", "end"] = "end",
) -> tuple[bytes, dict[str, Any]]:
    """Move an existing track (or folder subtree) cleanly across all ``.ptx`` tables."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_move_track_on_buffer(
            buf, track_ref, before=before, after=after, folder=folder, folder_position=folder_position,
        ),
    )


def patch_reorder_tracks_on_buffer(ptx_buf: PtxBuffer, ordered_track_refs: Sequence[TrackRef]) -> list[str]:
    """Reorder all existing tracks in *ptx_buf*, enforcing Pro Tools folder-contiguity invariants."""
    sess = ptx_buf.session
    n = len(sess.tracks)
    if len(ordered_track_refs) != n:
        raise PtxValidationError(f"reorder_tracks requires all {n} session tracks, got {len(ordered_track_refs)}")
    new_order: list[int] = []
    seen: set[int] = set()
    for ref in ordered_track_refs:
        idx = resolve_track(ptx_buf, ref).index
        if idx in seen:
            raise PtxValidationError(f"Duplicate track {sess.tracks[idx].name!r} in reorder_tracks")
        seen.add(idx)
        new_order.append(idx)

    siblings, parent_of, uuid_by_idx, folder_uuids = _build_session_folder_tree(sess.tracks)
    pos_in_new = {old_i: new_i for new_i, old_i in enumerate(new_order)}
    for trk in sess.tracks:
        if not trk.is_folder:
            continue
        desc = _collect_subtree_indices(trk.index, siblings, uuid_by_idx) - {trk.index}
        if not desc:
            continue
        f_pos = pos_in_new[trk.index]
        d_positions = sorted(pos_in_new[d] for d in desc)
        if d_positions[0] != f_pos + 1 or d_positions[-1] - f_pos != len(desc):
            raise PtxValidationError(
                f"Folder {trk.name!r} descendants must remain contiguous immediately after {trk.name!r}"
            )

    folder_children: dict[bytes, list[bytes]] = {f: [] for f in folder_uuids}
    for old_i in new_order:
        p_uid = parent_of[old_i]
        if p_uid is not None and uuid_by_idx[old_i]:
            folder_children.setdefault(p_uid, []).append(uuid_by_idx[old_i])
    return _apply_track_permutation_on_buffer(ptx_buf, new_order, folder_children)


def patch_reorder_tracks(ptx_raw: bytes, ordered_track_refs: Sequence[TrackRef]) -> tuple[bytes, list[str]]:
    """Reorder all existing tracks in a ``.ptx`` session while preserving folder contiguity."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_reorder_tracks_on_buffer(buf, ordered_track_refs),
    )
