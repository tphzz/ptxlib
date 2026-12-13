"""Tests for Phase 1: exact rational timecode, drop-frame validation, compact crossfades, v4/-inf Clip Gain, and fade-link flags."""

from __future__ import annotations

from fractions import Fraction
import json
from pathlib import Path
import struct

import pytest

from ptxlib import (
    PtxBuffer,
    PtxCorruptFileError,
    PtxSession,
    PtxSessionBuilder,
    PtxValidationError,
    resolve_audio_events,
    samples_to_timecode_exact,
    timecode_to_samples_exact,
    verify_directory_0002,
)
from ptxlib.constants import CLIP_GAIN_NEG_INF_BYTES, CLIP_GAIN_NEG_INF_DB, FPS_EXACT_RATIOS
from ptxlib.patches import patch_clip_gains
from ptxlib._core.codec import find_subchunk_spans
from ptxlib._parsing.parser_timeline import parse_fades_2630
from ptxlib._writing.chunks import serialize_clip_core_2628_dims
from ptxlib._writing.primitives import build_zchunk, encode_lp_str, generate_ptx_uuid


def _make_wav(path: Path, *, sample_rate: int = 48000, channels: int = 1, bit_depth: int = 24, frames: int = 96000) -> Path:
    ba = channels * (bit_depth // 8)
    data = b"\x00" * (frames * ba)
    fmt = struct.pack("<HHIIHH", 1, channels, sample_rate, sample_rate * ba, ba, bit_depth)
    riff_body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    path.write_bytes(b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body)
    return path


@pytest.mark.parametrize("fps_code", sorted(FPS_EXACT_RATIOS))
@pytest.mark.parametrize("sample_rate", [48000, 96000])
def test_all_19_fps_codes_exact_rational_roundtrip_multi_hour(fps_code: int, sample_rate: int) -> None:
    num, den, _nom, _is_drop = FPS_EXACT_RATIOS[fps_code]
    frame_rate = Fraction(num, den)
    # Test multi-hour frame positions (0h, ~2h, ~7h, ~10h) to expose any float drift.
    for target_frame in (0, 17982, 215784, 720000, 1078920):
        # Exact frame boundary sample using round-half-up rational reference:
        q = Fraction(target_frame * sample_rate, frame_rate)
        exact_smp = (q.numerator * 2 + q.denominator) // (2 * q.denominator)
        tc = samples_to_timecode_exact(exact_smp, sample_rate, fps_code, start_frames=0)
        back_smp = timecode_to_samples_exact(tc, sample_rate, fps_code, start_frames=0)
        assert back_smp == exact_smp, f"Drift on fps_code={fps_code} sr={sample_rate} frame={target_frame}: {tc} -> {back_smp} != {exact_smp}"


def test_timeline_exact_timecode_helpers_and_session_start_offset() -> None:
    b = PtxSessionBuilder(sample_rate=48000, fps="29.97DF", start_timecode="01:00:00;00")
    b.add_audio_track("Dialogue", format="Mono")
    sess = PtxSession.from_bytes(b.to_bytes())
    tl = sess.timeline

    assert tl.samples_to_timecode(0) == "01:00:00;00"
    two_hours = tl.timecode_to_samples("03:00:00;00")
    assert tl.samples_to_timecode(two_hours) == "03:00:00;00"
    dur_1m = tl.duration_to_samples("00:01:00:00")
    # 1 minute at 29.97 ND duration = 1800 frames * (1001/30000) * 48000 = 2882880 samples.
    assert dur_1m == 2882880


@pytest.mark.parametrize(
    ("fps_code", "illegal_tc"),
    [
        (5, "00:01:00;00"),   # 29.97 DF drops frames 0, 1
        (5, "00:01:00;01"),
        (12, "00:01:00;00"),  # 59.94 DF drops frames 0..3
        (12, "00:01:00;03"),
        (19, "00:01:00;00"),  # 119.88 DF drops frames 0..7
        (19, "00:01:00;07"),
    ],
)
def test_drop_frame_rejects_illegal_labels_but_allows_10m_and_durations(fps_code: int, illegal_tc: str) -> None:
    with pytest.raises(PtxValidationError, match="dropped frame label"):
        timecode_to_samples_exact(illegal_tc, 48000, fps_code, start_frames=0, is_duration=False)

    # Every 10th minute does NOT drop frames.
    valid_10m = "00:10:00;00"
    smp = timecode_to_samples_exact(valid_10m, 48000, fps_code, start_frames=0, is_duration=False)
    assert samples_to_timecode_exact(smp, 48000, fps_code, start_frames=0) == valid_10m

    # Duration mode exempts drop-frame label checks.
    dur_smp = timecode_to_samples_exact(illegal_tc, 48000, fps_code, start_frames=0, is_duration=True)
    assert dur_smp > 0


def test_compact_32byte_post_splice_crossfade_parse_and_resolve(tmp_path: Path) -> None:
    # Synthetic compact 32-byte crossfade body: body[5] == 0x20 (n1=2, n2=0), v1=2400 @ [8:10], tcode=1 @ [10].
    compact_body = bytearray(32)
    compact_body[5] = 0x20
    struct.pack_into("<H", compact_body, 8, 2400)
    compact_body[10] = 1  # crossfade type code
    compact_body[11] = 1  # equal_power link code
    c262f = build_zchunk(0x262F, bytes(compact_body), version=4)
    c2630 = build_zchunk(0x2630, struct.pack("<I", 1) + c262f, version=1)

    fades = parse_fades_2630(c2630)
    assert len(fades) == 1
    assert fades[0].fade_type == "crossfade"
    assert fades[0].pre_samples == 0
    assert fades[0].total_samples == 2400

    # Verify resolve_audio_events attaches a post-splice crossfade cleanly onto adjacent clips.
    wav = _make_wav(tmp_path / "tone.wav", frames=96000)
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("A1", format="Mono").add_clip(wav, at=0)
    with PtxSession.from_bytes(b.to_bytes()).edit() as ed:
        ed.track("A1").clip_at(0).split_with_crossfade(48000, length=2400, pre_length=0)
        raw = ed.to_bytes()
    sess = PtxSession.from_bytes(raw)
    events = resolve_audio_events(sess, "A1")
    assert len(events) == 2
    assert events[0].fade_out is not None
    assert events[0].fade_out.fade_type == "crossfade"
    assert events[0].fade_out.pre_samples == 0
    assert events[0].fade_out.total_samples == 2400
    assert events[1].fade_in is not None
    assert events[1].fade_in.fade_type == "crossfade"
    assert events[1].fade_in.pre_samples == 0
    assert events[1].fade_in.total_samples == 2400


def test_clip_is_virtual_and_crossfade_104f_linked_flag(tmp_path: Path) -> None:
    wav = _make_wav(tmp_path / "stem.wav", frames=96000)
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Vocals", format="Mono").add_clip(wav, at=0)
    raw = b.to_bytes()
    sess0 = PtxSession.from_bytes(raw)
    assert sess0.clips[0].is_virtual is False

    with sess0.edit() as ed:
        ed.track("Vocals").clip_at(0).split_with_crossfade(48000, length=2400)
        patched = ed.to_bytes()

    sess1 = PtxSession.from_bytes(patched)
    assert verify_directory_0002(patched).is_exact

    # Verify 0x104F payload byte +33 (is_fade_linked) on both the crossfade and the right-hand clip.
    c1054 = sess1.chunk_map[0x1054]
    lanes = find_subchunk_spans(c1054.raw, 0x1052)
    entries = find_subchunk_spans(lanes[0][1], 0x1050)
    linked_fades = []
    linked_right_clips = []
    for _off, ent in entries:
        rel4f, s4f = find_subchunk_spans(ent, 0x104F)[0]
        payload = s4f[9:]
        start_smp = struct.unpack_from("<Q", s4f, 16)[0] & 0x00FF_FFFF_FFFF_FFFF
        end4f = rel4f + len(s4f)
        is_fade = end4f < len(ent) and ent[end4f] == 1
        if is_fade:
            linked_fades.append(payload[33])
        elif start_smp == 48000:
            linked_right_clips.append(payload[33])
    assert linked_fades == [1]
    assert linked_right_clips == [1]


def test_neg_inf_clip_gain_encoding_and_json_safe_to_dict(tmp_path: Path) -> None:
    wav = _make_wav(tmp_path / "guitar.wav", frames=48000)
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Gtr", format="Mono").add_clip(wav, at=0)
    raw = b.to_bytes()

    # Test both "-inf" string and float("-inf") via fluent editor & patch_clip_gains.
    with PtxSession.from_bytes(raw).edit() as ed:
        ed.track("Gtr").clip_at(0).set_gain("-inf")
        patched = ed.to_bytes()

    sess = PtxSession.from_bytes(patched)
    assert verify_directory_0002(patched).is_exact
    assert sess.clips[0].gain_db == -144.0
    assert sess.clips[0].gain_linear == 0.0
    # Raw 0x2637 curve must contain Pro Tools' native -inf sentinel float bytes.
    assert CLIP_GAIN_NEG_INF_BYTES in sess.chunk_map[0x2637].raw
    # JSON serialization with allow_nan=False must succeed!
    dumped = json.dumps(sess.to_dict(), allow_nan=False)
    assert '"gain_db": -144.0' in dumped

    patched2, summary2 = patch_clip_gains(raw, {"Gtr": float("-inf")})
    assert summary2["Gtr"]["gain_linear"] == 0.0
    assert CLIP_GAIN_NEG_INF_BYTES in PtxSession.from_bytes(patched2).chunk_map[0x2637].raw
    assert struct.pack("<f", CLIP_GAIN_NEG_INF_DB) == CLIP_GAIN_NEG_INF_BYTES


def test_genuine_v4_2628_clip_gain_read_write_and_malformed_rejection(tmp_path: Path) -> None:
    wav = _make_wav(tmp_path / "bass.wav", frames=48000)
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Bass", format="Mono").add_clip(wav, at=0)
    ptx_buf = PtxBuffer.from_encrypted(b.to_bytes())

    # Convert the session's clip 0 0x2628 core into a genuine v4 chunk (no trailing 16-byte GUID; gain_idx at len - 6).
    c262a = ptx_buf.session.chunk_map[0x262A]
    rel29, raw29 = find_subchunk_spans(c262a.raw, 0x2629)[0]
    rel28, b28 = find_subchunk_spans(raw29, 0x2628)[0]
    # Genuine v4 body is identical to v5 body minus the trailing 16-byte clip_guid16.
    b28_v4_body = (
        encode_lp_str("bass")
        + serialize_clip_core_2628_dims(0, 48000, 0)
        + struct.pack("<H", 0xFFFE)
        + struct.pack("<IHHH", 0, 0xFFFF, 4, 4)
        + (b"\x00" * 21)
        + struct.pack("<iH", -1, 0)
    )
    c2628_v4 = build_zchunk(0x2628, b28_v4_body, version=4)
    new_raw29 = build_zchunk(
        0x2629, raw29[9:rel28] + c2628_v4 + raw29[rel28 + len(b28) :], version=struct.unpack_from("<H", raw29, 1)[0],
    )
    new_262a = build_zchunk(
        0x262A, c262a.raw[9:rel29] + new_raw29 + c262a.raw[rel29 + len(raw29) :], version=struct.unpack_from("<H", c262a.raw, 1)[0],
    )
    delta = len(new_262a) - len(c262a.raw)
    ptx_buf.data[c262a.offset : c262a.offset + len(c262a.raw)] = new_262a
    from ptxlib._core.codec import shift_index_0002

    shift_index_0002(ptx_buf.data, c262a.offset + len(c262a.raw), delta)
    v4_raw = ptx_buf.to_encrypted()

    # Patching clip gain on genuine v4 clip must succeed and round-trip via parser.
    patched_v4, _ = patch_clip_gains(v4_raw, {"Bass": -6.0})
    sess_v4 = PtxSession.from_bytes(patched_v4)
    assert sess_v4.clips[0].gain_db == pytest.approx(-6.0, abs=0.05)

    # Malformed v4 chunk (missing tail marker / ending in 16-byte GUID) must still raise PtxCorruptFileError.
    bad_buf = PtxBuffer.from_encrypted(b.to_bytes())
    c262a_b = bad_buf.session.chunk_map[0x262A]
    r29_b, raw29_b = find_subchunk_spans(c262a_b.raw, 0x2629)[0]
    r28_b, _b28_b = find_subchunk_spans(raw29_b, 0x2628)[0]
    struct.pack_into("<H", bad_buf.data, c262a_b.offset + r29_b + r28_b + 1, 4)
    with pytest.raises(PtxCorruptFileError, match="unsupported 0x2628 version 4"):
        patch_clip_gains(bad_buf.to_encrypted(), {"Bass": -3.0})
    assert len(generate_ptx_uuid()) == 16
