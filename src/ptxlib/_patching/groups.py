"""Validated Pro Tools ``.ptx`` Edit/Mix group and VCA assignment patchers (``0x202B``/``0x202A``/``0x261F``)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
import struct
from typing import Any

from .document import (
    UNSET as _UNSET,
    PtxBuffer,
    atomic_ptx_buffer,
    iter_mixer_strips,
    run_validated_bytes_patch,
)
from .._core.codec import (
    build_zchunk,
    encode_slot_mask,
    find_subchunk_spans,
    group_id_to_label,
    iter_top_chunks,
    read_lp_str,
    resize_zchunk_ancestors,
    shift_index_0002_multi,
    splice_top_chunk,
)
from .._core.models import (
    GROUP_TYPE_MAP,
    MAX_GROUP_ID,
    PtxCorruptFileError,
    PtxGroup,
    PtxGroupAttributes,
    PtxNotFoundError,
    PtxValidationError,
    TrackRef,
)
from .._parsing.parser import ParsedPtxSession, split_202b

_GROUP_TYPE_TO_CODE = {v.lower(): k for k, v in GROUP_TYPE_MAP.items()}


def _set_vca_track_group_names(buf: bytearray, vca_updates_by_uuid: dict[bytes, tuple[str, int]]) -> None:
    if not vca_updates_by_uuid:
        return
    c2624 = next((c for c in reversed(iter_top_chunks(bytes(buf), strict=True)) if c.tag == 0x2624), None)
    if c2624 is None or c2624.offset + 13 > len(buf):
        raise PtxCorruptFileError("Missing or truncated 0x2624 mixer chunk in .ptx")
    matches = [
        (span.offset, span.end, *vca_updates_by_uuid[span.uuid16])
        for span in iter_mixer_strips(buf, c2624.offset)
        if span.tag == 0x261F and span.uuid16 is not None and span.uuid16 in vca_updates_by_uuid
    ]
    if len(matches) != len(vca_updates_by_uuid):
        raise PtxCorruptFileError(f"Located {len(matches)}/{len(vca_updates_by_uuid)} target VCA 0x261f blocks")
    shifts: list[tuple[int, int]] = []
    total_delta = 0
    for blk_off, blk_end, new_gname, new_gid in reversed(matches):
        blk = bytes(buf[blk_off:blk_end])
        s2610_spans = find_subchunk_spans(blk, 0x2610)
        if not s2610_spans:
            raise PtxCorruptFileError("Missing 0x2610 inside VCA 0x261f block")
        p10_rel, s2610_raw = s2610_spans[0]
        if p10_rel >= 21 and new_gname:
            buf[blk_off + p10_rel - 5] = 1
        if p10_rel >= 4:
            struct.pack_into("<I", buf, blk_off + p10_rel - 4, max(0, int(new_gid)))
        tail_rel = p10_rel + len(s2610_raw)
        gbytes = new_gname.encode("utf-8")
        new_tail = struct.pack("<I", len(gbytes)) + gbytes + b"\x00"
        delta = len(new_tail) - (len(blk) - tail_rel)
        buf[blk_off + tail_rel : blk_end] = new_tail
        resize_zchunk_ancestors(buf, (blk_off,), delta)
        if delta != 0:
            shifts.append((blk_end, delta))
        total_delta += delta
    if total_delta != 0:
        resize_zchunk_ancestors(buf, (c2624.offset,), total_delta)
    if shifts:
        shift_index_0002_multi(buf, shifts)


def _serialize_group_attrs_258e(attrs: PtxGroupAttributes) -> bytes:
    b = bytearray(62)
    for k, v in attrs.extra_mix_flags.items():
        if 0 <= k < 62:
            b[k] = v & 0xFF
    b[0], b[1], b[2], b[3] = int(attrs.main_volume), int(attrs.main_mute), int(attrs.main_pan), int(attrs.main_lfe)
    b[4] = int(attrs.follow_globals)
    b[5], b[6], b[7], b[8] = int(attrs.record_enable), int(attrs.input_monitoring), int(attrs.solos), int(attrs.automation_mode)
    struct.pack_into("<H", b, 9, encode_slot_mask(attrs.insert_controls))
    struct.pack_into("<H", b, 17, encode_slot_mask(attrs.insert_bypass))
    struct.pack_into("<H", b, 25, encode_slot_mask(attrs.send_level))
    struct.pack_into("<H", b, 33, encode_slot_mask(attrs.send_mute))
    struct.pack_into("<H", b, 41, encode_slot_mask(attrs.send_pan))
    struct.pack_into("<H", b, 49, encode_slot_mask(attrs.send_lfe))
    b[61] = int(attrs.include_rulers)
    return build_zchunk(0x258E, bytes(b), version=5)


@dataclass(frozen=True, slots=True)
class _GroupActiveFlags:
    is_edit_active: bool
    is_mix_active: bool


@dataclass(frozen=True, slots=True)
class _GroupModSpec:
    source_name: str
    target_name: str
    is_edit_active: bool | None
    is_mix_active: bool | None
    follow_globals: bool | None
    include_rulers: bool | None


def _serialize_group_202a(
    name: str,
    group_type_code: int,
    id_number: int,
    active_flags: _GroupActiveFlags,
    member_indices: list[int],
    *,
    color_index: int = 0xFFFE,
    flags: int = 0x0001,
    vca_track_index: int | None = None,
    attributes: PtxGroupAttributes | None = None,
) -> bytes:
    is_edit_active = active_flags.is_edit_active
    is_mix_active = active_flags.is_mix_active
    name_b = name.encode("utf-8")
    attrs = attributes if attributes is not None else PtxGroupAttributes(follow_globals=True)
    vca_u16 = vca_track_index if vca_track_index is not None else 0xFFFF
    body = b"".join([
        struct.pack("<I", len(name_b)),
        name_b,
        struct.pack("<BiBBI", group_type_code, id_number, int(bool(is_edit_active)), int(bool(is_mix_active)), len(member_indices)),
        struct.pack(f"<{len(member_indices)}H", *member_indices) if member_indices else b"",
        struct.pack("<HH6sH", color_index & 0xFFFF, flags & 0xFFFF, b"\x00" * 6, vca_u16 & 0xFFFF),
        _serialize_group_attrs_258e(attrs),
    ])
    return build_zchunk(0x202A, body, version=5)


def _build_202b(edit_list: list[bytes], mix_list: list[bytes], trailer: bytes = b"\x00\x00", version: int = 4) -> bytes:
    body = struct.pack("<I", len(edit_list)) + b"".join(edit_list) + struct.pack("<I", len(mix_list)) + b"".join(mix_list) + trailer
    return build_zchunk(0x202B, body, version=version)


def _resolve_track_index(session: ParsedPtxSession, track_ref: TrackRef) -> int:
    if isinstance(track_ref, bool):
        raise PtxValidationError(f"Invalid track reference: {track_ref!r}")
    if isinstance(track_ref, int):
        if not (0 <= track_ref < len(session.tracks)):
            raise PtxNotFoundError(f"Track index {track_ref} out of range")
        return track_ref
    trk = session.track_by_name(str(track_ref))
    if trk is None:
        raise PtxNotFoundError(f"Track {track_ref!r} not found in .ptx session")
    return trk.index


def _resolve_group_id_number(session: ParsedPtxSession, id_letter: str | None, exclude_name: str | None = None) -> tuple[int, str]:
    used = {
        g.id_number for g in session.groups
        if g.name != "<ALL>" and (exclude_name is None or g.name.lower() != exclude_name.lower())
    }
    if id_letter is not None:
        s = id_letter.strip().lower()
        if len(s) == 1 and "a" <= s <= "z":
            num = ord(s) - ord("a") + 1
        elif len(s) == 2 and s[0] in "234" and "a" <= s[1] <= "z":
            num = (int(s[0]) - 1) * 26 + (ord(s[1]) - ord("a") + 1)
        else:
            raise PtxValidationError(f"Invalid group id_letter {id_letter!r}")
        if num in used:
            raise PtxValidationError(f"Group ID {s!r} ({num}) is already in use")
        return num, s
    for n in range(1, MAX_GROUP_ID + 1):
        if n not in used:
            return n, group_id_to_label(n)
    raise PtxValidationError(f"All {MAX_GROUP_ID} Pro Tools group IDs are in use")


def _resolve_vca_assignment(
    session: ParsedPtxSession, vca_track: TrackRef | None, member_indices: list[int], group_name: str, id_num: int, gtype_code: int,
    *, allow_existing_group: str | None = None,
) -> tuple[int | None, str | None, dict[bytes, tuple[str, int]]]:
    if vca_track is None or vca_track == "":
        return None, None, {}
    if gtype_code == 0:
        raise PtxValidationError("Cannot assign a VCA master to an Edit-only group")
    vca_idx = _resolve_track_index(session, vca_track)
    vtrk = session.tracks[vca_idx]
    if vtrk.track_type != "Vca":
        raise PtxValidationError(f"Track {vtrk.name!r} is type {vtrk.track_type!r}, not 'Vca'")
    if vtrk.vca_group_name and (allow_existing_group is None or vtrk.vca_group_name.lower() != allow_existing_group.lower()):
        raise PtxValidationError(f"VCA track {vtrk.name!r} is already assigned to group {vtrk.vca_group_name!r}")
    if vca_idx in member_indices:
        raise PtxValidationError(f"VCA track {vtrk.name!r} cannot be a member of the group it controls")
    return vca_idx, vtrk.name, {bytes.fromhex(vtrk.uuid_hex): (group_name, id_num)}


def _resolve_new_group_attributes(
    attributes: PtxGroupAttributes | None,
    follow_globals: bool | None,
    include_rulers: bool | None,
) -> PtxGroupAttributes:
    if attributes is None:
        return PtxGroupAttributes(
            follow_globals=True if follow_globals is None else follow_globals,
            include_rulers=False if include_rulers is None else include_rulers,
        )
    attrs = PtxGroupAttributes(**asdict(attributes))
    if follow_globals is not None:
        attrs.follow_globals = follow_globals
    if include_rulers is not None:
        attrs.include_rulers = include_rulers
    return attrs


def patch_add_group_on_buffer(
    ptx_buf: PtxBuffer,
    name: str,
    member_tracks: Sequence[TrackRef],
    *,
    vca_track: TrackRef | None = None,
    group_type: str = "Mix/Edit",
    id_letter: str | None = None,
    is_edit_active: bool = True,
    is_mix_active: bool = True,
    follow_globals: bool | None = None,
    include_rulers: bool | None = None,
    attributes: PtxGroupAttributes | None = None,
    color_index: int = 0xFFFE,
) -> dict[str, Any]:
    """Add a new Edit/Mix/Mix-Edit group (with optional VCA link) in-place on a ``PtxBuffer``."""
    gname = name.strip()
    if not gname or gname == "<ALL>":
        raise PtxValidationError(f"Invalid group name {name!r}")
    session = ptx_buf.session
    if any(g.name.lower() == gname.lower() for g in session.groups):
        raise PtxValidationError(f"Group {gname!r} already exists in session")
    gtype_code = _GROUP_TYPE_TO_CODE.get(group_type.strip().lower())
    if gtype_code is None:
        raise PtxValidationError(f"Invalid group_type {group_type!r}")
    id_num, resolved_letter = _resolve_group_id_number(session, id_letter)
    member_indices = sorted({_resolve_track_index(session, t) for t in member_tracks})
    vca_idx, vca_name, vca_updates = _resolve_vca_assignment(session, vca_track, member_indices, gname, id_num, gtype_code)
    attrs = _resolve_new_group_attributes(attributes, follow_globals, include_rulers)
    new_202a = _serialize_group_202a(
        gname, gtype_code, id_num, _GroupActiveFlags(is_edit_active, is_mix_active), member_indices,
        color_index=color_index, flags=0x0001, vca_track_index=vca_idx, attributes=attrs,
    )
    c202b = session.chunk_map.get(0x202B)
    if c202b is None:
        raise PtxCorruptFileError("Missing 0x202b groups chunk in .ptx")
    edit_list, mix_list, trailer = split_202b(c202b.raw)
    if gtype_code in (0, 2):
        edit_list.append(new_202a)
    if gtype_code in (1, 2):
        mix_list.append(new_202a)
    with atomic_ptx_buffer(ptx_buf):
        splice_top_chunk(ptx_buf.data, 0x202B, _build_202b(edit_list, mix_list, trailer=trailer, version=c202b.version))
        _set_vca_track_group_names(ptx_buf.data, vca_updates)
        ptx_buf.invalidate()
    return {
        "action": "add_group", "name": gname, "id_number": id_num, "id_letter": resolved_letter,
        "group_type": GROUP_TYPE_MAP[gtype_code],
        "member_tracks": [session.tracks[i].name for i in member_indices], "vca_track": vca_name,
    }


def patch_add_group(
    ptx_raw: bytes,
    name: str,
    member_tracks: Sequence[TrackRef],
    *,
    vca_track: TrackRef | None = None,
    group_type: str = "Mix/Edit",
    id_letter: str | None = None,
    is_edit_active: bool = True,
    is_mix_active: bool = True,
    follow_globals: bool | None = None,
    include_rulers: bool | None = None,
    attributes: PtxGroupAttributes | None = None,
    color_index: int = 0xFFFE,
) -> tuple[bytes, dict[str, Any]]:
    """Add a new Edit/Mix/Mix-Edit group (with optional VCA link) to a ``.ptx`` buffer."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_add_group_on_buffer(
            buf, name, member_tracks, vca_track=vca_track, group_type=group_type,
            id_letter=id_letter, is_edit_active=is_edit_active, is_mix_active=is_mix_active,
            follow_globals=follow_globals, include_rulers=include_rulers,
            attributes=attributes, color_index=color_index,
        ),
    )


def patch_delete_group_on_buffer(ptx_buf: PtxBuffer, name: str) -> dict[str, Any]:
    """Delete an existing group in-place on a ``PtxBuffer`` and clear any linked VCA assignment."""
    gname = name.strip()
    if not gname or gname == "<ALL>":
        raise PtxValidationError(f"Cannot delete group {name!r}")
    session = ptx_buf.session
    existing = session.group_by_name(gname)
    if existing is None:
        raise PtxNotFoundError(f"Group {gname!r} not found in .ptx session")
    c202b = session.chunk_map.get(0x202B)
    if c202b is None:
        raise PtxCorruptFileError("Missing 0x202b groups chunk in .ptx")
    edit_list, mix_list, trailer = split_202b(c202b.raw)
    low = existing.name.lower()
    new_edit = [g for g in edit_list if read_lp_str(g, 9, max_len=128)[0].lower() != low]
    new_mix = [g for g in mix_list if read_lp_str(g, 9, max_len=128)[0].lower() != low]
    vca_updates: dict[bytes, tuple[str, int]] = {}
    cleared_vca: str | None = None
    if existing.vca_track_index is not None and existing.vca_track_index < len(session.tracks):
        vtrk = session.tracks[existing.vca_track_index]
        vca_updates[bytes.fromhex(vtrk.uuid_hex)] = ("", 0)
        cleared_vca = vtrk.name
    with atomic_ptx_buffer(ptx_buf):
        splice_top_chunk(ptx_buf.data, 0x202B, _build_202b(new_edit, new_mix, trailer=trailer, version=c202b.version))
        _set_vca_track_group_names(ptx_buf.data, vca_updates)
        ptx_buf.invalidate()
    return {"action": "delete_group", "name": existing.name, "cleared_vca_track": cleared_vca}


def patch_delete_group(ptx_raw: bytes, name: str) -> tuple[bytes, dict[str, Any]]:
    """Delete an existing group from a ``.ptx`` buffer and clear any linked VCA assignment."""
    return run_validated_bytes_patch(ptx_raw, lambda buf: patch_delete_group_on_buffer(buf, name))


def _replace_in_202a_list(lst: list[bytes], old_low: str, new_202a: bytes, should_exist: bool) -> list[bytes]:
    out: list[bytes] = []
    replaced = False
    for item in lst:
        if read_lp_str(item, 9, max_len=128)[0].lower() == old_low:
            if should_exist and not replaced:
                out.append(new_202a)
                replaced = True
        else:
            out.append(item)
    if should_exist and not replaced:
        out.append(new_202a)
    return out


def _serialize_modified_group_pair(
    session: ParsedPtxSession,
    existing: PtxGroup,
    mod: _GroupModSpec,
    gtype_code: int,
    member_indices: list[int],
    vca_idx: int | None,
) -> tuple[bytes, bytes]:
    attrs = PtxGroupAttributes(**asdict(existing.attributes)) if existing.attributes else PtxGroupAttributes(follow_globals=True)
    if mod.follow_globals is not None:
        attrs.follow_globals = mod.follow_globals
    if mod.include_rulers is not None:
        attrs.include_rulers = mod.include_rulers
    edit_ex = session.group_by_name(mod.source_name, kind="edit") or existing
    mix_ex = session.group_by_name(mod.source_name, kind="mix") or existing
    e_edit_act = edit_ex.is_edit_active if mod.is_edit_active is None else bool(mod.is_edit_active)
    e_mix_act = edit_ex.is_mix_active if mod.is_mix_active is None else bool(mod.is_mix_active)
    m_edit_act = mix_ex.is_edit_active if mod.is_edit_active is None else bool(mod.is_edit_active)
    m_mix_act = mix_ex.is_mix_active if mod.is_mix_active is None else bool(mod.is_mix_active)
    new_edit = _serialize_group_202a(
        mod.target_name, gtype_code, existing.id_number, _GroupActiveFlags(e_edit_act, e_mix_act), member_indices,
        color_index=existing.color_index, flags=0x0001, vca_track_index=vca_idx, attributes=attrs,
    )
    if (m_edit_act, m_mix_act) == (e_edit_act, e_mix_act):
        return new_edit, new_edit
    new_mix = _serialize_group_202a(
        mod.target_name, gtype_code, existing.id_number, _GroupActiveFlags(m_edit_act, m_mix_act), member_indices,
        color_index=existing.color_index, flags=0x0001, vca_track_index=vca_idx, attributes=attrs,
    )
    return new_edit, new_mix


def _compute_modified_vca(
    session: ParsedPtxSession, existing: PtxGroup, vca_track: Any, member_indices: list[int], target_name: str, gtype_code: int
) -> tuple[int | None, str | None, dict[bytes, tuple[str, int]]]:
    vca_updates: dict[bytes, tuple[str, int]] = {}
    if vca_track is _UNSET:
        vca_idx = existing.vca_track_index
        vca_name = existing.vca_track_name
        if vca_idx is not None and vca_idx < len(session.tracks):
            if gtype_code == 0:
                raise PtxValidationError("Cannot convert a VCA-linked group to Edit-only without unlinking its VCA")
            vtrk = session.tracks[vca_idx]
            if vca_idx in member_indices:
                raise PtxValidationError(f"VCA track {vtrk.name!r} cannot be a member of the group it controls")
            if target_name != existing.name:
                vca_updates[bytes.fromhex(vtrk.uuid_hex)] = (target_name, existing.id_number)
        return vca_idx, vca_name, vca_updates

    if existing.vca_track_index is not None and existing.vca_track_index < len(session.tracks):
        old_vtrk = session.tracks[existing.vca_track_index]
        vca_updates[bytes.fromhex(old_vtrk.uuid_hex)] = ("", 0)
    new_idx, new_name, new_upd = _resolve_vca_assignment(
        session, vca_track, member_indices, target_name, existing.id_number, gtype_code,
        allow_existing_group=existing.name,
    )
    vca_updates.update(new_upd)
    return new_idx, new_name, vca_updates


def patch_modify_group_on_buffer(
    ptx_buf: PtxBuffer,
    name: str,
    *,
    new_name: str | None = None,
    member_tracks: Sequence[TrackRef] | None = None,
    add_tracks: Sequence[TrackRef] | None = None,
    remove_tracks: Sequence[TrackRef] | None = None,
    vca_track: Any = _UNSET,
    group_type: str | None = None,
    is_edit_active: bool | None = None,
    is_mix_active: bool | None = None,
    follow_globals: bool | None = None,
    include_rulers: bool | None = None,
) -> dict[str, Any]:
    """Modify an existing group's name, members, or VCA wiring in-place on a ``PtxBuffer``."""
    if name.strip() == "<ALL>":
        raise PtxValidationError("Cannot modify built-in <ALL> group")
    session = ptx_buf.session
    existing = session.group_by_name(name)
    if existing is None:
        raise PtxNotFoundError(f"Group {name!r} not found in .ptx session")
    target_name = existing.name if new_name is None else new_name.strip()
    if not target_name or target_name == "<ALL>":
        raise PtxValidationError(f"Invalid new_name {new_name!r}")
    if target_name.lower() != existing.name.lower() and any(g.name.lower() == target_name.lower() for g in session.groups):
        raise PtxValidationError(f"Group {target_name!r} already exists in session")
    gtype_code = _GROUP_TYPE_TO_CODE.get((group_type or existing.group_type).strip().lower())
    if gtype_code is None:
        raise PtxValidationError(f"Invalid group_type {group_type!r}")
    members = set(existing.member_indices) if member_tracks is None else {_resolve_track_index(session, t) for t in member_tracks}
    if add_tracks:
        members.update(_resolve_track_index(session, t) for t in add_tracks)
    if remove_tracks:
        members.difference_update(_resolve_track_index(session, t) for t in remove_tracks)
    member_indices = sorted(members)
    vca_idx, vca_name, vca_updates = _compute_modified_vca(session, existing, vca_track, member_indices, target_name, gtype_code)
    new_edit_202a, new_mix_202a = _serialize_modified_group_pair(
        session,
        existing,
        _GroupModSpec(name, target_name, is_edit_active, is_mix_active, follow_globals, include_rulers),
        gtype_code,
        member_indices,
        vca_idx,
    )
    c202b = session.chunk_map.get(0x202B)
    if c202b is None:
        raise PtxCorruptFileError("Missing 0x202b groups chunk in .ptx")
    edit_list, mix_list, trailer = split_202b(c202b.raw)
    old_low = existing.name.lower()
    new_edit = _replace_in_202a_list(edit_list, old_low, new_edit_202a, gtype_code in (0, 2))
    new_mix = _replace_in_202a_list(mix_list, old_low, new_mix_202a, gtype_code in (1, 2))
    with atomic_ptx_buffer(ptx_buf):
        splice_top_chunk(ptx_buf.data, 0x202B, _build_202b(new_edit, new_mix, trailer=trailer, version=c202b.version))
        _set_vca_track_group_names(ptx_buf.data, vca_updates)
        ptx_buf.invalidate()
    return {
        "action": "modify_group",
        "name": target_name,
        "member_tracks": [session.tracks[i].name for i in member_indices],
        "vca_track": vca_name,
    }


def patch_modify_group(
    ptx_raw: bytes,
    name: str,
    *,
    new_name: str | None = None,
    member_tracks: Sequence[TrackRef] | None = None,
    add_tracks: Sequence[TrackRef] | None = None,
    remove_tracks: Sequence[TrackRef] | None = None,
    vca_track: Any = _UNSET,
    group_type: str | None = None,
    is_edit_active: bool | None = None,
    is_mix_active: bool | None = None,
    follow_globals: bool | None = None,
    include_rulers: bool | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Modify an existing group's name, members, or VCA wiring inside a ``.ptx`` buffer."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_modify_group_on_buffer(
            buf, name, new_name=new_name, member_tracks=member_tracks, add_tracks=add_tracks,
            remove_tracks=remove_tracks, vca_track=vca_track, group_type=group_type,
            is_edit_active=is_edit_active, is_mix_active=is_mix_active,
            follow_globals=follow_globals, include_rulers=include_rulers,
        ),
    )
