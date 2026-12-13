"""Timeline, tempo/meter integration, musical bar/beat, and timecode conversion API for ``.ptx``."""

from __future__ import annotations

import bisect
from dataclasses import dataclass
import math
from typing import Protocol

from .._core.codec import format_timecode
from .._core.models import (
    FPS_CODE_MAP,
    FPS_EXACT_RATIOS,
    RC_BASE_MAP,
    TICKS_PER_QUARTER,
    PtxMarker,
    PtxMarkerRuler,
    PtxMeterEvent,
    PtxMidiPlacement,
    PtxNotFoundError,
    PtxPlaylist,
    PtxSessionInfo,
    PtxTempoEvent,
    PtxValidationError,
    PtxVideoClip,
    PtxVideoPlacement,
)
from .._core.units import samples_to_timecode_exact, timecode_to_samples_exact


class PtxTimelineSource(Protocol):
    """Minimal read-only session view needed by :class:`PtxTimeline`."""

    info: PtxSessionInfo
    tempo_events: list[PtxTempoEvent]
    meter_events: list[PtxMeterEvent]
    markers: list[PtxMarker]
    playlists: list[PtxPlaylist]
    midi_playlists: dict[str, list[PtxMidiPlacement]]
    video_clips: list[PtxVideoClip]
    video_playlists: dict[str, list[PtxVideoPlacement]]


class TimelineOverrideProxy:
    """Lightweight :class:`PtxTimelineSource` proxy for live tempo/meter/SR/FPS overrides."""

    def __init__(
        self,
        info: PtxSessionInfo,
        tempo_events: list[PtxTempoEvent],
        meter_events: list[PtxMeterEvent],
    ) -> None:
        self.info = info
        self.tempo_events = list(tempo_events)
        self.meter_events = list(meter_events)
        self.markers: list[PtxMarker] = []
        self.playlists: list[PtxPlaylist] = []
        self.midi_playlists: dict[str, list[PtxMidiPlacement]] = {}
        self.video_clips: list[PtxVideoClip] = []
        self.video_playlists: dict[str, list[PtxVideoPlacement]] = {}


@dataclass(frozen=True)
class PtxBarBeat:
    """Musical bar, beat, and remainder tick position (1-based bar and beat)."""

    bar: int
    beat: int
    ticks: int


class PtxTimeline:
    """Unified time-domain converter and ruler query interface for a :class:`PtxSession`."""

    def __init__(self, session: PtxTimelineSource):
        self._session = session
        self._tempo_cache_key: tuple[int, int, float] | None = None
        self._tempo_ticks: list[int] = []
        self._tempo_bpms: list[float] = []
        self._tempo_secs: list[float] = []
        self._meter_cache_key: tuple[int, int] | None = None
        self._meter_events_cached: list[PtxMeterEvent] = []
        self._meter_ticks: list[int] = []
        self._meter_bars: list[int] = []
        self._meter_bar_ticks: list[int] = []
        self._meter_beat_ticks: list[int] = []

    def __repr__(self) -> str:
        return (
            f"PtxTimeline(sr={self.sample_rate}, bpm={self.default_bpm:g}, "
            f"tempos={len(self._session.tempo_events)}, meters={len(self._session.meter_events)})"
        )

    @property
    def sample_rate(self) -> int:
        return self._session.info.sample_rate or 0

    @property
    def default_bpm(self) -> float:
        if self._session.tempo_events:
            bpm = self._session.tempo_events[0].bpm
            if math.isfinite(bpm) and bpm > 0:
                return bpm
        info_bpm = self._session.info.tempo_bpm
        return info_bpm if (info_bpm is not None and math.isfinite(info_bpm) and info_bpm > 0) else 120.0

    def samples_to_seconds(self, samples: int) -> float:
        sr = self.sample_rate
        return (samples / float(sr)) if sr > 0 else 0.0

    def seconds_to_samples(self, seconds: float) -> int:
        if not math.isfinite(seconds):
            raise PtxValidationError(f"seconds must be finite, got {seconds!r}")
        sr = self.sample_rate
        return round(seconds * sr) if sr > 0 else 0

    def _ensure_tempo_cache(self) -> tuple[list[int], list[float], list[float]]:
        evs = self._session.tempo_events
        key = (id(evs), len(evs), self.default_bpm)
        if self._tempo_cache_key == key:
            return self._tempo_ticks, self._tempo_bpms, self._tempo_secs
        raw = sorted(
            (ev for ev in evs if math.isfinite(ev.bpm) and ev.bpm > 0),
            key=lambda e: e.tick,
        )
        if not raw:
            ticks, bpms, secs = [0], [self.default_bpm], [0.0]
        else:
            ticks = [0 if raw[0].tick > 0 else raw[0].tick]
            bpms = [raw[0].bpm]
            secs = [0.0]
            start_idx = 0 if raw[0].tick > 0 else 1
            for ev in raw[start_idx:]:
                dt_ticks = max(0, ev.tick - ticks[-1])
                cum_s = secs[-1] + dt_ticks / float(TICKS_PER_QUARTER) * 60.0 / bpms[-1]
                ticks.append(ev.tick)
                bpms.append(ev.bpm)
                secs.append(cum_s)
        self._tempo_cache_key = key
        self._tempo_ticks, self._tempo_bpms, self._tempo_secs = ticks, bpms, secs
        return ticks, bpms, secs

    def _ensure_meter_cache(self) -> tuple[list[PtxMeterEvent], list[int], list[int], list[int], list[int]]:
        evs = self._session.meter_events
        key = (id(evs), len(evs))
        if self._meter_cache_key == key:
            return self._meter_events_cached, self._meter_ticks, self._meter_bars, self._meter_bar_ticks, self._meter_beat_ticks
        meters = self._normalized_meters()
        m_ticks: list[int] = []
        m_bars: list[int] = []
        m_bar_t: list[int] = []
        m_beat_t: list[int] = []
        cur_bar = 1
        for idx, cur in enumerate(meters):
            bar_t, beat_t = self._bar_and_beat_ticks(cur.numerator, cur.denominator)
            m_ticks.append(cur.tick)
            m_bars.append(cur_bar)
            m_bar_t.append(bar_t)
            m_beat_t.append(beat_t)
            if idx + 1 < len(meters):
                seg_ticks = max(0, meters[idx + 1].tick - cur.tick)
                cur_bar += (seg_ticks + bar_t - 1) // bar_t
        self._meter_cache_key = key
        self._meter_events_cached = meters
        self._meter_ticks, self._meter_bars, self._meter_bar_ticks, self._meter_beat_ticks = m_ticks, m_bars, m_bar_t, m_beat_t
        return meters, m_ticks, m_bars, m_bar_t, m_beat_t

    def _tempo_segments(self) -> list[tuple[int, float, float]]:
        ticks, bpms, secs = self._ensure_tempo_cache()
        return list(zip(ticks, bpms, secs))

    def tempo_at_tick(self, tick: int) -> float:
        ticks, bpms, _secs = self._ensure_tempo_cache()
        idx = max(0, bisect.bisect_right(ticks, tick) - 1)
        return bpms[idx]

    def meter_at_tick(self, tick: int) -> tuple[int, int]:
        meters, m_ticks, _bars, _bt, _beat_t = self._ensure_meter_cache()
        idx = max(0, bisect.bisect_right(m_ticks, tick) - 1)
        return meters[idx].numerator, meters[idx].denominator

    def ticks_to_seconds(self, tick: int) -> float:
        ticks, bpms, secs = self._ensure_tempo_cache()
        idx = max(0, bisect.bisect_right(ticks, tick) - 1)
        return secs[idx] + (tick - ticks[idx]) / float(TICKS_PER_QUARTER) * 60.0 / bpms[idx]

    def seconds_to_ticks(self, seconds: float) -> int:
        if not math.isfinite(seconds):
            raise PtxValidationError(f"seconds must be finite, got {seconds!r}")
        ticks, bpms, secs = self._ensure_tempo_cache()
        idx = max(0, bisect.bisect_right(secs, seconds) - 1)
        return ticks[idx] + round((seconds - secs[idx]) * bpms[idx] / 60.0 * TICKS_PER_QUARTER)

    def ticks_to_samples(self, tick: int) -> int:
        return self.seconds_to_samples(self.ticks_to_seconds(tick))

    def samples_to_ticks(self, samples: int) -> int:
        return self.seconds_to_ticks(self.samples_to_seconds(samples))

    def _scaled_start_frames(self) -> int:
        info = self._session.info
        if not info.start_frames or info.fps_code is None:
            return 0
        rc = info.fps_code
        rc_base = RC_BASE_MAP.get(rc, rc)
        tc_scale = (
            max(1, FPS_CODE_MAP[rc][1] // FPS_CODE_MAP[rc_base][1])
            if rc in FPS_CODE_MAP and rc_base in FPS_CODE_MAP
            else 1
        )
        return info.start_frames * tc_scale

    def seconds_to_timecode(self, seconds: float, *, include_session_start: bool = True) -> str:
        if not math.isfinite(seconds):
            return ""
        info = self._session.info
        if info.fps_code is None or not info.frame_rate or info.frame_rate <= 0:
            return ""
        base_frames = self._scaled_start_frames() if include_session_start else 0
        total_frames = base_frames + round(seconds * info.frame_rate)
        if total_frames < 0:
            return ""
        return format_timecode(total_frames, info.fps_code)

    def samples_to_timecode(self, samples: int, *, include_session_start: bool = True) -> str:
        info = self._session.info
        sr = self.sample_rate
        if info.fps_code in FPS_EXACT_RATIOS and sr > 0 and isinstance(samples, int) and not isinstance(samples, bool):
            if samples < 0:
                return ""
            base_frames = self._scaled_start_frames() if include_session_start else 0
            return samples_to_timecode_exact(samples, sr, info.fps_code, start_frames=base_frames)
        return self.seconds_to_timecode(
            self.samples_to_seconds(samples), include_session_start=include_session_start,
        )

    def timecode_to_samples(self, tc: str, *, include_session_start: bool = True) -> int:
        """Convert a SMPTE timecode string to integer audio samples using exact rational arithmetic."""
        info = self._session.info
        sr = self.sample_rate
        if info.fps_code is None or info.fps_code not in FPS_EXACT_RATIOS:
            raise PtxValidationError(f"Session has unsupported or missing fps_code: {info.fps_code!r}")
        if sr <= 0:
            raise PtxValidationError(f"Session has invalid sample_rate: {sr!r}")
        base_frames = self._scaled_start_frames() if include_session_start else 0
        return timecode_to_samples_exact(tc, sr, info.fps_code, start_frames=base_frames, is_duration=False)

    def duration_to_samples(self, tc: str) -> int:
        """Convert a SMPTE timecode duration (no drop-frame exclusions) to integer audio samples."""
        info = self._session.info
        sr = self.sample_rate
        if info.fps_code is None or info.fps_code not in FPS_EXACT_RATIOS:
            raise PtxValidationError(f"Session has unsupported or missing fps_code: {info.fps_code!r}")
        if sr <= 0:
            raise PtxValidationError(f"Session has invalid sample_rate: {sr!r}")
        return timecode_to_samples_exact(tc, sr, info.fps_code, is_duration=True)

    def _normalized_meters(self) -> list[PtxMeterEvent]:
        meters = sorted(self._session.meter_events, key=lambda m: m.tick)
        if not meters or meters[0].tick > 0:
            return [PtxMeterEvent(tick=0, numerator=4, denominator=4), *meters]
        return meters

    @staticmethod
    def _bar_and_beat_ticks(numerator: int, denominator: int) -> tuple[int, int]:
        den = max(1, denominator)
        beat_ticks = round(TICKS_PER_QUARTER * 4 / den)
        bar_ticks = max(1, beat_ticks * max(1, numerator))
        return bar_ticks, max(1, beat_ticks)

    def ticks_to_bar_beat(self, tick: int) -> PtxBarBeat:
        target = max(0, int(tick))
        _meters, m_ticks, m_bars, m_bar_t, m_beat_t = self._ensure_meter_cache()
        idx = max(0, bisect.bisect_right(m_ticks, target) - 1)
        delta = target - m_ticks[idx]
        bars_elapsed, rem_bar = divmod(delta, m_bar_t[idx])
        beat_idx, rem_tick = divmod(rem_bar, m_beat_t[idx])
        return PtxBarBeat(bar=m_bars[idx] + bars_elapsed, beat=beat_idx + 1, ticks=rem_tick)

    def bar_beat_to_ticks(self, bar: int, beat: int = 1, ticks: int = 0) -> int:
        if bar < 1 or beat < 1 or ticks < 0:
            raise PtxValidationError(f"Invalid musical position bar={bar}, beat={beat}, ticks={ticks}")
        _meters, m_ticks, m_bars, m_bar_t, m_beat_t = self._ensure_meter_cache()
        idx = max(0, bisect.bisect_right(m_bars, bar) - 1)
        return m_ticks[idx] + (bar - m_bars[idx]) * m_bar_t[idx] + (beat - 1) * m_beat_t[idx] + ticks

    def _marker_pos_to_seconds(self, marker: PtxMarker, raw_pos: int, precomputed: float | None) -> float:
        if precomputed is not None:
            return precomputed
        if marker.reference == "BarBeat":
            return self.ticks_to_seconds(raw_pos)
        return self.samples_to_seconds(raw_pos)

    def markers_in_range(self, start_sec: float, end_sec: float) -> list[PtxMarker]:
        out: list[PtxMarker] = []
        for marker in self._session.markers:
            m_sec = self._marker_pos_to_seconds(marker, marker.start_sample, marker.start_seconds)
            if start_sec <= m_sec <= end_sec:
                out.append(marker)
        return out

    def marker_by_number(self, number: int) -> PtxMarker | None:
        return next((m for m in self._session.markers if m.number == number), None)

    def marker_by_name(self, name: str) -> PtxMarker | None:
        exact = next((m for m in self._session.markers if m.name == name), None)
        if exact is not None:
            return exact
        low = name.lower()
        return next((m for m in self._session.markers if m.name.lower() == low), None)

    def markers_for_ruler(self, ruler: str | int) -> list[PtxMarker]:
        """Return non-track markers belonging to marker ruler *ruler* (ordinal ID or exact name)."""
        if isinstance(ruler, bool):
            raise PtxValidationError(f"Invalid marker ruler reference: {ruler!r}")
        if isinstance(ruler, int):
            target_id = ruler
        else:
            rulers: list[PtxMarkerRuler] = getattr(self._session, "marker_rulers", [])
            hit = next((r for r in rulers if r.name == ruler), None)
            if hit is None:
                raise PtxNotFoundError(f"Marker ruler {ruler!r} not found in session")
            target_id = hit.ruler_id
        return [m for m in self._session.markers if m.location != "Track" and m.ruler_id == target_id]

    def session_duration_seconds(self) -> float:
        max_sec = 0.0
        for pl in self._session.playlists:
            for plc in pl.placements:
                lc = plc.loop_count if (plc.loop_count and 1 < plc.loop_count < 0xFFFF_0000) else 1
                eff_len = plc.length_samples * lc
                end_smp = max(plc.end_sample, plc.start_sample + eff_len)
                max_sec = max(max_sec, self.samples_to_seconds(end_smp))
        for midi_list in self._session.midi_playlists.values():
            for mpl in midi_list:
                end_t = self.ticks_to_seconds(mpl.start_tick + mpl.length_ticks)
                max_sec = max(max_sec, end_t)
        fps = self._session.info.frame_rate
        vid_by_idx = {vc.index: vc for vc in self._session.video_clips}
        for vid_list in self._session.video_playlists.values():
            for vpl in vid_list:
                v_start = self.samples_to_seconds(vpl.start_sample)
                vc = vid_by_idx.get(vpl.clip_index)
                v_dur = (vc.length_frames / fps) if (vc and fps and fps > 0 and vc.length_frames > 0) else 0.0
                max_sec = max(max_sec, v_start + v_dur)
        for marker in self._session.markers:
            s_sec = self._marker_pos_to_seconds(marker, marker.start_sample, marker.start_seconds)
            e_sec = self._marker_pos_to_seconds(marker, marker.end_sample, marker.end_seconds)
            max_sec = max(max_sec, s_sec, e_sec)
        return round(max_sec, 6)
