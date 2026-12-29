"""Private indexes bound to an immutable interactive view. Never retain checkout bytes."""

from dataclasses import dataclass
import json
from pathlib import Path

from .graph import PositionGraph, adjacency, index
from .source import relative_name


MAX_POSITION_BYTES = 96 * 1024 * 1024
# Keep all language-specific declaration and binding inputs. Attribute lists
# can dwarf the method itself; provenance needs only their captured file hash.
_POSITION_FIELDS = (
    'id', 'file', 'source_file', 'kind', 'label', 'provider', '_callable_class',
    'line', 'source_line', 'column', 'endLine', 'startByte', 'endByte', 'endColumn',
    'memberFacts', 'callableFacts',
    'declarationFacts', 'fieldFacts', 'staticData', 'dataFacts', 'sourceFacts',
    'health', 'complexity', 'commentSource',
)


@dataclass(eq=False)
class PositionView:
    """Own only position rows and their lazy lookup, never the general snapshot."""
    graph: dict


def position_projection(graph, budget):
    """Build a position-only view of the verified graph or return None above budget bytes.

    Preserve all edges for raw record hashes, scan limits and dangling endpoints.
    Charge compact UTF-8 JSON in small batches to avoid a second graph-sized buffer.
    A miss leaves the ordinary one-request view and its validation rules intact.
    """
    remaining = min(budget, MAX_POSITION_BYTES)
    result = {key: graph[key] for key in ('metadata', 'snapshotId') if key in graph}
    result.update(nodes=[], edges=[])
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(',', ':'))
    remaining -= len(encoder.encode(result).encode('utf-8'))
    if remaining < 0:
        return None
    # Counting brackets on each batch slightly overcharges the cache. This
    # avoids granting space on a partial estimate or retaining a graph prefix.
    for key in ('nodes', 'edges'):
        rows = graph[key]
        for start in range(0, len(rows), 64):
            batch = rows[start:start + 64]
            if key == 'nodes':
                batch = [_position_node(node) for node in batch]
            remaining -= len(encoder.encode(batch).encode('utf-8'))
            if remaining < 0:
                return None
            result[key].extend(batch)
    return PositionView(result)


def _position_node(node):
    """Return the captured declaration fields used by source analyzers for one graph node."""
    selected = {key: node[key] for key in _POSITION_FIELDS if key in node}
    attributes = node.get('attributeFacts')
    if isinstance(attributes, dict):
        selected['attributeFacts'] = {key: attributes[key] for key in ('sourceKind', 'sourceHash')
                                      if key in attributes}
    return selected


@dataclass(frozen=True)
class PositionLookup:
    """Reference existing graph rows only, without retaining a request envelope."""
    root: Path
    nodes: dict
    adjacency: dict
    missing: int
    files: dict


def verified_revision(key, share, revision):
    """Batch exit checks without accepting a check begun before a reader finished.

    Followers of an in-progress check take a second pass together. The owner's
    token partitions these followers from previous and subsequent batches.
    """
    token = object()
    owner, stamp = share(('exit', key), lambda: (token, revision()))
    if owner is token:
        return stamp
    return share(('exit-followers', key, owner), revision)


def indexed_graph(root, graph, view, share):
    """Build one lookup per retained view and root, shared even during cold bursts.

    The cache lives on the topology itself so eviction releases its row references.
    File matching is lexical. The source reader still resolves paths and verifies
    checkout bytes for each request.
    """
    def prepare():
        """Preserve raw ordering, including absolute and separator aliases."""
        cached = getattr(view, 'position_lookup', None)
        if cached is not None and cached.root == root:
            return cached
        nodes = index(graph)
        links, missing = adjacency(graph, nodes, ('incoming', 'outgoing'))
        files = {}
        names = {}
        for node in nodes.values():
            raw = node.get('file') or node.get('source_file')
            if not isinstance(raw, str):
                continue
            if raw not in names:
                names[raw] = relative_name(root, raw)
            name = names[raw]
            if name is not None:
                files.setdefault(name, []).append(node)
        lookup = PositionLookup(root, nodes, links, missing, files)
        view.position_lookup = lookup
        return lookup

    lookup = share(('position-lookups', view, root), prepare)
    return PositionGraph(graph, lookup)
