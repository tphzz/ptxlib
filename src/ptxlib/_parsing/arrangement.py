"""Resolved timeline arrangement API joining clips, audio files, fades, compounds, MIDI, and video."""

from __future__ import annotations

import bisect
from dataclasses import dataclass, replace

from .._core.models import (
    PtxAudioFile,
    PtxClip,
    PtxClipGainCurve,
    PtxClipPlacement,
    PtxCompoundClip,
    PtxFade,
    PtxFadePlacement,
    PtxMidiChunk,
    PtxMidiClip,
    PtxMidiControlEvent,
    PtxMidiControlLane,
    PtxMidiNote,
    PtxSessionLike,
    PtxTimeConverter,
    PtxTrack,
    PtxValidationError,
    PtxWarpMarker,
)


@dataclass(frozen=True)
class ResolvedAudioEvent:
    """Fully joined audio clip placement on a track playlist channel."""

    track_name: str
    playlist_name: str
    channel: int
    clip_name: str
    audio_file: PtxAudioFile | None
    start_sample: int
    length_samples: int
    end_sample: int
    start_seconds: float
    duration_seconds: float
    source_offset_samples: int = 0
    sync_point_samples: int = 0
    playback_rate: float = 1.0
    warp_markers: tuple[PtxWarpMarker, ...] = ()
    clip_gain_db: float = 0.0
    clip_gain_curve: PtxClipGainCurve | None = None
    fade_in: PtxFade | None = None
    fade_out: PtxFade | None = None
    is_muted: bool = False
    is_covered: bool = False
    loop_count: int | None = None
    compound_group_name: str | None = None
    ara_plugin_name: str = ""
    ara_modification_uuid: str = ""


@dataclass(frozen=True)
class ResolvedMidiEvent:
    """Fully joined MIDI clip placement with notes and controllers projected onto timeline or clip ticks."""

    track_name: str
    clip_name: str
    start_tick: int
    length_ticks: int
    start_seconds: float
    duration_seconds: float
    is_muted: bool = False
    notes: tuple[PtxMidiNote, ...] = ()
    control_lanes: tuple[PtxMidiControlLane, ...] = ()


@dataclass(frozen=True)
class ResolvedVideoEvent:
    """Fully joined video clip placement on a video track."""

    track_name: str
    clip_name: str
    start_sample: int
    start_seconds: float
    offset_frames: int = 0
    length_frames: int = 0
    duration_seconds: float | None = None


def _resolve_track(session: PtxSessionLike, track_or_name: PtxTrack | str) -> PtxTrack | None:
    if isinstance(track_or_name, PtxTrack):
        return track_or_name
    return session.track_by_name(track_or_name)


def _select_playlist_data(
    session: PtxSessionLike,
    track: PtxTrack,
    playlist: str | None,
) -> tuple[str, list[PtxClipPlacement], list[PtxFadePlacement]]:
    if playlist is None:
        return track.name, track.clips, track.fade_placements
    low = playlist.lower()
    if low == track.name.lower():
        return track.name, track.clips, track.fade_placements
    for alt in track.alternate_playlists:
        if alt.name.lower() == low:
            return alt.name, alt.placements, alt.fade_placements
    trk_low = track.name.lower()
    for pl in session.playlists:
        if pl.name.lower() == low and pl.track_name.lower() in ("", trk_low):
            return pl.name, pl.placements, pl.fade_placements
    return playlist, [], []


@dataclass(frozen=True, slots=True)
class _AudioEventLookup:
    session: PtxSessionLike
    track_name: str
    pl_name: str
    audio_files_by_idx: dict[int, PtxAudioFile]
    curves_by_idx: dict[int, PtxClipGainCurve]


@dataclass(frozen=True, slots=True)
class _AudioEventPlacement:
    channel: int
    start_smp: int
    clip: PtxClip | None
    fallback_name: str
    fallback_len: int
    is_muted: bool
    is_covered: bool
    loop_count: int | None
    compound_group_name: str | None


def _build_audio_event(
    lookup: _AudioEventLookup,
    plc: _AudioEventPlacement,
) -> ResolvedAudioEvent:
    tl = lookup.session.timeline
    clip = plc.clip
    rate = clip.playback_rate if (clip and clip.playback_rate > 0) else 1.0
    base_len = (clip.timeline_length_samples or clip.length_samples) if clip else plc.fallback_len
    total_len = base_len * plc.loop_count if (plc.loop_count and 1 < plc.loop_count < 0xFFFF_0000) else base_len
    sync = round((clip.sync_point_samples if clip else 0) / rate)
    raw_start = plc.start_smp - sync
    src_off = clip.start_sample if clip else 0
    if raw_start < 0:
        head_trim = -raw_start
        adj_start = 0
        total_len = max(0, total_len - head_trim)
        src_off += round(head_trim * rate)
    else:
        adj_start = raw_start
    af = lookup.audio_files_by_idx.get(clip.audio_file_index) if (clip and clip.audio_file_index is not None) else None
    curve = lookup.curves_by_idx.get(clip.clip_gain_curve_index) if (clip and clip.clip_gain_curve_index >= 0) else None
    return ResolvedAudioEvent(
        track_name=lookup.track_name,
        playlist_name=lookup.pl_name,
        channel=plc.channel,
        clip_name=clip.name if clip else plc.fallback_name,
        audio_file=af,
        start_sample=adj_start,
        length_samples=total_len,
        end_sample=adj_start + total_len,
        start_seconds=round(tl.samples_to_seconds(adj_start), 6),
        duration_seconds=round(tl.samples_to_seconds(total_len), 6),
        source_offset_samples=src_off,
        sync_point_samples=sync,
        playback_rate=rate,
        warp_markers=tuple(clip.warp_markers) if clip else (),
        clip_gain_db=clip.gain_db if clip else 0.0,
        clip_gain_curve=curve,
        is_muted=plc.is_muted,
        is_covered=plc.is_covered,
        loop_count=plc.loop_count,
        compound_group_name=plc.compound_group_name,
        ara_plugin_name=clip.ara_plugin_name if clip else "",
        ara_modification_uuid=clip.ara_modification_uuid if clip else "",
    )


@dataclass(frozen=True, slots=True)
class _SessionLookupCache:
    key: tuple[int, ...]
    clips_by_idx: dict[int, PtxClip]
    comps_by_idx: dict[int, PtxCompoundClip]
    audio_files_by_idx: dict[int, PtxAudioFile]
    curves_by_idx: dict[int, PtxClipGainCurve]
    fades_by_idx: dict[int, PtxFade]
    midi_clips_by_idx: dict[int, PtxMidiClip]
    midi_chunks_by_idx: dict[int, PtxMidiChunk]


def _get_session_lookup_cache(session: PtxSessionLike) -> _SessionLookupCache:
    key = (
        len(session.clips), len(session.compound_clips), len(session.audio_files),
        len(session.clip_gain_curves), len(session.fades),
        len(session.midi_clips), len(session.midi_chunks),
    )
    cached: _SessionLookupCache | None = getattr(session, "_arrangement_lookup_cache", None)
    if cached is not None and cached.key == key:
        return cached
    built = _SessionLookupCache(
        key=key,
        clips_by_idx={c.index: c for c in session.clips},
        comps_by_idx={cp.index: cp for cp in session.compound_clips},
        audio_files_by_idx={af.index: af for af in session.audio_files},
        curves_by_idx={cg.index: cg for cg in session.clip_gain_curves},
        fades_by_idx={f.index: f for f in session.fades},
        midi_clips_by_idx={c.index: c for c in session.midi_clips},
        midi_chunks_by_idx={c.index: c for c in session.midi_chunks},
    )
    sess_dict = getattr(session, "__dict__", None)
    if isinstance(sess_dict, dict):
        sess_dict["_arrangement_lookup_cache"] = built
    return built


def _find_edge_match_bucketed(
    bucket: dict[tuple[int, int], list[int]],
    events: list[ResolvedAudioEvent],
    channel: int,
    targets: tuple[int, ...],
) -> int | None:
    best_idx: int | None = None
    best_key: tuple[int, int] | None = None
    for tgt in targets:
        for delta in (-2, -1, 0, 1, 2):
            cands = bucket.get((channel, tgt + delta))
            if not cands:
                continue
            dist = abs(delta)
            for idx in cands:
                key = (dist, 1 if events[idx].is_muted else 0)
                if best_key is None or key < best_key or (key == best_key and (best_idx is None or idx < best_idx)):
                    best_key = key
                    best_idx = idx
    return best_idx


def _attach_channel_fades(
    events: list[ResolvedAudioEvent],
    fade_placements: list[PtxFadePlacement],
    fades_by_idx: dict[int, PtxFade],
) -> list[ResolvedAudioEvent]:
    if not events or not fade_placements:
        return events
    updated = list(events)
    start_buckets: dict[tuple[int, int], list[int]] = {}
    end_buckets: dict[tuple[int, int], list[int]] = {}
    for idx, ev in enumerate(updated):
        start_buckets.setdefault((ev.channel, ev.start_sample), []).append(idx)
        end_buckets.setdefault((ev.channel, ev.end_sample), []).append(idx)
    for fpl in fade_placements:
        fade = fades_by_idx.get(fpl.fade_index)
        if fade is None:
            continue
        if fade.fade_type == "in":
            hit = _find_edge_match_bucketed(start_buckets, updated, fpl.channel, (fpl.start_sample,))
            if hit is not None:
                updated[hit] = replace(updated[hit], fade_in=fade)
        elif fade.fade_type == "out":
            targets = (fpl.start_sample, fpl.start_sample + fade.total_samples) if fade.total_samples > 0 else (fpl.start_sample,)
            hit = _find_edge_match_bucketed(end_buckets, updated, fpl.channel, targets)
            if hit is not None:
                updated[hit] = replace(updated[hit], fade_out=fade)
        elif fade.fade_type == "crossfade":
            post = max(0, fade.total_samples - fade.pre_samples)
            left_targets = (fpl.start_sample, fpl.start_sample + post) if post > 0 else (fpl.start_sample,)
            right_targets = (fpl.start_sample, max(0, fpl.start_sample - fade.pre_samples)) if fade.pre_samples > 0 else (fpl.start_sample,)
            left_i = _find_edge_match_bucketed(end_buckets, updated, fpl.channel, left_targets)
            right_i = _find_edge_match_bucketed(start_buckets, updated, fpl.channel, right_targets)
            if left_i is not None:
                updated[left_i] = replace(updated[left_i], fade_out=fade)
            if right_i is not None and right_i != left_i:
                updated[right_i] = replace(updated[right_i], fade_in=fade)
    return updated


def _trim_head(ev: ResolvedAudioEvent, trim_samples: int, session: PtxSessionLike) -> ResolvedAudioEvent | None:
    if trim_samples <= 0:
        raise ValueError(f"trim_samples must be positive, got {trim_samples}")
    new_len = ev.length_samples - trim_samples
    if new_len <= 0:
        return None
    new_start = ev.start_sample + trim_samples
    new_off = ev.source_offset_samples + round(trim_samples * ev.playback_rate)
    tl = session.timeline
    return replace(
        ev, start_sample=new_start, length_samples=new_len, end_sample=new_start + new_len,
        start_seconds=round(tl.samples_to_seconds(new_start), 6),
        duration_seconds=round(tl.samples_to_seconds(new_len), 6),
        source_offset_samples=new_off, fade_in=None,
    )


def _trim_tail(ev: ResolvedAudioEvent, new_end: int, session: PtxSessionLike) -> ResolvedAudioEvent | None:
    new_len = new_end - ev.start_sample
    if new_len <= 0:
        return None
    tl = session.timeline
    return replace(
        ev, length_samples=new_len, end_sample=new_end,
        duration_seconds=round(tl.samples_to_seconds(new_len), 6), fade_out=None,
    )


def _subtract_interval(
    victim: ResolvedAudioEvent, cut_start: int, cut_end: int, session: PtxSessionLike,
) -> list[ResolvedAudioEvent]:
    pieces: list[ResolvedAudioEvent] = []
    if victim.start_sample < cut_start:
        head = _trim_tail(victim, cut_start, session)
        if head is not None:
            pieces.append(head)
    if cut_end < victim.end_sample:
        tail = _trim_head(victim, cut_end - victim.start_sample, session)
        if tail is not None:
            pieces.append(tail)
    return pieces


def _resolve_pair_overlap(
    seg_item: tuple[int, ResolvedAudioEvent],
    cand_item: tuple[int, ResolvedAudioEvent],
    session: PtxSessionLike,
) -> tuple[list[tuple[int, ResolvedAudioEvent]], list[tuple[int, ResolvedAudioEvent]]]:
    seg_orig, seg = seg_item
    cand_orig, cand = cand_item
    ov_start = max(seg.start_sample, cand.start_sample)
    ov_end = min(seg.end_sample, cand.end_sample)
    ov = ov_end - ov_start
    if ov <= 2:
        return [seg_item], [cand_item]
    if seg.start_sample <= cand.start_sample:
        xf_allow = min(seg.fade_out.total_samples if seg.fade_out else 0, cand.fade_in.total_samples if cand.fade_in else 0)
    else:
        xf_allow = min(cand.fade_out.total_samples if cand.fade_out else 0, seg.fade_in.total_samples if seg.fade_in else 0)
    if ov <= xf_allow + 2:
        return [seg_item], [cand_item]
    cand_wins = seg.is_covered or (not cand.is_covered and cand_orig != seg_orig)
    if cand_wins:
        return [(seg_orig, p) for p in _subtract_interval(seg, cand.start_sample, cand.end_sample, session)], [cand_item]
    return [seg_item], [(cand_orig, p) for p in _subtract_interval(cand, seg.start_sample, seg.end_sample, session)]


def _insert_resolved_event(
    resolved: list[tuple[int, ResolvedAudioEvent]], curr: ResolvedAudioEvent, session: PtxSessionLike,
) -> None:
    pending: list[tuple[int, ResolvedAudioEvent]] = [(curr.start_sample, curr)]
    next_resolved: list[tuple[int, ResolvedAudioEvent]] = []
    for seg_item in resolved:
        seg_pieces: list[tuple[int, ResolvedAudioEvent]] = [seg_item]
        next_pending: list[tuple[int, ResolvedAudioEvent]] = []
        for cand_item in pending:
            cand_pieces: list[tuple[int, ResolvedAudioEvent]] = [cand_item]
            updated_segs: list[tuple[int, ResolvedAudioEvent]] = []
            for sp in seg_pieces:
                new_cand_pieces: list[tuple[int, ResolvedAudioEvent]] = []
                cur_sp_list = [sp]
                for cp in cand_pieces:
                    next_sp_list: list[tuple[int, ResolvedAudioEvent]] = []
                    for cur_sp in cur_sp_list:
                        s_out, c_out = _resolve_pair_overlap(cur_sp, cp, session)
                        next_sp_list.extend(s_out)
                        new_cand_pieces.extend(c_out)
                    cur_sp_list = next_sp_list
                updated_segs.extend(cur_sp_list)
                cand_pieces = new_cand_pieces
            seg_pieces = updated_segs
            next_pending.extend(cand_pieces)
        next_resolved.extend(seg_pieces)
        pending = next_pending
    next_resolved.extend(pending)
    next_resolved.sort(key=lambda item: item[1].start_sample)
    resolved[:] = next_resolved


def _trim_channel_overlaps(events: list[ResolvedAudioEvent], session: PtxSessionLike) -> list[ResolvedAudioEvent]:
    by_ch: dict[int, list[ResolvedAudioEvent]] = {}
    for ev in events:
        by_ch.setdefault(ev.channel, []).append(ev)
    result: list[ResolvedAudioEvent] = []
    for ch_events in by_ch.values():
        muted = [e for e in ch_events if e.is_muted]
        live = sorted(
            (e for e in ch_events if not e.is_muted),
            key=lambda e: (e.start_sample, 0 if e.is_covered else 1, e.end_sample),
        )
        resolved: list[tuple[int, ResolvedAudioEvent]] = []
        for curr in live:
            _insert_resolved_event(resolved, curr, session)
        result.extend(ev for _, ev in resolved)
        result.extend(muted)
    result.sort(key=lambda e: (e.channel, e.start_sample))
    return result


def _rescale_sample(val: int, src_sr: int, dst_sr: int) -> int:
    if val <= 0:
        return 0
    return (val * dst_sr * 2 + src_sr) // (2 * src_sr)


def _rescale_fade(fade: PtxFade | None, src_sr: int, dst_sr: int) -> PtxFade | None:
    if fade is None:
        return None
    return replace(
        fade,
        pre_samples=_rescale_sample(fade.pre_samples, src_sr, dst_sr),
        total_samples=_rescale_sample(fade.total_samples, src_sr, dst_sr),
    )


def _rescale_audio_event(ev: ResolvedAudioEvent, src_sr: int, dst_sr: int) -> ResolvedAudioEvent:
    new_start = _rescale_sample(ev.start_sample, src_sr, dst_sr)
    new_len = _rescale_sample(ev.length_samples, src_sr, dst_sr)
    new_off = _rescale_sample(ev.source_offset_samples, src_sr, dst_sr)
    new_sync = _rescale_sample(ev.sync_point_samples, src_sr, dst_sr)
    return replace(
        ev,
        start_sample=new_start,
        length_samples=new_len,
        end_sample=new_start + new_len,
        start_seconds=round(new_start / float(dst_sr), 6),
        duration_seconds=round(new_len / float(dst_sr), 6),
        source_offset_samples=new_off,
        sync_point_samples=new_sync,
        fade_in=_rescale_fade(ev.fade_in, src_sr, dst_sr),
        fade_out=_rescale_fade(ev.fade_out, src_sr, dst_sr),
    )


def resolve_audio_events(
    session: PtxSessionLike,
    track_or_name: PtxTrack | str,
    *,
    playlist: str | None = None,
    expand_compounds: bool = True,
    attach_fades: bool = True,
    trim_overlaps: bool = False,
    include_muted: bool = True,
    max_loop_expansions: int = 1024,
    target_sample_rate: int | None = None,
) -> list[ResolvedAudioEvent]:
    """Join placements, clips, files, fades, clip gain, and compound clips for one track."""
    if target_sample_rate is not None and (
        isinstance(target_sample_rate, bool)
        or not isinstance(target_sample_rate, int)
        or target_sample_rate <= 0
    ):
        raise PtxValidationError(f"target_sample_rate must be a positive int, got {target_sample_rate!r}")
    track = _resolve_track(session, track_or_name)
    if track is None:
        return []
    pl_name, placements, fade_placements = _select_playlist_data(session, track, playlist)
    cache = _get_session_lookup_cache(session)
    clips_by_idx = cache.clips_by_idx
    comps_by_idx = cache.comps_by_idx
    lookup = _AudioEventLookup(
        session=session, track_name=track.name, pl_name=pl_name,
        audio_files_by_idx=cache.audio_files_by_idx,
        curves_by_idx=cache.curves_by_idx,
    )
    loop_cap = max(1, int(max_loop_expansions))
    events: list[ResolvedAudioEvent] = []
    for plc in placements:
        if plc.is_compound and expand_compounds and plc.clip_index in comps_by_idx:
            comp = comps_by_idx[plc.clip_index]
            stride = comp.length_samples or plc.length_samples
            raw_loops = plc.loop_count if (plc.loop_count and plc.loop_count > 0) else 1
            loops = 1 if (raw_loops >= 0xFFFF_0000 or stride <= 0) else min(raw_loops, loop_cap)
            for loop_i in range(loops):
                for mem in comp.members:
                    ev_muted = plc.is_muted or mem.is_muted
                    if not include_muted and ev_muted:
                        continue
                    pos = max(0, plc.start_sample + loop_i * stride + (mem.start_sample - comp.offset_samples))
                    events.append(_build_audio_event(
                        lookup,
                        _AudioEventPlacement(
                            plc.channel, pos, clips_by_idx.get(mem.clip_index),
                            f"clip_{mem.clip_index}", 0, ev_muted, plc.is_covered or mem.is_covered, None, comp.name,
                        ),
                    ))
            continue
        if not include_muted and plc.is_muted:
            continue
        clip_obj = None if plc.is_compound else clips_by_idx.get(plc.clip_index)
        events.append(_build_audio_event(
            lookup,
            _AudioEventPlacement(
                plc.channel, plc.start_sample, clip_obj, plc.clip_name, plc.length_samples,
                plc.is_muted, plc.is_covered, plc.loop_count, plc.clip_name if plc.is_compound else None,
            ),
        ))
    if attach_fades:
        events = _attach_channel_fades(events, fade_placements, cache.fades_by_idx)
    if trim_overlaps:
        events = _trim_channel_overlaps(events, session)
    src_sr = session.info.sample_rate
    if target_sample_rate is not None and src_sr > 0 and target_sample_rate != src_sr:
        events = [_rescale_audio_event(ev, src_sr, target_sample_rate) for ev in events]
    events.sort(key=lambda e: (e.channel, e.start_sample))
    return events


def _chunk_sorted_notes_and_lanes(
    chunk: PtxMidiChunk,
) -> tuple[list[PtxMidiNote], list[int], list[tuple[PtxMidiControlLane, list[PtxMidiControlEvent], list[int]]]]:
    key = (len(chunk.notes), len(chunk.control_lanes))
    cached = getattr(chunk, "_arr_midi_index", None)
    if cached is not None and cached[0] == key:
        return cached[1], cached[2], cached[3]
    notes_s = sorted(chunk.notes, key=lambda n: n.tick)
    note_ticks = [n.tick for n in notes_s]
    lanes_s: list[tuple[PtxMidiControlLane, list[PtxMidiControlEvent], list[int]]] = []
    for lane in chunk.control_lanes:
        evs_s = sorted(lane.events, key=lambda e: e.tick)
        lanes_s.append((lane, evs_s, [e.tick for e in evs_s]))
    chunk_dict = getattr(chunk, "__dict__", None)
    if isinstance(chunk_dict, dict):
        chunk_dict["_arr_midi_index"] = (key, notes_s, note_ticks, lanes_s)
    return notes_s, note_ticks, lanes_s


def _build_resolved_midi_event(
    track_name: str,
    start_tick: int,
    mclip: PtxMidiClip | None,
    chunk: PtxMidiChunk | None,
    *,
    fallback_name: str,
    fallback_len: int,
    is_muted: bool,
    absolute_ticks: bool,
    tl: PtxTimeConverter,
) -> ResolvedMidiEvent:
    rstart = mclip.start_tick if mclip else 0
    rlen = mclip.length_ticks if mclip else fallback_len
    rend = rstart + rlen
    base_shift = start_tick if absolute_ticks else 0
    notes: list[PtxMidiNote] = []
    lanes: list[PtxMidiControlLane] = []
    if chunk is not None:
        notes_s, note_ticks, lanes_s = _chunk_sorted_notes_and_lanes(chunk)
        lo = bisect.bisect_left(note_ticks, rstart)
        hi = bisect.bisect_left(note_ticks, rend)
        for nt in notes_s[lo:hi]:
            dur = min(nt.duration_ticks, rend - nt.tick)
            notes.append(PtxMidiNote(max(0, base_shift + (nt.tick - rstart)), nt.pitch, dur, nt.velocity))
        for lane, evs_s, ev_ticks in lanes_s:
            elo = bisect.bisect_left(ev_ticks, rstart)
            ehi = bisect.bisect_left(ev_ticks, rend)
            if elo < ehi:
                evs = [PtxMidiControlEvent(max(0, base_shift + (ev.tick - rstart)), ev.value) for ev in evs_s[elo:ehi]]
                lanes.append(PtxMidiControlLane(lane.lane_type_code, lane.lane_type, lane.controller_number, evs))
    t0 = tl.ticks_to_seconds(start_tick)
    t1 = tl.ticks_to_seconds(start_tick + rlen) if rlen > 0 else t0
    return ResolvedMidiEvent(
        track_name, mclip.name if mclip else fallback_name, start_tick, rlen,
        round(t0, 6), round(max(0.0, t1 - t0), 6), is_muted,
        tuple(notes), tuple(lanes),
    )


def resolve_midi_events(
    session: PtxSessionLike,
    track_or_name: PtxTrack | str,
    *,
    absolute_ticks: bool = True,
    include_muted: bool = True,
    expand_compounds: bool = True,
    max_loop_expansions: int = 1024,
) -> list[ResolvedMidiEvent]:
    """Join MIDI placements, MIDI clips, compound MIDI clips, and MIDI chunks with clipped notes/CCs."""
    track = _resolve_track(session, track_or_name)
    if track is None:
        return []
    cache = _get_session_lookup_cache(session)
    clips_by_idx = cache.midi_clips_by_idx
    chunks_by_idx = cache.midi_chunks_by_idx
    comps_by_idx = cache.comps_by_idx
    tl = session.timeline
    loop_cap = max(1, int(max_loop_expansions))
    out: list[ResolvedMidiEvent] = []
    for mpl in track.midi_clips:
        if mpl.is_compound and expand_compounds and mpl.clip_index in comps_by_idx:
            comp = comps_by_idx[mpl.clip_index]
            stride = comp.length_samples or mpl.length_ticks
            raw_loops = mpl.clip_loop.count if (mpl.clip_loop and mpl.clip_loop.count > 0) else 1
            loops = 1 if (raw_loops >= 0xFFFF_0000 or stride <= 0) else min(raw_loops, loop_cap)
            comp_off = comp.offset_samples if comp.offset_samples < 500_000_000_000 else max(0, comp.offset_samples - 1_000_000_000_000)
            for loop_i in range(loops):
                for mem in comp.midi_members:
                    ev_muted = mpl.is_muted or mem.is_muted
                    if not include_muted and ev_muted:
                        continue
                    mc = clips_by_idx.get(mem.clip_index)
                    ch = chunks_by_idx.get(mc.chunk_index) if mc else None
                    pos = max(0, mpl.start_tick + loop_i * stride + (mem.start_sample - comp_off))
                    out.append(_build_resolved_midi_event(
                        track.name, pos, mc, ch, fallback_name=f"midi_clip_{mem.clip_index}",
                        fallback_len=0, is_muted=ev_muted, absolute_ticks=absolute_ticks, tl=tl,
                    ))
            continue
        if not include_muted and mpl.is_muted:
            continue
        mclip = None if mpl.is_compound else clips_by_idx.get(mpl.clip_index)
        chunk = chunks_by_idx.get(mclip.chunk_index) if mclip else None
        out.append(_build_resolved_midi_event(
            track.name, mpl.start_tick, mclip, chunk, fallback_name=mpl.clip_name,
            fallback_len=mpl.length_ticks, is_muted=mpl.is_muted, absolute_ticks=absolute_ticks, tl=tl,
        ))
    out.sort(key=lambda e: e.start_tick)
    return out


def resolve_video_events(session: PtxSessionLike, track_or_name: PtxTrack | str) -> list[ResolvedVideoEvent]:
    """Join video placements and video clips for a video track."""
    track = _resolve_track(session, track_or_name)
    if track is None:
        return []
    clips_by_idx = {c.index: c for c in session.video_clips}
    tl = session.timeline
    fps = session.info.frame_rate
    out: list[ResolvedVideoEvent] = []
    for vpl in track.video_clips:
        vc = clips_by_idx.get(vpl.clip_index)
        off_f = vc.offset_frames if vc else 0
        len_f = vc.length_frames if vc else 0
        dur = round(len_f / fps, 6) if (fps and fps > 0 and len_f > 0) else None
        out.append(
            ResolvedVideoEvent(
                track.name, vpl.clip_name, vpl.start_sample,
                round(tl.samples_to_seconds(vpl.start_sample), 6),
                off_f, len_f, dur,
            )
        )
    out.sort(key=lambda e: e.start_sample)
    return out
