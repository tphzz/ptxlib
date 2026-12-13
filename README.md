# ptxlib

Pure-Python, zero-dependency library and CLI for reading, analyzing, patching, synthesizing, and graphing Pro Tools `.ptx` / `.ptxt` (plus legacy `.pts` / `.ptf`) binary sessions.

## Features

- **Zero third-party dependencies** (`requires-python >= 3.11`, pure stdlib): installs cleanly anywhere and runs in-memory on servers or client-side in the browser via **Pyodide (WebAssembly)**.
- **Session inspection (`PtxSession`):** Tracks, folders, I/O & bus routing, sends, inserts, sidechains, VCAs, Mix/Edit groups, markers, tempo/meter/key-signature rulers, clips, fades, MIDI, video, and automation lanes across Pro Tools 5–2026.
- **Routing graph exports:** Deterministic, topology-driven interactive offline **HTML** (`export_routing_html` + JSON schema via `build_routing_html_payload`), **Mermaid**, **GraphML**, and **JSON**.
- **AAX `0x1038` state readers & decoders:** Generic subchunk & container readers (`elck`, JUCE `VC2!` XML, `ZIP `+JSON, `FFBS` float arrays), extensible plugin decoder registry (`decode_plugin_insert`, `register_plugin_decoder`), and deterministic `insert_state_hash()`.
- **Validated single-pass offline patching & synthesis:** Fluent `PtxSessionEditor` (full write parity including adding all 8 Pro Tools track types via `add_track` / `add_audio_track` / `add_aux_track` / `add_routing_folder` / `add_basic_folder` / `add_midi_track` / `add_instrument_track` / `add_vca_track` / `add_master_track`, plus `TrackEditor.set_slot_a_trim(...)`), `PtxPatchBuilder`, `PtxSessionBuilder`, deterministic track positioning (`before`, `after`, `at_index`, `folder_position`), folder-aware moving/reordering (`move_track`, `reorder_tracks`), byte-exact insert cloning, and `0x0002` offset-directory verification.
- **Built-in CLI (`ptxlib`):** `info`, `graph`, `plugins`, `diff`, `decrypt`, `gen-missing`, and immutable-source single-pass `patch`.

## Installation

Requires Python 3.11+ (zero third-party dependencies, no `git` required when installing from release archives).

### Global CLI Tool (Recommended)

Install `ptxlib` once into an isolated environment so the `ptxlib` command is available from any directory:

```bash
# Using uv (recommended)
uv tool install "ptxlib @ https://github.com/tphzz/ptxlib/archive/refs/tags/v0.3.0.zip"

# Using pipx
pipx install "ptxlib @ https://github.com/tphzz/ptxlib/archive/refs/tags/v0.3.0.zip"
```

*(If `uv` notes that its tool bin directory is not on your `PATH`, run `uv tool update-shell` once and reopen your terminal.)*

Or run without installing via `uvx`:

```bash
uvx --from "https://github.com/tphzz/ptxlib/archive/refs/tags/v0.3.0.zip" ptxlib --help
```

### Python Library

```bash
# Into your active virtual environment (or add --user for a user install)
pip install "ptxlib @ https://github.com/tphzz/ptxlib/archive/refs/tags/v0.3.0.zip"
```

Or pin it in `pyproject.toml`:

```toml
dependencies = [
    "ptxlib @ https://github.com/tphzz/ptxlib/archive/refs/tags/v0.3.0.zip",
]
```

To track the latest `main` branch instead of a release tag, use `"git+https://github.com/tphzz/ptxlib.git"`.

## Public API Namespaces (`0.3.0`)

`ptxlib` exposes four curated public namespaces:

- **`ptxlib`** — High-level entry points (`PtxSession`, `PtxSessionEditor`, `PtxSessionBuilder`, `PtxSessionSpec`, `PtxPatchBuilder`, `PtxBuffer`), typed domain models, units/timecode helpers, query/routing/plugin-decoder helpers, and diagnostics (`diff_ptx_sessions`, `diff_ptx_chunks`, `relink_check`, `verify_directory_0002`, `rebuild_directory_0002`).
- **`ptxlib.constants`** — Format lookup tables, color palettes (`PT12_COLOR_PALETTE`, `COLOR_NAME_MAP`), `TRACK_FORMAT_MAP`, `STOCK_AVID_PLUGINS`, and `SLOT_A_TRIM_SPECS`.
- **`ptxlib.patches`** — Standalone validated bytes-to-bytes `patch_*` functions (`patch_add_tracks`, `patch_move_track`, `patch_slot_a_trim_gains`, `apply_atomic_ptx_patch`, etc.).
- **`ptxlib.lowlevel`** — Binary Z-chunk codecs, `0x0002` index builders, crypto primitives (`decrypt_ptx`, `encrypt_ptx`), chunk serializers, and `PtxBuffer`.

### Migrating from `0.2.0` to `0.3.0`

- Top-level `from ptxlib import patch_*` moved to `from ptxlib.patches import patch_*` (or prefer `with sess.edit() as ed:` via `PtxSessionEditor`).
- Top-level binary format constants (e.g. `PT12_COLOR_PALETTE`, `TRACK_FORMAT_MAP`, `FPS_CODE_MAP`, `STOCK_AVID_PLUGINS`) moved to `ptxlib.constants`.
- Low-level Z-chunk/crypto/serializer helpers (e.g. `decrypt_ptx`, `encrypt_ptx`, `iter_top_chunks`, `build_index_0002_from_scratch`) moved to `ptxlib.lowlevel`.
- Internal implementation modules were organized into private subpackages (`_core`, `_parsing`, `_writing`, `_patching`); import from the four public namespaces above instead of private submodules.

## Quick Start

```python
from pathlib import Path
from ptxlib import PtxSession, build_routing_html_payload

sess = PtxSession.open("MixTemplate.ptx")
print(sess.info.sample_rate, len(sess.tracks))

# Deterministic self-contained interactive HTML Signal Flow Explorer
Path("routing.html").write_text(sess.to_routing_html(), encoding="utf-8")

# Or structured JSON payload for custom web frontends / Pyodide
payload = build_routing_html_payload(sess)

# Transactional single-pass edit (including adding tracks & Slot A Trim)
with sess.edit() as ed:
    stem = ed.add_bus("PercStem", format="Stereo")
    perc = ed.add_routing_folder("PERC", format="Stereo", output=stem, color="orange")
    ed.add_audio_track("Shaker", format="Mono", folder=perc, output=stem).set_volume(-4.0)
    ed.track("MixBus").set_slot_a_trim(-1.5)
    ed.save("MixTemplate_updated.ptx")
```

## CLI Usage

```bash
# Session summary & 0x0002 structural integrity
ptxlib info MixTemplate.ptx

# Self-contained offline HTML Signal Flow Explorer (html is the default format)
ptxlib graph MixTemplate.ptx -o routing.html
ptxlib graph MixTemplate.ptx --format mermaid --no-sends -o routing_main.mmd
ptxlib graph MixTemplate.ptx --format graphml -o routing.graphml
ptxlib graph MixTemplate.ptx --format json --focus "MIX BUS" -o mix_focus.json

# Inspect decoded AAX plugin states & identical-state clusters
ptxlib plugins MixTemplate.ptx
ptxlib plugins MixTemplate.ptx --plugin "Pro-Q 4" --diffs-only

# Semantic + multi-subchunk state-hash + top-level chunk diff
ptxlib diff MixTemplate_v1.ptx MixTemplate_v2.ptx

# Immutable-source single-pass offline patch (creates MixTemplate_updated.ptx, never modifies source)
ptxlib patch MixTemplate.ptx recipe.json --suffix updated
```

## AI Agent Skill

A companion portable Agent Skill (`ptx-assistant`) for Claude Code, OpenCode, Antigravity, and Codex is available in [tphzz/tphzz-skills](https://github.com/tphzz/tphzz-skills):

```bash
npx skills add tphzz/tphzz-skills
```

## License

MIT — see [LICENSE](LICENSE).
