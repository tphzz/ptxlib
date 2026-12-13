"""Architectural boundary, zero-dependency, layer, and function-size guard tests for ``ptxlib``."""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = REPO_ROOT / "src" / "ptxlib"
MAX_FUNCTION_LINES = 80
MAX_INTERNAL_FUNCTION_PARAMS = 9

LAYER_RANK: dict[str, int] = {
    "_version": 0, "models": 0,
    "wav_probe": 1, "bwf_media": 1, "codec": 1, "units": 1, "writer_primitives": 1, "stock_plugins": 1,
    "trim_codecs": 1, "plugin_trim_reader": 1, "aax_catalog": 1, "tfx_presets": 1,
    "plugin_controls": 1, "_graph_html_template": 1,
    "timeline": 2, "arrangement": 2, "queries": 2, "graph_export": 2, "graph_html": 2,
    "plugin_decoders": 2, "parser_mixer": 2, "parser_timeline": 2, "legacy_parser": 2, "parser": 2,
    "writer_timing": 2, "writer_skeleton": 2, "writer_chunks": 2, "writer_blueprints": 2,
    "writer_index": 2, "writer_plugins": 2, "writer_midi": 2, "writer_specs": 2,
    "writer_media_mutations": 2, "writer_track_mutations": 2,
    "_document": 3, "lowlevel": 3, "plugin_trim": 3, "patcher": 3, "patch_tracks": 3,
    "patch_clips": 3, "patch_clip_ops": 3, "patch_session": 3, "patch_routing": 3,
    "patch_timing": 3, "patch_automation": 3, "patch_midi": 3, "patch_inserts": 3, "patch_media": 3,
    "patch_builder": 4, "writer": 4, "editor": 4, "builder": 4, "diagnostics": 4,
    "session": 5, "cli": 5, "__init__": 5,
}


def test_ptxlib_is_pure_stdlib_zero_dependencies() -> None:
    """Every module in src/ptxlib must import only Python stdlib or ptxlib itself."""
    stdlib = sys.stdlib_module_names
    violations: list[str] = []
    for path in sorted(PKG_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top not in stdlib and top != "ptxlib":
                        violations.append(f"{rel}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".", 1)[0]
                if top not in stdlib and top != "ptxlib":
                    violations.append(f"{rel}:{node.lineno} imports {node.module}")
    assert not violations, "Non-stdlib imports in ptxlib:\n" + "\n".join(violations)


def test_ptxlib_layer_boundaries_and_acyclic_imports() -> None:
    """Enforce L0..L5 layering and acyclicity across all ptxlib modules."""
    actual = {".".join(p.relative_to(PKG_DIR).with_suffix("").parts) for p in PKG_DIR.rglob("*.py")}
    unclassified = sorted(actual - set(LAYER_RANK))
    assert not unclassified, f"Unclassified ptxlib modules: {unclassified}"

    adj: dict[str, set[str]] = defaultdict(set)
    violations: list[str] = []
    for path in sorted(PKG_DIR.rglob("*.py")):
        mod = ".".join(path.relative_to(PKG_DIR).with_suffix("").parts)
        src_rank = LAYER_RANK[mod]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("ptxlib."):
                        targets.append(alias.name.split(".")[1])
            elif isinstance(node, ast.ImportFrom) and node.level > 0:
                if node.module:
                    targets.append(node.module.split(".", 1)[0])
                else:
                    targets.extend(a.name for a in node.names if a.name in LAYER_RANK)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and node.module.startswith("ptxlib."):
                targets.append(node.module.split(".")[1])
            for target in targets:
                if target in LAYER_RANK:
                    if target != mod:
                        adj[mod].add(target)
                    if LAYER_RANK[target] > src_rank:
                        violations.append(f"{mod}.py (L{src_rank}) -> .{target} (L{LAYER_RANK[target]}) at line {node.lineno}")
    assert not violations, "Layer boundary violations:\n" + "\n".join(violations)

    # DFS cycle check
    state: dict[str, int] = {}
    def _dfs(u: str) -> None:
        state[u] = 1
        for v in sorted(adj.get(u, ())):
            assert state.get(v, 0) != 1, f"Import cycle detected involving {u} -> {v}"
            if state.get(v, 0) == 0:
                _dfs(v)
        state[u] = 2

    for mod in sorted(LAYER_RANK):
        if state.get(mod, 0) == 0:
            _dfs(mod)


def test_function_size_and_internal_parameter_limits() -> None:
    """Keep all ptxlib production functions <= 80 lines and internal helpers <= 9 params."""
    size_violations: list[str] = []
    param_violations: list[str] = []
    for path in sorted(PKG_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            length = (node.end_lineno or node.lineno) - node.lineno + 1
            if length > MAX_FUNCTION_LINES:
                size_violations.append(f"{rel}::{node.name} = {length} lines (max {MAX_FUNCTION_LINES})")
            if node.name.startswith("_") and not (node.name.startswith("__") and node.name.endswith("__")):
                args = node.args
                positional = [a.arg for a in args.posonlyargs + args.args]
                if positional and positional[0] in ("self", "cls"):
                    positional = positional[1:]
                total = len(positional) + len(args.kwonlyargs) + (1 if args.vararg else 0) + (1 if args.kwarg else 0)
                if total > MAX_INTERNAL_FUNCTION_PARAMS:
                    param_violations.append(f"{rel}::{node.name} has {total} params (max {MAX_INTERNAL_FUNCTION_PARAMS})")
    assert not size_violations, "Functions over size ceiling:\n" + "\n".join(size_violations)
    assert not param_violations, "Internal helpers over param ceiling:\n" + "\n".join(param_violations)


def test_all_exports_sorted_and_resolvable() -> None:
    """Verify ptxlib.__all__ is strictly sorted and every exported symbol resolves."""
    import ptxlib

    assert ptxlib.__all__ == sorted(ptxlib.__all__)
    assert len(ptxlib.__all__) == len(set(ptxlib.__all__))
    for name in ptxlib.__all__:
        assert hasattr(ptxlib, name), f"Missing export in ptxlib: {name}"
