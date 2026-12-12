"""Bounded in-memory search inputs for large snapshots. Never retain the full graph."""

import json
import zlib
from dataclasses import dataclass

from .agent_views import search_nodes
from .fact_search_index import build_fact_index


MAX_ROWS = 120_000
MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_PACKED_BYTES = 6 * 1024 * 1024


def _row(node):
    """Keep lexical coordinates and only the extra fields used for captions and route hints."""
    row = {key: node[key] for key in ('id', 'label', 'kind', 'file', 'source_file', 'line') if key in node}
    if node.get('kind') == 'markup':
        row['htmlFacts'] = {'tag': node.get('htmlFacts', {}).get('tag')}
    entries = node.get('entrypointFacts')
    if isinstance(entries, list):
        row['entrypointFacts'] = [
            {'kind': 'http', 'route': item.get('route')} for item in entries[:20]
            if isinstance(item, dict) and item.get('kind') == 'http'
        ]
    return row


@dataclass(frozen=True)
class CompactSearchIndex:
    """One exact compact projection per store, keyed by snapshot and all overlay revisions."""

    identity: tuple
    packed: bytes
    facts: tuple

    def search(self, query, limit, excluded):
        """Use the ordinary ranking and coverage logic with fresh, response-owned rows."""
        graph = json.loads(zlib.decompress(self.packed))
        return search_nodes(graph, query, limit, excluded, load_fact_index=lambda: self.facts)


def build_compact_index(identity, graph):
    """Return a complete index or None to fall back to the original search without losing matches.

    Folded facts have their own 16 MiB budget. Stream coordinates through a compressor
    in batches so an oversized map never needs a second full copy during admission.
    """
    nodes = graph['nodes']
    if len(nodes) > MAX_ROWS:
        return None
    facts = build_fact_index(graph)
    if facts is None:
        return None
    metadata = graph['metadata']
    header = {key: metadata[key] for key in ('snapshotId', 'htmlPreviewText', 'analysisDiagnostics',
                                              'analysisMods') if key in metadata}
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(',', ':'))
    prefix = b'{"metadata":' + encoder.encode(header).encode() + b',"nodes":['
    if len(prefix) + 2 > MAX_JSON_BYTES:
        return None
    compressor = zlib.compressobj(level=1)
    packed = bytearray(compressor.compress(prefix))
    size = len(prefix) + 2
    for start in range(0, len(nodes), 256):
        rows = [_row(node) for node in nodes[start:start + 256]]
        block = encoder.encode(rows)[1:-1].encode()
        size += len(block) + bool(start)
        if size > MAX_JSON_BYTES:
            return None
        if start:
            packed.extend(compressor.compress(b','))
        packed.extend(compressor.compress(block))
        if len(packed) > MAX_PACKED_BYTES:
            return None
    packed.extend(compressor.compress(b']}'))
    packed.extend(compressor.flush())
    if len(packed) > MAX_PACKED_BYTES:
        return None
    return CompactSearchIndex(identity, bytes(packed), facts)
