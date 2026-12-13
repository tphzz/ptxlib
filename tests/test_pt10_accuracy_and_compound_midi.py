"""Clean-room tests for PT10+ binary accuracy, tick audio, compound MIDI, and 0x0002 exactness."""

from __future__ import annotations

import struct

import pytest

from ptxlib import PtxSession, verify_directory_0002
from ptxlib.constants import AUDIO_4CC_FORMAT_MAP, AUDIO_FORMAT_MAP, TICKS_PER_QUARTER, ZERO_TICKS
from ptxlib.lowlevel import (
    build_index_0002_from_scratch,
    decode_ticks_relative,
    decode_ticks_signed,
    encrypt_ptx,
)
from ptxlib._core.models import PTX_MAGIC, UUID_PREFIX
from ptxlib._parsing.parser_timeline import parse_audio_files_1004
from ptxlib._writing.primitives import serialize_index_0002


def _zchunk(tag: int, body: bytes, version: int = 1) -> bytes:
    return struct.pack("<BHIH", 0x5A, version, len(body) + 2, tag) + body


def _lp(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def _uuid(seed: int) -> bytes:
    return UUID_PREFIX + struct.pack(">II", 0x4000_0000 + seed, 0x5000_0000 + seed)


def _wrap_ptx(top_chunks: list[bytes], *, with_index: bool = False) -> bytes:
    out = bytearray(PTX_MAGIC + bytes([0x00, 0x05, 0x90]))
    out.extend(struct.pack("<BHII", 0x5A, 1, 4, 0))
    for ch in top_chunks:
        out.extend(ch)
    if with_index:
        idx_off = len(out)
        idx = build_index_0002_from_scratch(out)
        out.extend(serialize_index_0002(idx))
        struct.pack_into("<I", out, 0x1B, idx_off)
    return encrypt_ptx(bytes(out), 0x50, k0=0)


def _v10_track(name: str, type_code: int, uid: bytes) -> bytes:
    body = (
        bytes([type_code, 0]) + _lp(name) + bytes([0]) + uid
        + b"\x00\x00\x00\x00\x00\x00\x01\x01\x01\x00\x00\xfe\xff"
    )
    return _zchunk(0x251A, body, version=10)


def _pack_104f(clip_idx: int, raw_pos: int, *, flags: int = 0x03, is_compound: bool = False) -> bytes:
    body = bytearray(30)
    struct.pack_into("<I", body, 2, clip_idx)
    struct.pack_into("<Q", body, 7, raw_pos)
    body[15] = flags
    struct.pack_into("<H", body, 16, 0xFFFE)
    body[18] = 1 if is_compound else 0
    return _zchunk(0x104F, bytes(body), version=7)


def _pack_2628(name: str, start_val: int, length_val: int) -> bytes:
    start_b = start_val.to_bytes(5, "little") if start_val > 0 else b""
    len_b = length_val.to_bytes(4, "little") if length_val > 0 else b""
    widths = bytes([0, (len(start_b) << 4), (len(len_b) << 4), 0, 0])
    return _zchunk(0x2628, _lp(name) + widths + start_b + len_b + b"\x00" * 8)


def _tempo_const(tick_rel: int, bpm: float) -> bytes:
    rec = bytearray(48)
    rec[0:7] = b"Const\x01\x00"
    struct.pack_into("<I", rec, 7, 37)
    struct.pack_into("<Q", rec, 30, ZERO_TICKS + tick_rel)
    struct.pack_into("<d", rec, 40, bpm)
    return bytes(rec)


def test_audio_format_maps_and_regex_fallback_filters() -> None:
    assert AUDIO_FORMAT_MAP[1] == "SD2"
    assert AUDIO_FORMAT_MAP[3] == "WAV"
    assert AUDIO_FORMAT_MAP[4] == "AIFF"
    assert AUDIO_FORMAT_MAP[17] == "MXF"
    assert AUDIO_4CC_FORMAT_MAP["fFXM"] == "MXF"
    assert AUDIO_4CC_FORMAT_MAP["MXFf"] == "MXF"
    assert AUDIO_4CC_FORMAT_MAP["Sd2f"] == "SD2"
    assert AUDIO_4CC_FORMAT_MAP["f2dS"] == "SD2"

    # Malformed 0x103A (declared count=0 with raw filenames) triggers regex fallback; .grp and Fade Files must be excluded.
    raw_blob = (
        struct.pack("<I", 0)
        + b"\x00Audio Files\x00"
        + b"clip_group.grp.wavEVAW\x00"
        + b"Fade Files/fade_01.wavEVAW\x00"
        + b"sine.mxf" + b"fFXM\x00"
        + b"drum.wav" + b"EVAW\x00"
    )
    c1004 = _zchunk(0x1004, _zchunk(0x103A, raw_blob))
    _root, files = parse_audio_files_1004(c1004)
    assert [f.filename for f in files] == ["sine.mxf", "drum.wav"]
    assert files[0].file_type_4cc == "fFXM"
    assert files[0].format_code == 17
    assert files[1].file_type_4cc == "EVAW"
    assert files[1].format_code == 3


def test_decode_ticks_signed_and_relative_pre_zero_edges() -> None:
    assert decode_ticks_signed(ZERO_TICKS + 480_000) == 480_000
    assert decode_ticks_signed(ZERO_TICKS - 480_000) == -480_000
    assert decode_ticks_signed(12_345) == 12_345
    assert decode_ticks_relative(ZERO_TICKS + 480_000) == 480_000
    assert decode_ticks_relative(ZERO_TICKS - 480_000) == 0
    assert decode_ticks_relative(12_345) == 12_345


def test_tick_based_audio_placements_with_mid_session_tempo_change() -> None:
    c1028 = _zchunk(0x1028, bytes([3, 24]) + struct.pack("<I", 48000))
    # Bar 1 (4 beats @ 120 BPM = 2.0 s), then 60 BPM from beat 4 onward (2 beats = 2.0 s -> total 4.0 s at beat 6).
    b2028 = (
        b"Tempo\x02\x00\x00\x00\x00\x00" + struct.pack("<I", 2)
        + _tempo_const(0, 120.0)
        + _tempo_const(4 * TICKS_PER_QUARTER, 60.0)
    )
    c2028 = _zchunk(0x2028, b2028)
    c2519 = _zchunk(0x2519, _zchunk(0x2518, _v10_track("Vox", 0, _uuid(1))))
    c262a = _zchunk(0x262A, struct.pack("<I", 1) + _zchunk(0x2629, _pack_2628("VoxClip", 0, 48000)))
    c2630 = _zchunk(0x2630, struct.pack("<I", 1) + _zchunk(0x262F, b"\x00\x00\x00\x00\x00\x20\x00\x00" + struct.pack("<HB", 2400, 1)))

    # Placement 1 uses 0x40 tick-flag at beat 6 (= 4.0s = 192000 samples); Placement 2 uses >= ZERO_TICKS at beat 4 (= 2.0s = 96000 samples).
    raw_tick_6 = (0x40 << 56) | (ZERO_TICKS + 6 * TICKS_PER_QUARTER)
    raw_tick_4 = ZERO_TICKS + 4 * TICKS_PER_QUARTER
    s50_a = _zchunk(0x1050, _pack_104f(0, raw_tick_6))
    s50_b = _zchunk(0x1050, _pack_104f(0, raw_tick_4))
    s50_f = _zchunk(0x1050, _pack_104f(0, raw_tick_6) + b"\x01")
    c1054 = _zchunk(0x1054, struct.pack("<I", 1) + _zchunk(0x1052, _lp("Vox") + struct.pack("<I", 3) + s50_a + s50_b + s50_f))
    c1015 = _zchunk(0x1015, struct.pack("<I", 1) + _zchunk(0x1014, _lp("Vox") + b"\x00" + struct.pack("<IH", 1, 0)))

    sess = PtxSession.from_bytes(_wrap_ptx([c1028, c2028, c2519, c262a, c2630, c1054, c1015]))
    vox = sess.track("Vox")
    assert len(vox.clips) == 2
    p_b6, p_b4 = vox.clips
    assert p_b6.is_ticks is True
    assert p_b6.start_ticks == 6 * TICKS_PER_QUARTER
    assert p_b6.start_sample == 192000
    assert p_b6.start_seconds == pytest.approx(4.0, abs=1e-6)
    assert p_b4.is_ticks is True
    assert p_b4.start_ticks == 4 * TICKS_PER_QUARTER
    assert p_b4.start_sample == 96000
    assert p_b4.start_seconds == pytest.approx(2.0, abs=1e-6)
    assert len(vox.fade_placements) == 1
    assert vox.fade_placements[0].is_ticks is True
    assert vox.fade_placements[0].start_ticks == 6 * TICKS_PER_QUARTER
    assert vox.fade_placements[0].start_sample == 192000


def _build_mdchun_with_notes(notes: list[tuple[int, int, int, int]]) -> bytes:
    nbuf = bytearray(b"MdNLB\x03\x00\x00\x00\x00\x00" + struct.pack("<I", len(notes)))
    for raw_tick, pitch, dur, vel in notes:
        rec = bytearray(35)
        struct.pack_into("<Q", rec, 0, raw_tick)
        rec[8] = pitch
        struct.pack_into("<Q", rec, 9, dur)
        rec[17] = vel
        nbuf.extend(rec)
    struct.pack_into("<I", nbuf, 7, len(nbuf) - 11)
    return b"MdChun\x01\x00" + struct.pack("<I", len(nbuf)) + bytes(nbuf)


def test_compound_midi_clip_and_pre_zero_note_resolution() -> None:
    c1028 = _zchunk(0x1028, bytes([3, 24]) + struct.pack("<I", 48000))
    c2519 = _zchunk(0x2519, _zchunk(0x2518, _v10_track("Keys", 1, _uuid(2))))

    # Chunk 0 has one pre-zero note (ZERO_TICKS - 1000) and one normal note at +240000; Chunk 1 has a note at +0.
    ch0 = _build_mdchun_with_notes([(ZERO_TICKS - 1000, 60, 120_000, 100), (ZERO_TICKS + 240_000, 64, 120_000, 90)])
    ch1 = _build_mdchun_with_notes([(ZERO_TICKS, 67, 240_000, 110)])
    c2000 = _zchunk(0x2000, struct.pack("<I", 2) + ch0 + ch1)

    mc0 = _zchunk(0x2633, _pack_2628("PartA", ZERO_TICKS, TICKS_PER_QUARTER) + struct.pack("<I", 0))
    mc1 = _zchunk(0x2633, _pack_2628("PartB", ZERO_TICKS, TICKS_PER_QUARTER) + struct.pack("<I", 1))
    c2634 = _zchunk(0x2634, struct.pack("<I", 2) + mc0 + mc1)

    # Compound MIDI clip 0 ("KeysGroup") spans 2 beats and links to MIDI member list 0 inside 0x242E.
    c262c = _zchunk(0x262C, struct.pack("<I", 1) + _zchunk(0x262B, _pack_2628("KeysGroup", 0, 2 * TICKS_PER_QUARTER)))
    m4f_0 = _zchunk(0x1056, _pack_104f(0, (0x40 << 56) | ZERO_TICKS))
    m4f_1 = _zchunk(0x1056, _pack_104f(1, (0x40 << 56) | (ZERO_TICKS + TICKS_PER_QUARTER)))
    c242e = _zchunk(0x242E, _zchunk(0x1058, struct.pack("<I", 1) + _zchunk(0x1057, _lp("KeysGroup") + struct.pack("<I", 2) + m4f_0 + m4f_1)))

    # Place compound MIDI clip 0 at beat 4 on track "Keys" (s4f[27] == 1).
    trk_s4f = _pack_104f(0, (0x40 << 56) | (ZERO_TICKS + 4 * TICKS_PER_QUARTER), is_compound=True)
    c1058 = _zchunk(0x1058, struct.pack("<I", 1) + _zchunk(0x1057, _lp("Keys") + struct.pack("<I", 1) + _zchunk(0x1056, trk_s4f)))

    sess = PtxSession.from_bytes(_wrap_ptx([c1028, c2519, c2000, c2634, c262c, c242e, c1058]))
    assert sess.midi_chunks[0].notes[0].tick == -1000
    assert len(sess.compound_clips) == 1
    assert [m.clip_index for m in sess.compound_clips[0].midi_members] == [0, 1]
    assert sess.track("Keys").midi_clips[0].is_compound is True
    assert sess.track("Keys").midi_clips[0].clip_name == "KeysGroup"

    expanded = sess.resolve_midi_events("Keys", expand_compounds=True)
    assert [ev.clip_name for ev in expanded] == ["PartA", "PartB"]
    assert [ev.start_tick for ev in expanded] == [4 * TICKS_PER_QUARTER, 5 * TICKS_PER_QUARTER]
    assert expanded[0].notes[0].pitch == 64
    assert expanded[0].notes[0].tick == 4 * TICKS_PER_QUARTER + 240_000
    assert expanded[1].notes[0].pitch == 67
    assert expanded[1].notes[0].tick == 5 * TICKS_PER_QUARTER

    collapsed = sess.resolve_midi_events("Keys", expand_compounds=False)
    assert len(collapsed) == 1
    assert collapsed[0].clip_name == "KeysGroup"
    assert collapsed[0].length_ticks == 2 * TICKS_PER_QUARTER


def test_index_0002_exactness_for_1040_and_mix_window_2586() -> None:
    c1028 = _zchunk(0x1028, bytes([3, 24]) + struct.pack("<I", 48000))
    c1041_a = _zchunk(0x1041, _zchunk(0x1042, b"\x01\x02") + _zchunk(0x1042, b"\x03\x04"))
    c1041_b = _zchunk(0x1041, _zchunk(0x1042, b"\x05\x06"))
    c1040 = _zchunk(0x1040, struct.pack("<I", 2) + c1041_a + c1041_b)

    mw_leaf = _zchunk(0x2581, _zchunk(0x2056, b"\x00" * 24) + _zchunk(0x2066, b"\x00" * 16))
    c2587 = _zchunk(0x2587, _zchunk(0x2551, _zchunk(0x2586, _zchunk(0x2583, mw_leaf))))

    raw = _wrap_ptx([c1028, c1040, c2587], with_index=True)
    chk = verify_directory_0002(raw)
    assert chk.is_valid is True
    assert chk.is_exact is True

    dec = PtxSession.from_bytes(raw).decrypted
    rebuilt = build_index_0002_from_scratch(dec)
    paths = {tuple(st.tag for st in e.path): e for e in rebuilt.entries}
    assert (0x1040, 0x1041, 0x1042) in paths
    assert len(paths[(0x1040, 0x1041, 0x1042)].occurrences[0].offsets) == 3
    assert (0x2587, 0x2551, 0x2586, 0x2583, 0x2581, 0x2056) in paths
    assert (0x2587, 0x2551, 0x2586, 0x2583, 0x2581, 0x2066) in paths
