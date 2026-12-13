"""Clean-room tests for target_sample_rate rescaling, placeholder audio synthesis, and CLI utilities."""

from __future__ import annotations

import json
from pathlib import Path
import struct

import pytest

from ptxlib import (
    PtxSession,
    PtxSessionBuilder,
    PtxValidationError,
    generate_missing_audio,
    read_bwf_metadata,
    relink_check,
    write_placeholder_aiff,
    write_placeholder_wav,
)
from ptxlib.lowlevel import encrypt_ptx
from ptxlib.cli import main as cli_main
from ptxlib._core.models import PTX_MAGIC, UUID_PREFIX
from ptxlib._core.audio_media import probe_aiff_header, probe_wav_header


def _zchunk(tag: int, body: bytes, version: int = 1) -> bytes:
    return struct.pack("<BHIH", 0x5A, version, len(body) + 2, tag) + body


def _lp(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def _uuid(seed: int) -> bytes:
    return UUID_PREFIX + struct.pack(">II", 0x6000_0000 + seed, 0x7000_0000 + seed)


def _wrap_ptx(top_chunks: list[bytes]) -> bytes:
    out = bytearray(PTX_MAGIC + bytes([0x00, 0x05, 0x90]))
    out.extend(struct.pack("<BHII", 0x5A, 1, 4, 0))
    for ch in top_chunks:
        out.extend(ch)
    return encrypt_ptx(bytes(out), 0x50, k0=0)


def _build_session_with_audio_and_fade(*, sample_rate: int = 44100, start_s: int = 25_000_000) -> bytes:
    c1028 = _zchunk(0x1028, bytes([3, 24]) + struct.pack("<I", sample_rate))
    t_body = (
        bytes([0, 0]) + _lp("Vox") + bytes([0]) + _uuid(1)
        + b"\x00\x00\x00\x00\x00\x00\x01\x01\x01\x00\x00\xfe\xff"
    )
    c2519 = _zchunk(0x2519, _zchunk(0x2518, _zchunk(0x251A, t_body, version=10)))

    e103a = bytearray(struct.pack("<I", 4))
    e103a.extend(struct.pack("<Bi", 1, -1) + _lp("Audio Files") + b"\x00\x00\x00\x00")
    e103a.extend(struct.pack("<Bi", 2, 0) + _lp("vox.wav") + b"EVAW")
    e103a.extend(struct.pack("<Bi", 2, 0) + _lp("pad.aif") + b"FFIA")
    e103a.extend(struct.pack("<Bi", 2, 0) + _lp("video_aud.mxf") + b"fFXM")
    c1004 = _zchunk(
        0x1004,
        _zchunk(0x103A, bytes(e103a))
        + _zchunk(0x1003, struct.pack("<I", 1) + _zchunk(0x1001, struct.pack("<IBBQB", sample_rate, 1, 24, 44100, 3)))
        + _zchunk(0x1003, struct.pack("<I", 2) + _zchunk(0x1001, struct.pack("<IBBQB", sample_rate, 2, 16, 22050, 4)))
        + _zchunk(0x1003, struct.pack("<I", 3) + _zchunk(0x1001, struct.pack("<IBBQB", sample_rate, 1, 24, 44100, 17))),
    )

    off_b = (1000).to_bytes(2, "little")
    len_b = (40000).to_bytes(3, "little")
    s28 = _zchunk(0x2628, _lp("vox") + bytes([0, 0x20, 0x30, 0, 0]) + off_b + len_b + b"\x00" * 8)
    c262a = _zchunk(0x262A, struct.pack("<I", 1) + _zchunk(0x2629, s28 + struct.pack("<I", 0)))
    # 0x262F fade-in: body[5]=0x20 (n1=2, n2=0), v1=4410 (2 bytes LE) at body[8:10], tcode=1 ("in") at body[10].
    c2630 = _zchunk(0x2630, struct.pack("<I", 1) + _zchunk(0x262F, b"\x00\x00\x00\x00\x00\x20\x00\x00" + struct.pack("<HB", 4410, 1)))

    s4f_c = bytearray(30)
    struct.pack_into("<I", s4f_c, 2, 0)
    struct.pack_into("<Q", s4f_c, 7, start_s)
    s4f_c[15] = 0x03
    s4f_f = bytearray(30)
    struct.pack_into("<I", s4f_f, 2, 0)
    struct.pack_into("<Q", s4f_f, 7, start_s)
    c1054 = _zchunk(
        0x1054,
        struct.pack("<I", 1)
        + _zchunk(
            0x1052,
            _lp("Vox")
            + struct.pack("<I", 2)
            + _zchunk(0x1050, _zchunk(0x104F, bytes(s4f_c), version=7))
            + _zchunk(0x1050, _zchunk(0x104F, bytes(s4f_f), version=7) + b"\x01"),
        ),
    )
    c1015 = _zchunk(0x1015, struct.pack("<I", 1) + _zchunk(0x1014, _lp("Vox") + b"\x00" + struct.pack("<IH", 1, 0)))
    return _wrap_ptx([c1028, c2519, c1004, c262a, c2630, c1054, c1015])


def test_resolve_audio_events_target_sample_rate_exact_rational() -> None:
    raw = _build_session_with_audio_and_fade(sample_rate=44100, start_s=25_000_000)
    sess = PtxSession.from_bytes(raw)

    res_48 = sess.resolve_audio_events("Vox", target_sample_rate=48000)
    assert len(res_48) == 1
    ev = res_48[0]
    exp_start = (25_000_000 * 48000 * 2 + 44100) // (2 * 44100)
    exp_len = (40000 * 48000 * 2 + 44100) // (2 * 44100)
    exp_off = (1000 * 48000 * 2 + 44100) // (2 * 44100)
    exp_fade = (4410 * 48000 * 2 + 44100) // (2 * 44100)
    assert ev.start_sample == exp_start
    assert ev.length_samples == exp_len
    assert ev.end_sample == exp_start + exp_len
    assert ev.source_offset_samples == exp_off
    assert ev.fade_in is not None and ev.fade_in.total_samples == exp_fade
    assert ev.start_seconds == pytest.approx(exp_start / 48000.0, abs=1e-6)

    res_882 = sess.resolve_audio_events("Vox", target_sample_rate=88200)
    assert res_882[0].start_sample == 50_000_000
    assert res_882[0].length_samples == 80_000

    for bad_sr in (0, -48000, True):
        with pytest.raises(PtxValidationError):
            sess.resolve_audio_events("Vox", target_sample_rate=bad_sr)  # type: ignore[arg-type]


def test_placeholder_wav_and_aiff_writers_roundtrip(tmp_path: Path) -> None:
    for bd, mode, frames in ((16, "silence", 123), (24, "sine", 257), (32, "sine", 128)):
        wav_path = tmp_path / f"test_{bd}_{mode}.wav"
        write_placeholder_wav(
            wav_path, sample_rate=48000, channels=2, bit_depth=bd, frames=frames,
            mode=mode, frequency_hz=440.0, gain_db=-12.0, time_reference=96000, stem="ToneStem",
        )
        assert probe_wav_header(wav_path) == (48000, 2, bd, frames)
        bwf = read_bwf_metadata(wav_path)
        assert bwf is not None
        assert bwf.sample_rate == 48000 and bwf.channels == 2 and bwf.bit_depth == bd and bwf.length_samples == frames
        assert bwf.bwf_time_reference == 96000
        assert len(bwf.smpte_umid32) == 32

    for bd, mode, frames in ((16, "silence", 123), (24, "sine", 257)):
        aif_path = tmp_path / f"test_{bd}_{mode}.aif"
        write_placeholder_aiff(
            aif_path, sample_rate=44100, channels=2, bit_depth=bd, frames=frames,
            mode=mode, frequency_hz=1000.0, gain_db=-18.0,
        )
        assert probe_aiff_header(aif_path) == (44100, 2, bd, frames)


def test_generate_missing_audio_relink_and_cli_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ptx_path = tmp_path / "offline.ptx"
    ptx_path.write_bytes(_build_session_with_audio_and_fade(sample_rate=44100, start_s=0))
    audio_dir = tmp_path / "Audio Files"

    # Dry-run writes nothing on disk.
    dry = generate_missing_audio(ptx_path, dry_run=True)
    assert dry.dry_run is True
    assert len(dry.created_files) == 2
    assert dry.skipped_unsupported == ("video_aud.mxf",)
    assert not audio_dir.exists()

    # Real run generates WAV + AIFF and skips MXF.
    sess = PtxSession.open(ptx_path)
    rep = sess.generate_missing_audio(mode="sine")
    assert len(rep.created_files) == 2
    assert rep.skipped_existing == ()
    assert rep.skipped_unsupported == ("video_aud.mxf",)
    assert probe_wav_header(audio_dir / "vox.wav") == (44100, 1, 24, 44100)
    assert probe_aiff_header(audio_dir / "pad.aif") == (44100, 2, 16, 22050)

    # Relink check finds both generated PCM files with zero format/bound errors (only video_aud.mxf remains missing).
    rchk = relink_check(sess)
    assert "vox.wav" in rchk.matched_files and "pad.aif" in rchk.matched_files
    assert [i.filename for i in rchk.issues] == ["video_aud.mxf"]

    # Second run without overwrite skips existing; overwrite=True regenerates them.
    rep2 = sess.generate_missing_audio()
    assert rep2.created_files == ()
    assert set(rep2.skipped_existing) == {"vox.wav", "pad.aif"}
    rep3 = sess.generate_missing_audio(overwrite=True)
    assert len(rep3.created_files) == 2

    # CLI: ptxlib decrypt (normal .ptx + --legacy + in-place refusal)
    b_ptx = tmp_path / "blank.ptx"
    builder = PtxSessionBuilder(sample_rate=48000, bit_depth=24)
    builder.add_audio_track("Vox")
    builder.save(b_ptx)
    dec_out = tmp_path / "blank.dec.bin"
    assert cli_main(["decrypt", str(b_ptx), "-o", str(dec_out)]) == 0
    assert dec_out.read_bytes()[0x14] == 0x5A
    with pytest.raises(ValueError, match="overwrite"):
        cli_main(["decrypt", str(b_ptx), "-o", str(b_ptx)])

    # CLI: ptxlib decrypt --legacy on a synthetic byte-rolling XOR legacy .ptf
    legacy_plain = bytearray(PTX_MAGIC + bytes([0x00, 0x01, (0x11 * 53) & 0xFF]))
    legacy_plain.extend(struct.pack("<BHII", 0x5A, 1, 4, 0))
    legacy_plain.extend(_zchunk(0x1028, bytes([3, 24]) + struct.pack("<I", 48000)))
    legacy_raw = bytes(legacy_plain[:0x14]) + bytes(
        legacy_plain[i] ^ ((0x42 + (i - 0x14) * 0x11) & 0xFF) for i in range(0x14, len(legacy_plain))
    )
    leg_ptf = tmp_path / "legacy.ptf"
    leg_ptf.write_bytes(legacy_raw)
    leg_dec_out = tmp_path / "legacy.dec.bin"
    assert cli_main(["decrypt", str(leg_ptf), "-o", str(leg_dec_out), "--legacy"]) == 0
    assert leg_dec_out.read_bytes()[0x14] == 0x5A

    # CLI: ptxlib gen-missing (--json and human-readable) on a fresh offline session
    cli_dir = tmp_path / "cli_case"
    cli_dir.mkdir()
    ptx_path2 = cli_dir / "offline2.ptx"
    ptx_path2.write_bytes(ptx_path.read_bytes())
    out_dir2 = cli_dir / "synth_out"
    capsys.readouterr()
    assert cli_main(["gen-missing", str(ptx_path2), "--out-dir", str(out_dir2), "--mode", "silence", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["created_files"]) == 2
    assert data["skipped_unsupported"] == ["video_aud.mxf"]
    assert (out_dir2 / "vox.wav").is_file() and (out_dir2 / "pad.aif").is_file()

    capsys.readouterr()
    assert cli_main(["gen-missing", str(ptx_path2), "--out-dir", str(out_dir2), "--dry-run"]) == 0
    text_out = capsys.readouterr().out
    assert "Would create 0 placeholder audio file(s)" in text_out
    assert "Skipped existing: 2" in text_out
