"""Performance & algorithmic complexity regression tests for Phase P2 optimizations."""

from __future__ import annotations

import base64
import json
import math
from pathlib import Path
import struct
import time
import tracemalloc
import wave

import pytest

from ptxlib import (
    PtxAutomationLane,
    PtxAutomationPoint,
    PtxBuffer,
    PtxPatchBuilder,
    PtxSession,
    PtxSessionBuilder,
    PtxTempoEvent,
    create_blank_ptx_bytes,
    write_placeholder_wav,
)
from ptxlib.patches import patch_rename_bus
from ptxlib._core.codec import decrypt_ptx, validate_index_0002
from ptxlib._parsing.graph_export import PtxRoutingEdge, _compute_stage_depths
from ptxlib._core.models import PtxInsertRequest, PtxTrack
from ptxlib._patching.inserts import patch_add_insert_on_buffer
from ptxlib._writing.index import build_index_0002_from_scratch
from ptxlib._writing.primitives import build_zchunk, replace_index_0002_chunk


def _build_session_with_large_1038(payload_bytes_len: int) -> bytes:
    """Build a valid decrypted .ptx session containing a multi-MB AAX 0x1038 insert state."""
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24)
    b.add_audio_track("HugePlug", format="Stereo")
    raw = b.to_bytes()
    buf = PtxBuffer.from_encrypted(raw)
    patch_add_insert_on_buffer(buf, PtxInsertRequest("HugePlug", "A", "Trim"))
    dec = bytearray(buf.data)
    # Replace the first 0x1038 payload with a large synthetic subchunk
    from ptxlib._core.codec import find_subchunk_spans, resize_zchunk_ancestors
    c2624 = buf.session.chunk_map[0x2624]
    blk_s = find_subchunk_spans(bytes(dec[c2624.offset : c2624.offset + 7 + c2624.size]), 0x261C)[0]
    p1c = c2624.offset + blk_s[0]
    s1b = find_subchunk_spans(blk_s[1], 0x261B)[0]
    p1b = p1c + s1b[0]
    s27 = find_subchunk_spans(s1b[1], 0x2627)[0]
    p27 = p1b + s27[0]
    s16 = find_subchunk_spans(s27[1], 0x2616)[0]
    p16 = p27 + s16[0]
    s15 = find_subchunk_spans(s16[1], 0x2615)[0]
    p15 = p16 + s15[0]
    s13 = find_subchunk_spans(s15[1], 0x2613)[0]
    p13 = p15 + s13[0]
    s38 = find_subchunk_spans(s13[1], 0x1038)[0]
    p38 = p13 + s38[0]
    old_len = len(s38[1])

    blob = b"\xAB\xCD\xEF\x01" * (payload_bytes_len // 4)
    aax_sub = struct.pack(">II4s4s4s4s32s", 56 + len(blob), 1, b"Digi", b"Trim", b"TR22", b"Blob", b"BigState\x00".ljust(32, b"\x00")) + blob
    new_1038 = build_zchunk(0x1038, struct.pack("<II", 1, len(aax_sub)) + aax_sub + b"\x00\x00\x00\x00", version=2)
    delta = len(new_1038) - old_len
    dec[p38 : p38 + old_len] = new_1038
    resize_zchunk_ancestors(dec, [c2624.offset, p1c, p1b, p27, p16, p15, p13], delta)
    replace_index_0002_chunk(dec, build_index_0002_from_scratch(dec))
    assert validate_index_0002(dec)
    return bytes(dec)


def test_p2_50_editor_volume_edits_on_300_track_session_under_budget() -> None:
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24)
    for i in range(300):
        b.add_audio_track(f"T{i:03d}", format="Mono")
    raw = b.to_bytes()
    sess = PtxSession.from_bytes(raw)

    t0 = time.perf_counter()
    ed = sess.edit()
    for i in range(50):
        ed.track(f"T{i:03d}").set_volume(-2.0)
    patched = ed.to_bytes()
    elapsed = time.perf_counter() - t0

    assert elapsed < 1.0, f"50 coalesced editor volume edits on 300 tracks took {elapsed:.3f}s"
    dec, _ = decrypt_ptx(patched)
    assert validate_index_0002(dec)
    out = PtxSession.from_bytes(patched)
    for i in range(50):
        assert out.track(f"T{i:03d}").volume_db == pytest.approx(-2.0, abs=0.1)


def test_p2_zero_copy_index_0002_and_lazy_payload_b64_on_10mb_aax() -> None:
    dec = _build_session_with_large_1038(10 * 1024 * 1024)

    tracemalloc.start()
    try:
        idx = build_index_0002_from_scratch(dec)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(idx.entries) > 0
    assert peak < 5 * 1024 * 1024, f"build_index_0002_from_scratch peaked at {peak / (1024 * 1024):.1f} MB"

    sess = PtxSession(dec)
    ins = sess.track("HugePlug").inserts[0]
    assert ins.state is not None
    assert ins.state.payload_size == 10 * 1024 * 1024
    # Base64 string must remain unmaterialized until explicitly accessed
    assert ins.state._payload_b64 == ""
    assert ins.state.subchunks[0]._payload_b64 == ""
    assert len(ins.state.raw_bytes) == 10 * 1024 * 1024
    assert ins.state._payload_b64 == ""

    # Accessing payload_b64 / to_dict() / to_json() materializes exact base64
    small_dec = _build_session_with_large_1038(1024)
    small_sess = PtxSession(small_dec)
    small_ins = small_sess.track("HugePlug").inserts[0]
    assert small_ins.state is not None and small_ins.state._payload_b64 == ""
    d = small_sess.to_dict()
    tr_d = next(t for t in d["tracks"] if t["name"] == "HugePlug")
    st_d = tr_d["inserts"][0]["state"]
    assert "payload_b64" in st_d and "_payload_b64" not in st_d and "_payload_bytes" not in st_d
    assert len(base64.b64decode(st_d["payload_b64"])) == 1024
    parsed_json = json.loads(small_sess.to_json(indent=None))
    assert parsed_json["tracks"][0]["inserts"][0]["state"]["payload_b64"] == st_d["payload_b64"]


def test_p2_wavetable_sine_synthesis_speed_and_accuracy(tmp_path: Path) -> None:
    out_wav = tmp_path / "sine_10s.wav"
    t0 = time.perf_counter()
    write_placeholder_wav(
        out_wav,
        sample_rate=48000,
        channels=2,
        bit_depth=24,
        frames=480000,
        mode="sine",
        frequency_hz=1000.0,
        gain_db=-12.0,
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.25, f"10s 48kHz stereo 24-bit sine took {elapsed:.3f}s"

    with wave.open(str(out_wav), "rb") as wf:
        assert wf.getnchannels() == 2 and wf.getsampwidth() == 3 and wf.getframerate() == 48000
        assert wf.getnframes() == 480000
        raw = wf.readframes(4800)  # 100 ms = 100 full cycles of 1 kHz at 48 kHz
    vals = []
    for i in range(0, len(raw), 6):
        s_l = int.from_bytes(raw[i : i + 3], "little", signed=True) / 8388607.0
        vals.append(s_l)
    rms = math.sqrt(sum(v * v for v in vals) / len(vals))
    expected_rms = (10.0 ** (-12.0 / 20.0)) / math.sqrt(2.0)
    assert rms == pytest.approx(expected_rms, rel=1e-3)
    # Zero crossings per 100ms for 1 kHz sine should be ~200
    crossings = sum(1 for a, b_v in zip(vals, vals[1:]) if (a <= 0 < b_v) or (a >= 0 > b_v))
    assert 198 <= crossings <= 202


def test_p2_cached_bisect_timeline_and_automation_curves() -> None:
    raw = create_blank_ptx_bytes(sample_rate=48000)
    sess = PtxSession.from_bytes(raw)
    sess.tempo_events = [PtxTempoEvent(tick=i * 960_000, bpm=100.0 + (i % 40)) for i in range(2000)]
    tl = sess.timeline

    t0 = time.perf_counter()
    secs = [tl.ticks_to_seconds(i * 960_000 + 480_000) for i in range(2000)]
    tl_elapsed = time.perf_counter() - t0
    assert tl_elapsed < 0.20, f"2000 ticks_to_seconds on 2000 tempo events took {tl_elapsed:.3f}s"
    assert secs[0] > 0.0 and secs[-1] > secs[0]

    lane = PtxAutomationLane(
        parameter="volume",
        timebase="Samples",
        points=[PtxAutomationPoint(position=i * 1000, value=-20.0 + (i % 20)) for i in range(2000)],
    )
    t1 = time.perf_counter()
    vals = [lane.value_at(i * 1000 + 500) for i in range(2000)]
    curve_elapsed = time.perf_counter() - t1
    assert curve_elapsed < 0.15, f"2000 value_at on 2000 breakpoints took {curve_elapsed:.3f}s"
    assert all(v is not None for v in vals)


def test_p2_single_pass_rename_bus_100_tracks_and_keep_50_regions(tmp_path: Path) -> None:
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24)
    bus = b.add_bus("SharedBus", format="Stereo")
    for i in range(100):
        b.add_audio_track(f"Trk{i:03d}", format="Stereo", output=bus)
    raw = b.to_bytes()

    t0 = time.perf_counter()
    renamed_raw, summary = patch_rename_bus(raw, "SharedBus", "RenamedBusLongerName")
    bus_elapsed = time.perf_counter() - t0
    assert bus_elapsed < 0.50, f"patch_rename_bus across 100 tracks took {bus_elapsed:.3f}s"
    assert summary["occurrences"] >= 100
    dec_r, _ = decrypt_ptx(renamed_raw)
    assert validate_index_0002(dec_r)
    s_r = PtxSession.from_bytes(renamed_raw)
    assert s_r.signal_path_by_name("RenamedBusLongerName") is not None
    assert all(t.main_output is not None and t.main_output.name == "RenamedBusLongerName" for t in s_r.tracks)

    # 50 retained regions carved in one pass
    wav_path = tmp_path / "long.wav"
    write_placeholder_wav(wav_path, sample_rate=48000, channels=2, bit_depth=24, frames=500_000, mode="silence")
    b2 = PtxSessionBuilder(sample_rate=48000, bit_depth=24)
    b2.add_audio_track("Edit", format="Stereo").add_clip(wav_path, at=0, clip_name="LongClip")
    raw2 = b2.to_bytes()
    regions = [(i * 10_000, i * 10_000 + 5_000) for i in range(50)]
    t1 = time.perf_counter()
    carved_raw, carve_summary = PtxPatchBuilder.from_bytes(raw2).keep_clip_regions("Edit", 0, regions).build()
    carve_elapsed = time.perf_counter() - t1
    assert carve_elapsed < 0.50, f"patch_keep_clip_regions with 50 stereo regions took {carve_elapsed:.3f}s"
    assert carve_summary["clip_ops"][0]["fragment_count"] == 50
    dec_c, _ = decrypt_ptx(carved_raw)
    assert validate_index_0002(dec_c)
    s_c = PtxSession.from_bytes(carved_raw)
    assert len([c for c in s_c.track("Edit").clips if c.channel == 0]) == 50


def test_p2_tarjan_stage_depths_dag_and_cycle() -> None:
    tracks = [PtxTrack(index=i, name=f"T{i}", uuid_hex="", uuid_braced="", track_type="Audio", format="Stereo") for i in range(4)]
    dag_edges = [
        PtxRoutingEdge("t0", "t1", "main_output"),
        PtxRoutingEdge("t1", "t2", "main_output"),
        PtxRoutingEdge("t0", "t2", "send"),
        PtxRoutingEdge("t2", "t3", "main_output"),
    ]
    assert _compute_stage_depths(tracks, dag_edges) == {"t0": 0, "t1": 1, "t2": 2, "t3": 3}

    cyc_edges = [
        PtxRoutingEdge("t0", "t1", "main_output"),
        PtxRoutingEdge("t1", "t2", "main_output"),
        PtxRoutingEdge("t2", "t1", "send"),
        PtxRoutingEdge("t2", "t3", "main_output"),
    ]
    cyc_depths = _compute_stage_depths(tracks, cyc_edges)
    assert cyc_depths["t0"] == 0
    assert cyc_depths["t1"] == 4 and cyc_depths["t2"] == 4 and cyc_depths["t3"] == 4
