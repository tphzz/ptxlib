"""Pure read-only media relink verification, preflight, and placeholder synthesis (L2R)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
import struct

from .._core.audio_media import probe_audio_header, write_placeholder_aiff, write_placeholder_wav
from .._core.codec import find_subchunk_spans
from .._core.io import is_safe_basename, is_unsafe_local_path
from .._core.models import (
    PtxAudioFile,
    PtxClipPlacement,
    PtxGeneratedAudioReport,
    PtxNotFoundError,
    PtxRelinkIssue,
    PtxRelinkReport,
    PtxRelinkWriteStatus,
    PtxSessionLike,
    PtxTrack,
    PtxValidationError,
    TrackRef,
)


@dataclass(frozen=True)
class RelinkTarget:
    """Validated target track, channel placements, and audio file index for clip relinking."""

    track: PtxTrack
    placements: tuple[PtxClipPlacement, ...]
    audio_file_index: int


def _is_within_dirs(candidate: Path, resolved_dirs: Sequence[Path]) -> bool:
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, ValueError):
        return False
    for root in resolved_dirs:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _find_audio_on_disk(
    af: PtxAudioFile,
    search_dirs: Sequence[Path],
    *,
    allow_external_paths: bool = False,
) -> Path | None:
    resolved_dirs: list[Path] = []
    for d in search_dirs:
        try:
            resolved_dirs.append(d.resolve(strict=False))
        except OSError:
            continue
    if af.path and not is_unsafe_local_path(af.path):
        p = Path(af.path)
        if (allow_external_paths or _is_within_dirs(p, resolved_dirs)) and _safe_is_file(p):
            return p
    if not is_safe_basename(af.filename):
        return None
    for root in search_dirs:
        for cand in (root / af.filename, root / "Audio Files" / af.filename):
            if _is_within_dirs(cand, resolved_dirs) and _safe_is_file(cand):
                return cand
    return None


def relink_check_session(
    sess: PtxSessionLike,
    search_dir: str | Path | None = None,
    *,
    search_dirs: Sequence[str | Path] = (),
    allow_external_paths: bool = False,
) -> PtxRelinkReport:
    """Verify audio files referenced by *sess* exist on disk and match format/clip bounds."""
    dirs: list[Path] = []
    if search_dir is not None:
        dirs.append(Path(search_dir))
    dirs.extend(Path(d) for d in search_dirs)
    if sess.info.file_path:
        dirs.insert(0, Path(sess.info.file_path).parent)
    if sess.info.session_root and not is_unsafe_local_path(sess.info.session_root):
        cand_root = Path(sess.info.session_root)
        if allow_external_paths:
            dirs.append(cand_root)
        else:
            trusted_resolved: list[Path] = []
            for d in dirs:
                try:
                    trusted_resolved.append(d.resolve(strict=False))
                except OSError:
                    continue
            if _is_within_dirs(cand_root, trusted_resolved):
                dirs.append(cand_root)

    matched: dict[str, Path] = {}
    issues: list[PtxRelinkIssue] = []
    disk_frames: dict[int, int] = {}

    for af in sess.audio_files:
        found = _find_audio_on_disk(af, dirs, allow_external_paths=allow_external_paths)
        if found is None:
            issues.append(PtxRelinkIssue(af.filename, "missing", f"File {af.filename!r} not found in search dirs"))
            continue
        matched[af.filename] = found
        if found.suffix.lower() in (".wav", ".bwf", ".aif", ".aiff", ".aifc"):
            try:
                hdr = probe_audio_header(found)
            except OSError as exc:
                issues.append(PtxRelinkIssue(af.filename, "corrupt_audio", f"Could not read {found}: {exc}"))
                continue
            if hdr is None:
                issues.append(PtxRelinkIssue(af.filename, "corrupt_audio", f"Malformed audio header: {found}"))
                continue
            sr, ch, bd, frames = hdr
            disk_frames[af.index] = frames
            if af.sample_rate and sr != af.sample_rate:
                issues.append(PtxRelinkIssue(af.filename, "format_mismatch", f"Sample rate {sr} != session {af.sample_rate}"))
            if af.channels and ch != af.channels:
                issues.append(PtxRelinkIssue(af.filename, "format_mismatch", f"Channels {ch} != expected {af.channels}"))
            if af.bit_depth and bd != af.bit_depth:
                issues.append(PtxRelinkIssue(af.filename, "format_mismatch", f"Bit depth {bd} != expected {af.bit_depth}"))

    for clip in sess.clips:
        if clip.audio_file_index is not None and clip.audio_file_index in disk_frames:
            avail = disk_frames[clip.audio_file_index]
            if clip.start_sample + clip.length_samples > avail:
                issues.append(
                    PtxRelinkIssue(
                        clip.audio_file_name or clip.name,
                        "clip_out_of_bounds",
                        f"Clip {clip.name!r} [{clip.start_sample}..{clip.start_sample + clip.length_samples}) exceeds {avail} frames",
                    )
                )

    return PtxRelinkReport(
        ok=(len(issues) == 0),
        checked_files=len(sess.audio_files),
        matched_files=matched,
        issues=tuple(issues),
    )


def _resolve_placeholder_target_dir(sess: PtxSessionLike, output_dir: str | Path | None) -> Path:
    if output_dir is not None:
        target_dir = Path(output_dir)
    elif sess.info.file_path:
        target_dir = Path(sess.info.file_path).parent / "Audio Files"
    else:
        raise PtxValidationError("output_dir is required for in-memory sessions without file_path")
    if is_unsafe_local_path(target_dir):
        raise PtxValidationError(f"Refusing unsafe or network output directory: {target_dir}")
    return target_dir


def generate_missing_audio_session(
    sess: PtxSessionLike,
    output_dir: str | Path | None = None,
    *,
    search_dirs: Sequence[str | Path] = (),
    mode: str = "silence",
    frequency_hz: float = 1000.0,
    gain_db: float = -18.0,
    dry_run: bool = False,
    overwrite: bool = False,
) -> PtxGeneratedAudioReport:
    """Synthesize placeholder WAV/AIFF files for missing audio referenced by *sess*."""
    target_dir = _resolve_placeholder_target_dir(sess, output_dir)
    report = relink_check_session(sess, target_dir, search_dirs=search_dirs)
    max_clip_end: dict[int, int] = defaultdict(int)
    for clip in sess.clips:
        if clip.audio_file_index is not None:
            end_s = clip.start_sample + clip.length_samples
            if end_s > max_clip_end[clip.audio_file_index]:
                max_clip_end[clip.audio_file_index] = end_s

    created: list[Path] = []
    skipped_existing: list[str] = []
    skipped_unsupported: list[str] = []
    seen_names: set[str] = set()
    for af in sess.audio_files:
        if not is_safe_basename(af.filename):
            skipped_unsupported.append(af.filename)
            continue
        ext = Path(af.filename).suffix.lower()
        if ext not in (".wav", ".bwf", ".aif", ".aiff"):
            skipped_unsupported.append(af.filename)
            continue
        name_key = af.filename.lower()
        if name_key in seen_names:
            continue
        seen_names.add(name_key)
        dest = target_dir / af.filename
        if not overwrite and (af.filename in report.matched_files or dest.is_file()):
            skipped_existing.append(af.filename)
            continue
        sr = af.sample_rate or sess.info.sample_rate or 48000
        ch = af.channels or 1
        bd = af.bit_depth or sess.info.bit_depth or 24
        frames = max(af.length_samples, max_clip_end.get(af.index, 0))
        if frames <= 0:
            frames = sr
        if not dry_run:
            if ext in (".wav", ".bwf"):
                wav_bd = bd if bd in (16, 24, 32) else 24
                write_placeholder_wav(
                    dest, sample_rate=sr, channels=ch, bit_depth=wav_bd, frames=frames,
                    mode=mode, frequency_hz=frequency_hz, gain_db=gain_db, stem=Path(af.filename).stem,
                )
            else:
                aif_bd = bd if bd in (16, 24) else 24
                write_placeholder_aiff(
                    dest, sample_rate=sr, channels=ch, bit_depth=aif_bd, frames=frames,
                    mode=mode, frequency_hz=frequency_hz, gain_db=gain_db,
                )
        created.append(dest)
    return PtxGeneratedAudioReport(
        output_dir=target_dir,
        created_files=tuple(created),
        skipped_existing=tuple(skipped_existing),
        skipped_unsupported=tuple(skipped_unsupported),
        dry_run=dry_run,
    )


def _match_placement_name(plc_name: str, filter_name: str | None) -> bool:
    if filter_name is None:
        return True
    low = plc_name.lower()
    needle = filter_name.strip().lower()
    return low == needle or low.startswith(f"{needle}.")


def _validate_relink_chunks(
    session: PtxSessionLike,
    track_name: str,
    placements: Sequence[PtxClipPlacement],
    af_idx: int,
) -> PtxRelinkWriteStatus:
    c1004 = session.chunk_map.get(0x1004)
    c262a = session.chunk_map.get(0x262A)
    c1054 = session.chunk_map.get(0x1054)
    if c1004 is None or c262a is None or c1054 is None:
        return PtxRelinkWriteStatus(False, "missing_media_chunks", "Session missing 0x1004, 0x262A, or 0x1054", track_name=track_name)
    spans29 = find_subchunk_spans(c262a.raw, 0x2629)
    for p in placements:
        if not (0 <= p.clip_index < len(spans29)):
            return PtxRelinkWriteStatus(False, "corrupt_262a", f"Clip index {p.clip_index} missing in 0x262A", track_name=track_name)
        raw29 = spans29[p.clip_index][1]
        s28 = find_subchunk_spans(raw29, 0x2628)
        if not s28:
            return PtxRelinkWriteStatus(False, "missing_2628", f"Clip {p.clip_index} missing 0x2628 core", track_name=track_name)
        after_off = s28[0][0] + len(s28[0][1])
        if after_off + 6 > len(raw29) or struct.unpack_from("<I", raw29, after_off)[0] != af_idx:
            return PtxRelinkWriteStatus(
                False, "unsupported_2629_layout", f"Clip {p.clip_index} 0x2629 audio_file_index layout unsupported",
                track_name=track_name, clip_index=p.clip_index, audio_file_index=af_idx,
            )
    s1003 = find_subchunk_spans(c1004.raw, 0x1003)
    if not (0 <= af_idx < len(s1003)) or not find_subchunk_spans(s1003[af_idx][1], 0x2106):
        return PtxRelinkWriteStatus(
            False, "unsupported_1003_layout", f"Audio file {af_idx} missing 0x1003/0x2106 structure",
            track_name=track_name, clip_index=placements[0].clip_index, audio_file_index=af_idx,
        )
    return PtxRelinkWriteStatus(
        True, "ok", "Clip placement is eligible for BWF/PTX relink",
        track_name=track_name, clip_index=placements[0].clip_index, audio_file_index=af_idx,
    )


def inspect_relink_target(
    session: PtxSessionLike,
    track_ref: TrackRef,
    start_sample: int,
    *,
    clip_name: str | None = None,
) -> tuple[RelinkTarget | None, PtxRelinkWriteStatus]:
    """Validate and resolve a clip placement target for relinking."""
    try:
        trk = session.track(track_ref)
    except (PtxNotFoundError, PtxValidationError):
        return None, PtxRelinkWriteStatus(False, "track_not_found", f"Track {track_ref!r} not found")
    if trk.track_type != "Audio":
        return None, PtxRelinkWriteStatus(
            False, "unsupported_track_type", f"Track {trk.name!r} is {trk.track_type}, expected Audio", track_name=trk.name,
        )
    if isinstance(start_sample, bool) or not isinstance(start_sample, int) or start_sample < 0:
        return None, PtxRelinkWriteStatus(False, "invalid_start_sample", f"Invalid start_sample: {start_sample!r}", track_name=trk.name)
    matched = sorted(
        [p for p in trk.clips if p.start_sample == start_sample and _match_placement_name(p.clip_name, clip_name)],
        key=lambda p: p.channel,
    )
    if not matched:
        return None, PtxRelinkWriteStatus(
            False, "clip_not_found", f"No clip placement at sample {start_sample} on track {trk.name!r}", track_name=trk.name,
        )
    if any(p.is_compound for p in matched):
        return None, PtxRelinkWriteStatus(
            False, "compound_clip_unsupported", "Compound clip groups cannot be relinked directly; dissolve first", track_name=trk.name,
        )
    ch_seen: set[int] = set()
    for p in matched:
        if p.channel in ch_seen:
            return None, PtxRelinkWriteStatus(
                False, "ambiguous_placement", f"Multiple clip placements share channel {p.channel} at sample {start_sample}", track_name=trk.name,
            )
        ch_seen.add(p.channel)
    af_indices: set[int] = set()
    for p in matched:
        if not (0 <= p.clip_index < len(session.clips)):
            return None, PtxRelinkWriteStatus(False, "invalid_clip_index", f"Clip index {p.clip_index} out of range", track_name=trk.name)
        clip = session.clips[p.clip_index]
        if clip.audio_file_index is None or not (0 <= clip.audio_file_index < len(session.audio_files)):
            return None, PtxRelinkWriteStatus(
                False, "missing_audio_file", f"Clip {clip.name!r} has no valid audio file reference", track_name=trk.name, clip_index=p.clip_index,
            )
        af_indices.add(clip.audio_file_index)
    if len(af_indices) != 1:
        return None, PtxRelinkWriteStatus(
            False, "split_multi_file_unsupported", "Multi-channel placement references multiple audio files", track_name=trk.name,
        )
    af_idx = next(iter(af_indices))
    status = _validate_relink_chunks(session, trk.name, matched, af_idx)
    if not status.supported:
        return None, status
    return RelinkTarget(trk, tuple(matched), af_idx), status


def get_relink_write_status(
    session: PtxSessionLike,
    track_ref: TrackRef,
    start_sample: int,
    *,
    clip_name: str | None = None,
) -> PtxRelinkWriteStatus:
    """Run read-only preflight verifying whether the placement at ``(track_ref, start_sample)`` can be relinked."""
    _target, status = inspect_relink_target(session, track_ref, start_sample, clip_name=clip_name)
    return status
