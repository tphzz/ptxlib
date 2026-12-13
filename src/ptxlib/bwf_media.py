"""Clean-room RIFF/WAVE, EBU Tech 3285 BWF (``bext``), and Pro Tools WAV companion chunk engine (L1, stdlib-only)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import math
import os
from pathlib import Path
import secrets
import struct
import tempfile
import time
from typing import BinaryIO

from .codec import is_unsafe_local_path
from .models import PtxBwfMetadata, PtxValidationError

_MAX_RIFF_CHUNKS = 4096
_MAX_RIFF_U32 = 0xFFFF_FFFF
_COPY_BLOCK_BYTES = 1024 * 1024  # 1 MiB streaming copy block
_FILETIME_EPOCH_OFFSET_SECS = 11_644_473_600
_BEXT_MIN_SIZE = 602
_SMPTE_330M_BASIC_LABEL16 = bytes.fromhex("060a2b340101010501010f1013000000")
_VALID_PCM_FORMAT_TAGS = frozenset({1, 3, 0xFFFE})


def _windows_filetime_now() -> int:
    return int((time.time() + _FILETIME_EPOCH_OFFSET_SECS) * 10_000_000)


def _decode_ascii_z(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", "replace").strip()


def _scan_riff_ordered(
    stream: BinaryIO,
    *,
    max_chunks: int = _MAX_RIFF_CHUNKS,
    allow_rf64: bool = False,
) -> tuple[list[tuple[bytes, int, int]], dict[bytes, list[tuple[int, int]]]]:
    stream.seek(0, os.SEEK_END)
    file_size = stream.tell()
    stream.seek(0, os.SEEK_SET)
    hdr = stream.read(12)
    if len(hdr) < 12 or hdr[8:12] != b"WAVE":
        raise PtxValidationError("Not a valid RIFF/WAVE file")
    magic = hdr[:4]
    if magic == b"RIFF":
        riff_sz = struct.unpack_from("<I", hdr, 4)[0]
        if riff_sz < 4 or 8 + riff_sz > file_size:
            raise PtxValidationError(f"Invalid RIFF size {riff_sz} for file of {file_size} bytes")
        declared_end = 8 + riff_sz
    elif allow_rf64 and magic == b"RF64":
        declared_end = file_size
    else:
        raise PtxValidationError(f"Unsupported WAVE container magic: {magic!r}")

    ordered: list[tuple[bytes, int, int]] = []
    by_id: dict[bytes, list[tuple[int, int]]] = {}
    rf64_data_size: int | None = None
    pos = 12
    for _ in range(max(1, max_chunks)):
        if pos >= declared_end:
            break
        if pos + 8 > declared_end:
            raise PtxValidationError(f"Truncated RIFF chunk header at offset {pos}")
        stream.seek(pos, os.SEEK_SET)
        chdr = stream.read(8)
        cid = chdr[:4]
        raw_sz = struct.unpack_from("<I", chdr, 4)[0]
        data_off = pos + 8
        csz = raw_sz
        if magic == b"RF64" and cid == b"ds64" and raw_sz >= 28 and data_off + 28 <= declared_end:
            ds64 = stream.read(28)
            rf64_data_size = struct.unpack_from("<Q", ds64, 8)[0]
        elif magic == b"RF64" and cid == b"data" and raw_sz == _MAX_RIFF_U32:
            if rf64_data_size is None:
                raise PtxValidationError("RF64 data chunk lacks preceding ds64 size")
            csz = rf64_data_size
        if data_off + csz > declared_end:
            raise PtxValidationError(f"RIFF chunk {cid!r} exceeds declared container bounds")
        ordered.append((cid, data_off, csz))
        by_id.setdefault(cid, []).append((data_off, csz))
        pos = data_off + csz + (csz & 1)
    else:
        if pos < declared_end:
            raise PtxValidationError(f"RIFF chunk count exceeds safety limit ({max_chunks})")
    return ordered, by_id


def scan_riff_chunks(
    stream: BinaryIO,
    *,
    max_chunks: int = _MAX_RIFF_CHUNKS,
    allow_rf64: bool = False,
) -> dict[bytes, list[tuple[int, int]]]:
    """Scan top-level RIFF/WAVE chunks and return ``{fourcc: [(data_offset, byte_size), ...]}``."""
    _ordered, by_id = _scan_riff_ordered(stream, max_chunks=max_chunks, allow_rf64=allow_rf64)
    return by_id


def _read_chunk_bytes(stream: BinaryIO, span: tuple[int, int], *, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    off, sz = span
    if sz > max_bytes:
        raise PtxValidationError(f"Metadata chunk size {sz} exceeds safety ceiling {max_bytes}")
    stream.seek(off, os.SEEK_SET)
    raw = stream.read(sz)
    if len(raw) != sz:
        raise PtxValidationError("Unexpected EOF while reading RIFF metadata chunk")
    return raw


def _parse_fmt_chunk(raw_fmt: bytes) -> tuple[int, int, int, int, int]:
    if len(raw_fmt) < 16:
        raise PtxValidationError("Truncated WAV fmt chunk")
    af, ch, sr, _byte_rate, block_align, bd = struct.unpack_from("<HHIIHH", raw_fmt, 0)
    if af not in _VALID_PCM_FORMAT_TAGS:
        raise PtxValidationError(f"Unsupported WAV audio format tag: 0x{af:04x}")
    if ch <= 0 or not (1 <= sr <= 10_000_000) or not (8 <= bd <= 64) or (bd % 8) != 0:
        raise PtxValidationError(f"Invalid WAV fmt parameters: sr={sr}, ch={ch}, bd={bd}")
    expected_ba = ch * (bd // 8)
    if block_align <= 0 or block_align != expected_ba:
        raise PtxValidationError(f"Invalid WAV block_align {block_align} (expected {expected_ba})")
    return af, ch, sr, block_align, bd


def _parse_bext_fields(raw_bext: bytes) -> tuple[int, str, str, str, bytes, bytes]:
    if len(raw_bext) < _BEXT_MIN_SIZE:
        return 0, "", "", "", b"", b""
    orig_ref = _decode_ascii_z(raw_bext[288:320])
    orig_date = _decode_ascii_z(raw_bext[320:330])
    orig_time = _decode_ascii_z(raw_bext[330:338])
    time_ref = int(struct.unpack_from("<Q", raw_bext, 338)[0])
    umid64 = raw_bext[348:412]
    smpte_umid32 = umid64[:32] if any(umid64[:32]) else b""
    return time_ref, orig_ref, orig_date, orig_time, umid64, smpte_umid32


def _parse_pt_companion_chunks(
    stream: BinaryIO,
    chunks: dict[bytes, list[tuple[int, int]]],
) -> tuple[bytes, int, str, tuple[int, int]]:
    file_id8 = b""
    minf_ft = 0
    regn_stem = ""
    regn_trefs: tuple[int, int] = (0, 0)

    if b"minf" in chunks and chunks[b"minf"][0][1] >= 8:
        raw_minf = _read_chunk_bytes(stream, chunks[b"minf"][0])
        minf_ft = int(struct.unpack_from("<Q", raw_minf, 0)[0])
    if b"umid" in chunks and chunks[b"umid"][0][1] >= 16:
        raw_umid = _read_chunk_bytes(stream, chunks[b"umid"][0])
        if raw_umid[7] == 0x2A:
            file_id8 = raw_umid[8:16]
    if b"regn" in chunks and chunks[b"regn"][0][1] >= 64:
        raw_regn = _read_chunk_bytes(stream, chunks[b"regn"][0])
        if not file_id8 and raw_regn[11] == 0x2A:
            file_id8 = raw_regn[12:20]
        t_orig, t_user = struct.unpack_from("<QQ", raw_regn, 44)
        regn_trefs = (int(t_orig), int(t_user))
        slen = struct.unpack_from("<I", raw_regn, 60)[0]
        if 64 + slen <= len(raw_regn):
            regn_stem = raw_regn[64 : 64 + slen].decode("utf-8", "replace")
    return file_id8, minf_ft, regn_stem, regn_trefs


def read_bwf_metadata(path: str | Path) -> PtxBwfMetadata | None:
    """Read RIFF/WAVE, EBU Tech 3285 ``bext``, and Pro Tools ``minf``/``regn``/``umid`` metadata.

    Returns ``None`` if *path* is not a readable PCM/float RIFF/RF64 WAVE file.
    Raises :class:`PtxValidationError` for unsafe local/UNC paths.
    """
    wav_path = Path(path)
    if is_unsafe_local_path(wav_path):
        raise PtxValidationError(f"Refusing to read unsafe or network audio path: {wav_path}")
    if not wav_path.is_file():
        return None
    try:
        with wav_path.open("rb") as fh:
            chunks = scan_riff_chunks(fh, allow_rf64=True)
            if b"fmt " not in chunks or b"data" not in chunks:
                return None
            af, ch, sr, block_align, bd = _parse_fmt_chunk(_read_chunk_bytes(fh, chunks[b"fmt "][0]))
            data_size = chunks[b"data"][0][1]
            length_samples = data_size // block_align
            tref = 0
            orig_ref = orig_date = orig_time = ""
            umid64 = smpte_umid32 = b""
            if b"bext" in chunks:
                tref, orig_ref, orig_date, orig_time, umid64, smpte_umid32 = _parse_bext_fields(
                    _read_chunk_bytes(fh, chunks[b"bext"][0])
                )
            file_id8, minf_ft, regn_stem, regn_trefs = _parse_pt_companion_chunks(fh, chunks)
    except (OSError, PtxValidationError, ValueError, OverflowError):
        return None
    return PtxBwfMetadata(
        sample_rate=sr,
        channels=ch,
        bit_depth=bd,
        length_samples=length_samples,
        audio_format_tag=af,
        bwf_time_reference=tref,
        originator_reference=orig_ref,
        origination_date=orig_date,
        origination_time=orig_time,
        umid64=umid64,
        smpte_umid32=smpte_umid32,
        file_id8=file_id8,
        minf_filetime=minf_ft,
        regn_stem=regn_stem,
        regn_time_references=regn_trefs,
    )


def _mint_umid64(existing_umid64: bytes) -> bytes:
    label16 = existing_umid64[:16] if (len(existing_umid64) >= 16 and any(existing_umid64[:16])) else _SMPTE_330M_BASIC_LABEL16
    return label16 + secrets.token_bytes(16) + (b"\x00" * 32)


def _mutate_bext_payload(
    existing: bytes | None,
    *,
    orig_ref: str,
    orig_date: str,
    orig_time: str,
    time_ref: int,
    umid64: bytes,
) -> bytes:
    buf = bytearray(existing) if (existing is not None and len(existing) >= _BEXT_MIN_SIZE) else bytearray(_BEXT_MIN_SIZE)
    if existing is None:
        buf[256 : 256 + 6] = b"ptxlib"
    buf[288:320] = orig_ref.encode("ascii", "replace")[:32].ljust(32, b"\x00")
    buf[320:330] = orig_date.encode("ascii")[:10].ljust(10, b"\x00")
    buf[330:338] = orig_time.encode("ascii")[:8].ljust(8, b"\x00")
    struct.pack_into("<Q", buf, 338, time_ref)
    ver = struct.unpack_from("<H", buf, 346)[0]
    if ver == 0:
        struct.pack_into("<H", buf, 346, 1)
    buf[348:412] = umid64
    return bytes(buf)


def _mutate_regn_payload(
    raw_regn: bytes,
    *,
    file_id8: bytes,
    length_samples: int,
    new_time_reference: int | None,
    new_stem: str | None,
) -> tuple[bytes, str, tuple[int, int]]:
    if len(raw_regn) < 64:
        raise PtxValidationError("Truncated Pro Tools regn chunk")
    old_orig, old_user = struct.unpack_from("<QQ", raw_regn, 44)
    old_slen = struct.unpack_from("<I", raw_regn, 60)[0]
    if 64 + old_slen > len(raw_regn):
        raise PtxValidationError("Truncated stem string inside Pro Tools regn chunk")
    old_stem = raw_regn[64 : 64 + old_slen].decode("utf-8", "replace")
    tail = raw_regn[64 + old_slen :]

    eff_trefs = (new_time_reference, new_time_reference) if new_time_reference is not None else (int(old_orig), int(old_user))
    eff_stem = old_stem if new_stem is None else new_stem
    stem_bytes = eff_stem.encode("utf-8")

    head = bytearray(raw_regn[:60])
    head[11:20] = b"\x2a" + file_id8
    struct.pack_into("<Q", head, 28, length_samples)
    struct.pack_into("<QQ", head, 44, eff_trefs[0], eff_trefs[1])
    return bytes(head) + struct.pack("<I", len(stem_bytes)) + stem_bytes + tail, eff_stem, eff_trefs


def _stream_copy_bytes(src: BinaryIO, dst: BinaryIO, start_offset: int, byte_count: int) -> None:
    src.seek(start_offset, os.SEEK_SET)
    remaining = byte_count
    while remaining > 0:
        chunk = src.read(min(_COPY_BLOCK_BYTES, remaining))
        if not chunk:
            raise PtxValidationError("Unexpected EOF while streaming WAV payload")
        dst.write(chunk)
        remaining -= len(chunk)


def _validate_replacement_wav(
    replacement_path: Path,
    expected_fmt: tuple[int, int, int, int, int],
    expected_data_size: int,
) -> tuple[int, int]:
    if is_unsafe_local_path(replacement_path):
        raise PtxValidationError(f"Refusing unsafe or network replacement audio path: {replacement_path}")
    if not replacement_path.is_file():
        raise FileNotFoundError(f"Replacement audio file not found: {replacement_path}")
    with replacement_path.open("rb") as rep_fh:
        rep_chunks = scan_riff_chunks(rep_fh, allow_rf64=False)
        if b"fmt " not in rep_chunks or b"data" not in rep_chunks:
            raise PtxValidationError(f"Replacement WAV missing fmt or data chunk: {replacement_path}")
        rep_fmt = _parse_fmt_chunk(_read_chunk_bytes(rep_fh, rep_chunks[b"fmt "][0]))
        if rep_fmt != expected_fmt:
            raise PtxValidationError(
                f"Replacement WAV fmt {rep_fmt} does not match source WAV fmt {expected_fmt}"
            )
        rep_data_off, rep_data_sz = rep_chunks[b"data"][0]
        if rep_data_sz != expected_data_size:
            raise PtxValidationError(
                f"Replacement WAV data length ({rep_data_sz} B) does not match source ({expected_data_size} B)"
            )
    return rep_data_off, rep_data_sz


def _write_cloned_riff_stream(
    src_fh: BinaryIO,
    ordered: list[tuple[bytes, int, int]],
    mutated: dict[bytes, bytes],
    *,
    dest_path: Path,
    replacement_path: Path | None,
    rep_data_span: tuple[int, int] | None,
) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_path.name}.tmp.", dir=str(dest_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out_fh:
            out_fh.write(b"RIFF\x00\x00\x00\x00WAVE")
            emitted_mut: set[bytes] = set()
            rep_fh = replacement_path.open("rb") if replacement_path is not None else None
            try:
                replaced_data = False
                for cid, data_off, csz in ordered:
                    if cid in mutated and cid not in emitted_mut:
                        payload = mutated[cid]
                        out_fh.write(cid + struct.pack("<I", len(payload)))
                        out_fh.write(payload)
                        if len(payload) & 1:
                            out_fh.write(b"\x00")
                        emitted_mut.add(cid)
                    elif cid == b"data" and rep_fh is not None and rep_data_span is not None and not replaced_data:
                        out_fh.write(b"data" + struct.pack("<I", rep_data_span[1]))
                        _stream_copy_bytes(rep_fh, out_fh, rep_data_span[0], rep_data_span[1])
                        if rep_data_span[1] & 1:
                            out_fh.write(b"\x00")
                        replaced_data = True
                    else:
                        out_fh.write(cid + struct.pack("<I", csz))
                        _stream_copy_bytes(src_fh, out_fh, data_off, csz)
                        if csz & 1:
                            out_fh.write(b"\x00")
            finally:
                if rep_fh is not None:
                    rep_fh.close()
            if b"bext" in mutated and b"bext" not in emitted_mut:
                payload = mutated[b"bext"]
                out_fh.write(b"bext" + struct.pack("<I", len(payload)))
                out_fh.write(payload)
                if len(payload) & 1:
                    out_fh.write(b"\x00")
            total_bytes = out_fh.tell()
            if total_bytes < 12 or total_bytes - 8 > _MAX_RIFF_U32:
                raise PtxValidationError(f"Cloned RIFF WAV exceeds 4 GiB RIFF ceiling ({total_bytes} bytes)")
            out_fh.seek(4, os.SEEK_SET)
            out_fh.write(struct.pack("<I", total_bytes - 8))
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass(frozen=True, slots=True)
class _MutatedBwfFields:
    bwf_time_reference: int
    originator_reference: str
    origination_date: str
    origination_time: str
    umid64: bytes
    smpte_umid32: bytes
    file_id8: bytes
    minf_filetime: int
    regn_stem: str
    regn_time_references: tuple[int, int]


def _build_mutated_wav_chunks(
    src_fh: BinaryIO,
    by_id: dict[bytes, list[tuple[int, int]]],
    length_samples: int,
    *,
    new_stem: str | None,
    new_time_reference: int | None,
) -> tuple[dict[bytes, bytes], _MutatedBwfFields]:
    raw_bext = _read_chunk_bytes(src_fh, by_id[b"bext"][0]) if b"bext" in by_id else None
    old_tref, _old_ref, _old_d, _old_t, old_umid64, _old_u32 = (
        _parse_bext_fields(raw_bext) if raw_bext is not None else (0, "", "", "", b"", b"")
    )
    eff_tref = old_tref if new_time_reference is None else new_time_reference
    now_utc = datetime.now(UTC)
    orig_date = now_utc.strftime("%Y-%m-%d")
    orig_time = now_utc.strftime("%H:%M:%S")
    orig_ref = f"PTX{secrets.token_hex(14)[:29]}"
    new_umid64 = _mint_umid64(old_umid64)
    new_file_id8 = secrets.token_bytes(8)
    new_filetime = _windows_filetime_now()

    mutated: dict[bytes, bytes] = {
        b"bext": _mutate_bext_payload(
            raw_bext, orig_ref=orig_ref, orig_date=orig_date, orig_time=orig_time,
            time_ref=eff_tref, umid64=new_umid64,
        ),
    }
    if b"minf" in by_id and by_id[b"minf"][0][1] >= 8:
        m_buf = bytearray(_read_chunk_bytes(src_fh, by_id[b"minf"][0]))
        struct.pack_into("<Q", m_buf, 0, new_filetime)
        mutated[b"minf"] = bytes(m_buf)
    if b"umid" in by_id and by_id[b"umid"][0][1] >= 16:
        u_buf = bytearray(_read_chunk_bytes(src_fh, by_id[b"umid"][0]))
        u_buf[7:16] = b"\x2a" + new_file_id8
        mutated[b"umid"] = bytes(u_buf)
    eff_stem = new_stem.strip() if new_stem is not None else ""
    eff_regn_trefs: tuple[int, int] = (eff_tref, eff_tref) if new_time_reference is not None else (0, 0)
    if b"regn" in by_id and by_id[b"regn"][0][1] >= 64:
        regn_bytes, eff_stem, eff_regn_trefs = _mutate_regn_payload(
            _read_chunk_bytes(src_fh, by_id[b"regn"][0]),
            file_id8=new_file_id8,
            length_samples=length_samples,
            new_time_reference=new_time_reference,
            new_stem=new_stem.strip() if new_stem is not None else None,
        )
        mutated[b"regn"] = regn_bytes
    fields = _MutatedBwfFields(
        bwf_time_reference=eff_tref,
        originator_reference=orig_ref,
        origination_date=orig_date,
        origination_time=orig_time,
        umid64=new_umid64,
        smpte_umid32=new_umid64[:32],
        file_id8=new_file_id8,
        minf_filetime=new_filetime,
        regn_stem=eff_stem,
        regn_time_references=eff_regn_trefs,
    )
    return mutated, fields


def clone_protools_wav(
    source_path: str | Path,
    dest_path: str | Path,
    *,
    new_stem: str | None = None,
    new_time_reference: int | None = None,
    replacement_audio_path: str | Path | None = None,
) -> PtxBwfMetadata:
    """Atomically clone a WAV/BWF file with fresh SMPTE UMID, Pro Tools file ID, and optional PCM swap."""
    src = Path(source_path)
    dst = Path(dest_path)
    if is_unsafe_local_path(src) or is_unsafe_local_path(dst):
        raise PtxValidationError(f"Refusing unsafe or network path: src={src}, dst={dst}")
    if not src.is_file():
        raise FileNotFoundError(f"Source WAV file not found: {src}")
    if src.resolve(strict=False) == dst.resolve(strict=False):
        raise PtxValidationError(f"Refusing to overwrite source WAV in place: {src}")
    if new_time_reference is not None and (
        isinstance(new_time_reference, bool) or not isinstance(new_time_reference, int) or new_time_reference < 0
    ):
        raise PtxValidationError(f"new_time_reference must be a non-negative int, got {new_time_reference!r}")
    if new_stem is not None and ("\x00" in new_stem or not new_stem.strip()):
        raise PtxValidationError(f"Invalid new_stem: {new_stem!r}")

    with src.open("rb") as src_fh:
        ordered, by_id = _scan_riff_ordered(src_fh, allow_rf64=False)
        if b"fmt " not in by_id or b"data" not in by_id:
            raise PtxValidationError(f"Source WAV missing fmt or data chunk: {src}")
        fmt_sig = _parse_fmt_chunk(_read_chunk_bytes(src_fh, by_id[b"fmt "][0]))
        af, ch, sr, block_align, bd = fmt_sig
        data_size = by_id[b"data"][0][1]
        length_samples = data_size // block_align
        rep_path = Path(replacement_audio_path) if replacement_audio_path is not None else None
        rep_span = _validate_replacement_wav(rep_path, fmt_sig, data_size) if rep_path is not None else None
        mutated, mf = _build_mutated_wav_chunks(
            src_fh, by_id, length_samples, new_stem=new_stem, new_time_reference=new_time_reference,
        )
        _write_cloned_riff_stream(
            src_fh, ordered, mutated, dest_path=dst, replacement_path=rep_path, rep_data_span=rep_span,
        )

    return PtxBwfMetadata(
        sample_rate=sr,
        channels=ch,
        bit_depth=bd,
        length_samples=length_samples,
        audio_format_tag=af,
        bwf_time_reference=mf.bwf_time_reference,
        originator_reference=mf.originator_reference,
        origination_date=mf.origination_date,
        origination_time=mf.origination_time,
        umid64=mf.umid64,
        smpte_umid32=mf.smpte_umid32,
        file_id8=mf.file_id8,
        minf_filetime=mf.minf_filetime,
        regn_stem=mf.regn_stem,
        regn_time_references=mf.regn_time_references,
    )


@dataclass(frozen=True, slots=True)
class _SynthSpec:
    sample_rate: int
    channels: int
    bit_depth: int
    mode: str
    frequency_hz: float
    gain_db: float
    big_endian: bool


def _validate_placeholder_params(
    dest_path: str | Path,
    sample_rate: int,
    channels: int,
    bit_depth: int,
    frames: int,
    mode: str,
    valid_bits: tuple[int, ...],
) -> Path:
    dst = Path(dest_path)
    if is_unsafe_local_path(dst):
        raise PtxValidationError(f"Refusing unsafe or network output audio path: {dst}")
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or not (1 <= sample_rate <= 10_000_000):
        raise PtxValidationError(f"Invalid sample_rate: {sample_rate!r}")
    if isinstance(channels, bool) or not isinstance(channels, int) or not (1 <= channels <= 64):
        raise PtxValidationError(f"Invalid channels: {channels!r}")
    if isinstance(bit_depth, bool) or bit_depth not in valid_bits:
        raise PtxValidationError(f"Unsupported bit_depth {bit_depth!r} (expected one of {valid_bits})")
    if isinstance(frames, bool) or not isinstance(frames, int) or frames < 0:
        raise PtxValidationError(f"frames must be a non-negative int, got {frames!r}")
    if mode not in ("silence", "sine"):
        raise PtxValidationError(f"Unsupported placeholder audio mode {mode!r} (expected 'silence' or 'sine')")
    return dst


def _encode_ieee_extended80(val: float) -> bytes:
    if val == 0.0:
        return b"\x00" * 10
    sign = 0x8000 if val < 0 else 0
    mant, exp = math.frexp(abs(val))
    biased_exp = (exp - 1) + 16383
    int_mant = int(round(math.ldexp(mant, 64)))
    if int_mant >= (1 << 64):
        int_mant >>= 1
        biased_exp += 1
    return struct.pack(">HII", sign | (biased_exp & 0x7FFF), (int_mant >> 32) & 0xFFFF_FFFF, int_mant & 0xFFFF_FFFF)


def _render_pcm_block(spec: _SynthSpec, start_frame: int, count: int) -> bytes:
    bps = spec.bit_depth // 8
    frame_bytes = bps * spec.channels
    if spec.mode == "silence" or count <= 0:
        return b"\x00" * (count * frame_bytes)
    amp = min(1.0, 10.0 ** (spec.gain_db / 20.0))
    step = 2.0 * math.pi * spec.frequency_hz / float(spec.sample_rate)
    out = bytearray(count * frame_bytes)
    endian = ">" if spec.big_endian else "<"
    pos = 0
    for i in range(count):
        v = amp * math.sin(step * (start_frame + i))
        if spec.bit_depth == 16:
            s = struct.pack(f"{endian}h", max(-32768, min(32767, int(round(v * 32767.0)))))
        elif spec.bit_depth == 24:
            iv = max(-8388608, min(8388607, int(round(v * 8388607.0))))
            s = iv.to_bytes(3, "big" if spec.big_endian else "little", signed=True)
        else:
            s = struct.pack(f"{endian}f", v)
        sample_frame = s if spec.channels == 1 else s * spec.channels
        out[pos : pos + frame_bytes] = sample_frame
        pos += frame_bytes
    return bytes(out)


def _stream_synth_pcm(fh: BinaryIO, spec: _SynthSpec, frames: int) -> None:
    frame_bytes = spec.channels * (spec.bit_depth // 8)
    block_frames = max(1, _COPY_BLOCK_BYTES // max(1, frame_bytes))
    done = 0
    while done < frames:
        take = min(block_frames, frames - done)
        fh.write(_render_pcm_block(spec, done, take))
        done += take


def write_placeholder_wav(
    dest_path: str | Path,
    *,
    sample_rate: int,
    channels: int = 1,
    bit_depth: int = 24,
    frames: int,
    mode: str = "silence",
    frequency_hz: float = 1000.0,
    gain_db: float = -18.0,
    time_reference: int = 0,
    stem: str | None = None,
) -> Path:
    """Atomically synthesize a valid RIFF/WAVE + BWF ``bext`` placeholder file in pure Python."""
    dst = _validate_placeholder_params(dest_path, sample_rate, channels, bit_depth, frames, mode, (16, 24, 32))
    if isinstance(time_reference, bool) or not isinstance(time_reference, int) or time_reference < 0:
        raise PtxValidationError(f"time_reference must be a non-negative int, got {time_reference!r}")
    bps = bit_depth // 8
    block_align = channels * bps
    data_size = frames * block_align
    af_tag = 3 if bit_depth == 32 else 1
    fmt_payload = struct.pack("<HHIIHH", af_tag, channels, sample_rate, sample_rate * block_align, block_align, bit_depth)
    now_utc = datetime.now(UTC)
    bext_raw = bytearray(
        _mutate_bext_payload(
            None,
            orig_ref=f"PTX{secrets.token_hex(14)[:29]}",
            orig_date=now_utc.strftime("%Y-%m-%d"),
            orig_time=now_utc.strftime("%H:%M:%S"),
            time_ref=time_reference,
            umid64=_mint_umid64(b""),
        )
    )
    if stem:
        bext_raw[0:256] = stem.encode("ascii", "replace")[:256].ljust(256, b"\x00")
    bext_payload = bytes(bext_raw)
    riff_size = 4 + (8 + len(bext_payload)) + (8 + len(fmt_payload)) + (8 + data_size + (data_size & 1))
    if riff_size > _MAX_RIFF_U32:
        raise PtxValidationError(f"Placeholder WAV exceeds 4 GiB RIFF ceiling ({riff_size} bytes)")
    spec = _SynthSpec(sample_rate, channels, bit_depth, mode, frequency_hz, gain_db, big_endian=False)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.tmp.", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out_fh:
            out_fh.write(b"RIFF" + struct.pack("<I", riff_size) + b"WAVE")
            out_fh.write(b"bext" + struct.pack("<I", len(bext_payload)) + bext_payload)
            out_fh.write(b"fmt " + struct.pack("<I", len(fmt_payload)) + fmt_payload)
            out_fh.write(b"data" + struct.pack("<I", data_size))
            _stream_synth_pcm(out_fh, spec, frames)
            if data_size & 1:
                out_fh.write(b"\x00")
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return dst


def write_placeholder_aiff(
    dest_path: str | Path,
    *,
    sample_rate: int,
    channels: int = 1,
    bit_depth: int = 24,
    frames: int,
    mode: str = "silence",
    frequency_hz: float = 1000.0,
    gain_db: float = -18.0,
) -> Path:
    """Atomically synthesize a valid big-endian ``FORM``/``AIFF`` placeholder file in pure Python."""
    dst = _validate_placeholder_params(dest_path, sample_rate, channels, bit_depth, frames, mode, (16, 24))
    data_size = frames * channels * (bit_depth // 8)
    comm_payload = struct.pack(">hIh", channels, frames, bit_depth) + _encode_ieee_extended80(float(sample_rate))
    ssnd_size = 8 + data_size
    form_size = 4 + (8 + len(comm_payload)) + (8 + ssnd_size + (ssnd_size & 1))
    if form_size > _MAX_RIFF_U32:
        raise PtxValidationError(f"Placeholder AIFF exceeds 4 GiB FORM ceiling ({form_size} bytes)")
    spec = _SynthSpec(sample_rate, channels, bit_depth, mode, frequency_hz, gain_db, big_endian=True)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.tmp.", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out_fh:
            out_fh.write(b"FORM" + struct.pack(">I", form_size) + b"AIFF")
            out_fh.write(b"COMM" + struct.pack(">I", len(comm_payload)) + comm_payload)
            out_fh.write(b"SSND" + struct.pack(">III", ssnd_size, 0, 0))
            _stream_synth_pcm(out_fh, spec, frames)
            if ssnd_size & 1:
                out_fh.write(b"\x00")
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return dst
