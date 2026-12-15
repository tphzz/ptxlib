"""P3 verification tests: 0.3.0 curated API, PtxSessionEditor parity, and single-pass builders."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import ptxlib
import ptxlib.constants as ptx_constants
import ptxlib.lowlevel as ptx_lowlevel
import ptxlib.patches as ptx_patches
from ptxlib import (
    PtxBuffer,
    PtxSession,
    PtxSessionBuilder,
    PtxSessionEditor,
    verify_directory_0002,
)
from ptxlib._core import codec as core_codec
from ptxlib.cli import main as cli_main


def test_public_api_030_facades_and_buffer_unification(tmp_path: Path) -> None:
    assert ptxlib.__version__ == "0.3.1"
    assert ptxlib.PtxBuffer is ptx_lowlevel.PtxBuffer
    assert ptx_lowlevel.NewAudioTrackSpec is ptx_lowlevel.NewTrackSpec

    # Top-level facade stays curated: no raw patch_* functions or lookup dicts
    assert not any(name.startswith("patch_") for name in ptxlib.__all__)
    for raw_const in ("PT12_COLOR_PALETTE", "TRACK_FORMAT_MAP", "STOCK_AVID_PLUGINS", "SLOT_A_TRIM_SPECS"):
        assert raw_const not in ptxlib.__all__
        assert raw_const in ptx_constants.__all__

    for fn_name in ("patch_add_tracks", "patch_move_track", "patch_slot_a_trim_gains", "apply_atomic_ptx_patch"):
        assert fn_name in ptx_patches.__all__
    for ll_name in ("PtxBuffer", "iter_top_chunk_headers", "NewTrackSpec", "assemble_top_chunks", "decrypt_ptx", "encrypt_ptx"):
        assert ll_name in ptx_lowlevel.__all__

    raw = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0).to_bytes()
    ptx_path = tmp_path / "Sample.ptx"
    ptx_path.write_bytes(raw)
    assert isinstance(PtxBuffer.from_encrypted(raw).session, PtxSession)
    assert isinstance(PtxSessionEditor.open(ptx_path).session, PtxSession)


def test_editor_add_all_8_track_types_chaining_and_coalescing() -> None:
    base = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    base.add_audio_track("Orig", format="Stereo")
    sess = PtxSession.from_bytes(base.to_bytes())

    with sess.edit() as ed:
        stem = ed.add_bus("Stem", format="Stereo")
        aux = ed.add_aux_track("VerbAux", format="Stereo", output=stem, before="Orig", color="blue")
        drums = ed.add_routing_folder("DRUMS", format="Stereo", output=stem, color="red")
        kick = ed.add_audio_track("Kick", format="Mono", folder=drums, output=stem, color="orange")
        bf = ed.add_basic_folder("SYNTHS", is_folder_open=False)
        midi = ed.add_midi_track("LeadMIDI", folder=bf)
        inst = ed.add_instrument_track("LeadInst", format="Stereo", folder=bf, output=stem)
        vca = ed.add_vca_track("DrumsVCA")
        master = ed.add_master_track("Master", format="Stereo")

        # Chain mutations on freshly created TrackEditor handles in the same transaction
        drums.set_volume(-2.0)
        kick.set_volume(-4.5).set_send("A", stem, db=-6.0)
        aux.set_solo_safe(True)
        midi.set_color("green")
        inst.set_volume(-3.0)
        master.set_volume(-0.5)
        ed.add_group("DrumGrp", [drums, kick], vca=vca)
        res = ed._builder.build_result()

    assert verify_directory_0002(res.patched_bytes).is_valid
    assert len(res.summary["added_tracks"]) == 8
    out = PtxSession.from_bytes(res.patched_bytes)
    assert not out.warnings
    assert [t.name for t in out.tracks] == [
        "VerbAux", "Orig", "DRUMS", "Kick", "SYNTHS", "LeadMIDI", "LeadInst", "DrumsVCA", "Master",
    ]
    assert {t.name: t.track_type for t in out.tracks} == {
        "VerbAux": "Aux",
        "Orig": "Audio",
        "DRUMS": "RoutingFolder",
        "Kick": "Audio",
        "SYNTHS": "BasicFolder",
        "LeadMIDI": "Midi",
        "LeadInst": "Instrument",
        "DrumsVCA": "Vca",
        "Master": "Master",
    }
    assert out.track("Kick").parent_folder_name == "DRUMS"
    assert out.track("LeadMIDI").parent_folder_name == "SYNTHS"
    assert out.track("LeadInst").parent_folder_name == "SYNTHS"
    assert out.track("SYNTHS").is_folder_open is False
    assert out.track("Kick").volume_db == pytest.approx(-4.5, abs=0.1)
    assert out.track("Kick").sends[0].destination.name == "Stem"
    assert out.track("VerbAux").is_solo_safe is True
    assert out.track("DrumsVCA").track_type == "Vca"
    grp = next(g for g in out.groups if g.name == "DrumGrp")
    assert grp.vca_track_name == "DrumsVCA"


def test_editor_track_set_slot_a_trim_existing_and_donorless() -> None:
    # Case A: patch existing Slot A Trim + auto-insert onto sibling track from donor
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    t1 = b.add_aux_track("BusA", format="Stereo")
    t1.add_insert("A", "Trim", gain_db=0.0, active=True)
    b.add_aux_track("BusB", format="Stereo")
    sess = PtxSession.from_bytes(b.to_bytes())

    with sess.edit() as ed:
        ed.track("BusA").set_slot_a_trim(-3.5)
        ed.track("BusB").set_slot_a_trim(-1.5)
        out_bytes = ed.to_bytes()

    assert verify_directory_0002(out_bytes).is_valid
    after = PtxSession.from_bytes(out_bytes)
    assert not after.warnings
    assert after.track("BusA").slot_a_trim is not None
    assert after.track("BusA").slot_a_trim.gain_db == pytest.approx(-3.5, abs=0.1)
    assert after.track("BusB").slot_a_trim is not None
    assert after.track("BusB").slot_a_trim.gain_db == pytest.approx(-1.5, abs=0.1)

    # Case B: donorless synthesis when no Trim exists anywhere in the session
    b2 = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    b2.add_aux_track("OnlyAux", format="Stereo")
    sess2 = PtxSession.from_bytes(b2.to_bytes())
    with sess2.edit() as ed2:
        ed2.track("OnlyAux").set_slot_a_trim(-2.25, allow_donorless_synthesis=True)
        out2 = ed2.to_bytes()

    assert verify_directory_0002(out2).is_valid
    after2 = PtxSession.from_bytes(out2)
    assert not after2.warnings
    assert after2.track("OnlyAux").slot_a_trim is not None
    assert after2.track("OnlyAux").slot_a_trim.gain_db == pytest.approx(-2.25, abs=0.1)


def test_single_pass_session_builder_parity() -> None:
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=124.0, meter=(3, 4), deselect_all_tracks=True)
    b.set_key_signature("D minor", bar=1)
    b.add_marker("Intro", at="bar:1")
    stem = b.add_bus("Stem", format="Stereo")
    rf = b.add_folder("DRUMS", routing=True, format="Stereo", output=stem)
    audio = b.add_audio_track("Snare", format="Mono", folder=rf, output=stem, volume_db=-3.0)
    audio.add_playlist("Snare.01")
    audio.add_send("A", stem, db=-8.0)
    audio.automate_volume([(0, -6.0), ("bar:2", 0.0)])
    aux = b.add_aux_track("Verb", format="Stereo", input=stem)
    aux.add_insert("A", "Trim", gain_db=-1.0, active=True)
    b.add_midi_track("KeysMIDI")
    b.add_instrument_track("KeysInst", format="Stereo", output=stem)

    with patch("ptxlib._patching.document.encrypt_ptx", wraps=core_codec.encrypt_ptx) as spy_enc:
        raw = b.to_bytes()

    assert spy_enc.call_count == 1
    assert verify_directory_0002(raw).is_valid
    sess = PtxSession.from_bytes(raw)
    assert not sess.warnings
    assert sess.tempo_events[0].bpm == pytest.approx(124.0, abs=0.05)
    assert (sess.meter_events[0].numerator, sess.meter_events[0].denominator) == (3, 4)
    assert sess.key_signatures[0].sharps == -1 and sess.key_signatures[0].is_major is False
    assert [m.name for m in sess.markers] == ["Intro"]
    assert sess.track("Snare").parent_folder_name == "DRUMS"
    assert sess.track("Snare").volume_db == pytest.approx(-6.0, abs=0.1)
    vol_auto = sess.track("Snare").volume_automation
    assert vol_auto is not None and len(vol_auto.points) == 2
    assert any(pl.name == "Snare.01" for pl in sess.playlists)
    assert sess.track("Verb").slot_a_trim is not None
    assert sess.track("Verb").slot_a_trim.gain_db == pytest.approx(-1.0, abs=0.1)


def test_single_pass_cli_recipe_and_unified_diff(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    t1 = b.add_aux_track("MixAux", format="Stereo", color="blue")
    t1.add_insert("A", "Trim", gain_db=0.0, active=True)
    b.add_audio_track("Vox", format="Stereo", color="red")
    src = tmp_path / "Base.ptx"
    src.write_bytes(b.to_bytes())

    recipe = {
        "add_buses": [{"name": "SynthBus", "format": "Stereo"}],
        "add_tracks": [
            {"track": "PadAux", "track_type": "Aux", "format": "Stereo", "output": "SynthBus", "color_from_track": "Vox"},
        ],
        "tracks": [
            {"track": "MixAux", "volume_db": -144.0, "slot_a_trim_db": -4.0},
            {"track": "MixAux", "rename": "MainAux"},
        ],
        "deselect_all_tracks": True,
    }
    rec_path = tmp_path / "recipe.json"
    rec_path.write_text(json.dumps(recipe), encoding="utf-8")
    out_path = tmp_path / "Base_patched.ptx"

    with patch("ptxlib._patching.document.encrypt_ptx", wraps=core_codec.encrypt_ptx) as spy_enc:
        assert cli_main(["patch", str(src), str(rec_path), "--out", str(out_path)]) == 0
    capsys.readouterr()

    assert spy_enc.call_count == 1
    assert verify_directory_0002(out_path).is_valid
    after = PtxSession.open(out_path)
    assert not after.warnings
    assert after.track("PadAux").main_output is not None
    assert after.track("PadAux").main_output.name == "SynthBus"
    assert after.track("PadAux").color_index == after.track("Vox").color_index
    assert after.track("MainAux").slot_a_trim is not None
    assert after.track("MainAux").slot_a_trim.gain_db == pytest.approx(-4.0, abs=0.1)

    # Unified CLI diff emits strict RFC-compliant JSON (no NaN / -Infinity tokens)
    assert cli_main(["diff", str(src), str(out_path), "--json"]) == 0
    raw_json = capsys.readouterr().out
    assert "Infinity" not in raw_json and "NaN" not in raw_json
    report = json.loads(raw_json)
    assert "PadAux" in report["added_tracks"]
    assert "MainAux" in report["added_tracks"]
    assert "MixAux" in report["removed_tracks"]
    assert "SynthBus" in report["added_buses"]
    assert "changed_chunks" in report


def test_clip_gain_curve_from_zero_avoids_dummy_static_gain(tmp_path: Path) -> None:
    from ptxlib import write_placeholder_wav

    wav = tmp_path / "Loop.wav"
    write_placeholder_wav(wav, sample_rate=48000, bit_depth=24, channels=1, frames=96000)
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    tr = b.add_audio_track("Loop", format="Mono")
    tr.add_clip(wav, at=0)
    sess = PtxSession.from_bytes(b.to_bytes())

    with sess.edit() as ed:
        ed.track("Loop").clip_at(0).automate_gain([(0, 0.0), (48000, -6.0)])
        out_bytes = ed.to_bytes()

    assert verify_directory_0002(out_bytes).is_valid
    after = PtxSession.from_bytes(out_bytes)
    assert not after.warnings
    clip = after.track("Loop").clips[0]
    assert after.clips[clip.clip_index].gain_db == pytest.approx(0.0, abs=0.05)
    assert clip.has_clip_gain_automation is True
    assert len(clip.clip_gain_breakpoints) == 2
    assert clip.clip_gain_breakpoints[1].gain_db == pytest.approx(-6.0, abs=0.15)
