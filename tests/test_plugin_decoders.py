"""Unit tests for extensible AAX plugin state decoders and state fingerprinting."""

from __future__ import annotations

import base64
import json
import struct
import zlib

import pytest

from ptxlib import (
    PtxInsert,
    PtxPluginState,
    PtxPluginStateChunk,
    decode_plugin_insert,
    insert_state_hash,
    list_registered_plugin_decoders,
    register_plugin_decoder,
    unregister_plugin_decoder,
)


def _mk_chunk(fourcc: str, raw: bytes) -> PtxPluginStateChunk:
    return PtxPluginStateChunk(
        chunk_type_4cc=fourcc,
        payload_size=len(raw),
        payload_b64=base64.b64encode(raw).decode("ascii"),
    )


def _mk_insert(plugin_name: str, subchunks: tuple[PtxPluginStateChunk, ...]) -> PtxInsert:
    state = PtxPluginState(
        payload_b64="",
        payload_size=sum(s.payload_size for s in subchunks),
        subchunks=subchunks,
    )
    return PtxInsert(slot_index=0, slot="A", plugin_index=0, plugin_name=plugin_name, state=state)


def test_decode_proq4_ssl4ke_ssl_bc2_and_tracklimit_decoders() -> None:
    # 1. FabFilter Pro-Q 4 FFBS payload (Band 1 enabled Bell @ 1024 Hz +3.0 dB, EXT-SC) + FQ4p trailer
    floats = [0.0] * (24 * 23 + 48)
    floats[0] = 1.0
    floats[1] = 1.0
    floats[2] = 10.0
    floats[3] = 3.0
    floats[4] = 0.5
    floats[5] = 0.0
    floats[6] = 2.0
    floats[7] = 2.0
    floats[9] = -2.5
    floats[15] = 1.0
    preset = b"VocalClean"
    inst_nm = b"LeadVox"
    trailer = b"FQ4p" + b"\x00\x00\x00\x00" + struct.pack("<I", len(preset)) + preset + (b"\x00" * 8) + struct.pack("<I", len(inst_nm)) + inst_nm
    ffbs_raw = b"FFBS" + struct.pack("<II", 4, len(floats)) + struct.pack(f"<{len(floats)}f", *floats) + trailer
    ins_q4 = _mk_insert("FabFilter Pro-Q 4", (_mk_chunk("FFPs", ffbs_raw),))
    dec_q4 = decode_plugin_insert(ins_q4)
    assert dec_q4["decoder"] == "proq4"
    assert dec_q4["preset"] == "VocalClean"
    assert dec_q4["instance_name"] == "LeadVox"
    assert dec_q4["active_band_count"] == 1
    assert dec_q4["bands"][0]["freq_hz"] == 1024.0
    assert dec_q4["bands"][0]["ext_sidechain"] is True

    # 2. SSL 4K E (JUCE VC2! XML with State B selected)
    ssl4k_xml = (
        b'<SSL StateASelected="0">'
        b'<A LastLoadedPreset="SlotA"><PROCESSOR_STATE><PARAM id="EqIn" value="0.0"/></PROCESSOR_STATE></A>'
        b'<B LastLoadedPreset="SlotB"><PROCESSOR_STATE>'
        b'<PARAM id="EqIn" value="1.0"/><PARAM id="HighPassFreq" value="80.0"/>'
        b'</PROCESSOR_STATE></B></SSL>'
    )
    ins_4k = _mk_insert("SSL 4K E", (_mk_chunk("juce", b"VC2!" + struct.pack("<I", len(ssl4k_xml)) + ssl4k_xml),))
    dec_4k = decode_plugin_insert(ins_4k)
    assert dec_4k["decoder"] == "ssl_4ke"
    assert dec_4k["preset"] == "SlotB"
    assert dec_4k["key_params"] == {"EqIn": "1.0", "HighPassFreq": "80.0"}

    # 3. SSL Native Bus Compressor 2 (JUCE VC2! XML)
    bc2_xml = (
        b'<SSL><A LastLoadedPreset="MixGlue">'
        b'<PARAM id="Attack" value="4.0"/><PARAM id="Release" value="6.0"/>'
        b'<PARAM id="Ratio" value="3.0"/><PARAM id="Threshold" value="-2.0"/></A></SSL>'
    )
    ins_bc2 = _mk_insert("SSL Native Bus Compressor 2", (_mk_chunk("juce", b"VC2!" + struct.pack("<I", len(bc2_xml)) + bc2_xml),))
    dec_bc2 = decode_plugin_insert(ins_bc2)
    assert dec_bc2["decoder"] == "ssl_bc2"
    assert dec_bc2["preset"] == "MixGlue"
    assert dec_bc2["params"]["Attack_label"] == "10 ms"
    assert dec_bc2["params"]["Release_label"] == "Auto"
    assert dec_bc2["params"]["Ratio_label"] == "4:1"

    # 4. DMG Audio TrackLimit (DGTL ZIP+JSON)
    dgtl_json = json.dumps({"presets": [{"parameters": {"kCeiling": 0.975}}]}).encode("utf-8")
    ins_tl = _mk_insert("TrackLimit", (_mk_chunk("DGTL", b"ZIP " + zlib.compress(dgtl_json)),))
    dec_tl = decode_plugin_insert(ins_tl)
    assert dec_tl["decoder"] == "tracklimit"
    assert dec_tl["ceiling_db"] == -1.0


def test_decoders_handle_corrupt_nonfinite_and_missing_payloads_safely() -> None:
    # Non-finite Attack="inf" must not raise OverflowError
    inf_xml = b'<SSL><A><PARAM id="Attack" value="inf"/><PARAM id="Ratio" value="nan"/></A></SSL>'
    ins_inf = _mk_insert("SSL Native Bus Compressor 2", (_mk_chunk("juce", b"VC2!" + struct.pack("<I", len(inf_xml)) + inf_xml),))
    dec_inf = decode_plugin_insert(ins_inf)
    assert dec_inf["params"]["Attack_label"] == "inf"
    assert dec_inf["params"]["Ratio_label"] == "nan"

    # Corrupt VC2! payload returns explicit error
    assert "error" in decode_plugin_insert(_mk_insert("SSL 4K E", (_mk_chunk("juce", b"NOT_VC2"),)))
    assert "error" in decode_plugin_insert(_mk_insert("SSL 4K E", ()))

    # Malformed TrackLimit presets (int / bool / missing subchunk / bool kCeiling)
    assert "error" in decode_plugin_insert(_mk_insert("TrackLimit", ()))
    bad_json = json.dumps({"presets": 123}).encode("utf-8")
    dec_bad = decode_plugin_insert(_mk_insert("TrackLimit", (_mk_chunk("DGTL", b"ZIP " + zlib.compress(bad_json)),)))
    assert dec_bad["ceiling_db"] == 0.0 and dec_bad["parameters"] == {}

    bool_ceil = json.dumps({"presets": [{"parameters": {"kCeiling": True}}]}).encode("utf-8")
    dec_bool = decode_plugin_insert(_mk_insert("TrackLimit", (_mk_chunk("DGTL", b"ZIP " + zlib.compress(bool_ceil)),)))
    assert dec_bool["ceiling_db"] == 0.0


def test_insert_state_hash_framing_and_custom_decoder_registry() -> None:
    # Length-prefixed framing prevents delimiter collisions across subchunks
    ins_one = _mk_insert("CustomBox", (_mk_chunk("A", b"x\x00B:y"),))
    ins_two = _mk_insert("CustomBox", (_mk_chunk("A", b"x"), _mk_chunk("B", b"y")))
    assert insert_state_hash(ins_one) != insert_state_hash(ins_two)
    assert len(insert_state_hash(ins_one)) == 8
    assert insert_state_hash(PtxInsert(slot_index=0, slot="A", plugin_index=0, plugin_name="Empty")) == "none"

    generic = decode_plugin_insert(ins_one)
    assert generic["decoder"] == "generic"
    assert "fabfilter pro-q 4" in list_registered_plugin_decoders()

    try:
        register_plugin_decoder("CustomBox", lambda ins: {"decoder": "custom", "slot": ins.slot})
        assert decode_plugin_insert(ins_one) == {"decoder": "custom", "slot": "A"}
    finally:
        assert unregister_plugin_decoder("CustomBox") is True
        assert unregister_plugin_decoder("CustomBox") is False

    with pytest.raises(ValueError, match="non-empty"):
        register_plugin_decoder("   ", lambda _ins: {})
    with pytest.raises(TypeError, match="callable"):
        register_plugin_decoder("Bad", "not-callable")  # type: ignore[arg-type]
