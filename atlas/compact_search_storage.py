"""One disposable, private compact search index per managed snapshot.

Binary records hold the same zlib blocks as the memory index. Never persist search
history or input paths. The footer covers the entire file and revision fingerprint.
"""
from hashlib import sha256
import json
import os
import stat
from struct import Struct
from uuid import uuid4

from . import compact_search_index as compact
from .project_storage import snapshot_directory

FILENAME = 'atlas-search.idx'
MIN_SOURCE_BYTES = 32 * 1024 * 1024
# Bump when captured terms, row semantics or block framing change.
_MAGIC = b'ATLAS-CS-1\0'
_HEADER = Struct('>II')
_BLOCK = Struct('>IIB')
_DIGEST = 32


def _sidecar(root, identity):
    """Only allow normal, unshared files in the exact project and snapshot owned by this store."""
    project, source, _ = identity
    directory = snapshot_directory(root, project, source.parent.name)
    if source != directory / 'atlas-graph.json':
        raise ValueError('Not a managed snapshot')
    path = directory / FILENAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('Unsafe search cache')
    return path


def _key(identity):
    """Bind the cache to source objects, health overlay, semantic overlay and provider stamps."""
    project, source, stamp = identity
    encoded = json.dumps([project, str(source), stamp], separators=(',', ':')).encode()
    return _MAGIC + sha256(encoded).digest()


def _decode(identity, data):
    """Verify the complete record stream before serving any match. Decompress only on demand."""
    key = _key(identity)
    if not data.startswith(key) or sha256(memoryview(data)[:-_DIGEST]).digest() != data[-_DIGEST:]:
        return None
    content = memoryview(data)[:-_DIGEST]
    offset = len(key)

    def take(size):
        """Read a strictly positive field without permitting truncated slices."""
        nonlocal offset
        if size <= 0 or offset + size > len(content):
            raise ValueError('Invalid search cache length')
        start = offset
        offset += size
        return content[start:offset]

    row_bytes, count = _HEADER.unpack(take(_HEADER.size))
    if row_bytes > compact.MAX_PACKED_BYTES or count > compact.MAX_BLOCKS:
        return None
    header = take(row_bytes)
    term_bytes = 0
    blocks = []
    for _ in range(count):
        rows, terms, controls = _BLOCK.unpack(take(_BLOCK.size))
        row_bytes += rows
        term_bytes += terms
        if controls > 1 or row_bytes > compact.MAX_PACKED_BYTES or term_bytes > compact.MAX_FACT_INDEX_BYTES:
            return None
        blocks.append(compact.SearchBlock(take(rows), take(terms), bool(controls)))
    if offset != len(content):
        return None
    return compact.CompactSearchIndex(identity, header, tuple(blocks))


def load_index(root, identity):
    """Treat unavailable, oversized, changed or corrupt derived files as cache misses."""
    limit = (len(_MAGIC) + 2 * _DIGEST + _HEADER.size + compact.MAX_BLOCKS * _BLOCK.size
             + compact.MAX_PACKED_BYTES + compact.MAX_FACT_INDEX_BYTES)
    try:
        path = _sidecar(root, identity)
        with path.open('rb') as source:
            data = source.read(limit + 1)
        if len(data) <= limit:
            return _decode(identity, data)
    except (OSError, ValueError):
        pass
    return None


def _records(index):
    """Emit the identity and length-delimited compressed blocks without a second full buffer."""
    yield _key(index.identity)
    yield _HEADER.pack(len(index.header), len(index.blocks))
    yield index.header
    for block in index.blocks:
        yield _BLOCK.pack(len(block.rows), len(block.terms), block.has_controls)
        yield block.rows
        yield block.terms


def save_index(root, index):
    """Publish only a complete private file. A write failure never invalidates a successful read."""
    try:
        path = _sidecar(root, index.identity)
        temporary = path.with_name(f'.{FILENAME}.{uuid4().hex}.tmp')
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0), 0o600)
        try:
            with os.fdopen(fd, 'wb') as target:
                digest = sha256()
                for record in _records(index):
                    target.write(record)
                    digest.update(record)
                target.write(digest.digest())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, ValueError):
        # A read-only installation or a disk full condition still permits in-memory search.
        return
