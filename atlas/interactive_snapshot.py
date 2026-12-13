"""One private read-only topology for interactive requests on large object manifests."""

from threading import Lock, Semaphore
from weakref import ref

from .health_payload_codec import FIELDS, MARKER
from .health_snapshot_overlay import apply_overlay
from .snapshot_objects import object_root, read_object

MAX_RETAINED_SOURCE_BYTES = 256 * 1024 * 1024


class InteractiveSnapshot:
    """Keep provenance and topology, reading full metrics only for the selected declaration."""

    def __init__(self, path):
        self.path = path
        self.collection = None
        self.graph = None

    def bind(self, collection, times, header):
        """Retain the validated original row coordinates and intern tables for one revision."""
        self.collection = collection
        self.times = times
        self.codec = header.get(MARKER)

    def reduce_node(self, node):
        """Preserve hash evidence and codec references for aggregate validation across all rows."""
        node.pop('documentationHealth', None)
        node.pop('healthCallFacts', None)
        for key in ('health', 'complexity'):
            data = node.get(key)
            if isinstance(data, dict):
                keep = ('sourceHash', 'sourceKind', *FIELDS) if key == 'health' else ('sourceHash', 'sourceKind')
                node[key] = {field: data[field] for field in keep if field in data}

    def _restore(self, index):
        """Reopen one checksummed chunk, using the tables validated on the first pass."""
        number, offset = self.collection['order'][index]
        chunk = self.collection['chunks'][number]
        reference = {key: chunk[key] for key in ('hash', 'bytes')}
        row = read_object(object_root(self.path), reference)[offset]
        node = row[0]
        if len(row) == 2 and 'healthMeasuredAt' in row[1]:
            node['health']['measuredAt'] = self.times[row[1]['healthMeasuredAt']]
        health = node.get('health')
        if self.codec is not None and isinstance(health, dict):
            for field in FIELDS:
                value = health.get(field)
                if isinstance(value, dict) and '$healthPayload' in value:
                    health[field] = self.codec['tables'][field][value['index']]
        apply_overlay({'nodes': [node]}, self.path)
        return node

    def for_description(self, node_id):
        """Restore the selected raw row, keeping semantic enrichment and original graph order."""
        if self.collection is None:
            return self.graph
        nodes = self.graph['nodes']
        # The description builder indexes by raw ID, with the last occurrence winning.
        for index in range(len(nodes) - 1, -1, -1):
            if nodes[index]['id'] != node_id:
                continue
            node = self._restore(index)
            if node['id'] != node_id:
                raise ValueError('Snapshot node order changed')
            for key in ('codeProjectFacts', 'semanticFacts'):
                if key in nodes[index]:
                    node[key] = nodes[index][key]
            result = nodes.copy()
            result[index] = node
            return {**self.graph, 'nodes': result}
        return self.graph


class InteractiveCache:
    """Allow one large retained projection across all temporary and permanent stores.

    Stores own their data. The process-wide coordinator holds only a weak reference
    to the last owner, so closing a private session immediately releases its entry.
    """

    _lock = Lock()
    _cold_slots = Semaphore(2)
    _owner = None

    def __init__(self):
        self.entry = None

    def get(self, identity, load):
        """Hits skip cold admission. The store coalesces misses by exact revision before entry."""
        with self._lock:
            if self.entry is not None and self.entry[0] == identity:
                return self.entry[1]
        with self._cold_slots:
            view = load()
        stamp = identity[2]
        # Legacy, paged and oversized graphs live only as long as their simultaneous readers.
        if view.collection is None or stamp[1] + stamp[3] > MAX_RETAINED_SOURCE_BYTES:
            return view
        with self._lock:
            previous = self._owner() if self._owner else None
            if previous is not None:
                previous.entry = None
            self.entry = identity, view
            InteractiveCache._owner = ref(self)
        return view
