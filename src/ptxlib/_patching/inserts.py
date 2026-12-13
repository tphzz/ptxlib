"""Validated Pro Tools ``.ptx`` insert slot patchers (all 17 stock Avid plugins, arbitrary AAX plugins,
``.tfx`` presets, multi-mono ``0x2617``, sidechain bus, bypass/active toggle, and in-place parameter edit).

Portions derived from knobmob/ptx-session-kit (MIT), Copyright (c) 2026 John Forward / knobmob prod.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from pathlib import Path
import struct
from typing import Any

from .document import (
    PtxBuffer,
    atomic_ptx_buffer,
    find_insert_slot_span,
    resolve_track,
    run_validated_bytes_patch,
    splice_nested,
)
from .._core.aax_catalog import AaxPluginCatalog, AaxPluginVariant
from .._core.codec import (
    check_chunk_version_write,
    find_subchunk_spans,
    find_subchunk_spans_skip,
    is_unsafe_local_path,
    iter_top_chunks,
    normalize_ptx_uuid16,
    resize_zchunk_ancestors,
)
from .._core.models import (
    SEND_SLOTS,
    PtxCorruptFileError,
    PtxInsertRequest,
    PtxNotFoundError,
    PtxTrack,
    PtxValidationError,
    TrackRef,
)
from .._core.stock_plugins import (
    StockPluginSpec,
    build_stock_plugin_1017,
    build_stock_plugin_1038,
    lookup_stock_plugin,
    resolve_elck_param_key,
)
from .._core.tfx_presets import AaxPresetLibrary, TfxPreset, read_tfx_preset
from .._core.units import parse_slot_index
from .._writing.blueprints import build_output_bus_260e
from .._writing.plugins import (
    build_aax_insert_2616,
    build_plugin_registry_entry_1017,
    register_1017_in_buffer,
)
from .._writing.primitives import build_zchunk


def _resolve_plugin_and_state(
    req: PtxInsertRequest,
    trk: PtxTrack,
    *,
    catalog: AaxPluginCatalog | None,
    preset_library: AaxPresetLibrary | None,
) -> tuple[str, str, str, str, str, bytes, bytes | None]:
    use_st = trk.channel_count >= 2 and not req.multi_mono
    if isinstance(req.plugin, AaxPluginVariant):
        var = req.plugin
        entry_1017 = build_plugin_registry_entry_1017(
            var.pi_name, var.manufacturer_id_num, var.product_id_num, var.plugin_id_num, var.effect_id,
            num_inputs=var.num_inputs, num_outputs=var.num_outputs,
            stem_in=var.stem_format_input, stem_out=var.stem_format_output,
            plugin_type=var.plugin_type, is_stock_avid=(var.manufacturer_id == "Digi"),
        )
        state = _resolve_preset_1038(req.preset, var, preset_library)
        return var.pi_name, var.manufacturer_id, var.product_id, var.plugin_id, var.effect_id, entry_1017, state

    stock = req.plugin if isinstance(req.plugin, StockPluginSpec) else lookup_stock_plugin(str(req.plugin))
    if stock is not None:
        c17 = (stock.stereo17 if use_st else stock.mono17).decode("latin1")
        state = (
            build_stock_plugin_1038(stock, use_stereo=use_st, params=req.params)
            if req.preset is None
            else _resolve_stock_preset_1038(req.preset, stock, use_stereo=use_st, library=preset_library)
        )
        return (
            stock.name, stock.mfr.decode("latin1"), stock.prod.decode("latin1"), c17, stock.bundle_id,
            build_stock_plugin_1017(stock, use_stereo=use_st), state,
        )
    query = str(req.plugin)
    cat = catalog if catalog is not None else AaxPluginCatalog.discover()
    found_var = cat.find(query, channels=1 if not use_st else trk.channel_count) or cat.find(query)
    if found_var is None:
        raise PtxNotFoundError(f"AAX plugin {query!r} not found in stock registry or local AAXPlugInCache")
    entry_1017 = build_plugin_registry_entry_1017(
        found_var.pi_name, found_var.manufacturer_id_num, found_var.product_id_num, found_var.plugin_id_num, found_var.effect_id,
        num_inputs=found_var.num_inputs, num_outputs=found_var.num_outputs,
        stem_in=found_var.stem_format_input, stem_out=found_var.stem_format_output,
        plugin_type=found_var.plugin_type, is_stock_avid=(found_var.manufacturer_id == "Digi"),
    )
    state = _resolve_preset_1038(req.preset, found_var, preset_library)
    return found_var.pi_name, found_var.manufacturer_id, found_var.product_id, found_var.plugin_id, found_var.effect_id, entry_1017, state


def _load_tfx_path(path: Path) -> TfxPreset:
    if is_unsafe_local_path(path):
        raise PtxValidationError(f"Refusing unsafe or network .tfx preset path: {path!r}")
    if not path.is_file():
        raise PtxNotFoundError(f".tfx preset file not found: {path}")
    return read_tfx_preset(path)


def _resolve_stock_preset_1038(
    preset: Any, stock: StockPluginSpec, *, use_stereo: bool, library: AaxPresetLibrary | None,
) -> bytes:
    m_num = struct.unpack(">I", stock.mfr)[0]
    p_num = struct.unpack(">I", stock.prod)[0]
    if isinstance(preset, TfxPreset):
        tfx = preset
    elif isinstance(preset, Path):
        tfx = _load_tfx_path(preset)
    elif isinstance(preset, str) and preset.lower().endswith(".tfx") and not is_unsafe_local_path(preset) and Path(preset).is_file():
        tfx = read_tfx_preset(preset)
    else:
        if isinstance(preset, str) and preset.lower().endswith(".tfx") and is_unsafe_local_path(preset):
            raise PtxValidationError(f"Refusing unsafe or network .tfx preset path: {preset!r}")
        lib = library if library is not None else AaxPresetLibrary.discover()
        cands = [p for p in lib.presets if p.manufacturer_id_num == m_num and p.product_id_num == p_num]
        needle = str(preset).strip().lower().removesuffix(".tfx")
        found = next((p for p in cands if p.name.lower() == needle), None) or next((p for p in cands if needle in p.name.lower()), None)
        if found is None:
            raise PtxNotFoundError(f".tfx preset {preset!r} not found for stock plugin {stock.name!r}")
        tfx = found
    if tfx.manufacturer_id_num != m_num or tfx.product_id_num != p_num:
        raise PtxValidationError(
            f"Preset {tfx.name!r} ({tfx.fourcc}) does not match stock plugin {stock.name!r}"
        )
    return tfx.to_1038_chunk(target_plugin_4cc=stock.stereo38 if use_stereo else stock.mono38)


def _resolve_preset_1038(
    preset: Any, var: AaxPluginVariant, library: AaxPresetLibrary | None,
) -> bytes | None:
    if preset is None:
        return None
    if isinstance(preset, TfxPreset):
        tfx = preset
    elif isinstance(preset, Path):
        tfx = _load_tfx_path(preset)
    elif isinstance(preset, str) and preset.lower().endswith(".tfx") and not is_unsafe_local_path(preset) and Path(preset).is_file():
        tfx = read_tfx_preset(preset)
    else:
        if isinstance(preset, str) and preset.lower().endswith(".tfx") and is_unsafe_local_path(preset):
            raise PtxValidationError(f"Refusing unsafe or network .tfx preset path: {preset!r}")
        lib = library if library is not None else AaxPresetLibrary.discover()
        found = lib.find_preset(var, str(preset))
        if found is None:
            raise PtxNotFoundError(f".tfx preset {preset!r} not found for plugin {var.pi_name!r}")
        tfx = found
    if not tfx.matches_variant(var):
        raise PtxValidationError(f"Preset {tfx.name!r} ({tfx.fourcc}) does not match plugin {var.pi_name!r} ({var.fourcc})")
    return tfx.to_1038_chunk(target_plugin_4cc=struct.pack(">I", var.plugin_id_num))


def _build_empty_sidechain_260e() -> bytes:
    return build_zchunk(
        0x260E,
        b"\xff\xff\x01\x01" + (b"\x00" * 38) + (b"\xff" * 8) + b"\x00" + (b"\xff" * 4) + b"\x00\x0c\x00\x00",
        version=9,
    )


def _build_sidechain_260e(ptx_buf: PtxBuffer, bus_name: str) -> bytes:
    sp = ptx_buf.session.signal_path_by_name(bus_name)
    if sp is None:
        raise PtxNotFoundError(f"Sidechain bus {bus_name!r} not found in session")
    paths_2603 = [p for p in ptx_buf.session.signal_paths if p.source_chunk == "0x2603"]
    sc_idx = next((i for i, p in enumerate(paths_2603) if p.uuid_hex == sp.uuid_hex), sp.index)
    p_u16 = normalize_ptx_uuid16(sp.parent_uuid_hex) if sp.parent_uuid_hex and len(sp.parent_uuid_hex) == 32 else None
    return build_output_bus_260e(sc_idx, normalize_ptx_uuid16(sp.uuid_hex), sp.name, parent_uuid16=p_u16, stem_code=0)


def _shift_ancestors_after_1018(
    ptx_buf: PtxBuffer,
    ancestors: tuple[int, ...],
    start: int,
    end: int,
) -> tuple[tuple[int, ...], int, int]:
    c2624_new = next(
        (c for c in reversed(iter_top_chunks(bytes(ptx_buf.data), strict=True)) if c.tag == 0x2624),
        None,
    )
    if c2624_new is None:
        raise PtxCorruptFileError("Missing 0x2624 mixer chunk after 0x1018 update")
    shift = c2624_new.offset - ancestors[0]
    if shift == 0:
        return ancestors, start, end
    return tuple(a + shift for a in ancestors), start + shift, end + shift


def patch_add_insert_on_buffer(
    ptx_buf: PtxBuffer,
    req: PtxInsertRequest,
    *,
    catalog: AaxPluginCatalog | None = None,
    preset_library: AaxPresetLibrary | None = None,
) -> dict[str, Any]:
    """Insert a stock Avid or locally installed third-party AAX plugin onto Slot ``A..J``."""
    trk = resolve_track(ptx_buf, req.track_name)
    slot_idx = parse_slot_index(req.slot, max_slots=10)
    pname, mfr, prod, typ, bundle, entry_1017, state_1038 = _resolve_plugin_and_state(
        req, trk, catalog=catalog, preset_library=preset_library,
    )
    sc_260e = _build_sidechain_260e(ptx_buf, req.sidechain_bus) if req.sidechain_bus else None

    # Validate target track supports inserts before registering in 0x1018
    ancestors, s_start, s_end, _old_tag = find_insert_slot_span(ptx_buf, trk, slot_idx)
    snapshot = bytes(ptx_buf.data)
    try:
        plug_idx, mutated_1018 = register_1017_in_buffer(
            ptx_buf.data, ptx_buf.session.plugins, mfr, prod, typ, bundle, entry_1017,
        )
        if mutated_1018:
            ancestors, s_start, s_end = _shift_ancestors_after_1018(ptx_buf, ancestors, s_start, s_end)
        new_slot = build_aax_insert_2616(
            plug_idx, state_1038, is_active=req.is_active, is_bypassed=req.is_bypassed,
            sidechain_260e=sc_260e, multi_mono=req.multi_mono,
        )
        splice_nested(ptx_buf.data, s_start, s_end, new_slot, ancestors)
    except BaseException:
        ptx_buf.replace_data(bytearray(snapshot))
        raise
    ptx_buf.invalidate()
    return {"track": trk.name, "slot": SEND_SLOTS[slot_idx], "plugin": pname, "plugin_index": plug_idx, "multi_mono": req.multi_mono}


def patch_add_insert(
    ptx_raw: bytes,
    req: PtxInsertRequest,
    *,
    catalog: AaxPluginCatalog | None = None,
    preset_library: AaxPresetLibrary | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Insert an AAX plugin onto a track slot and return ``(patched_bytes, summary)``."""
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_add_insert_on_buffer(buf, req, catalog=catalog, preset_library=preset_library),
    )


def patch_remove_insert_on_buffer(ptx_buf: PtxBuffer, track_ref: TrackRef, slot: str | int) -> dict[str, Any]:
    """Remove an insert from Slot ``A..J``, restoring an empty ``0x2625`` slot."""
    trk = resolve_track(ptx_buf, track_ref)
    slot_idx = parse_slot_index(slot, max_slots=10)
    ancestors, s_start, s_end, old_tag = find_insert_slot_span(ptx_buf, trk, slot_idx)
    if old_tag == 0x2625:
        return {"track": trk.name, "slot": SEND_SLOTS[slot_idx], "removed": False}
    empty = build_zchunk(0x2625, build_zchunk(0x2626, b"", version=1), version=1)
    splice_nested(ptx_buf.data, s_start, s_end, empty, ancestors)
    ptx_buf.invalidate()
    return {"track": trk.name, "slot": SEND_SLOTS[slot_idx], "removed": True}


def _apply_2616_state_flags(
    buf: bytearray, base: int, raw_16: bytes, *, is_bypassed: bool | None, is_active: bool | None,
) -> None:
    skip_1038 = frozenset({0x1038})
    s2613 = find_subchunk_spans_skip(raw_16, 0x2613, skip_tags=skip_1038)
    if not s2613:
        raise PtxCorruptFileError("Insert slot missing 0x2613 state container")
    r13, b13 = s2613[0]
    if is_bypassed is not None:
        s2615 = find_subchunk_spans_skip(raw_16, 0x2615, skip_tags=skip_1038)
        byp_rel = (s2615[0][0] + len(s2615[0][1])) if s2615 else (r13 + len(b13))
        if byp_rel < len(raw_16):
            buf[base + byp_rel] = 1 if is_bypassed else 0
    if is_active is not None:
        check_chunk_version_write(0x2613, struct.unpack_from("<H", b13, 1)[0])
        s1038 = find_subchunk_spans(b13, 0x1038)
        if s1038:
            act_byte = 1 if is_active else 0
            b13_end = base + r13 + len(b13)
            tail_rel = s1038[0][0] + len(s1038[0][1])
            act_offsets: list[int] = []
            if tail_rel < len(b13) and b13[tail_rel] in (0, 1):
                act_offsets.append(base + r13 + tail_rel)
            s260e = find_subchunk_spans_skip(b13, 0x260E, tail_rel, skip_tags=skip_1038)
            if s260e:
                after_sc = s260e[0][0] + len(s260e[0][1])
                if after_sc < len(b13) and b13[after_sc] in (0, 1):
                    act_offsets.append(base + r13 + after_sc)
                if (
                    after_sc + 67 < len(b13)
                    and b13[after_sc + 7] == 0x0F
                    and b13[after_sc + 67] == 0x0F
                    and b13[after_sc + 63] in (0, 1)
                ):
                    act_offsets.append(base + r13 + after_sc + 63)
            for off in act_offsets:
                if off < b13_end and off < len(buf):
                    buf[off] = act_byte


def patch_insert_state_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    slot: str | int,
    *,
    is_bypassed: bool | None = None,
    is_active: bool | None = None,
) -> dict[str, Any]:
    """Toggle bypass and/or active state on an existing insert slot (all channels on multi-mono)."""
    trk = resolve_track(ptx_buf, track_ref)
    slot_idx = parse_slot_index(slot, max_slots=10)
    _anc, s_start, s_end, tag = find_insert_slot_span(ptx_buf, trk, slot_idx)
    if tag == 0x2625:
        raise PtxNotFoundError(f"Insert slot {SEND_SLOTS[slot_idx]} on {trk.name!r} is empty")
    raw_slot = bytes(ptx_buf.data[s_start:s_end])
    if tag == 0x2617:
        s16_list = find_subchunk_spans(raw_slot, 0x2616)
        if not s16_list:
            raise PtxCorruptFileError("Malformed 0x2617 multi-mono insert")
        targets = [(s_start + r16, b16) for r16, b16 in s16_list]
    else:
        targets = [(s_start, raw_slot)]
    with atomic_ptx_buffer(ptx_buf):
        for base, raw_16 in targets:
            _apply_2616_state_flags(ptx_buf.data, base, raw_16, is_bypassed=is_bypassed, is_active=is_active)
        ptx_buf.invalidate()
    return {"track": trk.name, "slot": SEND_SLOTS[slot_idx], "is_bypassed": is_bypassed, "is_active": is_active}


def _index_elck_records(b38: bytes, marker: int) -> dict[str, tuple[int, bool]]:
    """Structurally walk ``elck`` ``l_``/``d_`` records starting after *marker*, returning ``{name: (val_off, is_dbl)}``."""
    p1 = b38.find(b"l_", marker)
    p2 = b38.find(b"d_", marker)
    starts = [p for p in (p1, p2) if p != -1]
    if not starts:
        return {}
    pos = min(starts)
    records: dict[str, tuple[int, bool]] = {}
    while pos + 4 <= len(b38):
        kind = b38[pos : pos + 2]
        if kind not in (b"l_", b"d_"):
            break
        nul = b38.find(b"\x00", pos + 2)
        if nul == -1 or nul - pos > 128:
            break
        full_name = b38[pos:nul].decode("ascii", errors="replace")
        val_pos = pos + (((nul - pos + 1) + 3) & ~3)
        is_dbl = kind == b"d_"
        val_size = 8 if is_dbl else 4
        if val_pos + val_size > len(b38):
            break
        records[full_name] = (val_pos, is_dbl)
        pos = val_pos + val_size
    return records


def _plan_elck_param_writes(
    s_start: int, r38: int, b38: bytes, params: Mapping[str, Any], slot_label: str, track_name: str,
) -> tuple[list[tuple[int, str, int | float]], dict[str, Any]]:
    marker = b38.find(b"Complete Controls State")
    if marker == -1:
        raise PtxValidationError(f"Insert {slot_label} on {track_name!r} has no Complete Controls State (elck) payload")
    records = _index_elck_records(b38, marker)
    writes: list[tuple[int, str, int | float]] = []
    updated: dict[str, Any] = {}
    for key, val in params.items():
        resolved = resolve_elck_param_key(key)
        cands = (resolved,) if resolved.startswith(("d_", "l_")) else (f"d_{resolved}", f"l_{resolved}")
        matched = False
        for cname in cands:
            try:
                cname.encode("ascii")
            except UnicodeEncodeError as exc:
                raise PtxValidationError(f"Insert parameter name must be ASCII: {key!r}") from exc
            rec = records.get(cname)
            if rec is None:
                continue
            val_pos, is_dbl = rec
            val_off = s_start + r38 + val_pos
            if is_dbl:
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                    raise PtxValidationError(f"Parameter {key!r} value must be finite: {val!r}")
                writes.append((val_off, ">d", float(val)))
            else:
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                    raise PtxValidationError(f"Parameter {key!r} must be a finite integer: {val!r}")
                iv = int(val)
                if not (-0x8000_0000 <= iv <= 0x7FFF_FFFF):
                    raise PtxValidationError(f"Parameter {key!r} out of i32 range: {val!r}")
                writes.append((val_off, ">i", iv))
            updated[cname] = val
            matched = True
            break
        if not matched:
            raise PtxNotFoundError(f"Parameter {key!r} not found in insert {slot_label} on {track_name!r}")
    return writes, updated


def patch_set_insert_params_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    slot: str | int,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically mutate parameters inside an existing ``elck`` (Complete Controls State) insert."""
    if not params:
        raise PtxValidationError("params must be non-empty")
    trk = resolve_track(ptx_buf, track_ref)
    slot_idx = parse_slot_index(slot, max_slots=10)
    _anc, s_start, s_end, tag = find_insert_slot_span(ptx_buf, trk, slot_idx)
    if tag == 0x2625:
        raise PtxNotFoundError(f"Insert slot {SEND_SLOTS[slot_idx]} on {trk.name!r} is empty")
    raw_slot = bytes(ptx_buf.data[s_start:s_end])
    s1038_list = find_subchunk_spans(raw_slot, 0x1038)
    if not s1038_list:
        raise PtxValidationError(f"Insert {SEND_SLOTS[slot_idx]} on {trk.name!r} has no 0x1038 state payload")
    all_writes: list[tuple[int, str, int | float]] = []
    updated: dict[str, Any] = {}
    for r38, b38 in s1038_list:
        w, u = _plan_elck_param_writes(s_start, r38, b38, params, SEND_SLOTS[slot_idx], trk.name)
        all_writes.extend(w)
        updated = u
    for val_off, fmt, v in all_writes:
        struct.pack_into(fmt, ptx_buf.data, val_off, v)
    ptx_buf.invalidate()
    return {"track": trk.name, "slot": SEND_SLOTS[slot_idx], "updated": updated}


def _slot_2616_spans(raw_slot: bytes, tag: int) -> list[tuple[int, bytes]]:
    if tag not in (0x2616, 0x2617):
        raise PtxValidationError(f"Unsupported non-plugin insert slot tag 0x{tag:04x}")
    if tag == 0x2616:
        return [(0, raw_slot)]
    spans = find_subchunk_spans(raw_slot, 0x2616)
    if not spans:
        raise PtxCorruptFileError("Malformed 0x2617 multi-mono insert missing 0x2616 children")
    return spans


def _splice_local_chain(buf: bytearray, start: int, end: int, repl: bytes, ancestors: Sequence[int]) -> None:
    delta = len(repl) - (end - start)
    buf[start:end] = repl
    resize_zchunk_ancestors(buf, list(ancestors), delta)


def _replace_slot_sidechain_bytes(raw_slot: bytes, tag: int, sc_260e: bytes) -> bytes:
    buf = bytearray(raw_slot)
    is_mm = tag == 0x2617
    s16_list = _slot_2616_spans(raw_slot, tag)
    for r16, b16 in reversed(s16_list):
        s15 = find_subchunk_spans(b16, 0x2615)
        if not s15:
            raise PtxCorruptFileError("Insert 0x2616 missing 0x2615 wrapper")
        r15, b15 = s15[0]
        s13 = find_subchunk_spans(b15, 0x2613)
        if not s13:
            raise PtxCorruptFileError("Insert 0x2615 missing 0x2613 state container")
        r13, b13 = s13[0]
        s38 = find_subchunk_spans(b13, 0x1038)
        search_from = (s38[0][0] + len(s38[0][1])) if s38 else 9
        s0e = find_subchunk_spans(b13, 0x260E, search_from)
        if not s0e:
            raise PtxCorruptFileError("Insert 0x2613 missing 0x260E sidechain subchunk")
        r0e, b0e = s0e[0]
        base13 = r16 + r15 + r13
        ancestors = ([0] if is_mm else []) + [r16, r16 + r15, base13]
        _splice_local_chain(buf, base13 + r0e, base13 + r0e + len(b0e), sc_260e, ancestors)
    return bytes(buf)


def _clear_slot_automation_bytes(raw_slot: bytes, tag: int) -> bytes:
    buf = bytearray(raw_slot)
    is_mm = tag == 0x2617
    s16_list = _slot_2616_spans(raw_slot, tag)
    empty_2614 = build_zchunk(0x2614, b"\x00\x00\x00\x00", version=1)
    for r16, b16 in reversed(s16_list):
        s15 = find_subchunk_spans(b16, 0x2615)
        if not s15:
            raise PtxCorruptFileError("Insert 0x2616 missing 0x2615 wrapper")
        after_15 = s15[0][0] + len(s15[0][1])
        s14 = find_subchunk_spans(b16, 0x2614, after_15)
        if not s14:
            continue
        r14, b14 = s14[0]
        if len(b14) >= 13 and struct.unpack_from("<I", b14, 9)[0] > 0:
            ancestors = ([0] if is_mm else []) + [r16]
            _splice_local_chain(buf, r16 + r14, r16 + r14 + len(b14), empty_2614, ancestors)
    return bytes(buf)


def _reset_slot_settings_index(cloned: bytearray, tag: int) -> None:
    for r16, b16 in _slot_2616_spans(bytes(cloned), tag):
        s15 = find_subchunk_spans(b16, 0x2615)
        if not s15:
            raise PtxCorruptFileError("Insert 0x2616 missing 0x2615 wrapper")
        r15, b15 = s15[0]
        s13 = find_subchunk_spans(b15, 0x2613)
        if not s13:
            raise PtxCorruptFileError("Insert 0x2615 missing 0x2613 state container")
        r13, b13 = s13[0]
        if len(b13) >= 11:
            struct.pack_into("<H", cloned, r16 + r15 + r13 + 9, 0xFFFF)


def _remap_cloned_plugin_indices(
    cloned: bytearray,
    tag: int,
    src_buf: PtxBuffer,
    dst_buf: PtxBuffer,
) -> bool:
    c1018 = src_buf.session.chunk_map.get(0x1018)
    if c1018 is None:
        raise PtxCorruptFileError("Source session missing 0x1018 plugin registry")
    src_1017_entries = [raw for _off, raw in find_subchunk_spans(c1018.raw, 0x1017)]
    s16_list = _slot_2616_spans(bytes(cloned), tag)
    mutated = False
    for r16, b16 in s16_list:
        s15 = find_subchunk_spans(b16, 0x2615)
        if not s15:
            raise PtxCorruptFileError("Source insert missing 0x2615 wrapper")
        r15, b15 = s15[0]
        s26 = find_subchunk_spans(b15, 0x2626)
        if not s26:
            raise PtxCorruptFileError("Source insert 0x2615 missing 0x2626 header")
        idx_rel = s26[0][0] + len(s26[0][1])
        if idx_rel + 2 > len(b15):
            raise PtxCorruptFileError("Truncated 0x2615 plugin index")
        old_idx = struct.unpack_from("<H", b15, idx_rel)[0]
        if old_idx >= len(src_buf.session.plugins) or old_idx >= len(src_1017_entries):
            raise PtxCorruptFileError(f"Source insert plugin index {old_idx} out of 0x1018 range")
        pinfo = src_buf.session.plugins[old_idx]
        new_idx, did_mut = register_1017_in_buffer(
            dst_buf.data, dst_buf.session.plugins,
            pinfo.manufacturer_4cc, pinfo.product_4cc, pinfo.type_4cc, pinfo.bundle_id,
            src_1017_entries[old_idx],
        )
        if did_mut:
            mutated = True
            dst_buf.invalidate()
        struct.pack_into("<H", cloned, r16 + r15 + idx_rel, new_idx)
    return mutated


def _apply_clone_overrides(
    raw_slot: bytes,
    tag: int,
    *,
    sc_260e: bytes | None,
    copy_automation: bool,
    reset_settings_index: bool,
    is_active: bool | None,
    is_bypassed: bool | None,
) -> bytearray:
    data = raw_slot if copy_automation else _clear_slot_automation_bytes(raw_slot, tag)
    if sc_260e is not None:
        data = _replace_slot_sidechain_bytes(data, tag, sc_260e)
    cloned = bytearray(data)
    if reset_settings_index:
        _reset_slot_settings_index(cloned, tag)
    if is_active is not None or is_bypassed is not None:
        for base, raw_16 in _slot_2616_spans(bytes(cloned), tag):
            _apply_2616_state_flags(cloned, base, raw_16, is_bypassed=is_bypassed, is_active=is_active)
    return cloned


def patch_clone_insert_on_buffer(
    ptx_buf: PtxBuffer,
    source_track: TrackRef,
    source_slot: str | int,
    target_track: TrackRef,
    target_slot: str | int,
    *,
    source_buffer: PtxBuffer | None = None,
    copy_sidechain: bool = True,
    sidechain_bus: str | None = None,
    copy_automation: bool = False,
    is_active: bool | None = None,
    is_bypassed: bool | None = None,
) -> dict[str, Any]:
    """Byte-exactly clone an insert slot (including AAX ``0x1038`` state) within or across sessions."""
    src_buf = source_buffer if source_buffer is not None else ptx_buf
    src_trk = resolve_track(src_buf, source_track)
    dst_trk = resolve_track(ptx_buf, target_track)
    src_idx = parse_slot_index(source_slot, max_slots=10)
    dst_idx = parse_slot_index(target_slot, max_slots=10)
    _s_anc, s_start, s_end, src_tag = find_insert_slot_span(src_buf, src_trk, src_idx)
    if src_tag == 0x2625:
        raise PtxNotFoundError(f"Source insert slot {SEND_SLOTS[src_idx]} on {src_trk.name!r} is empty")
    if src_tag not in (0x2616, 0x2617):
        raise PtxValidationError(f"Cannot clone non-plugin insert slot tag 0x{src_tag:04x}")
    raw_src = bytes(src_buf.data[s_start:s_end])
    cross_session = src_buf is not ptx_buf
    sc_260e: bytes | None = None
    if sidechain_bus is not None:
        sc_260e = _build_empty_sidechain_260e() if not sidechain_bus else _build_sidechain_260e(ptx_buf, sidechain_bus)
    elif not copy_sidechain:
        sc_260e = _build_empty_sidechain_260e()
    elif cross_session:
        src_ins = next((i for i in src_trk.inserts if i.slot_index == src_idx), None)
        if src_ins is not None and src_ins.sidechain and src_ins.sidechain.name:
            sc_260e = _build_sidechain_260e(ptx_buf, src_ins.sidechain.name)

    ancestors, d_start, d_end, _dst_tag = find_insert_slot_span(ptx_buf, dst_trk, dst_idx)
    cloned = _apply_clone_overrides(
        raw_src, src_tag, sc_260e=sc_260e, copy_automation=copy_automation,
        reset_settings_index=cross_session, is_active=is_active, is_bypassed=is_bypassed,
    )
    snapshot = bytes(ptx_buf.data)
    try:
        if cross_session and _remap_cloned_plugin_indices(cloned, src_tag, src_buf, ptx_buf):
            ancestors, d_start, d_end = _shift_ancestors_after_1018(ptx_buf, ancestors, d_start, d_end)
        splice_nested(ptx_buf.data, d_start, d_end, bytes(cloned), ancestors)
    except BaseException:
        ptx_buf.replace_data(bytearray(snapshot))
        raise
    ptx_buf.invalidate()
    return {
        "source_track": src_trk.name, "source_slot": SEND_SLOTS[src_idx],
        "track": dst_trk.name, "slot": SEND_SLOTS[dst_idx], "cloned": True,
    }


def patch_clone_insert(
    ptx_raw: bytes,
    source_track: TrackRef,
    source_slot: str | int,
    target_track: TrackRef,
    target_slot: str | int,
    *,
    source_ptx_raw: bytes | None = None,
    copy_sidechain: bool = True,
    sidechain_bus: str | None = None,
    copy_automation: bool = False,
    is_active: bool | None = None,
    is_bypassed: bool | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Byte-exactly clone an insert slot and return ``(patched_bytes, summary)``."""
    src_buf = PtxBuffer.from_encrypted(source_ptx_raw) if source_ptx_raw is not None else None
    return run_validated_bytes_patch(
        ptx_raw,
        lambda buf: patch_clone_insert_on_buffer(
            buf, source_track, source_slot, target_track, target_slot,
            source_buffer=src_buf, copy_sidechain=copy_sidechain,
            sidechain_bus=sidechain_bus, copy_automation=copy_automation,
            is_active=is_active, is_bypassed=is_bypassed,
        ),
    )


def patch_insert_sidechain_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    slot: str | int,
    sidechain_bus: str | None,
) -> dict[str, Any]:
    """Set or clear (``None`` / ``''``) the sidechain key bus on an existing insert slot."""
    trk = resolve_track(ptx_buf, track_ref)
    slot_idx = parse_slot_index(slot, max_slots=10)
    ancestors, s_start, s_end, tag = find_insert_slot_span(ptx_buf, trk, slot_idx)
    if tag == 0x2625:
        raise PtxNotFoundError(f"Insert slot {SEND_SLOTS[slot_idx]} on {trk.name!r} is empty")
    if tag not in (0x2616, 0x2617):
        raise PtxValidationError(f"Cannot set sidechain on non-plugin insert slot tag 0x{tag:04x}")
    sc_260e = _build_sidechain_260e(ptx_buf, sidechain_bus) if sidechain_bus else _build_empty_sidechain_260e()
    new_slot = _replace_slot_sidechain_bytes(bytes(ptx_buf.data[s_start:s_end]), tag, sc_260e)
    with atomic_ptx_buffer(ptx_buf):
        splice_nested(ptx_buf.data, s_start, s_end, new_slot, ancestors)
        ptx_buf.invalidate()
    return {"track": trk.name, "slot": SEND_SLOTS[slot_idx], "sidechain_bus": sidechain_bus or None}
