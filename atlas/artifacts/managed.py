"""Detect a CLI header and prepare an isolated launch of the prebuilt Atlas worker."""

from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import struct

_WORKER = (Path(__file__).resolve().parents[2] / "tools" / "Atlas.Artifacts"
           / "bin" / "Release" / "net10.0" / "Atlas.Artifacts.dll")


def is_managed(path: Path) -> bool:
    """Route PE images with a CLR directory. The worker validates the actual metadata."""
    with path.open("rb") as stream:
        dos = stream.read(64)
        if len(dos) < 64 or dos[:2] != b"MZ":
            return False
        offset = struct.unpack_from("<I", dos, 60)[0]
        if offset < 64 or offset > 1024 * 1024:
            return False
        stream.seek(offset)
        pe = stream.read(24)
        if len(pe) < 24 or pe[:4] != b"PE\0\0":
            return False
        size = struct.unpack_from("<H", pe, 20)[0]
        header = stream.read(min(size, 240))
        directories = {b"\x0b\x01": 96, b"\x0b\x02": 112}.get(header[:2])
        if directories is None or len(header) < directories + 15 * 8:
            return False
        count = struct.unpack_from("<I", header, directories - 4)[0]
        rva, length = struct.unpack_from("<II", header, directories + 14 * 8)
        return count >= 15 and rva > 0 and length >= 72


def engine_revision() -> str:
    """Invalidate saved results when the worker or a bundled dependency changes."""
    if not _WORKER.is_file():
        return "unavailable"
    digest = hashlib.sha256()
    for file in sorted(_WORKER.parent.iterdir()):
        if file.suffix in {".dll", ".json"}:
            digest.update(file.name.encode())
            with file.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def command(path: Path, *, symbol_id: str | None = None, pdb: Path | None = None) -> list[str]:
    """Return argv for the host sandbox. Never restore, build or execute the input."""
    runtime = shutil.which("dotnet")
    if not runtime or not _WORKER.is_file():
        raise FileNotFoundError("Atlas.Artifacts requires a Release build and the .NET 10 runtime.")
    argv = [str(Path(runtime).resolve()), str(_WORKER), str(path.resolve()), symbol_id or "-"]
    if pdb is not None:
        argv.append(str(pdb.resolve()))
    return argv
