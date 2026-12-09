"""Unit tests for deterministic, self-contained interactive PTX routing HTML export."""

from __future__ import annotations

from dataclasses import replace
import json
import math
import re

import pytest

from ptxlib import (
    PtxRoutingGraph,
    PtxSession,
    PtxSessionBuilder,
    PtxSignalPathRef,
    build_routing_graph,
    build_routing_html_payload,
    export_routing_html,
)

_DATA_SCRIPT_RE = re.compile(
    r'<script id="ptx-graph-data" type="application/json">(.*?)</script>',
    re.DOTALL,
)


def _extract_embedded_json(html_doc: str) -> dict[str, object]:
    matches = _DATA_SCRIPT_RE.findall(html_doc)
    assert len(matches) == 1, f"Expected exactly 1 embedded JSON script tag, got {len(matches)}"
    return json.loads(matches[0])


def _build_generic_custom_session() -> PtxSession:
    """Build a multi-branch session with completely arbitrary non-template names."""
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=112.0)
    b_alpha = b.add_bus("Alpha Bus", format="Stereo")
    b_beta = b.add_bus("Beta Bus", format="Stereo")
    b_sum = b.add_bus("Sum Bus", format="Stereo")
    b_fx = b.add_bus("Room Aux", format="Stereo")
    b_key = b.add_bus("Key Signal", format="Stereo")
    b_unrecv = b.add_bus("Unused Bus", format="Stereo")

    f_one = b.add_folder("Zone One", routing=True, format="Stereo", output=b_alpha)
    b.add_vca_track("Ctrl Leaf 1", folder=f_one)
    f_two = b.add_folder("Flöte & Strings", routing=True, format="Stereo", output=b_beta)
    b.add_vca_track("Ctrl Leaf 2", folder=f_two)
    b.add_vca_track("Ctrl Master")

    aux_a = b.add_aux_track("Alpha Stem", format="Stereo", input=b_alpha, output=b_sum)
    aux_a.add_insert("A", "Trim", gain_db=-1.5, active=True)
    aux_a.add_send("A", b_fx, db=-6.0, pre_fader=True)
    aux_a.add_send("B", b_key, db=0.0)
    aux_a.add_send("C", b_unrecv, db=-144.0)

    aux_b = b.add_aux_track("Beta Stem", format="Stereo", input=b_beta, output=b_sum)
    aux_b.add_insert("A", "EQ3 7-Band", sidechain_bus=b_key, active=False)

    aux_fx = b.add_aux_track("Room Return", format="Stereo", input=b_fx, output=b_sum, volume_db=-3.0)
    aux_fx.add_insert("A", "Trim", gain_db=0.0, active=False)

    b.add_aux_track("Final Sum", format="Stereo", input=b_sum)
    b.add_group("G-One", ["Zone One"], vca="Ctrl Leaf 1")
    b.add_group("G-Top", ["Ctrl Leaf 1", "Ctrl Leaf 2"], vca="Ctrl Master")
    return PtxSession.from_bytes(b.to_bytes())


def test_export_routing_html_is_deterministic_and_offline():
    sess = _build_generic_custom_session()
    html_a = sess.to_routing_html()
    html_b = export_routing_html(sess)
    assert html_a == html_b
    assert html_a.startswith("<!DOCTYPE html>\n")
    assert html_a.endswith("</html>\n")

    # Path-independent default title (no local directory leak)
    sess.info.file_path = r"C:\Users\alice\private\CustomSession.ptx"
    html_win = sess.to_routing_html()
    sess.info.file_path = "/Users/bob/other/CustomSession.ptx"
    html_mac = sess.to_routing_html()
    assert html_win == html_mac
    assert "alice" not in html_win and "bob" not in html_win
    assert "<title>CustomSession.ptx — Routing Graph</title>" in html_win

    # Strictly self-contained: no external scripts or stylesheets
    assert not re.search(r'<script[^>]+src=["\']https?://', html_a, re.IGNORECASE)
    assert not re.search(r'<link[^>]+href=["\']https?://', html_a, re.IGNORECASE)


def test_export_routing_html_embeds_enriched_session_data_without_naming_assumptions():
    sess = _build_generic_custom_session()
    sess.tracks[5].additional_outputs.append(PtxSignalPathRef(name="Alt Out 3-4", kind="output", uuid_hex=""))

    html_doc = sess.to_routing_html(title="Arbitrary Mix", default_view="sends")
    payload = _extract_embedded_json(html_doc)
    meta = payload["meta"]
    nodes = payload["nodes"]
    edges = payload["edges"]
    assert isinstance(meta, dict) and isinstance(nodes, list) and isinstance(edges, list)

    assert meta["title"] == "Arbitrary Mix"
    assert meta["default_view"] == "sends"
    assert meta["sr"] == 48000
    assert meta["bd"] == 24
    assert meta["orphans"] == ["Unused Bus"]

    by_name = {n["n"]: n for n in nodes}
    assert "Flöte & Strings" in by_name
    assert by_name["Alpha Stem"]["in"] == "Alpha Bus"
    assert by_name["Alpha Stem"]["out"] == "Sum Bus"
    assert by_name["Alpha Stem"]["aout"] == ["Alt Out 3-4"]
    assert by_name["Alpha Stem"]["ins"] == [["A", "Trim", 1]]
    assert by_name["Alpha Stem"]["snd"][0] == ["A", "Room Aux", -6.0, 3]
    assert by_name["Beta Stem"]["ins"] == [["A", "EQ3 7-Band", 0, "Key Signal"]]
    assert by_name["Ctrl Leaf 1"]["g"] == ["G-Top"]
    assert by_name["Zone One"]["g"] == ["G-One"]

    edge_kinds = {e["k"] for e in edges}
    assert {"main_output", "additional_output", "send", "sidechain", "vca_control", "folder_member"} <= edge_kinds


def test_export_routing_html_escapes_script_breakouts_placeholders_and_bad_values():
    sess = _build_generic_custom_session()
    hostile_name = '</script><script>alert("xss")</script> __DATA_JSON__ __TITLE__ \u2028\u2029'
    sess.tracks[0].name = hostile_name
    sess.tracks[5].volume_db = math.nan

    graph = build_routing_graph(sess, include_vcas=True, include_folders=True)
    # Inject an invalid color_rgb and NaN edge volume on a graph node/edge
    bad_nodes = tuple(
        replace(n, color_rgb="red;background:url(x)") if idx == 0 else n
        for idx, n in enumerate(graph.nodes)
    )
    bad_edges = tuple(
        replace(e, volume_db=math.inf) if idx == 0 else e
        for idx, e in enumerate(graph.edges)
    )
    bad_graph = PtxRoutingGraph(
        session_name=graph.session_name,
        sample_rate=graph.sample_rate,
        nodes=bad_nodes,
        edges=bad_edges,
        orphan_buses=graph.orphan_buses,
        stage_order=graph.stage_order,
    )

    hostile_title = '<img src=x onerror=alert(1)> __DATA_JSON__'
    html_doc = export_routing_html(bad_graph, title=hostile_title)

    # Exactly two </script> tags total (data block + runtime block)
    assert html_doc.lower().count("</script>") == 2
    assert "<img src=x" not in html_doc
    assert "&lt;img src=x onerror=alert(1)&gt; __DATA_JSON__" in html_doc

    payload = _extract_embedded_json(html_doc)
    nodes = payload["nodes"]
    assert isinstance(nodes, list)
    assert nodes[0]["n"] == hostile_name
    assert nodes[0]["c"] == "#64748b"
    assert "db" not in payload["edges"][0]


def test_export_routing_html_handles_empty_graph_focus_and_view_validation():
    empty_graph = PtxRoutingGraph(
        session_name="",
        sample_rate=None,
        nodes=(),
        edges=(),
        orphan_buses=(),
        stage_order=(),
    )
    html_empty = export_routing_html(empty_graph)
    payload_empty = _extract_embedded_json(html_empty)
    assert payload_empty["meta"]["title"] == "Pro Tools Session"
    assert payload_empty["nodes"] == []
    assert payload_empty["edges"] == []

    sess = _build_generic_custom_session()
    focused_html = sess.to_routing_html(focus_tracks=["Alpha Stem"], default_view="vca")
    focused_payload = _extract_embedded_json(focused_html)
    focused_names = {n["n"] for n in focused_payload["nodes"]}
    assert "Alpha Stem" in focused_names
    assert "Final Sum" in focused_names
    assert "Flöte & Strings" not in focused_names

    with pytest.raises(ValueError, match="Unsupported default_view"):
        sess.to_routing_html(default_view="invalid")  # type: ignore[arg-type]


def test_export_routing_html_filters_dangling_edges_normalizes_neg_zero_and_focus_orphans():
    from ptxlib import PtxRoutingEdge, PtxRoutingNode

    node_a = PtxRoutingNode(
        node_id="t0", name="Stem A", track_index=0, track_type="Aux", role="bus",
        format="Stereo", channel_count=2, parent_folder=None, stage_depth=0,
        volume_db=-0.01, is_muted=False, is_inactive=False, is_solo_safe=True,
        color_index=None, color_rgb="#112233", insert_count=2, send_count=1,
    )
    node_b = PtxRoutingNode(
        node_id="t1", name="Sum B", track_index=1, track_type="Aux", role="bus",
        format="Stereo", channel_count=2, parent_folder=None, stage_depth=1,
        volume_db=0.0, is_muted=False, is_inactive=False, is_solo_safe=True,
        color_index=None, color_rgb=None, insert_count=0, send_count=0,
    )
    graph = PtxRoutingGraph(
        session_name="mix.ptx",
        sample_rate=48000,
        nodes=(node_a, node_b),
        edges=(
            PtxRoutingEdge("t0", "t1", "send", bus_name="SendBus", slot="A", volume_db=-0.02),
            PtxRoutingEdge("t0", "missing_t99", "vca_control", bus_name="Ghost"),
        ),
        orphan_buses=("UnrelatedOrphan",),
        stage_order=(0, 1),
    )

    html_doc = export_routing_html(graph)
    payload = _extract_embedded_json(html_doc)
    assert payload["meta"]["orphans"] == []
    assert len(payload["edges"]) == 1
    assert payload["edges"][0]["t"] == "t1"
    assert payload["edges"][0]["db"] == 0.0
    assert "db" not in payload["nodes"][0]
    assert "-0.0" not in _DATA_SCRIPT_RE.findall(html_doc)[0]

    # Verify focus_tracks drops out-of-focus orphan buses
    sess = _build_generic_custom_session()
    focused_doc = sess.to_routing_html(focus_tracks=["Flöte & Strings"])
    focused_payload = _extract_embedded_json(focused_doc)
    assert "Unused Bus" not in focused_payload["meta"]["orphans"]

    # Verify direct public build_routing_html_payload matches embedded HTML JSON verbatim
    direct_payload = build_routing_html_payload(sess, title="DirectWeb", default_view="sends")
    direct_html = export_routing_html(sess, title="DirectWeb", default_view="sends")
    assert direct_payload == _extract_embedded_json(direct_html)

