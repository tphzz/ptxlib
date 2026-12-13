"""Clean-room, endian-aware read-only parser for legacy Pro Tools v5-v9 (``.pts``/``.pt5``/``.ptf``)."""

from __future__ import annotations

import re
import struct
from typing import Protocol

from .._core.codec import decode_ticks_relative, decode_ticks_signed, parse_directory_tree_103a
from .._core.models import (
    AUDIO_4CC_FORMAT_MAP,
    AUDIO_FORMAT_MAP,
    TICK_MASK_56,
    TICKS_PER_QUARTER,
    TRACK_FORMAT_MAP,
    TRACK_TYPE_MAP,
    ZERO_TICKS,
    PtxAudioFile,
    PtxChunk,
    PtxClip,
    PtxClipPlacement,
    PtxMidiChunk,
    PtxMidiClip,
    PtxMidiNote,
    PtxMidiPlacement,
    PtxPlaylist,
    PtxSessionInfo,
    PtxTempoEvent,
    PtxTrack,
)

_FORMAT_NAME_TO_CODE: dict[str, int] = {name: code for code, name in AUDIO_FORMAT_MAP.items()}
_LEGACY_LEAF_TAGS: frozenset[int] = frozenset({
    0x0002, 0x0003, 0x1001, 0x1007, 0x100E, 0x1014, 0x1028, 0x1033, 0x103A,
    0x104F, 0x2000, 0x2028, 0x2029, 0x204D, 0x2067, 0x251A,
})


def _u16(buf: bytes, off: int, be: bool) -> int:
    return int(struct.unpack_from(">H" if be else "<H", buf, off)[0])


def _u32(buf: bytes, off: int, be: bool) -> int:
    return int(struct.unpack_from(">I" if be else "<I", buf, off)[0])


def _i32(buf: bytes, off: int, be: bool) -> int:
    return int(struct.unpack_from(">i" if be else "<i", buf, off)[0])


def _u64(buf: bytes, off: int, be: bool) -> int:
    return int(struct.unpack_from(">Q" if be else "<Q", buf, off)[0])


def _read_lp_str_endian(buf: bytes, off: int, be: bool, max_len: int = 512) -> tuple[str, int]:
    if off < 0 or off + 4 > len(buf):
        return "", max(0, off)
    length = _u32(buf, off, be)
    if length == 0 or length > max_len or off + 4 + length > len(buf):
        return "", off + 4
    text = buf[off + 4 : off + 4 + length].decode("utf-8", errors="replace")
    return text, off + 4 + length


def _first_top_offset(buf: bytes, be: bool) -> int:
    if len(buf) >= 0x1B and buf[0x14] == 0x5A:
        ver = _u16(buf, 0x15, be)
        rsz = _u32(buf, 0x17, be)
        if ver < 0x1000 and rsz <= 0x1000:
            pos = 0x14 + 7 + rsz
            if pos < len(buf) and buf[pos] == 0x5A:
                return pos
    return 0x1F


def _walk_legacy_chunks(buf: bytes, be: bool) -> list[PtxChunk]:
    chunks: list[PtxChunk] = []
    pos = _first_top_offset(buf, be)
    limit = len(buf)
    while pos + 9 <= limit and buf[pos] == 0x5A:
        ver = _u16(buf, pos + 1, be)
        sz = _u32(buf, pos + 3, be)
        tag = _u16(buf, pos + 7, be)
        end = pos + 7 + sz
        if sz < 2 or end > limit:
            break
        chunks.append(PtxChunk(offset=pos, version=ver, size=sz, tag=tag, raw=buf[pos:end]))
        pos = end
    return chunks


def _parse_legacy_chunk_node(buf: bytes, pos: int, max_end: int, be: bool, depth: int) -> PtxChunk | None:
    if depth > 16 or pos + 9 > max_end or buf[pos] != 0x5A:
        return None
    ver = _u16(buf, pos + 1, be)
    sz = _u32(buf, pos + 3, be)
    tag = _u16(buf, pos + 7, be)
    end = pos + 7 + sz
    if ver >= 0x100 or sz < 2 or end > max_end:
        return None
    children: list[PtxChunk] = []
    if tag not in _LEGACY_LEAF_TAGS:
        scan = pos + 9
        while scan < end:
            hit = buf.find(b"\x5A", scan, end)
            if hit == -1:
                break
            child = _parse_legacy_chunk_node(buf, hit, end, be, depth + 1)
            if child is not None:
                children.append(child)
                scan = child.offset + 7 + child.size
            else:
                scan = hit + 1
    return PtxChunk(offset=pos, version=ver, size=sz, tag=tag, raw=buf[pos:end], children=children)


def parse_legacy_chunk_tree(buf: bytes, is_big_endian: bool) -> list[PtxChunk]:
    """Recursively parse top-level and nested Z-chunks from a decrypted legacy session."""
    nodes: list[PtxChunk] = []
    pos = _first_top_offset(buf, is_big_endian)
    limit = len(buf)
    while pos < limit:
        node = _parse_legacy_chunk_node(buf, pos, limit, is_big_endian, 0)
        if node is None:
            break
        nodes.append(node)
        pos = node.offset + 7 + node.size
    return nodes


def _find_legacy_subchunks(buf: bytes, tag16: int, be: bool, start: int = 9) -> list[bytes]:
    results: list[bytes] = []
    needle = struct.pack(">H" if be else "<H", tag16)
    min_start = max(0, start)
    pos = min_start + 7
    limit = len(buf)
    while pos < limit:
        hit = buf.find(needle, pos, limit)
        if hit == -1:
            break
        cstart = hit - 7
        if cstart >= min_start and buf[cstart] == 0x5A:
            ver = _u16(buf, cstart + 1, be)
            sz = _u32(buf, cstart + 3, be)
            if ver < 0x1000 and 2 <= sz <= limit - cstart - 7:
                results.append(buf[cstart : cstart + 7 + sz])
                pos = cstart + 7 + sz + 7
                continue
        pos = hit + 1
    return results


def _find_first_subchunk_span(buf: bytes, tag16: int, be: bool, start: int = 9) -> tuple[int, bytes] | None:
    needle = struct.pack(">H" if be else "<H", tag16)
    min_start = max(0, start)
    pos = min_start + 7
    limit = len(buf)
    while pos < limit:
        hit = buf.find(needle, pos, limit)
        if hit == -1:
            break
        cstart = hit - 7
        if cstart >= min_start and buf[cstart] == 0x5A:
            ver = _u16(buf, cstart + 1, be)
            sz = _u32(buf, cstart + 3, be)
            if ver < 0x1000 and 2 <= sz <= limit - cstart - 7:
                return cstart, buf[cstart : cstart + 7 + sz]
        pos = hit + 1
    return None


def _parse_legacy_version_and_header(
    buf: bytes,
    chunk_map: dict[int, PtxChunk],
    info: PtxSessionInfo,
    be: bool,
) -> None:
    info.is_legacy = True
    info.is_big_endian = be
    c03 = chunk_map.get(0x0003)
    if c03 and len(c03.raw) > 14:
        body = c03.raw[9:]
        product, p = _read_lp_str_endian(body, 1, be, max_len=128)
        if product:
            info.product_name = product
        if p + 4 <= len(body):
            nvals = _u32(body, p, be)
            p += 4
            if 1 <= nvals <= 6 and p + 4 * nvals <= len(body):
                vals = [_u32(body, p + 4 * i, be) for i in range(nvals)]
                info.legacy_major_version = vals[0]
                info.protools_version = ".".join(str(v) for v in vals[:3])
    if info.legacy_major_version is None:
        c67 = chunk_map.get(0x2067)
        if c67 and len(c67.raw) >= 24:
            vcode = _u32(c67.raw, 20, be)
            if 1 <= vcode <= 10:
                info.legacy_major_version = 2 + vcode
                info.protools_version = f"{info.legacy_major_version}.0.0"
    if info.legacy_major_version is None:
        for off in (0x40, 0x3D, 0x3A):
            if off < len(buf) and 5 <= buf[off] <= 9:
                info.legacy_major_version = int(buf[off])
                info.protools_version = f"{info.legacy_major_version}.0.0"
                break
    c28 = chunk_map.get(0x1028)
    if c28 and len(c28.body) >= 6:
        fmt_code = c28.body[0]
        info.audio_format_code = fmt_code
        info.audio_format_name = AUDIO_FORMAT_MAP.get(fmt_code, "")
        info.bit_depth = c28.body[1]
        info.sample_rate = _u32(c28.body, 2, be)
    if info.tempo_bpm is None:
        info.tempo_bpm = 120.0


def _parse_legacy_tempo_2028(raw: bytes, be: bool, info: PtxSessionInfo) -> list[PtxTempoEvent]:
    marker = b"Const\x00\x01" if be else b"Const\x01\x00"
    events: list[PtxTempoEvent] = []
    pos = raw.find(marker, 9)
    while pos != -1 and pos + 48 <= len(raw):
        tick_raw = _u64(raw, pos + 30, be)
        bpm = float(struct.unpack_from(">d" if be else "<d", raw, pos + 40)[0])
        if 1.0 <= bpm <= 1000.0 and tick_raw >= ZERO_TICKS:
            events.append(PtxTempoEvent(tick=tick_raw - ZERO_TICKS, bpm=round(bpm, 4)))
        step = _u32(raw, pos + 7, be) if pos + 11 <= len(raw) else 0
        nxt = pos + 11 + step if step > 0 else pos + 7
        pos = raw.find(marker, max(pos + 7, nxt))
    events.sort(key=lambda ev: (ev.tick, ev.bpm))
    cur_sec = 0.0
    for idx, ev in enumerate(events):
        if idx > 0:
            prev = events[idx - 1]
            cur_sec += (ev.tick - prev.tick) / float(TICKS_PER_QUARTER) * 60.0 / prev.bpm
        ev.seconds = round(cur_sec, 6)
    if events:
        info.tempo_bpm = events[0].bpm
    return events


def _parse_legacy_103a_entries(s3a: bytes, be: bool) -> list[tuple[int, int, str, str]]:
    return parse_directory_tree_103a(s3a, big_endian=be, max_entries=20000, signed_parent=True)


def _reconstruct_legacy_dir(entries: list[tuple[int, int, str, str]], idx: int) -> str:
    parts: list[str] = []
    cur = idx
    seen: set[int] = set()
    while 0 <= cur < len(entries) and cur not in seen:
        seen.add(cur)
        _k, parent, name, _t = entries[cur]
        if name:
            parts.append(name)
        cur = parent
    parts.reverse()
    return "/" + "/".join(parts) if parts else ""


def _make_legacy_audio_file(
    index: int,
    fnum: int,
    entries: list[tuple[int, int, str, str]],
    meta: tuple[int, int, int, int, int],
) -> PtxAudioFile:
    sr, ch, bd, length, fcode = meta
    if 0 <= fnum < len(entries):
        _kind, parent, name, tag4 = entries[fnum]
        dir_path = _reconstruct_legacy_dir(entries, parent)
    else:
        name, tag4, dir_path = f"file_{fnum}", "", ""
    if fcode == 0 and tag4 in AUDIO_4CC_FORMAT_MAP:
        fcode = _FORMAT_NAME_TO_CODE.get(AUDIO_4CC_FORMAT_MAP[tag4], 0)
    dur = round(length / float(sr), 6) if (sr > 0 and length > 0) else None
    full_path = f"{dir_path}/{name}" if dir_path else name
    return PtxAudioFile(
        index=index, file_number=fnum, filename=name, directory=dir_path,
        sample_rate=sr, channels=ch, bit_depth=bd, length_samples=length,
        duration_seconds=dur, format_code=fcode, path=full_path,
        file_type_4cc=tag4 if tag4.isascii() else "",
    )


def _parse_legacy_audio_files(c1004_raw: bytes, be: bool) -> tuple[str, list[PtxAudioFile]]:
    s3as = _find_legacy_subchunks(c1004_raw, 0x103A, be)
    entries = _parse_legacy_103a_entries(s3as[0], be) if s3as else []
    meta_records: list[tuple[int, tuple[int, int, int, int, int]]] = []
    for s03 in _find_legacy_subchunks(c1004_raw, 0x1003, be):
        if len(s03) < 13:
            continue
        fnum = _u32(s03, 9, be)
        s01s = _find_legacy_subchunks(s03, 0x1001, be)
        if s01s and len(s01s[0]) >= 24:
            sr, ch, bd, length, fcode = struct.unpack_from(">IBBQB" if be else "<IBBQB", s01s[0], 9)
            meta_records.append((fnum, (int(sr), int(ch), int(bd), int(length), int(fcode))))
    session_root = ""
    for _idx, (kind, parent, name, _tag4) in enumerate(entries):
        if kind == 1 and name == "Audio Files":
            session_root = _reconstruct_legacy_dir(entries, parent)
            break
    files: list[PtxAudioFile] = []
    if meta_records:
        for fnum, meta in meta_records:
            files.append(_make_legacy_audio_file(len(files), fnum, entries, meta))
        return session_root, files
    for idx, (kind, parent, name, _tag4) in enumerate(entries):
        if kind != 2 or not name or ".grp" in name.lower():
            continue
        if "Fade Files" in _reconstruct_legacy_dir(entries, parent):
            continue
        files.append(_make_legacy_audio_file(len(files), idx, entries, (0, 0, 0, 0, 0)))
    return session_root, files


def _read_var_uint_le(buf: bytes, pos: int, width: int) -> tuple[int, int]:
    if width <= 0 or width > 8 or pos + width > len(buf):
        return 0, pos
    return int.from_bytes(buf[pos : pos + width], "little"), pos + width


def _parse_legacy_three_point(s07: bytes, be: bool) -> tuple[str, int, int, int, int]:
    name, p = _read_lp_str_endian(s07, 9, be, max_len=256)
    if p + 5 > len(s07):
        return name, 0, 0, 0, 0
    _b0, b1, b2, b3, b4 = s07[p : p + 5]
    cur = p + 5
    if be:
        w_start, w_len, w_orig, w_user = b4 >> 4, b3 >> 4, b2 >> 4, b2 & 0x0F
    else:
        w_start, w_len, w_orig, w_user = b1 >> 4, b2 >> 4, b3 >> 4, b3 & 0x0F
    start_val, cur = _read_var_uint_le(s07, cur, w_start)
    len_val, cur = _read_var_uint_le(s07, cur, w_len)
    orig_val, cur = _read_var_uint_le(s07, cur, w_orig)
    user_val, _ = _read_var_uint_le(s07, cur, w_user)
    return name, start_val, len_val, orig_val, user_val


def _parse_legacy_audio_clips(c100b_raw: bytes, audio_files: list[PtxAudioFile], be: bool) -> list[PtxClip]:
    clips: list[PtxClip] = []
    for idx, s08 in enumerate(_find_legacy_subchunks(c100b_raw, 0x1008, be)):
        span = _find_first_subchunk_span(s08, 0x1007, be)
        if span is None:
            continue
        off07, s07 = span
        name, start_s, len_s, orig_ts, user_ts = _parse_legacy_three_point(s07, be)
        tail_pos = off07 + len(s07)
        af_idx: int | None = None
        af_name = ""
        if tail_pos + 4 <= len(s08):
            raw_idx = _u32(s08, tail_pos, be)
            if raw_idx < len(audio_files):
                af_idx = raw_idx
                af_name = audio_files[raw_idx].filename
        clips.append(
            PtxClip(
                index=idx, name=name or f"Clip_{idx}", clip_id="",
                audio_file_index=af_idx, audio_file_name=af_name,
                start_sample=start_s, length_samples=len_s,
                original_timestamp_samples=orig_ts, user_timestamp_samples=user_ts,
            )
        )
    return clips


def _make_legacy_placement(
    clip_idx: int,
    start_s: int,
    len_override: int,
    clips: list[PtxClip],
    sample_rate: int,
    *,
    flags: int = 0,
    color_idx: int = 0xFFFE,
) -> PtxClipPlacement:
    clip = clips[clip_idx] if 0 <= clip_idx < len(clips) else None
    length_s = len_override if len_override > 0 else (clip.length_samples if clip else 0)
    cname = clip.name if clip else f"Clip_{clip_idx}"
    af_name = clip.audio_file_name if clip else ""
    s_sec = round(start_s / float(sample_rate), 6) if sample_rate > 0 else None
    d_sec = round(length_s / float(sample_rate), 6) if sample_rate > 0 else None
    return PtxClipPlacement(
        channel=0, clip_index=clip_idx, clip_name=cname, audio_file_name=af_name,
        start_sample=start_s, length_samples=length_s, end_sample=start_s + length_s,
        color_index=color_idx, start_seconds=s_sec, duration_seconds=d_sec,
        flags=flags, is_muted=bool(flags & 0x02),
    )


def _parse_legacy_1012_lanes(
    c1012_raw: bytes,
    clips: list[PtxClip],
    sample_rate: int,
    be: bool,
) -> list[tuple[str, list[PtxClipPlacement]]]:
    lanes: list[tuple[str, list[PtxClipPlacement]]] = []
    for s11 in _find_legacy_subchunks(c1012_raw, 0x1011, be):
        lane_name, _ = _read_lp_str_endian(s11, 9, be, max_len=256)
        placements: list[PtxClipPlacement] = []
        for s0f in _find_legacy_subchunks(s11, 0x100F, be):
            s0es = _find_legacy_subchunks(s0f, 0x100E, be)
            if not s0es or len(s0es[0]) < 20:
                continue
            body = s0es[0][9:]
            cidx = _u32(body, 2, be)
            _b0, b1, b2, b3, b4 = body[6:11]
            w_start, w_len = (b4 >> 4, b3 >> 4) if be else (b1 >> 4, b2 >> 4)
            start_s, cur = _read_var_uint_le(body, 11, w_start)
            len_s, _ = _read_var_uint_le(body, cur, w_len)
            placements.append(_make_legacy_placement(cidx, start_s, len_s, clips, sample_rate))
        lanes.append((lane_name, placements))
    return lanes


def _parse_legacy_1054_lanes(
    c1054_raw: bytes,
    clips: list[PtxClip],
    sample_rate: int,
    be: bool,
) -> list[tuple[str, list[PtxClipPlacement]]]:
    lanes: list[tuple[str, list[PtxClipPlacement]]] = []
    for s52 in _find_legacy_subchunks(c1054_raw, 0x1052, be):
        lane_name, _ = _read_lp_str_endian(s52, 9, be, max_len=256)
        placements: list[PtxClipPlacement] = []
        for s50 in _find_legacy_subchunks(s52, 0x1050, be):
            s4fs = _find_legacy_subchunks(s50, 0x104F, be)
            if not s4fs or len(s4fs[0]) < 24:
                continue
            s4f = s4fs[0]
            cidx = _u32(s4f, 11, be)
            start_s = _u64(s4f, 16, be) & TICK_MASK_56
            flags = s4f[24] if len(s4f) > 24 else 0
            color = _u16(s4f, 25, be) if len(s4f) > 26 else 0xFFFE
            placements.append(_make_legacy_placement(cidx, start_s, 0, clips, sample_rate, flags=flags, color_idx=color))
        lanes.append((lane_name, placements))
    return lanes


def _clone_placement_channel(plc: PtxClipPlacement, ch_i: int) -> PtxClipPlacement:
    return PtxClipPlacement(
        channel=ch_i, clip_index=plc.clip_index, clip_name=plc.clip_name,
        audio_file_name=plc.audio_file_name, start_sample=plc.start_sample,
        length_samples=plc.length_samples, end_sample=plc.end_sample,
        color_index=plc.color_index, start_seconds=plc.start_seconds,
        duration_seconds=plc.duration_seconds, flags=plc.flags, is_muted=plc.is_muted,
    )


def _decode_legacy_playlists_1015(
    c1015_raw: bytes,
    lanes: list[tuple[str, list[PtxClipPlacement]]],
    be: bool,
) -> list[PtxPlaylist]:
    playlists: list[PtxPlaylist] = []
    for pi, s14 in enumerate(_find_legacy_subchunks(c1015_raw, 0x1014, be)):
        pname, off = _read_lp_str_endian(s14, 9, be, max_len=256)
        if not pname or off + 5 > len(s14):
            continue
        ch_count = _u32(s14, off + 1, be)
        lp = off + 5
        lane_idxs = (
            [_u16(s14, lp + 2 * i, be) for i in range(ch_count)]
            if (0 < ch_count <= 64 and lp + 2 * ch_count <= len(s14))
            else []
        )
        placements: list[PtxClipPlacement] = []
        for ch_i, lidx in enumerate(lane_idxs):
            if 0 <= lidx < len(lanes):
                placements.extend(_clone_placement_channel(p, ch_i) for p in lanes[lidx][1])
        playlists.append(
            PtxPlaylist(
                index=pi, name=pname, playlist_id="",
                channel_count=len(lane_idxs) if lane_idxs else max(1, ch_count if ch_count <= 64 else 1),
                lane_indices=lane_idxs, placements=placements,
            )
        )
    return playlists


def _parse_legacy_tracks_2519(c2519_raw: bytes, be: bool) -> list[PtxTrack]:
    tracks: list[PtxTrack] = []
    seen: set[tuple[str, str]] = set()
    for sub in _find_legacy_subchunks(c2519_raw, 0x251A, be):
        if len(sub) < 15:
            continue
        tcode, fbyte = sub[9], sub[10]
        name, _ = _read_lp_str_endian(sub, 11, be, max_len=256)
        if not name:
            continue
        ttype = TRACK_TYPE_MAP.get(tcode, f"Type_{tcode}")
        key = (ttype, name)
        if key in seen:
            continue
        seen.add(key)
        if ttype in ("Vca", "BasicFolder", "Midi", "Video"):
            fmt_str, ch_cnt = "None", 0
        else:
            fmt_str, ch_cnt = TRACK_FORMAT_MAP.get(fbyte, ("Mono", 1))
        tracks.append(
            PtxTrack(
                index=len(tracks), name=name, uuid_hex="", uuid_braced="",
                track_type=ttype, format=fmt_str, channel_count=ch_cnt,
                timebase="Ticks" if ttype in ("Midi", "Instrument") else "Samples",
            )
        )
    return tracks


def _build_legacy_tracks_and_playlists(
    chunk_map: dict[int, PtxChunk],
    lanes: list[tuple[str, list[PtxClipPlacement]]],
    be: bool,
) -> tuple[list[PtxTrack], list[PtxPlaylist]]:
    c1015 = chunk_map.get(0x1015)
    playlists = _decode_legacy_playlists_1015(c1015.raw, lanes, be) if c1015 else []
    c2519 = chunk_map.get(0x2519)
    tracks = _parse_legacy_tracks_2519(c2519.raw, be) if c2519 else []
    if tracks:
        audio_by_name = {t.name: t for t in tracks if t.track_type == "Audio"}
        for pl in playlists:
            trk = audio_by_name.get(pl.name)
            if trk is not None:
                pl.track_name = trk.name
                if not trk.clips:
                    trk.clips = list(pl.placements)
                if pl.channel_count > trk.channel_count:
                    trk.channel_count = pl.channel_count
                    trk.format = "Stereo" if pl.channel_count == 2 else trk.format
            else:
                pl.is_alternate = True
                m = re.match(r"^(.*)\.\d+$", pl.name)
                if m and m.group(1) in audio_by_name:
                    parent = audio_by_name[m.group(1)]
                    pl.track_name = parent.name
                    parent.alternate_playlists.append(pl)
        return tracks, playlists
    if playlists:
        for pl in playlists:
            ch = max(1, pl.channel_count)
            fmt_str = "Stereo" if ch == 2 else ("Mono" if ch == 1 else f"{ch}ch")
            pl.track_name = pl.name
            tracks.append(
                PtxTrack(
                    index=len(tracks), name=pl.name, uuid_hex="", uuid_braced="",
                    track_type="Audio", format=fmt_str, channel_count=ch,
                    clips=list(pl.placements),
                )
            )
        return tracks, playlists
    for lname, plc in lanes:
        tracks.append(
            PtxTrack(
                index=len(tracks), name=lname or f"Audio {len(tracks) + 1}", uuid_hex="", uuid_braced="",
                track_type="Audio", format="Mono", channel_count=1, clips=list(plc),
            )
        )
    return tracks, playlists


def _parse_legacy_midi_chunks_2000(raw: bytes, be: bool) -> list[PtxMidiChunk]:
    chunks: list[PtxMidiChunk] = []
    pos = 13
    while pos + 12 <= len(raw) and raw[pos : pos + 6] == b"MdChun":
        msz = _u32(raw, pos + 8, be)
        mend = pos + 12 + msz
        if mend > len(raw):
            break
        notes: list[PtxMidiNote] = []
        nstart = pos + 12
        if nstart + 15 <= mend and raw[nstart : nstart + 5] == b"MdNLB":
            n_notes = _u32(raw, nstart + 11, be)
            r = nstart + 15
            for _ in range(min(n_notes, (mend - r) // 35)):
                tick = decode_ticks_signed(_u64(raw, r, be) & TICK_MASK_56)
                pitch = raw[r + 8] & 0x7F
                dur = _u64(raw, r + 9, be) & TICK_MASK_56
                vel = raw[r + 17] & 0x7F
                notes.append(PtxMidiNote(tick=tick, pitch=pitch, duration_ticks=dur, velocity=vel))
                r += 35
        chunks.append(PtxMidiChunk(index=len(chunks), notes=notes))
        pos = mend
    return chunks


def _parse_legacy_midi_clips_2002(raw: bytes, be: bool) -> list[PtxMidiClip]:
    clips: list[PtxMidiClip] = []
    for idx, s01 in enumerate(_find_legacy_subchunks(raw, 0x2001, be)):
        span = _find_first_subchunk_span(s01, 0x1007, be)
        if span is None:
            continue
        off07, s07 = span
        name, raw_start, length_t, _o, _u = _parse_legacy_three_point(s07, be)
        tail_pos = off07 + len(s07)
        cidx = _u32(s01, tail_pos, be) if tail_pos + 4 <= len(s01) else idx
        clips.append(
            PtxMidiClip(
                index=idx, name=name or f"MIDI_{idx}",
                start_tick=decode_ticks_signed(raw_start), length_ticks=length_t,
                chunk_index=cidx,
            )
        )
    return clips


def _parse_legacy_midi_tracks_1058(
    raw: bytes,
    mclips: list[PtxMidiClip],
    default_bpm: float,
    be: bool,
) -> dict[str, list[PtxMidiPlacement]]:
    playlists: dict[str, list[PtxMidiPlacement]] = {}
    sec_per_tick = 60.0 / (default_bpm * TICKS_PER_QUARTER) if default_bpm > 0 else 0.0
    for s57 in _find_legacy_subchunks(raw, 0x1057, be):
        tname, _ = _read_lp_str_endian(s57, 9, be, max_len=256)
        if not tname:
            continue
        placements: list[PtxMidiPlacement] = []
        for s4f in _find_legacy_subchunks(s57, 0x104F, be):
            if len(s4f) < 24:
                continue
            cidx = _u32(s4f, 11, be)
            start_tick = decode_ticks_relative(_u64(s4f, 16, be) & TICK_MASK_56)
            flags = s4f[24] if len(s4f) > 24 else 0
            mc = mclips[cidx] if 0 <= cidx < len(mclips) else None
            lticks = mc.length_ticks if mc else 0
            cname = mc.name if mc else f"MIDI_{cidx}"
            s_sec = round(start_tick * sec_per_tick, 6) if sec_per_tick > 0 else None
            d_sec = round(lticks * sec_per_tick, 6) if (sec_per_tick > 0 and lticks > 0) else None
            placements.append(
                PtxMidiPlacement(
                    clip_index=cidx, clip_name=cname, start_tick=start_tick,
                    length_ticks=lticks, flags=flags, is_muted=bool(flags & 0x02),
                    start_seconds=s_sec, duration_seconds=d_sec,
                )
            )
        playlists[tname] = placements
    return playlists


class _LegacySessionTarget(Protocol):
    info: PtxSessionInfo
    chunks: list[PtxChunk]
    chunk_map: dict[int, PtxChunk]
    tempo_events: list[PtxTempoEvent]
    audio_files: list[PtxAudioFile]
    clips: list[PtxClip]
    tracks: list[PtxTrack]
    playlists: list[PtxPlaylist]
    midi_chunks: list[PtxMidiChunk]
    midi_clips: list[PtxMidiClip]
    midi_playlists: dict[str, list[PtxMidiPlacement]]


def populate_legacy_session(session: _LegacySessionTarget, decrypted: bytes, is_big_endian: bool) -> None:
    """Populate a :class:`PtxSession` instance from a decrypted legacy PT5-PT9 buffer."""
    session.chunks = _walk_legacy_chunks(decrypted, is_big_endian)
    session.chunk_map = {c.tag: c for c in session.chunks}
    _parse_legacy_version_and_header(decrypted, session.chunk_map, session.info, is_big_endian)
    c28 = session.chunk_map.get(0x2028)
    if c28:
        session.tempo_events = _parse_legacy_tempo_2028(c28.raw, is_big_endian, session.info)
    c1004 = session.chunk_map.get(0x1004)
    if c1004:
        root, files = _parse_legacy_audio_files(c1004.raw, is_big_endian)
        if root:
            session.info.session_root = root
        session.audio_files = files
    c100b = session.chunk_map.get(0x100B)
    if c100b:
        session.clips = _parse_legacy_audio_clips(c100b.raw, session.audio_files, is_big_endian)
    sr = session.info.sample_rate
    c1054 = session.chunk_map.get(0x1054)
    c1012 = session.chunk_map.get(0x1012)
    lanes = (
        _parse_legacy_1054_lanes(c1054.raw, session.clips, sr, is_big_endian)
        if c1054 and len(c1054.raw) > 13
        else (_parse_legacy_1012_lanes(c1012.raw, session.clips, sr, is_big_endian) if c1012 else [])
    )
    session.tracks, session.playlists = _build_legacy_tracks_and_playlists(session.chunk_map, lanes, is_big_endian)
    c2000 = session.chunk_map.get(0x2000)
    c2002 = session.chunk_map.get(0x2002)
    c1058 = session.chunk_map.get(0x1058)
    if c2000:
        session.midi_chunks = _parse_legacy_midi_chunks_2000(c2000.raw, is_big_endian)
    if c2002:
        session.midi_clips = _parse_legacy_midi_clips_2002(c2002.raw, is_big_endian)
    if c1058:
        session.midi_playlists = _parse_legacy_midi_tracks_1058(
            c1058.raw, session.midi_clips, session.info.tempo_bpm or 120.0, is_big_endian,
        )
        known_midi = {t.name: t for t in session.tracks if t.track_type in ("Midi", "Instrument")}
        for tname, mpls in session.midi_playlists.items():
            if tname in known_midi:
                known_midi[tname].midi_clips = list(mpls)
            else:
                session.tracks.append(
                    PtxTrack(
                        index=len(session.tracks), name=tname, uuid_hex="", uuid_braced="",
                        track_type="Midi", format="None", channel_count=0,
                        timebase="Ticks", midi_clips=list(mpls),
                    )
                )
