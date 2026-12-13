"""Validated Pro Tools ``.ptx`` multi-point automation patchers (track, send, clip gain, and plugin lanes).

Portions derived from knobmob/ptx-session-kit (MIT), Copyright (c) 2026 John Forward / knobmob prod.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import struct
from typing import Any

from .document import (
    PtxBuffer,
    assemble_top_chunks,
    atomic_ptx_buffer,
    find_audio_strip_container,
    find_insert_slot_span,
    find_track_strip_span,
    resolve_track,
    run_validated_bytes_patch,
    splice_nested,
    write_1029_state_field,
)
from .._core.codec import (
    check_chunk_version_write,
    find_subchunk_spans,
    find_subchunk_spans_skip,
    find_zchunk_offset,
    parse_control_curve,
    read_lp_str,
    splice_top_chunk,
    walk_sequential_zchunks,
)
from .._core.models import (
    CLIP_GAIN_NEG_INF_DB,
    SEND_SLOTS,
    PtxAutomationPoint,
    PtxCorruptFileError,
    PtxNotFoundError,
    PtxTrack,
    PtxValidationError,
    TrackRef,
)
from .._core.stock_plugins import plugin_lane_meta
from .._core.units import parse_slot_index
from .._parsing.parser import ParsedPtxSession
from .._writing.index import apply_inserted_top_chunk_index_0002
from .._writing.primitives import (
    build_plugin_auto_entry_260f,
    build_zchunk,
    encode_auto_curve_260a,
    encode_control_curve,
    encode_plugin_auto_lane_260b,
    parse_index_0002,
)


def _unpack_point(pt: PtxAutomationPoint | tuple[int, float]) -> tuple[int, float]:
    raw_pos, raw_val = (pt.position, pt.value) if isinstance(pt, PtxAutomationPoint) else (pt[0], pt[1])
    if isinstance(raw_pos, bool) or not isinstance(raw_pos, int) or raw_pos < 0:
        raise PtxValidationError(f"Automation breakpoint position must be a non-negative int: {raw_pos!r}")
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)) or not math.isfinite(float(raw_val)):
        raise PtxValidationError(f"Automation breakpoint value must be finite: {raw_val!r}")
    return raw_pos, float(raw_val)


def _merge_points_by_position(
    existing: Sequence[PtxAutomationPoint],
    incoming: Sequence[PtxAutomationPoint],
) -> list[PtxAutomationPoint]:
    by_pos: dict[int, float] = {p.position: p.value for p in existing}
    for p in incoming:
        by_pos[p.position] = p.value
    return [PtxAutomationPoint(pos, by_pos[pos]) for pos in sorted(by_pos)]


def _normalize_lane_points(
    parameter: str,
    points: Sequence[PtxAutomationPoint | tuple[int, float]],
    *,
    allow_empty: bool = False,
) -> list[PtxAutomationPoint]:
    if not points and not allow_empty:
        raise PtxValidationError("Automation lane requires at least one breakpoint")
    out: list[PtxAutomationPoint] = []
    for pt in points:
        pos, val = _unpack_point(pt)
        if parameter in ("volume", "level"):
            raw_v = round(max(-144.0, min(12.0, val)) * 10.0)
        elif parameter == "mute":
            raw_v = 1 if val else 0
        elif parameter in ("pan", "pan_left", "pan_right", "pan2"):
            raw_v = max(-100, min(100, int(round(val))))
        elif parameter == "lfe":
            raw_v = round(max(-144.0, min(12.0, val)) * 10.0)
        else:
            raise PtxValidationError(f"Unsupported mixer automation parameter: {parameter!r}")
        out.append(PtxAutomationPoint(position=pos, value=float(raw_v)))
    out.sort(key=lambda p: p.position)
    return out


def _sync_1029_initial(buf: bytearray, d_off: int, parameter: str, first_raw: int) -> None:
    d_sz = struct.unpack_from("<I", buf, d_off + 3)[0]
    d_raw = bytes(buf[d_off : d_off + 7 + d_sz])
    s1029 = find_subchunk_spans(d_raw, 0x1029)
    if s1029:
        write_1029_state_field(buf, d_off + s1029[0][0], len(s1029[0][1]), parameter, first_raw)


def _merge_260a_if_requested(
    a_raw: bytes, raw_points: list[PtxAutomationPoint], merge: bool, *, timebase: str,
) -> list[PtxAutomationPoint]:
    if not merge:
        return raw_points
    parsed = parse_control_curve(a_raw, 9)
    if parsed is not None and parsed[0] != timebase:
        raise PtxValidationError(
            f"Cannot merge {timebase!r} automation points into existing {parsed[0]!r} lane; "
            "pass matching timebase or merge=False to replace"
        )
    existing = parsed[1] if parsed is not None else []
    merged = _merge_points_by_position(existing, raw_points)
    if not merged:
        raise PtxValidationError("Automation lane requires at least one breakpoint")
    return merged


def _patch_260d_lane(
    buf: bytearray,
    d_off: int,
    ancestors: tuple[int, ...],
    parameter: str,
    raw_points: list[PtxAutomationPoint],
    timebase: str,
    *,
    merge: bool = False,
) -> int:
    d_sz = struct.unpack_from("<I", buf, d_off + 3)[0]
    d_raw = bytes(buf[d_off : d_off + 7 + d_sz])
    cpos = find_zchunk_offset(d_raw, 0x260C, 9)
    head_end = cpos if cpos != -1 else len(d_raw)

    if parameter in ("volume", "mute", "lfe"):
        idx = {"volume": 0, "mute": 1, "lfe": 2}[parameter]
        a_spans = find_subchunk_spans(d_raw, 0x260A, 9, head_end)
        if idx >= len(a_spans):
            raise PtxCorruptFileError(f"0x260D strip missing {parameter} 0x260A lane")
        a_rel, a_raw = a_spans[idx]
        final_pts = _merge_260a_if_requested(a_raw, raw_points, merge, timebase=timebase)
        new_260a = encode_auto_curve_260a(final_pts, timebase=timebase)
        splice_nested(buf, d_off + a_rel, d_off + a_rel + len(a_raw), new_260a, (*ancestors, d_off))
    else:
        bank_idx = 1 if parameter in ("pan_right", "pan2") else 0
        c_spans = find_subchunk_spans(d_raw, 0x260C, 9)
        if bank_idx >= len(c_spans):
            raise PtxCorruptFileError(f"0x260D strip missing panner bank {bank_idx}")
        c_rel, c_raw = c_spans[bank_idx]
        a_spans = find_subchunk_spans(c_raw, 0x260A, 9)
        if not a_spans:
            raise PtxValidationError(f"Panner bank {bank_idx} is inactive (mono destination)")
        a_rel, a_raw = a_spans[0]
        final_pts = _merge_260a_if_requested(a_raw, raw_points, merge, timebase=timebase)
        new_260a = encode_auto_curve_260a(final_pts, timebase=timebase)
        c_off = d_off + c_rel
        splice_nested(buf, c_off + a_rel, c_off + a_rel + len(a_raw), new_260a, (*ancestors, d_off, c_off))

    _sync_1029_initial(buf, d_off, parameter, int(round(final_pts[0].value)))
    return len(final_pts)


def patch_track_automation_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    parameter: str,
    points: Sequence[PtxAutomationPoint | tuple[int, float]],
    *,
    timebase: str | None = None,
    merge: bool = False,
) -> dict[str, Any]:
    """Write or merge a multi-point ``0x260A`` automation curve on a track (``volume``, ``mute``, ``pan_left``, ``pan_right``, ``lfe``)."""
    trk = resolve_track(ptx_buf, track_ref)
    tb = timebase or trk.timebase or "Samples"
    param_key = "volume" if parameter.strip().lower() == "level" else parameter.strip().lower()
    raw_pts = _normalize_lane_points(param_key, points, allow_empty=merge)
    with atomic_ptx_buffer(ptx_buf):
        if trk.track_type == "Vca":
            if param_key not in ("volume", "mute"):
                raise PtxValidationError(f"VCA track {trk.name!r} only supports 'volume' and 'mute' automation, got {parameter!r}")
            c2624_off, span = find_track_strip_span(ptx_buf, trk)
            blk = bytes(ptx_buf.data[span.offset : span.end])
            s2610 = find_subchunk_spans(blk, 0x2610)
            if not s2610:
                raise PtxCorruptFileError(f"VCA track {trk.name!r} missing 0x2610 strip")
            s10_off = span.offset + s2610[0][0]
            idx = 0 if param_key == "volume" else 1
            a_spans = find_subchunk_spans(s2610[0][1], 0x260A)
            if idx >= len(a_spans):
                raise PtxCorruptFileError(f"VCA track {trk.name!r} missing {parameter} lane")
            a_rel, a_raw = a_spans[idx]
            final_pts = _merge_260a_if_requested(a_raw, raw_pts, merge, timebase=tb)
            point_count = len(final_pts)
            splice_nested(
                ptx_buf.data, s10_off + a_rel, s10_off + a_rel + len(a_raw),
                encode_auto_curve_260a(final_pts, timebase=tb), (c2624_off, span.offset, s10_off),
            )
        else:
            cont_anc, cont_off, cont_raw, _tag = find_audio_strip_container(ptx_buf, trk)
            d_spans = find_subchunk_spans(cont_raw, 0x260D)
            if not d_spans:
                raise PtxCorruptFileError(f"Track {trk.name!r} missing main 0x260D")
            point_count = _patch_260d_lane(
                ptx_buf.data, cont_off + d_spans[0][0], cont_anc, param_key, raw_pts, tb, merge=merge,
            )
        ptx_buf.invalidate()
    return {"track": trk.name, "parameter": param_key, "points": point_count, "timebase": tb}


def patch_track_automation(
    ptx_raw: bytes,
    track_ref: TrackRef,
    parameter: str,
    points: Sequence[PtxAutomationPoint | tuple[int, float]],
    *,
    timebase: str | None = None,
    merge: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Write or merge a multi-point mixer automation curve on a track."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_track_automation_on_buffer(buf, track_ref, parameter, points, timebase=timebase, merge=merge),
    )


def patch_add_automation_point_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    parameter: str,
    position: int,
    value: float,
    *,
    timebase: str | None = None,
) -> dict[str, Any]:
    """Insert or update a single breakpoint in a track's ``0x260A`` automation lane without discarding existing points."""
    return patch_track_automation_on_buffer(
        ptx_buf, track_ref, parameter, [(position, value)], timebase=timebase, merge=True,
    )


def patch_add_automation_point(
    ptx_raw: bytes,
    track_ref: TrackRef,
    parameter: str,
    position: int,
    value: float,
    *,
    timebase: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Insert or update a single breakpoint in a track's mixer automation lane."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_add_automation_point_on_buffer(buf, track_ref, parameter, position, value, timebase=timebase),
    )


def patch_send_automation_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    slot: str | int,
    parameter: str,
    points: Sequence[PtxAutomationPoint | tuple[int, float]],
    *,
    timebase: str | None = None,
    merge: bool = False,
) -> dict[str, Any]:
    """Write or merge a multi-point ``0x260A`` automation curve on a send slot."""
    trk = resolve_track(ptx_buf, track_ref)
    slot_idx = parse_slot_index(slot, max_slots=10)
    tb = timebase or trk.timebase or "Samples"
    param_key = "volume" if parameter.strip().lower() == "level" else parameter.strip().lower()
    raw_pts = _normalize_lane_points(param_key, points, allow_empty=merge)
    cont_anc, cont_off, cont_raw, _tag = find_audio_strip_container(ptx_buf, trk)
    d_spans = find_subchunk_spans(cont_raw, 0x260D)
    if len(d_spans) <= slot_idx + 1:
        raise PtxValidationError(f"Track {trk.name!r} has no send slot {SEND_SLOTS[slot_idx]}")
    with atomic_ptx_buffer(ptx_buf):
        point_count = _patch_260d_lane(
            ptx_buf.data, cont_off + d_spans[slot_idx + 1][0], cont_anc, param_key, raw_pts, tb, merge=merge,
        )
        ptx_buf.invalidate()
    return {"track": trk.name, "slot": SEND_SLOTS[slot_idx], "parameter": param_key, "points": point_count}


def patch_send_automation(
    ptx_raw: bytes,
    track_ref: TrackRef,
    slot: str | int,
    parameter: str,
    points: Sequence[PtxAutomationPoint | tuple[int, float]],
    *,
    timebase: str | None = None,
    merge: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Write or merge a multi-point automation curve on a send slot."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_send_automation_on_buffer(
            buf, track_ref, slot, parameter, points, timebase=timebase, merge=merge,
        ),
    )


def patch_clip_gain_curve_on_buffer(
    ptx_buf: PtxBuffer,
    curve_index: int,
    points: Sequence[PtxAutomationPoint | tuple[int, float]],
    *,
    timebase: str = "Samples",
    merge: bool = False,
) -> dict[str, Any]:
    """Replace or merge an existing ``0x2637`` clip-gain curve with multi-point ``(sample_offset, db)`` breakpoints."""
    if not points and not merge:
        raise PtxValidationError("Clip gain curve requires at least one breakpoint")
    c2637 = ptx_buf.session.chunk_map.get(0x2637)
    if c2637 is None or len(c2637.raw) < 13:
        raise PtxCorruptFileError("Missing 0x2637 clip-gain chunk")
    cnt = struct.unpack_from("<I", c2637.raw, 9)[0]
    if not (0 <= curve_index < cnt):
        raise PtxNotFoundError(f"Clip-gain curve index {curve_index} out of range (0..{cnt - 1})")
    records: list[bytes] = []
    pos = 13
    for i in range(cnt):
        if pos + 8 > len(c2637.raw):
            raise PtxCorruptFileError(f"Truncated 0x2637 record header at index {i}")
        _flg, magic, _ver, plen = struct.unpack_from("<BBHI", c2637.raw, pos)
        end = pos + 8 + plen
        if magic != 0x46 or end > len(c2637.raw):
            raise PtxCorruptFileError(f"Malformed 0x2637 record at index {i}")
        records.append(c2637.raw[pos:end])
        pos = end
    trailer = c2637.raw[pos:]
    pts: list[PtxAutomationPoint] = []
    for p in points:
        ppos, val = _unpack_point(p)
        clamped = max(-144.0, min(36.0, val))
        pts.append(PtxAutomationPoint(ppos, clamped))
    if merge:
        parsed_old = parse_control_curve(records[curve_index], 0)
        if parsed_old is not None and parsed_old[0] != timebase:
            raise PtxValidationError(
                f"Cannot merge {timebase!r} clip-gain points into existing {parsed_old[0]!r} curve"
            )
        pts = _merge_points_by_position(parsed_old[1] if parsed_old is not None else [], pts)
        if not pts:
            raise PtxValidationError("Clip gain curve requires at least one breakpoint")
    else:
        pts.sort(key=lambda pt: pt.position)
    records[curve_index] = encode_control_curve(timebase, pts, 4, flags=1, signed_int32=False)
    rebuilt = build_zchunk(0x2637, struct.pack("<I", cnt) + b"".join(records) + trailer, version=c2637.version)
    splice_top_chunk(ptx_buf.data, 0x2637, rebuilt)
    ptx_buf.invalidate()
    return {"curve_index": curve_index, "points": len(pts)}


def patch_clip_gain_curve(
    ptx_raw: bytes,
    curve_index: int,
    points: Sequence[PtxAutomationPoint | tuple[int, float]],
    *,
    timebase: str = "Samples",
    merge: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Replace or merge an existing ``0x2637`` clip-gain curve with multi-point breakpoints."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_clip_gain_curve_on_buffer(buf, curve_index, points, timebase=timebase, merge=merge),
    )


_V4_2628_TAIL_MARKER = b"\x00\x00\x00\x00\xff\xff\x04\x00\x04\x00"


@dataclass(slots=True)
class _ClipGainWriteCtx:
    records: list[bytearray]
    curve_refcounts: dict[int, int]
    clip_starts: dict[int, int]
    summary: dict[str, dict[str, Any]]
    allocate_if_zero: bool = False


def _normalize_clip_gain_db(value: float | str, label: str) -> tuple[float, bool]:
    """Normalize a clip gain dB argument, allowing ``-inf`` / ``'-inf'`` for Pro Tools' mute sentinel."""
    if isinstance(value, bool):
        raise PtxValidationError(f"{label} must be numeric or -inf, got {value!r}")
    if isinstance(value, str) and value.strip().lower() in ("-inf", "-infinity"):
        return CLIP_GAIN_NEG_INF_DB, False
    try:
        val = float(value)
    except (TypeError, ValueError) as exc:
        raise PtxValidationError(f"{label} must be numeric or -inf, got {value!r}") from exc
    if val == -math.inf:
        return CLIP_GAIN_NEG_INF_DB, False
    if not math.isfinite(val):
        raise PtxValidationError(f"{label} must be finite or -inf, got {value!r}")
    clamped = max(-144.0, min(36.0, val))
    return clamped, clamped != val


def _parse_2637_records(raw: bytes) -> tuple[list[bytearray], bytes]:
    if len(raw) < 13:
        raise PtxCorruptFileError("Truncated 0x2637 clip-gain curves chunk in .ptx")
    cnt = struct.unpack_from("<I", raw, 9)[0]
    pos = 13
    records: list[bytearray] = []
    for i in range(cnt):
        if pos + 8 > len(raw):
            raise PtxCorruptFileError(f"Truncated 0x2637 curve header at index {i}")
        _flags, magic, _ver, plen = struct.unpack_from("<BBHI", raw, pos)
        end = pos + 8 + plen
        if magic != 0x46 or end > len(raw):
            raise PtxCorruptFileError(f"Malformed 0x2637 curve record at index {i}")
        records.append(bytearray(raw[pos:end]))
        pos = end
    return records, raw[pos:]


def _build_static_clip_gain_record(gain_db: float, start_sample: int = 0) -> bytearray:
    """Build a 30-byte Pro Tools ``0x2637`` single-point static Clip Gain record."""
    clamped_start = min(max(0, int(start_sample)), 0xFFFF_FFFF_FFFF_FFFF)
    return bytearray(
        struct.pack("<BBHIHIHHQf", 1, 0x46, 1, 22, 0, 1, 4, 0, clamped_start, float(gain_db))
    )


def _build_2637_chunk(records: list[bytearray], version: int = 1, trailer: bytes = b"") -> bytes:
    body = struct.pack("<I", len(records)) + b"".join(records) + trailer
    return build_zchunk(0x2637, body, version=version)


def _is_exclusive_static_curve(records: list[bytearray], curve_refcounts: dict[int, int], idx: int) -> bool:
    if not (0 <= idx < len(records)) or curve_refcounts.get(idx, 0) != 1:
        return False
    rec = records[idx]
    return len(rec) == 30 and struct.unpack_from("<I", rec, 10)[0] == 1


def _resolve_2628_clip_gain_rel_offset(b28: bytes, ci: int, track_label: str) -> int:
    b28_ver = struct.unpack_from("<H", b28, 1)[0] if len(b28) >= 3 else 0
    check_chunk_version_write(0x2628, b28_ver)
    _cname, after_name = read_lp_str(b28, 9, max_len=256)
    if b28_ver >= 5 and len(b28) >= 31 and after_name <= len(b28) - 22:
        return len(b28) - 22
    if (
        b28_ver == 4
        and len(b28) >= 46
        and after_name + 5 <= len(b28) - 37
        and b28[-2:] == b"\x00\x00"
        and b28[-37:-27] == _V4_2628_TAIL_MARKER
    ):
        return len(b28) - 6
    raise PtxCorruptFileError(f"Clip {ci} ({track_label}) uses unsupported 0x2628 version {b28_ver}")


def _write_single_clip_gain(
    buf: bytearray,
    pos: int,
    sub_end: int,
    ci: int,
    target: tuple[list[str], float],
    ctx: _ClipGainWriteCtx,
) -> None:
    track_names, target_db = target
    sub = bytes(buf[pos:sub_end])
    s28_spans = find_subchunk_spans(sub, 0x2628)
    if not s28_spans:
        raise PtxCorruptFileError(f"Clip {ci} ({track_names[0]}) missing 0x2628 header")
    b28_rel, b28 = s28_spans[0]
    rel_idx_off = _resolve_2628_clip_gain_rel_offset(b28, ci, track_names[0])
    idx_off = pos + b28_rel + rel_idx_off
    cur_idx = struct.unpack_from("<i", buf, idx_off)[0]
    if _is_exclusive_static_curve(ctx.records, ctx.curve_refcounts, cur_idx):
        struct.pack_into("<f", ctx.records[cur_idx], 26, float(target_db))
    elif ctx.allocate_if_zero or abs(target_db) >= 1e-4 or cur_idx != -1:
        if cur_idx >= 0 and cur_idx in ctx.curve_refcounts:
            ctx.curve_refcounts[cur_idx] = max(0, ctx.curve_refcounts[cur_idx] - 1)
        new_idx = len(ctx.records)
        ctx.records.append(_build_static_clip_gain_record(target_db, ctx.clip_starts.get(ci, 0)))
        ctx.curve_refcounts[new_idx] = 1
        struct.pack_into("<i", buf, idx_off, new_idx)
    new_lin = 0.0 if target_db <= -144.0 else float(10.0 ** (target_db / 20.0))
    for nm in track_names:
        ctx.summary[nm]["gain_linear"] = round(new_lin, 6)


def _apply_clip_gain_writes(
    buf: bytearray,
    base: int,
    end_262a: int,
    clip_targets: dict[int, tuple[list[str], float]],
    ctx: _ClipGainWriteCtx,
) -> int:
    pos = base + 9
    ci = 0
    patched = 0
    while pos + 9 <= end_262a:
        if buf[pos] == 0x5A:
            version = struct.unpack_from("<H", buf, pos + 1)[0]
            sz = struct.unpack_from("<I", buf, pos + 3)[0]
            tag = struct.unpack_from("<H", buf, pos + 7)[0]
            sub_end = pos + 7 + sz
            if tag == 0x2629 and version < 0x1000 and sz >= 2 and sub_end <= end_262a:
                if ci in clip_targets:
                    _write_single_clip_gain(buf, pos, sub_end, ci, clip_targets[ci], ctx)
                    patched += 1
                ci += 1
                pos = sub_end
                continue
        pos += 1
    return patched


def _commit_clip_gain_targets(
    ptx_buf: PtxBuffer,
    clip_targets: dict[int, tuple[list[str], float]],
    summary: dict[str, dict[str, Any]],
    *,
    allocate_if_zero: bool = False,
) -> None:
    session = ptx_buf.session
    c262a = session.chunk_map.get(0x262A)
    if c262a is None:
        raise PtxCorruptFileError("Missing 0x262a clips chunk in .ptx")
    c2637 = session.chunk_map.get(0x2637)
    records, trailer = _parse_2637_records(c2637.raw) if c2637 is not None else ([], b"")
    curve_refcounts: dict[int, int] = {}
    clip_starts: dict[int, int] = {}
    for clip in session.clips:
        clip_starts[clip.index] = clip.start_sample
        if clip.clip_gain_curve_index >= 0:
            curve_refcounts[clip.clip_gain_curve_index] = curve_refcounts.get(clip.clip_gain_curve_index, 0) + 1
    ctx = _ClipGainWriteCtx(records, curve_refcounts, clip_starts, summary, allocate_if_zero=allocate_if_zero)
    chunk_end = min(len(ptx_buf.data), c262a.offset + 7 + c262a.size)
    with atomic_ptx_buffer(ptx_buf):
        patched = _apply_clip_gain_writes(ptx_buf.data, c262a.offset, chunk_end, clip_targets, ctx)
        if patched != len(clip_targets):
            raise PtxCorruptFileError(f"Patched {patched}/{len(clip_targets)} target clips in 0x262a")
        new_2637 = _build_2637_chunk(records, version=(c2637.version if c2637 is not None else 1), trailer=trailer)
        if c2637 is not None:
            splice_top_chunk(ptx_buf.data, 0x2637, new_2637)
        else:
            old_dec = bytes(ptx_buf.data)
            template_idx = parse_index_0002(old_dec) if 0x0002 in session.chunk_map else None
            new_buf = assemble_top_chunks(old_dec, {}, insertions=((0x2637, new_2637, (0x204D, 0x2031)),))
            if template_idx is not None:
                apply_inserted_top_chunk_index_0002(new_buf, template_idx, 0x2637, new_2637)
            ptx_buf.replace_data(new_buf)
        ptx_buf.invalidate()


def _resolve_clip_gain_targets(
    session: ParsedPtxSession,
    track_clip_gains_db: Mapping[str, float | str],
    *,
    skip_empty_tracks: bool = False,
) -> tuple[dict[int, tuple[list[str], float]], dict[str, dict[str, Any]]]:
    clip_targets: dict[int, tuple[list[str], float]] = {}
    summary: dict[str, dict[str, Any]] = {}
    for tname, db in track_clip_gains_db.items():
        clamped, was_clamped = _normalize_clip_gain_db(db, f"Clip gain for {tname!r}")
        summary_db = -144.0 if clamped <= -144.0 else round(clamped, 2)
        trk = session.track_by_name(tname)
        if trk is None:
            raise PtxNotFoundError(f"Track {tname!r} not found in .ptx session")
        indices = sorted({pl.clip_index for pl in trk.clips if not pl.is_compound})
        if not indices:
            if skip_empty_tracks:
                summary[trk.name] = {"target_db": summary_db, "clamped": was_clamped, "clip_count": 0}
                continue
            has_compound = any(pl.is_compound for pl in trk.clips)
            msg = (
                f"Track {trk.name!r} only contains compound clip groups (dissolve first to patch clip gain)"
                if has_compound
                else f"Track {trk.name!r} has no placed clips to patch"
            )
            raise PtxValidationError(msg)
        for ci in indices:
            if not (0 <= ci < len(session.clips)):
                raise PtxCorruptFileError(f"Clip index {ci} on track {trk.name!r} out of range")
            existing = clip_targets.get(ci)
            if existing is not None:
                prev_tracks, prev_db = existing
                if abs(prev_db - clamped) > 1e-6:
                    raise PtxValidationError(
                        f"Clip index {ci} is shared by {prev_tracks} ({prev_db} dB) and {trk.name!r} ({clamped} dB)"
                    )
                prev_tracks.append(trk.name)
            else:
                clip_targets[ci] = ([trk.name], clamped)
        summary[trk.name] = {"target_db": summary_db, "clamped": was_clamped, "clip_count": len(indices)}
    return clip_targets, summary


def patch_clip_gains_on_buffer(
    ptx_buf: PtxBuffer,
    track_clip_gains_db: Mapping[str, float | str],
    *,
    skip_empty_tracks: bool = False,
) -> dict[str, dict[str, Any]]:
    """Patch static Clip Gain (``-144.0`` to ``+36.0 dB``) in-place on a decrypted ``PtxBuffer``."""
    if not track_clip_gains_db:
        raise PtxValidationError("track_clip_gains_db must be a non-empty {track_name: db} dict")
    clip_targets, summary = _resolve_clip_gain_targets(
        ptx_buf.session, track_clip_gains_db, skip_empty_tracks=skip_empty_tracks,
    )
    if clip_targets:
        _commit_clip_gain_targets(ptx_buf, clip_targets, summary)
    return summary


def patch_clip_gains(
    ptx_raw: bytes,
    track_clip_gains_db: Mapping[str, float | str],
) -> tuple[bytes, dict[str, dict[str, Any]]]:
    """Patch static Clip Gain (``-144.0`` to ``+36.0 dB``) via ``0x2637`` curves & ``0x2628`` links."""
    return run_validated_bytes_patch(ptx_raw, lambda buf: patch_clip_gains_on_buffer(buf, track_clip_gains_db))


def patch_clip_gain_at_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    clip_start_sample: int,
    gain_db: float | str,
    *,
    allocate_if_zero: bool = False,
) -> dict[str, Any]:
    """Patch static Clip Gain on the clip placement at *clip_start_sample*, allocating a dedicated ``0x2637`` curve if needed."""
    clamped, was_clamped = _normalize_clip_gain_db(gain_db, f"Clip gain on {track_ref!r} at {clip_start_sample}")
    session = ptx_buf.session
    trk = resolve_track(ptx_buf, track_ref, expected_types=("Audio",))
    target_plcs = [c for c in trk.clips if not c.is_compound and c.start_sample == clip_start_sample]
    if not target_plcs:
        raise PtxNotFoundError(f"No clip at sample {clip_start_sample} on track {trk.name!r}")
    cidxs = sorted({p.clip_index for p in target_plcs})
    for ci in cidxs:
        if not (0 <= ci < len(session.clips)):
            raise PtxCorruptFileError(f"Clip index {ci} out of range on track {trk.name!r}")
    clip_targets: dict[int, tuple[list[str], float]] = {ci: ([trk.name], clamped) for ci in cidxs}
    summary_db = -144.0 if clamped <= -144.0 else round(clamped, 2)
    summary: dict[str, dict[str, Any]] = {
        trk.name: {"target_db": summary_db, "clamped": was_clamped, "clip_count": len(cidxs)}
    }
    _commit_clip_gain_targets(ptx_buf, clip_targets, summary, allocate_if_zero=allocate_if_zero)
    curve_indices = sorted({
        ptx_buf.session.clips[ci].clip_gain_curve_index
        for ci in cidxs
        if ci < len(ptx_buf.session.clips) and ptx_buf.session.clips[ci].clip_gain_curve_index >= 0
    })
    summary[trk.name]["curve_indices"] = curve_indices
    return summary


def patch_clip_gain_curve_at_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    clip_start_sample: int,
    points: Sequence[PtxAutomationPoint | tuple[int, float]],
    *,
    timebase: str = "Samples",
    merge: bool = False,
) -> list[dict[str, Any]]:
    """Write or merge a multi-point ``0x2637`` clip-gain curve directly onto the clip at *clip_start_sample*."""
    pts = list(points)
    if not pts and not merge:
        raise PtxValidationError("Clip gain curve requires at least one breakpoint")
    trk = resolve_track(ptx_buf, track_ref, expected_types=("Audio",))
    plcs = [c for c in trk.clips if not c.is_compound and c.start_sample == clip_start_sample]
    if not plcs:
        raise PtxNotFoundError(f"No clip at sample {clip_start_sample} on track {trk.name!r}")
    with atomic_ptx_buffer(ptx_buf):
        if merge:
            existing_cvs = sorted({
                ptx_buf.session.clips[p.clip_index].clip_gain_curve_index
                for p in plcs
                if 0 <= p.clip_index < len(ptx_buf.session.clips)
                and ptx_buf.session.clips[p.clip_index].clip_gain_curve_index >= 0
            })
            if existing_cvs:
                return [
                    patch_clip_gain_curve_on_buffer(ptx_buf, cv, pts, timebase=timebase, merge=True)
                    for cv in existing_cvs
                ]
            if not pts:
                return []
        first_db = float(_unpack_point(pts[0])[1])
        alloc = patch_clip_gain_at_on_buffer(
            ptx_buf, trk.name, clip_start_sample, first_db, allocate_if_zero=True,
        )
        first_entry: dict[str, Any] = next(iter(alloc.values()), {})
        curve_idxs: list[int] = list(first_entry.get("curve_indices", []))
        if not curve_idxs:
            raise PtxCorruptFileError(
                f"Could not allocate clip gain curve at sample {clip_start_sample} on track {trk.name!r}"
            )
        return [
            patch_clip_gain_curve_on_buffer(ptx_buf, cv, pts, timebase=timebase, merge=False)
            for cv in curve_idxs
        ]


def _locate_insert_2614_targets(
    ptx_buf: PtxBuffer, track_ref: TrackRef, slot: str | int,
) -> tuple[PtxTrack, int, list[tuple[tuple[int, ...], int]]]:
    trk = resolve_track(ptx_buf, track_ref)
    slot_idx = parse_slot_index(slot, max_slots=10)
    ancestors, s_start, s_end, tag = find_insert_slot_span(ptx_buf, trk, slot_idx)
    if tag not in (0x2616, 0x2617):
        raise PtxNotFoundError(f"Track {trk.name!r} insert slot {SEND_SLOTS[slot_idx]} is empty")
    raw_slot = bytes(ptx_buf.data[s_start:s_end])
    targets: list[tuple[tuple[int, ...], int]] = []
    skip_insert_payload = frozenset({0x2615, 0x1038})
    if tag == 0x2617:
        s16_list = find_subchunk_spans_skip(raw_slot, 0x2616, skip_tags=skip_insert_payload)
        if not s16_list:
            raise PtxCorruptFileError("Malformed 0x2617 multi-mono insert")
        for r16, b16 in s16_list:
            s14 = find_subchunk_spans_skip(b16, 0x2614, skip_tags=skip_insert_payload)
            if not s14:
                raise PtxCorruptFileError("Insert slot missing 0x2614 automation container")
            targets.append(((*ancestors, s_start, s_start + r16), s_start + r16 + s14[0][0]))
    else:
        s14 = find_subchunk_spans_skip(raw_slot, 0x2614, skip_tags=skip_insert_payload)
        if not s14:
            raise PtxCorruptFileError("Insert slot missing 0x2614 automation container")
        targets.append(((*ancestors, s_start), s_start + s14[0][0]))
    return trk, slot_idx, targets


def _decode_260b_norm_points(b_raw: bytes, discrete_steps: int | None) -> list[PtxAutomationPoint]:
    parsed = parse_control_curve(b_raw, 9, signed_int32=True)
    if parsed is None:
        return []
    out: list[PtxAutomationPoint] = []
    for pt in parsed[1]:
        if discrete_steps is not None and discrete_steps >= 2:
            norm = max(0.0, min(1.0, pt.value / float(discrete_steps - 1)))
        else:
            norm = max(0.0, min(1.0, 0.5 + (pt.value / 2_147_483_648.0)))
        out.append(PtxAutomationPoint(pt.position, norm))
    return out


def patch_plugin_automation_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    slot: str | int,
    param_id: str,
    points: Sequence[PtxAutomationPoint | tuple[int, float]],
    *,
    param_name: str | None = None,
    param_index: int = 0,
    timebase: str | None = None,
    meta4: bytes | None = None,
    discrete_steps: int | None = None,
    merge: bool = False,
) -> dict[str, Any]:
    """Create, update, or merge a plugin parameter automation lane (``0x2614`` -> ``0x260F`` -> ``0x260B``)."""
    if not points and not merge:
        raise PtxValidationError("Plugin automation lane requires at least one breakpoint")
    pts: list[PtxAutomationPoint] = [PtxAutomationPoint(*_unpack_point(p)) for p in points]
    pts.sort(key=lambda pt: pt.position)

    trk, slot_idx, targets = _locate_insert_2614_targets(ptx_buf, track_ref, slot)
    tb = timebase or trk.timebase or "Samples"
    id_needle = struct.pack("<I", len(param_id.encode("utf-8"))) + param_id.encode("utf-8")
    def_meta4, def_steps = plugin_lane_meta(param_id, param_name or param_id)
    eff_meta4 = def_meta4 if meta4 is None else meta4
    eff_steps = def_steps if discrete_steps is None else discrete_steps

    action = "added"
    point_count = len(pts)
    with atomic_ptx_buffer(ptx_buf):
        for ancestors, c14_off in reversed(targets):
            c14_sz = struct.unpack_from("<I", ptx_buf.data, c14_off + 3)[0]
            c14_raw = bytes(ptx_buf.data[c14_off : c14_off + 7 + c14_sz])
            updated = False
            for rel_f, raw_f in find_subchunk_spans(c14_raw, 0x260F):
                if raw_f.endswith(id_needle):
                    b_spans = find_subchunk_spans(raw_f, 0x260B)
                    if not b_spans:
                        raise PtxCorruptFileError(f"0x260F lane for {param_id!r} missing 0x260B")
                    f_off = c14_off + rel_f
                    b_rel, b_raw = b_spans[0]
                    eff_pts = _merge_points_by_position(_decode_260b_norm_points(b_raw, eff_steps), pts) if merge else pts
                    if not eff_pts:
                        raise PtxValidationError("Plugin automation lane requires at least one breakpoint")
                    point_count = len(eff_pts)
                    new_b = encode_plugin_auto_lane_260b(eff_pts, timebase=tb, discrete_steps=eff_steps)
                    splice_nested(ptx_buf.data, f_off + b_rel, f_off + b_rel + len(b_raw), new_b, (*ancestors, c14_off, f_off))
                    action = "updated"
                    updated = True
                    break
            if not updated:
                if not pts:
                    raise PtxValidationError("Plugin automation lane requires at least one breakpoint")
                new_entry = build_plugin_auto_entry_260f(
                    param_name or param_id, param_id, param_index, pts,
                    timebase=tb, meta4=eff_meta4, discrete_steps=eff_steps,
                )
                old_cnt = struct.unpack_from("<I", ptx_buf.data, c14_off + 9)[0]
                old_entries, end_entries = walk_sequential_zchunks(c14_raw, 13, old_cnt, expected_tag=0x260F)
                trailer = c14_raw[end_entries:]
                new_c14 = build_zchunk(
                    0x2614,
                    struct.pack("<I", old_cnt + 1) + b"".join(old_entries) + new_entry + trailer,
                    version=struct.unpack_from("<H", c14_raw, 1)[0],
                )
                splice_nested(ptx_buf.data, c14_off, c14_off + 7 + c14_sz, new_c14, ancestors)
        ptx_buf.invalidate()
    return {"track": trk.name, "slot": SEND_SLOTS[slot_idx], "param_id": param_id, "points": point_count, "action": action}


def patch_plugin_automation(
    ptx_raw: bytes,
    track_ref: TrackRef,
    slot: str | int,
    param_id: str,
    points: Sequence[PtxAutomationPoint | tuple[int, float]],
    *,
    param_name: str | None = None,
    param_index: int = 0,
    timebase: str | None = None,
    meta4: bytes | None = None,
    discrete_steps: int | None = None,
    merge: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Create, update, or merge a plugin parameter automation lane on an insert slot."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_plugin_automation_on_buffer(
            buf, track_ref, slot, param_id, points,
            param_name=param_name, param_index=param_index, timebase=timebase,
            meta4=meta4, discrete_steps=discrete_steps, merge=merge,
        ),
    )
