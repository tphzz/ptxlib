"""Unit tests for generic AAX 0x1038 subchunk parsing and container decoders (VC2!, ZIP+JSON, FFBS)."""

from __future__ import annotations

import base64
import json
import struct
import zlib

from ptxlib import PtxInsert, PtxPluginState, PtxPluginStateChunk, PtxSession, PtxSessionBuilder
from ptxlib.lowlevel import (
    decode_ffbs_payload,
    decode_vc2_xml,
    decode_zip_json,
    extract_insert_state_containers,
    parse_vc2_xml_params,
)
from ptxlib._parsing.parser_mixer import parse_plugin_state_1038
from ptxlib._writing.plugins import (
    _aax_state_subchunk,
    _wrap_1038_inner,
    build_protility_1038,
    build_trackcontrol_1038,
)


def test_parse_plugin_state_1038_preserves_all_subchunks_and_primary_fields():
    s_tc = build_trackcontrol_1038("Stereo", -4.5)
    st_tc = parse_plugin_state_1038(s_tc)
    assert st_tc is not None
    assert st_tc.state_type_4cc == "elck"
    assert [sc.chunk_type_4cc for sc in st_tc.subchunks] == ["elck", "DGCT"]
    dgct = st_tc.subchunk("DGCT")
    assert dgct is not None and st_tc.subchunk("NOPE") is None
    parsed_js = decode_zip_json(dgct.raw_bytes)
    assert isinstance(parsed_js, dict) and parsed_js["v102"] is True

    s_pr = build_protility_1038("Stereo", -3.0)
    st_pr = parse_plugin_state_1038(s_pr)
    assert st_pr is not None
    assert [sc.chunk_type_4cc for sc in st_pr.subchunks] == ["elck", "juce"]
    juce = st_pr.subchunk("juce")
    assert juce is not None
    params = parse_vc2_xml_params(juce.raw_bytes)
    assert params is not None and params["GAIN"] == "-3.0"

    # Truncated secondary subchunk, bad be_sz < 56, and 64-subchunk cap
    good_sc = _aax_state_subchunk(b"Test", b"Prod", b"Type", b"elck", 0, b"L", b"abc")
    bad_small_sc = struct.pack(">I", 12) + b"\x00" * 60
    st_trunc = parse_plugin_state_1038(_wrap_1038_inner(good_sc + bad_small_sc))
    assert st_trunc is not None and len(st_trunc.subchunks) == 1
    st_oversize = parse_plugin_state_1038(_wrap_1038_inner(good_sc + struct.pack(">I", 9999) + b"\x00" * 60))
    assert st_oversize is not None and len(st_oversize.subchunks) == 1
    st_cap = parse_plugin_state_1038(_wrap_1038_inner(good_sc * 70))
    assert st_cap is not None and len(st_cap.subchunks) == 64
    assert parse_plugin_state_1038(b"\x00" * 20) is None

    # Per-subchunk control isolation (no bleed into XML) and multi-elck merging
    elck_empty = _aax_state_subchunk(b"Test", b"Prod", b"Type", b"elck", 0, b"Complete Controls State", b"")
    juce_fake = _aax_state_subchunk(
        b"Test", b"Prod", b"Type", b"juce", 0, b"J", b"l_fak\x00\x00\x00" + struct.pack(">i", 1)
    )
    st_iso = parse_plugin_state_1038(_wrap_1038_inner(elck_empty + juce_fake))
    assert st_iso is not None and st_iso.controls == {}

    elck_1 = _aax_state_subchunk(
        b"Test", b"Prod", b"Type", b"elck", 0, b"Complete Controls State", b"l_foo\x00\x00\x00" + struct.pack(">i", 7)
    )
    elck_2 = _aax_state_subchunk(
        b"Test", b"Prod", b"Type", b"elck", 0, b"Complete Controls State", b"d_bar\x00\x00\x00" + struct.pack(">d", 1.25)
    )
    st_merge = parse_plugin_state_1038(_wrap_1038_inner(elck_1 + elck_2))
    assert st_merge is not None and st_merge.controls == {"foo": 7, "bar": 1.25}


def test_decode_vc2_xml_and_params_handles_ab_slots_and_guards():
    xml_ab = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<STATE StateASelected="0">'
        b'<A><PROCESSOR_STATE><PARAM id="Threshold" value="5.0"/></PROCESSOR_STATE></A>'
        b'<B><PROCESSOR_STATE><PARAM id="Threshold" value="7.5"/><PARAM id="Ratio" value="2.0"/></PROCESSOR_STATE></B>'
        b"</STATE>\x00"
    )
    payload = b"VC2!" + struct.pack("<I", len(xml_ab)) + xml_ab
    assert decode_vc2_xml(payload) is not None
    assert parse_vc2_xml_params(payload) == {"Threshold": "7.5", "Ratio": "2.0"}

    # DTD/entity, oversized, truncated xlen, invalid UTF-8, and non-positive max_xml_bytes must return None
    dtd_xml = b'<!DOCTYPE foo [<!ENTITY x "y">]><root/>'
    assert decode_vc2_xml(b"VC2!" + struct.pack("<I", len(dtd_xml)) + dtd_xml) is None
    assert decode_vc2_xml(payload, max_xml_bytes=16) is None
    assert decode_vc2_xml(payload, max_xml_bytes=0) is None
    assert decode_vc2_xml(b"VC2!" + struct.pack("<I", 999) + b"<ok/>") is None
    assert decode_vc2_xml(b"VC2!" + struct.pack("<I", 4) + b"\xff\xfe\xfd\xfc") is None
    assert decode_vc2_xml(b"NOPE1234") is None


def test_decode_zip_json_valid_padding_corrupt_truncated_and_bomb_guards():
    valid = b"ZIP " + zlib.compress((json.dumps({"kCeiling": 0.9975}) + " \x00\x00").encode("utf-8"))
    assert decode_zip_json(valid) == {"kCeiling": 0.9975}

    # Decompression bomb, non-positive limits, deeply nested JSON, truncated zlib, garbage tail, NaN
    bomb = b"ZIP " + zlib.compress(b'{"a":"' + (b"x" * 200_000) + b'"}')
    assert decode_zip_json(bomb, max_uncompressed_bytes=4096) is None
    assert decode_zip_json(valid, max_uncompressed_bytes=0) is None
    assert decode_zip_json(valid, max_uncompressed_bytes=-1) is None
    assert decode_zip_json(valid, max_uncompressed_bytes=-5) is None
    deep = b"ZIP " + zlib.compress(b"[" * 5000 + b"]" * 5000)
    assert decode_zip_json(deep) is None
    nested_2 = b"ZIP " + zlib.compress(b"[[1]]")
    assert decode_zip_json(nested_2, max_depth=2) == [[1]]
    assert decode_zip_json(nested_2, max_depth=1) is None
    assert decode_zip_json(nested_2, max_depth=0) is None
    assert decode_zip_json(nested_2, max_depth=-1) is None
    brackets_in_str = b"ZIP " + zlib.compress(json.dumps({"s": 'a"[[[[[b\\'}).encode("utf-8"))
    assert decode_zip_json(brackets_in_str, max_depth=1) == {"s": 'a"[[[[[b\\'}
    unclosed_escaped = b"ZIP " + zlib.compress(b'"' + (b'\\"' * 20_000))
    assert decode_zip_json(unclosed_escaped) is None
    comp_ok = zlib.compress(b'{"a":1}')
    assert decode_zip_json(b"ZIP " + comp_ok[:-2]) is None
    assert decode_zip_json(b"ZIP " + comp_ok[:-4]) is None
    assert decode_zip_json(b"ZIP " + zlib.compress(b"{}") + b"TAIL") is None
    assert decode_zip_json(b"ZIP " + zlib.compress(b"123 GARBAGE")) is None
    assert decode_zip_json(b"ZIP " + zlib.compress(b'{"x": NaN}')) is None
    assert decode_zip_json(b"ZIP \x00\x01\x02\x03") is None
    assert decode_zip_json(b"RAW {}") is None


def test_decode_ffbs_payload_floats_trailer_and_non_finite_guards():
    vals = (1.0, 1.0, 8.5, -3.25)
    trailer = b"FQ4p\x03\x00\x00\x00tail"
    raw = b"FFBS" + struct.pack("<II4f", 1, len(vals), *vals) + trailer
    decoded = decode_ffbs_payload(raw)
    assert decoded is not None
    assert decoded.version == 1
    assert decoded.floats == vals
    assert decoded.trailer == trailer

    assert decode_ffbs_payload(b"FFBS" + struct.pack("<II", 1, 999) + b"\x00" * 8) is None
    assert decode_ffbs_payload(b"FFBS" + struct.pack("<II", 1, 0xFFFF_FFFF) + b"\x00" * 8) is None
    assert decode_ffbs_payload(raw, max_floats=2) is None
    assert decode_ffbs_payload(b"FFBS" + struct.pack("<IIf", 1, 1, float("nan"))) is None
    assert decode_ffbs_payload(b"FFBS" + struct.pack("<IIf", 1, 1, float("inf"))) is None
    assert decode_ffbs_payload(b"FFBS" + struct.pack("<IIf", 1, 1, float("-inf"))) is None
    assert decode_ffbs_payload(b"NOPE" + b"\x00" * 16) is None


def test_extract_insert_state_containers_on_session_and_duplicate_4cc():
    b = PtxSessionBuilder(sample_rate=48000, bit_depth=24, tempo=120.0)
    bus = b.add_bus("IN", format="Stereo")
    aux = b.add_aux_track("BUS", format="Stereo", input=bus)
    aux.add_insert("A", "Trim", gain_db=-2.0)
    sess = PtxSession.from_bytes(b.to_bytes())
    ins = sess.track_by_name("BUS").inserts[0]
    res = extract_insert_state_containers(ins)
    assert len(res["subchunks"]) == 1
    assert res["subchunks"][0]["fourcc"] == "All "

    # Duplicate 4CC subchunks must both survive under disambiguated keys
    raw_a = b"FFBS" + struct.pack("<IIf", 1, 1, 1.0)
    raw_b = b"FFBS" + struct.pack("<IIf", 1, 1, 9.0)
    sc_a = PtxPluginStateChunk("FabF", "FQ4p", "FQ4s", "FFPs", "StateA", 0, len(raw_a), base64.b64encode(raw_a).decode("ascii"))
    sc_b = PtxPluginStateChunk("FabF", "FQ4p", "FQ4s", "FFPs", "StateB", 0, len(raw_b), base64.b64encode(raw_b).decode("ascii"))
    fake_ins = PtxInsert("C", 2, plugin_name="Demo", state=PtxPluginState(state_type_4cc="FFPs", subchunks=[sc_a, sc_b]))
    out = extract_insert_state_containers(fake_ins)
    assert out["ffbs"]["FFPs"].floats == (1.0,)
    assert out["ffbs"]["FFPs#2"].floats == (9.0,)

    # state=None, legacy state without subchunks, and empty-4CC subchunk() guard
    empty_out = extract_insert_state_containers(PtxInsert("A", 0, plugin_name="Empty", state=None))
    assert empty_out == {"subchunks": [], "controls": {}, "vc2_xml": {}, "vc2_params": {}, "zip_json": {}, "ffbs": {}}
    assert PtxPluginState().subchunk("") is None
    legacy_state = PtxPluginState(
        manufacturer_4cc="FabF",
        product_4cc="FQ4p",
        plugin_type_4cc="FQ4s",
        state_type_4cc="FFPs",
        state_label="Legacy",
        payload_size=len(raw_a),
        payload_b64=base64.b64encode(raw_a).decode("ascii"),
    )
    leg_sc = legacy_state.subchunk("FFPs")
    assert leg_sc is not None and leg_sc.raw_bytes == raw_a
    leg_out = extract_insert_state_containers(PtxInsert("A", 0, plugin_name="Legacy", state=legacy_state))
    assert leg_out["ffbs"]["FFPs"].floats == (1.0,)
