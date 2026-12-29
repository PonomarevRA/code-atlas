"""Read selected call edges by their original snapshot ordinal without loading the graph."""

from bisect import bisect_right
from functools import lru_cache
import json

from .checkout_coverage_index import _metadata, _revision
from .snapshot_object_store import read_object, read_snapshot_bytes
from .snapshot_objects import _manifest, object_root


MAX_DIRECTORY_BYTES = 8 * 1024 * 1024
MAX_INLINE_BYTES = 128 * 1024
MAX_CHUNKS = 16
MAX_CHUNK_BYTES = 4 * 1024 * 1024


class SiteLimit(Exception):
    """The route can still present relation types after reaching an evidence limit."""


@lru_cache(maxsize=1)
def _directory(path, revision):
    """Keep one revision's edge addresses and captured file hashes, never the node collection.

    File-owned snapshots have an explicit ordinal map. Paged snapshots have variable
    page sizes, so use their cumulative counts. Only small legacy JSON fits inline.
    """
    if path.is_symlink():
        raise ValueError('Redirected snapshot')
    with path.open('rb') as stream:
        indexed = stream.read(80).startswith(b'{"_snapshotManifest":')
        stream.seek(0)
        document = read_snapshot_bytes(stream, MAX_DIRECTORY_BYTES if indexed else MAX_INLINE_BYTES)
    if document is None:
        raise SiteLimit
    # Legacy fixtures have no directory. Never parse a full-size plain graph for a route.
    if not indexed:
        graph = json.loads(document)
        metadata = graph['metadata']
        if metadata['snapshotId'] != path.parent.name:
            raise ValueError('Different inline snapshot')
        return metadata.get('sourceFileHashes', {}), graph['edges'], None, None
    metadata = _metadata(path, revision)
    manifest = _manifest(json.loads(document))
    edges = manifest['edges']
    hashes = metadata.get('sourceFileHashes', {})
    if 'parts' not in manifest:
        return hashes, edges['chunks'], edges['order'], None
    ends, count = [], 0
    for page in edges:
        count += page['count']
        ends.append(count)
    return hashes, edges, None, ends


class SnapshotSites:
    """Resolve only chunks touched by this route, charging failed reads to the same budget."""

    def __init__(self, path):
        """Pin the caller's checked snapshot path for a single request."""
        self.root = object_root(path)
        self.hashes, self.chunks, self.order, self.offsets = _directory(path, _revision(path))
        self.loaded = {}
        self.remaining = MAX_CHUNK_BYTES

    def _rows(self, number):
        """Return the object at this directory index or raise SiteLimit before excess I/O."""
        if number not in self.loaded:
            chunk = self.chunks[number]
            if type(chunk['bytes']) is not int or chunk['bytes'] <= 0:
                raise ValueError('Invalid edge chunk size')
            if len(self.loaded) >= MAX_CHUNKS or chunk['bytes'] > self.remaining:
                raise SiteLimit
            self.remaining -= chunk['bytes']
            # Charge a failed read once. Other pairs may point into the same corrupt chunk.
            self.loaded[number] = None
            data = read_object(self.root, {'hash': chunk['hash'], 'bytes': chunk['bytes']})
            rows = data['rows'] if self.order is not None else data
            if not isinstance(rows, list) or len(rows) != chunk['count']:
                raise ValueError('Invalid snapshot edge count')
            self.loaded[number] = data
        if self.loaded[number] is None:
            raise ValueError('Unavailable edge chunk')
        return self.loaded[number]

    def edge(self, ordinal, source, target):
        """Return the original call row at ordinal only when both raw node IDs match.

        Reject inconsistent addresses and stale projections. Never search the
        remaining graph for a similar-looking replacement.
        """
        if self.order is not None:
            number, index = self.order[ordinal]
            if type(number) is not int or type(index) is not int or min(number, index) < 0:
                raise ValueError('Invalid edge address')
            # Packed chunks intern endpoint strings. Expand only the requested row.
            packed = self._rows(number)
            a, b, data = packed['rows'][index]
            if type(a) is not int or type(b) is not int or min(a, b) < 0:
                raise ValueError('Invalid edge endpoints')
            edge = dict(data, source=packed['endpoints'][a], target=packed['endpoints'][b])
        elif self.offsets is not None:
            number = bisect_right(self.offsets, ordinal)
            index = ordinal - (self.offsets[number - 1] if number else 0)
            edge = self._rows(number)[index]
        else:
            edge = self.chunks[ordinal]
        if (not isinstance(edge, dict) or edge.get('source') != source or edge.get('target') != target
                or edge.get('relation') != 'calls'):
            raise ValueError('Unexpected call edge')
        return edge
