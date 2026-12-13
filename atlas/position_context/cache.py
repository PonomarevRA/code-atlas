"""Private indexes bound to an immutable interactive view. Never retain checkout bytes."""

from dataclasses import dataclass
from pathlib import Path

from .graph import PositionGraph, adjacency, index
from .source import relative_name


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
