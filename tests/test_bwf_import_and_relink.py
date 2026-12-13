"""Tests for Phase 4: BWF/Pro Tools WAV engine, existing-session audio import, relink writer, and bundle export."""

from __future__ import annotations

from pathlib import Path
import struct

import pytest

from ptxlib import (
    PtxBwfMetadata,
    PtxSession,
    PtxSessionBuilder,
    PtxValidationError,
    clone_protools_wav,
    get_relink_write_status,
    read_bwf_metadata,
    verify_directory_0002,
)
from ptxlib.lowlevel import scan_riff_chunks
from ptxlib.patches import patch_import_audio, patch_relink_clip


def _make_pt_bwf_wav(
    path: Path,
    *,
    sample_rate: int = 48000,
    channels: int = 1,
    bit_depth: int = 24,
    frames: int = 48000,
    time_reference: int = 0,
    stem: str = "SourceStem",
    file_id8: bytes = b"\x11\x22\x33\x44\x55\x66\x77\x88",
    umid_material16: bytes = b"\xaa" * 16,
    minf_filetime: int = 133_000_000_000_000_000,
    pcm_fill_byte: int = 0x10,
    include_pt_chunks: bool = True,
) -> Path:
    ba = channels * (bit_depth // 8)
    data = bytes([pcm_fill_byte & 0xFF]) * (frames * ba)
    fmt = struct.pack("<HHIIHH", 1, channels, sample_rate, sample_rate * ba, ba, bit_depth)

    bext = bytearray(602)
    bext[0:11] = b"UnitTestBWF"
    bext[256:265] = b"Pro Tools"
    bext[288:300] = b"ORIGREF00001"
    bext[320:330] = b"2026-01-15"
    bext[330:338] = b"12:34:56"
    struct.pack_into("<Q", bext, 338, time_reference)
    struct.pack_into("<H", bext, 346, 1)
    label16 = bytes.fromhex("060a2b340101010501010f1013000000")
    bext[348:364] = label16
    bext[364:380] = umid_material16

    def _chunk(cid: bytes, payload: bytes) -> bytes:
        pad = b"\x00" if (len(payload) & 1) else b""
        return cid + struct.pack("<I", len(payload)) + payload + pad

    parts = [b"WAVE", _chunk(b"bext", bytes(bext)), _chunk(b"fmt ", fmt)]
    if include_pt_chunks:
        minf = struct.pack("<QQ", minf_filetime, 0)
        umid = (b"\x00" * 7) + b"\x2a" + file_id8 + (b"\x00" * 8)
        stem_b = stem.encode("utf-8")
        regn = bytearray(60)
        regn[11:20] = b"\x2a" + file_id8
        struct.pack_into("<Q", regn, 28, frames)
        struct.pack_into("<QQ", regn, 44, time_reference, time_reference)
        regn_full = bytes(regn) + struct.pack("<I", len(stem_b)) + stem_b + b"\x01\x02\x03\x04"
        parts.extend([_chunk(b"minf", minf), _chunk(b"umid", umid), _chunk(b"regn", regn_full)])
    parts.append(_chunk(b"data", data))
    body = b"".join(parts)
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    return path


def test_bwf_metadata_roundtrip_and_clone_with_resized_regn_and_pcm_swap(tmp_path: Path) -> None:
    src = _make_pt_bwf_wav(
        tmp_path / "orig.wav",
        sample_rate=48000, channels=2, bit_depth=24, frames=48000,
        time_reference=172800000, stem="Short", pcm_fill_byte=0x11,
    )
    meta0 = read_bwf_metadata(src)
    assert isinstance(meta0, PtxBwfMetadata)
    assert meta0.sample_rate == 48000
    assert meta0.channels == 2
    assert meta0.bit_depth == 24
    assert meta0.length_samples == 48000
    assert meta0.bwf_time_reference == 172800000
    assert meta0.originator_reference == "ORIGREF00001"
    assert meta0.origination_date == "2026-01-15"
    assert meta0.origination_time == "12:34:56"
    assert meta0.file_id8 == b"\x11\x22\x33\x44\x55\x66\x77\x88"
    assert meta0.smpte_umid32[:16] == bytes.fromhex("060a2b340101010501010f1013000000")
    assert meta0.regn_stem == "Short"
    assert meta0.regn_time_references == (172800000, 172800000)

    # 1) Clone with a longer odd-byte stem (forces regn resize + RIFF size update + odd pad byte).
    dst_resized = tmp_path / "cloned_resized.wav"
    meta1 = clone_protools_wav(src, dst_resized, new_stem="MuchLongerStemName1", new_time_reference=240000)
    meta1_read = read_bwf_metadata(dst_resized)
    assert meta1_read is not None
    assert meta1_read.file_id8 == meta1.file_id8
    assert meta1_read.file_id8 != meta0.file_id8
    assert meta1_read.smpte_umid32[:16] == meta0.smpte_umid32[:16]
    assert meta1_read.smpte_umid32[16:] != meta0.smpte_umid32[16:]
    assert meta1_read.originator_reference != meta0.originator_reference
    assert meta1_read.minf_filetime != meta0.minf_filetime
    assert meta1_read.bwf_time_reference == 240000
    assert meta1_read.regn_stem == "MuchLongerStemName1"
    assert meta1_read.regn_time_references == (240000, 240000)

    # 2) Clone with compatible replacement PCM data stream.
    rep_ok = _make_pt_bwf_wav(
        tmp_path / "rep_ok.wav", sample_rate=48000, channels=2, bit_depth=24, frames=48000, pcm_fill_byte=0x5A, include_pt_chunks=False,
    )
    dst_swapped = tmp_path / "cloned_swapped.wav"
    clone_protools_wav(src, dst_swapped, new_stem="Short", replacement_audio_path=rep_ok)
    with dst_swapped.open("rb") as fh:
        chunks = scan_riff_chunks(fh)
        d_off, d_sz = chunks[b"data"][0]
        fh.seek(d_off)
        sample_slice = fh.read(64)
        assert d_sz == 48000 * 6
        assert sample_slice == b"\x5a" * 64

    # 3) Reject incompatible replacement PCM (wrong channels, wrong sample rate, wrong data length) & in-place overwrite.
    rep_bad_ch = _make_pt_bwf_wav(tmp_path / "bad_ch.wav", channels=1, frames=48000, include_pt_chunks=False)
    rep_bad_len = _make_pt_bwf_wav(tmp_path / "bad_len.wav", channels=2, frames=24000, include_pt_chunks=False)
    with pytest.raises(PtxValidationError, match="does not match source WAV fmt"):
        clone_protools_wav(src, tmp_path / "fail1.wav", replacement_audio_path=rep_bad_ch)
    with pytest.raises(PtxValidationError, match="data length"):
        clone_protools_wav(src, tmp_path / "fail2.wav", replacement_audio_path=rep_bad_len)
    with pytest.raises(PtxValidationError, match="Refusing to overwrite source WAV"):
        clone_protools_wav(src, src)
    assert not (tmp_path / "fail1.wav").exists()
    assert not (tmp_path / "fail2.wav").exists()


def test_import_audio_onto_existing_mono_and_stereo_tracks_with_bwf_spot(tmp_path: Path) -> None:
    audio_dir = tmp_path / "SessionA" / "Audio Files"
    audio_dir.mkdir(parents=True)
    mono_wav = _make_pt_bwf_wav(audio_dir / "vox.wav", channels=1, frames=96000, time_reference=144000)
    stereo_wav = _make_pt_bwf_wav(audio_dir / "music.wav", channels=2, frames=96000, time_reference=48000)
    wrong_sr = _make_pt_bwf_wav(audio_dir / "wrong441.wav", sample_rate=44100, channels=1, frames=44100)

    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Vox", format="Mono")
    b.add_audio_track("Music", format="Stereo")
    base_ptx = tmp_path / "SessionA" / "SessionA.ptx"
    b.save(base_ptx)

    # Import mono spotted to BWF time reference + stereo trimmed subclip via fluent editor.
    with PtxSession.open(base_ptx).edit() as ed:
        ed.track("Vox").import_audio(mono_wav, spot_to_bwf=True)
        ed.track("Music").import_audio(stereo_wav, at=24000, source_offset=12000, length=48000, clip_name="MusicCut")
        patched = ed.to_bytes()

    assert verify_directory_0002(patched).is_exact
    sess = PtxSession.from_bytes(patched, file_path=str(base_ptx))
    assert len(sess.audio_files) == 2
    assert sess.track("Vox").clips[0].start_sample == 144000
    assert sess.track("Vox").clips[0].length_samples == 96000
    assert sess.clips[sess.track("Vox").clips[0].clip_index].is_virtual is False

    music_plcs = sorted(sess.track("Music").clips, key=lambda p: p.channel)
    assert [(p.clip_name, p.start_sample, p.length_samples) for p in music_plcs] == [
        ("MusicCut.L", 24000, 48000),
        ("MusicCut.R", 24000, 48000),
    ]
    assert all(sess.clips[p.clip_index].is_virtual for p in music_plcs)

    rep = sess.relink_check(search_dir=tmp_path / "SessionA")
    assert rep.ok is True
    assert rep.checked_files == 2

    # Validation guards: wrong sample rate and channel mismatch must raise PtxValidationError.
    with pytest.raises(PtxValidationError, match="sample rate"):
        patch_import_audio(patched, "Vox", wrong_sr, 0)
    with pytest.raises(PtxValidationError, match="channel count"):
        patch_import_audio(patched, "Vox", stereo_wav, 0)


def test_relink_preflight_and_isolated_clip_relink_with_rollback(tmp_path: Path) -> None:
    audio_dir = tmp_path / "Mix" / "Audio Files"
    audio_dir.mkdir(parents=True)
    orig_wav = _make_pt_bwf_wav(audio_dir / "take1.wav", channels=1, frames=96000, stem="take1", pcm_fill_byte=0x22)
    rep_wav = _make_pt_bwf_wav(tmp_path / "processed.wav", channels=1, frames=96000, pcm_fill_byte=0x77, include_pt_chunks=False)

    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Lead", format="Mono").add_clip(orig_wav, at=0)
    b.add_aux_track("BusAux", format="Stereo")
    ptx_path = tmp_path / "Mix" / "Mix.ptx"
    b.save(ptx_path)

    # Duplicate the placement onto 192000 so TWO placements share original clip 0.
    with PtxSession.open(ptx_path).edit() as ed:
        ed.track("Lead").clip_at(0).duplicate_to(192000)
        dup_bytes = ed.to_bytes()
    sess_dup = PtxSession.from_bytes(dup_bytes, file_path=str(ptx_path))

    # Preflight status checks (supported & unsupported cases).
    ok_status = sess_dup.relink_write_status("Lead", 0)
    assert ok_status.supported is True
    assert ok_status.code == "ok"
    assert ok_status.clip_index == 0
    assert ok_status.audio_file_index == 0

    assert get_relink_write_status(sess_dup, "MissingTrack", 0).code == "track_not_found"
    assert get_relink_write_status(sess_dup, "BusAux", 0).code == "unsupported_track_type"
    assert get_relink_write_status(sess_dup, "Lead", 999999).code == "clip_not_found"

    # Relink ONLY the placement at 192000 to a fresh cloned WAV with replacement PCM!
    new_wav = audio_dir / "take1_clean.wav"
    with sess_dup.edit() as ed:
        ed.track("Lead").clip_at(192000).relink_to(
            source_audio_path=orig_wav,
            new_audio_path=new_wav,
            new_clip_name="take1_clean",
            replacement_audio_path=rep_wav,
        )
        relinked_bytes = ed.to_bytes()

    assert verify_directory_0002(relinked_bytes).is_exact
    assert new_wav.is_file()
    sess_rel = PtxSession.from_bytes(relinked_bytes, file_path=str(ptx_path))
    assert len(sess_rel.audio_files) == 2
    plcs = sorted(sess_rel.track("Lead").clips, key=lambda c: c.start_sample)
    assert len(plcs) == 2
    # Sibling placement at 0 is UNCHANGED (still points to take1.wav / clip 0).
    assert plcs[0].start_sample == 0
    assert plcs[0].audio_file_name == "take1.wav"
    assert plcs[0].clip_index == 0
    # Relinked placement at 192000 points to new take1_clean.wav and new cloned clip!
    assert plcs[1].start_sample == 192000
    assert plcs[1].audio_file_name == "take1_clean.wav"
    assert plcs[1].clip_name == "take1_clean"
    assert plcs[1].clip_index != 0

    rep = sess_rel.relink_check(search_dir=tmp_path / "Mix")
    assert rep.ok is True
    assert set(rep.matched_files) == {"take1.wav", "take1_clean.wav"}

    # Error cleanup: mismatched replacement WAV must NOT leave orphan destination file on disk.
    bad_rep = _make_pt_bwf_wav(tmp_path / "short.wav", channels=1, frames=1000, include_pt_chunks=False)
    orphan_dst = audio_dir / "should_not_exist.wav"
    with pytest.raises(PtxValidationError):
        patch_relink_clip(
            dup_bytes, "Lead", 0,
            source_audio_path=orig_wav, new_audio_path=orphan_dst, replacement_audio_path=bad_rep,
        )
    assert not orphan_dst.exists()


def test_builder_bwf_spot_overlap_priority_and_save_bundle(tmp_path: Path) -> None:
    src_dir = tmp_path / "source_stems"
    src_dir.mkdir()
    w1 = _make_pt_bwf_wav(src_dir / "kick.wav", channels=1, frames=48000, time_reference=96000)
    w2 = _make_pt_bwf_wav(src_dir / "snare.wav", channels=1, frames=48000, time_reference=0)

    # 1) Conflicting overlap-priority ordering (overlapping clip declared later with earlier start) must raise.
    bad_b = PtxSessionBuilder(sample_rate=48000)
    bad_t = bad_b.add_audio_track("Drums", format="Mono")
    bad_t.add_clip(w1, at=48000, clip_name="Later")
    bad_t.add_clip(w2, at=24000, clip_name="EarlierOverlapping")
    with pytest.raises(PtxValidationError, match="reverse chronological order"):
        bad_b.to_bytes()

    # 2) Non-overlapping out-of-order clips sort cleanly + spot_to_bwf + save_bundle passes relink & 0x0002.
    good_b = PtxSessionBuilder(sample_rate=48000)
    t_kick = good_b.add_audio_track("Kick", format="Mono")
    t_kick.add_clip(w1, spot_to_bwf=True)  # spotted to 96000
    t_kick.add_clip(w2, at=0)              # non-overlapping earlier clip added second -> sorted chronologically

    bundle_dir = tmp_path / "DeliveredMix"
    res = good_b.save_bundle(bundle_dir, session_name="FinalMix")
    assert res["directory_0002_exact"] is True
    assert res["relink_ok"] is True
    assert res["ptx_path"] == (bundle_dir / "FinalMix.ptx").resolve()
    assert (bundle_dir / "Audio Files" / "kick.wav").is_file()
    assert (bundle_dir / "Audio Files" / "snare.wav").is_file()

    # Verify parsed session has real BWF UMID/file_id and sorted placements.
    sess = PtxSession.open(res["ptx_path"])
    assert verify_directory_0002(res["ptx_path"]).is_exact
    assert sess.relink_check().ok is True
    plcs = sess.track("Kick").clips
    assert [(p.audio_file_name, p.start_sample) for p in plcs] == [("snare.wav", 0), ("kick.wav", 96000)]
    assert sess.clips[plcs[1].clip_index].original_timestamp_samples == 96000
