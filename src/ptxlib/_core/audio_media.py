"""Clean-room RIFF/WAVE, EBU Tech 3285 BWF (``bext``), and Pro Tools WAV companion chunk engine (L1, stdlib-only)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
import math
import os
from pathlib import Path
import secrets
import struct
import tempfile
import time
from typing import BinaryIO

from .io import is_unsafe_local_path
from .models import AudioFileWriteSpec, PtxBwfMetadata, PtxValidationError

_MAX_RIFF_CHUNKS = 4096
_MAX_RIFF_U32 = 0xFFFF_FFFF
_COPY_BLOCK_BYTES = 1024 * 1024  # 1 MiB streaming copy block
_FILETIME_EPOCH_OFFSET_SECS = 11_644_473_600
_BEXT_MIN_SIZE = 602
_SMPTE_330M_BASIC_LABEL16 = bytes.fromhex("060a2b340101010501010f1013000000")
_VALID_PCM_FORMAT_TAGS = frozenset({1, 3, 0xFFFE})


def _atomic_write_stream(dest_path: Path, write_fn: Callable[[BinaryIO], None]) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_path.name}.tmp.", dir=str(dest_path.parent))
    tmp_path = Path(tmp_name)
    fd_owned = True
    out_fh: BinaryIO | None = None
    try:
        out_fh = os.fdopen(fd, "wb")
        fd_owned = False
        write_fn(out_fh)
        out_fh.flush()
        os.fsync(out_fh.fileno())
        out_fh.close()
        out_fh = None
        os.replace(tmp_path, dest_path)
    except BaseException:
        if out_fh is not None:
            try:
                out_fh.close()
            except OSError:
                pass
        elif fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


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
    def _writer(out_fh: BinaryIO) -> None:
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

    _atomic_write_stream(dest_path, _writer)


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
    *,
    frequency_hz: float,
    gain_db: float,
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
    if isinstance(frequency_hz, bool) or not isinstance(frequency_hz, (int, float)) or not math.isfinite(float(frequency_hz)):
        raise PtxValidationError(f"frequency_hz must be finite, got {frequency_hz!r}")
    if float(frequency_hz) <= 0.0 or (mode == "sine" and float(frequency_hz) >= sample_rate / 2.0):
        raise PtxValidationError(f"frequency_hz {frequency_hz!r} out of valid range (0 < f < {sample_rate / 2.0})")
    if isinstance(gain_db, bool) or not isinstance(gain_db, (int, float)) or not math.isfinite(float(gain_db)):
        raise PtxValidationError(f"gain_db must be finite, got {gain_db!r}")
    if not (-200.0 <= float(gain_db) <= 24.0):
        raise PtxValidationError(f"gain_db {gain_db!r} out of valid range [-200.0, 24.0]")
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


def _pack_sine_frames(spec: _SynthSpec, start_frame: int, count: int) -> bytes:
    bps = spec.bit_depth // 8
    frame_bytes = bps * spec.channels
    amp = min(1.0, 10.0 ** (spec.gain_db / 20.0))
    step = 2.0 * math.pi * spec.frequency_hz / float(spec.sample_rate)
    out = bytearray(count * frame_bytes)
    endian = ">" if spec.big_endian else "<"
    pos = 0
    if spec.bit_depth == 16:
        packer = struct.Struct(f"{endian}{spec.channels}h").pack_into
        for i in range(count):
            iv = max(-32768, min(32767, int(round(amp * math.sin(step * (start_frame + i)) * 32767.0))))
            packer(out, pos, *((iv,) * spec.channels))
            pos += frame_bytes
    elif spec.bit_depth == 24:
        ch = spec.channels
        for i in range(count):
            iv = max(-8388608, min(8388607, int(round(amp * math.sin(step * (start_frame + i)) * 8388607.0))))
            s = iv.to_bytes(3, "big", signed=True) if spec.big_endian else iv.to_bytes(3, "little", signed=True)
            out[pos : pos + frame_bytes] = s if ch == 1 else s * ch
            pos += frame_bytes
    else:
        packer = struct.Struct(f"{endian}{spec.channels}f").pack_into
        for i in range(count):
            fv = amp * math.sin(step * (start_frame + i))
            packer(out, pos, *((fv,) * spec.channels))
            pos += frame_bytes
    return bytes(out)


def _render_pcm_block(spec: _SynthSpec, start_frame: int, count: int) -> bytes:
    frame_bytes = (spec.bit_depth // 8) * spec.channels
    if spec.mode == "silence" or count <= 0:
        return b"\x00" * (count * frame_bytes)
    return _pack_sine_frames(spec, start_frame, count)


def _stream_synth_pcm(fh: BinaryIO, spec: _SynthSpec, frames: int) -> None:
    if frames <= 0:
        return
    frame_bytes = spec.channels * (spec.bit_depth // 8)
    if spec.mode == "silence":
        zero_chunk = b"\x00" * (min(frames, max(1, 65536 // max(1, frame_bytes))) * frame_bytes)
        chunk_frames = len(zero_chunk) // frame_bytes
        full, rem = divmod(frames, chunk_frames)
        for _ in range(full):
            fh.write(zero_chunk)
        if rem:
            fh.write(zero_chunk[: rem * frame_bytes])
        return
    frac = Fraction(spec.frequency_hz / float(spec.sample_rate)).limit_denominator(spec.sample_rate)
    period = frac.denominator
    if period <= 65536 and abs(float(frac) * spec.sample_rate - spec.frequency_hz) < 1e-6:
        period_bytes = _pack_sine_frames(spec, 0, min(period, frames))
        if frames <= period:
            fh.write(period_bytes)
            return
        reps = max(1, 65536 // max(1, len(period_bytes)))
        tiled = period_bytes * reps
        tiled_frames = period * reps
        full, rem = divmod(frames, tiled_frames)
        for _ in range(full):
            fh.write(tiled)
        if rem:
            full_p, rem_p = divmod(rem, period)
            if full_p:
                fh.write(period_bytes * full_p)
            if rem_p:
                fh.write(period_bytes[: rem_p * frame_bytes])
        return
    block_frames = max(1, _COPY_BLOCK_BYTES // max(1, frame_bytes))
    done = 0
    while done < frames:
        take = min(block_frames, frames - done)
        fh.write(_pack_sine_frames(spec, done, take))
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
    dst = _validate_placeholder_params(
        dest_path, sample_rate, channels, bit_depth, frames, mode, (16, 24, 32),
        frequency_hz=frequency_hz, gain_db=gain_db,
    )
    if (
        isinstance(time_reference, bool)
        or not isinstance(time_reference, int)
        or not (0 <= time_reference <= 0xFFFF_FFFF_FFFF_FFFF)
    ):
        raise PtxValidationError(f"time_reference must be in u64 range 0..2^64-1, got {time_reference!r}")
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
    spec = _SynthSpec(sample_rate, channels, bit_depth, mode, float(frequency_hz), float(gain_db), big_endian=False)

    def _write_wav(out_fh: BinaryIO) -> None:
        out_fh.write(b"RIFF" + struct.pack("<I", riff_size) + b"WAVE")
        out_fh.write(b"bext" + struct.pack("<I", len(bext_payload)) + bext_payload)
        out_fh.write(b"fmt " + struct.pack("<I", len(fmt_payload)) + fmt_payload)
        out_fh.write(b"data" + struct.pack("<I", data_size))
        _stream_synth_pcm(out_fh, spec, frames)
        if data_size & 1:
            out_fh.write(b"\x00")

    _atomic_write_stream(dst, _write_wav)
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
    dst = _validate_placeholder_params(
        dest_path, sample_rate, channels, bit_depth, frames, mode, (16, 24),
        frequency_hz=frequency_hz, gain_db=gain_db,
    )
    if frames > _MAX_RIFF_U32:
        raise PtxValidationError(f"Placeholder AIFF frames exceeds u32 ceiling ({frames})")
    data_size = frames * channels * (bit_depth // 8)
    ssnd_size = 8 + data_size
    form_size = 4 + (8 + 18) + (8 + ssnd_size + (ssnd_size & 1))
    if form_size > _MAX_RIFF_U32:
        raise PtxValidationError(f"Placeholder AIFF exceeds 4 GiB FORM ceiling ({form_size} bytes)")
    comm_payload = struct.pack(">hIh", channels, frames, bit_depth) + _encode_ieee_extended80(float(sample_rate))
    spec = _SynthSpec(sample_rate, channels, bit_depth, mode, float(frequency_hz), float(gain_db), big_endian=True)

    def _write_aiff(out_fh: BinaryIO) -> None:
        out_fh.write(b"FORM" + struct.pack(">I", form_size) + b"AIFF")
        out_fh.write(b"COMM" + struct.pack(">I", len(comm_payload)) + comm_payload)
        out_fh.write(b"SSND" + struct.pack(">III", ssnd_size, 0, 0))
        _stream_synth_pcm(out_fh, spec, frames)
        if ssnd_size & 1:
            out_fh.write(b"\x00")

    _atomic_write_stream(dst, _write_aiff)
    return dst


_MAX_WAV_CHUNKS = 4096
_MAX_SEEK_OFFSET = (1 << 63) - 1


def _decode_ieee_extended80(raw10: bytes) -> float:
    """Decode an 80-bit big-endian IEEE 754 extended float (AIFF ``COMM`` sample rate)."""
    exp_sign, hi, lo = struct.unpack(">HII", raw10)
    sign = -1.0 if (exp_sign & 0x8000) else 1.0
    exp = exp_sign & 0x7FFF
    if exp == 0 and hi == 0 and lo == 0:
        return 0.0
    if exp == 0x7FFF:
        return float("nan")
    mantissa = ((hi << 32) | lo) / float(1 << 63)
    return sign * math.ldexp(mantissa, exp - 16383)


def probe_aiff_header(
    path: Path,
    *,
    max_chunks: int = _MAX_WAV_CHUNKS,
) -> tuple[int, int, int, int] | None:
    """Stream AIFF/AIFC ``FORM`` headers and return ``(sample_rate, channels, bit_depth, frames)``."""
    try:
        with path.open("rb") as fh:
            hdr = fh.read(12)
            if len(hdr) < 12 or hdr[:4] != b"FORM" or hdr[8:12] not in (b"AIFF", b"AIFC"):
                return None
            for _ in range(max(1, max_chunks)):
                chdr = fh.read(8)
                if len(chdr) < 8:
                    break
                cid = chdr[:4]
                csz = struct.unpack_from(">I", chdr, 4)[0]
                pad = csz & 1
                if cid == b"COMM" and csz >= 18:
                    comm = fh.read(18)
                    if len(comm) < 18:
                        return None
                    ch, frames, bd = struct.unpack_from(">hIh", comm, 0)
                    sr_f = _decode_ieee_extended80(comm[8:18])
                    if not math.isfinite(sr_f) or sr_f <= 0 or sr_f > 10_000_000 or ch <= 0 or bd < 8 or bd > 64 or (bd % 8) != 0:
                        return None
                    return int(round(sr_f)), ch, bd, frames
                skip = csz + pad
                if skip > _MAX_SEEK_OFFSET:
                    return None
                fh.seek(skip, 1)
    except (OSError, ValueError, OverflowError):
        return None
    return None


def probe_wav_header(
    path: Path,
    *,
    max_chunks: int = _MAX_WAV_CHUNKS,
) -> tuple[int, int, int, int] | None:
    """Stream RIFF/WAVE or RF64 headers and return ``(sample_rate, channels, bit_depth, frames)``.

    Handles ``fmt `` appearing after ``data``, validates RF64 ``ds64`` presence when
    ``data`` reports ``0xFFFFFFFF``, bounds chunk iteration and seek offsets, and returns
    ``None`` on malformed headers or unsupported bit depths (``< 8`` bits).
    """
    try:
        with path.open("rb") as fh:
            riff_hdr = fh.read(12)
            if len(riff_hdr) < 12 or riff_hdr[:4] not in (b"RIFF", b"RF64") or riff_hdr[8:12] != b"WAVE":
                return None
            is_rf64 = riff_hdr[:4] == b"RF64"
            sr = ch = bd = 0
            data_bytes: int | None = None
            rf64_data_size: int | None = None
            seen_fmt = False
            for _ in range(max(1, max_chunks)):
                chdr = fh.read(8)
                if len(chdr) < 8:
                    break
                cid = chdr[:4]
                csz = struct.unpack_from("<I", chdr, 4)[0]
                pad = csz & 1
                if cid == b"ds64" and csz >= 28:
                    ds64 = fh.read(28)
                    if len(ds64) == 28:
                        cand_sz = struct.unpack_from("<Q", ds64, 8)[0]
                        if cand_sz > _MAX_SEEK_OFFSET:
                            return None
                        rf64_data_size = cand_sz
                    fh.seek(csz - len(ds64) + pad, 1)
                elif cid == b"fmt " and csz >= 16:
                    fmt = fh.read(16)
                    if len(fmt) == 16:
                        af, ch, sr, _br, _ba, bd = struct.unpack_from("<HHIIHH", fmt, 0)
                        if af not in (1, 3, 0xFFFE):
                            return None
                        seen_fmt = True
                    fh.seek(csz - len(fmt) + pad, 1)
                elif cid == b"data":
                    if csz == 0xFFFF_FFFF:
                        if not is_rf64 or rf64_data_size is None or rf64_data_size > _MAX_SEEK_OFFSET:
                            return None
                        data_bytes = rf64_data_size
                        skip_bytes = rf64_data_size + (rf64_data_size & 1)
                    else:
                        data_bytes = csz
                        skip_bytes = csz + pad
                    if seen_fmt:
                        break
                    if skip_bytes > _MAX_SEEK_OFFSET:
                        return None
                    fh.seek(skip_bytes, 1)
                else:
                    fh.seek(csz + pad, 1)
                if seen_fmt and data_bytes is not None:
                    break
    except (OSError, ValueError, OverflowError):
        return None
    if not seen_fmt or data_bytes is None or not (1 <= sr <= 10_000_000) or ch <= 0 or not (8 <= bd <= 64) or (bd % 8) != 0:
        return None
    frame_bytes = ch * (bd // 8)
    return sr, ch, bd, data_bytes // frame_bytes


def probe_audio_header(path: Path, *, max_chunks: int = _MAX_WAV_CHUNKS) -> tuple[int, int, int, int] | None:
    """Probe WAV/RF64/BWF or AIFF/AIFC headers and return ``(sample_rate, channels, bit_depth, frames)``."""
    ext = path.suffix.lower()
    if ext in (".aif", ".aiff", ".aifc"):
        return probe_aiff_header(path, max_chunks=max_chunks)
    return probe_wav_header(path, max_chunks=max_chunks)



def probe_audio_write_spec(
    path: Path,
    *,
    default_sr: int = 48000,
    default_bd: int = 24,
    default_ch: int = 1,
    allow_missing: bool = False,
    require_positive_frames: bool = False,
) -> tuple[AudioFileWriteSpec, PtxBwfMetadata | None]:
    """Probe WAV/RF64/BWF/AIFF metadata on disk into a canonical ``(AudioFileWriteSpec, PtxBwfMetadata | None)``."""
    if is_unsafe_local_path(path):
        raise PtxValidationError(f"Refusing to probe unsafe or network audio path: {path}")
    if not path.is_file():
        if not allow_missing:
            raise FileNotFoundError(f"Audio file not found: {path}")
        return (
            AudioFileWriteSpec(
                filename=path.name, sample_rate=default_sr, channels=default_ch,
                bit_depth=default_bd, length_samples=max(1, default_sr),
                file_id8=secrets.token_bytes(8), smpte_umid32=b"\x00" * 32, filetime_u64=0,
            ),
            None,
        )
    ext = path.suffix.lower()
    bwf = read_bwf_metadata(path) if ext in (".wav", ".bwf") else None
    if bwf is not None:
        sr, ch, bd, frames = bwf.sample_rate, bwf.channels, bwf.bit_depth, bwf.length_samples
        file_id8 = bwf.file_id8 if len(bwf.file_id8) == 8 else secrets.token_bytes(8)
        umid32 = bwf.smpte_umid32 if len(bwf.smpte_umid32) == 32 else (b"\x00" * 32)
        filetime = bwf.minf_filetime if bwf.minf_filetime > 0 else (int(path.stat().st_mtime) + _FILETIME_EPOCH_OFFSET_SECS) * 10_000_000
        if require_positive_frames and frames <= 0:
            raise PtxValidationError(f"Audio file has zero frames: {path}")
        return (
            AudioFileWriteSpec(
                filename=path.name, sample_rate=sr, channels=ch, bit_depth=bd,
                length_samples=frames if require_positive_frames else max(1, frames),
                file_id8=file_id8, smpte_umid32=umid32, filetime_u64=filetime,
                bwf_time_reference=bwf.bwf_time_reference,
            ),
            bwf,
        )
    try:
        hdr = probe_audio_header(path)
    except OSError as exc:
        if not allow_missing:
            raise PtxValidationError(f"Could not read audio file {path}: {exc}") from exc
        hdr = None
    if hdr is None:
        if require_positive_frames:
            raise PtxValidationError(f"Unsupported or malformed audio file: {path}")
        if ext in (".wav", ".bwf", ".aif", ".aiff", ".aifc") and not allow_missing:
            raise PtxValidationError(f"Malformed or unsupported audio header: {path}")
    sr, ch, bd, frames = hdr if hdr is not None else (default_sr, default_ch, default_bd, default_sr)
    if require_positive_frames and frames <= 0:
        raise PtxValidationError(f"Audio file has zero frames: {path}")
    filetime = (int(path.stat().st_mtime) + _FILETIME_EPOCH_OFFSET_SECS) * 10_000_000
    return (
        AudioFileWriteSpec(
            filename=path.name, sample_rate=sr, channels=ch, bit_depth=bd,
            length_samples=frames if require_positive_frames else max(1, frames),
            file_id8=secrets.token_bytes(8), smpte_umid32=b"\x00" * 32, filetime_u64=filetime,
        ),
        None,
    )
