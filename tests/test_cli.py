"""Unit tests for the ``ptxlib`` command-line interface."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ptxlib import PtxSession, PtxSessionBuilder
from ptxlib.cli import main as cli_main


def _write_sample_ptx(path: Path) -> Path:
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    b_bus = b.add_bus("Stem", format="Stereo")
    b.add_audio_track("Guitar", format="Stereo", output=b_bus)
    aux = b.add_aux_track("StemAux", format="Stereo", input=b_bus)
    aux.add_insert("A", "Trim", gain_db=-2.0, active=True)
    aux2 = b.add_aux_track("AltAux", format="Stereo")
    aux2.add_insert("A", "Trim", gain_db=-2.0, active=True)
    path.write_bytes(b.to_bytes())
    return path


def test_cli_info_graph_plugins_diff_and_immutable_patch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = _write_sample_ptx(tmp_path / "Mix.ptx")
    orig_bytes = src.read_bytes()

    assert cli_main(["info", str(src), "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["sample_rate"] == 48000
    assert info["tracks"] == 3
    assert info["directory_0002_valid"] is True

    # Graph formats + source-overwrite guard + nested output dir creation
    out_html = tmp_path / "nested" / "routing.html"
    assert cli_main(["graph", str(src), "--format", "html", "-o", str(out_html)]) == 0
    capsys.readouterr()
    assert out_html.read_text(encoding="utf-8").startswith("<!DOCTYPE html>\n")

    assert cli_main(["graph", str(src), "--format", "json", "--focus", "Guitar"]) == 0
    focused = json.loads(capsys.readouterr().out)
    assert "Guitar" in {n["name"] for n in focused["nodes"]}
    assert "AltAux" not in {n["name"] for n in focused["nodes"]}

    with pytest.raises(ValueError, match="overwrite source"):
        cli_main(["graph", str(src), "--format", "html", "-o", str(src)])

    # Plugins: all vs --diffs-only --json (both Trims identical -> 0 diffs)
    assert cli_main(["plugins", str(src), "--json"]) == 0
    plugs = json.loads(capsys.readouterr().out)
    assert len(plugs) == 2 and all(p["plugin"] == "Trim" for p in plugs)

    assert cli_main(["plugins", str(src), "--diffs-only", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []

    # Patch into nested directory + verify source untouched + diff detects changes
    recipe_path = tmp_path / "recipe.json"
    recipe_path.write_text(
        json.dumps({"suffix": "tweak", "tracks": [{"track": "StemAux", "volume_db": -3.0}]}),
        encoding="utf-8",
    )
    nested_out = tmp_path / "derived" / "Mix_tweak.ptx"
    assert cli_main(["patch", str(src), str(recipe_path), "--out", str(nested_out)]) == 0
    capsys.readouterr()
    assert nested_out.is_file() and src.read_bytes() == orig_bytes
    assert abs((PtxSession.open(nested_out).track("StemAux").volume_db or 0.0) - (-3.0)) < 0.1

    assert cli_main(["diff", str(src), str(nested_out), "--json"]) == 0
    diff = json.loads(capsys.readouterr().out)
    assert "StemAux" in diff["changed_tracks"]

    # Recipe validation & immutability guards
    bad_recipe = tmp_path / "bad.json"
    bad_recipe.write_text(json.dumps({"track": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown top-level recipe"):
        cli_main(["patch", str(src), str(bad_recipe)])
    with pytest.raises(ValueError, match="overwrite source"):
        cli_main(["patch", str(src), str(recipe_path), "--out", str(src)])
    with pytest.raises(FileExistsError):
        cli_main(["patch", str(src), str(recipe_path), "--out", str(nested_out)])
