"""Tests for Phase 3: empty Clip Groups, unplaced subclips, keep_clip_regions, split_with_crossfade, and automation merge."""

from __future__ import annotations

from pathlib import Path
import struct

import pytest

from ptxlib import PtxBuffer, PtxSession, PtxSessionBuilder, PtxValidationError, verify_directory_0002
from ptxlib.patches import (
    patch_add_automation_point,
    patch_plugin_automation,
    patch_send_automation,
    patch_track_automation,
)
from ptxlib._patching.clip_ops import patch_keep_clip_regions_on_buffer, patch_split_with_crossfade_on_buffer


def _make_wav(path: Path, *, sample_rate: int = 48000, channels: int = 1, bit_depth: int = 24, frames: int = 192000) -> Path:
    ba = channels * (bit_depth // 8)
    data = b"\x00" * (frames * ba)
    fmt = struct.pack("<HHIIHH", 1, channels, sample_rate, sample_rate * ba, ba, bit_depth)
    riff_body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    path.write_bytes(b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body)
    return path


def test_empty_clip_groups_mono_and_stereo_create_and_dissolve() -> None:
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("MonoVox", format="Mono")
    b.add_audio_track("StereoOH", format="Stereo")
    base = b.to_bytes()

    with PtxSession.from_bytes(base).edit() as ed:
        ed.track("MonoVox").create_empty_clip_group("MonoEmpty", start=48000, end=96000)
        ed.track("StereoOH").create_empty_clip_group("StereoEmpty", start=96000, end=192000)
        patched = ed.to_bytes()

    assert verify_directory_0002(patched).is_exact
    sess = PtxSession.from_bytes(patched)
    assert len(sess.compound_clips) == 3  # 1 mono + 2 stereo channels
    mono_plcs = sess.track("MonoVox").clips
    assert len(mono_plcs) == 1
    assert mono_plcs[0].is_compound is True
    assert mono_plcs[0].start_sample == 48000
    assert mono_plcs[0].length_samples == 48000

    stereo_plcs = sess.track("StereoOH").clips
    assert len(stereo_plcs) == 2
    assert all(p.is_compound and p.start_sample == 96000 and p.length_samples == 96000 for p in stereo_plcs)

    # Dissolve both empty clip groups cleanly.
    with sess.edit() as ed:
        ed.track("MonoVox").dissolve_clip_group("MonoEmpty")
        ed.track("StereoOH").dissolve_clip_group(96000)
        dissolved = ed.to_bytes()

    assert verify_directory_0002(dissolved).is_exact
    sess_d = PtxSession.from_bytes(dissolved)
    assert sess_d.track("MonoVox").clips == []
    assert sess_d.track("StereoOH").clips == []


def test_create_unplaced_virtual_subclip_and_guards(tmp_path: Path) -> None:
    wav = _make_wav(tmp_path / "dialog.wav", frames=192000)
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("DX", format="Mono").add_clip(wav, at=0)
    base = b.to_bytes()

    with PtxSession.from_bytes(base).edit() as ed:
        ed.create_subclip("dialog", "dialog_take1", source_offset=24000, length=48000, sync_point=12000)
        patched = ed.to_bytes()

    assert verify_directory_0002(patched).is_exact
    sess = PtxSession.from_bytes(patched)
    assert len(sess.clips) == 2
    sub = next(c for c in sess.clips if c.name == "dialog_take1")
    assert sub.is_virtual is True
    assert sub.start_sample == 24000
    assert sub.length_samples == 48000
    assert sub.sync_point_samples == 12000
    # Must remain unplaced on timeline.
    assert len(sess.track("DX").clips) == 1

    # Duplicate name & out-of-bounds guards must raise PtxValidationError.
    with pytest.raises(PtxValidationError, match="already exists"):
        with sess.edit() as ed:
            ed.create_subclip("dialog", "dialog_take1", source_offset=0, length=1000)
            ed.to_bytes()
    with pytest.raises(PtxValidationError, match="exceeds"):
        with sess.edit() as ed:
            ed.create_subclip("dialog", "dialog_oob", source_offset=180000, length=48000)
            ed.to_bytes()


def test_keep_clip_regions_unshared_shared_stereo_and_rollback(tmp_path: Path) -> None:
    wav_m = _make_wav(tmp_path / "mono.wav", channels=1, frames=192000)
    wav_s = _make_wav(tmp_path / "stereo.wav", channels=2, frames=192000)
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Mono", format="Mono").add_clip(wav_m, at=10000)
    b.add_audio_track("Stereo", format="Stereo").add_clip(wav_s, at=0)
    base = b.to_bytes()

    # Carve unshared mono clip into 3 fragments (passing unsorted regions + explicit names).
    with PtxSession.from_bytes(base).edit() as ed:
        frags = ed.track("Mono").clip_at(10000).keep_regions(
            [(110000, 140000), (20000, 50000), (60000, 90000)],
            names=["FragC", "FragA", "FragB"],
        )
        assert len(frags) == 3
        ed.track("Stereo").clip_at(0).keep_regions([(0, 48000), (96000, 144000)], names=["Part1", "Part2"])
        patched = ed.to_bytes()

    assert verify_directory_0002(patched).is_exact
    sess = PtxSession.from_bytes(patched)
    m_plcs = sorted(sess.track("Mono").clips, key=lambda c: c.start_sample)
    assert [(p.clip_name, p.start_sample, p.length_samples) for p in m_plcs] == [
        ("FragA", 20000, 30000),
        ("FragB", 60000, 30000),
        ("FragC", 110000, 30000),
    ]
    # Unshared first fragment reuses original clip_index == 0.
    assert m_plcs[0].clip_index == 0
    assert all(sess.clips[p.clip_index].is_virtual for p in m_plcs)

    s_plcs = sorted(sess.track("Stereo").clips, key=lambda c: (c.start_sample, c.channel))
    assert [(p.clip_name, p.channel, p.start_sample, p.length_samples) for p in s_plcs] == [
        ("Part1.L", 0, 0, 48000),
        ("Part1.R", 1, 0, 48000),
        ("Part2.L", 0, 96000, 48000),
        ("Part2.R", 1, 96000, 48000),
    ]

    # Shared clip test: duplicate clip onto a second position, then carve only the first placement.
    with PtxSession.from_bytes(base).edit() as ed:
        ed.track("Mono").clip_at(10000).duplicate_to(300000)
        dup_raw = ed.to_bytes()
    with PtxSession.from_bytes(dup_raw).edit() as ed:
        ed.track("Mono").clip_at(10000).keep_regions([(20000, 40000), (60000, 80000)])
        shared_carved = ed.to_bytes()
    sess_sh = PtxSession.from_bytes(shared_carved)
    plcs_sh = sorted(sess_sh.track("Mono").clips, key=lambda c: c.start_sample)
    assert len(plcs_sh) == 3
    # Untouched duplicate at 300000 keeps original clip_index 0 and full 192000 length!
    assert plcs_sh[2].start_sample == 300000
    assert plcs_sh[2].clip_index == 0
    assert plcs_sh[2].length_samples == 192000
    assert plcs_sh[0].clip_index != 0

    # Validation & rollback: overlapping or out-of-bounds regions leave buffer byte-identical.
    buf = PtxBuffer.from_encrypted(base)
    before_bytes = bytes(buf.data)
    with pytest.raises(PtxValidationError, match="overlap"):
        patch_keep_clip_regions_on_buffer(buf, "Mono", 10000, [(20000, 60000), (50000, 80000)])
    assert bytes(buf.data) == before_bytes
    with pytest.raises(PtxValidationError, match="outside clip range"):
        patch_keep_clip_regions_on_buffer(buf, "Mono", 10000, [(0, 20000)])
    assert bytes(buf.data) == before_bytes


def test_split_with_crossfade_atomic_and_insufficient_handle_rollback(tmp_path: Path) -> None:
    wav = _make_wav(tmp_path / "pad.wav", frames=96000)
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Pad", format="Mono").add_clip(wav, at=0)
    base = b.to_bytes()

    # Handle overflow must fail atomically with zero buffer mutation.
    buf = PtxBuffer.from_encrypted(base)
    snap = bytes(buf.data)
    with pytest.raises(PtxValidationError, match="exceeds clip handles"):
        patch_split_with_crossfade_on_buffer(buf, "Pad", 0, 1000, 4000)
    assert bytes(buf.data) == snap

    # Valid split + centered crossfade succeeds and verifies exact 0x0002.
    with PtxSession.from_bytes(base).edit() as ed:
        left, right = ed.track("Pad").clip_at(0).split_with_crossfade(48000, length=4000)
        assert left._start == 0
        assert right._start == 48000
        patched = ed.to_bytes()

    assert verify_directory_0002(patched).is_exact
    sess = PtxSession.from_bytes(patched)
    clips = sorted(sess.track("Pad").clips, key=lambda c: c.start_sample)
    assert [(c.start_sample, c.length_samples) for c in clips] == [(0, 48000), (48000, 48000)]
    fades = sess.track("Pad").fade_placements
    assert len(fades) == 1
    assert fades[0].fade_type == "crossfade"
    assert fades[0].pre_samples == 2000
    assert fades[0].total_samples == 4000


def test_automation_merge_and_single_node_across_all_lane_types(tmp_path: Path) -> None:
    wav = _make_wav(tmp_path / "lead.wav", frames=192000)
    b = PtxSessionBuilder(sample_rate=48000)
    verb = b.add_bus("Verb", format="Stereo")
    lead = b.add_audio_track("Lead", format="Mono")
    lead.add_clip(wav, at=0)
    lead.add_send("A", verb, db=-12.0)
    lead.add_insert("A", "Trim", gain_db=0.0)
    base = b.to_bytes()

    # 1) Seed initial curves across track volume, pan, send level, clip gain, and plugin automation.
    with PtxSession.from_bytes(base).edit() as ed:
        t = ed.track("Lead")
        t.automate_volume([(0, -6.0), (96000, 0.0)])
        t.automate_pan([(0, -50), (96000, 50)])
        t.automate_send("A", "level", [(0, -18.0), (96000, -6.0)])
        t.automate_plugin("A", "Gain", [(0, 0.25), (96000, 0.75)], param_name="Gain")
        t.clip_at(0).automate_gain([(0, -3.0), (96000, 3.0)])
        seeded = ed.to_bytes()

    # 2) Merge new points & overwrite exact timestamp collisions on every lane!
    with PtxSession.from_bytes(seeded).edit() as ed:
        t = ed.track("Lead")
        t.add_volume_node(48000, -2.0)  # inserts middle node
        t.automate_volume([(96000, 3.0)], merge=True)  # overrides exact position 96000
        t.automate_pan([(48000, 0)], merge=True)
        t.automate_send("A", "level", [(48000, -10.0)], merge=True)
        t.automate_plugin("A", "Gain", [(48000, 0.5), (96000, 0.9)], param_name="Gain", merge=True)
        t.clip_at(0).automate_gain([(48000, 0.0), (96000, 6.0)], merge=True)
        merged = ed.to_bytes()

    assert verify_directory_0002(merged).is_exact
    sess = PtxSession.from_bytes(merged)
    trk = sess.track("Lead")

    assert trk.volume_automation is not None
    assert [p.position for p in trk.volume_automation.points] == [0, 48000, 96000]
    assert trk.volume_automation.points[0].value == pytest.approx(-6.0, abs=0.1)
    assert trk.volume_automation.points[1].value == pytest.approx(-2.0, abs=0.1)
    assert trk.volume_automation.points[2].value == pytest.approx(3.0, abs=0.1)

    assert trk.pan_left_automation is not None
    assert [p.position for p in trk.pan_left_automation.points] == [0, 48000, 96000]
    assert [round(p.value) for p in trk.pan_left_automation.points] == [-50, 0, 50]

    send_lane = trk.sends[0].volume_automation
    assert send_lane is not None
    assert [p.position for p in send_lane.points] == [0, 48000, 96000]

    plug_lane = trk.inserts[0].automation[0]
    assert [p.position for p in plug_lane.points] == [0, 48000, 96000]
    # parser_mixer decodes 0x260B int32 / 2^31 (bipolar offset by -0.5 from normalized [0, 1]).
    assert plug_lane.points[0].value == pytest.approx(-0.25, abs=0.01)
    assert plug_lane.points[1].value == pytest.approx(0.0, abs=0.01)
    assert plug_lane.points[2].value == pytest.approx(0.4, abs=0.01)

    cg_bps = trk.clips[0].clip_gain_breakpoints
    assert [bp.sample for bp in cg_bps] == [0, 48000, 96000]
    assert cg_bps[0].gain_db == pytest.approx(-3.0, abs=0.05)
    assert cg_bps[1].gain_db == pytest.approx(0.0, abs=0.05)
    assert cg_bps[2].gain_db == pytest.approx(6.0, abs=0.05)

    # 3) Empty incoming points with merge=True preserve existing lanes without raising.
    no_op_1, _ = patch_track_automation(merged, "Lead", "volume", [], merge=True)
    assert len(PtxSession.from_bytes(no_op_1).track("Lead").volume_automation.points) == 3  # type: ignore[union-attr]
    no_op_2, _ = patch_send_automation(merged, "Lead", "A", "level", [], merge=True)
    assert len(PtxSession.from_bytes(no_op_2).track("Lead").sends[0].volume_automation.points) == 3  # type: ignore[union-attr]
    no_op_3, _ = patch_plugin_automation(merged, "Lead", "A", "Gain", [], merge=True)
    assert len(PtxSession.from_bytes(no_op_3).track("Lead").inserts[0].automation[0].points) == 3

    # 4) Standalone bytes wrapper patch_add_automation_point works cleanly.
    added_raw, _ = patch_add_automation_point(merged, "Lead", "volume", 144000, -12.0)
    assert [p.position for p in PtxSession.from_bytes(added_raw).track("Lead").volume_automation.points] == [0, 48000, 96000, 144000]  # type: ignore[union-attr]
