"""Extensible AAX ``0x1038`` plugin state decoders and deterministic state fingerprinting (L2).

Built strictly on :mod:`ptxlib.plugin_controls` container readers (``elck``, JUCE ``VC2!`` XML,
DMG ``ZIP ``+JSON, FabFilter ``FFBS`` float arrays) with pure in-memory byte parsing (safe in
serverless and Pyodide/WebAssembly runtimes).
"""

from __future__ import annotations

import base64
from collections.abc import Callable
import hashlib
import math
import struct
import threading
from typing import Any
import xml.etree.ElementTree as ET

from .models import PtxInsert
from .plugin_controls import (
    decode_ffbs_payload,
    decode_insert_parameters,
    decode_vc2_xml,
    decode_zip_json,
    extract_insert_state_containers,
)

PluginDecoderFn = Callable[[PtxInsert], dict[str, Any]]

_PROQ4_SHAPES: dict[int, str] = {
    0: "Bell", 1: "LowShelf", 2: "LowCut", 3: "HighShelf", 4: "HighCut",
    5: "Notch", 6: "BandPass", 7: "TiltShelf", 8: "FlatTilt", 9: "AllPass",
}
_PROQ4_STEREO: dict[int, str] = {0: "Left", 1: "Right", 2: "Stereo", 3: "Mid", 4: "Side"}
_PROQ4_SLOPES: dict[int, str] = {
    0: "6dB", 1: "12dB", 2: "18dB", 3: "24dB", 4: "30dB",
    5: "36dB", 6: "48dB", 7: "72dB", 8: "96dB", 9: "Brickwall",
}

_SSL_BC2_ATTACK: dict[int, str] = {
    0: "0.1 ms", 1: "0.3 ms", 2: "1 ms", 3: "3 ms", 4: "10 ms", 5: "30 ms", 6: "30 ms",
}
_SSL_BC2_RELEASE: dict[int, str] = {
    0: "0.1 s", 1: "0.2 s", 2: "0.4 s", 3: "0.8 s", 4: "1.2 s", 5: "1.6 s", 6: "Auto",
}
_SSL_BC2_RATIO: dict[int, str] = {
    0: "1.5:1", 1: "2:1", 2: "3:1/4:1", 3: "4:1", 4: "10:1", 5: "20:1",
}

_SSL4K_KEY_PARAMS: tuple[str, ...] = (
    "AnalogueVca", "EqColour", "DynamicsIn", "EqIn", "FiltersIn",
    "CompAutoMakeUp", "CompRatio", "CompThreshold", "CompRelease", "CompFastAttack", "CompMix",
    "GateRange", "GateThreshold", "HighPassFreq", "LowPassFreq",
    "LowEqGain", "LowMidEqGain", "HighMidEqGain", "HighEqGain",
    "SaturationIn", "SaturationAmount", "InputTrim", "OutputTrim", "FaderLevel", "Width",
)


def insert_state_hash(ins: PtxInsert, *, length: int = 8) -> str:
    """Return a deterministic short SHA-256 fingerprint across all AAX ``0x1038`` subchunks, or ``'none'``."""
    if ins.state is None:
        return "none"
    if ins.state.subchunks:
        h = hashlib.sha256()
        for sc in ins.state.subchunks:
            tag = sc.chunk_type_4cc.encode("latin1", errors="replace")
            raw = sc.raw_bytes
            h.update(struct.pack("<II", len(tag), len(raw)))
            h.update(tag)
            h.update(raw)
        return h.hexdigest()[: max(1, length)]
    if not ins.state.payload_b64:
        return "none"
    raw = base64.b64decode(ins.state.payload_b64)
    return hashlib.sha256(struct.pack("<I", len(raw)) + raw).hexdigest()[: max(1, length)]


def _parse_fq4_metadata(trailer: bytes) -> tuple[str, str]:
    if not trailer.startswith(b"FQ4p") or len(trailer) < 16:
        return "", ""
    pos = 8
    plen = struct.unpack_from("<I", trailer, pos)[0]
    pos += 4
    if plen > 256 or pos + plen > len(trailer):
        return "", ""
    preset_name = trailer[pos : pos + plen].decode("utf-8", errors="replace")
    pos += plen + 8
    inst_name = ""
    if pos + 4 <= len(trailer):
        nlen = struct.unpack_from("<I", trailer, pos)[0]
        pos += 4
        if nlen < 64 and pos + nlen <= len(trailer):
            inst_name = trailer[pos : pos + nlen].decode("utf-8", errors="replace")
    return preset_name, inst_name


def _decode_proq4(ins: PtxInsert) -> dict[str, Any]:
    sc = ins.state.subchunk("FFPs") if ins.state else None
    raw = sc.raw_bytes if sc is not None else (ins.state.raw_bytes if ins.state else b"")
    ffbs = decode_ffbs_payload(raw)
    if ffbs is None or len(ffbs.floats) < 24 * 23:
        return {"decoder": "proq4", "error": "Unrecognized FFPs payload"}
    preset_name, inst_name = _parse_fq4_metadata(ffbs.trailer)
    bands: list[dict[str, Any]] = []
    for b in range(24):
        base = b * 23
        if ffbs.floats[base] < 0.5:
            continue
        freq_exp = ffbs.floats[base + 2]
        freq_hz = round(2.0 ** freq_exp, 1) if -20.0 <= freq_exp <= 20.0 else 0.0
        shape = _PROQ4_SHAPES.get(round(ffbs.floats[base + 5]), f"S{ffbs.floats[base + 5]:.0f}")
        bands.append({
            "band": b + 1,
            "enabled": ffbs.floats[base + 1] > 0.5,
            "freq_hz": freq_hz,
            "gain_db": round(ffbs.floats[base + 3], 2),
            "q_norm": round(ffbs.floats[base + 4], 3),
            "shape": shape,
            "slope": _PROQ4_SLOPES.get(round(ffbs.floats[base + 6]), f"{ffbs.floats[base + 6]:.0f}"),
            "placement": _PROQ4_STEREO.get(round(ffbs.floats[base + 7]), f"{ffbs.floats[base + 7]:.0f}"),
            "dynamic_range_db": round(ffbs.floats[base + 9], 2),
            "ext_sidechain": ffbs.floats[base + 15] > 0.5,
        })
    return {
        "decoder": "proq4",
        "preset": preset_name,
        "instance_name": inst_name,
        "active_band_count": len(bands),
        "bands": bands,
    }


def _parse_ssl_vc2_once(ins: PtxInsert, decoder_id: str) -> tuple[str, dict[str, str]] | dict[str, Any]:
    """Decode JUCE ``VC2!`` XML once, honoring active A/B slot for both preset attribute and params."""
    sc = ins.state.subchunk("juce") if ins.state else None
    if sc is None:
        return {"decoder": decoder_id, "error": "Missing juce subchunk"}
    xml_txt = decode_vc2_xml(sc.raw_bytes)
    if not xml_txt:
        return {"decoder": decoder_id, "error": "Invalid or missing VC2! XML payload"}
    try:
        root = ET.fromstring(xml_txt)
    except ET.ParseError:
        return {"decoder": decoder_id, "error": "Malformed VC2! XML payload"}
    active_el = root.find("B") if root.attrib.get("StateASelected") == "0" else root.find("A")
    if active_el is None:
        active_el = root.find("A") or root
    preset = active_el.attrib.get("LastLoadedPreset", "")
    ps_el = active_el.find("PROCESSOR_STATE")
    scope = ps_el if ps_el is not None else active_el
    params = {
        el.attrib["id"]: el.attrib["value"]
        for el in scope.iter("PARAM")
        if "id" in el.attrib and "value" in el.attrib
    }
    return preset, params


def _decode_ssl4ke(ins: PtxInsert) -> dict[str, Any]:
    parsed = _parse_ssl_vc2_once(ins, "ssl_4ke")
    if isinstance(parsed, dict):
        return parsed
    preset, params = parsed
    summary = {k: params[k] for k in _SSL4K_KEY_PARAMS if k in params}
    return {"decoder": "ssl_4ke", "preset": preset, "key_params": summary, "all_params": params}


def _decode_ssl_bc2(ins: PtxInsert) -> dict[str, Any]:
    parsed = _parse_ssl_vc2_once(ins, "ssl_bc2")
    if isinstance(parsed, dict):
        return parsed
    preset, params = parsed
    readable: dict[str, Any] = dict(params)
    for key, table in (("Attack", _SSL_BC2_ATTACK), ("Release", _SSL_BC2_RELEASE), ("Ratio", _SSL_BC2_RATIO)):
        if key in params:
            raw_v = params[key]
            try:
                fval = float(raw_v)
                readable[f"{key}_label"] = table.get(round(fval), raw_v) if math.isfinite(fval) else raw_v
            except (TypeError, ValueError, OverflowError):
                readable[f"{key}_label"] = raw_v
    return {"decoder": "ssl_bc2", "preset": preset, "params": readable}


def _decode_tracklimit(ins: PtxInsert) -> dict[str, Any]:
    sc = ins.state.subchunk("DGTL") if ins.state else None
    if sc is None:
        return {"decoder": "tracklimit", "error": "Missing DGTL subchunk"}
    dgtl = decode_zip_json(sc.raw_bytes)
    if not isinstance(dgtl, dict):
        return {"decoder": "tracklimit", "error": "Invalid DGTL ZIP+JSON payload"}
    presets = dgtl.get("presets")
    p0: dict[str, Any] = {}
    if isinstance(presets, list) and presets and isinstance(presets[0], dict):
        raw_params = presets[0].get("parameters")
        if isinstance(raw_params, dict):
            p0 = raw_params
    ceiling_db = 0.0
    if "kCeiling" in p0 and not isinstance(p0["kCeiling"], bool):
        try:
            raw_val = float(p0["kCeiling"])
            if math.isfinite(raw_val):
                ceiling_db = round((raw_val - 1.0) * 40.0, 2)
        except (TypeError, ValueError):
            pass
    return {
        "decoder": "tracklimit",
        "ceiling_db": ceiling_db,
        "parameters": p0,
        "controls": dict(ins.state.controls) if ins.state else {},
    }


_DECODER_LOCK = threading.RLock()
_PLUGIN_DECODERS: dict[str, PluginDecoderFn] = {
    "fabfilter pro-q 4": _decode_proq4,
    "ssl 4k e": _decode_ssl4ke,
    "ssl native bus compressor 2": _decode_ssl_bc2,
    "tracklimit": _decode_tracklimit,
}


def register_plugin_decoder(plugin_name: str, decoder: PluginDecoderFn) -> None:
    """Register or override a custom plugin state decoder keyed by case-insensitive *plugin_name*."""
    key = plugin_name.strip().lower()
    if not key:
        raise ValueError("plugin_name must be non-empty")
    if not callable(decoder):
        raise TypeError("decoder must be callable")
    with _DECODER_LOCK:
        _PLUGIN_DECODERS[key] = decoder


def unregister_plugin_decoder(plugin_name: str) -> bool:
    """Remove a registered plugin decoder by case-insensitive *plugin_name*; return True if removed."""
    key = plugin_name.strip().lower()
    with _DECODER_LOCK:
        return _PLUGIN_DECODERS.pop(key, None) is not None


def list_registered_plugin_decoders() -> tuple[str, ...]:
    """Return sorted case-normalized plugin names with registered semantic decoders."""
    with _DECODER_LOCK:
        return tuple(sorted(_PLUGIN_DECODERS))


def decode_plugin_insert(ins: PtxInsert) -> dict[str, Any]:
    """Decode *ins* using a registered semantic decoder or generic AAX container extraction."""
    name = (ins.plugin_name or ins.fourcc or "").strip()
    with _DECODER_LOCK:
        decoder = _PLUGIN_DECODERS.get(name.lower())
    if decoder is not None:
        return decoder(ins)
    stock = decode_insert_parameters(ins)
    containers = extract_insert_state_containers(ins)
    return {
        "decoder": "generic",
        "stock_parameters": stock.parameters if stock else None,
        "subchunks": containers["subchunks"],
        "control_count": len(containers["controls"]),
        "vc2_params": containers["vc2_params"],
        "zip_json": containers["zip_json"],
        "ffbs_floats": {k: len(v.floats) for k, v in containers["ffbs"].items()},
    }
