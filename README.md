# ptxlib

Pure-Python, zero-dependency library and CLI for reading, analyzing, patching, synthesizing, and graphing Pro Tools `.ptx` / `.ptxt` binary sessions.

## Features

- **Zero third-party dependencies** (`requires-python >= 3.11`, pure stdlib): installs cleanly anywhere and runs in-memory on servers or client-side in the browser via **Pyodide (WebAssembly)**.
- **Session inspection (`PtxSession`):** Tracks, folders, I/O & bus routing, sends, inserts, sidechains, VCAs, Mix/Edit groups, markers, tempo/meter maps, clips, fades, MIDI, and automation lanes.
- **Routing graph exports:** Deterministic, topology-driven interactive offline **HTML** (`export_routing_html` + JSON schema via `build_routing_html_payload`), **Mermaid**, **GraphML**, and **JSON**.
- **AAX `0x1038` state readers & decoders:** Generic subchunk & container readers (`elck`, JUCE `VC2!` XML, `ZIP `+JSON, `FFBS` float arrays), extensible plugin decoder registry (`decode_plugin_insert`, `register_plugin_decoder`), and deterministic `insert_state_hash()`.
- **Validated offline patching & synthesis:** Fluent `PtxSessionEditor`, `PtxPatchBuilder`, `PtxSessionBuilder`, deterministic track positioning (`insert_before`, `insert_after`, `folder_position`), folder-aware track moving/reordering (`move_track`, `reorder_tracks`), byte-exact insert cloning, Slot A trim gain patching, and `0x0002` offset-directory verification.
- **Built-in CLI (`ptxlib`):** `info`, `graph`, `plugins`, `diff`, and immutable-source `patch`.

## Installation

Requires Python 3.11+ (zero third-party dependencies, no `git` required when installing from release archives).

### Global CLI Tool (Recommended)

Install `ptxlib` once into an isolated environment so the `ptxlib` command is available from any directory:

```bash
# Using uv (recommended)
uv tool install "ptxlib @ https://github.com/tphzz/ptxlib/archive/refs/tags/v0.2.0.zip"

# Using pipx
pipx install "https://github.com/tphzz/ptxlib/archive/refs/tags/v0.2.0.zip"
```

*(If `uv` notes that its tool bin directory is not on your `PATH`, run `uv tool update-shell` once and reopen your terminal.)*

Or run without installing via `uvx`:

```bash
uvx --from "https://github.com/tphzz/ptxlib/archive/refs/tags/v0.2.0.zip" ptxlib --help
```

### Python Library

```bash
# Into your active virtual environment (or add --user for a user install)
pip install "ptxlib @ https://github.com/tphzz/ptxlib/archive/refs/tags/v0.2.0.zip"
```

Or pin it in `pyproject.toml`:

```toml
dependencies = [
    "ptxlib @ https://github.com/tphzz/ptxlib/archive/refs/tags/v0.2.0.zip",
]
```

To track the latest `main` branch instead of a release tag, use `"git+https://github.com/tphzz/ptxlib.git"`.

## Quick Start

```python
from pathlib import Path
from ptxlib import PtxSession, build_routing_html_payload, export_routing_html

sess = PtxSession.open("MixTemplate.ptx")
print(sess.info.sample_rate, len(sess.tracks))

# Deterministic self-contained interactive HTML Signal Flow Explorer
Path("routing.html").write_text(sess.to_routing_html(), encoding="utf-8")

# Or structured JSON payload for custom web frontends / Pyodide
payload = build_routing_html_payload(sess)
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

# Immutable-source offline patch (creates MixTemplate_updated.ptx, never modifies source)
ptxlib patch MixTemplate.ptx recipe.json --suffix updated
```

## AI Agent Skill

A companion portable Agent Skill (`ptx-assistant`) for Claude Code, OpenCode, Antigravity, and Codex is available in [tphzz/tphzz-skills](https://github.com/tphzz/tphzz-skills):

```bash
npx skills add tphzz/tphzz-skills
```

## License

MIT — see [LICENSE](LICENSE).
