"""Command-line interface for inspecting, graphing, diffing, and safely patching Pro Tools ``.ptx`` files (L5)."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from ._document import UNSET as _UNSET
from .codec import atomic_write_bytes, decrypt_pt_legacy, decrypt_ptx, read_file_bounded
from .diagnostics import diff_ptx_chunks, generate_missing_audio, verify_directory_0002
from .editor import TrackEditor
from .graph_export import (
    _filter_graph_focus,
    build_routing_graph,
    export_routing_graphml,
    export_routing_json,
    export_routing_mermaid,
)
from .graph_html import RoutingHtmlView, export_routing_html
from .models import PtxNotFoundError, PtxTrack, PtxValidationError
from .patch_tracks import patch_deselect_all_tracks
from .patcher import patch_slot_a_trim_gains
from .plugin_decoders import decode_plugin_insert, insert_state_hash
from .session import PtxSession, PtxSessionEditor
from .units import parse_color_index
from .writer import OfflineNonAudioTrackRequest, OfflinePtxWriteRequest, build_offline_ptx_bytes

_KNOWN_RECIPE_KEYS: frozenset[str] = frozenset({
    "suffix", "description", "deselect_all_tracks", "window_view",
    "add_buses", "rename_buses", "add_tracks", "tracks", "sends",
    "inserts", "groups", "reorder_tracks", "remove_tracks", "cascade_folder_children",
})


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _format_db(val: float | None) -> str:
    if val is None or not math.isfinite(val):
        return "-"
    if val <= -140.0:
        return "-inf"
    if abs(val) < 0.05:
        return "0.0"
    return f"{val:+.1f}"


def _slugify(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-") or "patched"


def _cmd_info(args: argparse.Namespace) -> int:
    ptx_path: Path = args.ptx_path
    sess = PtxSession.open(ptx_path)
    chk = verify_directory_0002(ptx_path)
    info = sess.info
    sha = _sha256_file(ptx_path)
    summary = {
        "file": ptx_path.name,
        "sha256": sha,
        "protools_version": info.protools_version,
        "sample_rate": info.sample_rate,
        "bit_depth": info.bit_depth,
        "tempo_bpm": info.tempo_bpm,
        "tracks": len(sess.tracks),
        "track_types": dict(Counter(t.track_type for t in sess.tracks)),
        "inserts": sum(len(t.inserts) for t in sess.tracks),
        "sends": sum(len(t.sends) for t in sess.tracks),
        "groups": len(sess.groups),
        "signal_paths": len(sess.signal_paths),
        "directory_0002_valid": chk.is_valid,
        "warnings": list(sess.warnings),
    }
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0
    print(f"File: {summary['file']} (sha256={sha[:12]})")
    print(f"  Pro Tools: {info.protools_version} | {info.sample_rate} Hz / {info.bit_depth}-bit | {info.tempo_bpm} BPM")
    print(f"  Tracks: {summary['tracks']} {summary['track_types']} | Inserts: {summary['inserts']} | Sends: {summary['sends']}")
    print(f"  0x0002 valid: {chk.is_valid} | Warnings: {len(sess.warnings)}")
    return 0


def _cmd_graph(args: argparse.Namespace) -> int:
    ptx_path: Path = args.ptx_path
    out_path: Path | None = args.out
    if out_path is not None and out_path.resolve() == ptx_path.resolve():
        raise ValueError(f"Refusing to overwrite source .ptx file with graph output: {ptx_path}")

    sess = PtxSession.open(ptx_path)
    fmt: str = args.format
    focus: list[str] | None = args.focus or None
    inc_sends = not args.no_sends
    inc_vcas = True if fmt in ("html", "graphml", "json") and not args.no_vcas else args.include_vcas

    if fmt == "html":
        view: RoutingHtmlView = args.view
        output = export_routing_html(
            sess, title=args.title or ptx_path.name,
            include_sends=inc_sends, include_sidechains=inc_sends, include_vcas=inc_vcas,
            default_view=view, focus_tracks=focus,
        )
    elif fmt == "mermaid":
        output = export_routing_mermaid(
            sess, include_sends=inc_sends, include_sidechains=inc_sends,
            include_vcas=args.include_vcas and not args.no_vcas, focus_tracks=focus,
        )
    else:
        graph = build_routing_graph(
            sess, include_sends=inc_sends, include_sidechains=inc_sends,
            include_vcas=inc_vcas, include_folders=(fmt == "json"),
        )
        if focus:
            graph = _filter_graph_focus(graph, focus)
        output = export_routing_graphml(graph) if fmt == "graphml" else export_routing_json(graph)

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(out_path, output.encode("utf-8"))
        print(f"Wrote {fmt} routing graph to: {out_path}")
    else:
        print(output, end="")
    return 0


def _cmd_plugins(args: argparse.Namespace) -> int:
    sess = PtxSession.open(args.ptx_path)
    needles = [p.lower() for p in (args.plugin or ())]
    track_needle = args.track.lower() if args.track else None
    records: list[dict[str, Any]] = []
    for trk in sess.tracks:
        if track_needle and track_needle not in trk.name.lower():
            continue
        for ins in trk.inserts:
            pname = ins.plugin_name or ins.fourcc or ""
            if needles and not any(n in pname.lower() for n in needles):
                continue
            records.append({
                "track": trk.name,
                "slot": ins.slot,
                "plugin": pname,
                "is_active": ins.is_active,
                "is_bypassed": ins.is_bypassed,
                "sidechain": ins.sidechain.name if ins.sidechain else None,
                "state_hash": insert_state_hash(ins),
                "decoded": decode_plugin_insert(ins),
            })

    by_plug: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        by_plug[rec["plugin"]].append(rec)
    if args.diffs_only:
        differing = {plug for plug, items in by_plug.items() if len({it["state_hash"] for it in items}) > 1}
        records = [r for r in records if r["plugin"] in differing]
        by_plug = {plug: items for plug, items in by_plug.items() if plug in differing}

    if args.json:
        print(json.dumps(records, indent=2))
        return 0
    for plug, items in sorted(by_plug.items()):
        by_hash: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            by_hash[it["state_hash"]].append(it)
        print(f"## {plug} ({len(items)} instances, {len(by_hash)} distinct states)")
        for h, grp in sorted(by_hash.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            locs = ", ".join(f"{x['track']}:{x['slot']}" for x in grp)
            print(f"  - {len(grp)}x {h} ({locs}): {grp[0]['decoded']}")
    return 0


def _track_sig(trk: PtxTrack) -> dict[str, Any]:
    return {
        "index": trk.index,
        "type": trk.track_type,
        "parent": trk.parent_folder_name,
        "input": trk.input_path.name if trk.input_path else None,
        "output": trk.main_output.name if trk.main_output else None,
        "volume_db": _format_db(trk.volume_db),
        "solo_safe": trk.is_solo_safe,
        "muted": trk.is_muted,
        "inactive": trk.is_inactive,
        "inserts": {
            i.slot: (i.plugin_name or i.fourcc, i.is_active, i.is_bypassed, i.sidechain.name if i.sidechain else None, insert_state_hash(i))
            for i in trk.inserts
        },
        "sends": {
            s.slot: (s.destination.name if s.destination else None, _format_db(s.volume_db), s.is_pre_fader, s.is_muted, s.is_active)
            for s in trk.sends
        },
    }


def _cmd_diff(args: argparse.Namespace) -> int:
    sa, sb = PtxSession.open(args.base_ptx), PtxSession.open(args.target_ptx)
    ta = {t.name: _track_sig(t) for t in sa.tracks}
    tb = {t.name: _track_sig(t) for t in sb.tracks}
    changed = {
        nm: {k: {"before": ta[nm][k], "after": tb[nm][k]} for k in ta[nm] if ta[nm][k] != tb[nm][k]}
        for nm in sorted(set(ta) & set(tb)) if ta[nm] != tb[nm]
    }
    chunks = [
        {"type": f"0x{d.tag:04x}", "delta": d.delta_bytes}
        for d in diff_ptx_chunks(args.base_ptx, args.target_ptx)
    ]
    report = {
        "added_tracks": sorted(set(tb) - set(ta)),
        "removed_tracks": sorted(set(ta) - set(tb)),
        "changed_tracks": changed,
        "changed_chunks": chunks,
    }
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    print(f"Added: {report['added_tracks']} | Removed: {report['removed_tracks']} | Modified tracks: {len(changed)}")
    for nm, fields in changed.items():
        print(f"  {nm}: {', '.join(sorted(fields))}")
    print(f"Changed top-level chunks: {len(chunks)}")
    return 0


def _resolve_recipe_color_index(op: Mapping[str, Any], colors_by_track_lc: Mapping[str, int]) -> int | None:
    keys_set = [k for k in ("color", "color_index", "color_from_track") if k in op and op[k] is not None]
    if len(keys_set) > 1:
        raise PtxValidationError(
            f"Track {op.get('track')!r}: specify at most one of color, color_index, or color_from_track"
        )
    if not keys_set:
        return None
    key = keys_set[0]
    if key == "color_from_track":
        ref = str(op["color_from_track"]).strip()
        ref_lc = ref.lower()
        if ref_lc not in colors_by_track_lc:
            raise PtxNotFoundError(f"color_from_track reference {ref!r} not found")
        return colors_by_track_lc[ref_lc]
    return parse_color_index(op[key])


def _build_add_track_requests(
    base_sess: PtxSession, add_ops: Sequence[Mapping[str, Any]],
) -> tuple[OfflineNonAudioTrackRequest, ...]:
    colors_lc = {t.name.lower(): t.color_index for t in base_sess.tracks}
    out: list[OfflineNonAudioTrackRequest] = []
    for op in add_ops:
        c_idx = _resolve_recipe_color_index(op, colors_lc)
        resolved_color = 0xFFFE if c_idx is None else c_idx
        colors_lc[str(op["track"]).lower()] = resolved_color
        out.append(
            OfflineNonAudioTrackRequest(
                track_name=op["track"],
                track_type=op["track_type"],
                channels=op.get("channels"),
                track_format=op.get("format"),
                parent_folder_name=op.get("parent_folder"),
                output_bus_name=op.get("output"),
                color_index=resolved_color,
                is_folder_open=bool(op.get("is_folder_open", True)),
                insert_before=op.get("insert_before"),
                insert_after=op.get("insert_after"),
                folder_position="start" if op.get("folder_position") is None else op["folder_position"],
            )
        )
    return tuple(out)


def _apply_recipe(source_path: Path, recipe: dict[str, Any]) -> tuple[bytes, list[str]]:
    raw = read_file_bounded(source_path, label=".ptx file")
    base_sess = PtxSession.from_bytes(raw)
    orig_warnings = list(base_sess.warnings)
    donor_cache: dict[str, PtxSession] = {}

    def _donor(path_str: str | None) -> PtxSession | None:
        if not path_str:
            return None
        p = Path(path_str)
        if not p.is_absolute():
            p = (source_path.parent / p).resolve()
        key = str(p)
        if key not in donor_cache:
            donor_cache[key] = PtxSession.open(p)
        return donor_cache[key]

    add_ops = recipe.get("add_tracks", ())
    if add_ops:
        extra = _build_add_track_requests(base_sess, add_ops)
        req = OfflinePtxWriteRequest(
            sample_rate=base_sess.info.sample_rate or 48000, bit_depth=base_sess.info.bit_depth or 24,
            extra_tracks=extra, deselect_all_tracks=bool(recipe.get("deselect_all_tracks", True)),
        )
        raw, _ = build_offline_ptx_bytes(raw, req)

    slot_a_trims: dict[str, float] = {}
    sess = PtxSession.from_bytes(raw)
    with sess.edit() as ed:
        _apply_editor_recipe_ops(ed, recipe, _donor, slot_a_trims)
        out_bytes = ed.to_bytes()
    if recipe.get("deselect_all_tracks") and not add_ops:
        out_bytes, _ = patch_deselect_all_tracks(out_bytes)
    if slot_a_trims:
        out_bytes, _ = patch_slot_a_trim_gains(out_bytes, slot_a_trims)
    return out_bytes, orig_warnings


def _apply_track_recipe_op(
    ed: PtxSessionEditor,
    op: Mapping[str, Any],
    colors_lc: dict[str, int],
    slot_a_trims: dict[str, float],
) -> None:
    tr = ed.track(op["track"])
    old_lc = tr.name.lower()
    resolved_name = str(op["rename"]) if "rename" in op else tr.name
    if "rename" in op:
        old_name = tr.name
        tr.rename(op["rename"])
        if old_lc in colors_lc:
            colors_lc[resolved_name.lower()] = colors_lc.pop(old_lc)
        if old_name in slot_a_trims:
            slot_a_trims[resolved_name] = slot_a_trims.pop(old_name)
    if "volume_db" in op:
        tr.set_volume(float(op["volume_db"]))
    if "solo_safe" in op:
        tr.set_solo_safe(bool(op["solo_safe"]))
    if "height" in op:
        tr.set_height(op["height"])
    c_idx = _resolve_recipe_color_index(op, colors_lc)
    if c_idx is not None:
        tr.set_color(c_idx)
        colors_lc[resolved_name.lower()] = c_idx
    if "hidden" in op:
        tr.set_hidden(bool(op["hidden"]))
    if "inactive" in op:
        tr.set_inactive(bool(op["inactive"]))
    if "input" in op:
        tr.clear_input() if op["input"] is None else tr.set_input(op["input"])
    if "output" in op:
        tr.set_output(op["output"])
    move_before = op.get("move_before")
    move_after = op.get("move_after")
    if move_before is not None and move_after is not None:
        raise PtxValidationError(f"Track {resolved_name!r}: specify either move_before or move_after, not both")
    if move_before is not None or move_after is not None or "folder" in op:
        ed.move_track(
            tr.name,
            before=move_before,
            after=move_after,
            folder=op["folder"] if "folder" in op else _UNSET,
            folder_position="end" if op.get("folder_position") is None else op["folder_position"],
        )
    if "slot_a_trim_db" in op:
        slot_a_trims[resolved_name] = float(op["slot_a_trim_db"])


def _apply_editor_recipe_ops(
    ed: PtxSessionEditor,
    recipe: dict[str, Any],
    get_donor: Callable[[str | None], PtxSession | None],
    slot_a_trims: dict[str, float],
) -> None:
    for b in recipe.get("add_buses", ()):
        ed.add_bus(b["name"], format=b.get("format", "Stereo"))
    for b in recipe.get("rename_buses", ()):
        ed.rename_bus(b["old_name"], b["new_name"])
    if win := recipe.get("window_view"):
        ed.set_window_view(active_window=win.get("active_window"), edit_scroll_y=win.get("edit_scroll_y"))
    colors_lc = {t.name.lower(): t.color_index for t in ed.session.tracks}
    for op in recipe.get("tracks", ()):
        _apply_track_recipe_op(ed, op, colors_lc, slot_a_trims)
    for op in recipe.get("sends", ()):
        tr = ed.track(op["track"])
        if op.get("clear"):
            tr.clear_send(op["slot"])
        else:
            tr.set_send(op["slot"], op.get("bus"), db=op.get("db"), pre_fader=op.get("pre_fader"), muted=op.get("muted"), inactive=op.get("inactive"))
    for op in recipe.get("inserts", ()):
        _apply_insert_recipe_op(ed.track(op["track"]), op, get_donor)
    for grp in recipe.get("groups", ()):
        _apply_group_recipe_op(ed, grp)
    if recipe.get("reorder_tracks"):
        ed.reorder_tracks(recipe["reorder_tracks"])
    if recipe.get("remove_tracks"):
        ed.remove_tracks(recipe["remove_tracks"], cascade_folder_children=bool(recipe.get("cascade_folder_children", False)))


def _apply_insert_recipe_op(
    tr: TrackEditor,
    op: dict[str, Any],
    get_donor: Callable[[str | None], PtxSession | None],
) -> None:
    act = op.get("action", "state")
    if act == "state":
        tr.set_insert_state(op["slot"], bypassed=op.get("bypassed"), active=op.get("active"))
    elif act == "sidechain":
        tr.set_insert_sidechain(op["slot"], op.get("sidechain_bus"))
    elif act == "remove":
        tr.remove_insert(op["slot"])
    elif act == "clone":
        tr.clone_insert_from(
            op["slot"], op["source_track"], op["source_slot"],
            source_session=get_donor(op.get("source_ptx")),
            copy_sidechain=bool(op.get("copy_sidechain", True)),
            sidechain_bus=op.get("sidechain_bus"), active=op.get("active"), bypassed=op.get("bypassed"),
        )
    else:
        raise ValueError(f"Unsupported insert action: {act!r}")


def _apply_group_recipe_op(ed: PtxSessionEditor, grp: dict[str, Any]) -> None:
    act = grp.get("action", "modify")
    if act == "add":
        ed.add_group(
            grp["name"], grp["members"],
            group_type=grp.get("group_type", "Mix/Edit"),
            vca=grp.get("vca"),
            active=bool(grp.get("active", False)),
        )
    elif act == "modify":
        kw: dict[str, Any] = {}
        for src_k, dst_k in (("new_name", "new_name"), ("members", "tracks"), ("add_members", "add_tracks"), ("remove_members", "remove_tracks"), ("vca", "vca"), ("active", "active")):
            if src_k in grp:
                kw[dst_k] = grp[src_k]
        ed.modify_group(grp["name"], **kw)
    elif act == "delete":
        ed.delete_group(grp["name"])
    else:
        raise ValueError(f"Unsupported group action: {act!r}")


def _validate_recipe(raw_recipe: Any) -> dict[str, Any]:
    if not isinstance(raw_recipe, dict):
        raise ValueError(f"Recipe JSON root must be an object, got {type(raw_recipe).__name__}")
    unknown = sorted(set(raw_recipe) - _KNOWN_RECIPE_KEYS)
    if unknown:
        raise ValueError(f"Unknown top-level recipe key(s): {', '.join(unknown)}")
    return raw_recipe


def _cmd_patch(args: argparse.Namespace) -> int:
    src: Path = args.source_ptx
    recipe = _validate_recipe(json.loads(args.recipe_json.read_text(encoding="utf-8")))
    suffix = args.suffix or recipe.get("suffix") or args.recipe_json.stem
    dst: Path = args.out if args.out is not None else src.parent / f"{src.stem}_{_slugify(str(suffix))}{src.suffix}"
    if dst.resolve() == src.resolve():
        raise ValueError(f"Refusing to overwrite source file in place: {src}")
    if dst.exists() and not args.overwrite_derived:
        raise FileExistsError(f"Output already exists: {dst} (pass --overwrite-derived or choose a new --suffix)")

    before_sha = _sha256_file(src)
    patched, orig_warnings = _apply_recipe(src, recipe)
    chk = verify_directory_0002(patched)
    if not chk.is_valid:
        raise RuntimeError(f"Post-patch 0x0002 validation failed: {chk.differences[:3]}")
    reparsed = PtxSession.from_bytes(patched)
    new_warnings = list((Counter(reparsed.warnings) - Counter(orig_warnings)).elements())
    if new_warnings:
        raise RuntimeError(f"Post-patch re-parse emitted new warnings: {new_warnings}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(dst, patched)
    after_sha = _sha256_file(src)
    if before_sha != after_sha:
        raise RuntimeError("Source file SHA-256 changed during patch!")
    print(f"Wrote patched session: {dst}")
    print(f"Source immutability verified: {src.name} (sha256={after_sha[:12]})")
    return 0


def _cmd_decrypt(args: argparse.Namespace) -> int:
    src: Path = args.ptx_path
    dst: Path = args.out
    if dst.resolve() == src.resolve():
        raise ValueError(f"Refusing to overwrite source session in place: {src}")
    raw = read_file_bounded(src, label=".ptx file")
    if args.legacy:
        dec, _delta, _be = decrypt_pt_legacy(raw)
    else:
        dec, _delta = decrypt_ptx(raw)
    dst.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(dst, dec)
    print(f"Wrote decrypted session ({len(dec)} bytes) to: {dst}")
    return 0


def _cmd_gen_missing(args: argparse.Namespace) -> int:
    rep = generate_missing_audio(
        args.ptx_path,
        args.out_dir,
        mode=args.mode,
        frequency_hz=args.freq,
        gain_db=args.gain_db,
        dry_run=args.dry_run,
        overwrite=args.overwrite,
        allow_legacy=args.legacy,
    )
    payload = {
        "output_dir": str(rep.output_dir),
        "created_files": [str(p) for p in rep.created_files],
        "skipped_existing": list(rep.skipped_existing),
        "skipped_unsupported": list(rep.skipped_unsupported),
        "dry_run": rep.dry_run,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0
    action = "Would create" if rep.dry_run else "Created"
    print(f"{action} {len(rep.created_files)} placeholder audio file(s) in: {rep.output_dir}")
    print(f"  Skipped existing: {len(rep.skipped_existing)} | Skipped unsupported: {len(rep.skipped_unsupported)}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ptxlib", description="Inspect, graph, diff, and safely patch Pro Tools .ptx/.ptxt files.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_info = sub.add_parser("info", help="Print session metadata, track counts, and 0x0002 integrity.")
    p_info.add_argument("ptx_path", type=Path)
    p_info.add_argument("--json", action="store_true")
    p_info.set_defaults(func=_cmd_info)

    p_graph = sub.add_parser("graph", help="Export routing graph as interactive HTML, Mermaid, GraphML, or JSON.")
    p_graph.add_argument("ptx_path", type=Path)
    p_graph.add_argument("--format", choices=("html", "mermaid", "graphml", "json"), default="html")
    p_graph.add_argument("--view", choices=("main", "sends", "vca"), default="main")
    p_graph.add_argument("--title", type=str, default=None)
    p_graph.add_argument("--focus", action="append", default=None)
    p_graph.add_argument("--no-sends", action="store_true")
    p_graph.add_argument("--include-vcas", action="store_true")
    p_graph.add_argument("--no-vcas", action="store_true")
    p_graph.add_argument("-o", "--out", type=Path, default=None)
    p_graph.set_defaults(func=_cmd_graph)

    p_plug = sub.add_parser("plugins", help="Inspect decoded AAX plugin states and state clusters.")
    p_plug.add_argument("ptx_path", type=Path)
    p_plug.add_argument("--plugin", action="append", default=None)
    p_plug.add_argument("--track", type=str, default=None)
    p_plug.add_argument("--diffs-only", action="store_true")
    p_plug.add_argument("--json", action="store_true")
    p_plug.set_defaults(func=_cmd_plugins)

    p_diff = sub.add_parser("diff", help="Compare two .ptx/.ptxt sessions semantically and by chunk.")
    p_diff.add_argument("base_ptx", type=Path)
    p_diff.add_argument("target_ptx", type=Path)
    p_diff.add_argument("--json", action="store_true")
    p_diff.set_defaults(func=_cmd_diff)

    p_patch = sub.add_parser("patch", help="Apply a declarative JSON recipe into a new suffixed .ptx file.")
    p_patch.add_argument("source_ptx", type=Path)
    p_patch.add_argument("recipe_json", type=Path)
    p_patch.add_argument("--suffix", type=str, default=None)
    p_patch.add_argument("--out", type=Path, default=None)
    p_patch.add_argument("--overwrite-derived", action="store_true")
    p_patch.set_defaults(func=_cmd_patch)

    p_dec = sub.add_parser("decrypt", help="Decrypt a Pro Tools session binary into a new output file.")
    p_dec.add_argument("ptx_path", type=Path)
    p_dec.add_argument("-o", "--out", type=Path, required=True)
    p_dec.add_argument("--legacy", action="store_true", help="Allow legacy PT v5-v9 (.pts/.pt5/.ptf) & big-endian files.")
    p_dec.set_defaults(func=_cmd_decrypt)

    p_gen = sub.add_parser("gen-missing", help="Synthesize placeholder WAV/AIFF files for missing session audio.")
    p_gen.add_argument("ptx_path", type=Path)
    p_gen.add_argument("--out-dir", type=Path, default=None)
    p_gen.add_argument("--mode", choices=("silence", "sine"), default="silence")
    p_gen.add_argument("--freq", type=float, default=1000.0)
    p_gen.add_argument("--gain-db", type=float, default=-18.0)
    p_gen.add_argument("--dry-run", action="store_true")
    p_gen.add_argument("--overwrite", action="store_true")
    p_gen.add_argument("--legacy", action="store_true")
    p_gen.add_argument("--json", action="store_true")
    p_gen.set_defaults(func=_cmd_gen_missing)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
