"""DAW-agnostic parameter decoders for Avid stock AAX plugin states (``Complete Controls State``)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import math
import re
import struct
from typing import Any, NoReturn, TypedDict
import xml.etree.ElementTree as ET
import zlib

from .models import PtxInsert, PtxPluginStateChunk
from .stock_plugins import decode_stock_binary_params, lookup_stock_plugin

_SLOPE_DB_PER_OCT: dict[int, int] = {0: 6, 1: 12, 2: 18, 3: 24}

_EQ1_FILTER_TYPES: dict[int, str] = {
    0: "high_pass",
    1: "low_shelf",
    2: "notch",
    3: "peak",
    4: "high_shelf",
    5: "low_pass",
}


@dataclass(frozen=True)
class DecodedPluginParameters:
    """Human-readable decoded parameter set for a recognized AAX insert plugin."""

    plugin_name: str
    fourcc: str
    parameters: dict[str, Any]
    raw_controls: dict[str, int | float]


def _r_hz(val: float | None) -> float | None:
    if val is None:
        return None
    return round(val, 0) if val >= 100.0 else round(val, 1)


def _r_db(val: float | None) -> float | None:
    return round(val, 1) if val is not None else None


def _r_q(val: float | None) -> float | None:
    return round(val, 2) if val is not None else None


def _r_ms(val: float | None) -> float | None:
    if val is None:
        return None
    mag = abs(val)
    if mag < 1.0:
        return round(val, 2)
    if mag < 100.0:
        return round(val, 1)
    return round(val, 0)


def _num(controls: Mapping[str, int | float], key: str, default: float = 0.0) -> float:
    val = controls.get(key)
    if val is None:
        return default
    fval = float(val)
    return fval if math.isfinite(fval) else default


def _decode_eq3_7band(controls: Mapping[str, int | float]) -> dict[str, Any] | None:
    if not ("frq1" in controls and "frq7" in controls and "gai2" in controls):
        return None
    bands: list[dict[str, Any]] = []
    hpf_is_pass = int(_num(controls, "hprg", 1)) == 1
    bands.append({
        "band": "HPF",
        "enabled": int(_num(controls, "in 1", 1)) != 0,
        "type": "high_pass" if hpf_is_pass else "notch",
        "freq_hz": _r_hz(_num(controls, "frq1")),
        "slope_db_per_oct": _SLOPE_DB_PER_OCT.get(int(_num(controls, "hpfs", 1)), 12) if hpf_is_pass else None,
        "q": None if hpf_is_pass else _r_q(_num(controls, "hpfq", 0.71)),
    })
    mid_names = {2: "LF", 3: "LMF", 4: "MF", 5: "HMF", 6: "HF"}
    for idx, label in mid_names.items():
        btype = "peak"
        if idx == 2 and int(_num(controls, "lfrg", 1)) == 1:
            btype = "low_shelf"
        elif idx == 6 and int(_num(controls, "hfrg", 1)) == 1:
            btype = "high_shelf"
        bands.append({
            "band": label,
            "enabled": int(_num(controls, f"in {idx}", 1)) != 0,
            "type": btype,
            "freq_hz": _r_hz(_num(controls, f"frq{idx}")),
            "gain_db": _r_db(_num(controls, f"gai{idx}", 0.0)),
            "q": _r_q(_num(controls, f"bnd{idx}", 1.0)),
        })
    lpf_is_pass = int(_num(controls, "lprg", 1)) == 1
    bands.append({
        "band": "LPF",
        "enabled": int(_num(controls, "in 7", 1)) != 0,
        "type": "low_pass" if lpf_is_pass else "notch",
        "freq_hz": _r_hz(_num(controls, "frq7")),
        "slope_db_per_oct": _SLOPE_DB_PER_OCT.get(int(_num(controls, "lpfs", 1)), 12) if lpf_is_pass else None,
        "q": None if lpf_is_pass else _r_q(_num(controls, "lpfq", 0.71)),
    })
    return {
        "bands": bands,
        "input_gain_db": _r_db(_num(controls, "inpt", 0.0)),
        "output_gain_db": _r_db(_num(controls, "outp", 0.0)),
        "phase_invert": int(_num(controls, "Phse", 0)) != 0,
    }


def _decode_eq3_1band(controls: Mapping[str, int | float]) -> dict[str, Any] | None:
    if not ("ctrf" in controls and "type" in controls):
        return None
    type_code = int(_num(controls, "type", 3))
    ftype = _EQ1_FILTER_TYPES.get(type_code, f"type_{type_code}")
    is_pass = ftype in ("high_pass", "low_pass")
    return {
        "type": ftype,
        "type_code": type_code,
        "freq_hz": _r_hz(_num(controls, "ctrf")),
        "gain_db": 0.0 if is_pass else _r_db(_num(controls, "gain", 0.0)),
        "q": None if is_pass else _r_q(_num(controls, "bndw", 1.0)),
        "slope_db_per_oct": _SLOPE_DB_PER_OCT.get(int(_num(controls, "slop", 1)), 12) if is_pass else None,
        "trim_db": _r_db(_num(controls, "trim", 0.0)),
        "phase_invert": int(_num(controls, "Phse", 0)) != 0,
    }


def _decode_dyn3_comp(controls: Mapping[str, int | float]) -> dict[str, Any] | None:
    if not ("sldC" in controls and "sld1" in controls and "sld2" in controls):
        return None
    return {
        "threshold_db": _r_db(_num(controls, "sldC")),
        "ratio": round(_num(controls, "sld2"), 1),
        "attack_ms": _r_ms(_num(controls, "sld1", 0.0) * 1000.0),
        "release_ms": _r_ms(_num(controls, "sld3", 0.0) * 1000.0),
        "knee_db": _r_db(_num(controls, "sldG", 0.0)),
        "makeup_gain_db": _r_db(_num(controls, "sldD", 0.0)),
        "key_hpf_hz": _r_hz(_num(controls, "LoFF")) if int(_num(controls, "LoFE", 0)) != 0 else None,
        "key_lpf_hz": _r_hz(_num(controls, "HiFF")) if int(_num(controls, "HiFE", 0)) != 0 else None,
        "phase_invert": int(_num(controls, "Phse", 0)) != 0,
    }


def _decode_dyn3_deesser(controls: Mapping[str, int | float]) -> dict[str, Any] | None:
    if not ("DFrq" in controls and "DRng" in controls):
        return None
    return {
        "freq_hz": _r_hz(_num(controls, "DFrq")),
        "range_db": _r_db(_num(controls, "DRng")),
        "hf_only": int(_num(controls, "HFOn", 0)) != 0,
    }


def _decode_dyn3_expgate(controls: Mapping[str, int | float]) -> dict[str, Any] | None:
    if not ("sldC" in controls and "sld2" in controls and "sldG" in controls):
        return None
    return {
        "threshold_db": _r_db(_num(controls, "sldC")),
        "ratio": round(_num(controls, "sld2"), 1),
        "range_db": _r_db(_num(controls, "sldG")),
        "attack_ms": _r_ms(_num(controls, "sld1", 0.0) * 1000.0),
        "hold_ms": _r_ms(_num(controls, "sldD", 0.0) * 1000.0),
        "release_ms": _r_ms(_num(controls, "sld3", 0.0) * 1000.0),
        "key_hpf_hz": _r_hz(_num(controls, "LoFF")) if int(_num(controls, "LoFE", 0)) != 0 else None,
        "key_lpf_hz": _r_hz(_num(controls, "HiFF")) if int(_num(controls, "HiFE", 0)) != 0 else None,
        "lookahead": int(_num(controls, "LkAh", 0)) != 0,
        "phase_invert": int(_num(controls, "Phse", 0)) != 0,
    }


_PLUGIN_DECODERS: dict[str, Callable[[Mapping[str, int | float]], dict[str, Any] | None]] = {
    "EQ3 7-Band": _decode_eq3_7band,
    "EQ3 1-Band": _decode_eq3_1band,
    "Dyn3 Compressor/Limiter": _decode_dyn3_comp,
    "Dyn3 De-Esser": _decode_dyn3_deesser,
    "Dyn3 Expander/Gate": _decode_dyn3_expgate,
}

_PRODUCT_4CC_TO_PLUGIN: dict[str, str] = {
    "EQ7B": "EQ3 7-Band",
    "47e3": "EQ3 7-Band",
    "EQ1B": "EQ3 1-Band",
    "1be3": "EQ3 1-Band",
    "CpLm": "Dyn3 Compressor/Limiter",
    "dn3c": "Dyn3 Compressor/Limiter",
    "DEss": "Dyn3 De-Esser",
    "dn3d": "Dyn3 De-Esser",
    "ExpG": "Dyn3 Expander/Gate",
    "dn3e": "Dyn3 Expander/Gate",
}


def decode_insert_parameters(insert: PtxInsert) -> DecodedPluginParameters | None:
    """Decode human-readable parameters for any supported stock Avid AAX plugin insert, or ``None``."""
    if insert.state is None:
        return None
    canonical_name = insert.plugin_name
    if insert.state.controls:
        decoder = _PLUGIN_DECODERS.get(canonical_name)
        if decoder is None and insert.fourcc:
            parts = insert.fourcc.split("/")
            prod4 = parts[1] if len(parts) >= 2 else ""
            mapped = _PRODUCT_4CC_TO_PLUGIN.get(prod4)
            if mapped is not None:
                canonical_name = mapped
                decoder = _PLUGIN_DECODERS.get(mapped)
        if decoder is not None:
            params = decoder(insert.state.controls)
            if params is not None:
                return DecodedPluginParameters(canonical_name, insert.fourcc, params, dict(insert.state.controls))
        stock_elck = lookup_stock_plugin(canonical_name)
        if stock_elck is not None and stock_elck.fmt == "elck":
            return DecodedPluginParameters(stock_elck.name, insert.fourcc, dict(insert.state.controls), dict(insert.state.controls))
    bin_params = decode_stock_binary_params(canonical_name, insert.state.state_type_4cc, insert.state.raw_bytes)
    if bin_params is not None:
        return DecodedPluginParameters(canonical_name, insert.fourcc, bin_params, dict(insert.state.controls))
    return None


def _lin(lo: float, hi: float) -> Callable[[float], float]:
    return lambda r: lo + (r + 0.5) * (hi - lo)


def _log(lo: float, hi: float) -> Callable[[float], float]:
    return lambda r: lo * ((hi / lo) ** (r + 0.5))


_AUTO_TAPERS: dict[str, dict[str, Callable[[float], float]]] = {
    "EQ3 7-Band": {
        "gai2": _lin(-18.0, 18.0), "gai3": _lin(-18.0, 18.0), "gai4": _lin(-18.0, 18.0),
        "gai5": _lin(-18.0, 18.0), "gai6": _lin(-18.0, 18.0),
        "frq2": _log(20.0, 500.0), "frq3": _log(40.0, 1000.0), "frq4": _log(125.0, 8000.0),
        "frq5": _log(200.0, 18000.0), "frq6": _log(1800.0, 20000.0),
        "bnd2": _log(0.1, 2.0), "bnd3": _log(0.1, 10.0), "bnd4": _log(0.1, 10.0),
        "bnd5": _log(0.1, 10.0), "bnd6": _log(0.1, 2.0),
    },
    "EQ3 1-Band": {"gain": _lin(-18.0, 18.0)},
    "Dyn3 Compressor/Limiter": {
        "sldC": _lin(-60.0, 0.0), "sld2": _log(1.0, 100.0), "sld1": _log(0.01, 300.0),
        "sld3": _log(5.0, 4000.0), "sldD": _lin(0.0, 40.0), "sldG": _lin(0.0, 30.0),
    },
    "Dyn3 De-Esser": {"DFrq": _log(500.0, 16000.0)},
    "Dyn3 Expander/Gate": {
        "sldC": _lin(-60.0, 0.0), "sld2": _log(1.0, 100.0), "sldG": _lin(-80.0, 0.0),
        "sld1": _log(0.01, 300.0), "sldD": _log(5.0, 4000.0), "sld3": _log(5.0, 4000.0),
    },
}


def decode_plugin_automation_value(
    plugin_name: str,
    parameter_tag: str,
    raw_normalized: float,
    *,
    parameter_name: str = "",
) -> float | None:
    """Map a decoded ``0x260b`` plugin automation value to physical units (Hz/dB/Q/ms/ratio/0..1).

    Note: Follows Pro Tools 12.5 fixed-point ``[-0.5, +0.5]`` taper conventions (clamped to
    ``[-0.5, +0.5]``) for supported Avid stock EQ3/Dyn3 tags and ``0.0``/``1.0`` for
    ``Master Bypass``. Non-finite values return ``None``.
    """
    val = float(raw_normalized)
    if not math.isfinite(val):
        return None
    if parameter_name == "Master Bypass":
        return 1.0 if val != 0.0 else 0.0
    taper = _AUTO_TAPERS.get(plugin_name, {}).get(parameter_tag)
    if taper is None:
        return None
    return taper(max(-0.5, min(0.5, val)))


@dataclass(frozen=True, slots=True)
class FfbsStatePayload:
    """Decoded generic ``FFBS`` little-endian float32 parameter array + binary trailer."""

    version: int
    floats: tuple[float, ...]
    trailer: bytes


class SubchunkSummary(TypedDict):
    """Typed summary descriptor for one AAX ``0x1038`` state subchunk."""

    fourcc: str
    label: str
    size: int


class InsertStateContainers(TypedDict):
    """Typed container extraction summary returned by :func:`extract_insert_state_containers`."""

    subchunks: list[SubchunkSummary]
    controls: dict[str, int | float]
    vc2_xml: dict[str, str]
    vc2_params: dict[str, dict[str, str]]
    zip_json: dict[str, Any]
    ffbs: dict[str, FfbsStatePayload]


def _decode_vc2_xml_root(payload: bytes, max_xml_bytes: int) -> tuple[str, ET.Element] | None:
    if max_xml_bytes <= 0:
        return None
    idx = payload.find(b"VC2!", 0, 16)
    if idx < 0 or idx + 8 > len(payload):
        return None
    xlen = struct.unpack_from("<I", payload, idx + 4)[0]
    if xlen == 0 or xlen > max_xml_bytes or idx + 8 + xlen > len(payload):
        return None
    raw_xml = payload[idx + 8 : idx + 8 + xlen].rstrip(b"\x00")
    try:
        xml_text = raw_xml.decode("utf-8")
    except UnicodeDecodeError:
        return None
    upper = xml_text.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    return xml_text, root


def _extract_vc2_params_from_root(root: ET.Element) -> dict[str, str]:
    scope: ET.Element = root
    b_el = root.find("B") if root.attrib.get("StateASelected") == "0" else None
    a_el = root.find("A")
    slot_b = root.find("slotB") if root.attrib.get("activeSlot") == "B" else None
    slot_a = root.find("slotA")
    if b_el is not None:
        ps = b_el.find("PROCESSOR_STATE")
        scope = ps if ps is not None else b_el
    elif a_el is not None:
        ps = a_el.find("PROCESSOR_STATE")
        scope = ps if ps is not None else a_el
    elif slot_b is not None:
        scope = slot_b
    elif slot_a is not None:
        scope = slot_a
    return {
        el.attrib["id"]: el.attrib["value"]
        for el in scope.iter("PARAM")
        if "id" in el.attrib and "value" in el.attrib
    }


def decode_vc2_xml(payload: bytes, *, max_xml_bytes: int = 4 * 1024 * 1024) -> str | None:
    """Unpack a JUCE ``VC2!`` length-prefixed UTF-8 XML payload, returning ``None`` if absent or invalid."""
    parsed = _decode_vc2_xml_root(payload, max_xml_bytes)
    return parsed[0] if parsed is not None else None


def parse_vc2_xml_params(payload: bytes, *, max_xml_bytes: int = 4 * 1024 * 1024) -> dict[str, str] | None:
    """Extract ``<PARAM id="..." value="..."/>`` pairs from a JUCE ``VC2!`` XML state payload."""
    parsed = _decode_vc2_xml_root(payload, max_xml_bytes)
    return _extract_vc2_params_from_root(parsed[1]) if parsed is not None else None


_JSON_STRUCTURAL_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*(?:(")|\\?$)|[{\[\]}]', re.DOTALL)


def _reject_non_finite_json(token: str) -> NoReturn:
    raise ValueError(f"Non-finite JSON constant: {token}")


def _exceeds_json_depth(text: str, max_depth: int) -> bool:
    depth = 0
    for match in _JSON_STRUCTURAL_RE.finditer(text):
        token = match.group(0)
        if token[0] == '"':
            if match.group(1) is None:
                return True
            continue
        if token == "{" or token == "[":
            depth += 1
            if depth > max_depth:
                return True
        else:
            depth -= 1
            if depth < 0:
                return True
    return depth != 0


def decode_zip_json(
    payload: bytes,
    *,
    max_uncompressed_bytes: int = 4 * 1024 * 1024,
    max_depth: int = 128,
) -> Any | None:
    """Safely decompress and parse a ``ZIP `` zlib-compressed JSON payload (bomb- and depth-bounded)."""
    if max_uncompressed_bytes <= 0 or max_depth <= 0 or len(payload) <= 4 or not payload.startswith(b"ZIP "):
        return None
    decompressor = zlib.decompressobj()
    try:
        raw = decompressor.decompress(payload[4:], max_uncompressed_bytes + 1)
    except zlib.error:
        return None
    if (
        len(raw) > max_uncompressed_bytes
        or not decompressor.eof
        or decompressor.unconsumed_tail
        or decompressor.unused_data.strip(b"\x00")
    ):
        return None
    try:
        text = raw.decode("utf-8").lstrip(" \t\r\n\x00")
        if _exceeds_json_depth(text, max_depth):
            return None
        obj, end = json.JSONDecoder(parse_constant=_reject_non_finite_json).raw_decode(text)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    if text[end:].strip(" \t\r\n\x00"):
        return None
    return obj


def decode_ffbs_payload(payload: bytes, *, max_floats: int = 65536) -> FfbsStatePayload | None:
    """Decode a generic ``FFBS`` little-endian float32 parameter array and trailing metadata."""
    if max_floats < 0 or len(payload) < 12 or not payload.startswith(b"FFBS"):
        return None
    version, float_count = struct.unpack_from("<II", payload, 4)
    if float_count > max_floats or 12 + (4 * float_count) > len(payload):
        return None
    floats = struct.unpack_from(f"<{float_count}f", payload, 12)
    if not all(math.isfinite(v) for v in floats):
        return None
    return FfbsStatePayload(version=version, floats=floats, trailer=payload[12 + (4 * float_count) :])


def extract_insert_state_containers(insert: PtxInsert) -> InsertStateContainers:
    """Extract all recognized generic AAX ``0x1038`` state containers from *insert*."""
    result: InsertStateContainers = {
        "subchunks": [],
        "controls": {},
        "vc2_xml": {},
        "vc2_params": {},
        "zip_json": {},
        "ffbs": {},
    }
    if insert.state is None:
        return result
    result["controls"] = dict(insert.state.controls)
    chunks = insert.state.subchunks or [
        PtxPluginStateChunk(
            manufacturer_4cc=insert.state.manufacturer_4cc,
            product_4cc=insert.state.product_4cc,
            plugin_type_4cc=insert.state.plugin_type_4cc,
            chunk_type_4cc=insert.state.state_type_4cc,
            label=insert.state.state_label,
            payload_size=insert.state.payload_size,
            payload_b64=insert.state.payload_b64,
        )
    ]
    seen_keys: dict[str, int] = {}
    for sc in chunks:
        raw = sc.raw_bytes
        result["subchunks"].append({"fourcc": sc.chunk_type_4cc, "label": sc.label, "size": len(raw)})
        base_key = sc.chunk_type_4cc or sc.label or "primary"
        seen_keys[base_key] = seen_keys.get(base_key, 0) + 1
        key = base_key if seen_keys[base_key] == 1 else f"{base_key}#{seen_keys[base_key]}"
        vc2_parsed = _decode_vc2_xml_root(raw, 4 * 1024 * 1024)
        if vc2_parsed is not None:
            result["vc2_xml"][key] = vc2_parsed[0]
            result["vc2_params"][key] = _extract_vc2_params_from_root(vc2_parsed[1])
        zjson = decode_zip_json(raw)
        if zjson is not None:
            result["zip_json"][key] = zjson
        ffbs = decode_ffbs_payload(raw)
        if ffbs is not None:
            result["ffbs"][key] = ffbs
    return result
