"""Small immutable source graph for architecture; heavy descriptions never enter its cache."""
from collections import OrderedDict
from hashlib import sha256
import json

from threading import Lock

from .health_payload_codec import FIELDS, MARKER
from .semantic_overlay import SemanticOverlayReader
from .store import StoreError

NODE_FIELDS = ('id', 'label', 'kind', 'file', 'source_file', 'line', 'source_location', 'codeProjectFacts')
EDGE_FIELDS = ('source', 'target', 'relation', 'source_file', 'source_location')
MAX_BYTES, MAX_CONTEXTS = 48 * 1024 * 1024, 4


def project_architecture_source(graph: dict) -> dict:
    """Keep ownership/topology fields read by architecture and infrastructure adapters.

    Captured codeProjectFacts remain shared read-only values; no parent graph is
    retained through them. Callers must not mutate this internal projection.
    """
    return {'nodes': [{key: node[key] for key in NODE_FIELDS if key in node} for node in graph.get('nodes', [])],
            'edges': [{key: edge[key] for key in EDGE_FIELDS if key in edge} for edge in graph.get('edges', [])],
            'metadata': {'snapshotId': graph.get('metadata', {}).get('snapshotId')}}


class _ArchitectureProjection:
    """Reduce only validated snapshot rows while retaining fields needed for overlay merging."""

    paged = False
    codec = False

    def bind(self, collection, times, header):
        """
        Detect interned health payloads in the verified object-store header.

        Args:
            collection: Reader-owned node order.
            times: Reader-owned health timestamps.
            header: Canonical graph header before codec validation.
        """
        self.codec = MARKER in header

    def _node(self, node):
        """
        Keep ownership and the health references required for aggregate validation.

        Args:
            node: A reader-owned canonical node.
        Returns:
            A compact row that preserves malformed references for the codec to reject.
        """
        row = {key: node[key] for key in NODE_FIELDS if key in node}
        health = node.get('health')
        if self.codec and isinstance(health, dict):
            for field in FIELDS:
                value = health.get(field)
                if isinstance(value, dict) and '$healthPayload' in value:
                    row.setdefault('health', {})[field] = value
        return row

    def reduce_node(self, node):
        """
        Release cold object-store fields after full logical size verification.

        Args:
            node: Owned node dictionary, updated in place without mutating shared project facts.
        """
        row = self._node(node)
        node.clear()
        node.update(row)

    def project_page(self, manifest, header, key, batch):
        """
        Reduce each page before the decoder appends it to the result.

        Args:
            manifest: Validated page directory.
            header: Snapshot metadata including any health codec.
            key: Collection name, nodes or edges.
            batch: Verified reader-owned page in original order.
        """
        self.paged = True
        self.codec = MARKER in header
        if key == 'nodes':
            for index, node in enumerate(batch):
                batch[index] = self._node(node)
        else:
            # Semantic edges are deduplicated against the captured call-site coordinates.
            fields = (*EDGE_FIELDS, 'callSite')
            for index, edge in enumerate(batch):
                batch[index] = {field: edge[field] for field in fields if field in edge}


def _load(store, path):
    """
    Build the architecture topology without retaining a full published graph.

    Args:
        store: Project store providing canonical validation and semantic provider settings.
        path: Pinned canonical snapshot document.
    Returns:
        Private topology containing only the fields used by architecture adapters.
    Raises:
        StoreError: The snapshot cannot be read or fails integrity checks.
    """
    projection = _ArchitectureProjection()
    graph = store._read_graph(path, projection=projection)
    graph['metadata']['snapshotId'] = path.parent.name
    # Health overlays only affect fields absent from this view. Their stamp still
    # invalidates the cache. A local semantic reader owns all temporary state.
    effective = SemanticOverlayReader().project(graph, path, store.mods)
    if not projection.paged:
        return project_architecture_source(effective)
    # Discard validation and merge inputs in place to avoid duplicating millions of rows.
    for node in effective['nodes']:
        node.pop('health', None)
        node.pop('semanticFacts', None)
    for index, edge in enumerate(effective['edges']):
        if 'semanticEvidence' in edge or 'semanticOnly' in edge:
            effective['edges'][index] = {key: edge[key] for key in EDGE_FIELDS if key in edge}
        else:
            edge.pop('callSite', None)
    return {'nodes': effective['nodes'], 'edges': effective['edges'], 'metadata': {'snapshotId': path.parent.name}}


def _cache_bytes(graph):
    """
    Bound retention by UTF-8 bytes without serializing an entire large graph.

    Args:
        graph: Completed architecture projection.
    Returns:
        Serialized size or an over-budget sentinel when retention is excluded.
    """
    # Even the dictionaries alone would exceed the memory budget at this row count.
    if len(graph['nodes']) + len(graph['edges']) > MAX_BYTES // 128:
        return MAX_BYTES + 1
    empty = {'nodes': [], 'edges': [], 'metadata': graph['metadata']}
    size = len(json.dumps(empty, ensure_ascii=False).encode())
    for key in ('nodes', 'edges'):
        rows = graph[key]
        for offset in range(0, len(rows), 256):
            chunk = json.dumps(rows[offset:offset + 256], ensure_ascii=False).encode()
            # Remove the outer brackets once. Each following pair replaces a comma and space.
            size += len(chunk) - (0 if offset else 2)
            if size > MAX_BYTES:
                return size
    return size


class ArchitectureSnapshotCache:
    """Share in-flight projections and retain only a bounded set of immutable results."""

    def __init__(self):
        """
        Create store-local LRU state. Cold decodes serialize independently of cache hits.
        """
        self.entries = OrderedDict()
        self._lock = Lock()
        self._cold = Lock()

    @staticmethod
    def key(store, project_id, path):
        """
        Pin the source objects, document identity and all overlay inputs.

        Args:
            store: Host providing the validated source and overlay stamp.
            project_id: Registered repository identifier.
            path: Canonical document selected under the registry lock.
        Returns:
            Immutable identity for cache lookup, concurrent sharing and provenance.
        Raises:
            StoreError: A pinned input disappeared or failed validation.
        """
        try:
            info = path.stat()
        except OSError as error:
            raise StoreError('Снимок карты недоступен.', 409) from error
        return project_id, path, info.st_dev, info.st_ino, info.st_ctime_ns, store._search_stamp(path)

    def read(self, store, key):
        """
        Read one private topology outside the registry lock and coalesce concurrent misses.

        Args:
            store: Project store owning the singleflight registry.
            key: Pinned architecture input identity.
        Returns:
            Borrowed read-only graph for trusted architecture consumers.
        Raises:
            StoreError: Inputs changed or failed validation.
        """
        with self._lock:
            if key in self.entries:
                self.entries.move_to_end(key)
                return self.entries[key][0]

        def build():
            """
            Serialize cold work and recheck the inputs before admitting a cache entry.
            """
            project_id, path = key[:2]
            with self._cold:
                with self._lock:
                    if key in self.entries:
                        return self.entries[key][0]
                graph = _load(store, path)
                graph['metadata']['architectureSourceRevision'] = sha256(repr(key).encode()).hexdigest()
                size = _cache_bytes(graph)
                if key != self.key(store, project_id, path):
                    raise StoreError('Карта изменилась во время загрузки. Повторите запрос.', 409)
                if size <= MAX_BYTES:
                    with self._lock:
                        self.entries[key] = graph, size
                        while len(self.entries) > MAX_CONTEXTS or sum(item[1] for item in self.entries.values()) > MAX_BYTES:
                            self.entries.popitem(last=False)
                return graph

        return store._search_pages.share(('architecture', key), build)
