"""Self-contained offline HTML/CSS/JS template for interactive Pro Tools routing graphs (L1).

Contains zero external network dependencies, zero hardcoded template/naming assumptions,
and automatic topology-driven layout for Main Signal Flow, Sends & Sidechains, and
VCA / Folder Hierarchy views.
"""

from __future__ import annotations

_ROUTING_HTML_CSS = """\
:root {
  --bg: #f8fafc;
  --content: #f1f5f9;
  --card: #ffffff;
  --border: #cbd5e1;
  --fg: #0f172a;
  --muted: #475569;
  --primary: #2563eb;
  --primary-fg: #ffffff;
  --success: #16a34a;
  --warning: #d97706;
  --danger: #dc2626;
  --c-up: #0284c7;
  --c-down: #16a34a;
  --c-send: #d97706;
  --c-vca: #7c3aed;
  --c-sc: #e11d48;
  --shadow: 0 4px 14px rgba(15, 23, 42, 0.12);
}
[data-theme="dark"] {
  --bg: #0b1120;
  --content: #111827;
  --card: #1e293b;
  --border: #334155;
  --fg: #f1f5f9;
  --muted: #94a3b8;
  --primary: #3b82f6;
  --primary-fg: #ffffff;
  --success: #22c55e;
  --warning: #f59e0b;
  --danger: #ef4444;
  --c-up: #38bdf8;
  --c-down: #4ade80;
  --c-send: #fbbf24;
  --c-vca: #a78bfa;
  --c-sc: #fb7185;
  --shadow: 0 6px 20px rgba(0, 0, 0, 0.45);
}
* { box-sizing: border-box; }
html, body {
  height: 100%;
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--fg);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  font-size: 13px;
  line-height: 1.4;
}
body { display: flex; flex-direction: column; overflow: hidden; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
.hidden { display: none !important; }
header.topbar {
  flex: 0 0 auto;
  background: var(--card);
  border-bottom: 1px solid var(--border);
  padding: 8px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.row-left, .row-right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.brand-dot {
  width: 10px;
  height: 10px;
  border-radius: 999px;
  background: var(--primary);
  flex: 0 0 auto;
}
h1.title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 42vw;
}
.pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--content);
  border: 1px solid var(--border);
  color: var(--muted);
  font-size: 12px;
}
button.btn, select.ctrl, input.ctrl {
  font: inherit;
  font-size: 12px;
  color: var(--fg);
  background: var(--content);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 4px 9px;
  cursor: pointer;
}
input.ctrl { background: var(--bg); cursor: text; width: 210px; }
select.ctrl { background: var(--bg); }
button.btn:hover, select.ctrl:hover, input.ctrl:focus {
  border-color: var(--primary);
  outline: none;
}
button.btn.active {
  background: var(--primary);
  color: var(--primary-fg);
  border-color: var(--primary);
}
label.chk {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 8px;
  border-radius: 6px;
  background: var(--content);
  border: 1px solid var(--border);
  font-size: 12px;
  cursor: pointer;
  user-select: none;
}
label.chk input { accent-color: var(--primary); margin: 0; }
.search-wrap { position: relative; }
.search-drop {
  position: absolute;
  left: 0;
  top: calc(100% + 4px);
  width: 280px;
  max-height: 260px;
  overflow-y: auto;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 8px;
  box-shadow: var(--shadow);
  z-index: 40;
}
.search-item {
  width: 100%;
  border: 0;
  border-bottom: 1px solid var(--border);
  background: transparent;
  color: var(--fg);
  padding: 6px 10px;
  text-align: left;
  font-size: 12px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  cursor: pointer;
}
.search-item:last-child { border-bottom: 0; }
.search-item:hover { background: var(--content); }
.workspace {
  flex: 1 1 auto;
  display: flex;
  min-height: 0;
  position: relative;
  overflow: hidden;
}
main#viewport {
  flex: 1 1 auto;
  position: relative;
  overflow: hidden;
  background: var(--bg);
  cursor: grab;
}
main#viewport.grabbing { cursor: grabbing; }
svg#graphSvg {
  width: 100%;
  height: 100%;
  display: block;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}
svg text { user-select: none; }
.node-group { cursor: pointer; transition: opacity 0.14s ease; }
.edge-path { fill: none; transition: opacity 0.14s ease, stroke-width 0.14s ease; pointer-events: stroke; }
.dimmed { opacity: 0.13 !important; }
.edge-dimmed { opacity: 0.06 !important; }
.node-card-bg { fill: var(--card); stroke: var(--border); stroke-width: 1.25; }
.node-group:hover .node-card-bg,
.node-selected .node-card-bg { stroke: var(--primary); stroke-width: 2.25; }
.lane-bg { fill: var(--content); stroke: var(--border); stroke-width: 1; stroke-dasharray: 4 4; opacity: 0.6; }
.col-header { fill: var(--muted); font-size: 12px; font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase; }
.lane-label { fill: var(--muted); font-size: 12px; font-weight: 600; letter-spacing: 0.03em; }
.node-title { fill: var(--fg); font-size: 12px; font-weight: 600; }
.node-sub { fill: var(--muted); font-size: 12px; }
.edge-main { stroke: var(--muted); stroke-width: 1.5; opacity: 0.55; }
.edge-add { stroke: var(--muted); stroke-width: 1.35; stroke-dasharray: 7 3; opacity: 0.5; }
.edge-send { stroke: var(--c-send); stroke-width: 1.3; stroke-dasharray: 5 4; opacity: 0.55; }
.edge-send-hot { stroke: var(--c-send); stroke-width: 2; stroke-dasharray: 6 3; opacity: 0.85; }
.edge-sc { stroke: var(--c-sc); stroke-width: 1.6; stroke-dasharray: 2 3; opacity: 0.8; }
.edge-vca { stroke: var(--c-vca); stroke-width: 1.7; opacity: 0.72; }
.edge-folder { stroke: var(--muted); stroke-width: 1.25; stroke-dasharray: 4 4; opacity: 0.45; }
.edge-up { stroke: var(--c-up) !important; stroke-width: 2.5 !important; opacity: 0.96 !important; }
.edge-down { stroke: var(--c-down) !important; stroke-width: 2.5 !important; opacity: 0.96 !important; }
.edge-hi-send { stroke: var(--c-send) !important; stroke-width: 2.3 !important; opacity: 0.96 !important; }
.edge-hi-sc { stroke: var(--c-sc) !important; stroke-width: 2.5 !important; opacity: 1 !important; }
.edge-hi-vca { stroke: var(--c-vca) !important; stroke-width: 2.5 !important; opacity: 1 !important; }
.legend {
  position: absolute;
  left: 12px;
  bottom: 12px;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 6px 10px;
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  font-size: 12px;
  color: var(--fg);
  box-shadow: var(--shadow);
  pointer-events: none;
}
.leg-item { display: inline-flex; align-items: center; gap: 5px; }
.leg-line { width: 16px; height: 0; border-top: 2px solid var(--muted); display: inline-block; }
.tooltip {
  position: absolute;
  z-index: 30;
  pointer-events: none;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 7px 10px;
  box-shadow: var(--shadow);
  font-size: 12px;
  max-width: 260px;
}
.empty-banner {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  pointer-events: none;
  color: var(--muted);
  font-size: 14px;
}
aside#inspector {
  flex: 0 0 310px;
  width: 310px;
  background: var(--card);
  border-left: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.insp-head {
  padding: 10px 12px;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--muted);
}
.insp-body {
  flex: 1 1 auto;
  overflow-y: auto;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 14px;
  font-size: 12px;
}
.sec-lbl {
  font-size: 12px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
  margin-bottom: 5px;
}
.stat-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
.stat-box {
  background: var(--content);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 6px 8px;
}
.stat-val { font-size: 14px; font-weight: 600; color: var(--fg); }
.list-box {
  background: var(--content);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 4px 8px;
}
.list-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 4px 0;
  border-bottom: 1px solid var(--border);
}
.list-row:last-child { border-bottom: 0; }
.swatch { width: 10px; height: 10px; border-radius: 2px; flex: 0 0 auto; display: inline-block; }
.status-dot { width: 8px; height: 8px; border-radius: 999px; flex: 0 0 auto; display: inline-block; }
.badge-wrap { display: flex; flex-wrap: wrap; gap: 5px; }
.badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 7px;
  border-radius: 5px;
  background: var(--content);
  border: 1px solid var(--border);
  font-size: 12px;
  color: var(--fg);
}
button.jump-btn { cursor: pointer; }
button.jump-btn:hover { border-color: var(--primary); }
.trunc { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
@media (max-width: 900px) {
  aside#inspector {
    position: fixed;
    top: 0;
    right: 0;
    bottom: 0;
    z-index: 50;
    box-shadow: var(--shadow);
  }
  aside#inspector.mobile-closed { display: none; }
  h1.title { max-width: 60vw; }
}
@media (min-width: 901px) {
  #btnCloseInspector { display: none; }
}
"""

_ROUTING_HTML_BODY = """\
<header class="topbar">
  <div class="row">
    <div class="row-left">
      <span class="brand-dot"></span>
      <h1 id="sessionTitle" class="title">__TITLE__</h1>
      <span id="metaPill" class="pill mono"></span>
    </div>
    <div class="row-right" role="tablist">
      <button data-view="main" class="btn view-tab">Signal Flow</button>
      <button data-view="sends" class="btn view-tab">Sends &amp; Sidechains</button>
      <button data-view="vca" class="btn view-tab">VCA &amp; Folders</button>
      <button id="btnTheme" class="btn" title="Toggle light/dark theme">Theme</button>
    </div>
  </div>
  <div class="row">
    <div class="row-left">
      <div class="search-wrap">
        <input id="searchInput" class="ctrl" type="text" placeholder="Search track, bus, or plugin..." />
        <div id="searchDropdown" class="search-drop hidden"></div>
      </div>
      <div id="mainToggles" class="row-left">
        <label class="chk"><input id="chkSends" type="checkbox" /><span>All Sends</span></label>
        <label class="chk"><input id="chkSC" type="checkbox" checked /><span>Sidechains</span></label>
        <select id="branchFilter" class="ctrl hidden"></select>
      </div>
      <div id="sendsToggles" class="row-left hidden">
        <button data-sfilter="all" class="btn sfilter-btn">All</button>
        <button data-sfilter="active" class="btn sfilter-btn">Active (&gt; &minus;60 dB)</button>
        <button data-sfilter="pre" class="btn sfilter-btn">Pre-Fader</button>
        <button data-sfilter="sc" class="btn sfilter-btn">Sidechains</button>
        <button data-sfilter="inactive" class="btn sfilter-btn">Muted / &minus;&infin; dB</button>
      </div>
    </div>
    <div class="row-right">
      <button id="btnZoomOut" class="btn" title="Zoom out">&minus;</button>
      <span id="zoomLabel" class="mono" style="width:44px;text-align:center;color:var(--muted);">100%</span>
      <button id="btnZoomIn" class="btn" title="Zoom in">+</button>
      <button id="btnFit" class="btn" title="Fit to view">Fit</button>
      <button id="btnExportSvg" class="btn" title="Download current view as SVG">SVG &darr;</button>
    </div>
  </div>
</header>
<div class="workspace">
  <main id="viewport">
    <svg id="graphSvg" xmlns="http://www.w3.org/2000/svg">
      <defs>
        <marker id="arr-main" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--muted)" />
        </marker>
        <marker id="arr-up" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--c-up)" />
        </marker>
        <marker id="arr-down" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--c-down)" />
        </marker>
        <marker id="arr-send" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--c-send)" />
        </marker>
        <marker id="arr-sc" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--c-sc)" />
        </marker>
        <marker id="arr-vca" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="var(--c-vca)" />
        </marker>
      </defs>
      <g id="panZoomGroup">
        <g id="layerLanes"></g>
        <g id="layerEdges"></g>
        <g id="layerNodes"></g>
      </g>
    </svg>
    <div id="emptyBanner" class="empty-banner hidden"></div>
    <div id="legend" class="legend">
      <span class="leg-item"><span class="leg-line"></span>Main Audio</span>
      <span class="leg-item"><span class="leg-line" style="border-color:var(--c-up);"></span>Upstream</span>
      <span class="leg-item"><span class="leg-line" style="border-color:var(--c-down);"></span>Downstream</span>
      <span class="leg-item"><span class="leg-line" style="border-color:var(--c-send);border-top-style:dashed;"></span>Send</span>
      <span class="leg-item"><span class="leg-line" style="border-color:var(--c-sc);border-top-style:dotted;"></span>Sidechain</span>
      <span class="leg-item"><span class="leg-line" style="border-color:var(--c-vca);"></span>VCA</span>
    </div>
    <div id="tooltip" class="tooltip hidden"></div>
  </main>
  <aside id="inspector" class="mobile-closed">
    <div class="insp-head">
      <span>Inspector</span>
      <button id="btnCloseInspector" class="btn">Close</button>
    </div>
    <div id="inspectorBody" class="insp-body"></div>
  </aside>
</div>
"""

_ROUTING_HTML_JS = r"""
(() => {
  const DATA = JSON.parse(document.getElementById('ptx-graph-data').textContent);
  const nodeMap = new Map(DATA.nodes.map(n => [n.id, n]));
  const cmpNodes = (a, b) => {
    if (!a && !b) return 0;
    if (!a) return 1;
    if (!b) return -1;
    const ai = a.i !== undefined ? a.i : 1e9;
    const bi = b.i !== undefined ? b.i : 1e9;
    if (ai !== bi) return ai - bi;
    return a.id < b.id ? -1 : (a.id > b.id ? 1 : 0);
  };
  const safeColor = c => (/^#[0-9a-fA-F]{6}$/.test(c || '') ? c : '#64748b');
  const esc = s => String(s ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[ch]));
  const fmtDb = v => (v === undefined || v === null) ? '0.0 dB' : (v <= -140 ? '−∞ dB' : `${v.toFixed(1)} dB`);

  // Theme initialization (offline-safe, respects OS preference)
  const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
  document.documentElement.setAttribute('data-theme', prefersDark ? 'dark' : 'light');

  let currentView = DATA.meta.default_view || 'main';
  let sendsFilter = 'all';
  let branchFilter = 'all';
  let showAllSends = false;
  let showSC = true;
  let selectedId = null;
  let hoveredId = null;

  let scale = 1, tx = 20, ty = 20;
  let dragging = false, dragMoved = false, dragStartX = 0, dragStartY = 0, dragOrigTx = 0, dragOrigTy = 0;
  let currentBounds = { w: 1200, h: 800 };
  let renderedNodes = new Map();
  let renderedEdges = [];
  let currentBranchMap = new Map();

  const svg = document.getElementById('graphSvg');
  const panZoomGroup = document.getElementById('panZoomGroup');
  const layerLanes = document.getElementById('layerLanes');
  const layerEdges = document.getElementById('layerEdges');
  const layerNodes = document.getElementById('layerNodes');
  const viewport = document.getElementById('viewport');
  const tooltip = document.getElementById('tooltip');
  const emptyBanner = document.getElementById('emptyBanner');
  const inspector = document.getElementById('inspector');
  const inspectorBody = document.getElementById('inspectorBody');
  const branchSelect = document.getElementById('branchFilter');

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const elSvg = (tag, attrs = {}) => {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
    return el;
  };

  // Populate header metadata pill dynamically
  const metaParts = [];
  if (DATA.meta.sr) metaParts.push(`${(DATA.meta.sr / 1000).toFixed(DATA.meta.sr % 1000 ? 1 : 0)} kHz`);
  if (DATA.meta.bd) metaParts.push(`${DATA.meta.bd}-bit`);
  metaParts.push(`${DATA.meta.tracks} tracks`);
  document.getElementById('metaPill').textContent = metaParts.join(' · ');

  function applyTransform() {
    panZoomGroup.setAttribute('transform', `translate(${tx.toFixed(1)},${ty.toFixed(1)}) scale(${scale.toFixed(4)})`);
    document.getElementById('zoomLabel').textContent = `${Math.round(scale * 100)}%`;
  }

  function fitToView() {
    const rect = viewport.getBoundingClientRect();
    if (!rect.width || !rect.height || !currentBounds.w || !currentBounds.h) return;
    const pad = 28;
    const sx = (rect.width - pad * 2) / currentBounds.w;
    const sy = (rect.height - pad * 2) / currentBounds.h;
    scale = Math.max(0.18, Math.min(1.15, Math.min(sx, sy)));
    tx = (rect.width - currentBounds.w * scale) / 2;
    ty = Math.max(pad, (rect.height - currentBounds.h * scale) / 2);
    applyTransform();
  }

  function focusNode(id) {
    const rn = renderedNodes.get(id);
    if (!rn) return;
    const rect = viewport.getBoundingClientRect();
    scale = Math.max(scale, 0.85);
    tx = rect.width / 2 - (rn.x + rn.w / 2) * scale;
    ty = rect.height / 2 - (rn.y + rn.h / 2) * scale;
    applyTransform();
  }

  // Generic cycle-safe sink-aligned column assignment on primary audio edges
  function computeAudioColumns(audioNodes, primaryEdges) {
    const nodeIds = new Set(audioNodes.map(n => n.id));
    const fwd = new Map(), rev = new Map();
    const seenPairs = new Set();
    for (const id of nodeIds) { fwd.set(id, []); rev.set(id, []); }
    for (const e of primaryEdges) {
      if (nodeIds.has(e.s) && nodeIds.has(e.t) && e.s !== e.t) {
        const key = `${e.s}\0${e.t}`;
        if (seenPairs.has(key)) continue;
        seenPairs.add(key);
        fwd.get(e.s).push(e.t);
        rev.get(e.t).push(e.s);
      }
    }
    const connected = new Set();
    for (const id of nodeIds) {
      if (fwd.get(id).length > 0 || rev.get(id).length > 0) connected.add(id);
    }

    const dist = new Map();
    for (const id of connected) {
      if (fwd.get(id).length === 0) dist.set(id, 0);
    }
    const cap = Math.max(1, connected.size);
    for (let iter = 0; iter < cap; iter++) {
      let changed = false;
      for (const e of primaryEdges) {
        if (!connected.has(e.s) || !connected.has(e.t) || e.s === e.t) continue;
        if (!dist.has(e.t)) continue;
        const cand = Math.min(cap, dist.get(e.t) + 1);
        if (!dist.has(e.s) || cand > dist.get(e.s)) {
          dist.set(e.s, cand);
          changed = true;
        }
      }
      if (!changed) break;
    }

    // Handle pure-cycle nodes with no path to any sink deterministically
    const unplaced = [...connected].filter(id => !dist.has(id)).sort((a, b) => cmpNodes(nodeMap.get(a), nodeMap.get(b)));
    for (const seed of unplaced) {
      if (dist.has(seed)) continue;
      dist.set(seed, 0);
      const q = [seed];
      while (q.length) {
        const cur = q.shift();
        for (const p of rev.get(cur)) {
          if (!dist.has(p)) { dist.set(p, dist.get(cur) + 1); q.push(p); }
        }
      }
    }

    const uniqDists = [...new Set(dist.values())].sort((a, b) => b - a);
    const distToCol = new Map(uniqDists.map((d, idx) => [d, idx]));
    const maxCol = Math.max(0, uniqDists.length - 1);
    const colMap = new Map();
    for (const [id, d] of dist.entries()) colMap.set(id, distToCol.get(d));

    // Place isolated non-VCA nodes cleanly without warping connected columns
    const sendSrcByTarget = new Map();
    for (const e of DATA.edges) {
      if ((e.k === 'send' || e.k === 'sidechain') && colMap.has(e.s)) {
        if (!sendSrcByTarget.has(e.t)) sendSrcByTarget.set(e.t, []);
        sendSrcByTarget.get(e.t).push(colMap.get(e.s));
      }
    }
    for (const n of audioNodes) {
      if (colMap.has(n.id)) continue;
      if (n.r === 'io') {
        colMap.set(n.id, maxCol);
      } else if (sendSrcByTarget.has(n.id)) {
        const maxSrc = Math.max(...sendSrcByTarget.get(n.id));
        colMap.set(n.id, Math.min(maxCol, maxSrc + 1));
      } else {
        colMap.set(n.id, 0);
      }
    }
    return { colMap, fwd, rev, connected, maxCol };
  }

  // Generic topological branch discovery (zero naming assumptions)
  function discoverBranches(audioNodes, primaryEdges, colInfo) {
    const { fwd, rev, connected } = colInfo;
    const sinks = [...connected].filter(id => fwd.get(id).length === 0)
      .sort((a, b) => cmpNodes(nodeMap.get(a), nodeMap.get(b)));

    // Walk upstream from sinks along single-branch chains (ignoring 0-in-degree masters)
    // until reaching a convergence hub with >= 2 non-leaf inputs.
    const mixSet = new Set();
    let branchRoots = [];

    if (sinks.length > 0) {
      // Pick primary sink with largest upstream subtree
      const reachCount = sink => {
        const seen = new Set([sink]);
        const stack = [sink];
        while (stack.length) {
          const cur = stack.pop();
          for (const p of rev.get(cur)) {
            if (!seen.has(p)) { seen.add(p); stack.push(p); }
          }
        }
        return seen.size;
      };
      const primarySink = sinks.slice().sort((a, b) => reachCount(b) - reachCount(a) || cmpNodes(nodeMap.get(a), nodeMap.get(b)))[0];
      let hub = primarySink;
      const visited = new Set([hub]);
      mixSet.add(hub);

      while (true) {
        const preds = rev.get(hub).filter(p => !visited.has(p));
        const nonLeafPreds = preds.filter(p => rev.get(p).length > 0);
        const leafPreds = preds.filter(p => rev.get(p).length === 0);
        if (nonLeafPreds.length === 1) {
          for (const lp of leafPreds) mixSet.add(lp);
          hub = nonLeafPreds[0];
          visited.add(hub);
          mixSet.add(hub);
        } else if (nonLeafPreds.length >= 2) {
          // Fan-in stem hub found! All direct predecessors are branch roots.
          branchRoots = preds.slice().sort((a, b) => cmpNodes(nodeMap.get(a), nodeMap.get(b)));
          break;
        } else {
          break;
        }
      }
    }

    const branchOf = new Map();
    for (const id of mixSet) branchOf.set(id, '__mix__');

    // Only partition into swimlanes when there are >= 2 distinct branch roots
    if (branchRoots.length >= 2) {
      const rootOrder = new Map(branchRoots.map((id, idx) => [id, idx]));
      for (const rId of branchRoots) branchOf.set(rId, rId);

      // Prefer main_output path when propagating branch ownership upstream
      const mainOutTarget = new Map();
      for (const e of primaryEdges) {
        if (e.k === 'main_output' && !mainOutTarget.has(e.s)) mainOutTarget.set(e.s, e.t);
      }

      const cap = Math.max(1, audioNodes.length);
      for (let iter = 0; iter < cap; iter++) {
        let changed = false;
        for (const n of audioNodes) {
          if (branchOf.has(n.id)) continue;
          const mt = mainOutTarget.get(n.id);
          if (mt && branchOf.has(mt) && branchOf.get(mt) !== '__mix__') {
            branchOf.set(n.id, branchOf.get(mt));
            changed = true;
            continue;
          }
          const cands = (fwd.get(n.id) || [])
            .map(t => branchOf.get(t))
            .filter(b => b && b !== '__mix__');
          if (cands.length) {
            cands.sort((a, b) => (rootOrder.get(a) ?? 1e9) - (rootOrder.get(b) ?? 1e9));
            branchOf.set(n.id, cands[0]);
            changed = true;
          }
        }
        if (!changed) break;
      }

      // Also attach send-only orphan buses to the branch of their first sender
      for (const n of audioNodes) {
        if (branchOf.has(n.id)) continue;
        const incomingSend = DATA.edges.find(e => e.t === n.id && (e.k === 'send' || e.k === 'sidechain') && branchOf.has(e.s));
        if (incomingSend && branchOf.get(incomingSend.s) !== '__mix__') {
          branchOf.set(n.id, branchOf.get(incomingSend.s));
        }
      }
    }

    for (const n of audioNodes) {
      if (!branchOf.has(n.id)) branchOf.set(n.id, branchRoots.length >= 2 ? '__other__' : '__all__');
    }

    // Order branches deterministically by minimum track index in each branch
    const branchMembers = new Map();
    for (const n of audioNodes) {
      const b = branchOf.get(n.id);
      if (!branchMembers.has(b)) branchMembers.set(b, []);
      branchMembers.get(b).push(n);
    }
    const orderedBranches = branchRoots.slice().sort((a, b) => {
      const minA = Math.min(...(branchMembers.get(a) || []).map(x => x.i ?? 1e9));
      const minB = Math.min(...(branchMembers.get(b) || []).map(x => x.i ?? 1e9));
      return minA !== minB ? minA - minB : cmpNodes(nodeMap.get(a), nodeMap.get(b));
    });
    if (branchMembers.has('__other__')) orderedBranches.push('__other__');

    return { branchOf, branchMembers, orderedBranches, hasSwimlanes: branchRoots.length >= 2 };
  }

  // Sugiyama barycenter ordering within a set of columns to reduce crossings
  function barycenterOrderColumns(colBuckets, fwd, rev) {
    const cols = [...colBuckets.keys()].sort((a, b) => a - b);
    for (const c of cols) colBuckets.get(c).sort(cmpNodes);
    if (cols.length <= 1) return;

    const indexMap = () => {
      const m = new Map();
      for (const c of cols) colBuckets.get(c).forEach((n, idx) => m.set(n.id, idx));
      return m;
    };
    const sweep = (orderCols, adj) => {
      const pos = indexMap();
      for (const c of orderCols) {
        const list = colBuckets.get(c);
        const scored = list.map((n, origIdx) => {
          const nbrs = (adj.get(n.id) || []).filter(id => pos.has(id));
          const bary = nbrs.length ? nbrs.reduce((s, id) => s + pos.get(id), 0) / nbrs.length : origIdx;
          return { n, bary };
        });
        scored.sort((a, b) => (a.bary !== b.bary ? a.bary - b.bary : cmpNodes(a.n, b.n)));
        colBuckets.set(c, scored.map(s => s.n));
      }
    };
    for (let pass = 0; pass < 3; pass++) {
      sweep(cols.slice(1), rev);
      sweep(cols.slice(0, -1).reverse(), fwd);
    }
  }

  function buildMainLayout() {
    const NW = 144, NH = 36, COL_GAP = 64, ROW_GAP = 8, LANE_GAP = 20;
    const audioNodes = DATA.nodes.filter(n => n.r !== 'vca').sort(cmpNodes);
    if (!audioNodes.length) {
      return { positions: new Map(), laneBoxes: [], headers: [], edges: [], bounds: { w: 600, h: 300 }, empty: 'No audio or bus tracks in this session.' };
    }
    const primaryEdges = DATA.edges.filter(e => e.k === 'main_output' || e.k === 'additional_output');
    const colInfo = computeAudioColumns(audioNodes, primaryEdges);
    const { colMap, fwd, rev, maxCol } = colInfo;
    const brInfo = discoverBranches(audioNodes, primaryEdges, colInfo);
    currentBranchMap = brInfo.branchOf;

    // Populate dynamic branch filter select (zero hardcoded names)
    if (brInfo.hasSwimlanes) {
      const prevVal = branchFilter;
      branchSelect.innerHTML = '<option value="all">All Branches</option>' +
        brInfo.orderedBranches.map(bId => {
          const lbl = bId === '__other__' ? 'Other / Unrouted' : `Branch: ${nodeMap.get(bId)?.n || bId}`;
          return `<option value="${esc(bId)}">${esc(lbl)}</option>`;
        }).join('');
      branchFilter = [...branchSelect.options].some(o => o.value === prevVal) ? prevVal : 'all';
      branchSelect.value = branchFilter;
      branchSelect.classList.remove('hidden');
    } else {
      branchFilter = 'all';
      branchSelect.classList.add('hidden');
    }

    const colX = c => 28 + c * (NW + COL_GAP);
    const positions = new Map();
    const laneBoxes = [];
    let curY = 50;

    if (brInfo.hasSwimlanes) {
      const mixNodes = brInfo.branchMembers.get('__mix__') || [];
      const mixMinCol = mixNodes.length ? Math.min(...mixNodes.map(n => colMap.get(n.id))) : maxCol + 1;
      const laneMaxCol = Math.max(0, mixMinCol - 1);
      const regularBranches = brInfo.orderedBranches.filter(b => b !== '__other__');

      const placeLane = (bId, clampToLaneMax) => {
        const members = brInfo.branchMembers.get(bId) || [];
        if (!members.length) return;
        const buckets = new Map();
        for (const n of members) {
          const rawCol = colMap.get(n.id);
          const c = (clampToLaneMax && mixNodes.length) ? Math.min(laneMaxCol, rawCol) : rawCol;
          if (!buckets.has(c)) buckets.set(c, []);
          buckets.get(c).push(n);
        }
        barycenterOrderColumns(buckets, fwd, rev);
        const maxRows = Math.max(...[...buckets.values()].map(a => a.length));
        const innerH = maxRows * NH + Math.max(0, maxRows - 1) * ROW_GAP;
        const laneH = 26 + innerH + 14;
        const label = bId === '__other__' ? 'OTHER / UNROUTED' : `→ ${nodeMap.get(bId)?.n || bId}`;
        const maxBranchCol = clampToLaneMax ? laneMaxCol : Math.max(laneMaxCol, ...buckets.keys());
        laneBoxes.push({ x: 14, y: curY, w: colX(maxBranchCol) + NW - 14 + 16, h: laneH, label, id: bId });

        for (const [c, list] of buckets.entries()) {
          const colH = list.length * NH + Math.max(0, list.length - 1) * ROW_GAP;
          const startY = curY + 26 + (innerH - colH) / 2;
          list.forEach((n, idx) => {
            positions.set(n.id, { x: colX(c), y: startY + idx * (NH + ROW_GAP), w: NW, h: NH });
          });
        }
        curY += laneH + LANE_GAP;
      };

      for (const bId of regularBranches) placeLane(bId, true);

      // Place convergent mix/output chain centered vertically to the right of regular branches
      if (mixNodes.length) {
        const mixBuckets = new Map();
        for (const n of mixNodes) {
          const c = colMap.get(n.id);
          if (!mixBuckets.has(c)) mixBuckets.set(c, []);
          mixBuckets.get(c).push(n);
        }
        barycenterOrderColumns(mixBuckets, fwd, rev);
        const mixMaxRows = Math.max(...[...mixBuckets.values()].map(a => a.length));
        const mixInnerH = mixMaxRows * NH + Math.max(0, mixMaxRows - 1) * ROW_GAP;
        const totalH = Math.max(curY - LANE_GAP, 50 + mixInnerH + 40);
        const boxH = 26 + mixInnerH + 20;
        const boxTop = Math.max(50, 50 + (totalH - 50 - boxH) / 2);
        const minC = Math.min(...mixBuckets.keys());
        const maxC = Math.max(...mixBuckets.keys());
        laneBoxes.push({
          x: colX(minC) - 14, y: boxTop, w: colX(maxC) - colX(minC) + NW + 28, h: boxH,
          label: 'CONVERGENT OUTPUT CHAIN', id: '__mix__'
        });
        for (const [c, list] of mixBuckets.entries()) {
          const colH = list.length * NH + Math.max(0, list.length - 1) * ROW_GAP;
          const startY = boxTop + 26 + (mixInnerH - colH) / 2;
          list.forEach((n, idx) => {
            positions.set(n.id, { x: colX(c), y: startY + idx * (NH + ROW_GAP), w: NW, h: NH });
          });
        }
        curY = Math.max(curY, boxTop + boxH + LANE_GAP);
      }

      // Place secondary outputs / unrouted nodes strictly below both regular branches and __mix__
      if (brInfo.orderedBranches.includes('__other__')) placeLane('__other__', false);
    } else {
      // Flat or single-branch session: clean compact column layout
      const buckets = new Map();
      for (const n of audioNodes) {
        const c = colMap.get(n.id);
        if (!buckets.has(c)) buckets.set(c, []);
        buckets.get(c).push(n);
      }
      barycenterOrderColumns(buckets, fwd, rev);
      const maxRows = Math.max(...[...buckets.values()].map(a => a.length));
      const innerH = maxRows * NH + Math.max(0, maxRows - 1) * ROW_GAP;
      for (const [c, list] of buckets.entries()) {
        const colH = list.length * NH + Math.max(0, list.length - 1) * ROW_GAP;
        const startY = 54 + (innerH - colH) / 2;
        list.forEach((n, idx) => {
          positions.set(n.id, { x: colX(c), y: startY + idx * (NH + ROW_GAP), w: NW, h: NH });
        });
      }
      curY = 54 + innerH + 28;
    }

    // Dynamic topology-based column headers
    const headers = [];
    for (let c = 0; c <= maxCol; c++) {
      const colNodes = audioNodes.filter(n => colMap.get(n.id) === c);
      if (!colNodes.length) continue;
      let lbl = `Stage ${c + 1}`;
      if (colNodes.every(n => n.r === 'io')) lbl = 'Outputs';
      else if (c === 0 && colNodes.every(n => (rev.get(n.id) || []).length === 0)) lbl = 'Sources';
      headers.push({ x: colX(c) + NW / 2, y: 26, text: lbl });
    }

    const visEdges = DATA.edges.filter(e => {
      if (!positions.has(e.s) || !positions.has(e.t)) return false;
      if (e.k === 'main_output' || e.k === 'additional_output') return true;
      if (e.k === 'sidechain') return showSC;
      if (e.k === 'send') return showAllSends;
      return false;
    });

    return {
      positions, laneBoxes, headers, edges: visEdges,
      bounds: { w: colX(maxCol) + NW + 96, h: curY + 20 }
    };
  }

  function buildSendsLayout() {
    const NW = 148, NH = 34, ROW_GAP = 7;
    const COL_X = [36, 390, 744];
    const COL_TITLES = ['Send & Sidechain Sources', 'Send Destinations', 'Sidechain Receivers'];

    const filtered = DATA.edges.filter(e => {
      if (e.k !== 'send' && e.k !== 'sidechain') return false;
      const isHot = e.k === 'send' && !e.ia && !e.mu && e.db !== undefined && e.db > -60;
      if (sendsFilter === 'active') return isHot;
      if (sendsFilter === 'pre') return e.k === 'send' && Boolean(e.pr);
      if (sendsFilter === 'sc') return e.k === 'sidechain';
      if (sendsFilter === 'inactive') return e.k === 'send' && !isHot;
      return true;
    });
    if (!filtered.length) {
      return { positions: new Map(), laneBoxes: [], headers: [], edges: [], bounds: { w: 600, h: 300 }, empty: 'No matching sends or sidechains in this session.' };
    }

    const srcSet = new Set(filtered.map(e => e.s));
    const sendDstSet = new Set(filtered.filter(e => e.k === 'send').map(e => e.t));
    const scDstSet = new Set(filtered.filter(e => e.k === 'sidechain').map(e => e.t));

    const col0 = [...srcSet].map(id => nodeMap.get(id)).filter(Boolean).sort(cmpNodes);
    const col1 = [...sendDstSet].filter(id => !srcSet.has(id)).map(id => nodeMap.get(id)).filter(Boolean).sort(cmpNodes);
    const col2 = [...scDstSet].filter(id => !srcSet.has(id) && !sendDstSet.has(id)).map(id => nodeMap.get(id)).filter(Boolean).sort(cmpNodes);

    const srcIdx = new Map(col0.map((n, i) => [n.id, i]));
    const sortBySrcBary = list => {
      list.sort((a, b) => {
        const ba = avgSrc(a.id), bb = avgSrc(b.id);
        return ba !== bb ? ba - bb : cmpNodes(a, b);
      });
    };
    const avgSrc = tid => {
      const srcs = filtered.filter(e => e.t === tid && srcIdx.has(e.s)).map(e => srcIdx.get(e.s));
      return srcs.length ? srcs.reduce((x, y) => x + y, 0) / srcs.length : 1e9;
    };
    sortBySrcBary(col1);
    sortBySrcBary(col2);

    const positions = new Map();
    const placeCol = (list, c) => {
      list.forEach((n, i) => positions.set(n.id, { x: COL_X[c], y: 54 + i * (NH + ROW_GAP), w: NW, h: NH }));
    };
    placeCol(col0, 0);
    placeCol(col1, 1);
    placeCol(col2, 2);

    const usedCols = [col0, col1, col2].map((l, i) => (l.length ? i : -1)).filter(i => i >= 0);
    const maxColIdx = Math.max(...usedCols, 0);
    const headers = usedCols.map(i => ({ x: COL_X[i] + NW / 2, y: 26, text: COL_TITLES[i] }));
    const maxRows = Math.max(col0.length, col1.length, col2.length, 4);
    return {
      positions, laneBoxes: [], headers,
      edges: filtered.filter(e => positions.has(e.s) && positions.has(e.t)),
      bounds: { w: COL_X[maxColIdx] + NW + 96, h: 64 + maxRows * (NH + ROW_GAP) + 30 }
    };
  }

  function buildVcaLayout() {
    const NW = 144, NH = 32, ROW_GAP = 6, GRP_GAP = 14;
    const vcaNodes = DATA.nodes.filter(n => n.r === 'vca').sort(cmpNodes);
    const vcaEdges = DATA.edges.filter(e => e.k === 'vca_control' && nodeMap.has(e.s) && nodeMap.has(e.t));
    const folderEdges = DATA.edges.filter(e => e.k === 'folder_member' && nodeMap.has(e.s) && nodeMap.has(e.t));

    // Pure folder hierarchy fallback if session has no VCAs
    if (!vcaNodes.length) {
      if (!folderEdges.length) {
        return { positions: new Map(), laneBoxes: [], headers: [], edges: [], bounds: { w: 600, h: 300 }, empty: 'No VCAs or folders in this session.' };
      }
      return buildTreeLayout(folderEdges.map(e => ({ s: e.t, t: e.s, k: 'folder_member', b: e.b })), 'Folder Hierarchy');
    }

    // Build generic VCA control tree + leaf VCA parent-folder associations
    const vcaChildren = new Map();
    const vcaParents = new Map();
    for (const v of vcaNodes) { vcaChildren.set(v.id, []); vcaParents.set(v.id, []); }
    for (const e of vcaEdges) {
      if (!vcaChildren.has(e.s)) vcaChildren.set(e.s, []);
      vcaChildren.get(e.s).push(e.t);
      if (!vcaParents.has(e.t)) vcaParents.set(e.t, []);
      vcaParents.get(e.t).push(e.s);
    }

    // Attach leaf VCAs (no outgoing vca_control) to their parent folder if present
    const folderParentByChild = new Map(folderEdges.map(e => [e.s, e.t]));
    const synthEdges = [];
    for (const v of vcaNodes) {
      if ((vcaChildren.get(v.id) || []).length === 0 && folderParentByChild.has(v.id)) {
        const pId = folderParentByChild.get(v.id);
        vcaChildren.get(v.id).push(pId);
        synthEdges.push({ s: v.id, t: pId, k: 'folder_member', b: nodeMap.get(pId)?.n || '' });
      }
    }

    // Compute cycle-safe depth from root VCAs
    const depth = new Map();
    const roots = vcaNodes.filter(v => (vcaParents.get(v.id) || []).length === 0);
    for (const r of roots) depth.set(r.id, 0);
    const allControlEdges = [...vcaEdges, ...synthEdges];
    const cap = Math.max(1, vcaNodes.length + 2);
    for (let iter = 0; iter < cap; iter++) {
      let changed = false;
      for (const e of allControlEdges) {
        if (!depth.has(e.s)) continue;
        const cand = Math.min(cap, depth.get(e.s) + 1);
        if (!depth.has(e.t) || cand > depth.get(e.t)) {
          depth.set(e.t, cand);
          changed = true;
        }
      }
      if (!changed) break;
    }
    for (const v of vcaNodes) {
      if (!depth.has(v.id)) depth.set(v.id, 0);
    }

    // Right-align controlled non-VCA targets to a uniform rightmost column
    const maxVcaDepth = Math.max(0, ...vcaNodes.map(v => depth.get(v.id) || 0));
    const targetCol = maxVcaDepth + 1;
    const colOf = id => (nodeMap.get(id)?.r === 'vca' ? (depth.get(id) || 0) : targetCol);
    const colX = c => 32 + c * (NW + 76);

    const positions = new Map();
    const placed = new Set();
    let curY = 52;

    function layoutSubtree(id) {
      if (placed.has(id)) {
        const p = positions.get(id);
        return p ? { top: p.y, bot: p.y + p.h } : null;
      }
      placed.add(id);
      const kids = (vcaChildren.get(id) || [])
        .filter(k => !placed.has(k))
        .sort((a, b) => cmpNodes(nodeMap.get(a), nodeMap.get(b)));
      const c = colOf(id);
      if (!kids.length) {
        const y = curY;
        positions.set(id, { x: colX(c), y, w: NW, h: NH });
        curY += NH + ROW_GAP;
        return { top: y, bot: y + NH };
      }
      let firstTop = Infinity, lastBot = -Infinity;
      for (const k of kids) {
        const res = layoutSubtree(k);
        if (res) {
          firstTop = Math.min(firstTop, res.top);
          lastBot = Math.max(lastBot, res.bot);
        }
      }
      const midY = (firstTop + lastBot - NH) / 2;
      positions.set(id, { x: colX(c), y: midY, w: NW, h: NH });
      return { top: firstTop, bot: lastBot };
    }

    const orderedRoots = (roots.length ? roots : vcaNodes).slice().sort(cmpNodes);
    for (const r of orderedRoots) {
      layoutSubtree(r.id);
      curY += GRP_GAP;
    }
    for (const v of vcaNodes) {
      if (!placed.has(v.id)) { layoutSubtree(v.id); curY += GRP_GAP; }
    }

    const usedCols = [...new Set([...positions.keys()].map(colOf))].sort((a, b) => a - b);
    const headers = usedCols.map(c => ({
      x: colX(c) + NW / 2, y: 26,
      text: c === targetCol ? 'Controlled Tracks / Folders' : (maxVcaDepth === 0 ? 'VCAs' : `VCA Tier ${c + 1}`)
    }));
    const visEdges = allControlEdges.filter(e => positions.has(e.s) && positions.has(e.t));
    const maxC = Math.max(...usedCols, 0);
    return {
      positions, laneBoxes: [], headers, edges: visEdges,
      bounds: { w: colX(maxC) + NW + 96, h: curY + 24 }
    };
  }

  function buildTreeLayout(treeEdges, rootTitle) {
    const NW = 144, NH = 32, ROW_GAP = 6, GRP_GAP = 14;
    const kidsMap = new Map(), parentMap = new Map();
    const involved = new Set();
    for (const e of treeEdges) {
      if (!nodeMap.has(e.s) || !nodeMap.has(e.t)) continue;
      involved.add(e.s); involved.add(e.t);
      if (!kidsMap.has(e.s)) kidsMap.set(e.s, []);
      kidsMap.get(e.s).push(e.t);
      parentMap.set(e.t, e.s);
    }
    const roots = [...involved].filter(id => !parentMap.has(id))
      .sort((a, b) => cmpNodes(nodeMap.get(a), nodeMap.get(b)));
    const depth = new Map();
    const positions = new Map();
    const placed = new Set();
    let curY = 52;
    const colX = c => 32 + c * (NW + 76);

    function walk(id, d) {
      if (placed.has(id)) return null;
      placed.add(id);
      depth.set(id, d);
      const kids = (kidsMap.get(id) || []).filter(k => !placed.has(k))
        .sort((a, b) => cmpNodes(nodeMap.get(a), nodeMap.get(b)));
      if (!kids.length) {
        const y = curY;
        positions.set(id, { x: colX(d), y, w: NW, h: NH });
        curY += NH + ROW_GAP;
        return { top: y, bot: y + NH };
      }
      let top = Infinity, bot = -Infinity;
      for (const k of kids) {
        const r = walk(k, d + 1);
        if (r) { top = Math.min(top, r.top); bot = Math.max(bot, r.bot); }
      }
      positions.set(id, { x: colX(d), y: (top + bot - NH) / 2, w: NW, h: NH });
      return { top, bot };
    }
    for (const r of roots) { walk(r, 0); curY += GRP_GAP; }
    // Deterministic fallback for cyclic folder_member graphs with no root
    for (const id of [...involved].sort((a, b) => cmpNodes(nodeMap.get(a), nodeMap.get(b)))) {
      if (!placed.has(id)) { walk(id, 0); curY += GRP_GAP; }
    }
    const maxD = Math.max(0, ...depth.values());
    const headers = Array.from({ length: maxD + 1 }, (_, i) => ({
      x: colX(i) + NW / 2, y: 26, text: i === 0 ? rootTitle : `Level ${i + 1}`
    }));
    return {
      positions, laneBoxes: [], headers,
      edges: treeEdges.filter(e => positions.has(e.s) && positions.has(e.t)),
      bounds: { w: colX(maxD) + NW + 96, h: curY + 24 }
    };
  }

  function bezierPath(sp, dp) {
    if (Math.abs(sp.x - dp.x) < 10) {
      const x = sp.x + sp.w;
      const y1 = sp.y + sp.h / 2, y2 = dp.y + dp.h / 2;
      const arc = Math.min(90, Math.max(32, Math.abs(y2 - y1) * 0.25));
      return `M ${x} ${y1} C ${x + arc} ${y1}, ${x + arc} ${y2}, ${x} ${y2}`;
    }
    const fwd = dp.x > sp.x;
    const x1 = fwd ? sp.x + sp.w : sp.x;
    const y1 = sp.y + sp.h / 2;
    const x2 = fwd ? dp.x : dp.x + dp.w;
    const y2 = dp.y + dp.h / 2;
    const dx = Math.abs(x2 - x1);
    const ctrl = fwd ? Math.max(36, dx * 0.45) : Math.max(55, dx * 0.35);
    if (fwd) return `M ${x1} ${y1} C ${x1 + ctrl} ${y1}, ${x2 - ctrl} ${y2}, ${x2} ${y2}`;
    const midY = (y1 + y2) / 2 + (y2 > y1 ? 26 : -26);
    return `M ${x1} ${y1} C ${x1 - ctrl} ${y1}, ${x2 + ctrl} ${midY}, ${x2} ${y2}`;
  }

  function edgeBaseClass(e) {
    if (e.k === 'main_output') return 'edge-path edge-main';
    if (e.k === 'additional_output') return 'edge-path edge-add';
    if (e.k === 'sidechain') return 'edge-path edge-sc';
    if (e.k === 'vca_control') return 'edge-path edge-vca';
    if (e.k === 'folder_member') return 'edge-path edge-folder';
    if (e.k === 'send') {
      const hot = !e.ia && !e.mu && e.db !== undefined && e.db > -60;
      return hot ? 'edge-path edge-send-hot' : 'edge-path edge-send';
    }
    return 'edge-path edge-main';
  }

  function edgeMarker(e) {
    if (e.k === 'main_output' || e.k === 'additional_output') return 'url(#arr-main)';
    if (e.k === 'sidechain') return 'url(#arr-sc)';
    if (e.k === 'vca_control') return 'url(#arr-vca)';
    if (e.k === 'send') return 'url(#arr-send)';
    return '';
  }

  function renderGraph() {
    layerLanes.innerHTML = '';
    layerEdges.innerHTML = '';
    layerNodes.innerHTML = '';
    renderedNodes.clear();
    renderedEdges = [];

    const layout = currentView === 'main' ? buildMainLayout()
      : currentView === 'sends' ? buildSendsLayout()
      : buildVcaLayout();
    currentBounds = layout.bounds;

    if (layout.empty) {
      emptyBanner.textContent = layout.empty;
      emptyBanner.classList.remove('hidden');
      return;
    }
    emptyBanner.classList.add('hidden');

    for (const h of layout.headers) {
      const t = elSvg('text', { x: h.x, y: h.y, 'text-anchor': 'middle', class: 'col-header' });
      t.textContent = h.text;
      layerLanes.appendChild(t);
    }
    for (const box of layout.laneBoxes) {
      const g = elSvg('g', { 'data-lane': box.id });
      g.appendChild(elSvg('rect', { x: box.x, y: box.y, width: box.w, height: box.h, rx: 10, class: 'lane-bg' }));
      const lbl = elSvg('text', { x: box.x + 12, y: box.y + 17, class: 'lane-label' });
      lbl.textContent = box.label;
      g.appendChild(lbl);
      layerLanes.appendChild(g);
    }

    for (const e of layout.edges) {
      const sp = layout.positions.get(e.s), dp = layout.positions.get(e.t);
      if (!sp || !dp) continue;
      const p = elSvg('path', {
        d: bezierPath(sp, dp),
        class: edgeBaseClass(e),
        'marker-end': edgeMarker(e)
      });
      p.addEventListener('mouseenter', ev => showEdgeTooltip(ev, e));
      p.addEventListener('mousemove', moveTooltip);
      p.addEventListener('mouseleave', hideTooltip);
      layerEdges.appendChild(p);
      renderedEdges.push({ edge: e, el: p });
    }
    layerEdges.appendChild(elSvg('g', { id: 'hoverSendsLayer' }));

    for (const [id, pos] of layout.positions.entries()) {
      const n = nodeMap.get(id);
      if (!n) continue;
      const g = elSvg('g', { transform: `translate(${pos.x},${pos.y})`, class: 'node-group', 'data-id': id });
      g.appendChild(elSvg('rect', { x: 0, y: 0, width: pos.w, height: pos.h, rx: 6, class: 'node-card-bg' }));
      g.appendChild(elSvg('rect', { x: 0, y: 0, width: 6, height: pos.h, rx: 3, fill: safeColor(n.c) }));

      const insCount = n.ic !== undefined ? n.ic : (n.ins ? n.ins.length : 0);
      const badgeTxt = insCount > 0 ? `${insCount}fx`
        : n.r === 'folder' ? 'FLD'
        : n.r === 'vca' ? 'VCA'
        : n.r === 'io' ? 'OUT'
        : (n.r === 'bus' && n.i === undefined) ? 'BUS'
        : n.r === 'master' ? 'MST' : '';

      const maxChars = badgeTxt ? 13 : 17;
      const dispName = n.n.length > maxChars ? `${n.n.slice(0, maxChars - 1)}…` : n.n;
      const title = elSvg('text', { x: 13, y: pos.h / 2 + 4, class: 'node-title' });
      title.textContent = dispName;
      g.appendChild(title);

      if (badgeTxt) {
        const b = elSvg('text', { x: pos.w - 8, y: pos.h / 2 + 4, 'text-anchor': 'end', class: 'node-sub' });
        b.textContent = badgeTxt;
        g.appendChild(b);
      }

      g.addEventListener('mouseenter', ev => { hoveredId = id; updateHighlight(); showNodeTooltip(ev, n); });
      g.addEventListener('mousemove', moveTooltip);
      g.addEventListener('mouseleave', () => { hoveredId = null; updateHighlight(); hideTooltip(); });
      g.addEventListener('click', ev => {
        ev.stopPropagation();
        selectedId = (selectedId === id) ? null : id;
        updateHighlight();
        if (selectedId) renderInspector(selectedId);
        else renderSummaryInspector();
      });

      layerNodes.appendChild(g);
      renderedNodes.set(id, { ...pos, el: g });
    }

    updateHighlight();
    fitToView();
  }

  function traceNode(activeId) {
    const upNodes = new Set([activeId]), downNodes = new Set([activeId]);
    const upEdges = new Set(), downEdges = new Set();
    const auxEdges = new Set(), auxNodes = new Set();
    const mainIn = new Map(), mainOut = new Map();

    // In VCA & Folders view, trace directly over renderedEdges so synthetic folder links
    // match object identity and rendered tree direction cleanly.
    const primaryPool = currentView === 'vca'
      ? renderedEdges.map(r => r.edge)
      : DATA.edges.filter(e => e.k === 'main_output' || e.k === 'additional_output');

    for (const e of primaryPool) {
      if (!mainOut.has(e.s)) mainOut.set(e.s, []);
      if (!mainIn.has(e.t)) mainIn.set(e.t, []);
      mainOut.get(e.s).push(e);
      mainIn.get(e.t).push(e);
    }

    const qUp = [activeId];
    while (qUp.length) {
      const cur = qUp.shift();
      for (const e of (mainIn.get(cur) || [])) {
        upEdges.add(e);
        if (!upNodes.has(e.s)) { upNodes.add(e.s); qUp.push(e.s); }
      }
    }
    const qDn = [activeId];
    while (qDn.length) {
      const cur = qDn.shift();
      for (const e of (mainOut.get(cur) || [])) {
        downEdges.add(e);
        if (!downNodes.has(e.t)) { downNodes.add(e.t); qDn.push(e.t); }
      }
    }
    if (currentView !== 'vca') {
      for (const e of DATA.edges) {
        if (e.s === activeId || e.t === activeId) {
          if (e.k === 'send' || e.k === 'sidechain' || e.k === 'vca_control' || e.k === 'folder_member') {
            auxEdges.add(e);
            auxNodes.add(e.s);
            auxNodes.add(e.t);
          }
        }
      }
    }
    return { upNodes, downNodes, upEdges, downEdges, auxEdges, auxNodes };
  }

  function updateHighlight() {
    const hoverLayer = document.getElementById('hoverSendsLayer');
    if (hoverLayer) hoverLayer.innerHTML = '';

    const activeId = hoveredId || selectedId;
    for (const [id, rn] of renderedNodes.entries()) {
      rn.el.classList.remove('dimmed', 'node-selected');
      if (id === selectedId) rn.el.classList.add('node-selected');
    }
    for (const re of renderedEdges) {
      re.el.setAttribute('class', edgeBaseClass(re.edge));
      re.el.setAttribute('marker-end', edgeMarker(re.edge));
    }

    if (activeId && renderedNodes.has(activeId)) {
      const tr = traceNode(activeId);
      const keep = new Set([...tr.upNodes, ...tr.downNodes, ...tr.auxNodes]);
      for (const [id, rn] of renderedNodes.entries()) {
        if (!keep.has(id)) rn.el.classList.add('dimmed');
      }
      for (const re of renderedEdges) {
        const e = re.edge;
        if (tr.upEdges.has(e)) {
          re.el.classList.add(currentView === 'vca' ? 'edge-hi-vca' : 'edge-up');
          if (e.k !== 'folder_member') re.el.setAttribute('marker-end', currentView === 'vca' ? 'url(#arr-vca)' : 'url(#arr-up)');
        } else if (tr.downEdges.has(e)) {
          re.el.classList.add(currentView === 'vca' ? 'edge-hi-vca' : 'edge-down');
          if (e.k !== 'folder_member') re.el.setAttribute('marker-end', currentView === 'vca' ? 'url(#arr-vca)' : 'url(#arr-down)');
        } else if (tr.auxEdges.has(e)) {
          if (e.k === 'sidechain') { re.el.classList.add('edge-hi-sc'); re.el.setAttribute('marker-end', 'url(#arr-sc)'); }
          else if (e.k === 'send') { re.el.classList.add('edge-hi-send'); re.el.setAttribute('marker-end', 'url(#arr-send)'); }
          else if (e.k === 'vca_control') { re.el.classList.add('edge-hi-vca'); re.el.setAttribute('marker-end', 'url(#arr-vca)'); }
        } else {
          re.el.classList.add('edge-dimmed');
        }
      }

      if (currentView === 'main' && hoverLayer) {
        for (const e of tr.auxEdges) {
          const isHiddenOverlay = (e.k === 'send' && !showAllSends) || (e.k === 'sidechain' && !showSC);
          if (!isHiddenOverlay) continue;
          const sp = renderedNodes.get(e.s), dp = renderedNodes.get(e.t);
          if (!sp || !dp) continue;
          hoverLayer.appendChild(elSvg('path', {
            d: bezierPath(sp, dp),
            class: e.k === 'sidechain' ? 'edge-path edge-hi-sc' : 'edge-path edge-hi-send',
            'marker-end': e.k === 'sidechain' ? 'url(#arr-sc)' : 'url(#arr-send)'
          }));
        }
      }
      return;
    }

    if (currentView === 'main' && branchFilter !== 'all') {
      const keep = new Set();
      for (const [id] of renderedNodes.entries()) {
        const b = currentBranchMap.get(id);
        if (b === branchFilter || b === '__mix__') keep.add(id);
      }
      for (const [id, rn] of renderedNodes.entries()) {
        if (!keep.has(id)) rn.el.classList.add('dimmed');
      }
      for (const re of renderedEdges) {
        if (!keep.has(re.edge.s) || !keep.has(re.edge.t)) re.el.classList.add('edge-dimmed');
      }
    }
  }

  function showNodeTooltip(ev, n) {
    const ic = n.ic !== undefined ? n.ic : (n.ins ? n.ins.length : 0);
    const sc = n.sc !== undefined ? n.sc : (n.snd ? n.snd.length : 0);
    tooltip.innerHTML = `
      <div style="display:flex;align-items:center;gap:6px;font-weight:600;">
        <span class="swatch" style="background:${safeColor(n.c)};"></span>
        <span>${esc(n.n)}</span>
        <span style="color:var(--muted);font-weight:400;">(${esc(n.t)})</span>
      </div>
      <div style="color:var(--muted);margin-top:4px;">
        ${n.in ? `<div>In: <span class="mono" style="color:var(--fg);">${esc(n.in)}</span></div>` : ''}
        ${n.out ? `<div>Out: <span class="mono" style="color:var(--fg);">${esc(n.out)}</span></div>` : ''}
        <div>Fader: <span class="mono" style="color:var(--fg);">${fmtDb(n.db)}</span>${n.ss ? ' · Solo Safe' : ''}${n.mu ? ' · Muted' : ''}${n.ia ? ' · Inactive' : ''}</div>
        <div>${ic} inserts · ${sc} sends</div>
      </div>
    `;
    tooltip.classList.remove('hidden');
    moveTooltip(ev);
  }

  function showEdgeTooltip(ev, e) {
    const sn = nodeMap.get(e.s)?.n || e.s;
    const tn = nodeMap.get(e.t)?.n || e.t;
    const kindLbl = e.k === 'main_output' ? 'Main Output'
      : e.k === 'additional_output' ? 'Additional Output'
      : e.k === 'sidechain' ? 'Sidechain Key'
      : e.k === 'send' ? 'Send'
      : e.k === 'vca_control' ? 'VCA Control' : 'Folder Member';
    tooltip.innerHTML = `
      <div style="font-weight:600;">${esc(sn)} → ${esc(tn)}</div>
      <div style="color:var(--muted);margin-top:2px;">
        ${kindLbl}${e.b ? ` · <span class="mono" style="color:var(--fg);">${esc(e.b)}</span>` : ''}
        ${e.sl ? ` · Slot ${esc(e.sl)}` : ''}${e.db !== undefined ? ` · ${fmtDb(e.db)}` : ''}${e.pr ? ' · PRE' : ''}
        ${e.pl ? `<div style="margin-top:2px;color:var(--fg);">Plugin: ${esc(e.pl)}</div>` : ''}
      </div>
    `;
    tooltip.classList.remove('hidden');
    moveTooltip(ev);
  }

  function moveTooltip(ev) {
    const r = viewport.getBoundingClientRect();
    let x = ev.clientX - r.left + 14, y = ev.clientY - r.top + 14;
    if (x + 250 > r.width) x = ev.clientX - r.left - 250;
    if (y + 110 > r.height) y = ev.clientY - r.top - 110;
    tooltip.style.left = `${Math.max(8, x)}px`;
    tooltip.style.top = `${Math.max(8, y)}px`;
  }
  function hideTooltip() { tooltip.classList.add('hidden'); }

  function renderSummaryInspector() {
    const counts = { audio: 0, folder: 0, bus: 0, vca: 0, inserts: 0, sends: 0 };
    for (const n of DATA.nodes) {
      if (n.i === undefined) continue;
      if (n.r === 'folder') counts.folder++;
      else if (n.r === 'bus') counts.bus++;
      else if (n.r === 'vca') counts.vca++;
      else counts.audio++;
      counts.inserts += n.ic !== undefined ? n.ic : (n.ins ? n.ins.length : 0);
      counts.sends += n.sc !== undefined ? n.sc : (n.snd ? n.snd.length : 0);
    }
    const scCount = DATA.edges.filter(e => e.k === 'sidechain').length;
    inspectorBody.innerHTML = `
      <div style="color:var(--muted);">
        <div style="font-weight:600;color:var(--fg);margin-bottom:6px;">Interactive Routing Explorer</div>
        <ul style="margin:0;padding-left:16px;display:flex;flex-direction:column;gap:4px;">
          <li><strong>Hover</strong> any track to trace its upstream &amp; downstream path, sends, and sidechains.</li>
          <li><strong>Click</strong> a track to pin the trace and inspect inserts, sends, groups, and I/O.</li>
          <li><strong>Scroll</strong> to zoom, <strong>drag</strong> to pan, or double-click to fit.</li>
        </ul>
      </div>
      <div>
        <div class="sec-lbl">Session Summary</div>
        <div class="stat-grid mono">
          <div class="stat-box"><div style="color:var(--muted);">Audio / Inst / Mst</div><div class="stat-val">${counts.audio}</div></div>
          <div class="stat-box"><div style="color:var(--muted);">Folders</div><div class="stat-val">${counts.folder}</div></div>
          <div class="stat-box"><div style="color:var(--muted);">Aux Buses</div><div class="stat-val">${counts.bus}</div></div>
          <div class="stat-box"><div style="color:var(--muted);">VCAs</div><div class="stat-val">${counts.vca}</div></div>
          <div class="stat-box"><div style="color:var(--muted);">Inserts / Sends</div><div class="stat-val">${counts.inserts} / ${counts.sends}</div></div>
          <div class="stat-box"><div style="color:var(--muted);">Sidechains</div><div class="stat-val">${scCount}</div></div>
        </div>
      </div>
      ${DATA.meta.orphans && DATA.meta.orphans.length ? `
      <div>
        <div class="sec-lbl">Unreceived Buses (${DATA.meta.orphans.length})</div>
        <div class="badge-wrap">${DATA.meta.orphans.map(b => `<span class="badge mono">${esc(b)}</span>`).join('')}</div>
      </div>` : ''}
    `;
  }

  function renderInspector(id) {
    const n = nodeMap.get(id);
    if (!n) return;
    inspector.classList.remove('mobile-closed');

    const insHtml = (n.ins || []).map(([slot, name, flags, sc]) => {
      const act = (flags & 1) !== 0, byp = (flags & 2) !== 0;
      const dotCol = act ? (byp ? 'var(--warning)' : 'var(--success)') : 'var(--muted)';
      const tip = act ? (byp ? 'Bypassed' : 'Active') : 'Inactive';
      return `<div class="list-row">
        <div style="display:flex;align-items:center;gap:6px;min-width:0;">
          <span class="mono" style="color:var(--muted);width:14px;flex:0 0 auto;">${esc(slot)}</span>
          <span class="status-dot" style="background:${dotCol};opacity:${act ? 1 : 0.4};" title="${tip}"></span>
          <span class="trunc" title="${esc(name)}">${esc(name)}</span>
        </div>
        ${sc ? `<span class="badge mono" style="color:var(--c-sc);padding:1px 5px;">SC:${esc(sc)}</span>` : ''}
      </div>`;
    }).join('');

    const sndHtml = (n.snd || []).map(([slot, bus, db, flags]) => {
      const act = (flags & 1) !== 0, pre = (flags & 2) !== 0, mut = (flags & 4) !== 0;
      const hot = act && !mut && db !== null && db > -60;
      return `<div class="list-row">
        <div style="display:flex;align-items:center;gap:6px;min-width:0;">
          <span class="mono" style="color:var(--muted);width:14px;flex:0 0 auto;">${esc(slot)}</span>
          <span class="mono trunc">${esc(bus)}</span>
        </div>
        <span class="mono" style="flex:0 0 auto;color:${hot ? 'var(--c-send)' : 'var(--muted)'};font-weight:${hot ? 600 : 400};">
          ${db === null ? '—' : fmtDb(db)}${pre ? ' PRE' : ''}${mut ? ' M' : ''}${!act ? ' OFF' : ''}
        </span>
      </div>`;
    }).join('');

    const inLinks = DATA.edges.filter(e => e.t === id && e.k !== 'folder_member');
    const outLinks = DATA.edges.filter(e => e.s === id && e.k !== 'folder_member');
    const mkPills = (links, isIn) => {
      if (!links.length) return '<span style="color:var(--muted);">None</span>';
      const seen = new Set();
      return links.map(e => {
        const oid = isIn ? e.s : e.t;
        const key = `${oid}:${e.k}`;
        if (seen.has(key)) return '';
        seen.add(key);
        const on = nodeMap.get(oid);
        if (!on) return '';
        const tag = e.k === 'sidechain' ? ' (SC)' : e.k === 'send' ? ' (Send)' : e.k === 'vca_control' ? ' (VCA)' : '';
        return `<button data-jump="${esc(oid)}" class="badge jump-btn mono"><span class="swatch" style="background:${safeColor(on.c)};"></span>${esc(on.n)}${tag}</button>`;
      }).join('');
    };

    const insCount = n.ic !== undefined ? n.ic : (n.ins ? n.ins.length : 0);
    const sndCount = n.sc !== undefined ? n.sc : (n.snd ? n.snd.length : 0);
    const emptyInsMsg = (n.ins === undefined && insCount > 0) ? 'Details unavailable (graph-only export)' : 'No inserts';
    const emptySndMsg = (n.snd === undefined && sndCount > 0) ? 'Details unavailable (graph-only export)' : 'No sends';
    const outsText = [n.out, ...(n.aout || [])].filter(Boolean).join(', ') || '—';
    inspectorBody.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:8px;">
        <div style="display:flex;align-items:center;gap:8px;">
          <span class="swatch" style="width:14px;height:14px;border-radius:3px;background:${safeColor(n.c)};"></span>
          <strong class="trunc" style="font-size:14px;">${esc(n.n)}</strong>
        </div>
        <div class="badge-wrap">
          <span class="badge">${esc(n.t)}</span>
          ${n.f ? `<span class="badge">${esc(n.f)}</span>` : ''}
          <span class="badge mono">${fmtDb(n.db)}</span>
          ${n.ss ? '<span class="badge" style="color:var(--success);">Solo Safe</span>' : ''}
          ${n.mu ? '<span class="badge" style="color:var(--danger);">Muted</span>' : ''}
          ${n.ia ? '<span class="badge" style="color:var(--muted);">Inactive</span>' : ''}
          ${n.p ? `<span class="badge">Folder: ${esc(n.p)}</span>` : ''}
        </div>
        <div class="stat-grid mono">
          <div class="stat-box"><div style="color:var(--muted);">Input</div><div class="trunc" title="${esc(n.in || '—')}">${esc(n.in || '—')}</div></div>
          <div class="stat-box"><div style="color:var(--muted);">Output</div><div class="trunc" title="${esc(outsText)}">${esc(outsText)}</div></div>
        </div>
      </div>
      <div><div class="sec-lbl">Incoming Connections</div><div class="badge-wrap">${mkPills(inLinks, true)}</div></div>
      <div><div class="sec-lbl">Outgoing Connections</div><div class="badge-wrap">${mkPills(outLinks, false)}</div></div>
      ${n.g && n.g.length ? `<div><div class="sec-lbl">Groups</div><div class="badge-wrap">${n.g.map(g => `<span class="badge mono">${esc(g)}</span>`).join('')}</div></div>` : ''}
      <div>
        <div class="sec-lbl">Inserts (${insCount})</div>
        <div class="list-box">${insHtml || `<div style="padding:4px 0;color:var(--muted);">${emptyInsMsg}</div>`}</div>
      </div>
      <div>
        <div class="sec-lbl">Sends (${sndCount})</div>
        <div class="list-box">${sndHtml || `<div style="padding:4px 0;color:var(--muted);">${emptySndMsg}</div>`}</div>
      </div>
    `;
    inspectorBody.querySelectorAll('.jump-btn').forEach(btn => {
      btn.addEventListener('click', () => jumpToNode(btn.getAttribute('data-jump')));
    });
  }

  function jumpToNode(id) {
    const n = nodeMap.get(id);
    if (!n) return;
    if (!renderedNodes.has(id)) setView(n.r === 'vca' ? 'vca' : 'main');
    selectedId = id;
    updateHighlight();
    renderInspector(id);
    focusNode(id);
  }

  function setView(view) {
    currentView = ['main', 'sends', 'vca'].includes(view) ? view : 'main';
    selectedId = null;
    hoveredId = null;
    document.querySelectorAll('.view-tab').forEach(b => b.classList.toggle('active', b.getAttribute('data-view') === currentView));
    document.getElementById('mainToggles').classList.toggle('hidden', currentView !== 'main');
    document.getElementById('sendsToggles').classList.toggle('hidden', currentView !== 'sends');
    renderSummaryInspector();
    renderGraph();
  }

  function updateSendsFilterUI() {
    document.querySelectorAll('.sfilter-btn').forEach(b => b.classList.toggle('active', b.getAttribute('data-sfilter') === sendsFilter));
  }

  document.querySelectorAll('.view-tab').forEach(b => b.addEventListener('click', () => setView(b.getAttribute('data-view'))));
  document.querySelectorAll('.sfilter-btn').forEach(b => b.addEventListener('click', () => {
    sendsFilter = b.getAttribute('data-sfilter');
    updateSendsFilterUI();
    renderGraph();
  }));
  document.getElementById('chkSends').addEventListener('change', ev => { showAllSends = ev.target.checked; renderGraph(); });
  document.getElementById('chkSC').addEventListener('change', ev => { showSC = ev.target.checked; renderGraph(); });
  branchSelect.addEventListener('change', ev => { branchFilter = ev.target.value; updateHighlight(); });
  document.getElementById('btnZoomIn').addEventListener('click', () => { scale = Math.min(2.6, scale * 1.2); applyTransform(); });
  document.getElementById('btnZoomOut').addEventListener('click', () => { scale = Math.max(0.18, scale / 1.2); applyTransform(); });
  document.getElementById('btnFit').addEventListener('click', fitToView);
  document.getElementById('btnCloseInspector').addEventListener('click', () => inspector.classList.add('mobile-closed'));
  document.getElementById('btnTheme').addEventListener('click', () => {
    const cur = document.documentElement.getAttribute('data-theme');
    document.documentElement.setAttribute('data-theme', cur === 'dark' ? 'light' : 'dark');
  });

  document.getElementById('btnExportSvg').addEventListener('click', () => {
    const cs = getComputedStyle(document.documentElement);
    const clone = svg.cloneNode(true);
    clone.setAttribute('width', currentBounds.w);
    clone.setAttribute('height', currentBounds.h);
    clone.setAttribute('viewBox', `0 0 ${currentBounds.w} ${currentBounds.h}`);
    clone.querySelector('#panZoomGroup').setAttribute('transform', 'translate(0,0) scale(1)');
    const bg = elSvg('rect', { x: 0, y: 0, width: currentBounds.w, height: currentBounds.h, fill: cs.getPropertyValue('--bg').trim() || '#0b1120' });
    clone.insertBefore(bg, clone.firstChild);
    const style = document.createElementNS(SVG_NS, 'style');
    const vars = ['--bg','--content','--card','--border','--fg','--muted','--primary','--c-up','--c-down','--c-send','--c-vca','--c-sc']
      .map(v => `${v}:${cs.getPropertyValue(v).trim()};`).join('');
    style.textContent = document.querySelector('style').textContent + `\n:root{${vars}}`;
    clone.insertBefore(style, clone.firstChild);
    const blob = new Blob([new XMLSerializer().serializeToString(clone)], { type: 'image/svg+xml' });
    const a = document.createElement('a');
    const slug = (DATA.meta.title || 'routing').replace(/[^a-zA-Z0-9_-]+/g, '_').replace(/^_+|_+$/g, '') || 'routing';
    a.href = URL.createObjectURL(blob);
    a.download = `${slug}_${currentView}.svg`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  });

  const searchInput = document.getElementById('searchInput');
  const searchDropdown = document.getElementById('searchDropdown');
  searchInput.addEventListener('input', () => {
    const q = searchInput.value.trim().toLowerCase();
    if (!q) { searchDropdown.classList.add('hidden'); return; }
    const matches = DATA.nodes.filter(n =>
      n.n.toLowerCase().includes(q) ||
      (n.in && n.in.toLowerCase().includes(q)) ||
      (n.out && n.out.toLowerCase().includes(q)) ||
      (n.aout && n.aout.some(x => x.toLowerCase().includes(q))) ||
      (n.snd && n.snd.some(x => x[1].toLowerCase().includes(q))) ||
      (n.ins && n.ins.some(x => x[1].toLowerCase().includes(q) || (x[3] && x[3].toLowerCase().includes(q))))
    ).slice(0, 15);
    searchDropdown.innerHTML = matches.length
      ? matches.map(n => `<button data-pick="${esc(n.id)}" class="search-item"><span style="display:flex;align-items:center;gap:6px;min-width:0;"><span class="swatch" style="background:${safeColor(n.c)};"></span><span class="trunc">${esc(n.n)}</span></span><span class="mono" style="color:var(--muted);flex:0 0 auto;">${esc(n.t)}</span></button>`).join('')
      : '<div style="padding:8px 10px;color:var(--muted);">No matches</div>';
    searchDropdown.querySelectorAll('[data-pick]').forEach(btn => {
      btn.addEventListener('click', () => {
        jumpToNode(btn.getAttribute('data-pick'));
        searchDropdown.classList.add('hidden');
        searchInput.value = '';
      });
    });
    searchDropdown.classList.remove('hidden');
  });
  document.addEventListener('click', ev => {
    if (!searchInput.contains(ev.target) && !searchDropdown.contains(ev.target)) searchDropdown.classList.add('hidden');
  });

  viewport.addEventListener('mousedown', ev => {
    if (ev.button !== 0) return;
    dragging = true;
    dragMoved = false;
    viewport.classList.add('grabbing');
    dragStartX = ev.clientX; dragStartY = ev.clientY;
    dragOrigTx = tx; dragOrigTy = ty;
  });
  window.addEventListener('mousemove', ev => {
    if (!dragging) return;
    const dx = ev.clientX - dragStartX, dy = ev.clientY - dragStartY;
    if (Math.hypot(dx, dy) > 4) dragMoved = true;
    tx = dragOrigTx + dx;
    ty = dragOrigTy + dy;
    applyTransform();
  });
  window.addEventListener('mouseup', () => { dragging = false; viewport.classList.remove('grabbing'); });
  viewport.addEventListener('click', () => {
    if (dragMoved) { dragMoved = false; return; }
    if (selectedId) { selectedId = null; updateHighlight(); renderSummaryInspector(); }
  });
  viewport.addEventListener('dblclick', fitToView);
  viewport.addEventListener('wheel', ev => {
    ev.preventDefault();
    const rect = viewport.getBoundingClientRect();
    const mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
    const factor = ev.deltaY < 0 ? 1.12 : 1 / 1.12;
    const ns = Math.max(0.18, Math.min(2.8, scale * factor));
    tx = mx - (mx - tx) * (ns / scale);
    ty = my - (my - ty) * (ns / scale);
    scale = ns;
    applyTransform();
  }, { passive: false });
  window.addEventListener('resize', fitToView);

  updateSendsFilterUI();
  setView(currentView);
})();
"""

ROUTING_HTML_TEMPLATE = (
    "<!DOCTYPE html>\n"
    '<html lang="en">\n'
    "<head>\n"
    '  <meta charset="UTF-8" />\n'
    '  <meta name="viewport" content="width=device-width, initial-scale=1.0" />\n'
    "  <title>__TITLE__ — Routing Graph</title>\n"
    "  <style>\n"
    f"{_ROUTING_HTML_CSS}"
    "  </style>\n"
    "</head>\n"
    "<body>\n"
    f"{_ROUTING_HTML_BODY}"
    '  <script id="ptx-graph-data" type="application/json">__DATA_JSON__</script>\n'
    "  <script>\n"
    f"{_ROUTING_HTML_JS}"
    "  </script>\n"
    "</body>\n"
    "</html>\n"
)
