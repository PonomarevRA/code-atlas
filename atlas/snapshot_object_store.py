"""
Immutable, checksummed gzip objects shared by a project's snapshot manifests.
"""
from collections import OrderedDict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4
import zlib

MAX_OBJECT_BYTES = 16 * 1024 * 1024
MAX_COMPRESSED_BYTES = 20 * 1024 * 1024
_DIGEST = re.compile(r'[0-9a-f]{64}')


def canonical_bytes(value: object) -> bytes:
    """
    Encode deterministic UTF-8 JSON without changing list ordering or Unicode text.
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def checked_object_path(root: Path, digest: str, *, create: bool = False) -> Path:
    """
    Select a digest-only object below a nonredirected store; reject symlink components.

    The caller chooses the project-owned root. No manifest path is accepted here.
    Missing parents are created only for an explicitly requested write.
    """
    path, _ = _checked_object(root, digest, create=create)
    return path


def checked_object_stat(root: Path, digest: str) -> os.stat_result:
    """Use the verified leaf's own metadata for stamps, rejecting missing objects."""
    path, info = _checked_object(root, digest, create=False)
    if info is None:
        raise FileNotFoundError(path)
    return info


def _checked_object(root: Path, digest: str, *, create: bool):
    """Check each component once without following links or retaining state across reads."""
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        raise ValueError('Invalid snapshot object digest')
    root = Path(root)
    shard = root / digest[:2]
    # The store is always a direct sibling of managed snapshot directories.
    for current in (root.parent, root, shard):
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) or (hasattr(current, 'is_junction') and current.is_junction()):
            raise ValueError('Snapshot object directory must not be redirected')
        if not stat.S_ISDIR(mode):
            raise ValueError('Snapshot object directory conflicts with a file')
    if create:
        shard.mkdir(parents=True, exist_ok=True)
    path = shard / (digest + '.json.gz')
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path, None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Snapshot object is not a regular file')
    return path, info


def read_snapshot_bytes(source, limit: int) -> bytes | None:
    """Read an open snapshot file from offset zero, returning None when over budget.

    The format ceiling can be hundreds of MiB. Size the buffer from the open
    descriptor and allow one extra byte to detect growth during the read.
    Truncation also invalidates the read, even for an otherwise valid JSON prefix.
    """
    size = os.fstat(source.fileno()).st_size
    if not 0 <= size <= limit:
        return None
    content = source.read(size + 1)
    if len(content) != size:
        raise ValueError('Snapshot file changed while reading')
    return content


def _compressed_object(root: Path, digest: str) -> bytes:
    """
    Read one bounded gzip stream from a nonredirected project object.

    Args:
        root: Project object directory.
        digest: Object key from the snapshot manifest.
    Returns:
        Stored bytes, before decompression or verification against the manifest.
    Raises:
        OSError: The object is missing or unreadable.
        ValueError: Invalid path, size change or compressed size above the limit.
    """
    path = checked_object_path(root, digest)
    with path.open('rb') as source:
        encoded = read_snapshot_bytes(source, MAX_COMPRESSED_BYTES)
    if encoded is None:
        raise ValueError('Snapshot object exceeds compressed budget')
    return encoded


def compressed_revision(root: Path, digest: str) -> bytes:
    """
    Fingerprint stored bytes when file metadata cannot identify a change.

    Args:
        root: Project object directory.
        digest: Object key from the snapshot manifest.
    Returns:
        SHA-256 of the full compressed stream. A cache miss still requires normal
        decompression and verification of the expanded bytes against the manifest.
    Raises:
        OSError, ValueError: Missing, redirected, changing or oversized object.
    """
    return sha256(_compressed_object(root, digest)).digest()


def read_object_content(root: Path, reference: dict) -> bytes:
    """
    Read one bounded object and verify exact compressed stream, length and SHA-256.

    A corrupt, missing, oversized, redirected or trailing-data object raises
    OSError/ValueError; no empty graph or alternate object is substituted.
    """
    if (not isinstance(reference, dict) or set(reference) != {'hash', 'bytes'}
            or type(reference.get('bytes')) is not int
            or not 0 < reference['bytes'] <= MAX_OBJECT_BYTES):
        raise ValueError('Invalid snapshot object reference')
    encoded = _compressed_object(root, reference.get('hash'))
    decoder = zlib.decompressobj(wbits=31)
    try:
        content = decoder.decompress(encoded, reference['bytes'] + 1)
    except zlib.error as error:
        raise ValueError('Invalid snapshot object compression') from error
    if (len(content) != reference['bytes'] or not decoder.eof
            or decoder.unused_data or decoder.unconsumed_tail
            or sha256(content).hexdigest() != reference['hash']):
        raise ValueError('Snapshot object integrity check failed')
    return content


def read_object(root: Path, reference: dict) -> object:
    """Decode a page independently after checking its compressed payload and digest."""
    return json.loads(read_object_content(root, reference))


class VerifiedSnapshotObjects:
    """Cache verified object revisions for consecutive publications in one store."""

    def __init__(self, limit=16_384):
        self.limit = limit
        self.revisions = OrderedDict()
        self.hits = self.checked = self.written = 0

    def start(self):
        """Start statistics for a new publication while retaining verified revisions."""
        self.hits = self.checked = self.written = 0

    def already_checked(self, path, info):
        """
        Reuse a verified object only when its current file revision matches.
        Missing reliable metadata forces full verification during publication.
        """
        stamp = _object_revision(info)
        if stamp is None or self.revisions.get(path) != stamp:
            return False
        self.revisions.move_to_end(path)
        self.hits += 1
        return True

    def remember(self, path, before=None):
        """
        Retain the verified path only if it still identifies the same regular file.
        The optional pre-read stat protects against replacement during verification.
        """
        info = path.lstat()
        stamp = _object_revision(info)
        if stamp is not None and stat.S_ISREG(info.st_mode) and (before is None or _object_revision(before) == stamp):
            self.revisions[path] = stamp
            self.revisions.move_to_end(path)
            while len(self.revisions) > self.limit:
                self.revisions.popitem(last=False)


def write_object(root: Path, value: object, *, verified=None) -> dict:
    """Encode and publish one page by its content digest."""
    return write_encoded_object(root, canonical_bytes(value), verified=verified)


def write_encoded_object(root: Path, content: bytes, *, verified=None) -> dict:
    """
    Publish an immutable object atomically; concurrent identical writers reuse it.

    Existing content is verified before reuse. A collision/corruption is an error,
    never an overwrite of bytes referenced by a previous snapshot.
    """
    if not 0 < len(content) <= MAX_OBJECT_BYTES:
        raise ValueError('Snapshot object exceeds expanded budget')
    reference = {'hash': sha256(content).hexdigest(), 'bytes': len(content)}

    def emit(target):
        """Keep the ordinary single-member encoding for headers and small objects."""
        compressor = zlib.compressobj(6, wbits=31)
        target.write(compressor.compress(content))
        target.write(compressor.flush())

    return publish_object(root, reference, emit, lambda raw: raw == content, verified)


def publish_object(root: Path, reference: dict, emit, matches, verified) -> dict:
    """Publish one known digest without staging duplicate bytes on warm builds.

    emit writes a complete gzip stream to a private file. When another writer
    wins the link race, matches compares its verified plaintext with our input.
    """
    if not 0 < reference['bytes'] <= MAX_OBJECT_BYTES:
        raise ValueError('Snapshot object exceeds expanded budget')
    path, existing = _checked_object(root, reference['hash'], create=True)
    if existing is not None:
        if verified is not None and verified.already_checked(path, existing):
            return reference
        if not matches(read_object_content(root, reference)):
            raise ValueError('Snapshot object hash collision')
        if verified is not None:
            verified.checked += 1
            verified.remember(path, existing)
        return reference
    temporary = path.with_name('.' + path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temporary.open('xb') as target:
            emit(target)
            target.flush()
            if not 0 < os.fstat(target.fileno()).st_size <= MAX_COMPRESSED_BYTES:
                raise ValueError('Snapshot object exceeds compressed budget')
            os.fsync(target.fileno())
        try:
            # Hard-link publication is no-clobber, unlike replace: an existing
            # immutable object can never be replaced by a competing writer.
            os.link(temporary, path)
            if verified is not None:
                verified.written += 1
        except FileExistsError:
            existing = path.lstat()
            if not matches(read_object_content(root, reference)):
                raise ValueError('Snapshot object hash collision')
            if verified is not None:
                verified.checked += 1
                verified.remember(path, existing)
    finally:
        temporary.unlink(missing_ok=True)
    return reference


def _object_revision(info):
    """
    Return a common revision for cache reads and verified object publication.

    Args:
        info: Non-following stat of a regular object file.
    Returns:
        File identity, permissions, size and change times, or None when ctime
        cannot distinguish writes that preserve the original modification time.
    """
    if os.name != 'posix' or not info.st_ino or info.st_ctime_ns % 1_000_000_000 == 0:
        return None
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def object_revisions(root: Path, hashes):
    """
    Stat all objects in manifest order, pinning one POSIX shard at a time.

    Opening relative to directory descriptors with O_NOFOLLOW checks the same
    boundaries as checked_object_stat without rewalking parents for every leaf.
    Other platforms keep the existing junction-aware path validation.

    Args:
        root: Project object directory.
        hashes: Ordered digest keys from the manifest.
    Yields:
        One reliable file revision or None per object. Never reuse a None key.
    Raises:
        ValueError, OSError: Invalid key or inaccessible, redirected or missing file.
    """
    if not (hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_DIRECTORY')
            and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
            and os.stat in os.supports_follow_symlinks):
        for key in hashes:
            info = checked_object_stat(root, key)
            yield _object_revision(info)
        return

    shards = {}
    for index, key in enumerate(hashes):
        if not isinstance(key, str) or _DIGEST.fullmatch(key) is None:
            raise ValueError('Invalid snapshot object digest')
        shards.setdefault(key[:2], []).append(index)

    revisions = [None] * len(hashes)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root.parent, flags)
    try:
        directory = os.open(root.name, flags, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        for name, indices in shards.items():
            shard = os.open(name, flags, dir_fd=directory)
            try:
                for index in indices:
                    info = os.stat(hashes[index] + '.json.gz', dir_fd=shard, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError('Snapshot object is not a regular file')
                    revisions[index] = _object_revision(info)
            finally:
                os.close(shard)
    finally:
        os.close(directory)
    yield from revisions
