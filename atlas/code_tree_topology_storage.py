"""Persist the exact Atlas row topology as fixed-width, mmap-readable words."""

from hashlib import sha256
from mmap import ACCESS_READ, mmap
import os
from pathlib import Path
import stat
from struct import Struct
import sys
from tempfile import NamedTemporaryFile

from . import snapshot_pages
from .snapshot_objects import _manifest, _read_document, snapshot_source_stamp

FILENAME = 'atlas-context-v1.bin'
# Native-endian words are only comparable on the endian that wrote them.
_MAGIC = b'ATCTX01L' if sys.byteorder == 'little' else b'ATCTX01B'
_HEADER = Struct('<8s16sQIII32s')
_MAX_BYTES = _HEADER.size + 4 * (3 * snapshot_pages.MAX_NODES + 4 * snapshot_pages.MAX_EDGES + 1)


def index_revision(path):
    """Return the cache identity of a bounded, nonredirected index file, if present."""
    try:
        info = path.with_name(FILENAME).lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not _HEADER.size <= info.st_size <= _MAX_BYTES:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def _totals(manifest):
    """Read the canonical list lengths without opening page contents."""
    return tuple(sum(page['count'] for page in manifest[key]) for key in ('nodes', 'edges'))


def publish_topology(path, payload, manifest, *, budget):
    """Publish a recoverable index for a large, just-written Code Tree snapshot.

    The caller owns both payload and snapshot revision. Invalid or unavailable
    derivative storage leaves the canonical snapshot readable through its pages.
    """
    if (manifest['version'] != snapshot_pages.VERSION or manifest['logicalBytes'] <= budget
            or payload['metadata'].get('provider') != 'Code Tree'):
        return False
    from .code_tree_compact import _Topology

    try:
        source_hash, logical_bytes = snapshot_source_stamp(path, strong=True)
        if source_hash is None:
            return False
        topology = _Topology()
        topology.nodes(payload['nodes'])
        topology.edges(payload['edges'])
        with NamedTemporaryFile(prefix='.atlas-context-', dir=path.parent, delete=False) as target:
            temp = Path(target.name)
            try:
                def allocate(size):
                    """Pre-size the fresh index before writing mapped words directly into it."""
                    target.truncate(size)
                    return mmap(target.fileno(), size)

                region, unique = topology.pack(paged=True, offset=_HEADER.size, allocate=allocate)
                with region:
                    with memoryview(region)[_HEADER.size:] as data:
                        checksum = sha256(data).digest()
                    region[:_HEADER.size] = _HEADER.pack(
                        _MAGIC, source_hash.to_bytes(16, 'little'), logical_bytes,
                        unique, len(payload['nodes']), len(payload['edges']), checksum)
                    region.flush()
                target.close()
                temp.replace(path.with_name(FILENAME))
            finally:
                temp.unlink(missing_ok=True)
        return True
    except (MemoryError, OSError, OverflowError, ValueError):
        return False


def open_topology(path, stamp):
    """Map an index bound to the current manifest and object revisions, or return a cache miss."""
    region = None
    valid = False
    try:
        # Read-only open on the existing leaf cannot follow a redirected index.
        with open(path.with_name(FILENAME), 'rb',
                  opener=lambda name, flags: os.open(name, flags | getattr(os, 'O_NOFOLLOW', 0))) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or not _HEADER.size <= info.st_size <= _MAX_BYTES:
                return None
            region = mmap(source.fileno(), 0, access=ACCESS_READ)
        magic, source_hash, size, unique, nodes, edges, checksum = _HEADER.unpack_from(region)
        if (magic != _MAGIC or (int.from_bytes(source_hash, 'little'), size) != tuple(stamp)
                or not 0 <= unique <= nodes <= snapshot_pages.MAX_NODES
                or edges > snapshot_pages.MAX_EDGES
                or len(region) != _HEADER.size + 4 * (2 * unique + nodes + 1 + 4 * edges)):
            return None
        manifest = _manifest(_read_document(path))
        if (manifest is None or manifest['version'] != snapshot_pages.VERSION
                or (nodes, edges) != _totals(manifest)):
            return None
        with memoryview(region)[_HEADER.size:] as data:
            if sha256(data).digest() != checksum:
                return None
        valid = True
        return region, unique, _HEADER.size, manifest
    except (MemoryError, OSError, OverflowError, ValueError):
        return None
    finally:
        if region is not None and not valid:
            region.close()
