"""Address large Code Tree snapshots by ordinal instead of copying rows to the index."""

from array import array
from contextlib import contextmanager
import json

from ..code_tree_context_pages import PageDirectory
from ..code_tree_topology_storage import _totals
from .cache import PositionLookup
from .graph import PositionGraph, checked_id
from .mapped import _Directory, _SourceHashes, _bucket, _envelope, _node_row
from .mapped_pages import MappedIndexError, publishing, reading
from .models import PositionContextError
from .source import relative_name


# These are budgets for a single query, independent of total snapshot size.
MAX_ROWS = 4096
MAX_SELECTED_BYTES = 16 * 1024 * 1024
MAX_BUILD_NODES = 1_000_000
MAX_BUILD_EDGES = 3_000_000


class OrdinalBuilder:
    """Collect exact IDs, normalized files and directed call sites in snapshot order."""

    def __init__(self, manifest, root):
        """Refuse an oversized directory before allocating any buckets."""
        self.counts = _totals(manifest)
        nodes, edges = self.counts
        if nodes > MAX_BUILD_NODES or edges > MAX_BUILD_EDGES:
            raise MappedIndexError('Position directory exceeds build budget')
        self.root = root
        self.buckets = [{} for _ in range(1 + nodes // 8)]
        self.lists = {}
        self.nodes = self.edges = self.missing = 0
        self.names = {}

    def _slot(self, key):
        """Retain full keys even when two names have the same bucket number."""
        return self.buckets[_bucket(key, len(self.buckets))]

    def _append(self, key, ordinal):
        """Avoid a Python integer object per stored incidence."""
        if key not in self.lists:
            self.lists[key] = array('I')
        self.lists[key].append(ordinal)

    def add_nodes(self, rows):
        """Validate every identity before resolving a single call."""
        for row in rows:
            key = 'n' + checked_id(row)
            slot = self._slot(key)
            if key in slot:
                raise MappedIndexError('Duplicate node in position index')
            slot[key] = self.nodes
            raw = row.get('file') or row.get('source_file')
            if isinstance(raw, str):
                if raw not in self.names:
                    self.names[raw] = relative_name(self.root, raw)
                name = self.names[raw]
                if name is not None:
                    self._append('f' + name, self.nodes)
            self.nodes += 1

    def _ordinal(self, raw_id):
        """Reject missing endpoints without changing edge ordinals."""
        if isinstance(raw_id, str):
            key = 'n' + raw_id
            return self._slot(key).get(key)

    def add_edges(self, rows):
        """Keep duplicate call sites, virtual dispatch and the global dangling count."""
        for row in rows:
            if isinstance(row, dict) and row.get('relation') in ('calls', 'dispatches_to'):
                source = self._ordinal(row.get('source'))
                target = self._ordinal(row.get('target'))
                if source is None or target is None:
                    self.missing += 1
                else:
                    self._append('o' + str(source), self.edges)
                    self._append('i' + str(target), self.edges)
            self.edges += 1

    def publish(self, target, graph, identity):
        """Seal only complete directories and never publish source text."""
        if (self.nodes, self.edges) != self.counts:
            raise MappedIndexError('Snapshot size changed')
        hashes = graph['metadata'].get('sourceFileHashes')
        if not isinstance(hashes, dict):
            hashes = {}
        if len(hashes) > 500_000:
            raise MappedIndexError('Too many file hashes')
        envelope = _envelope(graph, hashes, self.buckets)
        with publishing(target) as writer:
            while self.lists:
                key, rows = self.lists.popitem()
                self._slot(key)[key] = writer.addresses(rows), len(rows)
            table = writer.addresses([writer.append(slot) for slot in self.buckets])
            writer.finish(dict(root=str(self.root), identity=identity, graph=envelope,
                               hasHashes=bool(hashes), counts=self.counts, missing=self.missing,
                               table=table, buckets=len(self.buckets)))


def _budget():
    """Never let an uncommon whole-graph fallback expand a multi-gigabyte map."""
    raise PositionContextError('Position page budget exceeded', 413, 'position_graph_budget')


class _Selection:
    """Share a bounded page reader and row budget across both traversal directions."""

    def __init__(self, snapshot, manifest, pages):
        """Create a per-request reader pinned to the already checked page manifest."""
        self.directory = _Directory(pages)
        self.source = PageDirectory(snapshot, manifest=manifest, pinned=True)
        self.remaining = MAX_ROWS
        self.byte_budget = MAX_SELECTED_BYTES
        self.cache = {}

    def rows(self, kind, numbers):
        """Fetch only verified canonical rows. Reuse overlapping file and edge reads."""
        cache = self.cache
        needed = [n for n in numbers if (kind, n) not in cache]
        if len(needed) > self.remaining:
            _budget()
        self.remaining -= len(needed)
        for offset in range(0, len(needed), 32):
            batch = needed[offset:offset + 32]
            try:
                values = self.source.rows(kind, batch)
            except (OSError, IndexError, ValueError, KeyError, TypeError) as error:
                raise MappedIndexError('Invalid position page') from error
            for n, row in zip(batch, values, strict=True):
                self.byte_budget -= len(json.dumps(row, ensure_ascii=False).encode('utf-8'))
                if self.byte_budget < 0:
                    _budget()
                cache[kind, n] = _node_row(row) if kind == 'nodes' else row
        return [cache[kind, n] for n in numbers]

    def ordinal(self, key):
        """Resolve by exact raw ID before looking up incoming or outgoing rows."""
        if isinstance(key, str):
            return self.directory.get('n' + key)

    def __contains__(self, key):
        return self.ordinal(key) is not None

    def __getitem__(self, key):
        number = self.ordinal(key)
        if number is None:
            raise KeyError(key)
        return self.rows('nodes', [number])[0]

    def values(self):
        """Alias and callback scans require the complete set or an explicit refusal."""
        _budget()


class _Lists:
    """Read file rows in batches and fetch adjacent calls only as consumed."""

    def __init__(self, selection, prefix):
        self.selection = selection
        self.prefix = prefix

    def get(self, key, default=None):
        """Translate an ID to a list of ordinals without exposing the mmap."""
        selection = self.selection
        if self.prefix != 'f':
            number = selection.ordinal(key)
            if number is None:
                return default
            key = str(number)
        address = selection.directory.get(self.prefix + key)
        if address is None:
            return default
        table, count = address
        pages = selection.directory.pages
        if self.prefix == 'f':
            if count > MAX_ROWS:
                _budget()
            return selection.rows('nodes', [pages.address(table, i) for i in range(count)])
        return self._edges(pages, table, count)

    def _edges(self, pages, table, count):
        """Bound overfetch when callers stop at the first few examples."""
        for start in range(0, count, 16):
            numbers = [pages.address(table, i) for i in range(start, min(start + 16, count))]
            yield from self.selection.rows('edges', numbers)


@contextmanager
def read_ordinals(path, root, identity, snapshot, manifest):
    """Reject stale paging layouts before any source access."""
    with reading(path) as pages:
        info = pages.manifest
        if (info.get('identity') != identity or info.get('root') != str(root)
                or info.get('counts') != list(_totals(manifest))):
            raise MappedIndexError('Stale position directory')
        if (not isinstance(info.get('graph'), dict) or not isinstance(info['graph'].get('metadata'), dict)
                or type(info.get('hasHashes')) is not bool or type(info.get('missing')) is not int
                or type(info.get('buckets')) is not int or info['buckets'] < 1
                or type(info.get('table')) is not int or not 0 <= info['missing'] <= info['counts'][1]):
            raise MappedIndexError('Invalid position directory')
        nodes = _Selection(snapshot, manifest, pages)
        envelope = info['graph']
        if info['hasHashes']:
            envelope['metadata']['sourceFileHashes'] = _SourceHashes(nodes.directory)
        links = {'incoming': _Lists(nodes, 'i'), 'outgoing': _Lists(nodes, 'o')}
        yield PositionGraph(envelope, PositionLookup(root, nodes, links, info['missing'], _Lists(nodes, 'f')))
