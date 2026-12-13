"""Deterministic, self-contained interactive HTML routing graph exporter for Pro Tools sessions (L2)."""

from __future__ import annotations

from collections.abc import Sequence
import html
import json
import math
import re
from typing import Literal, NotRequired, TypedDict

from .._core.graph_html_template import ROUTING_HTML_TEMPLATE
from .graph_export import (
    PtxRoutingEdge,
    PtxRoutingGraph,
    PtxRoutingNode,
    build_routing_graph,
    filter_graph_focus,
)
from .._core.models import PtxSessionLike, PtxTrack

RoutingHtmlView = Literal["main", "sends", "vca"]

_VALID_VIEWS: frozenset[str] = frozenset({"main", "sends", "vca"})
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_DEFAULT_NODE_COLOR = "#64748b"


class _HtmlMetaPayload(TypedDict):
    title: str
    default_view: str
    sr: int | None
    bd: int | None
    tracks: int
    nodes: int
    edges: int
    orphans: list[str]


_HtmlNodePayload = TypedDict(
    "_HtmlNodePayload",
    {
        "id": str,
        "n": str,
        "t": str,
        "r": str,
        "c": str,
        "i": NotRequired[int],
        "f": NotRequired[str],
        "p": NotRequired[str],
        "db": NotRequired[float],
        "ss": NotRequired[int],
        "mu": NotRequired[int],
        "ia": NotRequired[int],
        "ic": NotRequired[int],
        "sc": NotRequired[int],
        "in": NotRequired[str],
        "out": NotRequired[str],
        "aout": NotRequired[list[str]],
        "g": NotRequired[list[str]],
        "ins": NotRequired[list[list[object]]],
        "snd": NotRequired[list[list[object]]],
    },
)


class _HtmlEdgePayload(TypedDict):
    s: str
    t: str
    k: str
    b: NotRequired[str]
    sl: NotRequired[str]
    db: NotRequired[float]
    pr: NotRequired[int]
    mu: NotRequired[int]
    ia: NotRequired[int]
    pl: NotRequired[str]


def _safe_round_db(val: float | None) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    rounded = round(float(val), 1)
    return 0.0 if rounded == 0.0 else rounded


def _safe_hex_color(rgb: str | None) -> str:
    if rgb and _HEX_COLOR_RE.match(rgb):
        return rgb.lower()
    return _DEFAULT_NODE_COLOR


def _resolve_html_title(graph: PtxRoutingGraph, title: str | None) -> str:
    if title is not None and title.strip():
        return title.strip()
    raw = (graph.session_name or "").strip().replace("\\", "/")
    base = raw.rsplit("/", 1)[-1].strip()
    return base or "Pro Tools Session"


def _collect_track_group_map(session: PtxSessionLike) -> dict[int, list[str]]:
    by_idx: dict[int, set[str]] = {}
    for grp in session.groups:
        if grp.name == "<ALL>" or not grp.name:
            continue
        for member_idx in grp.member_indices:
            by_idx.setdefault(member_idx, set()).add(grp.name)
    return {idx: sorted(names) for idx, names in by_idx.items()}


def _serialize_track_inserts(track: PtxTrack) -> list[list[object]]:
    items: list[list[object]] = []
    for ins in track.inserts:
        flags = (1 if ins.is_active else 0) + (2 if ins.is_bypassed else 0)
        name = ins.plugin_name or ins.fourcc or "Unknown"
        sc_name = ins.sidechain.name if ins.sidechain and ins.sidechain.name else ""
        row: list[object] = [ins.slot, name, flags, sc_name] if sc_name else [ins.slot, name, flags]
        items.append(row)
    return items


def _serialize_track_sends(track: PtxTrack) -> list[list[object]]:
    items: list[list[object]] = []
    for snd in track.sends:
        dest = snd.destination.name if snd.destination and snd.destination.name else ""
        if not dest:
            continue
        flags = (1 if snd.is_active else 0) + (2 if snd.is_pre_fader else 0) + (4 if snd.is_muted else 0)
        items.append([snd.slot, dest, _safe_round_db(snd.volume_db), flags])
    return items


def _enrich_node_from_track(
    payload: _HtmlNodePayload,
    track: PtxTrack,
    groups: Sequence[str],
) -> None:
    if track.input_path and track.input_path.name:
        payload["in"] = track.input_path.name
    if track.main_output and track.main_output.name:
        payload["out"] = track.main_output.name
    add_outs = [o.name for o in track.additional_outputs if o and o.name]
    if add_outs:
        payload["aout"] = add_outs
    if groups:
        payload["g"] = list(groups)
    ins_list = _serialize_track_inserts(track)
    if ins_list:
        payload["ins"] = ins_list
    snd_list = _serialize_track_sends(track)
    if snd_list:
        payload["snd"] = snd_list


def _build_html_node_payload(
    node: PtxRoutingNode,
    track: PtxTrack | None,
    groups: Sequence[str],
) -> _HtmlNodePayload:
    payload: _HtmlNodePayload = {
        "id": node.node_id,
        "n": node.name,
        "t": node.track_type,
        "r": node.role,
        "c": _safe_hex_color(node.color_rgb),
    }
    if node.track_index is not None:
        payload["i"] = node.track_index
    if node.format and node.format != "None":
        payload["f"] = node.format
    if node.parent_folder:
        payload["p"] = node.parent_folder
    db = _safe_round_db(node.volume_db)
    if db is not None and db != 0.0:
        payload["db"] = db
    if node.is_solo_safe:
        payload["ss"] = 1
    if node.is_muted:
        payload["mu"] = 1
    if node.is_inactive:
        payload["ia"] = 1
    if node.insert_count:
        payload["ic"] = node.insert_count
    if node.send_count:
        payload["sc"] = node.send_count
    if track is not None:
        _enrich_node_from_track(payload, track, groups)
    return payload


def _build_html_edge_payload(edge: PtxRoutingEdge) -> _HtmlEdgePayload:
    payload: _HtmlEdgePayload = {"s": edge.source_id, "t": edge.target_id, "k": edge.kind}
    if edge.bus_name:
        payload["b"] = edge.bus_name
    if edge.slot:
        payload["sl"] = edge.slot
    db = _safe_round_db(edge.volume_db)
    if db is not None:
        payload["db"] = db
    if edge.is_pre_fader:
        payload["pr"] = 1
    if edge.is_muted:
        payload["mu"] = 1
    if not edge.is_active:
        payload["ia"] = 1
    if edge.plugin_name:
        payload["pl"] = edge.plugin_name
    return payload


def _encode_json_for_script(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return (
        raw.replace("<", r"\u003c")
        .replace(">", r"\u003e")
        .replace("&", r"\u0026")
        .replace("\u2028", r"\u2028")
        .replace("\u2029", r"\u2029")
    )


_PLACEHOLDER_RE = re.compile(r"__(TITLE|DATA_JSON)__")


def _render_html_document(escaped_title: str, data_json: str) -> str:
    replacements = {"TITLE": escaped_title, "DATA_JSON": data_json}
    return _PLACEHOLDER_RE.sub(lambda m: replacements[m.group(1)], ROUTING_HTML_TEMPLATE)


def _assemble_html_payload(
    graph: PtxRoutingGraph,
    session: PtxSessionLike | None,
    *,
    resolved_title: str,
    default_view: RoutingHtmlView,
) -> dict[str, object]:
    track_by_idx = {t.index: t for t in session.tracks} if session is not None else {}
    group_map = _collect_track_group_map(session) if session is not None else {}
    valid_ids = {n.node_id for n in graph.nodes}
    present_names = {n.name for n in graph.nodes}

    nodes_payload = [
        _build_html_node_payload(
            node,
            track_by_idx.get(node.track_index) if node.track_index is not None else None,
            group_map.get(node.track_index, ()) if node.track_index is not None else (),
        )
        for node in graph.nodes
    ]
    edges_payload = [
        _build_html_edge_payload(e)
        for e in graph.edges
        if e.source_id in valid_ids and e.target_id in valid_ids
    ]
    meta: _HtmlMetaPayload = {
        "title": resolved_title,
        "default_view": default_view,
        "sr": graph.sample_rate,
        "bd": session.info.bit_depth if session is not None else None,
        "tracks": sum(1 for n in graph.nodes if n.track_index is not None),
        "nodes": len(nodes_payload),
        "edges": len(edges_payload),
        "orphans": [b for b in graph.orphan_buses if b in present_names],
    }
    return {"meta": meta, "nodes": nodes_payload, "edges": edges_payload}


def build_routing_html_payload(
    session_or_graph: PtxSessionLike | PtxRoutingGraph,
    *,
    title: str | None = None,
    include_sends: bool = True,
    include_sidechains: bool = True,
    include_vcas: bool = True,
    include_folders: bool = True,
    include_hardware_outputs: bool = True,
    default_view: RoutingHtmlView = "main",
    focus_tracks: Sequence[str] | None = None,
) -> dict[str, object]:
    """Build the deterministic JSON-serializable routing payload consumed by the interactive HTML explorer.

    Useful for web frontends (server-side or Pyodide/WebAssembly) that render custom visualizations
    from the exact same topology, insert, send, sidechain, and VCA schema as :func:`export_routing_html`.
    """
    if default_view not in _VALID_VIEWS:
        raise ValueError(f"Unsupported default_view {default_view!r}; expected one of {sorted(_VALID_VIEWS)}")
    session = None if isinstance(session_or_graph, PtxRoutingGraph) else session_or_graph
    graph = (
        session_or_graph
        if isinstance(session_or_graph, PtxRoutingGraph)
        else build_routing_graph(
            session_or_graph,
            include_sends=include_sends,
            include_sidechains=include_sidechains,
            include_vcas=include_vcas,
            include_folders=include_folders,
            include_hardware_outputs=include_hardware_outputs,
        )
    )
    if focus_tracks:
        graph = filter_graph_focus(graph, focus_tracks)
    resolved_title = _resolve_html_title(graph, title)
    return _assemble_html_payload(graph, session, resolved_title=resolved_title, default_view=default_view)


def export_routing_html(
    session_or_graph: PtxSessionLike | PtxRoutingGraph,
    *,
    title: str | None = None,
    include_sends: bool = True,
    include_sidechains: bool = True,
    include_vcas: bool = True,
    include_folders: bool = True,
    include_hardware_outputs: bool = True,
    default_view: RoutingHtmlView = "main",
    focus_tracks: Sequence[str] | None = None,
) -> str:
    """Export a Pro Tools routing graph as a deterministic, self-contained interactive HTML document.

    Makes no assumptions about track naming conventions or template structure: all columns,
    convergent branches, filters, send views, and VCA/folder trees are derived purely from
    the session's routing topology.
    """
    payload = build_routing_html_payload(
        session_or_graph,
        title=title,
        include_sends=include_sends,
        include_sidechains=include_sidechains,
        include_vcas=include_vcas,
        include_folders=include_folders,
        include_hardware_outputs=include_hardware_outputs,
        default_view=default_view,
        focus_tracks=focus_tracks,
    )
    meta = payload["meta"]
    resolved_title = str(meta["title"]) if isinstance(meta, dict) else "Pro Tools Session"
    data_json = _encode_json_for_script(payload)
    return _render_html_document(html.escape(resolved_title, quote=True), data_json)
