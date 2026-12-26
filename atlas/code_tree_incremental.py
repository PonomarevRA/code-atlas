"""Keep a bounded path/digest manifest next to an immutable Code Tree snapshot."""
from hashlib import file_digest, sha256
from pathlib import Path

import os
import stat
from time import time_ns

from .map_storage import checked_path
from .project_discovery_io import discovery_directory
from .source_viewer import _read_regular_file

_ARTIFACTS = ('graph.ctg', 'facts.cti', 'symbols.cts', 'bindings.ctb')
_MANIFEST = 'atlas.cth'
_MAX_MANIFEST = 48 * 1024 * 1024


_SOURCE_TIME_GUARD_NS = 1_000_000_000
_CAN_STAT = (os.stat in os.supports_dir_fd and os.stat in os.supports_follow_symlinks
             and os.access in os.supports_dir_fd and os.access in os.supports_follow_symlinks
             and os.access in os.supports_effective_ids)


SourceIdentity = tuple[int, int, int, int, int, int]


def _identity(info: os.stat_result) -> SourceIdentity:
    """Catch replacements and edits that restore the user-settable modification time."""
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def stable_source_identity(info: os.stat_result, started_ns: int) -> SourceIdentity | None:
    """Reject file times close to the read and ctime without subsecond resolution."""
    if (not stat.S_ISREG(info.st_mode) or not info.st_ino
            or info.st_ctime_ns <= 0 or info.st_ctime_ns % _SOURCE_TIME_GUARD_NS == 0
            or max(info.st_mtime_ns, info.st_ctime_ns) >= started_ns - _SOURCE_TIME_GUARD_NS):
        return None
    return _identity(info)


def source_identity(root: Path, path: Path) -> SourceIdentity | None:
    """Probe a readable regular file without opening it or following any symlink."""
    if not _CAN_STAT or os.environ.get('ATLAS_CODE_TREE_VERIFY_SOURCES') == '1':
        return None
    if path.is_absolute() or not path.parts or '..' in path.parts:
        return None
    try:
        with discovery_directory(root, path.parent) as directory:
            info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or not os.access(
                path.name, os.R_OK, dir_fd=directory, effective_ids=True, follow_symlinks=False
            ):
                return None
            return stable_source_identity(info, time_ns())
    except (NotImplementedError, OSError):
        return None


def read_fenced_source(root: Path, path: Path, max_bytes: int) -> tuple[bytes, SourceIdentity | None]:
    """Return bytes and metadata only when the opened file was stable through the read."""
    if not _CAN_STAT or os.environ.get('ATLAS_CODE_TREE_VERIFY_SOURCES') == '1':
        return _read_regular_file(root, path, max_bytes), None
    started_ns = time_ns()
    identity = None

    def observe(before: os.stat_result, after: os.stat_result) -> None:
        """Associate the bytes with their descriptor even if the path was replaced."""
        nonlocal identity
        candidate = stable_source_identity(before, started_ns)
        if candidate == _identity(after):
            identity = candidate

    data = _read_regular_file(root, path, max_bytes, observe=observe)
    if identity is not None and identity[3] != len(data):
        identity = None
    return data, identity


def project_frame(path: str) -> bool:
    """Match Code Tree 0.1.0 project_provider before sending any affected sources."""
    name = path.rsplit('/', 1)[-1]
    return (name == 'CMakeLists.txt' or name.endswith(('.cmake', '.csproj', '.vcxproj', '.props',
                                                     '.targets', '.gradle', '.gradle.kts'))
            or (name.startswith('tsconfig') and name.endswith('.json')))


def _stamp(snapshot: Path, root: Path, records: bytes, engine: bytes) -> bytes:
    """Invalidate the cache on engine, profile, project or sidecar replacement."""
    digest = sha256(b'CTI010/semantic/infer/segmented/v1\0')
    digest.update(bytes(root))
    digest.update(b'\0engine\0')
    digest.update(engine)
    for name in _ARTIFACTS:
        # Restoring files can preserve timestamps and sizes while changing targets.
        with checked_path(snapshot, name, directory=False).open('rb') as handle:
            digest.update(file_digest(handle, 'sha256').digest())
    digest.update(records)
    return digest.digest()


def save_manifest(snapshot: Path, root: Path, hashes: dict, *, engine: bytes) -> None:
    """Store raw SHA-256 values and UTF-8 paths, including paths containing newlines."""
    records = bytearray()
    for path, digest in hashes.items():
        records.extend(bytes.fromhex(digest))
        records.extend(path.encode())
        records.append(0)
        if len(records) + 32 > _MAX_MANIFEST:
            return  # A large snapshot remains readable, but cannot seed the next build.
    with (snapshot / _MANIFEST).open('xb') as handle:
        handle.write(_stamp(snapshot, root, records, engine))
        handle.write(records)


def base_snapshot(raw: str | Path | None, output: Path, root: Path, *, engine: bytes) -> tuple[Path | None, dict]:
    """Accept only the same project's published sibling. Cache misses trigger a cold build."""
    if not raw:
        return None, {}
    path = Path(raw)
    previous = path.parent.parent
    if (previous.parent != output.parent or previous == output or previous.name in ('', '..')
            or path != previous / 'code-tree' / 'graph.ctg'):
        return None, {}
    try:
        folder = checked_path(output.parent, previous.name, 'code-tree')
        manifest = checked_path(folder, _MANIFEST, directory=False)
        with manifest.open('rb') as handle:
            stamp = handle.read(32)
            records = handle.read(_MAX_MANIFEST + 1)
        if len(records) > _MAX_MANIFEST or stamp != _stamp(folder, root, records, engine):
            return None, {}
        entries = {}
        offset = 0
        while offset < len(records):
            start = offset + 32
            end = records.index(0, start)
            entries[records[start:end].decode()] = records[offset:start].hex()
            offset = end + 1
        return folder, entries
    except (OSError, ValueError):
        return None, {}
