"""Clean-room synthetic tests for opt-in read-only legacy Pro Tools v5-v9 (.pts/.ptf) parsing."""

from __future__ import annotations

from pathlib import Path
import struct

import pytest

from ptxlib import PtxSession, PtxUnsupportedTemplateError
from ptxlib.constants import TICKS_PER_QUARTER, ZERO_TICKS
from ptxlib.lowlevel import decrypt_pt_legacy, decrypt_ptx
from ptxlib._core.models import PTX_MAGIC


def _zchunk(tag: int, body: bytes, *, be: bool, version: int = 1) -> bytes:
    fmt = ">BHIH" if be else "<BHIH"
    return struct.pack(fmt, 0x5A, version, len(body) + 2, tag) + body


def _lp(text: str, *, be: bool) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack(">I" if be else "<I", len(raw)) + raw


def _encrypt_legacy(top_chunks: list[bytes], *, be: bool, delta: int, k0: int = 0x23, xor_value: int | None = None) -> bytes:
    xv = ((delta * 53) & 0xFF) if xor_value is None else xor_value
    plain = bytearray(PTX_MAGIC + bytes([1 if be else 0, 0x01, xv]))
    plain.extend(struct.pack(">BHII" if be else "<BHII", 0x5A, 1, 4, 0))
    for ch in top_chunks:
        plain.extend(ch)
    out = bytearray(plain[:0x14])
    for i in range(0x14, len(plain)):
        out.append(plain[i] ^ ((k0 + (i - 0x14) * delta) & 0xFF))
    return bytes(out)


def _be_three_point(name: str, start: int, length: int) -> bytes:
    sb = start.to_bytes(3, "little") if start > 0 else b""
    lb = length.to_bytes(3, "little") if length > 0 else b""
    widths = bytes([0, 0, 0, (len(lb) << 4), (len(sb) << 4)])
    return _zchunk(0x1007, _lp(name, be=True) + widths + sb + lb, be=True, version=2)


def _le_three_point(name: str, start: int, length: int) -> bytes:
    sb = start.to_bytes(5, "little") if start > 0 else b""
    lb = length.to_bytes(3, "little") if length > 0 else b""
    widths = bytes([0, (len(sb) << 4), (len(lb) << 4), 0, 0])
    return _zchunk(0x1007, _lp(name, be=False) + widths + sb + lb, be=False, version=12)


def _build_synthetic_pt5_be(*, xor_value: int | None = None) -> bytes:
    c03 = _zchunk(0x0003, b"\x01" + _lp("Pro Tools LE", be=True) + struct.pack(">IIII", 3, 5, 1, 0), be=True)
    c28 = _zchunk(0x1028, bytes([4, 24]) + struct.pack(">I", 48000), be=True, version=2)

    # 0x103A directory: root, session dir, Audio Files dir, Fade Files dir, 2 real audio files (AIFF + SD2), 1 skipped .grp, 1 fade file.
    e103a = bytearray(struct.pack(">I", 8))
    entries = [
        (0, -1, "HD", b"\x00\x00\x00\x00"),
        (1, 0, "OldSess", b"\x00\x00\x00\x00"),
        (1, 1, "Audio Files", b"\x00\x00\x00\x00"),
        (1, 1, "Fade Files", b"\x00\x00\x00\x00"),
        (2, 2, "Guitar_L.aif", b"AIFF"),
        (2, 2, "Guitar_R.sd2", b"Sd2f"),
        (2, 2, "group.grp.aif", b"AIFF"),
        (2, 3, "fade_01.aif", b"AIFF"),
    ]
    for kind, parent, nm, tag4 in entries:
        e103a.extend(struct.pack(">Bi", kind, parent) + _lp(nm, be=True) + tag4)
    s3a = _zchunk(0x103A, bytes(e103a), be=True)
    s03_0 = _zchunk(0x1003, struct.pack(">I", 4) + _zchunk(0x1001, struct.pack(">IBBQB", 48000, 1, 24, 96000, 4), be=True), be=True)
    s03_1 = _zchunk(0x1003, struct.pack(">I", 5) + _zchunk(0x1001, struct.pack(">IBBQB", 48000, 1, 24, 96000, 1), be=True), be=True)
    c1004 = _zchunk(0x1004, s3a + s03_0 + s03_1, be=True, version=2)

    s08_0 = _zchunk(0x1008, _be_three_point("Guitar_L", 0, 96000) + struct.pack(">I", 0), be=True)
    s08_1 = _zchunk(0x1008, _be_three_point("Guitar_R", 1000, 95000) + struct.pack(">I", 1), be=True)
    c100b = _zchunk(0x100B, struct.pack(">I", 2) + s08_0 + s08_1, be=True)

    # 0x1012 -> 0x1011 -> 0x100F -> 0x100E placements on two lanes for one stereo track "Guitar"
    def _s11(lname: str, cidx: int, start_s: int, len_s: int) -> bytes:
        sb = start_s.to_bytes(3, "little") if start_s > 0 else b""
        lb = len_s.to_bytes(3, "little")
        body_0e = b"\x00\x00" + struct.pack(">I", cidx) + bytes([0, 0, 0, (len(lb) << 4), (len(sb) << 4)]) + sb + lb
        s0f = _zchunk(0x100F, _zchunk(0x100E, body_0e, be=True, version=3), be=True)
        return _zchunk(0x1011, _lp(lname, be=True) + struct.pack(">I", 1) + s0f, be=True)

    c1012 = _zchunk(0x1012, struct.pack(">I", 2) + _s11("Guitar_L", 0, 48000, 96000) + _s11("Guitar_R", 1, 48000, 95000), be=True)
    c1015 = _zchunk(0x1015, struct.pack(">I", 1) + _zchunk(0x1014, _lp("Guitar", be=True) + b"\x01" + struct.pack(">IHH", 2, 0, 1), be=True), be=True)
    return _encrypt_legacy([c03, c28, c1004, c100b, c1012, c1015], be=True, delta=0x17, xor_value=xor_value)


def _build_synthetic_pt8_le() -> bytes:
    # No 0x0003: tests 0x2067 major-version fallback (2 + 6 = PT 8).
    b67 = bytearray(24)
    struct.pack_into("<I", b67, 11, 6)
    c67 = _zchunk(0x2067, bytes(b67), be=False, version=6)
    c28 = _zchunk(0x1028, bytes([3, 24]) + struct.pack("<I", 48000), be=False, version=5)
    c2519 = _zchunk(
        0x2519,
        _zchunk(0x251A, bytes([0, 0]) + _lp("Lead", be=False), be=False)
        + _zchunk(0x251A, bytes([1, 0]) + _lp("Synth", be=False), be=False)
        + _zchunk(0x251A, bytes([0, 0]) + _lp("Lead", be=False), be=False),
        be=False,
    )
    e103a = bytearray(struct.pack("<I", 2))
    e103a.extend(struct.pack("<Bi", 1, -1) + _lp("Audio Files", be=False) + b"\x00\x00\x00\x00")
    e103a.extend(struct.pack("<Bi", 2, 0) + _lp("lead.wav", be=False) + b"EVAW")
    c1004 = _zchunk(
        0x1004,
        _zchunk(0x103A, bytes(e103a), be=False)
        + _zchunk(0x1003, struct.pack("<I", 1) + _zchunk(0x1001, struct.pack("<IBBQB", 48000, 1, 24, 48000, 3), be=False), be=False),
        be=False,
    )
    c100b = _zchunk(0x100B, struct.pack("<I", 1) + _zchunk(0x1008, _le_three_point("lead", 0, 48000) + struct.pack("<I", 0), be=False), be=False)

    s4f_audio = bytearray(26)
    struct.pack_into("<I", s4f_audio, 2, 0)
    struct.pack_into("<Q", s4f_audio, 7, 24000)
    c1054 = _zchunk(
        0x1054,
        struct.pack("<I", 1)
        + _zchunk(0x1052, _lp("Lead", be=False) + struct.pack("<I", 1) + _zchunk(0x1050, _zchunk(0x104F, bytes(s4f_audio), be=False), be=False), be=False),
        be=False,
    )
    c1015 = _zchunk(0x1015, struct.pack("<I", 1) + _zchunk(0x1014, _lp("Lead", be=False) + b"\x00" + struct.pack("<IH", 1, 0), be=False), be=False)

    # MIDI chunk (1 note at ZERO_TICKS, pitch 60, dur 480000, vel 100) + clip + placement at 2 beats.
    nbuf = bytearray(b"MdNLB\x03\x00\x00\x00\x00\x00" + struct.pack("<I", 1))
    nrec = bytearray(35)
    struct.pack_into("<Q", nrec, 0, ZERO_TICKS)
    nrec[8] = 60
    struct.pack_into("<Q", nrec, 9, 480_000)
    nrec[17] = 100
    nbuf.extend(nrec)
    struct.pack_into("<I", nbuf, 7, len(nbuf) - 11)
    c2000 = _zchunk(0x2000, struct.pack("<I", 1) + b"MdChun\x01\x00" + struct.pack("<I", len(nbuf)) + bytes(nbuf), be=False)
    c2002 = _zchunk(0x2002, struct.pack("<I", 1) + _zchunk(0x2001, _le_three_point("Synth-01", ZERO_TICKS, TICKS_PER_QUARTER) + struct.pack("<I", 0), be=False), be=False)
    s4f_midi = bytearray(26)
    struct.pack_into("<I", s4f_midi, 2, 0)
    struct.pack_into("<Q", s4f_midi, 7, (0x40 << 56) | (ZERO_TICKS + 2 * TICKS_PER_QUARTER))
    c1058 = _zchunk(
        0x1058,
        struct.pack("<I", 1)
        + _zchunk(0x1057, _lp("Synth", be=False) + struct.pack("<I", 1) + _zchunk(0x1056, _zchunk(0x104F, bytes(s4f_midi), be=False), be=False), be=False),
        be=False,
    )
    return _encrypt_legacy([c67, c28, c2519, c1004, c100b, c1054, c1015, c2000, c2002, c1058], be=False, delta=0x33)


def test_legacy_pt5_big_endian_roundtrip_and_strict_guards(tmp_path: Path) -> None:
    raw = _build_synthetic_pt5_be()
    # Default v10+ APIs must keep rejecting legacy / big-endian buffers.
    with pytest.raises(PtxUnsupportedTemplateError, match="Big-endian"):
        decrypt_ptx(raw)
    with pytest.raises(PtxUnsupportedTemplateError):
        PtxSession.from_bytes(raw)

    dec, delta, is_be = decrypt_pt_legacy(raw)
    assert is_be is True and delta == 0x17 and dec[0x14] == 0x5A

    pts_file = tmp_path / "legacy_v5.pts"
    pts_file.write_bytes(raw)
    sess = PtxSession.open(pts_file, allow_legacy=True)
    assert sess.info.is_legacy is True
    assert sess.info.is_big_endian is True
    assert sess.info.legacy_major_version == 5
    assert sess.info.protools_version == "5.1.0"
    assert sess.info.sample_rate == 48000 and sess.info.bit_depth == 24
    assert [af.filename for af in sess.audio_files] == ["Guitar_L.aif", "Guitar_R.sd2"]
    assert [af.format_code for af in sess.audio_files] == [4, 1]
    assert len(sess.tracks) == 1
    assert sess.tracks[0].name == "Guitar" and sess.tracks[0].format == "Stereo"
    evs = sess.resolve_audio_events("Guitar")
    assert len(evs) == 2
    assert [(e.channel, e.clip_name, e.start_sample, e.length_samples, e.source_offset_samples) for e in evs] == [
        (0, "Guitar_L", 48000, 96000, 0),
        (1, "Guitar_R", 48000, 95000, 1000),
    ]
    assert len(sess.chunk_tree()) == 6

    with pytest.raises(PtxUnsupportedTemplateError, match="read-only"):
        sess.edit()


def test_legacy_pt8_little_endian_audio_midi_and_fallback_delta() -> None:
    raw = _build_synthetic_pt8_le()
    with pytest.raises(PtxUnsupportedTemplateError, match="Legacy"):
        decrypt_ptx(raw)

    sess = PtxSession.from_bytes(raw, allow_legacy=True)
    assert sess.info.is_legacy is True
    assert sess.info.is_big_endian is False
    assert sess.info.legacy_major_version == 8
    assert [t.name for t in sess.tracks] == ["Lead", "Synth"]
    aevs = sess.resolve_audio_events("Lead")
    assert len(aevs) == 1 and aevs[0].start_sample == 24000 and aevs[0].length_samples == 48000
    mevs = sess.resolve_midi_events("Synth")
    assert len(mevs) == 1
    assert mevs[0].start_tick == 2 * TICKS_PER_QUARTER
    assert len(mevs[0].notes) == 1
    assert mevs[0].notes[0].pitch == 60
    assert mevs[0].notes[0].tick == 2 * TICKS_PER_QUARTER

    # Candidate-scan fallback recovers the delta even if the xor_value header byte is corrupted.
    corrupt_xv = _build_synthetic_pt5_be(xor_value=0x00)
    _dec2, delta2, is_be2 = decrypt_pt_legacy(corrupt_xv)
    assert is_be2 is True and delta2 == 0x17
