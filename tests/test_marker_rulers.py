"""Tests for Phase 2: multi-marker rulers (0x2519 -> 0x251B -> 0x251C) and population flag toggling."""

from __future__ import annotations

import struct

import pytest

from ptxlib import (
    PtxBuffer,
    PtxMarkerRuler,
    PtxNotFoundError,
    PtxSession,
    PtxSessionBuilder,
    verify_directory_0002,
)
from ptxlib.patches import patch_add_marker, patch_delete_marker
from ptxlib._core.codec import find_subchunk_spans, resize_zchunk_ancestors
from ptxlib._writing.index import build_index_0002_from_scratch
from ptxlib._writing.primitives import build_zchunk, encode_lp_str, replace_index_0002_chunk


def _inject_named_marker_rulers(raw_ptx: bytes, names: list[str]) -> bytes:
    """Replace the 5 default empty 0x251C entries inside 0x2519 -> 0x251B with named rulers."""
    buf = PtxBuffer.from_encrypted(raw_ptx)
    c2519 = buf.session.chunk_map[0x2519]
    s1b = find_subchunk_spans(c2519.raw, 0x251B)[0]
    rel1b, raw1b = s1b
    c251c_items = [
        build_zchunk(
            0x251C,
            struct.pack("<H", rid) + encode_lp_str(nm) + b"\x00" + struct.pack("<I", rid),
            version=2,
        )
        for rid, nm in enumerate(names)
    ]
    new_251b = build_zchunk(0x251B, struct.pack("<I", len(c251c_items)) + b"".join(c251c_items), version=1)
    abs1b = c2519.offset + rel1b
    delta = len(new_251b) - len(raw1b)
    buf.data[abs1b : abs1b + len(raw1b)] = new_251b
    resize_zchunk_ancestors(buf.data, [c2519.offset], delta)
    replace_index_0002_chunk(buf.data, build_index_0002_from_scratch(buf.data))
    return buf.to_encrypted()


def test_default_marker_rulers_and_population_flag_lifecycle() -> None:
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("A1", format="Mono")
    empty_raw = b.to_bytes()

    sess0 = PtxSession.from_bytes(empty_raw)
    assert len(sess0.marker_rulers) == 5
    assert all(isinstance(r, PtxMarkerRuler) for r in sess0.marker_rulers)
    assert all(r.is_populated is False for r in sess0.marker_rulers)

    # Adding first marker toggles ruler 0 population flag 0 -> 1 cleanly without 0x0002 corruption.
    raw1, info1 = patch_add_marker(empty_raw, "Intro", 48000)
    assert "ruler_id" not in info1  # Backward-compatible exact dict for default ruler 0.
    assert verify_directory_0002(raw1).is_exact
    sess1 = PtxSession.from_bytes(raw1)
    assert sess1.marker_rulers[0].is_populated is True
    assert all(r.is_populated is False for r in sess1.marker_rulers[1:])
    assert len(sess1.markers_for_ruler(0)) == 1

    # Adding second marker keeps ruler 0 populated; deleting one of two keeps it populated.
    raw2, _ = patch_add_marker(raw1, "Verse", 96000)
    raw3, _ = patch_delete_marker(raw2, 1)
    assert verify_directory_0002(raw3).is_exact
    sess3 = PtxSession.from_bytes(raw3)
    assert sess3.marker_rulers[0].is_populated is True
    assert len(sess3.markers_for_ruler(0)) == 1

    # Deleting the final marker on ruler 0 resets population flag 1 -> 0.
    raw4, _ = patch_delete_marker(raw3, 2)
    assert verify_directory_0002(raw4).is_exact
    sess4 = PtxSession.from_bytes(raw4)
    assert sess4.marker_rulers[0].is_populated is False
    assert sess4.markers_for_ruler(0) == []


def test_named_secondary_marker_rulers_add_filter_and_delete() -> None:
    b = PtxSessionBuilder(sample_rate=48000)
    b.add_audio_track("Music", format="Stereo")
    base_raw = _inject_named_marker_rulers(b.to_bytes(), ["", "ADR", "FX", "Mix Notes", "Mastering"])
    assert verify_directory_0002(base_raw).is_exact

    sess0 = PtxSession.from_bytes(base_raw)
    assert [r.name for r in sess0.marker_rulers] == ["", "ADR", "FX", "Mix Notes", "Mastering"]

    # Add markers across ruler 0 (default) and named secondary rulers via fluent editor.
    with sess0.edit() as ed:
        ed.add_marker("Start", at=0)
        ed.add_marker("ADR Line 1", at=48000, ruler="ADR")
        ed.add_marker("ADR Line 2", at=96000, ruler="adr")
        ed.add_marker("Mix Note A", at=144000, ruler="Mix Notes")
        patched = ed.to_bytes()

    assert verify_directory_0002(patched).is_exact
    sess1 = PtxSession.from_bytes(patched)
    assert sess1.marker_rulers[0].is_populated is True
    assert sess1.marker_rulers[1].is_populated is True   # ADR
    assert sess1.marker_rulers[2].is_populated is False  # FX
    assert sess1.marker_rulers[3].is_populated is True   # Mix Notes
    assert sess1.marker_rulers[4].is_populated is False  # Mastering

    adr_markers = sess1.markers_for_ruler("ADR")
    assert [m.name for m in adr_markers] == ["ADR Line 1", "ADR Line 2"]
    assert all(m.ruler_id == 1 and m.ruler_name == "ADR" for m in adr_markers)
    assert [m.name for m in sess1.markers_for_ruler(3)] == ["Mix Note A"]
    assert sess1.markers_for_ruler("FX") == []

    # Deleting the sole Mix Notes marker resets ruler 3 flag to False while keeping ADR and ruler 0 populated.
    mix_num = sess1.markers_for_ruler("Mix Notes")[0].number
    with sess1.edit() as ed:
        ed.delete_marker(mix_num)
        after_del = ed.to_bytes()

    assert verify_directory_0002(after_del).is_exact
    sess2 = PtxSession.from_bytes(after_del)
    assert sess2.marker_rulers[0].is_populated is True
    assert sess2.marker_rulers[1].is_populated is True
    assert sess2.marker_rulers[3].is_populated is False

    # Unknown ruler name raises PtxNotFoundError cleanly.
    with pytest.raises(PtxNotFoundError):
        sess2.markers_for_ruler("NonExistentRuler")
    with pytest.raises(PtxNotFoundError):
        patch_add_marker(base_raw, "Bad", 0, ruler="NonExistentRuler")
