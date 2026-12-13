"""Existing-session audio import and BWF/Pro Tools media relink writers (L3)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import secrets
import struct
from typing import Any
import uuid

from .audio_lanes import (
    entry_is_fade,
    entry_start_sample,
    lane_1052_spans,
    rebuild_2628_dims,
    rebuild_lane_1052,
    replace_104f_clip_index,
    resolve_audio_track,
    track_lane_indices,
)
from .document import PtxBuffer, assemble_top_chunks, run_validated_bytes_patch
from .._core.audio_media import clone_protools_wav, probe_audio_write_spec
from .._core.codec import (
    build_zchunk,
    find_subchunk_spans,
    iter_top_chunk_headers,
    validate_index_0002,
    walk_sequential_zchunks,
)
from .._core.io import is_unsafe_local_path
from .._core.models import (
    TICK_MASK_56,
    UUID_PREFIX,
    AudioFileWriteSpec,
    PtxBwfMetadata,
    PtxCorruptFileError,
    PtxSessionLike,
    PtxValidationError,
    TrackRef,
)
from .._parsing.relink import (
    RelinkTarget,
    get_relink_write_status as get_relink_write_status,
    inspect_relink_target,
)
from .._writing.chunks import serialize_directory_tree_103a, serialize_placement_104f
from .._writing.index import apply_rebuilt_index_0002, build_index_0002_from_scratch
from .._writing.media_mutations import (
    ClipWriteSpec,
    mutate_0f3d_volumes,
    mutate_1004_audio_files,
    mutate_262a_clips,
)
from .._writing.primitives import generate_ptx_uuid, parse_index_0002, replace_index_0002_chunk

_FILETIME_EPOCH_OFFSET = 11_644_473_600


def _channel_suffixes(channels: int) -> tuple[str, ...]:
    if channels == 1:
        return ("",)
    if channels == 2:
        return (".L", ".R")
    return tuple(f".Ch{k + 1}" for k in range(channels))


def _empty_media_chunk(tag: int) -> bytes:
    if tag == 0x0F3D:
        return build_zchunk(0x0F3D, struct.pack("<I", 0), version=1)
    if tag == 0x1004:
        empty_103a = serialize_directory_tree_103a([], version=1)
        return build_zchunk(0x1004, struct.pack("<I", 0) + empty_103a + struct.pack("<I", 0) + empty_103a, version=3)
    if tag == 0x262A:
        return build_zchunk(0x262A, struct.pack("<I", 0), version=1)
    raise PtxValidationError(f"Unsupported synthesized media chunk tag 0x{tag:04x}")


def _resolve_media_dir_and_subdir(audio_path: Path, session_dir: str | Path | None) -> tuple[Path, str | None]:
    if session_dir is not None:
        return Path(session_dir), "Audio Files"
    resolved = audio_path.resolve(strict=False)
    if resolved.parent.name.lower() == "audio files":
        return resolved.parent.parent, "Audio Files"
    return resolved.parent, None


def _reassemble_media_chunks(
    ptx_buf: PtxBuffer,
    replacements: Mapping[int, bytes],
) -> None:
    old_dec = bytes(ptx_buf.data)
    existing_tags = {tag for _o, _v, _s, tag in iter_top_chunk_headers(old_dec, strict=True)}
    if not existing_tags:
        raise PtxCorruptFileError("Cannot mutate empty .ptx chunk stream")
    synthesized = any(tag not in existing_tags for tag in replacements)
    out = assemble_top_chunks(old_dec, replacements, insert_missing_canonical=True)
    template_index = parse_index_0002(old_dec)
    if template_index is not None:
        if synthesized:
            replace_index_0002_chunk(out, build_index_0002_from_scratch(out))
        else:
            apply_rebuilt_index_0002(out, template_index, old_dec)
        if not validate_index_0002(bytes(out)):
            raise PtxCorruptFileError("Rebuilt 0x0002 directory index failed validation")
    ptx_buf.replace_data(out)


def _probe_import_audio(path: Path) -> tuple[AudioFileWriteSpec, PtxBwfMetadata | None]:
    return probe_audio_write_spec(path, allow_missing=False, require_positive_frames=True)


def _unique_clip_base(base: str, suffixes: Sequence[str], used_lower: set[str]) -> str:
    cand = base
    n = 1
    while any(f"{cand}{suf}".lower() in used_lower for suf in suffixes):
        n += 1
        cand = f"{base}-{n:02d}"
    for suf in suffixes:
        used_lower.add(f"{cand}{suf}".lower())
    return cand


def _rebuild_1054_with_lane_updates(c1054_raw: bytes, lane_updates: Mapping[int, bytes]) -> bytes:
    if len(c1054_raw) < 13:
        raise PtxCorruptFileError("Truncated 0x1054 track-lanes chunk")
    ver = struct.unpack_from("<H", c1054_raw, 1)[0]
    lanes = lane_1052_spans(c1054_raw)
    if any(not (0 <= idx < len(lanes)) for idx in lane_updates):
        raise PtxCorruptFileError("Lane index out of range in 0x1054")
    end_of_lanes = lanes[-1][0] + len(lanes[-1][1]) if lanes else 13
    trailer = c1054_raw[end_of_lanes:]
    rebuilt_lanes = [lane_updates.get(i, raw) for i, (_, raw) in enumerate(lanes)]
    body = struct.pack("<I", len(rebuilt_lanes)) + b"".join(rebuilt_lanes) + trailer
    return build_zchunk(0x1054, body, version=ver)


def _build_import_clips(
    af_spec: AudioFileWriteSpec,
    new_af_idx: int,
    base_clip_idx: int,
    *,
    base_name: str,
    source_offset: int,
    length_samples: int,
    used_lower: set[str],
) -> tuple[list[ClipWriteSpec], list[int]]:
    suffixes = _channel_suffixes(af_spec.channels)
    is_trimmed = (source_offset > 0) or (length_samples < af_spec.length_samples)
    orig_ts = af_spec.bwf_time_reference
    clip_specs: list[ClipWriteSpec] = []
    placed_ids: list[int] = []

    if is_trimmed:
        parent_base = _unique_clip_base(Path(af_spec.filename).stem, suffixes, used_lower)
        for ch_i, suf in enumerate(suffixes):
            clip_specs.append(ClipWriteSpec(
                clip_name=f"{parent_base}{suf}",
                length_samples=af_spec.length_samples,
                audio_file_index=new_af_idx,
                channel_index=ch_i,
                clip_guid16=uuid.uuid4().bytes_le,
                pt_uuid16=generate_ptx_uuid(),
                start_sample=0,
                sync_point_samples=0,
                orig_timestamp=orig_ts,
                user_timestamp=orig_ts,
                is_virtual=False,
            ))
        sub_base = _unique_clip_base(base_name, suffixes, used_lower)
        for ch_i, suf in enumerate(suffixes):
            placed_ids.append(base_clip_idx + len(clip_specs))
            clip_specs.append(ClipWriteSpec(
                clip_name=f"{sub_base}{suf}",
                length_samples=length_samples,
                audio_file_index=new_af_idx,
                channel_index=ch_i,
                clip_guid16=uuid.uuid4().bytes_le,
                pt_uuid16=generate_ptx_uuid(),
                start_sample=source_offset,
                sync_point_samples=0,
                orig_timestamp=orig_ts + source_offset,
                user_timestamp=orig_ts + source_offset,
                is_virtual=True,
            ))
    else:
        whole_base = _unique_clip_base(base_name, suffixes, used_lower)
        for ch_i, suf in enumerate(suffixes):
            placed_ids.append(base_clip_idx + len(clip_specs))
            clip_specs.append(ClipWriteSpec(
                clip_name=f"{whole_base}{suf}",
                length_samples=af_spec.length_samples,
                audio_file_index=new_af_idx,
                channel_index=ch_i,
                clip_guid16=uuid.uuid4().bytes_le,
                pt_uuid16=generate_ptx_uuid(),
                start_sample=0,
                sync_point_samples=0,
                orig_timestamp=orig_ts,
                user_timestamp=orig_ts,
                is_virtual=False,
            ))
    return clip_specs, placed_ids


def _validate_import_bounds(
    af_spec: AudioFileWriteSpec,
    sess_sr: int,
    trk_name: str,
    lane_count: int,
    *,
    start_sample: int,
    source_offset: int,
    length_samples: int | None,
    spot_to_bwf: bool,
) -> tuple[int, int]:
    if sess_sr and af_spec.sample_rate != sess_sr:
        raise PtxValidationError(f"Audio sample rate {af_spec.sample_rate} Hz does not match session {sess_sr} Hz")
    if af_spec.channels != lane_count:
        raise PtxValidationError(
            f"Audio channel count ({af_spec.channels}) does not match track {trk_name!r} ({lane_count} channel(s))"
        )
    if isinstance(source_offset, bool) or not isinstance(source_offset, int) or not (0 <= source_offset < af_spec.length_samples):
        raise PtxValidationError(f"source_offset ({source_offset!r}) must be in 0..{af_spec.length_samples - 1}")
    eff_len = (af_spec.length_samples - source_offset) if length_samples is None else length_samples
    if isinstance(eff_len, bool) or not isinstance(eff_len, int) or eff_len <= 0 or source_offset + eff_len > af_spec.length_samples:
        raise PtxValidationError(f"length_samples ({eff_len!r}) exceeds remaining audio frames from offset {source_offset}")
    eff_start = af_spec.bwf_time_reference if spot_to_bwf else start_sample
    if isinstance(eff_start, bool) or not isinstance(eff_start, int) or not (0 <= eff_start <= TICK_MASK_56):
        raise PtxValidationError(f"start_sample must be in 0..{TICK_MASK_56}, got {eff_start!r}")
    return eff_start, eff_len


def patch_import_audio_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    audio_path: str | Path,
    start_sample: int = 0,
    *,
    clip_name: str | None = None,
    source_offset: int = 0,
    length_samples: int | None = None,
    spot_to_bwf: bool = False,
    session_dir: str | Path | None = None,
    volume_serial_u32: int = 0x12345678,
    volume_label: str = "Audio",
) -> dict[str, Any]:
    """Import a disk WAV/AIFF file into an existing session and place it on *track_ref*."""
    src_path = Path(audio_path)
    af_spec, _bwf = _probe_import_audio(src_path)
    trk = resolve_audio_track(ptx_buf, track_ref)
    lane_idxs = track_lane_indices(ptx_buf, trk)
    eff_start, eff_len = _validate_import_bounds(
        af_spec, ptx_buf.session.info.sample_rate, trk.name, len(lane_idxs),
        start_sample=start_sample, source_offset=source_offset, length_samples=length_samples, spot_to_bwf=spot_to_bwf,
    )
    base_name = (clip_name if clip_name is not None else src_path.stem).strip()
    if not base_name or "\x00" in base_name:
        raise PtxValidationError(f"Invalid clip_name: {clip_name!r}")

    c1054 = ptx_buf.session.chunk_map.get(0x1054)
    if c1054 is None:
        raise PtxCorruptFileError("Missing 0x1054 track lanes chunk")
    cmap = ptx_buf.session.chunk_map
    c1004_raw = cmap[0x1004].raw if 0x1004 in cmap else _empty_media_chunk(0x1004)
    c262a_raw = cmap[0x262A].raw if 0x262A in cmap else _empty_media_chunk(0x262A)
    c0f3d_raw = cmap[0x0F3D].raw if 0x0F3D in cmap else _empty_media_chunk(0x0F3D)
    new_af_idx = int(struct.unpack_from("<I", c1004_raw, 9)[0])
    base_clip_idx = int(struct.unpack_from("<I", c262a_raw, 9)[0])
    used_lower = {c.name.lower() for c in ptx_buf.session.clips}
    new_clips, placed_ids = _build_import_clips(
        af_spec, new_af_idx, base_clip_idx,
        base_name=base_name, source_offset=source_offset, length_samples=eff_len, used_lower=used_lower,
    )
    media_dir, subdir = _resolve_media_dir_and_subdir(src_path, session_dir)
    snapshot = bytes(ptx_buf.data)
    try:
        new_1004, root_path = mutate_1004_audio_files(
            c1004_raw, [af_spec], session_dir=media_dir, volume_serial_u32=volume_serial_u32, subdir=subdir,
        )
        new_0f3d = mutate_0f3d_volumes(c0f3d_raw, volume_serial_u32, volume_label, root_path)
        new_262a = mutate_262a_clips(c262a_raw, new_clips)
        lanes = lane_1052_spans(c1054.raw)
        lane_updates = {
            lidx: rebuild_lane_1052(
                lanes[lidx][1],
                [
                    *(raw for _, raw in find_subchunk_spans(lanes[lidx][1], 0x1050)),
                    build_zchunk(0x1050, serialize_placement_104f(placed_ids[ch_i], eff_start, flags=3) + b"\x00\x01\x01", version=3),
                ],
            )
            for ch_i, lidx in enumerate(lane_idxs)
        }
        new_1054 = _rebuild_1054_with_lane_updates(c1054.raw, lane_updates)
        _reassemble_media_chunks(ptx_buf, {0x0F3D: new_0f3d, 0x1004: new_1004, 0x262A: new_262a, 0x1054: new_1054})
    except BaseException:
        ptx_buf.replace_data(bytearray(snapshot))
        raise
    return {
        "track": trk.name, "audio_file_index": new_af_idx, "filename": af_spec.filename,
        "start_sample": eff_start, "length_samples": eff_len, "clip_indices": placed_ids,
    }


def patch_import_audio(
    ptx_bytes: bytes,
    track_ref: TrackRef,
    audio_path: str | Path,
    start_sample: int = 0,
    *,
    clip_name: str | None = None,
    source_offset: int = 0,
    length_samples: int | None = None,
    spot_to_bwf: bool = False,
    session_dir: str | Path | None = None,
    volume_serial_u32: int = 0x12345678,
    volume_label: str = "Audio",
) -> tuple[bytes, dict[str, Any]]:
    """Import an audio file onto *track_ref* in encrypted ``.ptx`` bytes and return ``(patched_bytes, info)``."""
    return run_validated_bytes_patch(
        ptx_bytes,
        lambda buf: patch_import_audio_on_buffer(
            buf, track_ref, audio_path, start_sample,
            clip_name=clip_name, source_offset=source_offset, length_samples=length_samples,
            spot_to_bwf=spot_to_bwf, session_dir=session_dir,
            volume_serial_u32=volume_serial_u32, volume_label=volume_label,
        ),
    )


def _clone_2629_for_relink(
    raw29: bytes,
    clip_dims: tuple[int, int, int, int, int],
    *,
    old_af_idx: int,
    new_af_idx: int,
    new_name: str,
) -> bytes:
    s28 = find_subchunk_spans(raw29, 0x2628)
    if not s28:
        raise PtxCorruptFileError("Clip 0x2629 missing 0x2628 core")
    rel28, b28 = s28[0]
    b28_ver = struct.unpack_from("<H", b28, 1)[0]
    ver29 = struct.unpack_from("<H", raw29, 1)[0]
    new_b28 = rebuild_2628_dims(
        b28, clip_dims[0], clip_dims[1], clip_dims[2], clip_dims[3], clip_dims[4], new_name=new_name,
    )
    tail = bytearray(raw29[rel28 + len(b28) :])
    if len(tail) < 6 or struct.unpack_from("<I", tail, 0)[0] != old_af_idx:
        raise PtxCorruptFileError("Unexpected 0x2629 audio_file_index layout during relink")
    struct.pack_into("<I", tail, 0, new_af_idx)
    if b28_ver >= 5 and len(b28) >= 25 and len(new_b28) >= 25:
        old_guid = b28[-16:]
        new_guid = uuid.uuid4().bytes_le
        new_b28 = new_b28[:-16] + new_guid
        if len(tail) >= 39 and bytes(tail[23:39]) == old_guid:
            tail[23:39] = new_guid
    if len(tail) >= 8 and struct.unpack_from("<I", tail, len(tail) - 8)[0] == old_af_idx:
        struct.pack_into("<I", tail, len(tail) - 8, new_af_idx)
    if len(tail) >= 25 and tail[-9] == 0x01 and bytes(tail[-25:-17]) == UUID_PREFIX:
        tail[-25:-9] = generate_ptx_uuid()
    return build_zchunk(0x2629, raw29[9:rel28] + new_b28 + bytes(tail), version=ver29)


def _retarget_1054_placements(
    c1054_raw: bytes,
    lane_idxs: Sequence[int],
    start_sample: int,
    old_to_new_clip: Mapping[int, int],
) -> bytes:
    lanes = lane_1052_spans(c1054_raw)
    lane_updates: dict[int, bytes] = {}
    for lidx in lane_idxs:
        entries = [raw for _, raw in find_subchunk_spans(lanes[lidx][1], 0x1050)]
        updated_entries: list[bytes] = []
        for ent in entries:
            if not entry_is_fade(ent) and entry_start_sample(ent) == start_sample:
                s4f = find_subchunk_spans(ent, 0x104F)
                old_cid = int(struct.unpack_from("<I", s4f[0][1], 11)[0]) if (s4f and len(s4f[0][1]) >= 15) else -1
                if old_cid in old_to_new_clip:
                    updated_entries.append(replace_104f_clip_index(ent, old_to_new_clip[old_cid]))
                    continue
            updated_entries.append(ent)
        lane_updates[lidx] = rebuild_lane_1052(lanes[lidx][1], updated_entries)
    return _rebuild_1054_with_lane_updates(c1054_raw, lane_updates)


def _apply_relink_buffer_mutations(
    ptx_buf: PtxBuffer,
    target: RelinkTarget,
    bwf_meta: PtxBwfMetadata,
    *,
    dst_path: Path,
    new_stem: str,
    start_sample: int,
    session_dir: str | Path | None,
    volume_serial_u32: int,
    volume_label: str,
) -> tuple[int, list[int]]:
    cmap = ptx_buf.session.chunk_map
    c1004_raw, c262a_raw, c1054_raw = cmap[0x1004].raw, cmap[0x262A].raw, cmap[0x1054].raw
    c0f3d_raw = cmap[0x0F3D].raw if 0x0F3D in cmap else _empty_media_chunk(0x0F3D)
    new_af_idx = int(struct.unpack_from("<I", c1004_raw, 9)[0])
    af_spec = AudioFileWriteSpec(
        filename=dst_path.name,
        sample_rate=bwf_meta.sample_rate,
        channels=bwf_meta.channels,
        bit_depth=bwf_meta.bit_depth,
        length_samples=bwf_meta.length_samples,
        file_id8=bwf_meta.file_id8 if len(bwf_meta.file_id8) == 8 else secrets.token_bytes(8),
        smpte_umid32=bwf_meta.smpte_umid32 if len(bwf_meta.smpte_umid32) == 32 else (b"\x00" * 32),
        filetime_u64=bwf_meta.minf_filetime or (int(dst_path.stat().st_mtime) + _FILETIME_EPOCH_OFFSET) * 10_000_000,
        bwf_time_reference=bwf_meta.bwf_time_reference,
    )
    media_dir, subdir = _resolve_media_dir_and_subdir(dst_path, session_dir)
    new_1004, root_path = mutate_1004_audio_files(
        c1004_raw, [af_spec], session_dir=media_dir, volume_serial_u32=volume_serial_u32, subdir=subdir,
    )
    new_0f3d = mutate_0f3d_volumes(c0f3d_raw, volume_serial_u32, volume_label, root_path)

    old_clip_cnt = int(struct.unpack_from("<I", c262a_raw, 9)[0])
    old_2629s, end_262a = walk_sequential_zchunks(c262a_raw, 13, old_clip_cnt, expected_tag=0x2629)
    ver_262a = struct.unpack_from("<H", c262a_raw, 1)[0]
    used_lower = {c.name.lower() for c in ptx_buf.session.clips}
    suffixes = _channel_suffixes(len(target.placements))
    unique_base = _unique_clip_base(new_stem, suffixes, used_lower)

    cloned_2629s: list[bytes] = []
    old_to_new_clip: dict[int, int] = {}
    new_clip_ids: list[int] = []
    for plc_i, plc in enumerate(target.placements):
        clip = ptx_buf.session.clips[plc.clip_index]
        dims = (
            clip.start_sample, clip.sync_point_samples, clip.length_samples,
            clip.original_timestamp_samples, clip.user_timestamp_samples,
        )
        cloned = _clone_2629_for_relink(
            old_2629s[plc.clip_index], dims,
            old_af_idx=target.audio_file_index, new_af_idx=new_af_idx,
            new_name=f"{unique_base}{suffixes[plc_i]}",
        )
        new_cid = old_clip_cnt + len(cloned_2629s)
        cloned_2629s.append(cloned)
        old_to_new_clip[plc.clip_index] = new_cid
        new_clip_ids.append(new_cid)

    all_2629s = [*old_2629s, *cloned_2629s]
    new_262a = build_zchunk(0x262A, struct.pack("<I", len(all_2629s)) + b"".join(all_2629s) + c262a_raw[end_262a:], version=ver_262a)
    new_1054 = _retarget_1054_placements(c1054_raw, track_lane_indices(ptx_buf, target.track), start_sample, old_to_new_clip)
    _reassemble_media_chunks(ptx_buf, {0x0F3D: new_0f3d, 0x1004: new_1004, 0x262A: new_262a, 0x1054: new_1054})
    return new_af_idx, new_clip_ids


def _prevalidate_relink_audio(
    session: PtxSessionLike,
    target: RelinkTarget,
    source_audio_path: str | Path,
    replacement_audio_path: str | Path | None,
) -> None:
    src_spec, _ = _probe_import_audio(Path(source_audio_path))
    eff_sr = src_spec.sample_rate
    eff_frames = src_spec.length_samples
    if replacement_audio_path is not None:
        rep_spec, _ = _probe_import_audio(Path(replacement_audio_path))
        eff_sr = rep_spec.sample_rate
        eff_frames = rep_spec.length_samples
    sess_sr = session.info.sample_rate
    if sess_sr and eff_sr != sess_sr:
        raise PtxValidationError(f"WAV sample rate {eff_sr} != session {sess_sr}")
    for plc in target.placements:
        clip = session.clips[plc.clip_index]
        if clip.start_sample + clip.length_samples > eff_frames:
            raise PtxValidationError(
                f"Clip {clip.name!r} range exceeds target WAV length ({eff_frames} frames)"
            )


def patch_relink_clip_on_buffer(
    ptx_buf: PtxBuffer,
    track_ref: TrackRef,
    start_sample: int,
    *,
    source_audio_path: str | Path,
    new_audio_path: str | Path,
    new_clip_name: str | None = None,
    replacement_audio_path: str | Path | None = None,
    clip_name: str | None = None,
    session_dir: str | Path | None = None,
    volume_serial_u32: int = 0x12345678,
    volume_label: str = "Audio",
) -> dict[str, Any]:
    """Clone *source_audio_path* to *new_audio_path* with fresh BWF identity and retarget only the selected placement."""
    target, status = inspect_relink_target(ptx_buf.session, track_ref, start_sample, clip_name=clip_name)
    if target is None or not status.supported:
        raise PtxValidationError(f"Cannot relink clip ({status.code}): {status.reason}")
    dst_path = Path(new_audio_path)
    if is_unsafe_local_path(dst_path):
        raise PtxValidationError(f"Refusing unsafe or network output audio path: {dst_path}")
    if dst_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing destination audio file: {dst_path}")
    new_stem = (new_clip_name if new_clip_name is not None else dst_path.stem).strip()
    if not new_stem or "\x00" in new_stem:
        raise PtxValidationError(f"Invalid new_clip_name: {new_clip_name!r}")

    _prevalidate_relink_audio(ptx_buf.session, target, source_audio_path, replacement_audio_path)
    bwf_meta = clone_protools_wav(
        source_audio_path, dst_path, new_stem=new_stem, replacement_audio_path=replacement_audio_path,
    )
    snapshot = bytes(ptx_buf.data)
    try:
        sess_sr = ptx_buf.session.info.sample_rate
        if sess_sr and bwf_meta.sample_rate != sess_sr:
            raise PtxValidationError(f"Cloned WAV sample rate {bwf_meta.sample_rate} != session {sess_sr}")
        for plc in target.placements:
            clip = ptx_buf.session.clips[plc.clip_index]
            if clip.start_sample + clip.length_samples > bwf_meta.length_samples:
                raise PtxValidationError(
                    f"Clip {clip.name!r} range exceeds cloned WAV length ({bwf_meta.length_samples} frames)"
                )
        new_af_idx, new_clip_ids = _apply_relink_buffer_mutations(
            ptx_buf, target, bwf_meta,
            dst_path=dst_path, new_stem=new_stem, start_sample=start_sample,
            session_dir=session_dir, volume_serial_u32=volume_serial_u32, volume_label=volume_label,
        )
    except BaseException:
        ptx_buf.replace_data(bytearray(snapshot))
        try:
            dst_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {
        "track": target.track.name,
        "start_sample": start_sample,
        "new_audio_file_index": new_af_idx,
        "new_audio_filename": dst_path.name,
        "new_audio_path": str(dst_path),
        "new_clip_indices": new_clip_ids,
        "file_id_hex": bwf_meta.file_id8.hex(),
        "umid_hex": bwf_meta.smpte_umid32.hex(),
    }


def patch_relink_clip(
    ptx_bytes: bytes,
    track_ref: TrackRef,
    start_sample: int,
    *,
    source_audio_path: str | Path,
    new_audio_path: str | Path,
    new_clip_name: str | None = None,
    replacement_audio_path: str | Path | None = None,
    clip_name: str | None = None,
    session_dir: str | Path | None = None,
    volume_serial_u32: int = 0x12345678,
    volume_label: str = "Audio",
) -> tuple[bytes, dict[str, Any]]:
    """Clone *source_audio_path* and relink the target placement in encrypted ``.ptx`` bytes."""
    created_paths: list[Path] = []

    def _op(buf: PtxBuffer) -> dict[str, Any]:
        info = patch_relink_clip_on_buffer(
            buf, track_ref, start_sample,
            source_audio_path=source_audio_path, new_audio_path=new_audio_path,
            new_clip_name=new_clip_name, replacement_audio_path=replacement_audio_path,
            clip_name=clip_name, session_dir=session_dir,
            volume_serial_u32=volume_serial_u32, volume_label=volume_label,
        )
        created_paths.append(Path(new_audio_path))
        return info

    try:
        return run_validated_bytes_patch(ptx_bytes, _op)
    except BaseException:
        for p in created_paths:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        raise
