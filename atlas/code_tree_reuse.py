"""One optional, caller-owned cache of a verified Code Tree projection.

Only in-process bytes produced here are decoded. Never load cache entries from
the checkout, snapshots, network or disk. Enrichment always gets detached data.
"""
from hashlib import file_digest
import marshal
import os
from threading import Lock
import zlib


def projection_key(stamp, binary, library, integration, inventory):
    """Use the pair fingerprint already computed for the manifest, or hash a standalone reader."""
    if stamp is None:
        return None
    reader = integration.get('engineFingerprint')
    if not reader:
        with library.open('rb') as handle:
            reader = file_digest(handle, 'sha256').digest()
    return (stamp, str(binary), str(library), reader, integration['version'], integration['abi'],
            integration['index'], os.environ.get('ATLAS_CODE_TREE_VERIFY_SOURCES'),
            inventory['truncated'], len(inventory['files']))


def _encode(graph, java_sites, csharp_sites, limit):
    """Stop encoding at the retention limit, allowing one transient batch of rows."""
    header = marshal.dumps(graph['metadata'])
    size = len(header)
    if size > limit:
        return None
    groups = []
    for rows in (graph['nodes'], graph['edges'], java_sites, csharp_sites):
        chunks = []
        for start in range(0, len(rows), 512):
            block = zlib.compress(marshal.dumps(rows[start:start + 512]), level=1)
            size += len(block)
            if size > limit:
                return None
            chunks.append(block)
        groups.append(tuple(chunks))
    return size, header, tuple(groups)


def _decode(chunks):
    """Reconstruct mutable native rows, preserving the order of sites and evidence."""
    rows = []
    for block in chunks:
        rows.extend(marshal.loads(zlib.decompress(block)))
    return rows


class GraphReadCache:
    """Keep one successful projection. A competing build or clear revokes pending writes."""

    def __init__(self, max_bytes=16 * 1024 * 1024):
        """Bound retained serialized payload per instance. No instance is global."""
        if type(max_bytes) is not int or max_bytes < 0:
            raise ValueError('Expected a nonnegative byte limit')
        self._limit = max_bytes
        self._lock = Lock()
        self._generation = 0
        self._entry = None

    @property
    def retained_bytes(self):
        """Report serialized bytes separately from process RSS and transient decoding."""
        with self._lock:
            return self._entry[1][0] if self._entry else 0

    def clear(self):
        """Release the entry and preclude late publication by any in-flight build."""
        with self._lock:
            self._generation += 1
            self._entry = None

    def begin(self):
        """Reserve publication for the newest request without serializing readers."""
        with self._lock:
            self._generation += 1
            return self._generation

    def read(self, key):
        """Return a detached native projection only on an exact snapshot match."""
        with self._lock:
            if self._entry is None or self._entry[0] != key:
                return None
            _, header, groups = self._entry[1]
        nodes, edges, java, csharp = groups
        graph = dict(nodes=_decode(nodes), edges=_decode(edges), metadata=marshal.loads(header))
        return graph, _decode(java), _decode(csharp)

    def stage(self, generation, key, graph, java_sites, csharp_sites):
        """Capture rows before Atlas mutates them. Only the owner can publish after success."""
        pending = None
        if key is not None and self._limit:
            payload = _encode(graph, java_sites, csharp_sites, self._limit)
            if payload is not None:
                pending = (key, payload)

        def commit():
            """Called after publication. Older requests cannot undo clear or eviction."""
            with self._lock:
                if self._generation == generation:
                    self._entry = pending

        return commit
