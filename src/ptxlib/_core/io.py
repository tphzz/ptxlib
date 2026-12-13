"""Safe local-path guards, bounded reads, and atomic writes for ``ptxlib`` (L1)."""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
import tempfile

from .models import PtxCorruptFileError, PtxValidationError

_MAX_PTX_FILE_BYTES = 256 * 1024 * 1024
_WINDOWS_DEVICE_NAMES: frozenset[str] = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})


def is_unc_or_network_path(raw_path: str | Path) -> bool:
    """Return True if *raw_path* targets a Windows UNC, device, or network share path."""
    s = os.fspath(raw_path).strip()
    if not s:
        return False
    norm = s.replace("/", "\\")
    if norm.startswith(("\\\\", "\\?\\", "\\.\\", "\\??\\")):
        return True
    try:
        if PureWindowsPath(norm).drive.startswith("\\\\"):
            return True
    except ValueError:
        return True
    return False


def is_unsafe_local_path(raw_path: str | Path) -> bool:
    """Return True if *raw_path* is a network/UNC, NUL-byte, ADS, drive-relative, or device path."""
    raw = os.fspath(raw_path)
    if "\x00" in raw or is_unc_or_network_path(raw):
        return True
    norm = raw.strip().replace("/", "\\")
    if not norm:
        return False
    has_drive = len(norm) >= 2 and norm[0].isascii() and norm[0].isalpha() and norm[1] == ":"
    if has_drive and (len(norm) == 2 or norm[2] != "\\"):
        return True
    tail = norm[2:] if has_drive else norm
    if ":" in tail:
        return True
    for part in tail.split("\\"):
        if not part:
            continue
        stem = part.split(".", 1)[0].strip().lower()
        if stem in _WINDOWS_DEVICE_NAMES:
            return True
    return False


def is_safe_basename(filename: str) -> bool:
    """Return True if *filename* is a single safe path component with no traversal or device name."""
    if not filename or filename in (".", "..") or "/" in filename or "\\" in filename or ":" in filename or "\x00" in filename:
        return False
    if filename.split(".", 1)[0].strip().lower() in _WINDOWS_DEVICE_NAMES:
        return False
    p = Path(filename)
    return not p.is_absolute() and p.name == filename


def read_file_bounded(
    path: str | Path,
    *,
    max_bytes: int = _MAX_PTX_FILE_BYTES,
    label: str = "File",
) -> bytes:
    """Read *path* from a single file descriptor with an explicit byte limit and local-path guard."""
    p = Path(path)
    if is_unsafe_local_path(p):
        raise PtxValidationError(f"Refusing to read unsafe or network path: {p}")
    with p.open("rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise PtxCorruptFileError(f"{label} exceeds {max_bytes} byte safety limit: {p}")
    return data


def atomic_write_bytes(target_path: str | Path, payload: bytes) -> None:
    """Write *payload* to *target_path* atomically via same-directory temp file + fsync + replace."""
    target = Path(target_path)
    if is_unsafe_local_path(target):
        raise PtxValidationError(f"Refusing to write unsafe or network path: {target}")
    fd, tmp_name = tempfile.mkstemp(prefix=".sp_ptx_", suffix=".tmp", dir=str(target.parent))
    fd_owned = True
    handle = None
    try:
        handle = os.fdopen(fd, "wb")
        fd_owned = False
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        os.replace(tmp_name, target)
    except BaseException:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        elif fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass
        raise
