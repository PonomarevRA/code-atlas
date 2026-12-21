"""Keep a bounded path/digest manifest next to an immutable Code Tree snapshot."""
from hashlib import file_digest, sha256
from pathlib import Path

from .map_storage import checked_path

_ARTIFACTS = ('graph.ctg', 'facts.cti', 'symbols.cts', 'bindings.ctb')
_MANIFEST = 'atlas.cth'
_MAX_MANIFEST = 48 * 1024 * 1024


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
