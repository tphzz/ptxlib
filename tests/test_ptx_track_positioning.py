"""Unit tests for deterministic track positioning, folder-aware reordering, and recipe color matching."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ptxlib import (
    OfflineNonAudioTrackRequest,
    OfflinePtxWriteRequest,
    PtxNotFoundError,
    PtxSession,
    PtxSessionBuilder,
    PtxValidationError,
    build_offline_ptx_bytes,
    verify_directory_0002,
)
from ptxlib.patches import patch_add_marker, patch_move_track, patch_reorder_tracks
from ptxlib.cli import main as cli_main


def _build_nested_template_bytes() -> bytes:
    """Create a realistic template with folders, nested tracks, VCAs, a VCA-linked group, and a track marker."""
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    drm_rf = b.add_folder("DRUMS", routing=True, format="Stereo", color=32)
    b.add_audio_track("KICK", format="Mono", folder=drm_rf, color=32)
    b.add_audio_track("SNARE", format="Mono", folder=drm_rf, color=32)
    vox_rf = b.add_folder("VOX", routing=True, format="Stereo", color=46)
    b.add_audio_track("LEAD", format="Mono", folder=vox_rf, color=46)
    b.add_aux_track("MIX", format="Stereo", color=41)
    drm_vca = b.add_vca_track("DRM-VCA", color=32)
    b.add_group("DRM-GRP", ["KICK", "SNARE"], vca=drm_vca, group_type="Mix/Edit")
    raw, _ = patch_add_marker(b.to_bytes(), "KickHit", 48000, track="KICK")
    return raw


def test_insert_before_and_after_respects_folder_subtrees_and_declaration_order() -> None:
    base = _build_nested_template_bytes()
    req = OfflinePtxWriteRequest(
        sample_rate=48000,
        bit_depth=24,
        extra_tracks=(
            # insert_after a folder must land AFTER DRUMS' entire subtree (KICK, SNARE), before VOX
            OfflineNonAudioTrackRequest("PERC", "RoutingFolder", track_format="Stereo", color_index=34, insert_after="DRUMS"),
            # second track sharing the same insert_after anchor preserves declaration order
            OfflineNonAudioTrackRequest("BASS", "RoutingFolder", track_format="Stereo", color_index=35, insert_after="DRUMS"),
            # insert_before a folder lands immediately before its header
            OfflineNonAudioTrackRequest("INTRO-AUX", "Aux", track_format="Stereo", color_index=43, insert_before="DRUMS"),
            # insert_after a VCA at the bottom bank
            OfflineNonAudioTrackRequest("VOX-VCA", "Vca", color_index=46, insert_after="DRM-VCA"),
            # child nested inside newly created PERC folder
            OfflineNonAudioTrackRequest("SHAKER-AUX", "Aux", track_format="Stereo", parent_folder_name="PERC", color_index=34),
        ),
    )
    out, _wr = build_offline_ptx_bytes(base, req)
    assert verify_directory_0002(out).is_valid
    sess = PtxSession.from_bytes(out)
    assert not sess.warnings
    assert [t.name for t in sess.tracks] == [
        "INTRO-AUX",
        "DRUMS", "KICK", "SNARE",
        "PERC", "SHAKER-AUX",
        "BASS",
        "VOX", "LEAD",
        "MIX",
        "DRM-VCA", "VOX-VCA",
    ]
    assert sess.track("PERC").child_track_names == ["SHAKER-AUX"]
    assert sess.track("SHAKER-AUX").parent_folder_name == "PERC"
    assert sess.track("DRM-VCA").vca_controlled_tracks == ["KICK", "SNARE"]
    assert sess.marker("KickHit").track_name == "KICK"


def test_folder_position_start_end_and_implicit_parent_inheritance() -> None:
    base = _build_nested_template_bytes()
    req = OfflinePtxWriteRequest(
        sample_rate=48000,
        bit_depth=24,
        extra_tracks=(
            OfflineNonAudioTrackRequest("TOP-CHILD", "Aux", track_format="Stereo", parent_folder_name="DRUMS", folder_position="start"),
            OfflineNonAudioTrackRequest("END-CHILD", "Aux", track_format="Stereo", parent_folder_name="DRUMS", folder_position="end"),
            # Omit parent_folder_name: inherits DRUMS from sibling KICK
            OfflineNonAudioTrackRequest("MID-CHILD", "Aux", track_format="Stereo", insert_after="KICK"),
        ),
    )
    out, _wr = build_offline_ptx_bytes(base, req)
    assert verify_directory_0002(out).is_valid
    sess = PtxSession.from_bytes(out)
    assert [t.name for t in sess.tracks] == [
        "DRUMS", "TOP-CHILD", "KICK", "MID-CHILD", "SNARE", "END-CHILD",
        "VOX", "LEAD", "MIX", "DRM-VCA",
    ]
    # 0x210C direct child order matches linear layout order exactly
    assert sess.track("DRUMS").child_track_names == ["TOP-CHILD", "KICK", "MID-CHILD", "SNARE", "END-CHILD"]
    assert sess.track("MID-CHILD").parent_folder_name == "DRUMS"


def test_placement_validation_rejects_conflicts_cycles_and_missing_anchors() -> None:
    base = _build_nested_template_bytes()
    bad_cases = [
        # Both insert_before and insert_after
        (OfflineNonAudioTrackRequest("X", "Aux", insert_before="MIX", insert_after="VOX"), "not both"),
        # Missing anchor
        (OfflineNonAudioTrackRequest("X", "Aux", insert_after="NO_SUCH_TRACK"), "not found"),
        # Conflicting explicit parent_folder vs anchor parent
        (OfflineNonAudioTrackRequest("X", "Aux", parent_folder_name="VOX", insert_after="KICK"), "conflicts with anchor"),
        # Self-anchor
        (OfflineNonAudioTrackRequest("X", "Aux", insert_before="X"), "relative to itself"),
    ]
    for extra, pattern in bad_cases:
        req = OfflinePtxWriteRequest(sample_rate=48000, bit_depth=24, extra_tracks=(extra,))
        with pytest.raises(PtxValidationError, match=pattern):
            build_offline_ptx_bytes(base, req)

    # Mutual anchor cycle between two new tracks
    cycle_req = OfflinePtxWriteRequest(
        sample_rate=48000,
        bit_depth=24,
        extra_tracks=(
            OfflineNonAudioTrackRequest("A", "Aux", insert_after="B"),
            OfflineNonAudioTrackRequest("B", "Aux", insert_after="A"),
        ),
    )
    with pytest.raises(PtxValidationError, match="Cycle detected"):
        build_offline_ptx_bytes(base, cycle_req)


def test_move_track_moves_folder_subtrees_and_remaps_groups_vcas_and_markers() -> None:
    base = _build_nested_template_bytes()
    # Move entire DRUMS folder after VOX (which has child LEAD)
    moved_bytes, info = patch_move_track(base, "DRUMS", after="VOX")
    assert verify_directory_0002(moved_bytes).is_valid
    assert info["track"] == "DRUMS"
    assert info["folder"] is None
    sess = PtxSession.from_bytes(moved_bytes)
    assert not sess.warnings
    assert [t.name for t in sess.tracks] == ["VOX", "LEAD", "DRUMS", "KICK", "SNARE", "MIX", "DRM-VCA"]
    assert sess.track("DRUMS").child_track_names == ["KICK", "SNARE"]
    assert sess.track("VOX").child_track_names == ["LEAD"]
    assert sess.track("DRM-VCA").vca_controlled_tracks == ["KICK", "SNARE"]
    assert sess.marker("KickHit").track_name == "KICK"

    # Fluent editor move_before + reparenting into folder
    with sess.edit() as ed:
        ed.track("SNARE").move_before("KICK")
        ed.move_track("MIX", folder="VOX", folder_position="end")
        edited = ed.to_bytes()
    assert verify_directory_0002(edited).is_valid
    s2 = PtxSession.from_bytes(edited)
    assert [t.name for t in s2.tracks] == ["VOX", "LEAD", "MIX", "DRUMS", "SNARE", "KICK", "DRM-VCA"]
    assert s2.track("DRUMS").child_track_names == ["SNARE", "KICK"]
    assert s2.track("VOX").child_track_names == ["LEAD", "MIX"]
    assert s2.track("MIX").parent_folder_name == "VOX"
    assert s2.track("DRM-VCA").vca_controlled_tracks == ["SNARE", "KICK"]
    assert s2.marker("KickHit").track_name == "KICK"

    # Cannot move folder into its own descendant
    with pytest.raises(PtxValidationError, match="descendant"):
        patch_move_track(base, "DRUMS", before="KICK")


def test_reorder_tracks_validates_bijection_and_folder_contiguity() -> None:
    base = _build_nested_template_bytes()
    # Valid full reorder keeping folder subtrees contiguous
    out, names = patch_reorder_tracks(base, ["MIX", "VOX", "LEAD", "DRUMS", "SNARE", "KICK", "DRM-VCA"])
    assert verify_directory_0002(out).is_valid
    assert names == ["MIX", "VOX", "LEAD", "DRUMS", "SNARE", "KICK", "DRM-VCA"]
    sess = PtxSession.from_bytes(out)
    assert [t.name for t in sess.tracks] == names
    assert sess.track("DRUMS").child_track_names == ["SNARE", "KICK"]
    assert sess.track("DRM-VCA").vca_controlled_tracks == ["SNARE", "KICK"]

    # Invalid: splitting DRUMS from its child KICK must be rejected
    with pytest.raises(PtxValidationError, match="contiguous"):
        patch_reorder_tracks(base, ["DRUMS", "MIX", "KICK", "SNARE", "VOX", "LEAD", "DRM-VCA"])

    # Invalid: missing track
    with pytest.raises(PtxValidationError, match="requires all"):
        patch_reorder_tracks(base, ["DRUMS", "KICK", "SNARE"])


def test_cli_recipe_positioning_reordering_and_color_consistency(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "Template.ptx"
    src.write_bytes(_build_nested_template_bytes())
    recipe = {
        "suffix": "positioned",
        "add_tracks": [
            {
                "track": "PERC",
                "track_type": "RoutingFolder",
                "format": "Stereo",
                "insert_after": "DRUMS",
                "color": "orange",
            },
            {
                "track": "PERC-VCA",
                "track_type": "Vca",
                "insert_after": "DRM-VCA",
                "color_from_track": "PERC",
            },
            {
                "track": "VOX-VCA",
                "track_type": "Vca",
                "insert_after": "PERC-VCA",
                "color_from_track": "VOX",
            },
            {
                "track": "OH-AUX",
                "track_type": "Aux",
                "format": "Stereo",
                "parent_folder": "DRUMS",
                "folder_position": "end",
                "color_from_track": "DRUMS",
            },
        ],
        "tracks": [
            {"track": "SNARE", "move_before": "KICK"},
            {"track": "MIX", "color_from_track": "VOX"},
        ],
    }
    recipe_path = tmp_path / "recipe.json"
    recipe_path.write_text(json.dumps(recipe), encoding="utf-8")
    out_path = tmp_path / "Template_positioned.ptx"

    assert cli_main(["patch", str(src), str(recipe_path), "--out", str(out_path)]) == 0
    capsys.readouterr()

    sess = PtxSession.open(out_path)
    assert verify_directory_0002(out_path).is_valid
    assert not sess.warnings
    assert [t.name for t in sess.tracks] == [
        "DRUMS", "SNARE", "KICK", "OH-AUX",
        "PERC",
        "VOX", "LEAD",
        "MIX",
        "DRM-VCA", "PERC-VCA", "VOX-VCA",
    ]
    assert sess.track("PERC").color_index == 34  # "orange"
    assert sess.track("PERC-VCA").color_index == 34  # copied from newly added PERC
    assert sess.track("VOX-VCA").color_index == 46  # copied from existing VOX
    assert sess.track("OH-AUX").color_index == 32  # copied from DRUMS
    assert sess.track("MIX").color_index == 46  # copied from VOX

    # Invalid color_from_track raises PtxNotFoundError
    bad_color = tmp_path / "bad_color.json"
    bad_color.write_text(
        json.dumps({"add_tracks": [{"track": "X", "track_type": "Aux", "color_from_track": "MISSING"}]}),
        encoding="utf-8",
    )
    with pytest.raises(PtxNotFoundError, match="MISSING"):
        cli_main(["patch", str(src), str(bad_color), "--out", str(tmp_path / "out2.ptx")])


def test_move_track_synthesizes_210c_when_absent_and_empties_folder_cleanly() -> None:
    from ptxlib._patching.document import PtxBuffer
    from ptxlib._core.codec import iter_top_chunks
    from ptxlib._writing.index import build_index_0002_from_scratch
    from ptxlib._writing.primitives import replace_index_0002_chunk

    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    b.add_folder("DRUMS", routing=True, format="Stereo", color=32)
    b.add_audio_track("KICK", format="Mono", color=32)
    b.add_aux_track("MIX", format="Stereo", color=41)
    buf = PtxBuffer.from_encrypted(b.to_bytes())
    stripped = bytearray(buf.data[:0x1F])
    for chunk in iter_top_chunks(bytes(buf.data), strict=True):
        if chunk.tag != 0x210C:
            stripped.extend(chunk.raw)
    replace_index_0002_chunk(stripped, build_index_0002_from_scratch(bytes(stripped)))
    raw = PtxBuffer(stripped, buf.xor_delta, buf.k0).to_encrypted()
    assert 0x210C not in PtxSession.from_bytes(raw).chunk_map

    # Moving KICK into empty folder DRUMS synthesizes 0x210C cleanly
    moved, info = patch_move_track(raw, "KICK", folder="DRUMS")
    assert verify_directory_0002(moved).is_valid
    assert info == {"track": "KICK", "new_index": 1, "folder": "DRUMS"}
    s1 = PtxSession.from_bytes(moved)
    assert not s1.warnings
    assert s1.track("KICK").parent_folder_name == "DRUMS"
    assert s1.track("DRUMS").child_track_names == ["KICK"]

    # Moving KICK back out to top-level start leaves DRUMS empty without corruption
    out, _ = patch_move_track(moved, "KICK", folder=None, folder_position="start")
    assert verify_directory_0002(out).is_valid
    s2 = PtxSession.from_bytes(out)
    assert [t.name for t in s2.tracks] == ["KICK", "DRUMS", "MIX"]
    assert s2.track("KICK").parent_folder_name == ""
    assert s2.track("DRUMS").child_track_names == []

    # Moving KICK back into DRUMS succeeds again
    readded, _ = patch_move_track(out, "KICK", folder="DRUMS")
    assert verify_directory_0002(readded).is_valid
    assert PtxSession.from_bytes(readded).track("DRUMS").child_track_names == ["KICK"]


def test_transitive_insert_after_chains_and_three_level_nested_folders() -> None:
    base = _build_nested_template_bytes()
    # Transitive insert_after chain: A after DRUMS, B after A, C after DRUMS -> [..., A, B, C]
    req = OfflinePtxWriteRequest(
        sample_rate=48000,
        bit_depth=24,
        extra_tracks=(
            OfflineNonAudioTrackRequest("A", "Aux", track_format="Stereo", insert_after="DRUMS"),
            OfflineNonAudioTrackRequest("B", "Aux", track_format="Stereo", insert_after="A"),
            OfflineNonAudioTrackRequest("C", "Aux", track_format="Stereo", insert_after="DRUMS"),
            # Nested 3-level hierarchy: OUTER -> INNER -> LEAF
            OfflineNonAudioTrackRequest("OUTER", "RoutingFolder", track_format="Stereo", insert_after="C"),
            OfflineNonAudioTrackRequest("INNER", "BasicFolder", parent_folder_name="OUTER"),
            OfflineNonAudioTrackRequest("LEAF", "Aux", track_format="Stereo", parent_folder_name="INNER"),
            OfflineNonAudioTrackRequest("AFTER-OUTER", "Aux", track_format="Stereo", insert_after="OUTER"),
        ),
    )
    out, _ = build_offline_ptx_bytes(base, req)
    assert verify_directory_0002(out).is_valid
    sess = PtxSession.from_bytes(out)
    names = [t.name for t in sess.tracks]
    assert names[0:10] == ["DRUMS", "KICK", "SNARE", "A", "B", "C", "OUTER", "INNER", "LEAF", "AFTER-OUTER"]

    # Moving OUTER before DRUMS moves the entire 3-level subtree together
    moved, _ = patch_move_track(out, "OUTER", before="DRUMS")
    assert verify_directory_0002(moved).is_valid
    s2 = PtxSession.from_bytes(moved)
    assert [t.name for t in s2.tracks][:6] == ["OUTER", "INNER", "LEAF", "DRUMS", "KICK", "SNARE"]
    assert s2.track("OUTER").child_track_names == ["INNER"]
    assert s2.track("INNER").child_track_names == ["LEAF"]

    # Splitting INNER from LEAF in reorder_tracks is rejected
    bad_order = [t.name for t in s2.tracks]
    bad_order.remove("LEAF")
    bad_order.append("LEAF")
    with pytest.raises(PtxValidationError, match="contiguous"):
        patch_reorder_tracks(moved, bad_order)


def test_audio_track_positioning_deletions_and_non_string_anchor_validation() -> None:
    from ptxlib import OfflineAudioTrackRequest

    base = _build_nested_template_bytes()
    req = OfflinePtxWriteRequest(
        sample_rate=48000,
        bit_depth=24,
        tracks=(
            OfflineAudioTrackRequest("TOM", channels=1, parent_folder_name="DRUMS", folder_position="end"),
            OfflineAudioTrackRequest("CLAP", channels=1, insert_before="SNARE"),
        ),
        delete_track_names=("MIX",),
    )
    out, _ = build_offline_ptx_bytes(base, req)
    assert verify_directory_0002(out).is_valid
    sess = PtxSession.from_bytes(out)
    assert [t.name for t in sess.tracks] == ["DRUMS", "KICK", "CLAP", "SNARE", "TOM", "VOX", "LEAD", "DRM-VCA"]

    # Anchoring to deleted track fails cleanly
    with pytest.raises(PtxValidationError, match="not found"):
        build_offline_ptx_bytes(
            base,
            OfflinePtxWriteRequest(
                sample_rate=48000,
                bit_depth=24,
                delete_track_names=("MIX",),
                extra_tracks=(OfflineNonAudioTrackRequest("NEW", "Aux", insert_after="MIX"),),
            ),
        )

    # Non-string anchor raises PtxValidationError (not AttributeError)
    with pytest.raises(PtxValidationError, match="track name string"):
        build_offline_ptx_bytes(
            base,
            OfflinePtxWriteRequest(
                sample_rate=48000,
                bit_depth=24,
                extra_tracks=(OfflineNonAudioTrackRequest("NEW", "Aux", insert_after=123),),  # type: ignore[arg-type]
            ),
        )


def test_editor_move_and_reorder_keep_index_tracking_and_cascade_remove_in_sync() -> None:
    base = _build_nested_template_bytes()
    sess = PtxSession.from_bytes(base)
    with sess.edit() as ed:
        # Move MIX to index 0, then address index 0 -> must edit MIX, not DRUMS
        ed.move_track("MIX", before="DRUMS")
        ed.track(0).set_volume(-10.0)
        out1 = ed.to_bytes()
    s1 = PtxSession.from_bytes(out1)
    assert [t.name for t in s1.tracks][:2] == ["MIX", "DRUMS"]
    assert abs((s1.track("MIX").volume_db or 0.0) - (-10.0)) < 0.1
    assert abs(s1.track("DRUMS").volume_db or 0.0) < 0.1

    # Int refs in move_track + cascade remove_tracks
    with s1.edit() as ed:
        # Index 0 is MIX, index 4 is VOX
        ed.move_track(0, folder=4)
        ed.remove_tracks(["VOX"], cascade_folder_children=True)
        out2 = ed.to_bytes()
    s2 = PtxSession.from_bytes(out2)
    assert [t.name for t in s2.tracks] == ["DRUMS", "KICK", "SNARE", "DRM-VCA"]

    # Int refs in reorder_tracks keep ed.track(0) accurate
    with s2.edit() as ed:
        ed.reorder_tracks([3, 0, 1, 2])
        assert ed.track(0).name == "DRM-VCA"
        out3 = ed.to_bytes()
    assert [t.name for t in PtxSession.from_bytes(out3).tracks] == ["DRM-VCA", "DRUMS", "KICK", "SNARE"]


def test_cli_recipe_reorder_folder_contiguity_null_and_hidden_collapsed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    base = _build_nested_template_bytes()
    # Mark KICK hidden and DRUMS collapsed before moving
    with PtxSession.from_bytes(base).edit() as ed:
        ed.track("KICK").set_hidden(True)
        ed.track("DRUMS").set_folder_open(False)
        src_bytes = ed.to_bytes()
    src = tmp_path / "Base.ptx"
    src.write_bytes(src_bytes)

    # Recipe exercising folder reparenting (contiguous), move_before=null + move_after, and top-level reorder_tracks
    recipe = {
        "suffix": "reorg",
        "tracks": [
            {"track": "MIX", "folder": "DRUMS", "folder_position": "end"},
            {"track": "SNARE", "move_before": None, "move_after": "MIX"},
        ],
        "reorder_tracks": ["VOX", "LEAD", "DRUMS", "KICK", "MIX", "SNARE", "DRM-VCA"],
    }
    rp = tmp_path / "reorg.json"
    rp.write_text(json.dumps(recipe), encoding="utf-8")
    out = tmp_path / "Base_reorg.ptx"
    assert cli_main(["patch", str(src), str(rp), "--out", str(out)]) == 0
    capsys.readouterr()

    res = PtxSession.open(out)
    assert verify_directory_0002(out).is_valid
    assert [t.name for t in res.tracks] == ["VOX", "LEAD", "DRUMS", "KICK", "MIX", "SNARE", "DRM-VCA"]
    assert res.track("KICK").is_hidden is True
    assert res.track("DRUMS").is_folder_open is False
    assert res.track("DRUMS").child_track_names == ["KICK", "MIX", "SNARE"]

    # Conflicting folder + move_before must raise PtxValidationError
    bad_conflict = tmp_path / "conflict.json"
    bad_conflict.write_text(
        json.dumps({"tracks": [{"track": "MIX", "folder": "DRUMS", "move_before": "LEAD"}]}),
        encoding="utf-8",
    )
    with pytest.raises(PtxValidationError, match="conflicts with anchor"):
        cli_main(["patch", str(src), str(bad_conflict), "--out", str(tmp_path / "c_out.ptx")])

    # Mutual exclusion for color + color_from_track
    bad_col = tmp_path / "bad_col.json"
    bad_col.write_text(
        json.dumps({"add_tracks": [{"track": "Z", "track_type": "Aux", "color": "red", "color_from_track": "VOX"}]}),
        encoding="utf-8",
    )
    with pytest.raises(PtxValidationError, match="at most one"):
        cli_main(["patch", str(src), str(bad_col), "--out", str(tmp_path / "b_out.ptx")])


def test_whitespace_padded_anchor_stale_editor_handle_null_folder_pos_and_trim_rekey(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    base = _build_nested_template_bytes()
    # Whitespace-padded track name + exact anchor match works without KeyError
    padded_out, _ = build_offline_ptx_bytes(
        base,
        OfflinePtxWriteRequest(
            sample_rate=48000,
            bit_depth=24,
            extra_tracks=(
                OfflineNonAudioTrackRequest(" PERC ", "Aux", track_format="Stereo"),
                OfflineNonAudioTrackRequest("AFTER-PERC", "Aux", track_format="Stereo", insert_after=" PERC "),
            ),
        ),
    )
    assert [t.name for t in PtxSession.from_bytes(padded_out).tracks][-2:] == [" PERC ", "AFTER-PERC"]

    # Stale TrackEditor handle after remove_tracks defers cleanly to PtxNotFoundError (no KeyError/StopIteration)
    sess = PtxSession.from_bytes(base)
    with pytest.raises(PtxNotFoundError):
        with sess.edit() as ed:
            stale = ed.track("MIX")
            ed.remove_tracks(["MIX"])
            ed.move_track(stale, before="DRUMS")
            ed.to_bytes()
    with pytest.raises(PtxNotFoundError):
        with sess.edit() as ed:
            stale_anc = ed.track("MIX")
            ed.remove_tracks(["MIX"])
            ed.move_track("DRM-VCA", before=stale_anc)
            ed.to_bytes()

    # CLI: folder_position=null accepted cleanly + multi-op slot_a_trim_db followed by rename re-keys trim target
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    rf = b.add_folder("DRUMS", routing=True, format="Stereo")
    aux = b.add_aux_track("BUS", format="Stereo", folder=rf)
    aux.add_insert("A", "Trim", gain_db=0.0, active=True)
    src = tmp_path / "TrimTest.ptx"
    src.write_bytes(b.to_bytes())
    rp = tmp_path / "trim_rekey.json"
    rp.write_text(
        json.dumps({
            "add_tracks": [{"track": "SUB", "track_type": "Aux", "format": "Stereo", "parent_folder": "DRUMS", "folder_position": None}],
            "tracks": [
                {"track": "BUS", "slot_a_trim_db": -3.5, "folder": "DRUMS", "folder_position": None},
                {"track": "BUS", "rename": "BUS-NEW"},
            ],
        }),
        encoding="utf-8",
    )
    out = tmp_path / "TrimTest_out.ptx"
    assert cli_main(["patch", str(src), str(rp), "--out", str(out)]) == 0
    capsys.readouterr()
    after = PtxSession.open(out)
    trim = after.track("BUS-NEW").slot_a_trim
    assert trim is not None
    assert abs(trim.gain_db - (-3.5)) < 0.1
