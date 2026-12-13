"""Regression tests for P0 correctness/security blockers and P1 defensive hardening."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import zlib

import pytest

from ptxlib import (
    PtxAudioFile,
    PtxBuffer,
    PtxClip,
    PtxClipPlacement,
    PtxSession,
    PtxSessionBuilder,
    PtxSessionSpec,
    PtxUnsupportedTemplateError,
    PtxValidationError,
    Timecode,
    create_blank_ptx_bytes,
    generate_missing_audio,
    parse_time_to_ticks,
    rebuild_directory_0002,
    resolve_audio_events,
    verify_directory_0002,
    write_placeholder_aiff,
    write_placeholder_wav,
)
from ptxlib.lowlevel import atomic_write_bytes
from ptxlib.patches import (
    patch_add_fade,
    patch_clip_gains,
    patch_session_settings,
    patch_set_track_folder,
    patch_slot_a_trim_gains,
    patch_track_automation,
    patch_track_states,
)
from ptxlib._patching.document import atomic_ptx_buffer
from ptxlib.cli import main as cli_main
from ptxlib._core.codec import decrypt_ptx, encrypt_ptx, iter_top_chunks, validate_index_0002
from ptxlib._parsing.legacy_parser import _parse_legacy_audio_files
from ptxlib._parsing.parser_timeline import _parse_103a_entries, parse_compound_clips
from ptxlib._patching.inserts import patch_insert_state_on_buffer
from ptxlib._core.trim_codecs import decode_trackcontrol_dgct_zip
from ptxlib._writing.chunks import patch_session_ui_state_decrypted
from ptxlib._writing.midi import serialize_clip_group_262b, serialize_midi_placement_1056
from ptxlib._writing.primitives import build_zchunk, encode_lp_str
from ptxlib._writing.timing import compute_start_frames_204d


def test_p0_fade_out_with_index_ge_1_follows_clip_move_and_delete(tmp_path: Path) -> None:
    """Fade-out with fade_index >= 1 must move and delete with its owning clip (0x104F offset 11)."""
    wav = tmp_path / "Stem.wav"
    write_placeholder_wav(wav, sample_rate=48000, channels=1, frames=96000)
    b = PtxSessionBuilder(sample_rate=48000)
    t = b.add_audio_track("Vox", format="Mono")
    t.add_clip(wav, at=0, length=24000, clip_name="C0", fade_in_ms=25.0)
    t.add_clip(wav, at=48000, length=24000, clip_name="C1")
    raw0 = b.to_bytes()
    # Add an end-anchored fade-out at exact clip_end == 72000 (fade_index 1 -> exercises _entry_clip_index at offset 11)
    raw0, _ = patch_add_fade(raw0, "Vox", "out", 72000, 2400, pre_samples=2400)
    s0 = PtxSession.from_bytes(raw0)
    assert len(s0.fades) == 2
    fout0 = next(fp for fp in s0.track("Vox").fade_placements if s0.fades[fp.fade_index].fade_type == "out")
    assert fout0.fade_index == 1 and fout0.start_sample == 72000

    # Move C1 from 48000 -> 60000: fade-out (index 1) must follow to 84000
    with s0.edit() as ed:
        ed.track("Vox").clip_at(48000).move_to(60000)
        raw_moved = ed.to_bytes()
    s_moved = PtxSession.from_bytes(raw_moved)
    fouts = [fp for fp in s_moved.track("Vox").fade_placements if fp.fade_index == 1]
    assert len(fouts) == 1 and fouts[0].start_sample == 84000

    # Delete C1 at 60000: fade-out (index 1) must be removed too (not orphaned!)
    with s_moved.edit() as ed2:
        ed2.track("Vox").clip_at(60000).delete()
        raw_del = ed2.to_bytes()
    s_del = PtxSession.from_bytes(raw_del)
    assert not any(fp.fade_index == 1 for fp in s_del.track("Vox").fade_placements)
    assert any(fp.fade_index == 0 for fp in s_del.track("Vox").fade_placements)


def test_p0_compound_clip_ffff_ffff_no_cross_contamination() -> None:
    """Audio & MIDI 0x262B groups use 0xFFFF_FFFF sentinels and never cross-bind playlists."""
    aud_grp = serialize_clip_group_262b("AudioGrp", start_pos=0, length_pos=48000, member_playlist_index=0, group_id=1, is_ticks=False)
    midi_grp0 = serialize_clip_group_262b("MidiGrp0", start_pos=0, length_pos=960000, member_playlist_index=0, group_id=2, is_ticks=True)
    midi_grp1 = serialize_clip_group_262b("MidiGrp1", start_pos=960000, length_pos=960000, member_playlist_index=1, group_id=3, is_ticks=True)
    c262c = build_zchunk(0x262C, struct.pack("<I", 3) + aud_grp + midi_grp0 + midi_grp1, version=1)

    # 0x2428 audio member list (1 playlist containing 1 audio placement)
    p4f = build_zchunk(0x104F, struct.pack("<BBI", 0, 0, 0) + (b"\x00" * 16), version=5)
    p50 = build_zchunk(0x1050, p4f + b"\x00" + struct.pack("<Q", 0) + b"\x00\x00", version=1)
    l52 = build_zchunk(0x1052, encode_lp_str("A0") + struct.pack("<I", 1) + p50, version=4)
    c1054 = build_zchunk(0x1054, struct.pack("<I", 1) + l52, version=1)
    c2428 = build_zchunk(0x2428, c1054, version=1)

    # 0x242E MIDI member lists (2 playlists: playlist 0 has clip 10, playlist 1 has clip 20)
    m_p0 = serialize_midi_placement_1056(10, 0)
    m_p1 = serialize_midi_placement_1056(20, 0)
    t0 = build_zchunk(0x1057, encode_lp_str("M0") + struct.pack("<I", 1) + m_p0, version=2)
    t1 = build_zchunk(0x1057, encode_lp_str("M1") + struct.pack("<I", 1) + m_p1, version=2)
    c1058 = build_zchunk(0x1058, struct.pack("<I", 2) + t0 + t1, version=1)
    c242e = build_zchunk(0x242E, c1058, version=1)

    comps = parse_compound_clips(c262c, c2428, c242e)
    assert len(comps) == 3

    # Audio group must NOT inherit MIDI playlist 0
    assert comps[0].name == "AudioGrp"
    assert comps[0].member_playlist_index == 0
    assert comps[0].member_midi_playlist_index is None
    assert len(comps[0].members) == 1
    assert comps[0].midi_members == []

    # MIDI group 0 must NOT inherit audio playlist 0
    assert comps[1].name == "MidiGrp0"
    assert comps[1].member_playlist_index is None
    assert comps[1].member_midi_playlist_index == 0
    assert comps[1].members == []
    assert [m.clip_index for m in comps[1].midi_members] == [10]

    # MIDI group 1 must bind MIDI playlist 1 (not playlist 0!)
    assert comps[2].name == "MidiGrp1"
    assert comps[2].member_playlist_index is None
    assert comps[2].member_midi_playlist_index == 1
    assert comps[2].members == []
    assert [m.clip_index for m in comps[2].midi_members] == [20]


def test_p0_nested_three_clip_overlap_preserves_middle_tail() -> None:
    """Nested 3-clip overlap A=[0,1000), B=[100,900), C=[200,300) preserves B[300..900] with valid offsets."""
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Comp", format="Mono")
    raw = b.to_bytes()
    sess = PtxSession.from_bytes(raw)
    sess.audio_files = [PtxAudioFile(0, 1, "a.wav", "Audio Files", 48000, 1, 24, 48000, 1.0, 0)]
    sess.clips = [
        PtxClip(index=0, name="A", clip_id="c0", audio_file_index=0, start_sample=0, length_samples=1000, timeline_length_samples=1000),
        PtxClip(index=1, name="B", clip_id="c1", audio_file_index=0, start_sample=0, length_samples=800, timeline_length_samples=800),
        PtxClip(index=2, name="C", clip_id="c2", audio_file_index=0, start_sample=0, length_samples=100, timeline_length_samples=100),
    ]
    trk = sess.track("Comp")
    trk.clips = [
        PtxClipPlacement(channel=0, clip_index=0, clip_name="A", audio_file_name="a.wav", start_sample=0, length_samples=1000, end_sample=1000),
        PtxClipPlacement(channel=0, clip_index=1, clip_name="B", audio_file_name="a.wav", start_sample=100, length_samples=800, end_sample=900),
        PtxClipPlacement(channel=0, clip_index=2, clip_name="C", audio_file_name="a.wav", start_sample=200, length_samples=100, end_sample=300),
    ]
    events = resolve_audio_events(sess, "Comp", trim_overlaps=True)
    spans = [(e.clip_name, e.start_sample, e.end_sample, e.source_offset_samples) for e in events]
    assert spans == [
        ("A", 0, 100, 0),
        ("B", 100, 200, 0),
        ("C", 200, 300, 0),
        ("B", 300, 900, 200),
        ("A", 900, 1000, 900),
    ]
    assert all(e.source_offset_samples >= 0 for e in events)


def test_p0_parse_time_to_ticks_forwards_start_frames_for_smpte_strings() -> None:
    """String SMPTE timecodes must produce the exact same tick value as Timecode(...) with start_frames."""
    tc_ticks = parse_time_to_ticks(
        Timecode("01:00:05:00"), sample_rate=48000, tempo_bpm=120.0, fps_code=1, start_frames=86400,
    )
    str_ticks = parse_time_to_ticks(
        "01:00:05:00", sample_rate=48000, tempo_bpm=120.0, fps_code=1, start_frames=86400,
    )
    assert str_ticks == tc_ticks
    assert str_ticks == 9_600_000  # 5.0 s at 120 BPM = 10 quarter notes


def test_p0_short_2016_grid_relative_does_not_corrupt() -> None:
    """Patching grid_relative on a short 0x2016 chunk (< 1783 bytes) must not overwrite unrelated bytes."""
    dec, _ = decrypt_ptx(create_blank_ptx_bytes())
    chunks = iter_top_chunks(dec, strict=True)
    idx_chunk = next(c for c in chunks if c.tag == 0x0002)
    short_c2016 = build_zchunk(0x2016, b"\xAA" * 191, version=29)  # total len = 200 (45 <= 200 < 1783)
    buf = bytearray(dec[: idx_chunk.offset] + short_c2016 + dec[idx_chunk.offset :])
    c16 = next(c for c in iter_top_chunks(bytes(buf), strict=True) if c.tag == 0x2016)
    orig_c16 = bytes(buf[c16.offset : c16.offset + len(c16.raw)])
    patch_session_ui_state_decrypted(buf, grid_relative=True)
    assert bytes(buf[c16.offset : c16.offset + len(c16.raw)]) == orig_c16
    assert buf[c16.offset + len(c16.raw) - 45] == 0xAA


def test_p0_atomic_write_and_cli_path_and_recipe_guards(tmp_path: Path) -> None:
    """atomic_write_bytes and CLI must reject UNC/device paths and deeply nested JSON recipes."""
    with pytest.raises(PtxValidationError):
        atomic_write_bytes(r"\\attacker\share\leak.ptx", b"test")
    with pytest.raises(PtxValidationError):
        atomic_write_bytes("CON", b"test")

    src = tmp_path / "Src.ptx"
    src.write_bytes(PtxSessionBuilder(sample_rate=48000).to_bytes())
    deep_recipe = tmp_path / "deep.json"
    deep_recipe.write_text("[" * 200 + "]" * 200, encoding="utf-8")
    with pytest.raises(PtxValidationError, match="nesting depth"):
        cli_main(["patch", str(src), str(deep_recipe), "--out", str(tmp_path / "out.ptx")])

    ok_recipe = tmp_path / "ok.json"
    ok_recipe.write_text(json.dumps({"tracks": []}), encoding="utf-8")
    with pytest.raises(PtxValidationError):
        cli_main(["patch", str(src), str(ok_recipe), "--out", r"\\attacker\share\sub\out.ptx"])


def test_p0_clear_input_aux_routing_folder_and_set_folder_contiguity(tmp_path: Path) -> None:
    """TrackEditor.clear_input and CLI input:null clear Aux/RoutingFolder; set_folder preserves contiguity."""
    b = PtxSessionBuilder(sample_rate=48000)
    bus = b.add_bus("SubBus", format="Stereo")
    b.add_audio_track("A1", format="Stereo").set_input(bus)
    b.add_aux_track("VerbAux", format="Stereo").set_input(bus)
    b.add_folder("DRUMS", routing=True, format="Stereo").set_input(bus)
    b.add_audio_track("T3", format="Stereo")
    raw0 = b.to_bytes()
    s0 = PtxSession.from_bytes(raw0)
    assert s0.track("VerbAux").input_path is not None and s0.track("VerbAux").input_path.name == "SubBus"
    assert s0.track("DRUMS").input_path is not None and s0.track("DRUMS").input_path.name == "SubBus"

    # TrackEditor.clear_input() must work on Audio, Aux, AND RoutingFolder
    with s0.edit() as ed:
        ed.track("A1").clear_input()
        ed.track("VerbAux").clear_input()
        ed.track("DRUMS").clear_input()
        # TrackEditor.set_folder() must move T3 contiguously into DRUMS
        ed.track("T3").set_folder("DRUMS")
        raw1 = ed.to_bytes()
    s1 = PtxSession.from_bytes(raw1)
    assert s1.track("A1").input_path is None
    assert s1.track("VerbAux").input_path is None
    assert s1.track("DRUMS").input_path is None
    assert s1.track("T3").parent_folder_name == "DRUMS"
    assert [t.name for t in s1.tracks].index("T3") == [t.name for t in s1.tracks].index("DRUMS") + 1
    assert validate_index_0002(decrypt_ptx(raw1)[0])

    # Standalone patch_set_track_folder must also maintain contiguity so reorder_tracks succeeds
    raw2, _ = patch_set_track_folder(raw1, "A1", "DRUMS")
    s2 = PtxSession.from_bytes(raw2)
    names2 = [t.name for t in s2.tracks]
    assert names2.index("DRUMS") < names2.index("T3") < names2.index("A1")
    with s2.edit() as ed_re:
        ed_re.reorder_tracks(["VerbAux", "DRUMS", "A1", "T3"])
        raw3 = ed_re.to_bytes()
    assert [t.name for t in PtxSession.from_bytes(raw3).tracks] == ["VerbAux", "DRUMS", "A1", "T3"]

    # CLI recipe {"input": null} on Aux track must clear input
    src = tmp_path / "AuxSrc.ptx"
    src.write_bytes(raw0)
    rec = tmp_path / "clear_aux.json"
    rec.write_text(json.dumps({"tracks": [{"track": "VerbAux", "input": None}]}), encoding="utf-8")
    out = tmp_path / "AuxOut.ptx"
    assert cli_main(["patch", str(src), str(rec), "--out", str(out)]) == 0
    assert PtxSession.open(out).track("VerbAux").input_path is None


def test_p1_opaque_1038_decoy_blobs_never_corrupted_on_write_or_read() -> None:
    """Decoy Z-chunks & strings embedded inside opaque 0x1038 plugin blobs must be skipped on read and write."""
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_bus("SubBus", format="Stereo")
    t = b.add_audio_track("Vox", format="Stereo").set_output("SubBus")
    t.add_insert("A", "Trim")
    raw0 = b.to_bytes()
    dec, delta = decrypt_ptx(raw0)
    k0 = raw0[0x14] ^ 0x5A

    # Stuff decoy 0x2030 marker, 0x260A curve, 0x2010, 0x260E, 0x2614, and 0x2434 inside the 0x1038 payload
    decoy_marker = build_zchunk(0x2030, struct.pack("<I", 1) + build_zchunk(0x2077, b"\x01\x00\x00\x00\x00\x00" + encode_lp_str("Phantom") + b"\x00" * 16, version=2), version=5)
    decoy_260e = build_zchunk(0x260E, b"\x00\x00\x00\x00" + encode_lp_str("SubBus") + b"\x00" * 16, version=9)
    decoy_260a = build_zchunk(0x260A, b"\x01\x46\x01\x00" + struct.pack("<I", 20) + b"\x00\x00\x01\x00\x00\x00\x02\x00\x00\x00" + struct.pack("<Qhh", 0, 0, 0) + b"\x00\x00", version=1)
    decoy_2614 = build_zchunk(0x2614, struct.pack("<I", 0), version=1)
    decoy_inner = decoy_marker + decoy_260e + decoy_260a + decoy_2614 + b"DGCTjuce d_fake\x00\x00" + struct.pack(">d", 99.0)
    decoy_sub = struct.pack(">II", 56 + len(decoy_inner), 0) + b"DigiTrimTR11DECY" + b"Decoy".ljust(32, b"\x00") + decoy_inner

    c2624 = next(c for c in iter_top_chunks(dec, strict=True) if c.tag == 0x2624)
    p1038 = dec.find(b"\x38\x10", c2624.offset) - 7
    old_sz = struct.unpack_from("<I", dec, p1038 + 3)[0]
    old_1038 = dec[p1038 : p1038 + 7 + old_sz]
    old_inner_len = struct.unpack_from("<I", old_1038, 13)[0]
    new_1038 = build_zchunk(
        0x1038,
        struct.pack("<II", 2, old_inner_len + len(decoy_sub)) + old_1038[17 : 17 + old_inner_len] + decoy_sub + b"\x00\x00\x00\x00",
        version=2,
    )
    from ptxlib._patching.document import find_insert_slot_span, splice_nested
    ptx_buf = PtxBuffer.from_encrypted(raw0)
    anc, s_start, s_end, _ = find_insert_slot_span(ptx_buf, ptx_buf.session.track("Vox"), 0)
    p15 = ptx_buf.data.find(b"\x15\x26", s_start, s_end) - 7
    p13 = ptx_buf.data.find(b"\x13\x26", p15, s_end) - 7
    p38 = ptx_buf.data.find(b"\x38\x10", p13, s_end) - 7
    old_38_end = p38 + 7 + struct.unpack_from("<I", ptx_buf.data, p38 + 3)[0]
    splice_nested(ptx_buf.data, p38, old_38_end, new_1038, (*anc, s_start, p15, p13))
    ptx_buf.invalidate()
    seeded_raw = encrypt_ptx(bytes(ptx_buf.data), delta, k0=k0)
    seeded_raw = rebuild_directory_0002(seeded_raw)

    # Read must not see phantom marker or phantom control
    s_read = PtxSession.from_bytes(seeded_raw)
    assert s_read.markers == []
    assert "fake" not in (s_read.track("Vox").inserts[0].state.controls if s_read.track("Vox").inserts[0].state else {})

    # Write mutations (rename bus, track timebase, track inactive, insert plugin automation) must NOT corrupt decoy_sub
    with s_read.edit() as ed:
        ed.rename_bus("SubBus", "MixBus")
        ed.track("Vox").set_timebase("Ticks").set_inactive(True)
        ed.track("Vox").automate_plugin("A", "gai2", [(0, 0.5), (960000, 0.75)], timebase="Ticks")
        mut_raw = ed.to_bytes()
    dec_mut, _ = decrypt_ptx(mut_raw)
    assert decoy_sub in dec_mut
    s_mut = PtxSession.from_bytes(mut_raw)
    assert s_mut.track("Vox").main_output is not None and s_mut.track("Vox").main_output.name == "MixBus"
    assert s_mut.track("Vox").timebase == "Ticks" and s_mut.track("Vox").is_inactive is True
    assert len(s_mut.track("Vox").inserts[0].automation) == 1


def test_p1_strict_write_version_caps_and_permissive_read_warnings(tmp_path: Path) -> None:
    """Newer chunk versions raise PtxUnsupportedTemplateError on write and emit warnings on read."""
    wav = tmp_path / "Tone.wav"
    write_placeholder_wav(wav, sample_rate=48000, channels=1, frames=48000)
    b = PtxSessionBuilder(sample_rate=48000)
    t = b.add_audio_track("Vox", format="Mono")
    t.add_clip(wav, at=0, length=24000)
    t.add_insert("A", "Trim")
    raw0 = b.to_bytes()
    dec0, delta = decrypt_ptx(raw0)
    k0 = raw0[0x14] ^ 0x5A

    def _bump_all(tag: int, new_ver: int) -> bytes:
        buf = bytearray(dec0)
        if tag in (0x1028, 0x204D):
            off = next(c.offset for c in iter_top_chunks(dec0, strict=True) if c.tag == tag)
            struct.pack_into("<H", buf, off + 1, new_ver)
            return encrypt_ptx(bytes(buf), delta, k0=k0)
        needle = struct.pack("<H", tag)
        pos = 0
        while True:
            hit = dec0.find(needle, pos)
            if hit == -1:
                break
            off = hit - 7
            if off >= 0x1F and dec0[off] == 0x5A:
                struct.pack_into("<H", buf, off + 1, new_ver)
            pos = hit + 2
        return encrypt_ptx(bytes(buf), delta, k0=k0)

    # 0x1028 v11
    r_1028 = _bump_all(0x1028, 11)
    assert any("0x1028" in w and "11" in w for w in PtxSession.from_bytes(r_1028).warnings)
    with pytest.raises(PtxUnsupportedTemplateError):
        patch_session_settings(r_1028, sample_rate=96000)

    # 0x204D v8
    r_204d = _bump_all(0x204D, 8)
    assert any("0x204d" in w and "8" in w for w in PtxSession.from_bytes(r_204d).warnings)
    with pytest.raises(PtxUnsupportedTemplateError):
        patch_session_settings(r_204d, fps_code=1)

    # 0x251A v11
    r_251a = _bump_all(0x251A, 11)
    assert any("0x251a" in w and "11" in w for w in PtxSession.from_bytes(r_251a).warnings)
    with pytest.raises(PtxUnsupportedTemplateError):
        patch_track_states(r_251a, {"Vox": {"hidden": True}})

    # 0x2628 v6
    r_2628 = _bump_all(0x2628, 6)
    assert any("0x2628" in w and "6" in w for w in PtxSession.from_bytes(r_2628).warnings)
    with pytest.raises(PtxUnsupportedTemplateError):
        patch_clip_gains(r_2628, {"Vox": -3.0})

    # 0x2613 v11
    r_2613 = _bump_all(0x2613, 11)
    assert any("0x2613" in w and "11" in w for w in PtxSession.from_bytes(r_2613).warnings)
    with pytest.raises(PtxUnsupportedTemplateError):
        patch_insert_state_on_buffer(PtxBuffer.from_encrypted(r_2613), "Vox", "A", is_active=False)

    # 0x2016 v37
    chunks = iter_top_chunks(dec0, strict=True)
    idx_ch = next(c for c in chunks if c.tag == 0x0002)
    big_2016 = build_zchunk(0x2016, b"\x00" * 1800, version=37)
    buf16 = bytearray(dec0[: idx_ch.offset] + big_2016 + dec0[idx_ch.offset :])
    r_2016 = rebuild_directory_0002(encrypt_ptx(bytes(buf16), delta, k0=k0))
    assert any("0x2016" in w and "37" in w for w in PtxSession.from_bytes(r_2016).warnings)
    with pytest.raises(PtxUnsupportedTemplateError):
        patch_session_ui_state_decrypted(bytearray(decrypt_ptx(r_2016)[0]), grid_relative=True)


def test_p1_baseexception_rollback_and_automation_timebase_merge_guard() -> None:
    """KeyboardInterrupt rolls back atomic_ptx_buffer; merge=True rejects mismatched Samples vs Ticks."""
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Vox", format="Mono")
    raw = b.to_bytes()
    ptx_buf = PtxBuffer.from_encrypted(raw)
    snap = bytes(ptx_buf.data)
    with pytest.raises(KeyboardInterrupt):
        with atomic_ptx_buffer(ptx_buf):
            ptx_buf.data[0x1F:0x23] = b"\x00\x00\x00\x00"
            raise KeyboardInterrupt()
    assert bytes(ptx_buf.data) == snap

    # Track default automation lane is Samples; merging Ticks must fail fast
    with pytest.raises(PtxValidationError, match="Cannot merge"):
        patch_track_automation(raw, "Vox", "volume", [(960000, -3.0)], timebase="Ticks", merge=True)


def test_p1_rebuild_corrupt_0002_and_indexless_plugin_trim() -> None:
    """rebuild_directory_0002 repairs corrupt 0x0002; patch_slot_a_trim_gains accepts indexless .ptx."""
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Vox", format="Mono").add_insert("A", "Trim")
    raw = b.to_bytes()
    dec, delta = decrypt_ptx(raw)
    k0 = raw[0x14] ^ 0x5A
    c02 = next(c for c in iter_top_chunks(dec, strict=True) if c.tag == 0x0002)

    # Corrupt 0x0002 body (invalid entry count) -> rebuild_directory_0002 must repair instead of crashing
    bad_0002 = build_zchunk(0x0002, b"\xff\xff\xff\xff", version=2)
    corrupt_raw = encrypt_ptx(dec[: c02.offset] + bad_0002, delta, k0=k0)
    repaired = rebuild_directory_0002(corrupt_raw)
    chk = verify_directory_0002(repaired)
    assert chk.is_valid and chk.is_exact

    # Strip 0x0002 completely -> valid indexless .ptx must still be patchable by patch_slot_a_trim_gains
    indexless_dec = bytearray(dec[: c02.offset])
    struct.pack_into("<I", indexless_dec, 0x1B, 0)
    indexless_raw = encrypt_ptx(bytes(indexless_dec), delta, k0=k0)
    patched, meta = patch_slot_a_trim_gains(indexless_raw, {"Vox": -4.0})
    assert meta["Vox"]["target_db"] == -4.0
    assert PtxSession.from_bytes(patched).track("Vox").slot_a_trim is not None


def test_p1_json_depth_bwf_bounds_timing_df_and_dedup_dry_run(tmp_path: Path) -> None:
    """Guard JSON nesting depth, placeholder audio bounds, 120fps/DF timecodes, and dry-run basename dedup."""
    deep = "[" * 200 + "]" * 200
    with pytest.raises(ValueError, match="nesting depth"):
        decode_trackcontrol_dgct_zip(zlib.compress(deep.encode("utf-8")))
    with pytest.raises(PtxValidationError, match="nesting depth"):
        PtxSessionSpec.from_json(deep)

    wav = tmp_path / "bad.wav"
    aif = tmp_path / "bad.aif"
    for bad_kw in (
        {"gain_db": 10000.0},
        {"gain_db": float("nan")},
        {"frequency_hz": float("inf")},
        {"mode": "sine", "frequency_hz": 30000.0},
        {"time_reference": 1 << 64},
    ):
        with pytest.raises(PtxValidationError):
            write_placeholder_wav(wav, sample_rate=48000, channels=1, frames=4800, **bad_kw)  # type: ignore[arg-type]
    with pytest.raises(PtxValidationError):
        write_placeholder_aiff(aif, sample_rate=48000, channels=1, frames=(1 << 32) + 1)

    # 3-digit 120 fps accepted; dropped 29.97 DF label rejected
    sf, _ = compute_start_frames_204d(20, "00:00:00:119")
    assert sf > 0
    with pytest.raises(PtxValidationError, match="dropped"):
        compute_start_frames_204d(5, "00:01:00;00")

    # Duplicate basenames deduplicated on dry_run=True
    s = PtxSession.from_bytes(create_blank_ptx_bytes())
    s.audio_files = [
        PtxAudioFile(0, 1, "Dup.wav", "Audio Files", 48000, 1, 24, 48000, 1.0, 0),
        PtxAudioFile(1, 2, "Dup.wav", "Audio Files", 48000, 1, 24, 48000, 1.0, 0),
    ]
    rep = generate_missing_audio(s, tmp_path / "gen", dry_run=True)
    assert len(rep.created_files) == 1


def test_p1_cli_bus_before_track_and_103a_legacy_1003_ordering(tmp_path: Path) -> None:
    """CLI recipe creates buses before adding tracks routed to them; 0x103A & legacy 0x1003 ordering are defensive."""
    src = tmp_path / "Base.ptx"
    b_src = PtxSessionBuilder(sample_rate=48000)
    b_src.add_audio_track("Existing", format="Stereo")
    src.write_bytes(b_src.to_bytes())
    rec = tmp_path / "bus_and_track.json"
    rec.write_text(
        json.dumps({
            "add_buses": [{"name": "SynthBus", "format": "Stereo"}],
            "add_tracks": [{"track": "PadAux", "track_type": "Aux", "format": "Stereo", "output": "SynthBus"}],
        }),
        encoding="utf-8",
    )
    out = tmp_path / "Out.ptx"
    assert cli_main(["patch", str(src), str(rec), "--out", str(out)]) == 0
    s_out = PtxSession.open(out)
    pad = s_out.track("PadAux")
    assert pad.main_output is not None and pad.main_output.name == "SynthBus"

    # 0x103A oversized string (>512 bytes) stops cleanly without desyncing
    e0 = b"\x02" + struct.pack("<I", 0) + encode_lp_str("Good.wav") + b"WAVE"
    e_bad = b"\x02" + struct.pack("<I", 0) + struct.pack("<I", 600) + (b"A" * 600) + b"WAVE"
    e_after = b"\x02" + struct.pack("<I", 0) + encode_lp_str("After.wav") + b"WAVE"
    c103a = build_zchunk(0x103A, struct.pack("<I", 3) + e0 + e_bad + e_after, version=1)
    parsed_103a = _parse_103a_entries(build_zchunk(0x1004, c103a, version=1))
    assert len(parsed_103a) == 1 and parsed_103a[0][2] == "Good.wav"

    # Legacy 0x1004 with extra kind==2 .mov entry before audio files must index in 0x1003 order
    s3a_body = bytearray(struct.pack("<I", 5))
    for k, par, nm, t4 in (
        (0, -1, "HD", b"\x00\x00\x00\x00"),
        (1, 0, "Audio Files", b"\x00\x00\x00\x00"),
        (2, 1, "Movie.mov", b"MooV"),
        (2, 1, "Real_A.wav", b"WAVE"),
        (2, 1, "Real_B.wav", b"WAVE"),
    ):
        s3a_body.extend(struct.pack("<Bi", k, par) + encode_lp_str(nm) + t4)
    c_s3a = build_zchunk(0x103A, bytes(s3a_body), version=1)
    s03_a = build_zchunk(0x1003, struct.pack("<I", 3) + build_zchunk(0x1001, struct.pack("<IBBQB", 48000, 1, 24, 48000, 3), version=1), version=1)
    s03_b = build_zchunk(0x1003, struct.pack("<I", 4) + build_zchunk(0x1001, struct.pack("<IBBQB", 48000, 1, 24, 48000, 3), version=1), version=1)
    c1004 = build_zchunk(0x1004, c_s3a + s03_a + s03_b, version=2)
    _root, leg_files = _parse_legacy_audio_files(c1004, be=False)
    assert [f.filename for f in leg_files] == ["Real_A.wav", "Real_B.wav"]
