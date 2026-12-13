"""Shared audio playlist lane (``0x1054``/``0x1052``/``0x1050``) and clip-core (``0x2628``) mutation helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import struct

from .document import PtxBuffer, resolve_track
from .._core.codec import (
    build_zchunk,
    encode_lp_str,
    find_subchunk_spans,
    read_lp_str,
    resize_zchunk_ancestors,
    shift_index_0002,
)
from .._core.models import (
    TICK_MASK_56,
    PtxCorruptFileError,
    PtxNotFoundError,
    PtxTrack,
    TrackRef,
)
from .._writing.chunks import serialize_clip_core_2628_dims


def resolve_audio_track(ptx_buf: PtxBuffer, ref: TrackRef) -> PtxTrack:
    """Resolve *ref* on *ptx_buf* and enforce that it is an Audio track."""
    return resolve_track(ptx_buf, ref, expected_types=("Audio",))


def track_lane_indices(ptx_buf: PtxBuffer, trk: PtxTrack) -> list[int]:
    """Return the primary ``0x1054`` lane indices owned by Audio track *trk*."""
    for pl in ptx_buf.session.playlists:
        if pl.name == trk.name and not pl.is_alternate and pl.lane_indices:
            return list(pl.lane_indices)
    raise PtxNotFoundError(f"No primary 0x1015 playlist found for Audio track {trk.name!r}")


def lane_1052_spans(c1054_raw: bytes) -> list[tuple[int, bytes]]:
    """Return ``(rel_offset, raw_bytes)`` spans for every ``0x1052`` lane inside ``0x1054``."""
    return find_subchunk_spans(c1054_raw, 0x1052)


def require_1054_lanes(ptx_buf: PtxBuffer, lane_idxs: Sequence[int]) -> tuple[int, list[tuple[int, bytes]]]:
    """Return ``(c1054_offset, lane_spans)`` validating every index in *lane_idxs*."""
    c1054 = ptx_buf.session.chunk_map.get(0x1054)
    if c1054 is None:
        raise PtxCorruptFileError("Missing 0x1054 audio lanes chunk")
    lanes = lane_1052_spans(c1054.raw)
    for lidx in lane_idxs:
        if not (0 <= lidx < len(lanes)):
            raise PtxCorruptFileError(f"Lane index {lidx} out of range (0..{len(lanes) - 1})")
    return c1054.offset, lanes


def entry_start_sample(raw_1050: bytes) -> int:
    """Return the 56-bit timeline start sample of a ``0x1050`` placement entry."""
    s4f = find_subchunk_spans(raw_1050, 0x104F)
    if not s4f or len(s4f[0][1]) < 24:
        return 0
    return int(struct.unpack_from("<Q", s4f[0][1], 16)[0] & TICK_MASK_56)


def entry_is_fade(raw_1050: bytes) -> bool:
    """Return ``True`` when a ``0x1050`` placement entry represents a fade/crossfade."""
    s4f = find_subchunk_spans(raw_1050, 0x104F)
    if not s4f:
        return False
    end4f = s4f[0][0] + len(s4f[0][1])
    return end4f < len(raw_1050) and raw_1050[end4f] == 1


def entry_is_compound(raw_1050: bytes) -> bool:
    """Return ``True`` when a ``0x1050`` placement entry references a compound clip group."""
    s4f = find_subchunk_spans(raw_1050, 0x104F)
    return bool(s4f and len(s4f[0][1]) >= 28 and s4f[0][1][27] == 1)


def entry_clip_index(raw_1050: bytes) -> int | None:
    """Return the ``u32`` clip/fade index stored in a ``0x1050`` -> ``0x104F`` entry."""
    s4f = find_subchunk_spans(raw_1050, 0x104F)
    if not s4f or len(s4f[0][1]) < 15:
        return None
    return int(struct.unpack_from("<I", s4f[0][1], 11)[0])


def fade_belongs_to_clip(
    ent: bytes,
    pos: int,
    clip_start: int,
    clip_len: int,
    fade_types: Mapping[int, str],
) -> bool:
    """Return ``True`` when fade placement *ent* at *pos* belongs to ``[clip_start, clip_start + clip_len)``."""
    if clip_len <= 0:
        return pos == clip_start
    if clip_start <= pos < clip_start + clip_len:
        return True
    if pos == clip_start + clip_len:
        fidx = entry_clip_index(ent)
        return fidx is not None and fade_types.get(fidx) == "out"
    return False


def rebuild_lane_1052(lane_raw: bytes, new_entries: Sequence[bytes]) -> bytes:
    """Replace all ``0x1050`` entries inside a ``0x1052`` lane, preserving name, chronological order, & trailer."""
    ver = struct.unpack_from("<H", lane_raw, 1)[0]
    name, after_name = read_lp_str(lane_raw, 9, max_len=256)
    spans = find_subchunk_spans(lane_raw, 0x1050, after_name + 4)
    tail = lane_raw[spans[-1][0] + len(spans[-1][1]) :] if spans else lane_raw[after_name + 4 :]
    ordered = sorted(new_entries, key=entry_start_sample)
    body = encode_lp_str(name) + struct.pack("<I", len(ordered)) + b"".join(ordered) + tail
    return build_zchunk(0x1052, body, version=ver)


def apply_lane_replacements_atomic(
    ptx_buf: PtxBuffer,
    c1054_off: int,
    lanes: list[tuple[int, bytes]],
    updates: Sequence[tuple[int, bytes]],
) -> None:
    """Atomically splice updated ``0x1052`` lanes in descending index order."""
    if not updates:
        return
    snapshot = bytes(ptx_buf.data)
    try:
        for lidx, new_lane in sorted(updates, key=lambda x: x[0], reverse=True):
            rel, old_raw = lanes[lidx]
            abs_start = c1054_off + rel
            abs_end = abs_start + len(old_raw)
            delta = len(new_lane) - len(old_raw)
            ptx_buf.data[abs_start:abs_end] = new_lane
            if delta != 0:
                resize_zchunk_ancestors(ptx_buf.data, [c1054_off], delta)
                shift_index_0002(ptx_buf.data, abs_end, delta)
    except BaseException:
        ptx_buf.replace_data(bytearray(snapshot))
        raise
    ptx_buf.invalidate()


def replace_104f_clip_index(raw_1050: bytes, new_clip_idx: int) -> bytes:
    """Rewrite the ``u32`` clip index inside a ``0x1050`` -> ``0x104F`` placement entry."""
    s4f = find_subchunk_spans(raw_1050, 0x104F)
    if not s4f:
        return raw_1050
    buf = bytearray(raw_1050)
    struct.pack_into("<I", buf, s4f[0][0] + 11, new_clip_idx)
    return bytes(buf)


def rebuild_2628_dims(
    b28: bytes,
    start_smp: int,
    sync_smp: int,
    len_smp: int,
    orig_ts: int,
    user_ts: int,
    *,
    new_name: str | None = None,
    is_virtual: bool | None = None,
) -> bytes:
    """Rebuild a ``0x2628`` clip core chunk with updated variable-width dimensions and optional rename."""
    if len(b28) < 18:
        raise PtxCorruptFileError("Truncated 0x2628 clip core chunk")
    ver = struct.unpack_from("<H", b28, 1)[0]
    name, after_name = read_lp_str(b28, 9, max_len=256)
    if after_name + 5 > len(b28):
        raise PtxCorruptFileError(f"Truncated 0x2628 dimension header for clip {name!r}")
    eff_virtual = bool(b28[after_name] & 0x01) if is_virtual is None else is_virtual
    ob = (b28[after_name + 1] >> 4) & 0x0F
    lb = (b28[after_name + 2] >> 4) & 0x0F
    sb = b28[after_name + 2] & 0x0F
    otb = (b28[after_name + 3] >> 4) & 0x0F
    utb = b28[after_name + 3] & 0x0F
    old_end = after_name + 5 + ob + sb + lb + otb + utb
    if old_end > len(b28):
        raise PtxCorruptFileError(f"Truncated 0x2628 dimensions payload for clip {name!r}")
    dims = serialize_clip_core_2628_dims(
        start_smp, len_smp, sync_smp, orig_timestamp=orig_ts, user_timestamp=user_ts, is_virtual=eff_virtual,
    )
    eff_name = name if new_name is None else new_name
    return build_zchunk(0x2628, encode_lp_str(eff_name) + dims + b28[old_end:], version=ver)
