"""Deterministic zero-copy ``0x0002`` chunk-offset index builder & lossless template rebuilder (L2W).

Portions derived from knobmob/ptx-session-kit (MIT), Copyright (c) 2026 John Forward / knobmob prod.
"""

from __future__ import annotations

from dataclasses import dataclass
import struct

from .._core.codec import find_zchunk_offset, iter_top_chunk_headers, parse_chunk_tree, walk_sequential_zchunks
from .._core.models import PtxCorruptFileError
from .primitives import (
    PtxIndex0002,
    PtxIndexEntry,
    PtxIndexOccurrence,
    PtxIndexPathStep,
    replace_index_0002_chunk,
    shift_parsed_index_0002,
)

_ZERO5 = b"\x00" * 5
_ZERO6 = b"\x00" * 6

_DIR_FIXED_PATHS: tuple[tuple[int, ...], ...] = (
    (0x1015, 0x4829),
    (0x1054, 0x4828),
    (0x2016, 0x258B, 0x2501),
    (0x2016, 0x258B, 0x258A, 0x2581, 0x2056),
    (0x2016, 0x258B, 0x258A, 0x2581, 0x2066),
    (0x206A, 0x2074),
    (0x207B, 0x4530),
    (0x2428, 0x1054),
    (0x2428, 0x1054, 0x4828),
    (0x242E, 0x1058),
    (0x2430, 0x1055),
    (0x2587, 0x2551, 0x2586, 0x2583, 0x2581, 0x2056),
    (0x2587, 0x2551, 0x2586, 0x2583, 0x2581, 0x2066),
    (0x2587, 0x2551, 0x258B, 0x2501),
    (0x2587, 0x2551, 0x258B, 0x2553, 0x2583, 0x2581, 0x2056),
    (0x2587, 0x2551, 0x258B, 0x2553, 0x2583, 0x2581, 0x2066),
    (0x2587, 0x2551, 0x258B, 0x258A, 0x2581, 0x2056),
    (0x2587, 0x2551, 0x258B, 0x258A, 0x2581, 0x2066),
    (0x2597, 0x2588, 0x2056),
    (0x2597, 0x2588, 0x2066),
)

_LIST_CHILD_TAG: dict[int, int | None] = {
    0x0F3D: 0x0F3C,
    0x1015: 0x1014,
    0x1054: 0x1052,
    0x1055: None,
    0x1058: 0x1057,
    0x2424: 0x2423,
    0x2426: 0x2425,
    0x2519: 0x251A,
    0x251B: 0x251C,
    0x2624: 0xFFFF,  # sentinel: all direct children
    0x4828: None,
    0x4829: None,
}

_INDEX_LEAF_TAGS: frozenset[int] = frozenset({
    0x0002, 0x0003, 0x0F3C, 0x1000, 0x1001, 0x1014, 0x1017, 0x1028, 0x1029, 0x1033,
    0x1038, 0x103A, 0x1052, 0x2000, 0x2010, 0x2023, 0x2024, 0x2028, 0x2029, 0x2037,
    0x204D, 0x2056, 0x2058, 0x2066, 0x2067, 0x210B, 0x210C, 0x242B, 0x2433, 0x252C,
    0x258E, 0x2602, 0x260A, 0x260B, 0x260E, 0x2611, 0x2625, 0x2626, 0x2627, 0x2628,
    0x2629, 0x262F, 0x2633, 0x4301, 0x4403, 0x4420, 0x4823,
})

_INDEX_COUNTED_LIST_TAGS: frozenset[int] = frozenset({
    0x0F3D, 0x1004, 0x1015, 0x1018, 0x1054, 0x1058, 0x202B, 0x2107, 0x2603,
    0x2624, 0x262A, 0x2630, 0x2634, 0x2637,
})


@dataclass(slots=True)
class _IndexNode:
    tag: int
    offset: int
    size: int
    children: list[_IndexNode]


def _occ(offset: int) -> PtxIndexOccurrence:
    return PtxIndexOccurrence(1, (offset,), _ZERO6)


def _meta5(flag: int, idx: int = 0) -> bytes:
    return struct.pack("<BI", flag & 0xFF, idx & 0xFFFF_FFFF)


def _is_plausible_idx_tag(tag: int) -> bool:
    return (
        tag in (0x0002, 0x0003, 0x0F3C, 0x0F3D)
        or (0x1000 <= tag <= 0x10FF)
        or (0x2000 <= tag <= 0x27FF)
        or (0x4300 <= tag <= 0x48FF)
    )


def _scan_index_node(buf: bytes | bytearray, pos: int, max_end: int, depth: int) -> _IndexNode | None:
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
    if depth > 0 and not _is_plausible_idx_tag(tag):
        return None
    children: list[_IndexNode] = []
    if tag not in _INDEX_LEAF_TAGS:
        if tag == 0x104F:
            scan = pos + 29
        elif tag in _INDEX_COUNTED_LIST_TAGS:
            scan = pos + 13
        else:
            scan = pos + 9
        while scan < end:
            hit = buf.find(b"\x5A", scan, end)
            if hit == -1:
                break
            child = _scan_index_node(buf, hit, end, depth + 1)
            if child is not None:
                children.append(child)
                scan = child.offset + 7 + child.size
            else:
                scan = hit + 1
    return _IndexNode(tag=tag, offset=pos, size=size, children=children)


def _scan_index_tree(buf: bytes | bytearray, start: int = 0x1F) -> list[_IndexNode]:
    """Zero-copy span-only Z-chunk scanner for ``0x0002`` building (no ``.raw`` slicing, skips AAX/media leaves)."""
    nodes: list[_IndexNode] = []
    pos = start
    limit = len(buf)
    while pos < limit:
        node = _scan_index_node(buf, pos, limit, 0)
        if node is None:
            break
        nodes.append(node)
        pos = node.offset + 7 + node.size
    return nodes


def _split_251a_children(node: _IndexNode) -> tuple[list[_IndexNode], list[_IndexNode]]:
    items = [k for k in node.children if k.tag == 0x251A]
    for i in range(1, len(items)):
        prev_end = items[i - 1].offset + 7 + items[i - 1].size
        if items[i].offset - prev_end == 4:
            return items[:i], items[i:]
    return [], items


def _find_child(node: _IndexNode, tag: int) -> _IndexNode | None:
    return next((k for k in node.children if k.tag == tag), None)


def _collect_2519_entries(node: _IndexNode, out: list[PtxIndexEntry]) -> None:
    ga, gb = _split_251a_children(node)
    h = len(gb)
    out.append(PtxIndexEntry(
        [PtxIndexPathStep(0x2519, -1, _meta5(0, 0)), PtxIndexPathStep(0x251A, node.offset, _meta5(0, 0))],
        [PtxIndexOccurrence(1, tuple(x.offset for x in ga))],
    ))
    for idx, k in enumerate(gb, 1):
        out.append(PtxIndexEntry(
            [PtxIndexPathStep(0x2519, -1, _meta5(1, idx)), PtxIndexPathStep(0x251A, node.offset, _meta5(0, 0))],
            [_occ(k.offset)],
        ))
    b = _find_child(node, 0x251B)
    if b is not None:
        cs = [x for x in b.children if x.tag == 0x251C]
        out.append(PtxIndexEntry(
            [PtxIndexPathStep(0x2519, -1, _meta5(1, h)), PtxIndexPathStep(0x251B, node.offset, _meta5(1, 0))],
            [_occ(b.offset), *(_occ(x.offset) for x in cs)],
        ))
        for jdx, x in enumerate(cs, 1):
            out.append(PtxIndexEntry(
                [
                    PtxIndexPathStep(0x2519, -1, _meta5(1, h)),
                    PtxIndexPathStep(0x251B, node.offset, _meta5(1, jdx)),
                    PtxIndexPathStep(0x251C, b.offset, _meta5(0, 0)),
                ],
                [_occ(x.offset)],
            ))
    c = _find_child(node, 0x2716)
    if c is not None:
        out.append(PtxIndexEntry(
            [PtxIndexPathStep(0x2519, -1, _meta5(1, h)), PtxIndexPathStep(0x2716, node.offset, _meta5(0, 0))],
            [_occ(c.offset)],
        ))


def _collect_2624_entries(node: _IndexNode, out: list[PtxIndexEntry]) -> None:
    for idx, k in enumerate(node.children, 1):
        if k.tag == 0x2621:
            t = _find_child(k, 0x2627)
            if t is not None:
                out.append(PtxIndexEntry(
                    [
                        PtxIndexPathStep(0x2624, -1, _meta5(1, idx)),
                        PtxIndexPathStep(0x2621, node.offset, _meta5(0, 0)),
                        PtxIndexPathStep(0x2627, k.offset, _meta5(0, 0)),
                    ],
                    [_occ(t.offset)],
                ))
        else:
            b = _find_child(k, 0x261B)
            t = _find_child(b, 0x2627) if b is not None else None
            if b is not None and t is not None:
                out.append(PtxIndexEntry(
                    [
                        PtxIndexPathStep(0x2624, -1, _meta5(1, idx)),
                        PtxIndexPathStep(k.tag, node.offset, _meta5(0, 0)),
                        PtxIndexPathStep(0x261B, k.offset, _meta5(0, 0)),
                        PtxIndexPathStep(0x2627, b.offset, _meta5(0, 0)),
                    ],
                    [_occ(t.offset)],
                ))


def _collect_1040_entries(node: _IndexNode, out: list[PtxIndexEntry]) -> None:
    c41s = [k for k in node.children if k.tag == 0x1041]
    c42_offs = tuple(c42.offset for c41 in c41s for c42 in c41.children if c42.tag == 0x1042)
    if c41s and c42_offs:
        out.append(PtxIndexEntry(
            [
                PtxIndexPathStep(0x1040, -1, _meta5(0, 0)),
                PtxIndexPathStep(0x1041, node.offset, _meta5(0, 0)),
                PtxIndexPathStep(0x1042, c41s[-1].offset, _meta5(0, 0)),
            ],
            [PtxIndexOccurrence(1, c42_offs)],
        ))


def build_index_0002_from_scratch(decrypted_buf: bytes | bytearray) -> PtxIndex0002:
    """Build a complete deterministic ``0x0002`` offset index directly from the chunk tree (zero donor needed)."""
    tree = _scan_index_tree(decrypted_buf)
    by_tag: dict[int, _IndexNode] = {}
    tag_order: list[int] = []
    for node in tree:
        if node.offset > 0x14 and node.tag != 0x0002:
            if node.tag not in by_tag:
                tag_order.append(node.tag)
            by_tag[node.tag] = node
    tops: list[tuple[int, _IndexNode]] = [(tag, by_tag[tag]) for tag in tag_order]
    entries: list[PtxIndexEntry] = []

    for tag, node in tops:
        fl = 1 if tag in _LIST_CHILD_TAG else 0
        occs = [_occ(node.offset)]
        if tag == 0x2519:
            _, gb = _split_251a_children(node)
            occs.extend(_occ(k.offset) for k in gb)
        elif tag in _LIST_CHILD_TAG and _LIST_CHILD_TAG[tag] is not None:
            lct = _LIST_CHILD_TAG[tag]
            for k in node.children:
                if lct == 0xFFFF or k.tag == lct:
                    occs.append(_occ(k.offset))
        entries.append(PtxIndexEntry([PtxIndexPathStep(tag, -1, _meta5(fl, 0))], occs))

    for path in _DIR_FIXED_PATHS:
        cur = by_tag.get(path[0])
        if cur is None:
            continue
        steps = [PtxIndexPathStep(path[0], -1, _meta5(1 if path[0] in _LIST_CHILD_TAG else 0, 0))]
        ok = True
        for ct in path[1:]:
            nxt = _find_child(cur, ct)
            if nxt is None:
                ok = False
                break
            steps.append(PtxIndexPathStep(ct, cur.offset, _meta5(1 if ct in _LIST_CHILD_TAG else 0, 0)))
            cur = nxt
        if ok:
            occs = [_occ(cur.offset)]
            last_ct = path[-1]
            if last_ct in _LIST_CHILD_TAG and _LIST_CHILD_TAG[last_ct] not in (None, 0xFFFF):
                lct = _LIST_CHILD_TAG[last_ct]
                occs.extend(_occ(k.offset) for k in cur.children if k.tag == lct)
            entries.append(PtxIndexEntry(steps, occs))

    if (n1040 := by_tag.get(0x1040)) is not None:
        _collect_1040_entries(n1040, entries)
    if (n2519 := by_tag.get(0x2519)) is not None:
        _collect_2519_entries(n2519, entries)
    if (n2624 := by_tag.get(0x2624)) is not None:
        _collect_2624_entries(n2624, entries)

    entries.sort(key=lambda e: [(s.tag, struct.unpack_from("<I", s.meta, 1)[0]) for s in e.path])
    return PtxIndex0002(version=2, entries=entries)


# ── Lossless Template-Preserving Index Rebuilder ─────────────────────

@dataclass(frozen=True)
class _Shift2587:
    chunk_start: int
    chunk_end: int
    list_start: int
    list_end: int
    intervals: tuple[tuple[int, int, int], ...]
    inner_delta: int

    def adjust(self, off: int) -> int:
        if not (self.chunk_start <= off < self.chunk_end) or off < self.list_start:
            return 0
        for lo, hi, delta in self.intervals:
            if lo <= off < hi:
                return delta
        return self.inner_delta if off >= self.list_end else 0


def _locate_2551_window_list(raw: bytes) -> tuple[int, int, list[tuple[int, int, bytes]]] | None:
    top51 = parse_chunk_tree(raw, start=9)
    c51 = next((n for n in top51 if n.tag == 0x2551), None)
    if c51 is None or not c51.children:
        return None
    first_off = c51.children[0].offset
    c51_end = c51.offset + 7 + c51.size
    if first_off < c51.offset + 13 or c51_end > len(raw):
        return None
    wcount = struct.unpack_from("<I", raw, first_off - 4)[0]
    if wcount <= 0 or wcount > 32:
        return None
    try:
        raws, end_w = walk_sequential_zchunks(raw, first_off, wcount, limit=c51_end)
    except (PtxCorruptFileError, struct.error, ValueError):
        return None
    items: list[tuple[int, int, bytes]] = []
    pos = first_off
    for r in raws:
        items.append((struct.unpack_from("<H", r, 7)[0], pos, r))
        pos += len(r)
    return first_off, end_w, items


def _build_2587_window_intervals(
    base_off: int,
    old_items: list[tuple[int, int, bytes]],
    new_items: list[tuple[int, int, bytes]],
) -> list[tuple[int, int, int]]:
    used_new: set[int] = set()
    intervals: list[tuple[int, int, int]] = []
    for old_tag, old_rel, old_raw in old_items:
        if old_tag == 0x258B:
            match_i = next((i for i, (t, _, _) in enumerate(new_items) if t == 0x258B and i not in used_new), None)
            if match_i is None:
                continue
            used_new.add(match_i)
            _, new_rel, new_raw = new_items[match_i]
            delta_b = new_rel - old_rel
            old_p8a = find_zchunk_offset(old_raw, 0x258A, 9)
            new_p8a = find_zchunk_offset(new_raw, 0x258A, 9)
            if old_p8a >= 0 and new_p8a >= 0 and old_p8a + 7 <= len(old_raw) and new_p8a + 7 <= len(new_raw):
                old_a_end = old_p8a + 7 + struct.unpack_from("<I", old_raw, old_p8a + 3)[0]
                new_a_end = new_p8a + 7 + struct.unpack_from("<I", new_raw, new_p8a + 3)[0]
                intervals.append((base_off + old_rel, base_off + old_rel + old_a_end, delta_b))
                intervals.append((base_off + old_rel + old_a_end, base_off + old_rel + len(old_raw), delta_b + (new_a_end - old_a_end)))
            else:
                intervals.append((base_off + old_rel, base_off + old_rel + len(old_raw), delta_b))
            continue
        match_i = next((i for i, (t, _, r) in enumerate(new_items) if t == old_tag and r == old_raw and i not in used_new), None)
        if match_i is None:
            match_i = next((i for i, (t, _, _) in enumerate(new_items) if t == old_tag and i not in used_new), None)
        if match_i is not None:
            used_new.add(match_i)
            intervals.append((base_off + old_rel, base_off + old_rel + len(old_raw), new_items[match_i][1] - old_rel))
    return intervals


def _compute_2587_internal_shift(
    old_buf: bytes,
    new_buf: bytes,
    old_2587: tuple[int, int] | None,
    new_2587: tuple[int, int] | None,
) -> _Shift2587 | None:
    if old_2587 is None or new_2587 is None:
        return None
    old_off, old_sz = old_2587
    new_off, new_sz = new_2587
    old_raw = old_buf[old_off : old_off + 7 + old_sz]
    new_raw = new_buf[new_off : new_off + 7 + new_sz]
    if old_raw == new_raw:
        return None
    old_list = _locate_2551_window_list(old_raw)
    new_list = _locate_2551_window_list(new_raw)
    inner_delta = len(new_raw) - len(old_raw)
    if old_list is None and new_list is None:
        p51_o = find_zchunk_offset(old_raw, 0x2551, 9)
        p51_n = find_zchunk_offset(new_raw, 0x2551, 9)
        if p51_o < 0 or p51_n < 0 or inner_delta == 0:
            return None
        p8a_o = find_zchunk_offset(old_raw, 0x258A, p51_o + 9)
        p8a_n = find_zchunk_offset(new_raw, 0x258A, p51_n + 9)
        if p8a_o < 0 or p8a_n != p8a_o:
            return None
        old_a_end = p8a_o + 7 + struct.unpack_from("<I", old_raw, p8a_o + 3)[0]
        new_a_end = p8a_n + 7 + struct.unpack_from("<I", new_raw, p8a_n + 3)[0]
        if new_a_end - old_a_end != inner_delta:
            return None
        return _Shift2587(old_off, old_off + len(old_raw), old_off + old_a_end, old_off + old_a_end, (), inner_delta)
    if old_list is None or new_list is None:
        return None
    old_start, old_end, old_items = old_list
    intervals = _build_2587_window_intervals(old_off, old_items, new_list[2])
    if inner_delta == 0 and all(d == 0 for _, _, d in intervals):
        return None
    return _Shift2587(old_off, old_off + len(old_raw), old_off + old_start, old_off + old_end, tuple(intervals), inner_delta)


def _index_top_headers(buf: bytes) -> dict[tuple[int, int], tuple[int, int]]:
    counts: dict[int, int] = {}
    out: dict[tuple[int, int], tuple[int, int]] = {}
    for off, _ver, sz, tag in iter_top_chunk_headers(buf, strict=True):
        ord_idx = counts.get(tag, 0)
        counts[tag] = ord_idx + 1
        out[(tag, ord_idx)] = (off, sz)
    return out


def _shift_static_entry(
    entry: PtxIndexEntry,
    old_by_key: dict[tuple[int, int], tuple[int, int]],
    new_by_key: dict[tuple[int, int], tuple[int, int]],
    shift_2587: _Shift2587 | None,
) -> PtxIndexEntry:
    if not entry.path:
        return entry
    root_tag = entry.path[0].tag
    sample_off = next((o for occ in entry.occurrences for o in occ.offsets), None)
    if sample_off is None:
        sample_off = next((s.offset for s in entry.path if s.offset >= 0), None)
    delta: int | None = None
    if sample_off is not None:
        for (tag, ord_idx), (off, sz) in old_by_key.items():
            if tag == root_tag and off <= sample_off < off + 7 + sz:
                if (tag, ord_idx) in new_by_key:
                    delta = new_by_key[(tag, ord_idx)][0] - off
                break
    if delta is None and (root_tag, 0) in old_by_key and (root_tag, 0) in new_by_key:
        delta = new_by_key[(root_tag, 0)][0] - old_by_key[(root_tag, 0)][0]
    if delta is None:
        return entry
    s87 = shift_2587 if root_tag == 0x2587 else None
    if delta == 0 and s87 is None:
        return entry

    def _adj(off: int) -> int:
        return off + delta + (s87.adjust(off) if s87 is not None else 0)

    return PtxIndexEntry(
        path=[PtxIndexPathStep(s.tag, (-1 if s.offset == -1 else _adj(s.offset)), s.meta) for s in entry.path],
        occurrences=[PtxIndexOccurrence(o.flag, tuple(_adj(x) for x in o.offsets), o.tail) for o in entry.occurrences],
    )


_DYNAMIC_SINGLE_PATHS: frozenset[tuple[int, ...]] = frozenset({
    (0x0F3D,), (0x1015,), (0x1015, 0x4829), (0x1054,), (0x1054, 0x4828), (0x1058,), (0x2519,),
})


def _is_2624_rack_path(tags: tuple[int, ...]) -> bool:
    return (
        len(tags) >= 3
        and tags[0] == 0x2624
        and ((len(tags) == 4 and tags[2:] == (0x261B, 0x2627)) or (len(tags) == 3 and tags[2] == 0x2627))
    )


def _extra_2519_tail_entry(new_buf: bytes, tail_tag: int) -> PtxIndexEntry | None:
    tree = _scan_index_tree(new_buf)
    n2519 = next((n for n in reversed(tree) if n.tag == 0x2519), None)
    if n2519 is None:
        return None
    child = _find_child(n2519, tail_tag)
    if child is None:
        return None
    _, gb = _split_251a_children(n2519)
    return PtxIndexEntry(
        [PtxIndexPathStep(0x2519, -1, _meta5(1, len(gb))), PtxIndexPathStep(tail_tag, n2519.offset, _meta5(0, 0))],
        [_occ(child.offset)],
    )


def rebuild_index_0002(
    template_index: PtxIndex0002,
    old_buf: bytes,
    new_buf: bytes,
) -> PtxIndex0002:
    """Rebuild ``0x0002`` deterministically via zero-copy tree scan while preserving custom template entries."""
    old_by_key = _index_top_headers(old_buf)
    new_by_key = _index_top_headers(new_buf)
    old_tags = {tag for tag, _ in old_by_key}
    old_2587 = max(((o, (off, sz)) for (t, o), (off, sz) in old_by_key.items() if t == 0x2587), default=None)
    new_2587 = max(((o, (off, sz)) for (t, o), (off, sz) in new_by_key.items() if t == 0x2587), default=None)
    shift_2587 = _compute_2587_internal_shift(
        old_buf, new_buf, old_2587[1] if old_2587 else None, new_2587[1] if new_2587 else None,
    )

    fresh = build_index_0002_from_scratch(new_buf)
    fresh_by_tags: dict[tuple[int, ...], list[PtxIndexEntry]] = {}
    for fe in fresh.entries:
        fresh_by_tags.setdefault(tuple(s.tag for s in fe.path), []).append(fe)
    fresh_2519_children = [e for e in fresh.entries if len(e.path) >= 2 and e.path[0].tag == 0x2519]
    fresh_2624_racks = [e for e in fresh.entries if _is_2624_rack_path(tuple(s.tag for s in e.path))]
    has_tpl_2519_kids = any(
        len(e.path) >= 2 and e.path[0].tag == 0x2519 and e.path[1].tag in (0x251A, 0x251B, 0x2716)
        for e in template_index.entries
    )
    has_tpl_rack = any(_is_2624_rack_path(tuple(s.tag for s in e.path)) for e in template_index.entries)

    out_entries: list[PtxIndexEntry] = []
    done_2519_kids = False
    done_2624_racks = False
    for entry in template_index.entries:
        tags = tuple(s.tag for s in entry.path)
        if tags == (0x2519,) and tags in fresh_by_tags:
            out_entries.extend(fresh_by_tags[tags])
            if not has_tpl_2519_kids and not done_2519_kids and fresh_2519_children:
                done_2519_kids = True
                out_entries.extend(fresh_2519_children)
        elif tags in _DYNAMIC_SINGLE_PATHS and tags in fresh_by_tags:
            out_entries.extend(fresh_by_tags[tags])
        elif tags == (0x2624,) and tags in fresh_by_tags:
            out_entries.extend(fresh_by_tags[tags])
            if not has_tpl_rack and not done_2624_racks and fresh_2624_racks:
                done_2624_racks = True
                out_entries.extend(fresh_2624_racks)
        elif len(tags) >= 2 and tags[0] == 0x2519:
            if tags[1] in (0x251A, 0x251B, 0x2716):
                if not done_2519_kids:
                    done_2519_kids = True
                    out_entries.extend(fresh_2519_children)
            else:
                extra = _extra_2519_tail_entry(new_buf, tags[1])
                if extra is not None:
                    out_entries.append(extra)
        elif _is_2624_rack_path(tags):
            if not done_2624_racks:
                done_2624_racks = True
                out_entries.extend(fresh_2624_racks)
        else:
            out_entries.append(_shift_static_entry(entry, old_by_key, new_by_key, shift_2587))

    present_paths = {tuple(s.tag for s in e.path) for e in out_entries if e.path}
    for fe in fresh.entries:
        ftags = tuple(s.tag for s in fe.path)
        if ftags and ftags[0] not in old_tags and ftags not in present_paths:
            out_entries.append(fe)
            present_paths.add(ftags)
    return PtxIndex0002(version=template_index.version, entries=out_entries)


def apply_rebuilt_index_0002(
    buf: bytearray,
    template_index: PtxIndex0002,
    old_buf: bytes,
) -> None:
    """Rebuild and splice the trailing ``0x0002`` index into *buf* in place."""
    rebuilt = rebuild_index_0002(template_index, old_buf, bytes(buf))
    replace_index_0002_chunk(buf, rebuilt)


def apply_inserted_top_chunk_index_0002(
    buf: bytearray,
    template_index: PtxIndex0002,
    inserted_tag: int,
    inserted_raw: bytes,
) -> None:
    """Shift *template_index* for one newly inserted top-level chunk and register its entry."""
    target_off = -1
    for off, _ver, _sz, tag in iter_top_chunk_headers(buf, strict=True):
        if tag == inserted_tag:
            target_off = off
    if target_off < 0:
        raise PtxCorruptFileError(f"Inserted top-level chunk 0x{inserted_tag:04x} not found in buffer")
    shifted = shift_parsed_index_0002(template_index, target_off, len(inserted_raw))
    present_paths = {tuple(s.tag for s in e.path) for e in shifted.entries if e.path}
    if (inserted_tag,) not in present_paths:
        shifted.entries.append(
            PtxIndexEntry([PtxIndexPathStep(inserted_tag, -1, _ZERO5)], [_occ(target_off)])
        )
    replace_index_0002_chunk(buf, shifted)
