"""Binary codec, Z-chunk traversal, control curves, and ``0x0002`` offset-index maintenance for ``.ptx``."""

from __future__ import annotations

import bisect
from collections import Counter
from collections.abc import Iterator, Sequence
import re
import struct

from .io import (
    atomic_write_bytes as atomic_write_bytes,
    is_safe_basename as is_safe_basename,
    is_unc_or_network_path as is_unc_or_network_path,
    is_unsafe_local_path as is_unsafe_local_path,
    read_file_bounded as read_file_bounded,
)
from .models import (
    FPS_CODE_MAP,
    PT12_COLOR_PALETTE,
    PTX_MAGIC,
    SLOT_LETTERS_LOWER,
    ZERO_TICKS,
    PtxAutomationPoint,
    PtxChunk,
    PtxCorruptFileError,
    PtxUnsupportedTemplateError,
    PtxValidationError,
)

_XOR_TABLES: tuple[bytes, ...] = tuple(bytes(b ^ k for b in range(256)) for k in range(256))


def format_ptsl_uuid(raw16: bytes) -> str:
    """Format a 16-byte PTX object UUID into PTSL's braced ``{XXXXXXXX-...}`` form."""
    if len(raw16) != 16:
        return ""
    a, b, c, d = raw16[0:4].hex(), raw16[4:8].hex(), raw16[8:12].hex(), raw16[12:16].hex()
    return f"{{{a}-{b}-{c}-{d}}}"


def format_rfc_uuid(raw16: bytes) -> str:
    """Format a 16-byte big-endian UUID into standard 8-4-4-4-12 hyphenated form."""
    if len(raw16) != 16:
        return ""
    h = raw16.hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def decode_slot_mask(mask16: int) -> list[str]:
    """Decode a 10-bit Insert/Send slot bitmask into lowercase slot letters ``a..j``."""
    return [SLOT_LETTERS_LOWER[i] for i in range(10) if mask16 & (1 << i)]


def encode_slot_mask(slots: list[str]) -> int:
    """Encode lowercase slot letters ``a..j`` into a 10-bit bitmask."""
    mask = 0
    for ch in slots:
        idx = SLOT_LETTERS_LOWER.find(str(ch).lower())
        if 0 <= idx < 10:
            mask |= 1 << idx
    return mask


def group_id_to_label(id_number: int) -> str:
    """Format a Pro Tools numeric group ID (``-1`` = ``!``, ``1..26`` = ``a..z``, ``27..104`` = ``2a..4z``)."""
    if id_number == -1:
        return "!"
    if 1 <= id_number <= 26:
        return chr(ord("a") + id_number - 1)
    if 27 <= id_number <= 104:
        bank = (id_number - 1) // 26 + 1
        letter = chr(ord("a") + (id_number - 1) % 26)
        return f"{bank}{letter}"
    return str(id_number)


def lookup_pt_color_rgb(color_index: int) -> tuple[int, int, int] | None:
    """Return ``(r, g, b)`` for a known Pro Tools 12 track colour palette index, or ``None``."""
    return PT12_COLOR_PALETTE.get(color_index)


def decode_ticks_signed(raw_ticks: int, *, zero_origin: int = ZERO_TICKS) -> int:
    """Convert an unsigned Pro Tools tick timestamp into a signed offset relative to *zero_origin*.

    Timestamps within the upper half around *zero_origin* (including negative pre-roll slightly below
    ``ZERO_TICKS``) return ``raw_ticks - zero_origin``; small already-relative ticks return unchanged.
    """
    val = int(raw_ticks)
    if zero_origin > 0 and val >= zero_origin // 2:
        return val - zero_origin
    return val


def decode_ticks_relative(raw_ticks: int) -> int:
    """Convert an unsigned Pro Tools tick timestamp into non-negative ticks relative to ``ZERO_TICKS``."""
    return max(0, decode_ticks_signed(raw_ticks))


def format_timecode(start_frames: int, fps_code: int) -> str:
    """Format an integer frame offset using a Pro Tools ``0x204d`` frame-rate code."""
    entry = FPS_CODE_MAP.get(fps_code)
    if entry is None or start_frames < 0:
        return ""
    _real_fps, nominal_fps, _label, is_drop = entry
    frames = start_frames
    if is_drop:
        scale = max(1, nominal_fps // 30)
        drop_per_min = 2 * scale
        one_min = 60 * nominal_fps - drop_per_min
        ten_min = 600 * nominal_fps - 9 * drop_per_min
        q, rem = divmod(frames, ten_min)
        frames += (9 * drop_per_min) * q + (drop_per_min * ((rem - drop_per_min) // one_min) if rem >= drop_per_min else 0)
    hours = frames // (3600 * nominal_fps)
    minutes = (frames // (60 * nominal_fps)) % 60
    seconds = (frames // nominal_fps) % 60
    rem_frames = frames % nominal_fps
    sep = ";" if is_drop else ":"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{sep}{rem_frames:02d}"


def _derive_ptx_xor_delta(xor_value: int) -> int:
    """Derive the deterministic 4 KB rolling-XOR delta for ``xor_type == 0x05``."""
    for i in range(256):
        if ((i * 11) & 0xFF) == xor_value:
            return (-i) & 0xFF
    return 0


def _estimate_mode_xor_delta(raw: bytes, nblocks: int) -> int:
    modes = [
        Counter(raw[b * 0x1000 : min(len(raw), (b + 1) * 0x1000)]).most_common(1)[0][0]
        for b in range(min(6, nblocks))
    ]
    deltas = [(modes[i + 1] - modes[i]) & 0xFF for i in range(len(modes) - 1)]
    return Counter(deltas).most_common(1)[0][0]


def _apply_block_xor(data: bytes, delta: int, k0: int) -> bytes:
    if len(data) <= 0x14:
        return bytes(data)
    parts: list[bytes] = [data[:0x14]]
    nblocks = (len(data) + 0xFFF) // 0x1000
    for block_idx in range(nblocks):
        key = (k0 + block_idx * delta) & 0xFF
        start = 0x14 if block_idx == 0 else block_idx * 0x1000
        end = min(len(data), (block_idx + 1) * 0x1000)
        chunk = data[start:end]
        parts.append(chunk if key == 0 else chunk.translate(_XOR_TABLES[key]))
    return b"".join(parts)


def _is_plausible_ptx_plaintext(buf: bytes) -> bool:
    if len(buf) <= 0x1F or buf[0x14] != 0x5A or buf[0x1F] != 0x5A:
        return False
    chunks = iter_top_chunks(buf)
    if not chunks:
        return False
    last = chunks[-1]
    return last.offset + 7 + last.size == len(buf)


def decrypt_ptx(raw: bytes) -> tuple[bytes, int]:
    """Decrypt a Pro Tools v10+ ``.ptx``/``.ptxt`` buffer and return ``(decrypted, xor_delta)``."""
    if len(raw) < 0x20:
        raise PtxValidationError(f"File too small to be a .ptx session ({len(raw)} bytes)")
    if not raw.startswith(PTX_MAGIC):
        raise PtxValidationError(f"Unrecognized .ptx magic header: {raw[:20]!r}")
    if raw[0x11] != 0:
        raise PtxUnsupportedTemplateError("Big-endian legacy Pro Tools sessions are not supported (.ptx v10+ only)")
    xor_type = raw[0x12]
    if xor_type == 0x01:
        raise PtxUnsupportedTemplateError("Legacy Pro Tools v5-v9 (.pts/.ptf) encryption is not supported (.ptx v10+ only)")

    k0 = raw[0x14] ^ 0x5A
    nblocks = (len(raw) + 0xFFF) // 0x1000
    if nblocks <= 1:
        dec = _apply_block_xor(raw, 0, k0)
        if not _is_plausible_ptx_plaintext(dec):
            raise PtxCorruptFileError("Decrypted .ptx payload has corrupt or truncated top-level Z-chunk structure")
        delta = _derive_ptx_xor_delta(raw[0x13]) if xor_type == 0x05 else 0
        return dec, delta

    if xor_type == 0x05:
        alg_delta = _derive_ptx_xor_delta(raw[0x13])
        alg_dec = _apply_block_xor(raw, alg_delta, k0)
        if _is_plausible_ptx_plaintext(alg_dec):
            return alg_dec, alg_delta

    mode_delta = _estimate_mode_xor_delta(raw, nblocks)
    mode_dec = _apply_block_xor(raw, mode_delta, k0)
    if not _is_plausible_ptx_plaintext(mode_dec):
        raise PtxCorruptFileError("Decrypted .ptx payload failed Z-chunk structural validation")
    return mode_dec, mode_delta


def _derive_legacy_xor_delta(xor_value: int) -> int:
    """Derive the byte-rolling XOR delta for legacy ``xor_type == 0x01`` (53 * 29 == 1 mod 256)."""
    return (xor_value * 29) & 0xFF


def _apply_byte_rolling_xor(data: bytes, delta: int, k0: int) -> bytes:
    if len(data) <= 0x14:
        return bytes(data)
    table = bytes((k0 + j * delta) & 0xFF for j in range(256))
    mask_block = table * 256
    mask_int = int.from_bytes(mask_block, "little")
    payload = data[0x14:]
    parts: list[bytes] = [data[:0x14]]
    block_size = 65536
    for off in range(0, len(payload), block_size):
        chunk = payload[off : off + block_size]
        clen = len(chunk)
        if clen == block_size:
            xored = int.from_bytes(chunk, "little") ^ mask_int
        else:
            xored = int.from_bytes(chunk, "little") ^ int.from_bytes(mask_block[:clen], "little")
        parts.append(xored.to_bytes(clen, "little"))
    return b"".join(parts)


def _legacy_first_chunk_offset(buf: bytes, is_big_endian: bool) -> int:
    if len(buf) < 0x1B or buf[0x14] != 0x5A:
        return -1
    ver, root_size = struct.unpack_from(">HI" if is_big_endian else "<HI", buf, 0x15)
    if ver >= 0x1000 or root_size > 0x1000:
        return -1
    first_pos = 0x14 + 7 + root_size
    return first_pos if first_pos < len(buf) and buf[first_pos] == 0x5A else -1


def _is_plausible_legacy_plaintext(buf: bytes, is_big_endian: bool) -> bool:
    pos = _legacy_first_chunk_offset(buf, is_big_endian)
    if pos < 0:
        return False
    fmt = ">HIH" if is_big_endian else "<HIH"
    limit = len(buf)
    count = 0
    while pos < limit:
        if pos + 9 > limit or buf[pos] != 0x5A:
            return False
        ver, size, _tag = struct.unpack_from(fmt, buf, pos + 1)
        if ver >= 0x1000 or size < 2 or pos + 7 + size > limit:
            return False
        pos += 7 + size
        count += 1
    return count > 0 and pos == limit


def _decrypt_legacy_byte_xor(raw: bytes, is_big_endian: bool, k0: int) -> tuple[bytes, int]:
    alg_delta = _derive_legacy_xor_delta(raw[0x13])
    alg_dec = _apply_byte_rolling_xor(raw, alg_delta, k0)
    if _is_plausible_legacy_plaintext(alg_dec, is_big_endian):
        return alg_dec, alg_delta
    prefix = raw[: min(len(raw), 4096)]
    for cand in range(256):
        if cand == alg_delta:
            continue
        pdec = _apply_byte_rolling_xor(prefix, cand, k0)
        if _legacy_first_chunk_offset(pdec, is_big_endian) < 0:
            continue
        full_dec = _apply_byte_rolling_xor(raw, cand, k0)
        if _is_plausible_legacy_plaintext(full_dec, is_big_endian):
            return full_dec, cand
    raise PtxCorruptFileError("Decrypted legacy Pro Tools payload failed Z-chunk structural validation")


def decrypt_pt_legacy(raw: bytes) -> tuple[bytes, int, bool]:
    """Decrypt Pro Tools v5-v12+ buffers (including legacy ``xor_type=0x01`` and big-endian).

    Returns ``(decrypted, xor_delta, is_big_endian)``.
    """
    if len(raw) < 0x20:
        raise PtxValidationError(f"File too small to be a Pro Tools session ({len(raw)} bytes)")
    if not raw.startswith(PTX_MAGIC):
        raise PtxValidationError(f"Unrecognized Pro Tools magic header: {raw[:20]!r}")
    is_big_endian = bool(raw[0x11])
    xor_type = raw[0x12]
    if xor_type == 0x05 and not is_big_endian:
        dec, delta = decrypt_ptx(raw)
        return dec, delta, False
    k0 = raw[0x14] ^ 0x5A
    if xor_type == 0x01:
        dec, delta = _decrypt_legacy_byte_xor(raw, is_big_endian, k0)
        return dec, delta, is_big_endian
    if xor_type == 0x05:
        nblocks = (len(raw) + 0xFFF) // 0x1000
        candidates = [0] if nblocks <= 1 else [_derive_ptx_xor_delta(raw[0x13]), _estimate_mode_xor_delta(raw, nblocks)]
        for delta in candidates:
            dec = _apply_block_xor(raw, delta, k0)
            if _is_plausible_legacy_plaintext(dec, True):
                return dec, delta, True
        raise PtxCorruptFileError("Decrypted big-endian Pro Tools payload failed Z-chunk structural validation")
    raise PtxUnsupportedTemplateError(f"Unsupported Pro Tools encryption type: 0x{xor_type:02x}")


def encrypt_ptx(decrypted: bytes, delta: int, k0: int = 0) -> bytes:
    """Re-apply Pro Tools' 4 KB rolling block-XOR obfuscation."""
    return _apply_block_xor(decrypted, delta, k0)


def iter_top_chunk_headers(
    buf: bytes | bytearray | memoryview,
    *,
    strict: bool = False,
) -> Iterator[tuple[int, int, int, int]]:
    """Yield ``(offset, version, size, tag)`` for every top-level Z-chunk without slicing payload bytes."""
    mv = memoryview(buf)
    pos = 0x1F
    limit = len(mv)
    while pos < limit:
        if pos + 9 > limit or mv[pos] != 0x5A:
            if strict:
                raise PtxCorruptFileError(f"Invalid top-level Z-chunk header at offset 0x{pos:x}")
            break
        version = struct.unpack_from("<H", mv, pos + 1)[0]
        size = struct.unpack_from("<I", mv, pos + 3)[0]
        tag = struct.unpack_from("<H", mv, pos + 7)[0]
        end = pos + 7 + size
        if size < 2 or end > limit:
            if strict:
                raise PtxCorruptFileError(f"Truncated Z-chunk 0x{tag:04x} at 0x{pos:x} (size={size})")
            break
        yield pos, version, size, tag
        pos = end


def iter_top_chunks(buf: bytes, *, strict: bool = False) -> list[PtxChunk]:
    """Enumerate all top-level Z-chunks beginning at offset ``0x1F``."""
    return [
        PtxChunk(offset=pos, version=version, size=size, tag=tag, raw=buf[pos : pos + 7 + size])
        for pos, version, size, tag in iter_top_chunk_headers(buf, strict=strict)
    ]


_LEAF_ZCHUNK_TAGS: frozenset[int] = frozenset({
    0x0002, 0x0003, 0x0F3C, 0x1000, 0x1001, 0x1014, 0x1017, 0x1028, 0x1029, 0x1033,
    0x1038, 0x103A, 0x2000, 0x2010, 0x2023, 0x2024, 0x2028, 0x2029, 0x2037, 0x204D,
    0x2056, 0x2058, 0x2066, 0x2067, 0x210B, 0x210C, 0x242B, 0x2433, 0x252C, 0x258E,
    0x2602, 0x260A, 0x260B, 0x260E, 0x2611, 0x2625, 0x2626, 0x2628, 0x262F, 0x2633,
    0x4301, 0x4403, 0x4420, 0x4823,
})
_OPAQUE_SKIP_TAGS: frozenset[int] = frozenset({0x1038, 0x2627, 0x2615, 0x4823})
MAX_VERIFIED_CHUNK_VERSION: dict[int, int] = {
    0x1028: 10,
    0x2016: 36,
    0x204D: 7,
    0x251A: 10,
    0x2628: 5,
    0x2613: 10,
}


def check_chunk_version_write(tag: int, version: int) -> None:
    """Reject unrecognized newer chunk versions before mutating version-sensitive or tail-relative fields."""
    max_ver = MAX_VERIFIED_CHUNK_VERSION.get(tag)
    if max_ver is not None and version > max_ver:
        raise PtxUnsupportedTemplateError(
            f"Unsupported newer chunk 0x{tag:04x} version {version} (max verified write version is {max_ver})"
        )


def warn_chunk_version_read(
    warnings: list[str],
    tag: int,
    version: int,
    *,
    seen: set[tuple[int, int]] | None = None,
) -> None:
    """Record a permissive read warning when a chunk's version exceeds the verified maximum."""
    max_ver = MAX_VERIFIED_CHUNK_VERSION.get(tag)
    if max_ver is None or version <= max_ver:
        return
    key = (tag, version)
    if seen is not None:
        if key in seen:
            return
        seen.add(key)
    warnings.append(
        f"Unrecognized newer chunk 0x{tag:04x} version {version} (max verified is {max_ver}); parsed permissively"
    )
_COUNTED_LIST_ZCHUNK_TAGS: frozenset[int] = frozenset({
    0x0F3D, 0x1004, 0x1015, 0x1018, 0x1054, 0x1058, 0x202B, 0x2107, 0x2603,
    0x2624, 0x262A, 0x2630, 0x2634, 0x2637,
})


def _is_plausible_zchunk_tag(tag: int) -> bool:
    return (
        tag in (0x0002, 0x0003, 0x0F3C, 0x0F3D)
        or (0x1000 <= tag <= 0x10FF)
        or (0x2000 <= tag <= 0x27FF)
        or (0x4300 <= tag <= 0x48FF)
    )


def _parse_chunk_node(buf: bytes, pos: int, max_end: int, depth: int) -> PtxChunk | None:
    if depth > 32 or pos + 9 > max_end or buf[pos] != 0x5A:
        return None
    version = struct.unpack_from("<H", buf, pos + 1)[0]
    if version >= 0x0100:
        return None
    size = struct.unpack_from("<I", buf, pos + 3)[0]
    end = pos + 7 + size
    if size < 2 or end > max_end:
        return None
    tag = struct.unpack_from("<H", buf, pos + 7)[0]
    if depth > 0 and not _is_plausible_zchunk_tag(tag):
        return None
    children: list[PtxChunk] = []
    if tag not in _LEAF_ZCHUNK_TAGS:
        if tag == 0x104F:
            scan = pos + 29
        elif tag in _COUNTED_LIST_ZCHUNK_TAGS:
            scan = pos + 13
        else:
            scan = pos + 9
        while scan < end:
            hit = buf.find(b"\x5A", scan, end)
            if hit == -1:
                break
            child = _parse_chunk_node(buf, hit, end, depth + 1)
            if child is not None:
                children.append(child)
                scan = child.offset + 7 + child.size
            else:
                scan = hit + 1
    return PtxChunk(offset=pos, version=version, size=size, tag=tag, raw=buf[pos:end], children=children)


def parse_chunk_tree(buf: bytes, start: int = 0x1F) -> list[PtxChunk]:
    """Recursively parse nested Z-chunks starting at *start* for inspection and debugging."""
    nodes: list[PtxChunk] = []
    pos = start
    limit = len(buf)
    while pos < limit:
        node = _parse_chunk_node(buf, pos, limit, 0)
        if node is None:
            break
        nodes.append(node)
        pos = node.offset + 7 + node.size
    return nodes


def normalize_ptx_uuid16(value: str | bytes) -> bytes:
    """Normalize raw 16-byte, hex, hyphenated, or PTSL braced UUID into 16 raw bytes."""
    if isinstance(value, (bytes, bytearray)):
        if len(value) != 16:
            raise PtxValidationError(f"UUID bytes must be 16 bytes, got {len(value)}")
        return bytes(value)
    cleaned = str(value).strip().strip("{}").replace("-", "")
    if len(cleaned) != 32:
        raise PtxValidationError(f"Invalid PTX UUID string: {value!r}")
    try:
        return bytes.fromhex(cleaned)
    except ValueError as exc:
        raise PtxValidationError(f"Invalid PTX UUID string: {value!r}") from exc


def find_zchunk_offset(
    buf: bytearray | bytes,
    tag: int,
    start: int = 0,
    end: int | None = None,
) -> int:
    """Return the first valid Z-chunk offset matching *tag* within ``buf[start:end]``, or ``-1``."""
    limit = len(buf) if end is None else min(len(buf), end)
    needle = struct.pack("<H", tag)
    pos = max(0, start) + 7
    while pos < limit:
        hit = buf.find(needle, pos, limit)
        if hit == -1:
            return -1
        off = hit - 7
        if off >= start and buf[off] == 0x5A:
            ver = struct.unpack_from("<H", buf, off + 1)[0]
            sz = struct.unpack_from("<I", buf, off + 3)[0]
            if ver < 0x1000 and 2 <= sz and off + 7 + sz <= limit:
                return off
        pos = hit + 1
    return -1


def read_zchunk_at(
    raw: bytes | bytearray,
    pos: int,
    *,
    expected_tag: int | None = None,
    limit: int | None = None,
) -> tuple[int, bytes, int]:
    """Read one validated Z-chunk at *pos* and return ``(tag, chunk_bytes, next_pos)``."""
    end_lim = len(raw) if limit is None else min(len(raw), limit)
    if pos < 0 or pos + 9 > end_lim or raw[pos] != 0x5A:
        raise PtxCorruptFileError(f"Expected Z-chunk header at offset 0x{pos:x}")
    sz = struct.unpack_from("<I", raw, pos + 3)[0]
    tag = struct.unpack_from("<H", raw, pos + 7)[0]
    end = pos + 7 + sz
    if sz < 2 or end > end_lim:
        raise PtxCorruptFileError(f"Truncated Z-chunk 0x{tag:04x} at offset 0x{pos:x}")
    if expected_tag is not None and tag != expected_tag:
        raise PtxCorruptFileError(f"Expected Z-chunk 0x{expected_tag:04x} at 0x{pos:x}, found 0x{tag:04x}")
    return tag, bytes(raw[pos:end]), end


def walk_sequential_zchunks(
    raw: bytes | bytearray,
    start: int,
    count: int,
    *,
    expected_tag: int | None = None,
    limit: int | None = None,
) -> tuple[list[bytes], int]:
    """Deterministically walk *count* contiguous Z-chunks from *start*."""
    items: list[bytes] = []
    pos = start
    for _ in range(count):
        _tag, chunk_raw, pos = read_zchunk_at(raw, pos, expected_tag=expected_tag, limit=limit)
        items.append(chunk_raw)
    return items, pos


def find_subchunk_spans_skip(
    buf: bytes | bytearray,
    tag16: int,
    start: int = 9,
    end: int | None = None,
    *,
    skip_tags: frozenset[int] = _OPAQUE_SKIP_TAGS,
) -> list[tuple[int, bytes]]:
    """Return ``(offset, raw_bytes)`` for *tag16* inside ``buf[start:end]``, jumping over opaque *skip_tags*."""
    limit = len(buf) if end is None else min(len(buf), end)
    out: list[tuple[int, bytes]] = []
    pos = max(0, start)
    while pos + 9 <= limit:
        hit = buf.find(b"\x5A", pos, limit)
        if hit == -1 or hit + 9 > limit:
            break
        ver = struct.unpack_from("<H", buf, hit + 1)[0]
        sz = struct.unpack_from("<I", buf, hit + 3)[0]
        tag = struct.unpack_from("<H", buf, hit + 7)[0]
        nxt = hit + 7 + sz
        if ver < 0x0100 and sz >= 2 and nxt <= limit:
            if tag == tag16:
                out.append((hit, bytes(buf[hit:nxt])))
                pos = nxt
                continue
            if tag in skip_tags:
                pos = nxt
                continue
        pos = hit + 1
    return out


def find_zchunk_offset_skip(
    buf: bytearray | bytes,
    tag16: int,
    start: int = 0,
    end: int | None = None,
    *,
    skip_tags: frozenset[int] = _OPAQUE_SKIP_TAGS,
) -> int:
    """Return first valid offset matching *tag16* inside ``buf[start:end]``, jumping over opaque *skip_tags*."""
    limit = len(buf) if end is None else min(len(buf), end)
    pos = max(0, start)
    while pos + 9 <= limit:
        hit = buf.find(b"\x5A", pos, limit)
        if hit == -1 or hit + 9 > limit:
            break
        ver = struct.unpack_from("<H", buf, hit + 1)[0]
        sz = struct.unpack_from("<I", buf, hit + 3)[0]
        tag = struct.unpack_from("<H", buf, hit + 7)[0]
        nxt = hit + 7 + sz
        if ver < 0x0100 and sz >= 2 and nxt <= limit:
            if tag == tag16:
                return hit
            if tag in skip_tags:
                pos = nxt
                continue
        pos = hit + 1
    return -1


def find_subchunk_spans(
    buf: bytes | bytearray,
    tag16: int,
    start: int = 9,
    end: int | None = None,
) -> list[tuple[int, bytes]]:
    """Return ``(offset, raw_bytes)`` for all valid Z-subchunks with *tag16* inside ``buf[start:end]``."""
    results: list[tuple[int, bytes]] = []
    needle = struct.pack("<H", tag16)
    min_start = max(0, start)
    pos = min_start + 7
    limit = len(buf) if end is None else min(len(buf), end)
    while pos < limit:
        hit = buf.find(needle, pos, limit)
        if hit == -1:
            break
        cstart = hit - 7
        if cstart >= min_start and buf[cstart] == 0x5A:
            version = struct.unpack_from("<H", buf, cstart + 1)[0]
            size = struct.unpack_from("<I", buf, cstart + 3)[0]
            if 2 <= size <= limit - cstart - 7 and version < 0x1000:
                results.append((cstart, bytes(buf[cstart : cstart + 7 + size])))
                pos = cstart + 7 + size + 7
                continue
        pos = hit + 1
    return results


def find_subchunks(buf: bytes, tag16: int, start: int = 9) -> list[bytes]:
    """Return all valid Z-subchunks with ``tag16`` inside *buf* starting at *start*."""
    return [raw for _, raw in find_subchunk_spans(buf, tag16, start)]


def find_2589_trailer_offset(entry: bytes | bytearray) -> int | None:
    """Return the byte offset of the post-``0x2038``/``0x203A`` UI trailer inside a ``0x2589`` entry."""
    best = -1
    for tag in (0x2038, 0x203A):
        for off, raw in find_subchunk_spans(entry, tag):
            end = off + len(raw)
            if end > best:
                best = end
    if best < 0 or len(entry) - best < 3 or entry[best] == 0x5A:
        return None
    return best


def resize_zchunk_ancestors(buf: bytearray, ancestor_offsets: list[int] | tuple[int, ...], delta: int) -> None:
    """Atomically adjust the ``<I`` size headers of enclosing Z-chunks at *ancestor_offsets* by *delta*."""
    if delta == 0:
        return
    updates: list[tuple[int, int]] = []
    for off in ancestor_offsets:
        if off < 0 or off + 7 > len(buf) or buf[off] != 0x5A:
            raise PtxCorruptFileError(f"Invalid ancestor Z-chunk at offset 0x{off:x}")
        new_sz = struct.unpack_from("<I", buf, off + 3)[0] + delta
        if not (2 <= new_sz <= 0xFFFF_FFFF):
            raise PtxCorruptFileError(f"Ancestor Z-chunk size out of u32 bounds at 0x{off:x}: {new_sz}")
        updates.append((off, new_sz))
    for off, new_sz in updates:
        struct.pack_into("<I", buf, off + 3, new_sz)


def read_lp_str(buf: bytes, offset: int, max_len: int = 512) -> tuple[str, int]:
    """Read a length-prefixed UTF-8 string (``<I`` length + bytes) at *offset*."""
    if offset < 0 or offset + 4 > len(buf):
        return "", max(0, offset)
    length = struct.unpack_from("<I", buf, offset)[0]
    if length == 0 or length > max_len or offset + 4 + length > len(buf):
        return "", offset + 4
    text = buf[offset + 4 : offset + 4 + length].decode("utf-8", errors="replace")
    return text, offset + 4 + length


def _decode_control_value(buf: bytes, pos: int, vsize: int, *, signed_int32: bool) -> float:
    if vsize == 2:
        return float(struct.unpack_from("<h", buf, pos)[0])
    if vsize == 4:
        if signed_int32:
            return float(struct.unpack_from("<i", buf, pos)[0])
        return float(struct.unpack_from("<f", buf, pos)[0])
    if vsize == 8:
        return float(struct.unpack_from("<Q", buf, pos)[0])
    raise PtxCorruptFileError(f"Unsupported control-curve value width {vsize}")


def parse_control_curve(
    buf: bytes,
    offset: int = 0,
    *,
    signed_int32: bool = False,
) -> tuple[str, list[PtxAutomationPoint], int] | None:
    """Decode a Pro Tools ``0x46`` (``'F'``) control curve at *offset*.

    Returns ``(timebase, points, next_offset)`` or ``None`` if no valid curve starts at *offset*.
    """
    if offset < 0 or offset + 8 > len(buf) or buf[offset + 1] != 0x46:
        return None
    version = struct.unpack_from("<H", buf, offset + 2)[0]
    payload_len = struct.unpack_from("<I", buf, offset + 4)[0]
    end = offset + 8 + payload_len
    if version != 1 or payload_len < 18 or end > len(buf):
        return None
    q = offset + 8
    tb_code = struct.unpack_from("<H", buf, q)[0]
    vsize = struct.unpack_from("<H", buf, q + 6)[0]
    extra_count = struct.unpack_from("<H", buf, q + 8)[0]
    if vsize not in (2, 4, 8) or q + 18 + vsize > end:
        return None
    timebase = "Ticks" if tb_code == 1 else "Samples"
    pos0_raw = struct.unpack_from("<Q", buf, q + 10)[0]
    pos0 = decode_ticks_relative(pos0_raw) if tb_code == 1 else pos0_raw
    val0 = _decode_control_value(buf, q + 18, vsize, signed_int32=signed_int32)
    points = [PtxAutomationPoint(position=pos0, value=val0)]
    stride = 4 + vsize
    cursor = q + 18 + vsize
    max_extra = (end - cursor) // stride
    for _ in range(min(extra_count, max_extra)):
        delta_pos = struct.unpack_from("<I", buf, cursor)[0]
        val = _decode_control_value(buf, cursor + 4, vsize, signed_int32=signed_int32)
        points.append(PtxAutomationPoint(position=pos0 + delta_pos, value=val))
        cursor += stride
    return timebase, points, end


def _validate_index_entry(buf: bytes | bytearray, pos: int, body_end: int) -> int:
    if pos + 4 > body_end:
        raise PtxCorruptFileError("Truncated 0x0002 chunk offset index")
    depth = struct.unpack_from("<I", buf, pos)[0]
    pos += 4
    if depth > (body_end - pos) // 11:
        raise PtxCorruptFileError(f"0x0002 path depth {depth} exceeds chunk bounds")
    for _ in range(depth):
        poff = struct.unpack_from("<i", buf, pos + 2)[0]
        if poff != -1 and not (0 <= poff < len(buf) and buf[poff] == 0x5A):
            raise PtxCorruptFileError(f"0x0002 path offset 0x{poff:x} does not point to a Z-chunk")
        pos += 11
    if pos + 4 > body_end:
        raise PtxCorruptFileError("Truncated 0x0002 occurrence count")
    occ_cnt = struct.unpack_from("<I", buf, pos)[0]
    pos += 4
    if occ_cnt > (body_end - pos) // 11:
        raise PtxCorruptFileError(f"0x0002 occurrence count {occ_cnt} exceeds chunk bounds")
    for _ in range(occ_cnt):
        if pos + 5 > body_end:
            raise PtxCorruptFileError("Truncated 0x0002 occurrence header")
        _b0, byte_len, off_cnt = struct.unpack_from("<BHH", buf, pos)
        pos += 5
        if byte_len != 4 * off_cnt or pos + byte_len + 6 > body_end:
            raise PtxCorruptFileError(f"Invalid 0x0002 occurrence bounds (byte_len={byte_len}, count={off_cnt})")
        for j in range(off_cnt):
            off = struct.unpack_from("<I", buf, pos + 4 * j)[0]
            if not (0 <= off < len(buf) and buf[off] == 0x5A):
                raise PtxCorruptFileError(f"0x0002 chunk offset 0x{off:x} does not point to a Z-chunk")
        pos += byte_len + 6
    return pos


def _shift_index_entry(
    full_buf: bytearray,
    c2_work: bytearray,
    pos: int,
    rel_end: int,
    threshold: int,
    delta: int,
) -> int:
    if pos + 4 > rel_end:
        raise PtxCorruptFileError("Truncated 0x0002 chunk offset index")
    depth = struct.unpack_from("<I", c2_work, pos)[0]
    pos += 4
    if depth > (rel_end - pos) // 11:
        raise PtxCorruptFileError(f"0x0002 path depth {depth} exceeds chunk bounds")
    for _ in range(depth):
        poff = struct.unpack_from("<i", c2_work, pos + 2)[0]
        if poff != -1:
            if poff >= threshold:
                poff += delta
            if not (0 <= poff < len(full_buf) and full_buf[poff] == 0x5A):
                raise PtxCorruptFileError(f"0x0002 path offset 0x{poff:x} does not point to a Z-chunk")
            struct.pack_into("<i", c2_work, pos + 2, poff)
        pos += 11
    if pos + 4 > rel_end:
        raise PtxCorruptFileError("Truncated 0x0002 occurrence count")
    occ_cnt = struct.unpack_from("<I", c2_work, pos)[0]
    pos += 4
    if occ_cnt > (rel_end - pos) // 11:
        raise PtxCorruptFileError(f"0x0002 occurrence count {occ_cnt} exceeds chunk bounds")
    for _ in range(occ_cnt):
        if pos + 5 > rel_end:
            raise PtxCorruptFileError("Truncated 0x0002 occurrence header")
        _b0, byte_len, off_cnt = struct.unpack_from("<BHH", c2_work, pos)
        pos += 5
        if byte_len != 4 * off_cnt or pos + byte_len + 6 > rel_end:
            raise PtxCorruptFileError(f"Invalid 0x0002 occurrence bounds (byte_len={byte_len}, count={off_cnt})")
        for j in range(off_cnt):
            off_pos = pos + 4 * j
            off = struct.unpack_from("<I", c2_work, off_pos)[0]
            if off >= threshold:
                off += delta
            if not (0 <= off < len(full_buf) and full_buf[off] == 0x5A):
                raise PtxCorruptFileError(f"0x0002 chunk offset 0x{off:x} does not point to a Z-chunk")
            struct.pack_into("<I", c2_work, off_pos, off)
        pos += byte_len + 6
    return pos


def _locate_index_0002_span(
    buf: bytes | bytearray | memoryview,
    *,
    threshold: int = 0,
    delta: int = 0,
    fast_ptr: bool = False,
) -> tuple[int, int] | None:
    """Locate the final top-level ``0x0002`` chunk as ``(offset, size)`` with zero payload copying."""
    mv = memoryview(buf)
    if fast_ptr and len(mv) >= 0x1F:
        ptr = struct.unpack_from("<I", mv, 0x1B)[0]
        if ptr != 0:
            cands = (ptr + delta,) if (delta != 0 and ptr >= threshold) else ()
            for cand in (*cands, ptr):
                if 0x1F <= cand and cand + 9 <= len(mv) and mv[cand] == 0x5A:
                    sz = struct.unpack_from("<I", mv, cand + 3)[0]
                    tag = struct.unpack_from("<H", mv, cand + 7)[0]
                    if tag == 0x0002 and sz >= 2 and cand + 7 + sz <= len(mv):
                        return cand, sz
    found: tuple[int, int] | None = None
    for off, _ver, sz, tag in iter_top_chunk_headers(mv, strict=True):
        if tag == 0x0002:
            found = (off, sz)
    return found


def validate_index_0002(buf: bytes | bytearray) -> bool:
    """Validate that ``0x0002`` (if referenced by ``0x1B``) exists and every offset hits ``0x5A``."""
    span = _locate_index_0002_span(buf, fast_ptr=False)
    if span is None:
        if len(buf) >= 0x1F and struct.unpack_from("<I", buf, 0x1B)[0] != 0:
            raise PtxCorruptFileError("Header 0x1B referenced 0x0002 index, but 0x0002 chunk is missing")
        return False
    c2_offset, c2_size = span
    if len(buf) >= 0x1F:
        ptr = struct.unpack_from("<I", buf, 0x1B)[0]
        if ptr != c2_offset:
            raise PtxCorruptFileError(f"Root 0x1B pointer 0x{ptr:x} does not match 0x0002 at 0x{c2_offset:x}")
    body_end = c2_offset + 7 + c2_size
    pos = c2_offset + 9
    if pos + 4 > body_end:
        raise PtxCorruptFileError("Truncated 0x0002 body")
    entry_count = struct.unpack_from("<I", buf, pos)[0]
    pos += 4
    for _ in range(entry_count):
        pos = _validate_index_entry(buf, pos, body_end)
    if pos != body_end:
        raise PtxCorruptFileError(f"0x0002 parse ended at {pos}, expected {body_end}")
    return True


def shift_index_0002(buf: bytearray, threshold: int, delta: int) -> None:
    """Atomically shift all ``>= threshold`` file offsets in ``0x0002`` by *delta* and update ``0x1B``."""
    if delta == 0:
        return
    span = _locate_index_0002_span(buf, threshold=threshold, delta=delta, fast_ptr=True)
    if span is None:
        if len(buf) >= 0x1F and struct.unpack_from("<I", buf, 0x1B)[0] != 0:
            raise PtxCorruptFileError("Header 0x1B referenced 0x0002 index, but 0x0002 chunk is missing")
        return
    c2_offset, c2_size = span
    body_end = c2_offset + 7 + c2_size
    if c2_offset + 13 > body_end:
        raise PtxCorruptFileError("Truncated 0x0002 body")
    c2_work = bytearray(buf[c2_offset:body_end])
    rel_end = len(c2_work)
    entry_count = struct.unpack_from("<I", c2_work, 9)[0]
    pos = 13
    for _ in range(entry_count):
        pos = _shift_index_entry(buf, c2_work, pos, rel_end, threshold, delta)
    if pos != rel_end:
        raise PtxCorruptFileError(f"0x0002 parse ended at {c2_offset + pos}, expected {body_end}")
    if len(buf) >= 0x1F:
        struct.pack_into("<I", buf, 0x1B, c2_offset)
    buf[c2_offset:body_end] = c2_work


def _shift_index_entry_multi(
    full_buf: bytes | bytearray,
    c2_work: bytearray,
    pos: int,
    rel_end: int,
    thresholds: list[int],
    cum_deltas: list[int],
) -> int:
    if pos + 4 > rel_end:
        raise PtxCorruptFileError("Truncated 0x0002 path length")
    plen = struct.unpack_from("<I", c2_work, pos)[0]
    pos += 4
    if plen > 64 or pos + plen * 11 + 4 > rel_end:
        raise PtxCorruptFileError(f"Invalid 0x0002 path length {plen}")
    for _ in range(plen):
        parent_off = struct.unpack_from("<i", c2_work, pos + 2)[0]
        if parent_off >= 0:
            idx = bisect.bisect_right(thresholds, parent_off)
            if idx > 0:
                parent_off += cum_deltas[idx - 1]
                if not (0 <= parent_off < len(full_buf) and full_buf[parent_off] == 0x5A):
                    raise PtxCorruptFileError(f"0x0002 parent offset 0x{parent_off:x} does not point to a Z-chunk")
                struct.pack_into("<i", c2_work, pos + 2, parent_off)
        pos += 11
    occ_cnt = struct.unpack_from("<I", c2_work, pos)[0]
    pos += 4
    for _ in range(occ_cnt):
        if pos + 5 > rel_end:
            raise PtxCorruptFileError("Truncated 0x0002 occurrence header")
        _b0, byte_len, off_cnt = struct.unpack_from("<BHH", c2_work, pos)
        pos += 5
        if byte_len != 4 * off_cnt or pos + byte_len + 6 > rel_end:
            raise PtxCorruptFileError(f"Invalid 0x0002 occurrence bounds (byte_len={byte_len}, count={off_cnt})")
        for j in range(off_cnt):
            off_pos = pos + 4 * j
            off = struct.unpack_from("<I", c2_work, off_pos)[0]
            idx = bisect.bisect_right(thresholds, off)
            if idx > 0:
                off += cum_deltas[idx - 1]
            if not (0 <= off < len(full_buf) and full_buf[off] == 0x5A):
                raise PtxCorruptFileError(f"0x0002 chunk offset 0x{off:x} does not point to a Z-chunk")
            struct.pack_into("<I", c2_work, off_pos, off)
        pos += byte_len + 6
    return pos


def shift_index_0002_multi(buf: bytearray, shifts: Sequence[tuple[int, int]]) -> None:
    """Atomically apply multiple ``(old_threshold, delta)`` shifts to ``0x0002`` in one pass."""
    nonzero = sorted((t, d) for t, d in shifts if d != 0)
    if not nonzero:
        return
    if len(nonzero) == 1:
        shift_index_0002(buf, nonzero[0][0], nonzero[0][1])
        return
    thresholds: list[int] = []
    cum_deltas: list[int] = []
    running = 0
    for thr, delta in nonzero:
        running += delta
        if thresholds and thresholds[-1] == thr:
            cum_deltas[-1] = running
        else:
            thresholds.append(thr)
            cum_deltas.append(running)
    span = _locate_index_0002_span(buf, threshold=thresholds[0], delta=running, fast_ptr=True)
    if span is None:
        if len(buf) >= 0x1F and struct.unpack_from("<I", buf, 0x1B)[0] != 0:
            raise PtxCorruptFileError("Header 0x1B referenced 0x0002 index, but 0x0002 chunk is missing")
        return
    c2_offset, c2_size = span
    body_end = c2_offset + 7 + c2_size
    if c2_offset + 13 > body_end:
        raise PtxCorruptFileError("Truncated 0x0002 body")
    c2_work = bytearray(buf[c2_offset:body_end])
    rel_end = len(c2_work)
    entry_count = struct.unpack_from("<I", c2_work, 9)[0]
    pos = 13
    for _ in range(entry_count):
        pos = _shift_index_entry_multi(buf, c2_work, pos, rel_end, thresholds, cum_deltas)
    if pos != rel_end:
        raise PtxCorruptFileError(f"0x0002 parse ended at {c2_offset + pos}, expected {body_end}")
    if len(buf) >= 0x1F:
        struct.pack_into("<I", buf, 0x1B, c2_offset)
    buf[c2_offset:body_end] = c2_work


def splice_top_chunk(buf: bytearray, tag: int, new_chunk_bytes: bytes) -> int:
    """Atomically replace top-level chunk *tag* with *new_chunk_bytes* and shift ``0x0002`` offsets."""
    target: tuple[int, int] | None = None
    for off, _ver, sz, t in iter_top_chunk_headers(buf, strict=True):
        if t == tag:
            target = (off, sz)
    if target is None:
        raise PtxCorruptFileError(f"Top-level chunk 0x{tag:04x} not found in .ptx")
    t_off, t_size = target
    old_end = t_off + 7 + t_size
    delta = len(new_chunk_bytes) - (old_end - t_off)
    snapshot = bytes(buf)
    try:
        buf[t_off:old_end] = new_chunk_bytes
        shift_index_0002(buf, old_end, delta)
    except BaseException:
        buf[:] = snapshot
        raise
    return delta


_JSON_STRUCTURAL_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*(?:(")|\\?$)|[{\[\]}]', re.DOTALL)


def exceeds_json_depth(text: str, max_depth: int = 128) -> bool:
    """Return ``True`` if JSON *text* exceeds *max_depth* nesting levels or has malformed structure."""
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


def build_zchunk(tag: int, body: bytes, *, version: int = 1) -> bytes:
    """Wrap *body* in a Pro Tools Z-chunk header (``0x5A``, version, size, tag)."""
    if isinstance(version, bool) or not (0 <= version <= 0xFFFF):
        raise PtxValidationError(f"Z-chunk version out of u16 range: {version}")
    if isinstance(tag, bool) or not (0 <= tag <= 0xFFFF):
        raise PtxValidationError(f"Z-chunk tag out of u16 range: {tag}")
    if 2 + len(body) > 0xFFFF_FFFF:
        raise PtxValidationError(f"Z-chunk body size exceeds u32 range: {len(body)}")
    return b"Z" + struct.pack("<HIH", version, 2 + len(body), tag) + body


def encode_lp_str(text: str) -> bytes:
    """Encode *text* as a Pro Tools ``<u32`` length-prefixed UTF-8 string."""
    raw = text.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def parse_directory_tree_103a(
    s3a: bytes,
    *,
    big_endian: bool = False,
    max_entries: int = 65536,
    signed_parent: bool = False,
) -> list[tuple[int, int, str, str]]:
    """Decode one ``0x103A`` directory-tree Z-chunk into ``(kind, parent, name, tag4)`` entries."""
    if len(s3a) < 13:
        return []
    u32_fmt = ">I" if big_endian else "<I"
    par_fmt = (">i" if big_endian else "<i") if signed_parent else u32_fmt
    count = struct.unpack_from(u32_fmt, s3a, 9)[0]
    pos = 13
    entries: list[tuple[int, int, str, str]] = []
    for _ in range(min(count, max_entries)):
        if pos + 9 > len(s3a):
            break
        kind = s3a[pos]
        parent = struct.unpack_from(par_fmt, s3a, pos + 1)[0]
        nlen = struct.unpack_from(u32_fmt, s3a, pos + 5)[0]
        if nlen > 512 or pos + 9 + nlen + 4 > len(s3a):
            break
        name = s3a[pos + 9 : pos + 9 + nlen].decode("utf-8", errors="replace")
        after = pos + 9 + nlen
        raw_tag4 = s3a[after : after + 4]
        tag4 = raw_tag4.decode("latin-1") if signed_parent else raw_tag4.decode("ascii", errors="replace").strip("\x00")
        entries.append((kind, parent, name, tag4))
        pos = after + 4
    return entries


def _read_202a_list(raw: bytes, pos: int, label: str) -> tuple[list[bytes], int]:
    if pos + 4 > len(raw):
        raise PtxCorruptFileError(f"Truncated {label} group count inside 0x202b")
    count = struct.unpack_from("<I", raw, pos)[0]
    pos += 4
    items: list[bytes] = []
    for _ in range(count):
        if pos + 9 > len(raw) or raw[pos] != 0x5A:
            raise PtxCorruptFileError(f"Corrupt {label} group list inside 0x202b")
        sz = struct.unpack_from("<I", raw, pos + 3)[0]
        end = pos + 7 + sz
        if sz < 2 or end > len(raw):
            raise PtxCorruptFileError(f"Truncated {label} group entry inside 0x202b")
        items.append(raw[pos:end])
        pos = end
    return items, pos


def split_202b(raw_202b: bytes) -> tuple[list[bytes], list[bytes], bytes]:
    """Split a ``0x202b`` chunk into ``(edit_202a_list, mix_202a_list, trailer)``."""
    pos = 9
    edit_list, pos = _read_202a_list(raw_202b, pos, "edit")
    mix_list, pos = _read_202a_list(raw_202b, pos, "mix")
    return edit_list, mix_list, raw_202b[pos:]
