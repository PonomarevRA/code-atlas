"""Small immutable source graph for architecture; heavy descriptions never enter its cache."""
from collections import OrderedDict
from hashlib import sha256
import json

from .grouping_cache import source_stamp
from .health_snapshot_overlay import overlay_stamp
from .semantic_overlay import semantic_stamp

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


class ArchitectureSnapshotCache:
    """Store-owned compact snapshots bounded by serialized bytes; guarded by ProjectStore.lock."""
    def __init__(self):
        self.entries = OrderedDict()

    def read(self, store, project_id, path):
        """Reuse the exact source/health/semantic revision without a full deepcopy under lock."""
        key = (project_id, str(path), tuple(source_stamp(path)), tuple(overlay_stamp(path)),
               semantic_stamp(path, store.mods))
        if key in self.entries:
            self.entries.move_to_end(key)
            return self.entries[key][0]
        graph = project_architecture_source(store._published_snapshot(project_id, path))
        graph['metadata']['architectureSourceRevision'] = sha256(repr(key).encode()).hexdigest()
        size = len(json.dumps(graph, ensure_ascii=False).encode())
        if size <= MAX_BYTES:
            self.entries[key] = graph, size
            while len(self.entries) > MAX_CONTEXTS or sum(item[1] for item in self.entries.values()) > MAX_BYTES:
                self.entries.popitem(last=False)
        return graph
