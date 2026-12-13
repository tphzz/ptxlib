"""Unit tests for PTX routing graph exports (Mermaid, GraphML, JSON) and byte-exact insert cloning."""

from __future__ import annotations

import json
import struct
import xml.etree.ElementTree as ET

import pytest

from ptxlib import (
    PtxBuffer,
    PtxCorruptFileError,
    PtxNotFoundError,
    PtxSession,
    PtxSessionBuilder,
    PtxSignalPathRef,
    PtxValidationError,
    build_routing_graph,
    export_routing_graphml,
    export_routing_json,
    export_routing_mermaid,
    verify_directory_0002,
)
from ptxlib.patches import patch_clone_insert
from ptxlib._patching.document import find_insert_slot_span
from ptxlib._core.codec import find_subchunk_spans
from ptxlib._patching.inserts import (
    _clear_slot_automation_bytes,
    _replace_slot_sidechain_bytes,
    patch_clone_insert_on_buffer,
    patch_insert_sidechain_on_buffer,
)
from ptxlib._writing.primitives import build_zchunk


def _build_multi_stage_session() -> PtxSession:
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    b_kik = b.add_bus("KIK", format="Stereo")
    b_drm = b.add_bus("DRM", format="Stereo")
    b_mix = b.add_bus("MIX", format="Stereo")
    b_pa = b.add_bus("PA", format="Stereo")
    b_sc = b.add_bus("KIK-SC", format="Stereo")
    b_orphan = b.add_bus("ORPHAN-SC", format="Stereo")

    f_kik = b.add_folder("KIK", routing=True, format="Stereo", input=b_kik, output=b_drm)
    b.add_vca_track("KIK-VCA", folder=f_kik)
    a_drm = b.add_aux_track("ALLDRM", format="Stereo", input=b_drm, output=b_mix)
    a_drm.add_send("A", b_pa, db=0.0).add_send("B", b_sc, db=0.0).add_send("C", b_orphan, db=0.0)
    a_drm.add_insert("A", "Trim", gain_db=-3.5, active=False)
    a_pa = b.add_aux_track("PA", format="Stereo", input=b_pa, output=b_mix, volume_db=-144.0)
    a_pa.add_insert("A", "EQ3 7-Band", sidechain_bus=b_sc, active=False)
    a_mix = b.add_aux_track("MIX 1", format="Stereo", input=b_mix)
    a_mix.add_insert("A", "Trim", gain_db=0.0, active=True)
    b.add_group("KIK-GRP", ["KIK"], vca="KIK-VCA")
    return PtxSession.from_bytes(b.to_bytes())


def test_build_routing_graph_stages_sends_sidechains_vcas_and_orphans():
    sess = _build_multi_stage_session()
    g = sess.routing_graph(include_sends=True, include_sidechains=True, include_vcas=True, include_folders=True)
    by_name = {n.name: n for n in g.nodes}
    assert by_name["KIK"].stage_depth == 0
    assert by_name["ALLDRM"].stage_depth == 1
    assert by_name["PA"].stage_depth == 2
    assert by_name["MIX 1"].stage_depth == 3
    assert by_name["KIK-VCA"].stage_depth == -1
    assert g.orphan_buses == ("ORPHAN-SC",)
    assert by_name["Out 1-2"].role == "io"

    kinds = {(e.kind, e.bus_name) for e in g.edges}
    assert ("main_output", "DRM") in kinds
    assert ("send", "PA") in kinds
    assert ("sidechain", "KIK-SC") in kinds
    assert ("vca_control", "KIK-GRP") in kinds
    assert ("folder_member", "") in kinds


def test_routing_graph_hardware_io_collision_sidechain_main_out_pipe_and_cycles():
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    b_sc = b.add_bus("TRIG-SC", format="Stereo")
    b_pipe = b.add_bus("FX | Verb\r\nBus", format="Stereo")
    b_cyc_a = b.add_bus("CYC_A", format="Stereo")
    b_cyc_b = b.add_bus("CYC_B", format="Stereo")
    b.add_aux_track("TRIG", format="Stereo", output=b_sc)
    a_recv = b.add_aux_track("RECV", format="Stereo", input=b_cyc_a, output=b_cyc_b)
    a_recv.add_insert("A", "EQ3 7-Band", sidechain_bus=b_sc, active=False)
    a_recv.add_send("A", b_pipe, db=-6.0)
    b.add_aux_track("LOOP", format="Stereo", input=b_cyc_b, output=b_cyc_a)
    sess = PtxSession.from_bytes(b.to_bytes())

    # Simulate hardware input/output name collision + additional_outputs
    sess.tracks[0].input_path = PtxSignalPathRef(name="Analog 1-2", kind="input", uuid_hex="")
    sess.tracks[1].additional_outputs.append(PtxSignalPathRef(name="Analog 1-2", kind="output", uuid_hex=""))

    g = build_routing_graph(sess, include_sends=True, include_sidechains=True)
    assert "TRIG-SC" not in g.orphan_buses
    assert "Analog 1-2" not in g.orphan_buses
    assert "FX | Verb\r\nBus" in g.orphan_buses
    pipe_node = next(n for n in g.nodes if n.name == "FX | Verb\r\nBus")
    assert pipe_node.role == "bus" and pipe_node.track_type == "Bus"
    assert any(e.kind == "sidechain" and e.bus_name == "TRIG-SC" for e in g.edges)
    assert any(e.kind == "additional_output" and e.bus_name == "Analog 1-2" for e in g.edges)
    assert not any(e.target_id == "t0" and e.bus_name == "Analog 1-2" for e in g.edges)

    g_no_sc = build_routing_graph(sess, include_sends=True, include_sidechains=False)
    assert "TRIG-SC" not in g_no_sc.orphan_buses
    assert not any(e.kind == "sidechain" for e in g_no_sc.edges)

    mmd = export_routing_mermaid(g, show_bus_labels=True)
    for line in mmd.splitlines():
        assert "\r" not in line
        if '-->|"' in line or '-.->|"' in line or '==>|"' in line:
            label = line.split('|"')[1].split('"|')[0]
            assert "|" not in label


def test_export_routing_mermaid_graphml_and_json_wrappers():
    sess = _build_multi_stage_session()
    mmd = sess.to_mermaid(include_sends=True, include_sidechains=True, include_vcas=True, show_bus_labels=True)
    assert mmd.startswith("flowchart LR\n")
    assert 'subgraph stage_vca["VCAs"]' in mmd
    assert "-.->" in mmd and "==>" in mmd and "-.-" in mmd

    focused = export_routing_mermaid(sess, focus_tracks=["PA"])
    assert "PA" in focused and "ALLDRM" in focused and "MIX 1" in focused

    root = ET.fromstring(sess.to_graphml())
    key_names = {el.attrib.get("attr.name") for el in root if el.tag.endswith("key")}
    assert {"name", "is_muted", "is_inactive", "is_solo_safe", "kind", "plugin_name"} <= key_names
    assert export_routing_graphml(sess) == sess.to_graphml()

    parsed_json = json.loads(sess.to_routing_json())
    assert parsed_json["sample_rate"] == 48000
    assert parsed_json["node_count"] == len(parsed_json["nodes"])
    assert parsed_json["orphan_buses"] == ["ORPHAN-SC"]
    assert export_routing_json(sess) == sess.to_routing_json()


def test_clone_insert_same_session_sidechain_and_active_bypass_preservation():
    sess = _build_multi_stage_session()
    with sess.edit() as ed:
        ed.track("PA").clone_insert_from("B", "ALLDRM", "A", active=True, bypassed=True)
        ed.track("MIX 1").clone_insert_from("B", "PA", "A", copy_sidechain=False, active=False, bypassed=True)
        ed.track("MIX 1").set_insert_sidechain("B", "KIK-SC")
        patched = ed.to_bytes()

    assert verify_directory_0002(patched).is_valid
    after = PtxSession.from_bytes(patched)
    src_trim = after.track_by_name("ALLDRM").inserts[0]
    dst_trim = next(i for i in after.track_by_name("PA").inserts if i.slot == "B")
    assert dst_trim.state is not None and src_trim.state is not None
    assert dst_trim.state.payload_b64 == src_trim.state.payload_b64
    assert dst_trim.is_active is True and dst_trim.is_bypassed is True

    dst_eq = next(i for i in after.track_by_name("MIX 1").inserts if i.slot == "B")
    assert dst_eq.sidechain is not None and dst_eq.sidechain.name == "KIK-SC"
    assert dst_eq.is_active is False and dst_eq.is_bypassed is True

    with after.edit() as ed2:
        ed2.track("MIX 1").set_insert_sidechain("B", None)
        cleared = ed2.to_bytes()
    assert verify_directory_0002(cleared).is_valid
    cleared_eq = next(i for i in PtxSession.from_bytes(cleared).track_by_name("MIX 1").inserts if i.slot == "B")
    assert cleared_eq.sidechain is None and cleared_eq.is_active is False and cleared_eq.is_bypassed is True


def test_clone_insert_cross_session_remaps_plugin_resets_settings_and_rolls_back():
    donor_sess = _build_multi_stage_session()
    donor_buf = PtxBuffer.from_encrypted(donor_sess.edit().to_bytes())
    # Stamp non-0xFFFF settings_index on donor PA:A and confirm before cloning
    pa_trk = donor_buf.session.track_by_name("PA")
    assert pa_trk is not None
    _anc, s_start, s_end, _tag = find_insert_slot_span(donor_buf, pa_trk, 0)
    s13 = find_subchunk_spans(bytes(donor_buf.data[s_start:s_end]), 0x2613)
    assert s13
    struct.pack_into("<H", donor_buf.data, s_start + s13[0][0] + 9, 7)
    donor_raw = donor_buf.to_encrypted()
    assert PtxSession.from_bytes(donor_raw).track_by_name("PA").inserts[0].settings_index == 7

    target_b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    b_in = target_b.add_bus("IN", format="Stereo")
    b_sc = target_b.add_bus("KIK-SC", format="Stereo")
    dst = target_b.add_aux_track("DST", format="Stereo", input=b_in)
    dst.add_insert("A", "Trim", gain_db=0.0)
    target_raw = target_b.to_bytes()

    patched, summary = patch_clone_insert(
        target_raw, "PA", "A", "DST", "C",
        source_ptx_raw=donor_raw, copy_sidechain=True, is_active=False,
    )
    assert summary["cloned"] is True and verify_directory_0002(patched).is_valid
    after = PtxSession.from_bytes(patched)
    cloned = next(i for i in after.track_by_name("DST").inserts if i.slot == "C")
    assert cloned.plugin_name == "EQ3 7-Band" and cloned.plugin_index >= 1
    assert cloned.settings_index is None or cloned.settings_index == 0xFFFF
    assert cloned.sidechain is not None and cloned.sidechain.name == b_sc.name

    with pytest.raises(PtxNotFoundError, match="empty"):
        patch_clone_insert(target_raw, "DST", "D", "DST", "E")
    with pytest.raises(PtxValidationError, match="source_session"):
        after.edit().track("DST").clone_insert_from("D", "DST", "A", source_session="bad")  # type: ignore[arg-type]


def test_clone_insert_multimono_automation_and_malformed_slot_guards():
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    b_in = b.add_bus("IN", format="Stereo")
    b_sc = b.add_bus("KIK-SC", format="Stereo")
    src = b.add_aux_track("SRC", format="Stereo", input=b_in)
    src.add_insert("A", "EQ3 7-Band", multi_mono=True, sidechain_bus=b_sc, active=False)
    b.add_aux_track("DST", format="Stereo", input=b_in)
    sess = PtxSession.from_bytes(b.to_bytes())

    with sess.edit() as ed:
        ed.track("SRC").automate_plugin("A", "d_gai1", [(0, 1.0), (48000, -2.0)])
        auto_bytes = ed.to_bytes()
    auto_sess = PtxSession.from_bytes(auto_bytes)
    assert len(auto_sess.track_by_name("SRC").inserts[0].automation) >= 1

    with auto_sess.edit() as ed2:
        ed2.track("DST").clone_insert_from("A", "SRC", "A", copy_automation=False, copy_sidechain=True)
        ed2.track("DST").clone_insert_from("B", "SRC", "A", copy_automation=True, copy_sidechain=False)
        ed2.track("DST").set_insert_sidechain("B", "KIK-SC")
        out_bytes = ed2.to_bytes()
    assert verify_directory_0002(out_bytes).is_valid
    dst_ins = {i.slot: i for i in PtxSession.from_bytes(out_bytes).track_by_name("DST").inserts}
    assert dst_ins["A"].multi_mono is True and len(dst_ins["A"].automation) == 0
    assert dst_ins["B"].multi_mono is True and len(dst_ins["B"].automation) >= 1
    assert dst_ins["B"].sidechain is not None and dst_ins["B"].sidechain.name == "KIK-SC"

    # Reject non-plugin tags and malformed 0x2616/0x2617 containers
    with pytest.raises(PtxValidationError, match="non-plugin"):
        _replace_slot_sidechain_bytes(b"\x00" * 10, 0x2625, b"")
    with pytest.raises(PtxCorruptFileError, match="0x2616"):
        _clear_slot_automation_bytes(build_zchunk(0x2617, b"\x00", version=1), 0x2617)
    with pytest.raises(PtxCorruptFileError, match="0x2615"):
        _replace_slot_sidechain_bytes(build_zchunk(0x2616, b"\x00\x00", version=1), 0x2616, b"")

    # Verify atomic rollback on failure inside patch_clone_insert_on_buffer
    buf = PtxBuffer.from_encrypted(out_bytes)
    before = bytes(buf.data)
    with pytest.raises(PtxNotFoundError):
        patch_clone_insert_on_buffer(buf, "SRC", "A", "DST", "C", sidechain_bus="NO_SUCH_BUS")
    assert bytes(buf.data) == before
    with pytest.raises(PtxNotFoundError):
        patch_insert_sidechain_on_buffer(buf, "DST", "J", "KIK-SC")
