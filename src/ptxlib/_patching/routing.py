"""Validated Pro Tools ``.ptx`` routing patchers (busses, bus rename, track I/O, clear inputs, sends, user delay).

Portions derived from knobmob/ptx-session-kit (MIT), Copyright (c) 2026 John Forward / knobmob prod.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import struct
from typing import Any

from .document import (
    UNSET as _UNSET,
    PtxBuffer,
    atomic_ptx_buffer,
    find_audio_strip_container,
    iter_mixer_strips,
    locate_261b_delay_offset,
    locate_261b_input_slot,
    resolve_strip_audio_container,
    resolve_track,
    run_validated_bytes_patch,
    splice_nested,
)
from .._core.codec import (
    build_zchunk,
    encode_lp_str,
    find_subchunk_spans,
    find_subchunk_spans_skip,
    find_zchunk_offset,
    normalize_ptx_uuid16,
    read_lp_str,
    shift_index_0002,
    shift_index_0002_multi,
)
from .._core.models import (
    SEND_SLOTS,
    PtxBusRequest,
    PtxCorruptFileError,
    PtxNotFoundError,
    PtxSendPatch,
    PtxSendRequest,
    PtxSignalPath,
    PtxTrack,
    PtxValidationError,
    TrackRef,
)
from .._core.units import parse_slot_index
from .._writing.blueprints import (
    OutputBusSpec,
    build_empty_send_260d,
    build_output_bus_260e,
    build_output_mirror_4856,
    build_populated_send_260d,
    build_signal_path_2602,
    resolve_track_format_codes,
)
from .._writing.primitives import generate_ptx_uuid



def _resolve_signal_path(ptx_buf: PtxBuffer, name_or_uuid: str) -> PtxSignalPath:
    sess = ptx_buf.session
    sp = sess.signal_path_by_name(name_or_uuid)
    if sp is not None:
        return sp
    low = name_or_uuid.strip().lower().replace("-", "").strip("{}")
    for cand in sess.signal_paths:
        if cand.uuid_hex.lower() == low:
            return cand
    raise PtxNotFoundError(f"Signal path {name_or_uuid!r} not found in .ptx session")


def _to_output_bus_spec(ptx_buf: PtxBuffer, sp: PtxSignalPath) -> OutputBusSpec:
    paths_2603 = [p for p in ptx_buf.session.signal_paths if p.source_chunk == "0x2603"]
    ptsl_idx = next((i for i, p in enumerate(paths_2603) if p.uuid_hex == sp.uuid_hex), sp.index)
    parent_u16 = normalize_ptx_uuid16(sp.parent_uuid_hex) if sp.parent_uuid_hex and len(sp.parent_uuid_hex) == 32 else None
    return OutputBusSpec(
        ptsl_index=ptsl_idx,
        uuid16=normalize_ptx_uuid16(sp.uuid_hex),
        name=sp.name,
        channel_count=sp.channel_count,
        parent_uuid16=parent_u16,
    )


def _stem_code_for_channels(channels: int) -> int:
    if channels <= 1:
        return 0
    if channels == 2:
        return 1
    return {3: 2, 4: 4, 5: 6, 6: 7, 7: 11, 8: 12, 10: 15, 12: 16}.get(channels, 1)


def patch_add_buses_on_buffer(
    ptx_buf: PtxBuffer,
    buses: Sequence[PtxBusRequest],
) -> list[dict[str, Any]]:
    """Append one or more internal Pro Tools busses (plus optional L/R subpaths) into ``0x2603``."""
    if not buses:
        raise PtxValidationError("buses must be a non-empty sequence of PtxBusRequest")
    sess = ptx_buf.session
    c2603 = sess.chunk_map.get(0x2603)
    if c2603 is None or c2603.offset + 13 > len(ptx_buf.data):
        raise PtxCorruptFileError("Missing or truncated 0x2603 signal-paths chunk")

    existing_names = {p.name for p in sess.signal_paths if p.source_chunk == "0x2603"}
    max_ch = max((max(p.bus_channels, default=0) for p in sess.signal_paths if p.source_chunk == "0x2603"), default=3)
    ch_cursor = max(4, max_ch + 1)
    old_cnt = struct.unpack_from("<I", ptx_buf.data, c2603.offset + 9)[0]
    new_chunks: list[bytes] = []
    added: list[dict[str, Any]] = []
    running_idx = old_cnt

    for req in buses:
        if not req.name.strip():
            raise PtxValidationError("Bus name cannot be empty")
        if req.name in existing_names:
            raise PtxValidationError(f"Signal path {req.name!r} already exists in 0x2603")
        _lw, _mw, _ew, nch = resolve_track_format_codes(None, req.track_format)
        bus_u16 = normalize_ptx_uuid16(req.uuid_hex) if req.uuid_hex else generate_ptx_uuid()
        ch_list = list(range(ch_cursor, ch_cursor + nch))
        new_chunks.append(build_signal_path_2602(req.name, bus_u16, ch_list, track_format=req.track_format))
        parent_io = running_idx + 1
        running_idx += 1
        existing_names.add(req.name)
        sub_names: list[str] = []
        if req.create_subpaths and nch == 2:
            for suffix, ch_num in (("L", ch_list[0]), ("R", ch_list[1])):
                sub_name = f"{req.name}.{suffix}"
                if sub_name in existing_names:
                    raise PtxValidationError(f"Signal path subpath {sub_name!r} already exists in 0x2603")
                new_chunks.append(
                    build_signal_path_2602(
                        sub_name, generate_ptx_uuid(), [ch_num],
                        track_format="Mono", parent_io_index=parent_io, parent_uuid16=bus_u16,
                    )
                )
                existing_names.add(sub_name)
                sub_names.append(sub_name)
                running_idx += 1
        ch_cursor += nch
        added.append({"name": req.name, "format": req.track_format, "channels": ch_list, "subpaths": sub_names})

    insert_pos = c2603.offset + 7 + c2603.size
    payload = b"".join(new_chunks)
    with atomic_ptx_buffer(ptx_buf):
        struct.pack_into("<I", ptx_buf.data, c2603.offset + 9, old_cnt + len(new_chunks))
        splice_nested(ptx_buf.data, insert_pos, insert_pos, payload, (c2603.offset,))
        ptx_buf.invalidate()
    return added


def patch_add_buses(ptx_raw: bytes, buses: Sequence[PtxBusRequest]) -> tuple[bytes, list[dict[str, Any]]]:
    """Append internal busses into ``0x2603`` and return ``(patched_bytes, summary)``."""
    return run_validated_bytes_patch(ptx_raw, lambda buf: patch_add_buses_on_buffer(buf, buses))


def _replace_lp_str_in_local(
    buf: bytearray,
    chunk_off: int,
    old_lp: bytes,
    new_lp: bytes,
    ancestors: tuple[int, ...],
) -> int:
    sz = struct.unpack_from("<I", buf, chunk_off + 3)[0]
    tag = struct.unpack_from("<H", buf, chunk_off + 7)[0]
    chunk_end = chunk_off + 7 + sz
    if tag == 0x2602:
        if chunk_off + 11 + len(old_lp) <= chunk_end and bytes(buf[chunk_off + 11 : chunk_off + 11 + len(old_lp)]) == old_lp:
            splice_nested(buf, chunk_off + 11, chunk_off + 11 + len(old_lp), new_lp, ancestors, shift_index=False, atomic=False)
            return 1
        return 0
    count = 0
    search_end = chunk_end
    while True:
        pos = buf.rfind(old_lp, chunk_off + 9, search_end)
        if pos == -1:
            break
        splice_nested(buf, pos, pos + len(old_lp), new_lp, ancestors, shift_index=False, atomic=False)
        count += 1
        search_end = pos
    return count


def _rename_bus_pairs_in_strip_local(
    strip_bytes: bytes,
    strip_tag: int,
    encoded_pairs: Sequence[tuple[str, str, bytes, bytes]],
) -> tuple[bytes, int]:
    resolved = resolve_strip_audio_container(strip_bytes, strip_tag, 0, 0)
    if resolved is None:
        return strip_bytes, 0
    _anc, b_off, _b_raw = resolved
    base_anc = (0, b_off) if b_off != 0 else (0,)
    work = bytearray(strip_bytes)
    hits = 0
    for old_name, _new_name, old_lp, new_lp in encoded_pairs:
        if old_lp not in work:
            continue
        b_cur = bytes(work[b_off : b_off + 7 + struct.unpack_from("<I", work, b_off + 3)[0]])
        for rel48, raw48 in reversed(find_subchunk_spans_skip(b_cur, 0x4856)):
            for rel_e, _ in reversed(find_subchunk_spans(raw48, 0x260E)):
                e_off = b_off + rel48 + rel_e
                hits += _replace_lp_str_in_local(work, e_off, old_lp, new_lp, (*base_anc, b_off + rel48, e_off))
        b_cur = bytes(work[b_off : b_off + 7 + struct.unpack_from("<I", work, b_off + 3)[0]])
        in_loc = locate_261b_input_slot(b_cur)
        if in_loc is not None:
            in_name_rel, _ = in_loc
            cur_nm, _ = read_lp_str(b_cur, in_name_rel, max_len=256)
            if cur_nm == old_name:
                splice_nested(
                    work, b_off + in_name_rel, b_off + in_name_rel + len(old_lp), new_lp,
                    base_anc, shift_index=False, atomic=False,
                )
                hits += 1
        b_cur = bytes(work[b_off : b_off + 7 + struct.unpack_from("<I", work, b_off + 3)[0]])
        for rel_d, raw_d in reversed(find_subchunk_spans_skip(b_cur, 0x260D)):
            for rel_e, _ in reversed(find_subchunk_spans(raw_d, 0x260E)):
                e_off = b_off + rel_d + rel_e
                hits += _replace_lp_str_in_local(work, e_off, old_lp, new_lp, (*base_anc, b_off + rel_d, e_off))
        b_cur = bytes(work[b_off : b_off + 7 + struct.unpack_from("<I", work, b_off + 3)[0]])
        for rel_r, raw_r in reversed(find_subchunk_spans_skip(b_cur, 0x2627)):
            r_off = b_off + rel_r
            hits += _rename_bus_in_insert_rack_local(work, (*base_anc, r_off), r_off, raw_r, old_lp, new_lp)
    return (bytes(work) if hits else strip_bytes), hits


def _rename_bus_in_insert_rack_local(
    buf: bytearray, rack_anc: tuple[int, ...], r_off: int, raw_r: bytes, old_lp: bytes, new_lp: bytes,
) -> int:
    slots: list[tuple[int, int, bytes]] = []
    pos = 11 if (len(raw_r) > 11 and raw_r[11] == 0x5A) else 9
    while pos + 9 <= len(raw_r) and raw_r[pos] == 0x5A:
        csz = struct.unpack_from("<I", raw_r, pos + 3)[0]
        tag = struct.unpack_from("<H", raw_r, pos + 7)[0]
        end = pos + 7 + csz
        if csz < 2 or end > len(raw_r):
            break
        if tag in (0x2616, 0x2617):
            slots.append((pos, tag, raw_r[pos:end]))
        pos = end
    hits = 0
    skip_1038 = frozenset({0x1038})
    for rel_s, tag_s, raw_s in reversed(slots):
        s_off = r_off + rel_s
        inner = find_subchunk_spans_skip(raw_s, 0x2616, skip_tags=skip_1038) if tag_s == 0x2617 else [(0, raw_s)]
        for rel_16, raw_16 in reversed(inner):
            off_16 = s_off + rel_16
            anc_16 = (*rack_anc, s_off, off_16) if tag_s == 0x2617 else (*rack_anc, off_16)
            for rel_15, raw_15 in reversed(find_subchunk_spans_skip(raw_16, 0x2615, skip_tags=skip_1038)):
                off_15 = off_16 + rel_15
                for rel_13, raw_13 in reversed(find_subchunk_spans_skip(raw_15, 0x2613, skip_tags=skip_1038)):
                    off_13 = off_15 + rel_13
                    for rel_e, _ in reversed(find_subchunk_spans_skip(raw_13, 0x260E, skip_tags=skip_1038)):
                        e_off = off_13 + rel_e
                        hits += _replace_lp_str_in_local(buf, e_off, old_lp, new_lp, (*anc_16, off_15, off_13, e_off))
    return hits


def _rename_bus_in_2624_once(
    ptx_buf: PtxBuffer, encoded_pairs: Sequence[tuple[str, str, bytes, bytes]],
) -> int:
    c2624 = ptx_buf.session.chunk_map.get(0x2624)
    if c2624 is None:
        return 0
    c24_end = c2624.offset + 7 + c2624.size
    strips = list(iter_mixer_strips(ptx_buf.data, c2624.offset))
    rebuilt_strips: list[bytes] = []
    strip_shifts: list[tuple[int, int]] = []
    last_end = c2624.offset + 13
    c24_hits = 0
    for span in strips:
        raw_strip = bytes(ptx_buf.data[span.offset : span.end])
        new_strip, sh = _rename_bus_pairs_in_strip_local(raw_strip, span.tag, encoded_pairs)
        rebuilt_strips.append(new_strip)
        if sh:
            c24_hits += sh
            delta = len(new_strip) - len(raw_strip)
            if delta != 0:
                strip_shifts.append((span.end, delta))
        last_end = span.end
    if not c24_hits:
        return 0
    ver24 = struct.unpack_from("<H", ptx_buf.data, c2624.offset + 1)[0]
    tcnt = struct.unpack_from("<I", ptx_buf.data, c2624.offset + 9)[0]
    tail24 = bytes(ptx_buf.data[last_end:c24_end])
    new_2624 = build_zchunk(0x2624, struct.pack("<I", tcnt) + b"".join(rebuilt_strips) + tail24, version=ver24)
    ptx_buf.data[c2624.offset : c24_end] = new_2624
    if strip_shifts:
        shift_index_0002_multi(ptx_buf.data, strip_shifts)
    ptx_buf.invalidate()
    return c24_hits


def patch_rename_bus_on_buffer(ptx_buf: PtxBuffer, old_name: str, new_name: str) -> dict[str, Any]:
    """Atomically rename a bus (and its ``<old_name>.<ch>`` mono subpaths) across ``0x2603`` and tracks."""
    if not old_name.strip() or not new_name.strip():
        raise PtxValidationError("Both old_name and new_name must be non-empty")
    target = _resolve_signal_path(ptx_buf, old_name)
    src_name = target.name
    if src_name == new_name:
        return {"old_name": src_name, "new_name": new_name, "occurrences": 0}
    pairs: list[tuple[str, str]] = [(src_name, new_name)]
    seen_sub: set[str] = {src_name}
    prefix = f"{src_name}."
    for sp in ptx_buf.session.signal_paths:
        if sp.source_chunk == "0x2603" and sp.kind == target.kind and sp.name.startswith(prefix) and sp.name not in seen_sub:
            seen_sub.add(sp.name)
            pairs.append((sp.name, f"{new_name}{sp.name[len(src_name):]}"))
    for _src, dst in pairs:
        if ptx_buf.session.signal_path_by_name(dst) is not None:
            raise PtxValidationError(f"Signal path {dst!r} already exists")
    encoded_pairs = [(s, d, encode_lp_str(s), encode_lp_str(d)) for s, d in pairs]

    hits = 0
    with atomic_ptx_buffer(ptx_buf):
        hits += _rename_bus_in_2624_once(ptx_buf, encoded_pairs)
        c2603 = ptx_buf.session.chunk_map.get(0x2603)
        if c2603 is not None:
            c03_end = c2603.offset + 7 + c2603.size
            work_03 = bytearray(ptx_buf.data[c2603.offset : c03_end])
            c03_hits = 0
            for _s, _d, old_lp, new_lp in encoded_pairs:
                for rel, _ in reversed(find_subchunk_spans(bytes(work_03), 0x2602)):
                    c03_hits += _replace_lp_str_in_local(work_03, rel, old_lp, new_lp, (0, rel))
            if c03_hits:
                new_2603 = bytes(work_03)
                delta03 = len(new_2603) - (c03_end - c2603.offset)
                ptx_buf.data[c2603.offset : c03_end] = new_2603
                if delta03 != 0:
                    shift_index_0002(ptx_buf.data, c03_end, delta03)
                hits += c03_hits
        ptx_buf.invalidate()
    return {"old_name": src_name, "new_name": new_name, "occurrences": hits, "renamed_subpaths": [dst for _, dst in pairs[1:]]}


def patch_rename_bus(ptx_raw: bytes, old_name: str, new_name: str) -> tuple[bytes, dict[str, Any]]:
    """Rename a bus across ``0x2603`` and all track references."""
    return run_validated_bytes_patch(ptx_raw, lambda buf: patch_rename_bus_on_buffer(buf, old_name, new_name))


def patch_track_user_delay_on_buffer(
    ptx_buf: PtxBuffer,
    track_delays_samples: Mapping[str, int],
) -> dict[str, int]:
    """Atomically patch signed ``i32`` user delay compensation in samples on one or more tracks."""
    if not track_delays_samples:
        raise PtxValidationError("track_delays_samples must be non-empty")
    planned: list[tuple[str, int, int]] = []
    for ref, delay in track_delays_samples.items():
        if isinstance(delay, bool) or not isinstance(delay, int) or not (-0x8000_0000 <= delay <= 0x7FFF_FFFF):
            raise PtxValidationError(f"User delay for {ref!r} out of i32 range: {delay!r}")
        trk = resolve_track(ptx_buf, ref)
        _anc, cont_off, cont_raw, _tag = find_audio_strip_container(ptx_buf, trk)
        d_rel = locate_261b_delay_offset(cont_raw)
        if d_rel is None:
            raise PtxValidationError(f"Track {trk.name!r} ({trk.track_type}) has no writable user_delay slot")
        planned.append((trk.name, cont_off + d_rel, delay))
    results: dict[str, int] = {}
    with atomic_ptx_buffer(ptx_buf):
        for name, abs_off, val in planned:
            struct.pack_into("<i", ptx_buf.data, abs_off, val)
            results[name] = val
        ptx_buf.invalidate()
    return results


def patch_track_user_delay(
    ptx_raw: bytes, track_delays_samples: Mapping[str, int],
) -> tuple[bytes, dict[str, int]]:
    """Patch signed ``i32`` track user delay in samples."""
    return run_validated_bytes_patch(ptx_raw, lambda buf: patch_track_user_delay_on_buffer(buf, track_delays_samples))


def patch_track_io_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    *,
    input_bus: str | None = _UNSET,
    output_bus: str | None = _UNSET,
    additional_outputs: Sequence[str] | None = _UNSET,
) -> dict[str, Any]:
    """Assign or clear track Input bus and/or Main Output bus(es) (including multi-output)."""
    trk = resolve_track(ptx_buf, track_ref)
    cont_anc, cont_off, cont_raw, strip_tag = find_audio_strip_container(ptx_buf, trk)
    # Pre-resolve and validate all buses before mutating buffer
    out_specs: list[OutputBusSpec] | None = None
    if output_bus is not _UNSET or additional_outputs is not _UNSET:
        out_specs = _resolve_output_specs_for_patch(ptx_buf, trk, output_bus, additional_outputs)
    in_spec: OutputBusSpec | None = None
    do_input = input_bus is not _UNSET
    if do_input:
        if strip_tag == 0x2621 or locate_261b_input_slot(cont_raw) is None:
            raise PtxValidationError(f"Track {trk.name!r} ({trk.track_type}) does not support audio input bus routing")
        in_spec = _to_output_bus_spec(ptx_buf, _resolve_signal_path(ptx_buf, input_bus)) if input_bus else None

    summary: dict[str, Any] = {"track": trk.name}
    with atomic_ptx_buffer(ptx_buf):
        if out_specs is not None:
            _apply_track_outputs(ptx_buf.data, cont_anc, cont_off, out_specs)
            summary["outputs"] = [sp.name for sp in out_specs]
        if do_input:
            _apply_track_input(ptx_buf.data, cont_anc, cont_off, in_spec)
            summary["input"] = in_spec.name if in_spec else None
        ptx_buf.invalidate()
    return summary


def _resolve_output_specs_for_patch(
    ptx_buf: PtxBuffer,
    trk: PtxTrack,
    output_bus: str | None,
    additional_outputs: Sequence[str] | None,
) -> list[OutputBusSpec]:
    names: list[str] = []
    if output_bus is _UNSET:
        if trk.main_output and trk.main_output.name:
            names.append(trk.main_output.name)
    elif output_bus is not None:
        names.append(output_bus)
    if additional_outputs is _UNSET:
        names.extend(ref.name for ref in trk.additional_outputs if ref.name)
    elif additional_outputs is not None:
        names.extend(additional_outputs)
    return [_to_output_bus_spec(ptx_buf, _resolve_signal_path(ptx_buf, nm)) for nm in names]


def _apply_track_outputs(
    buf: bytearray, base_anc: tuple[int, ...], b_off: int, out_specs: Sequence[OutputBusSpec],
) -> None:
    out_chunks = [
        build_output_bus_260e(
            sp.ptsl_index, sp.uuid16, sp.name,
            parent_uuid16=sp.parent_uuid16, stem_code=_stem_code_for_channels(sp.channel_count),
        )
        for sp in out_specs
    ]
    # 1) Update 0x4856 mirror (higher offset first)
    b_raw = bytes(buf[b_off : b_off + 7 + struct.unpack_from("<I", buf, b_off + 3)[0]])
    s4856 = find_subchunk_spans(b_raw, 0x4856)
    if s4856:
        r48, raw48 = s4856[-1]
        splice_nested(buf, b_off + r48, b_off + r48 + len(raw48), build_output_mirror_4856(out_chunks), base_anc)
    # 2) Update main 0x260D output list
    b_raw = bytes(buf[b_off : b_off + 7 + struct.unpack_from("<I", buf, b_off + 3)[0]])
    d_spans = find_subchunk_spans(b_raw, 0x260D)
    if not d_spans:
        raise PtxCorruptFileError("Missing main 0x260D strip inside audio mixer container")
    d0_off = b_off + d_spans[0][0]
    d0 = d_spans[0][1]
    s1029 = find_subchunk_spans(d0, 0x1029)
    if not s1029:
        raise PtxCorruptFileError("Missing 0x1029 inside main 0x260D")
    out_start = s1029[0][0] + len(s1029[0][1])
    if out_start + 2 > len(d0):
        raise PtxCorruptFileError("Truncated 0x260E output count inside main 0x260D")
    old_out_cnt = struct.unpack_from("<H", d0, out_start)[0]
    cur = out_start + 2
    for _ in range(old_out_cnt):
        if cur + 9 > len(d0) or d0[cur] != 0x5A:
            raise PtxCorruptFileError("Malformed 0x260E list inside main 0x260D")
        csz = struct.unpack_from("<I", d0, cur + 3)[0]
        if csz < 2 or cur + 7 + csz > len(d0):
            raise PtxCorruptFileError("Truncated 0x260E entry inside main 0x260D")
        cur += 7 + csz
    repl = struct.pack("<H", len(out_chunks)) + b"".join(out_chunks)
    splice_nested(buf, d0_off + out_start, d0_off + cur, repl, (*base_anc, d0_off))


def _apply_track_input(
    buf: bytearray, base_anc: tuple[int, ...], b_off: int, in_spec: OutputBusSpec | None,
) -> None:
    b_raw = bytes(buf[b_off : b_off + 7 + struct.unpack_from("<I", buf, b_off + 3)[0]])
    loc = locate_261b_input_slot(b_raw)
    if loc is None:
        raise PtxCorruptFileError("Could not locate 0x261B input bus slot")
    name_rel, slot_end = loc
    if in_spec is not None:
        slot_bytes = encode_lp_str(in_spec.name) + in_spec.uuid16 + bytes([0, 2])
        raw_idx = (in_spec.ptsl_index + 1) & 0xFFFF
    else:
        slot_bytes = encode_lp_str("") + (b"\x00" * 16) + bytes([0, 0])
        raw_idx = 0xFFFF
    splice_nested(buf, b_off + name_rel, b_off + slot_end, slot_bytes, base_anc)
    b_raw2 = bytes(buf[b_off : b_off + 7 + struct.unpack_from("<I", buf, b_off + 3)[0]])
    p27 = find_zchunk_offset(b_raw2, 0x2627, 9)
    if p27 >= 3:
        struct.pack_into("<H", buf, b_off + p27 - 3, raw_idx)


def patch_track_io(
    ptx_raw: bytes,
    track_ref: TrackRef,
    *,
    input_bus: str | None = _UNSET,
    output_bus: str | None = _UNSET,
    additional_outputs: Sequence[str] | None = _UNSET,
) -> tuple[bytes, dict[str, Any]]:
    """Assign or clear track Input and/or Main Output bus(es)."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_track_io_on_buffer(
            buf, track_ref, input_bus=input_bus, output_bus=output_bus, additional_outputs=additional_outputs,
        ),
    )


def patch_track_sends_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    slot: str | int,
    spec: PtxSendRequest | PtxSendPatch | None,
    *,
    overwrite_automation: bool = False,
) -> dict[str, Any]:
    """Create, update, or remove a mixer Send on Slot ``A..J`` of *track_ref*."""
    trk = resolve_track(ptx_buf, track_ref)
    slot_idx = parse_slot_index(slot, max_slots=10)
    cont_anc, cont_off, cont_raw, _tag = find_audio_strip_container(ptx_buf, trk)
    d_spans = find_subchunk_spans(cont_raw, 0x260D)
    if len(d_spans) <= slot_idx + 1:
        raise PtxValidationError(f"Track {trk.name!r} does not have send slot {SEND_SLOTS[slot_idx]}")
    send_rel, send_raw = d_spans[slot_idx + 1]
    is_stereo_track = trk.channel_count >= 2

    existing = trk.send_by_slot(slot_idx)
    if not overwrite_automation and existing is not None:
        for lane in (existing.volume_automation, existing.mute_automation, existing.pan_left_automation, existing.pan_right_automation):
            if lane is not None and lane.is_automated:
                raise PtxValidationError(
                    f"Track {trk.name!r} send {SEND_SLOTS[slot_idx]} has multi-point {lane.parameter} automation; "
                    "pass overwrite_automation=True to replace"
                )

    if spec is None:
        repl = build_empty_send_260d(is_stereo=is_stereo_track)
        splice_nested(ptx_buf.data, cont_off + send_rel, cont_off + send_rel + len(send_raw), repl, cont_anc)
        ptx_buf.invalidate()
        return {"track": trk.name, "slot": SEND_SLOTS[slot_idx], "action": "cleared"}

    if isinstance(spec, PtxSendRequest):
        bus_name, level_db, is_pre = spec.bus_name, spec.level_db, spec.is_pre_fader
        is_muted, is_active = spec.is_muted, not spec.is_inactive
        pan_l, pan_r = spec.pan_left, spec.pan_right
    else:
        bus_name = spec.bus_name if spec.bus_name is not None else (existing.destination.name if existing else "")
        if not bus_name:
            raise PtxValidationError(f"Send slot {SEND_SLOTS[slot_idx]} on {trk.name!r} is empty; specify bus_name")
        level_db = spec.level_db if spec.level_db is not None else (existing.volume_db if existing and existing.volume_db is not None else 0.0)
        is_pre = spec.is_pre_fader if spec.is_pre_fader is not None else (existing.is_pre_fader if existing else False)
        is_muted = spec.is_muted if spec.is_muted is not None else (existing.is_muted if existing else False)
        is_active = (not spec.is_inactive) if spec.is_inactive is not None else (existing.is_active if existing else True)
        pan_l = spec.pan_left if spec.pan_left is not None else (existing.pan_left if existing else None)
        pan_r = spec.pan_right if spec.pan_right is not None else (existing.pan_right if existing else None)

    bus_spec = _to_output_bus_spec(ptx_buf, _resolve_signal_path(ptx_buf, bus_name))
    repl = build_populated_send_260d(
        bus_spec, is_stereo_track=is_stereo_track, level_db=level_db,
        is_pre_fader=is_pre, is_muted=is_muted, is_active=is_active,
        pan_left=pan_l, pan_right=pan_r, timebase=trk.timebase,
    )
    splice_nested(ptx_buf.data, cont_off + send_rel, cont_off + send_rel + len(send_raw), repl, cont_anc)
    ptx_buf.invalidate()
    return {"track": trk.name, "slot": SEND_SLOTS[slot_idx], "bus": bus_spec.name, "level_db": level_db, "pre_fader": is_pre}


def patch_track_sends(
    ptx_raw: bytes,
    track_ref: TrackRef,
    slot: str | int,
    spec: PtxSendRequest | PtxSendPatch | None,
    *,
    overwrite_automation: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Create, update, or clear a mixer send slot."""
    return run_validated_bytes_patch(
        ptx_raw, lambda buf: patch_track_sends_on_buffer(buf, track_ref, slot, spec, overwrite_automation=overwrite_automation),
    )


def patch_clear_track_inputs_on_buffer(
    ptx_buf: PtxBuffer,
    track_names: Sequence[str] | set[str],
    *,
    audio_only: bool = True,
) -> dict[str, dict[str, Any]]:
    """Clear the assigned input path (to ``No Input``) in-place on a decrypted ``PtxBuffer``."""
    if not track_names:
        return {}
    session = ptx_buf.session
    targets: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for name in track_names:
        trk = session.track_by_name(name)
        if trk is None or not trk.uuid_hex or trk.name in seen:
            continue
        if audio_only and trk.track_type != "Audio":
            continue
        if not audio_only and trk.track_type not in ("Audio", "Aux", "RoutingFolder"):
            continue
        seen.add(trk.name)
        prev = trk.input_path.name if trk.input_path and trk.input_path.name else None
        targets.append((trk.name, prev))
    if not targets:
        return {}
    changes: dict[str, dict[str, Any]] = {}
    with atomic_ptx_buffer(ptx_buf):
        for tname, prev_name in targets:
            if prev_name is None:
                changes[tname] = {"previous_input": None, "cleared": False}
                continue
            patch_track_io_on_buffer(ptx_buf, tname, input_bus=None)
            changes[tname] = {"previous_input": prev_name, "cleared": True}
    return changes


def patch_clear_track_inputs(
    ptx_raw: bytes,
    track_names: list[str] | set[str],
    *,
    audio_only: bool = True,
) -> tuple[bytes, dict[str, dict[str, Any]]]:
    """Clear the assigned input path (to ``No Input``) on the named tracks in ``0x2624``."""
    if not track_names:
        return ptx_raw, {}
    patched, changes = run_validated_bytes_patch(
        ptx_raw, lambda buf: patch_clear_track_inputs_on_buffer(buf, track_names, audio_only=audio_only),
    )
    return (patched, changes) if any(c.get("cleared") for c in changes.values()) else (ptx_raw, changes)
