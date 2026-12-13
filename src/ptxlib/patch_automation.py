"""Validated Pro Tools ``.ptx`` multi-point automation patchers (track, send, clip gain, and plugin lanes).

Portions derived from knobmob/ptx-session-kit (MIT), Copyright (c) 2026 John Forward / knobmob prod.
"""

from __future__ import annotations

from collections.abc import Sequence
import math
import struct
from typing import Any

from ._document import (
    PtxBuffer,
    atomic_ptx_buffer,
    find_audio_strip_container,
    find_insert_slot_span,
    find_track_strip_span,
    resolve_track,
    run_validated_bytes_patch,
    splice_nested,
    write_1029_state_field,
)
from .codec import find_subchunk_spans, find_zchunk_offset, parse_control_curve, splice_top_chunk
from .models import (
    SEND_SLOTS,
    PtxAutomationPoint,
    PtxCorruptFileError,
    PtxNotFoundError,
    PtxTrack,
    PtxValidationError,
    TrackRef,
)
from .stock_plugins import plugin_lane_meta
from .units import parse_slot_index
from .writer_primitives import (
    build_plugin_auto_entry_260f,
    build_zchunk,
    encode_auto_curve_260a,
    encode_control_curve,
    encode_plugin_auto_lane_260b,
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


def _merge_260a_if_requested(a_raw: bytes, raw_points: list[PtxAutomationPoint], merge: bool) -> list[PtxAutomationPoint]:
    if not merge:
        return raw_points
    parsed = parse_control_curve(a_raw, 9)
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
        final_pts = _merge_260a_if_requested(a_raw, raw_points, merge)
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
        final_pts = _merge_260a_if_requested(a_raw, raw_points, merge)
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
            final_pts = _merge_260a_if_requested(a_raw, raw_pts, merge)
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
    if tag == 0x2617:
        s16_list = find_subchunk_spans(raw_slot, 0x2616)
        if not s16_list:
            raise PtxCorruptFileError("Malformed 0x2617 multi-mono insert")
        for r16, b16 in s16_list:
            s14 = find_subchunk_spans(b16, 0x2614)
            if not s14:
                raise PtxCorruptFileError("Insert slot missing 0x2614 automation container")
            targets.append(((*ancestors, s_start, s_start + r16), s_start + r16 + s14[0][0]))
    else:
        s14 = find_subchunk_spans(raw_slot, 0x2614)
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
                new_c14 = build_zchunk(
                    0x2614,
                    struct.pack("<I", old_cnt + 1) + c14_raw[13:] + new_entry,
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
