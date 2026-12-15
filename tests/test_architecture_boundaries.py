"""Architectural boundary, zero-dependency, layer, private-import, and function-size guard tests for ``ptxlib``."""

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
    # L0 (rank 0): Package metadata & pure domain models / protocols / exceptions
    "_version": 0,
    "_core.__init__": 0,
    "_core.models": 0,
    # L1 (rank 1): Binary codecs, safe I/O, units, audio media, plugin/preset specs
    "_core.io": 1,
    "_core.codec": 1,
    "_core.units": 1,
    "_core.audio_media": 1,
    "_core.stock_plugins": 1,
    "_core.plugin_controls": 1,
    "_core.trim_codecs": 1,
    "_core.plugin_trim_reader": 1,
    "_core.aax_catalog": 1,
    "_core.tfx_presets": 1,
    "_core.graph_html_template": 1,
    # L2R (rank 2): Read-only parsing, timeline, arrangement, queries, relink, routing graphs
    "_parsing.__init__": 2,
    "_parsing.timeline": 2,
    "_parsing.arrangement": 2,
    "_parsing.queries": 2,
    "_parsing.relink": 2,
    "_parsing.graph_export": 2,
    "_parsing.graph_html": 2,
    "_parsing.plugin_decoders": 2,
    "_parsing.parser_mixer": 2,
    "_parsing.parser_timeline": 2,
    "_parsing.legacy_parser": 2,
    "_parsing.parser": 2,
    # L2W (rank 3): Binary chunk serializers, blueprints, 0x0002 index, table mutators
    "_writing.__init__": 3,
    "_writing.primitives": 3,
    "_writing.timing": 3,
    "_writing.chunks": 3,
    "_writing.blueprints": 3,
    "_writing.index": 3,
    "_writing.plugins": 3,
    "_writing.midi": 3,
    "_writing.skeleton": 3,
    "_writing.media_mutations": 3,
    "_writing.track_mutations": 3,
    "_writing.specs": 3,
    # L3 (rank 4): Validated buffer patchers & track lifecycle kernel
    "_patching.__init__": 4,
    "_patching.document": 4,
    "_patching.audio_lanes": 4,
    "_patching.tracks": 4,
    "_patching.groups": 4,
    "_patching.layout": 4,
    "_patching.routing": 4,
    "_patching.clips": 4,
    "_patching.clip_ops": 4,
    "_patching.session": 4,
    "_patching.timing": 4,
    "_patching.automation": 4,
    "_patching.midi": 4,
    "_patching.inserts": 4,
    "_patching.media": 4,
    "_patching.plugin_trim": 4,
    # L4 (rank 5): High-level orchestration workflows
    "patch_builder": 5,
    "writer": 5,
    "editor": 5,
    "builder": 5,
    "diagnostics": 5,
    # L5 (rank 6): Curated public facades & CLI
    "session": 6,
    "constants": 6,
    "patches": 6,
    "lowlevel": 6,
    "cli": 6,
    "__init__": 6,
}


def _resolve_module_key(candidate: str) -> str | None:
    if candidate in LAYER_RANK:
        return candidate
    if f"{candidate}.__init__" in LAYER_RANK:
        return f"{candidate}.__init__"
    return None


def _resolve_import_targets(mod: str, node: ast.AST) -> list[str]:
    pkg_parts = mod.split(".")[:-1]
    targets: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name.startswith("ptxlib."):
                resolved = _resolve_module_key(alias.name[len("ptxlib.") :])
                if resolved is not None:
                    targets.append(resolved)
    elif isinstance(node, ast.ImportFrom) and node.level > 0:
        up = node.level - 1
        assert up <= len(pkg_parts), f"Relative import escapes ptxlib in {mod} at line {node.lineno}"
        base_parts = pkg_parts[: len(pkg_parts) - up] if up else list(pkg_parts)
        if node.module:
            cand = ".".join([*base_parts, *node.module.split(".")])
            resolved = _resolve_module_key(cand)
            if resolved is not None:
                targets.append(resolved)
            for alias in node.names:
                sub = _resolve_module_key(f"{cand}.{alias.name}")
                if sub is not None:
                    targets.append(sub)
        else:
            for alias in node.names:
                cand = ".".join([*base_parts, alias.name])
                resolved = _resolve_module_key(cand)
                if resolved is not None:
                    targets.append(resolved)
    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and node.module.startswith("ptxlib."):
        cand = node.module[len("ptxlib.") :]
        resolved = _resolve_module_key(cand)
        if resolved is not None:
            targets.append(resolved)
        for alias in node.names:
            sub = _resolve_module_key(f"{cand}.{alias.name}")
            if sub is not None:
                targets.append(sub)
    return targets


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
    """Enforce 7-tier L0..L5 layering and strict acyclicity across all ptxlib modules."""
    actual = {".".join(p.relative_to(PKG_DIR).with_suffix("").parts) for p in PKG_DIR.rglob("*.py")}
    unclassified = sorted(actual - set(LAYER_RANK))
    stale = sorted(set(LAYER_RANK) - actual)
    assert not unclassified, f"Unclassified ptxlib modules: {unclassified}"
    assert not stale, f"Stale entries in LAYER_RANK: {stale}"

    adj: dict[str, set[str]] = defaultdict(set)
    violations: list[str] = []
    for path in sorted(PKG_DIR.rglob("*.py")):
        mod = ".".join(path.relative_to(PKG_DIR).with_suffix("").parts)
        src_rank = LAYER_RANK[mod]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            for target in _resolve_import_targets(mod, node):
                if target != mod:
                    adj[mod].add(target)
                if LAYER_RANK[target] > src_rank:
                    violations.append(
                        f"{mod} (rank {src_rank}) -> {target} (rank {LAYER_RANK[target]}) at line {getattr(node, 'lineno', 0)}"
                    )
    assert not violations, "Layer boundary violations:\n" + "\n".join(violations)

    # DFS cycle check across full resolved module graph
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


def test_no_cross_module_private_imports() -> None:
    """No module in src/ptxlib may import ``_``-prefixed symbols from another module."""
    violations: list[str] = []
    for path in sorted(PKG_DIR.rglob("*.py")):
        mod = ".".join(path.relative_to(PKG_DIR).with_suffix("").parts)
        pkg_parts = mod.split(".")[:-1]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            is_internal = node.level > 0 or (node.module is not None and node.module.startswith("ptxlib"))
            if not is_internal:
                continue
            if node.module == "_version":
                continue
            up = max(0, node.level - 1)
            base_parts = pkg_parts[: len(pkg_parts) - up] if (node.level > 0 and up) else (list(pkg_parts) if node.level > 0 else [])
            for alias in node.names:
                if not alias.name.startswith("_") or alias.name == "__version__":
                    continue
                cand_parts = [*base_parts, *(node.module.split(".") if node.module else ()), alias.name]
                if not node.level and cand_parts and cand_parts[0] == "ptxlib":
                    cand_parts = cand_parts[1:]
                if _resolve_module_key(".".join(cand_parts)) is not None:
                    continue
                violations.append(f"{rel}:{node.lineno} imports private symbol {alias.name!r} from {node.module or '.'!r}")
    assert not violations, "Cross-module private symbol imports:\n" + "\n".join(violations)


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
    """Verify __all__ is strictly sorted, unique, and resolvable on all four public facades."""
    import ptxlib
    import ptxlib.constants
    import ptxlib.lowlevel
    import ptxlib.patches

    for mod in (ptxlib, ptxlib.constants, ptxlib.patches, ptxlib.lowlevel):
        exports = mod.__all__
        assert exports == sorted(exports), f"{mod.__name__}.__all__ is not strictly sorted"
        assert len(exports) == len(set(exports)), f"{mod.__name__}.__all__ contains duplicates"
        for name in exports:
            assert hasattr(mod, name), f"Missing export in {mod.__name__}: {name}"

    assert ptxlib.PtxBuffer is ptxlib.lowlevel.PtxBuffer
    assert ptxlib.__version__ == "0.3.1"
