"""Shared filesystem integrity and atomic publication primitives.

Provides streaming SHA-256 digests, canonical CSV hashing, path alias
detection, and platform-native atomic no-replace directory publication for
Windows, Linux, and macOS.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
from pathlib import Path
import sys
from typing import Sequence

_HASH_CHUNK_BYTES = 1024 * 1024
_WIN_ERROR_FILE_EXISTS = 80
_WIN_ERROR_ALREADY_EXISTS = 183
_LINUX_AT_FDCWD = -100
_LINUX_RENAME_NOREPLACE = 1
_DARWIN_RENAME_EXCL = 0x00000004


def sha256_bytes(payload: bytes) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of raw bytes."""

    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    """Stream a file in fixed-size chunks and return its SHA-256 hex digest."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_csv_sha256(payload: bytes) -> str:
    """Hash emitted CSV bytes after normalizing platform line endings to LF."""

    canonical = payload.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return sha256_bytes(canonical)


def check_output_paths(inputs: Sequence[Path], outputs: Sequence[Path]) -> None:
    """Reject path, symlink, and hard-link aliases before touching outputs."""

    resolved_inputs = [(path, path.resolve()) for path in inputs]
    resolved_outputs = [(path, path.resolve()) for path in outputs]
    for index, (output, output_resolved) in enumerate(resolved_outputs):
        for other, other_resolved in resolved_inputs + resolved_outputs[:index]:
            if output_resolved == other_resolved or (
                output.exists() and other.exists() and output.samefile(other)
            ):
                raise ValueError(f"input/output paths overlap: {output} and {other}")


def publish_directory_no_replace(staging_root: Path, output_dir: Path) -> None:
    """Atomically publish a complete artifact directory without replacement."""

    source = str(staging_root)
    destination = str(output_dir)
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        move_file = kernel32.MoveFileW
        move_file.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
        move_file.restype = ctypes.c_int
        if not move_file(source, destination):
            error = ctypes.get_last_error()
            if error in {_WIN_ERROR_FILE_EXISTS, _WIN_ERROR_ALREADY_EXISTS}:
                raise FileExistsError(error, ctypes.FormatError(error), destination)
            raise OSError(error, ctypes.FormatError(error), destination)
        return

    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux"):
        rename_no_replace = getattr(libc, "renameat2", None)
        if rename_no_replace is None:
            raise OSError(errno.ENOTSUP, "atomic no-replace directory publication is unavailable")
        rename_no_replace.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        rename_no_replace.restype = ctypes.c_int
        result = rename_no_replace(
            _LINUX_AT_FDCWD,
            os.fsencode(source),
            _LINUX_AT_FDCWD,
            os.fsencode(destination),
            _LINUX_RENAME_NOREPLACE,
        )
    elif sys.platform == "darwin":
        rename_no_replace = getattr(libc, "renamex_np", None)
        if rename_no_replace is None:
            raise OSError(errno.ENOTSUP, "atomic no-replace directory publication is unavailable")
        rename_no_replace.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename_no_replace.restype = ctypes.c_int
        result = rename_no_replace(
            os.fsencode(source),
            os.fsencode(destination),
            _DARWIN_RENAME_EXCL,
        )
    else:
        raise OSError(errno.ENOTSUP, "atomic no-replace directory publication is unavailable")

    if result != 0:
        error = ctypes.get_errno()
        if error in {errno.EEXIST, errno.ENOTEMPTY}:
            raise FileExistsError(error, os.strerror(error), destination)
        raise OSError(error, os.strerror(error), destination)
