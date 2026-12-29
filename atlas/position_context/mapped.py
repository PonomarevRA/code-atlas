"""Disk-backed PositionLookup for a single verified snapshot and checkout.

Nodes are sequential in graph order for the rare whole-graph iterators. File
and call lists hold addresses into the same row store, preserving duplicates.
Each hash bucket retains the complete key, so collisions never merge symbols.
"""

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from zlib import crc32

from .cache import PositionLookup, _position_node
from .graph import MAX_SCAN_EDGES, MAX_SCAN_NODES, PositionGraph, adjacency, index
from .mapped_pages import MappedIndexError, publishing, reading
from .source import relative_name


_METADATA = ('snapshotId', 'analysisStatus', 'snapshotCreatedAt', 'graphUpdatedAt', 'createdAt')
# Bound the additional directory allocation independently of graph.index limits.
_MAX_FILE_HASHES = 500_000


def _bucket(key, count):
    """Use a stable bucket number across processes, independent of Python hash seeds."""
    return crc32(key.encode('utf-8')) % count


def _node_row(node):
    """Keep declaration and binding facts but omit unrelated metric payloads."""
    row = _position_node(node)
    for field in ('health', 'complexity', 'commentSource', 'sourceFacts'):
        facts = row.get(field)
        if isinstance(facts, dict):
            row[field] = {key: facts[key] for key in ('sourceHash', 'sourceKind') if key in facts}
    return row


def _envelope(graph, hashes, buckets):
    """Store just the metadata consulted by position readers and source provenance."""
    metadata = graph.get('metadata') or {}
    selected = {key: metadata[key] for key in _METADATA if key in metadata}
    for name, value in hashes.items():
        key = 'h' + name
        buckets[_bucket(key, len(buckets))][key] = value
    envelope = {'metadata': selected}
    if 'snapshotId' in graph:
        envelope['snapshotId'] = graph['snapshotId']
    return envelope


def _write_nodes(writer, buckets, root, nodes):
    """Group normalized aliases without changing the captured file or raw ID."""
    names = {}
    files = {}
    for raw_id, node in nodes.items():
        offset = writer.append(_node_row(node))
        key = 'n' + raw_id
        buckets[_bucket(key, len(buckets))][key] = offset
        raw = node.get('file') or node.get('source_file')
        if not isinstance(raw, str):
            continue
        if raw not in names:
            names[raw] = relative_name(root, raw)
        if names[raw] is not None:
            files.setdefault(names[raw], []).append(offset)
    for name, offsets in files.items():
        key = 'f' + name
        buckets[_bucket(key, len(buckets))][key] = writer.addresses(offsets), len(offsets)


def _write_calls(writer, buckets, graph, nodes, prepare_edge):
    """Keep original identities for both directions while encoding one edge at a time."""
    links, missing = adjacency(graph, nodes, ('incoming', 'outgoing'))
    addresses = {}
    for source, edges in links['outgoing'].items():
        offsets = []
        for edge in edges:
            offset = writer.append(prepare_edge(edge) if prepare_edge else edge)
            addresses[id(edge)] = offset
            offsets.append(offset)
        key = 'o' + source
        buckets[_bucket(key, len(buckets))][key] = writer.addresses(offsets), len(offsets)
    for target, edges in links['incoming'].items():
        key = 'i' + target
        table = writer.addresses(addresses[id(edge)] for edge in edges)
        buckets[_bucket(key, len(buckets))][key] = table, len(edges)
    return missing


def write_index(path: Path, root: Path, graph: dict, identity: str, *, prepare_edge=None) -> bool:
    """Publish atomically. Only fresh builds need to reproduce the storage codec's key order.

    Already decoded graphs may contain overlays, whose insertion order must survive
    unchanged. Return False on refusal or write failure.
    """
    try:
        nodes = index(graph)
        hashes = (graph.get('metadata') or {}).get('sourceFileHashes')
        if not isinstance(hashes, dict):
            hashes = {}
        if len(hashes) > _MAX_FILE_HASHES:
            return False
        # A few dozen directory entries per bucket amortize JSON decoding.
        buckets = [{} for _ in range(1 + (len(nodes) + len(hashes)) // 8)]
        envelope = _envelope(graph, hashes, buckets)
        with publishing(path) as writer:
            start = writer.end
            _write_nodes(writer, buckets, root, nodes)
            missing = _write_calls(writer, buckets, graph, nodes, prepare_edge)
            table = writer.addresses(writer.append(bucket) for bucket in buckets)
            writer.finish(dict(root=str(root), identity=identity, graph=envelope, hasHashes=bool(hashes),
                               start=start, nodes=len(nodes), missing=missing,
                               table=table, buckets=len(buckets)))
        return True
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return False


class _Directory:
    """Read only the hash buckets visited by this request."""

    def __init__(self, pages):
        self.pages = pages
        self.table = pages.manifest['table']
        self.count = pages.manifest['buckets']
        self.cache = {}

    def get(self, key):
        """Read the original key from the addressed bucket, handling collisions."""
        number = _bucket(key, self.count)
        if number not in self.cache:
            address = self.pages.address(self.table, number)
            bucket, _ = self.pages.record(address)
            if not isinstance(bucket, dict):
                raise MappedIndexError('Invalid position index bucket')
            if len(self.cache) >= 128:
                self.cache.clear()
            self.cache[number] = bucket
        return self.cache[number].get(key)


class _Nodes(Mapping):
    """Keyed symbol access with a sequential fallback for order-sensitive scans."""

    def __init__(self, directory):
        self.directory = directory
        self.pages = directory.pages

    def __len__(self):
        return self.pages.manifest['nodes']

    def __iter__(self):
        for node in self.values():
            yield node['id']

    def values(self):
        """Preserve ordering for symlink aliases and Python callback candidates."""
        offset = self.pages.manifest['start']
        for _ in range(len(self)):
            row, offset = self.pages.record(offset)
            yield row

    def __contains__(self, key):
        return isinstance(key, str) and self.directory.get('n' + key) is not None

    def __getitem__(self, key):
        offset = self.directory.get('n' + key) if isinstance(key, str) else None
        if offset is None:
            raise KeyError(key)
        return self.pages.record(offset)[0]


class _SourceHashes(dict):
    """Request-local provenance cache. Only requested files enter the dictionary.

    source_provenance accepts a dict and uses get() with the exact snapshot
    spelling, including aliases not used as keys in the normalized file index.
    """

    def __init__(self, directory):
        super().__init__()
        self.directory = directory

    def __missing__(self, key):
        value = self.directory.get('h' + key) if isinstance(key, str) else None
        if value is None:
            raise KeyError(key)
        self[key] = value
        return value

    def get(self, key, default=None):
        """Route dict.get through the lazy lookup, which plain dict.get bypasses."""
        try:
            return self[key]
        except KeyError:
            return default


class _Rows(Sequence):
    """Defer decoding until consumed, including for very high degree vertices."""

    def __init__(self, pages, table, indices):
        self.pages = pages
        self.table = table
        self.indices = indices

    def __len__(self):
        return len(self.indices)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return _Rows(self.pages, self.table, self.indices[index])
        offset = self.pages.address(self.table, self.indices[index])
        return self.pages.record(offset)[0]


class _Groups:
    """File, incoming or outgoing lists sharing the request's directory."""

    def __init__(self, directory, prefix):
        self.directory = directory
        self.prefix = prefix

    def get(self, key, default=None):
        """Return the requested file or adjacency rows in original graph order."""
        span = self.directory.get(self.prefix + key)
        if span is None:
            return default
        table, count = span
        return _Rows(self.directory.pages, table, range(count))

    def __getitem__(self, key):
        rows = self.get(key)
        if rows is None:
            raise KeyError(key)
        return rows


def _check_manifest(info, root, identity):
    """Accept only a matching snapshot and the layout of the inline row store."""
    if info.get('identity') != identity or info.get('root') != str(root):
        raise MappedIndexError('Stale position index')
    graph = info.get('graph')
    if not isinstance(graph, dict) or not isinstance(graph.get('metadata'), dict):
        raise MappedIndexError('Invalid position envelope')
    for name in ('start', 'nodes', 'missing', 'table', 'buckets'):
        if type(info.get(name)) is not int or info[name] < 0:
            raise MappedIndexError('Invalid position directory')
    if (not info['buckets'] or type(info.get('hasHashes')) is not bool
            or info['nodes'] > MAX_SCAN_NODES or info['missing'] > MAX_SCAN_EDGES):
        raise MappedIndexError('Invalid position counts')


@contextmanager
def read_index(path: Path, root: Path, identity: str):
    """Yield a PositionGraph only for this revision. Consume it inside the context.

    MappedIndexError can surface on open or when first touching a damaged page.
    Exceptions from the position reader are otherwise passed through unchanged.
    """
    with reading(path) as pages:
        info = pages.manifest
        _check_manifest(info, root, identity)
        directory = _Directory(pages)
        envelope = dict(info['graph'])
        if info['hasHashes']:
            envelope['metadata'] = dict(envelope['metadata'], sourceFileHashes=_SourceHashes(directory))
        links = {'incoming': _Groups(directory, 'i'), 'outgoing': _Groups(directory, 'o')}
        lookup = PositionLookup(root, _Nodes(directory), links, info['missing'], _Groups(directory, 'f'))
        yield PositionGraph(envelope, lookup)
