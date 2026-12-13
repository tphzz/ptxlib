"""Generic Pro Tools ``.ptx`` / ``.ptxt`` routing graph model and Mermaid / GraphML / JSON exporters."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
import json
import xml.etree.ElementTree as ET

from .._core.models import PtxSessionLike, PtxTrack

_GRAPHML_NS = "http://graphml.graphdrawing.org/xmlns"


@dataclass(frozen=True, slots=True)
class PtxRoutingNode:
    """One track or external I/O endpoint in a Pro Tools routing graph."""

    node_id: str
    name: str
    track_index: int | None
    track_type: str
    role: str
    format: str
    channel_count: int
    parent_folder: str | None
    stage_depth: int
    volume_db: float | None
    is_muted: bool
    is_inactive: bool
    is_solo_safe: bool
    color_index: int | None
    color_rgb: str | None
    insert_count: int
    send_count: int


@dataclass(frozen=True, slots=True)
class PtxRoutingEdge:
    """One directed audio, send, sidechain, VCA, or folder edge in a routing graph."""

    source_id: str
    target_id: str
    kind: str
    bus_name: str = ""
    slot: str = ""
    volume_db: float | None = None
    is_pre_fader: bool = False
    is_muted: bool = False
    is_active: bool = True
    plugin_name: str = ""


@dataclass(frozen=True, slots=True)
class PtxRoutingGraph:
    """Resolved Pro Tools session routing graph with stage depths and orphan bus tracking."""

    session_name: str
    sample_rate: int | None
    nodes: tuple[PtxRoutingNode, ...]
    edges: tuple[PtxRoutingEdge, ...]
    orphan_buses: tuple[str, ...]
    stage_order: tuple[int, ...]


def _track_role(trk: PtxTrack) -> str:
    if trk.track_type in ("RoutingFolder", "BasicFolder") or trk.is_folder:
        return "folder"
    if trk.track_type == "Aux":
        return "bus"
    if trk.track_type == "Vca":
        return "vca"
    if trk.track_type == "Master":
        return "master"
    return trk.track_type.lower()


def _format_rgb(rgb: tuple[int, int, int] | None) -> str | None:
    if rgb is None:
        return None
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def _make_track_node(trk: PtxTrack, stage_depth: int) -> PtxRoutingNode:
    return PtxRoutingNode(
        node_id=f"t{trk.index}",
        name=trk.name,
        track_index=trk.index,
        track_type=trk.track_type,
        role=_track_role(trk),
        format=trk.format,
        channel_count=trk.channel_count,
        parent_folder=trk.parent_folder_name,
        stage_depth=stage_depth,
        volume_db=trk.volume_db,
        is_muted=trk.is_muted,
        is_inactive=trk.is_inactive,
        is_solo_safe=trk.is_solo_safe,
        color_index=trk.color_index,
        color_rgb=_format_rgb(trk.color_rgb),
        insert_count=len(trk.inserts),
        send_count=len(trk.sends),
    )


def _make_endpoint_node(node_id: str, name: str, role: str, stage_depth: int) -> PtxRoutingNode:
    return PtxRoutingNode(
        node_id=node_id,
        name=name,
        track_index=None,
        track_type="IO" if role == "io" else "Bus",
        role=role,
        format="",
        channel_count=0,
        parent_folder=None,
        stage_depth=stage_depth,
        volume_db=None,
        is_muted=False,
        is_inactive=False,
        is_solo_safe=False,
        color_index=None,
        color_rgb=None,
        insert_count=0,
        send_count=0,
    )


def _index_session_consumers(
    session: PtxSessionLike,
) -> tuple[dict[str, list[str]], dict[str, list[tuple[str, str, str]]]]:
    bus_inputs: dict[str, list[str]] = defaultdict(list)
    sc_inputs: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for trk in session.tracks:
        nid = f"t{trk.index}"
        if trk.input_path and trk.input_path.name and trk.input_path.kind != "input":
            bus_inputs[trk.input_path.name.lower()].append(nid)
        for ins in trk.inserts:
            if ins.sidechain and ins.sidechain.name:
                sc_inputs[ins.sidechain.name.lower()].append((nid, ins.slot, ins.plugin_name or ins.fourcc))
    return bus_inputs, sc_inputs


@dataclass(slots=True)
class _AudioGraphCtx:
    bus_inputs: dict[str, list[str]]
    sc_inputs: dict[str, list[tuple[str, str, str]]]
    internal_buses: set[str]
    include_sidechains: bool
    include_hardware_outputs: bool
    edges: list[PtxRoutingEdge]
    endpoints: dict[str, tuple[str, str, str]]
    orphans: set[str]

    def ensure_endpoint(self, name: str, role: str) -> str:
        key = f"{role}:{name.lower()}"
        if key not in self.endpoints:
            self.endpoints[key] = (f"{role}_{len(self.endpoints)}", name, role)
        return self.endpoints[key][0]


def _append_send_edges(trk: PtxTrack, ctx: _AudioGraphCtx) -> None:
    src = f"t{trk.index}"
    for sd in trk.sends:
        if not sd.destination or not sd.destination.name:
            continue
        bname = sd.destination.name
        key_lc = bname.lower()
        if sd.destination.kind == "output":
            if ctx.include_hardware_outputs:
                ctx.edges.append(PtxRoutingEdge(
                    src, ctx.ensure_endpoint(bname, "io"), "send", bus_name=bname, slot=sd.slot,
                    volume_db=sd.volume_db, is_pre_fader=sd.is_pre_fader,
                    is_muted=sd.is_muted, is_active=sd.is_active,
                ))
            continue
        matched = False
        for dst in ctx.bus_inputs.get(key_lc, ()):
            if dst != src:
                matched = True
                ctx.edges.append(PtxRoutingEdge(
                    src, dst, "send", bus_name=bname, slot=sd.slot,
                    volume_db=sd.volume_db, is_pre_fader=sd.is_pre_fader,
                    is_muted=sd.is_muted, is_active=sd.is_active,
                ))
        sc_targets = ctx.sc_inputs.get(key_lc, ())
        if sc_targets:
            matched = True
            if ctx.include_sidechains:
                for dst, ins_slot, plug in sc_targets:
                    ctx.edges.append(PtxRoutingEdge(
                        src, dst, "sidechain", bus_name=bname, slot=f"{sd.slot}->{ins_slot}",
                        volume_db=sd.volume_db, is_pre_fader=sd.is_pre_fader,
                        is_muted=sd.is_muted, is_active=sd.is_active, plugin_name=plug,
                    ))
        if not matched:
            if key_lc in ctx.internal_buses:
                ctx.orphans.add(bname)
                ctx.edges.append(PtxRoutingEdge(
                    src, ctx.ensure_endpoint(bname, "bus"), "send", bus_name=bname, slot=sd.slot,
                    volume_db=sd.volume_db, is_pre_fader=sd.is_pre_fader,
                    is_muted=sd.is_muted, is_active=sd.is_active,
                ))
            elif ctx.include_hardware_outputs:
                ctx.edges.append(PtxRoutingEdge(
                    src, ctx.ensure_endpoint(bname, "io"), "send", bus_name=bname, slot=sd.slot,
                    volume_db=sd.volume_db, is_pre_fader=sd.is_pre_fader,
                    is_muted=sd.is_muted, is_active=sd.is_active,
                ))


def _collect_audio_edges(
    session: PtxSessionLike,
    bus_inputs: dict[str, list[str]],
    sc_inputs: dict[str, list[tuple[str, str, str]]],
    *,
    include_sends: bool,
    include_sidechains: bool,
    include_hardware_outputs: bool,
) -> tuple[list[PtxRoutingEdge], dict[str, tuple[str, str, str]], list[str]]:
    ctx = _AudioGraphCtx(
        bus_inputs=bus_inputs,
        sc_inputs=sc_inputs,
        internal_buses={
            sp.name.lower() for sp in session.signal_paths if sp.kind == "bus" and not sp.mapped_to_output
        },
        include_sidechains=include_sidechains,
        include_hardware_outputs=include_hardware_outputs,
        edges=[],
        endpoints={},
        orphans=set(),
    )
    for trk in session.tracks:
        src = f"t{trk.index}"
        out_pairs = [(trk.main_output, "main_output")] + [(o, "additional_output") for o in trk.additional_outputs]
        for ref, kind in out_pairs:
            if not ref or not ref.name:
                continue
            key_lc = ref.name.lower()
            matched = False
            if ref.kind != "output":
                for dst in ctx.bus_inputs.get(key_lc, ()):
                    if dst != src:
                        matched = True
                        ctx.edges.append(PtxRoutingEdge(src, dst, kind, bus_name=ref.name))
                sc_targets = ctx.sc_inputs.get(key_lc, ())
                if sc_targets:
                    matched = True
                    if ctx.include_sidechains:
                        for dst, ins_slot, plug in sc_targets:
                            ctx.edges.append(PtxRoutingEdge(
                                src, dst, "sidechain", bus_name=ref.name, slot=f"out->{ins_slot}", plugin_name=plug,
                            ))
            if not matched:
                if ref.kind != "output" and key_lc in ctx.internal_buses:
                    ctx.orphans.add(ref.name)
                    ctx.edges.append(PtxRoutingEdge(src, ctx.ensure_endpoint(ref.name, "bus"), kind, bus_name=ref.name))
                elif ctx.include_hardware_outputs:
                    ctx.edges.append(PtxRoutingEdge(src, ctx.ensure_endpoint(ref.name, "io"), kind, bus_name=ref.name))
        if include_sends:
            _append_send_edges(trk, ctx)
    return ctx.edges, ctx.endpoints, sorted(ctx.orphans)


def _collect_control_edges(
    session: PtxSessionLike,
    *,
    include_vcas: bool,
    include_folders: bool,
) -> list[PtxRoutingEdge]:
    edges: list[PtxRoutingEdge] = []
    by_name = {t.name.lower(): f"t{t.index}" for t in session.tracks}
    if include_vcas:
        seen_vca: set[tuple[str, str]] = set()
        for grp in session.groups:
            if not grp.vca_track_name:
                continue
            vca_id = by_name.get(grp.vca_track_name.lower())
            if vca_id is None:
                continue
            for m_idx in grp.member_indices:
                dst = f"t{m_idx}"
                if dst != vca_id and (vca_id, dst) not in seen_vca:
                    seen_vca.add((vca_id, dst))
                    edges.append(PtxRoutingEdge(vca_id, dst, "vca_control", bus_name=grp.name))
    if include_folders:
        for trk in session.tracks:
            if trk.parent_folder_name:
                p_id = by_name.get(trk.parent_folder_name.lower())
                if p_id is not None:
                    edges.append(PtxRoutingEdge(f"t{trk.index}", p_id, "folder_member"))
    return edges


def _tarjan_sccs_iterative(nodes: Sequence[str], adj: dict[str, list[str]]) -> list[list[str]]:
    """Compute strongly connected components in reverse topological order in O(V + E)."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    sccs: list[list[str]] = []
    for root in nodes:
        if root in indices:
            continue
        call_stack: list[tuple[str, int]] = [(root, 0)]
        indices[root] = lowlink[root] = index_counter
        index_counter += 1
        tarjan_stack.append(root)
        on_stack.add(root)
        while call_stack:
            v, ni = call_stack[-1]
            nbrs = adj.get(v, ())
            if ni < len(nbrs):
                call_stack[-1] = (v, ni + 1)
                w = nbrs[ni]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    tarjan_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack and indices[w] < lowlink[v]:
                    lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = tarjan_stack.pop()
                        on_stack.discard(w)
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(comp)
    return sccs


def _compute_stage_depths(
    tracks: Sequence[PtxTrack],
    edges: Sequence[PtxRoutingEdge],
) -> dict[str, int]:
    depths: dict[str, int] = {f"t{t.index}": (-1 if t.track_type == "Vca" else 0) for t in tracks}
    active = [nid for nid, d in depths.items() if d >= 0]
    active_set = set(active)
    adj: dict[str, list[str]] = {nid: [] for nid in active}
    self_loops: set[str] = set()
    for e in edges:
        if e.kind in ("main_output", "additional_output", "send") and e.source_id in active_set and e.target_id in active_set:
            if e.source_id == e.target_id:
                self_loops.add(e.source_id)
            else:
                adj[e.source_id].append(e.target_id)
    cap = max(1, len(tracks))
    sccs = _tarjan_sccs_iterative(active, adj)
    comp_id: dict[str, int] = {nid: ci for ci, comp in enumerate(sccs) for nid in comp}
    comp_depth: list[int] = [cap if (len(comp) > 1 or comp[0] in self_loops) else 0 for comp in sccs]
    for ci in range(len(sccs) - 1, -1, -1):
        base = comp_depth[ci]
        for u in sccs[ci]:
            for v in adj[u]:
                cj = comp_id[v]
                if cj != ci:
                    cand = min(cap, base + 1)
                    if cand > comp_depth[cj]:
                        comp_depth[cj] = cand
    for ci, comp in enumerate(sccs):
        d = comp_depth[ci]
        for nid in comp:
            depths[nid] = d
    return depths


def build_routing_graph(
    session: PtxSessionLike,
    *,
    include_sends: bool = True,
    include_sidechains: bool = True,
    include_vcas: bool = False,
    include_folders: bool = False,
    include_hardware_outputs: bool = True,
) -> PtxRoutingGraph:
    """Build a resolved, cycle-safe routing graph from a parsed :class:`PtxSession`."""
    bus_inputs, sc_inputs = _index_session_consumers(session)
    audio_edges, endpoints, orphans = _collect_audio_edges(
        session, bus_inputs, sc_inputs,
        include_sends=include_sends,
        include_sidechains=include_sidechains,
        include_hardware_outputs=include_hardware_outputs,
    )
    ctrl_edges = _collect_control_edges(session, include_vcas=include_vcas, include_folders=include_folders)
    all_edges = audio_edges + ctrl_edges
    depths = _compute_stage_depths(session.tracks, audio_edges)
    max_stage = max((d for d in depths.values() if d >= 0), default=0)

    nodes: list[PtxRoutingNode] = []
    for trk in session.tracks:
        if trk.track_type == "Vca" and not include_vcas:
            continue
        nodes.append(_make_track_node(trk, depths[f"t{trk.index}"]))
    for nid, name, role in endpoints.values():
        nodes.append(_make_endpoint_node(nid, name, role, max_stage + 1))

    valid_ids = {n.node_id for n in nodes}
    kept_edges = tuple(e for e in all_edges if e.source_id in valid_ids and e.target_id in valid_ids)
    stages = tuple(sorted({n.stage_depth for n in nodes}))
    sess_name = session.info.file_path or session.info.saved_session_path or "session"
    return PtxRoutingGraph(
        session_name=sess_name,
        sample_rate=session.info.sample_rate,
        nodes=tuple(nodes),
        edges=kept_edges,
        orphan_buses=tuple(orphans),
        stage_order=stages,
    )


def filter_graph_focus(graph: PtxRoutingGraph, focus_tracks: Sequence[str]) -> PtxRoutingGraph:
    needles = {f.strip().lower() for f in focus_tracks if f.strip()}
    seeds = {n.node_id for n in graph.nodes if n.name.lower() in needles}
    if not seeds:
        return graph
    fwd: dict[str, set[str]] = defaultdict(set)
    rev: dict[str, set[str]] = defaultdict(set)
    for e in graph.edges:
        fwd[e.source_id].add(e.target_id)
        rev[e.target_id].add(e.source_id)
    keep: set[str] = set(seeds)
    for adj in (fwd, rev):
        stack = list(seeds)
        seen = set(seeds)
        while stack:
            cur = stack.pop()
            for nxt in adj.get(cur, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    keep.add(nxt)
                    stack.append(nxt)
    nodes = tuple(n for n in graph.nodes if n.node_id in keep)
    edges = tuple(e for e in graph.edges if e.source_id in keep and e.target_id in keep)
    stages = tuple(sorted({n.stage_depth for n in nodes}))
    return PtxRoutingGraph(
        graph.session_name, graph.sample_rate, nodes, edges, graph.orphan_buses, stages,
    )


def _mermaid_escape(text: str) -> str:
    return text.replace("\\", "/").replace("|", "/").replace('"', "'").replace("\r", " ").replace("\n", " ")


def _mermaid_node_label(node: PtxRoutingNode) -> str:
    parts = [node.name]
    if node.role in ("io", "bus") and node.track_index is None:
        parts.append(f"({node.track_type})")
    else:
        meta = node.track_type
        if node.format and node.format != "None":
            meta += f" {node.format}"
        if node.volume_db is not None and abs(node.volume_db) >= 0.05:
            vol_s = "-inf" if node.volume_db <= -140.0 else f"{node.volume_db:+.1f} dB"
            meta += f", {vol_s}"
        parts.append(f"[{meta}]")
    return _mermaid_escape(" ".join(parts))


def _mermaid_edge_line(edge: PtxRoutingEdge, *, show_bus_labels: bool) -> str:
    if edge.kind == "send":
        vol = ""
        if edge.volume_db is not None:
            vol = " -inf" if edge.volume_db <= -140.0 else f" {edge.volume_db:+.1f} dB"
        lbl = _mermaid_escape(f"{edge.slot}: {edge.bus_name}{vol}")
        return f'  {edge.source_id} -.->|"{lbl}"| {edge.target_id}'
    if edge.kind == "sidechain":
        lbl = _mermaid_escape(f"SC {edge.bus_name} ({edge.plugin_name} {edge.slot})")
        return f'  {edge.source_id} ==>|"{lbl}"| {edge.target_id}'
    if edge.kind == "vca_control":
        return f"  {edge.source_id} -.- {edge.target_id}"
    if edge.kind == "folder_member":
        return f"  {edge.source_id} --- {edge.target_id}"
    if show_bus_labels and edge.bus_name:
        lbl = _mermaid_escape(edge.bus_name)
        return f'  {edge.source_id} -->|"{lbl}"| {edge.target_id}'
    return f"  {edge.source_id} --> {edge.target_id}"


def export_routing_mermaid(
    session_or_graph: PtxSessionLike | PtxRoutingGraph,
    *,
    direction: str = "LR",
    group_by_stage: bool = True,
    include_sends: bool = True,
    include_sidechains: bool = True,
    include_vcas: bool = False,
    include_folders: bool = False,
    show_bus_labels: bool = False,
    focus_tracks: Sequence[str] | None = None,
) -> str:
    """Export a Pro Tools routing graph as a valid Mermaid ``flowchart`` diagram."""
    graph = (
        session_or_graph
        if isinstance(session_or_graph, PtxRoutingGraph)
        else build_routing_graph(
            session_or_graph,
            include_sends=include_sends,
            include_sidechains=include_sidechains,
            include_vcas=include_vcas,
            include_folders=include_folders,
        )
    )
    if focus_tracks:
        graph = filter_graph_focus(graph, focus_tracks)
    dir_norm = direction if direction in ("LR", "RL", "TB", "TD", "BT") else "LR"
    lines: list[str] = [f"flowchart {dir_norm}"]
    max_track_stage = max((n.stage_depth for n in graph.nodes if n.track_index is not None), default=0)

    if group_by_stage:
        by_stage: dict[int, list[PtxRoutingNode]] = defaultdict(list)
        for node in graph.nodes:
            by_stage[node.stage_depth].append(node)
        for stage in graph.stage_order:
            if stage == -1:
                sg_id, title = "stage_vca", "VCAs"
            elif stage > max_track_stage:
                sg_id, title = "stage_out", "Outputs & Unreceived Buses"
            else:
                sg_id, title = f"stage_{stage}", f"Stage {stage}"
            lines.append(f'  subgraph {sg_id}["{title}"]')
            for node in by_stage[stage]:
                lines.append(f'    {node.node_id}["{_mermaid_node_label(node)}"]')
            lines.append("  end")
    else:
        for node in graph.nodes:
            lines.append(f'  {node.node_id}["{_mermaid_node_label(node)}"]')

    for edge in graph.edges:
        lines.append(_mermaid_edge_line(edge, show_bus_labels=show_bus_labels))
    return "\n".join(lines) + "\n"


_GRAPHML_NODE_KEYS: tuple[tuple[str, str, str], ...] = (
    ("n_name", "name", "string"),
    ("n_type", "track_type", "string"),
    ("n_role", "role", "string"),
    ("n_fmt", "format", "string"),
    ("n_ch", "channel_count", "int"),
    ("n_stage", "stage_depth", "int"),
    ("n_parent", "parent_folder", "string"),
    ("n_vol", "volume_db", "double"),
    ("n_mute", "is_muted", "boolean"),
    ("n_inact", "is_inactive", "boolean"),
    ("n_ss", "is_solo_safe", "boolean"),
    ("n_rgb", "color_rgb", "string"),
    ("n_ins", "insert_count", "int"),
    ("n_snd", "send_count", "int"),
)

_GRAPHML_EDGE_KEYS: tuple[tuple[str, str, str], ...] = (
    ("e_kind", "kind", "string"),
    ("e_bus", "bus_name", "string"),
    ("e_slot", "slot", "string"),
    ("e_vol", "volume_db", "double"),
    ("e_pre", "is_pre_fader", "boolean"),
    ("e_mute", "is_muted", "boolean"),
    ("e_act", "is_active", "boolean"),
    ("e_plug", "plugin_name", "string"),
)


def _add_data(parent: ET.Element, key: str, value: object) -> None:
    if value is None:
        return
    el = ET.SubElement(parent, "data", {"key": key})
    el.text = "true" if value is True else ("false" if value is False else str(value))


def _node_graphml_pairs(node: PtxRoutingNode) -> tuple[tuple[str, object], ...]:
    return (
        ("n_name", node.name),
        ("n_type", node.track_type),
        ("n_role", node.role),
        ("n_fmt", node.format),
        ("n_ch", node.channel_count),
        ("n_stage", node.stage_depth),
        ("n_parent", node.parent_folder),
        ("n_vol", node.volume_db),
        ("n_mute", node.is_muted),
        ("n_inact", node.is_inactive),
        ("n_ss", node.is_solo_safe),
        ("n_rgb", node.color_rgb),
        ("n_ins", node.insert_count),
        ("n_snd", node.send_count),
    )


def _edge_graphml_pairs(edge: PtxRoutingEdge) -> tuple[tuple[str, object], ...]:
    return (
        ("e_kind", edge.kind),
        ("e_bus", edge.bus_name),
        ("e_slot", edge.slot),
        ("e_vol", edge.volume_db),
        ("e_pre", edge.is_pre_fader),
        ("e_mute", edge.is_muted),
        ("e_act", edge.is_active),
        ("e_plug", edge.plugin_name),
    )


def export_routing_graphml(
    session_or_graph: PtxSessionLike | PtxRoutingGraph,
    *,
    include_sends: bool = True,
    include_sidechains: bool = True,
    include_vcas: bool = True,
    include_folders: bool = False,
) -> str:
    """Export a Pro Tools routing graph as standards-compliant GraphML XML."""
    graph = (
        session_or_graph
        if isinstance(session_or_graph, PtxRoutingGraph)
        else build_routing_graph(
            session_or_graph,
            include_sends=include_sends,
            include_sidechains=include_sidechains,
            include_vcas=include_vcas,
            include_folders=include_folders,
        )
    )
    root = ET.Element("graphml", {"xmlns": _GRAPHML_NS})
    for kid, attr, typ in _GRAPHML_NODE_KEYS:
        ET.SubElement(root, "key", {"id": kid, "for": "node", "attr.name": attr, "attr.type": typ})
    for kid, attr, typ in _GRAPHML_EDGE_KEYS:
        ET.SubElement(root, "key", {"id": kid, "for": "edge", "attr.name": attr, "attr.type": typ})
    g_el = ET.SubElement(root, "graph", {"id": "ptx_routing", "edgedefault": "directed"})
    for node in graph.nodes:
        n_el = ET.SubElement(g_el, "node", {"id": node.node_id})
        for kid, val in _node_graphml_pairs(node):
            _add_data(n_el, kid, val)
    for idx, edge in enumerate(graph.edges):
        e_el = ET.SubElement(g_el, "edge", {"id": f"e{idx}", "source": edge.source_id, "target": edge.target_id})
        for kid, val in _edge_graphml_pairs(edge):
            _add_data(e_el, kid, val)
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def export_routing_json(
    session_or_graph: PtxSessionLike | PtxRoutingGraph,
    *,
    include_sends: bool = True,
    include_sidechains: bool = True,
    include_vcas: bool = True,
    include_folders: bool = False,
    indent: int = 2,
) -> str:
    """Export a Pro Tools routing graph as deterministic JSON."""
    graph = (
        session_or_graph
        if isinstance(session_or_graph, PtxRoutingGraph)
        else build_routing_graph(
            session_or_graph,
            include_sends=include_sends,
            include_sidechains=include_sidechains,
            include_vcas=include_vcas,
            include_folders=include_folders,
        )
    )
    payload = {
        "session_name": graph.session_name,
        "sample_rate": graph.sample_rate,
        "node_count": len(graph.nodes),
        "edge_count": len(graph.edges),
        "orphan_buses": list(graph.orphan_buses),
        "stage_order": list(graph.stage_order),
        "nodes": [asdict(n) for n in graph.nodes],
        "edges": [asdict(e) for e in graph.edges],
    }
    return json.dumps(payload, indent=indent) + "\n"
