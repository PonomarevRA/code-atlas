"""One private read-only topology for interactive requests on large object manifests."""

from threading import Lock, Semaphore
from weakref import ref

from .health_payload_codec import FIELDS, MARKER
from .health_snapshot_overlay import apply_overlay
from .snapshot_objects import object_root, read_object

MAX_RETAINED_SOURCE_BYTES = 256 * 1024 * 1024
# Two mid-sized manifests may alternate between preview and final impact frames.
# Keep the single-view ceiling and bound their combined logical size separately.
MAX_PAIR_SOURCE_BYTES = 288 * 1024 * 1024


class InteractiveSnapshot:
    """Keep provenance and topology, reading full metrics only for the selected declaration."""

    def __init__(self, path, *, catalog_only=False):
        self.path = path
        self.catalog_only = catalog_only
        self.collection = None
        self.paged = False
        self.graph = None
        self.base_graph = None

    def bind(self, collection, times, header):
        """Retain the validated original row coordinates and intern tables for one revision."""
        self.collection = collection
        self.times = times
        self.codec = header.get(MARKER)

    def project_page(self, manifest, header, key, batch):
        """Keep verified page references for single-row restoration, never one offset per node."""
        if key == 'nodes':
            self.paged = True
            self.collection = manifest['nodes']
            self.codec = header.get(MARKER)
            for node in batch:
                self.reduce_node(node)
                if self.catalog_only:
                    # Registrations use project evidence, Roslyn names and file coordinates.
                    for field in ('attributeFacts', 'htmlFacts', 'callableFacts', 'reviewDeclaration'):
                        node.pop(field, None)
        elif self.catalog_only:
            # Browser references, mediator owners and semantic deduplication need these endpoints.
            for index, edge in enumerate(batch):
                batch[index] = {k: edge[k] for k in ('source', 'target', 'relation', 'callSite') if k in edge}

    def reduce_node(self, node):
        """Preserve hash evidence and codec references for aggregate validation across all rows."""
        node.pop('documentationHealth', None)
        node.pop('healthCallFacts', None)
        for key in ('health', 'complexity'):
            data = node.get(key)
            if isinstance(data, dict):
                keep = ('sourceHash', 'sourceKind', *FIELDS) if key == 'health' else ('sourceHash', 'sourceKind')
                node[key] = {field: data[field] for field in keep if field in data}

    def _restore_row(self, index):
        """Locate the original row, including pages split short by the byte limit."""
        if self.paged:
            for page in self.collection:
                if index < page['count']:
                    reference = {key: page[key] for key in ('hash', 'bytes')}
                    return read_object(object_root(self.path), reference)[index]
                index -= page['count']
            raise IndexError('Unknown snapshot row')
        number, offset = self.collection['order'][index]
        chunk = self.collection['chunks'][number]
        reference = {key: chunk[key] for key in ('hash', 'bytes')}
        row = read_object(object_root(self.path), reference)[offset]
        node = row[0]
        if len(row) == 2 and 'healthMeasuredAt' in row[1]:
            node['health']['measuredAt'] = self.times[row[1]['healthMeasuredAt']]
        return node

    def _restore(self, index):
        """Rehydrate one verified declaration with its full health and overlay."""
        node = self._restore_row(index)
        health = node.get('health')
        if self.codec is not None and isinstance(health, dict):
            for field in FIELDS:
                value = health.get(field)
                if isinstance(value, dict) and '$healthPayload' in value:
                    health[field] = self.codec['tables'][field][value['index']]
        apply_overlay({'nodes': [node]}, self.path)
        return node

    def for_description(self, node_id):
        """Restore selected rows once, retaining semantic enrichment and graph order."""
        if self.collection is None:
            return self.graph
        pending = set(node_id) if isinstance(node_id, tuple) else {node_id}
        nodes = self.graph['nodes']
        result = None
        # The description builder indexes by raw ID, with the last occurrence winning.
        for index in range(len(nodes) - 1, -1, -1):
            identity = nodes[index]['id']
            if identity not in pending:
                continue
            node = self._restore(index)
            if node['id'] != identity:
                raise ValueError('Snapshot node order changed')
            for key in ('codeProjectFacts', 'semanticFacts'):
                if key in nodes[index]:
                    node[key] = nodes[index][key]
            if result is None:
                result = nodes.copy()
            result[index] = node
            pending.remove(identity)
            if not pending:
                break
        return self.graph if result is None else {**self.graph, 'nodes': result}


class InteractiveCache:
    """Retain at most two compact projections in one store across the entire process.

    Stores own their data. The process-wide coordinator holds only a weak reference
    to the last owner, so closing a private session immediately releases its entry.
    """

    _lock = Lock()
    _cold_slots = Semaphore(2)
    _owner = None

    def __init__(self):
        self.entry = None
        self._secondary = None

    def clear(self):
        """Release both views at maintenance and store shutdown."""
        with self._lock:
            self.entry = self._secondary = None

    @staticmethod
    def _size(identity):
        """Charge logical graph bytes plus any health overlay, never compressed file size."""
        stamp = identity[2]
        return stamp[1] + stamp[3]

    def get(self, identity, load, *, position_only=False):
        """Return the cached revision or load a view scoped to the requested reader.

        Charge its original source size when pairing entries, so a large position
        projection occupies the single active slot even if its retained rows fit.
        """
        if position_only:
            # A description may need layout or full facts omitted by the position reader.
            identity = (*identity, 'position')
        with self._lock:
            if self._secondary is not None and self._secondary[0] == identity:
                self.entry, self._secondary = self._secondary, self.entry
            if self.entry is not None and self.entry[0] == identity:
                return self.entry[1]
        with self._cold_slots:
            view = load()
        size = self._size(identity)
        if view.paged or view.collection is None:
            return view
        if size > MAX_RETAINED_SOURCE_BYTES:
            if not position_only:
                return view
            from .position_context.cache import position_projection
            projection = position_projection(view.graph, MAX_RETAINED_SOURCE_BYTES)
            if projection is None:
                return view
            view = projection
        with self._lock:
            previous = self._owner() if self._owner else None
            if previous is not None and previous is not self:
                previous.entry = previous._secondary = None
            # A new revision replaces the old one for this project. A third
            # project evicts the least recently used of the other two.
            for candidate in (self.entry, self._secondary):
                if (candidate is not None and candidate[0][0] != identity[0]
                        and self._size(candidate[0]) + size <= MAX_PAIR_SOURCE_BYTES):
                    self._secondary = candidate
                    break
            else:
                self._secondary = None
            self.entry = identity, view
            InteractiveCache._owner = ref(self)
        return view
