# ptxlib

Pure-Python, zero-dependency library and CLI for reading, analyzing, patching, synthesizing, and graphing Pro Tools `.ptx` / `.ptxt` binary sessions.

## Features

- **Zero third-party dependencies** (`requires-python >= 3.11`, pure stdlib): installs cleanly anywhere and runs in-memory on servers or client-side in the browser via **Pyodide (WebAssembly)**.
- **Session inspection (`PtxSession`):** Tracks, folders, I/O & bus routing, sends, inserts, sidechains, VCAs, Mix/Edit groups, markers, tempo/meter maps, clips, fades, MIDI, and automation lanes.
- **Routing graph exports:** Deterministic, topology-driven interactive offline **HTML** (`export_routing_html` + JSON schema via `build_routing_html_payload`), **Mermaid**, **GraphML**, and **JSON**.
- **AAX `0x1038` state readers & decoders:** Generic subchunk & container readers (`elck`, JUCE `VC2!` XML, `ZIP `+JSON, `FFBS` float arrays), extensible plugin decoder registry (`decode_plugin_insert`, `register_plugin_decoder`), and deterministic `insert_state_hash()`.
- **Validated offline patching & synthesis:** Fluent `PtxSessionEditor`, `PtxPatchBuilder`, `PtxSessionBuilder`, byte-exact insert cloning, Slot A trim gain patching, and `0x0002` offset-directory verification.
- **Built-in CLI (`ptxlib`):** `info`, `graph`, `plugins`, `diff`, and immutable-source `patch`.

## Installation

```bash
pip install "ptxlib @ git+https://github.com/tphzz/ptxlib.git@v0.1.0"
```

## Quick Start

```python
from pathlib import Path
from ptxlib import PtxSession, build_routing_html_payload, export_routing_html

sess = PtxSession.open("MixTemplate.ptx")
print(sess.info.sample_rate, len(sess.tracks))

# Deterministic self-contained interactive HTML routing graph
Path("routing.html").write_text(sess.to_routing_html(), encoding="utf-8")

# Or structured JSON payload for custom web frontends / Pyodide
payload = build_routing_html_payload(sess)
```

## CLI Usage

```bash
ptxlib info MixTemplate.ptx
ptxlib graph MixTemplate.ptx --format html -o routing.html
ptxlib plugins MixTemplate.ptx --diffs-only
ptxlib diff MixTemplate_v1.ptx MixTemplate_v2.ptx
ptxlib patch MixTemplate.ptx recipe.json --suffix updated
```

## License

MIT — see [LICENSE](LICENSE).
