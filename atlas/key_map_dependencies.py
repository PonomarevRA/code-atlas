"""Compute directed reachability against a captured snapshot, once per focus."""

from dataclasses import dataclass
from functools import lru_cache
from itertools import pairwise
import json
from typing import Literal

from .key_map_layout import attach_preview
from .key_node_map import _STRUCTURAL
from .key_map_walk import MAX_DEPTH, VIEW_LIMIT, walk
from .progressive_map import _read_connection


DependencyDirection = Literal['incoming', 'outgoing']


@dataclass(frozen=True)
class DependencyFocus:
    """Cache an ordinal mask and only the small sequence needed for a separate view."""

    mask: bytearray
    blocks: set
    count: int
    ordinals: tuple
    status: str = 'found'
    pairs: frozenset | None = None
    block_pairs: frozenset | None = None

    def includes(self, source, target):
        """A path must not light up chords or return edges of a cycle."""
        if self.pairs is not None:
            return (source, target) in self.pairs
        return self.mask[source] and self.mask[target]


def _bounded_focus(db, mask, root, direction, depth, target):
    """Project the selected symbols onto the same three levels as the full traversal."""
    result = walk(db, root, direction, depth if depth is not None else MAX_DEPTH, target)
    blocks = set()
    owners = {}
    for offset in range(0, len(result.ordinals), 512):
        rows = db.execute("""
            SELECT p.ord,f.id,a.id,a.parent FROM json_each(?) r
            CROSS JOIN positions p ON p.ord=r.value
            JOIN blocks f ON f.id=p.file JOIN blocks a ON a.id=f.parent
        """, (json.dumps(result.ordinals[offset:offset+512]),))
        for ordinal, *ancestors in rows:
            mask[ordinal] = 1
            blocks.update(ancestors)
            if target is not None:
                owners[ordinal] = ancestors
    pairs = block_pairs = None
    if target is not None:
        route = result.ordinals if direction == 'outgoing' else result.ordinals[::-1]
        pairs = frozenset(pairwise(route))
        # Aggregate links are undirected and keyed by increasing block ID.
        block_pairs = frozenset((min(a, b), max(a, b)) for u, v in pairs
                                for a, b in zip(owners[u], owners[v]) if a != b)
    order = result.ordinals if len(result.ordinals) <= VIEW_LIMIT else ()
    return DependencyFocus(mask, blocks, max(0, len(result.ordinals)-1), order,
                           result.status, pairs, block_pairs)


@lru_cache(maxsize=3)
def read_dependencies(layout, preview, identity, root, direction: DependencyDirection = 'outgoing',
                      depth=None, target=None):
    """
    Trace semantic edges from root in one direction, visiting each ordinal once.

    Args:
        layout: Published spatial index with prefiltered incoming edges.
        preview: Read-only graph index for outgoing edges.
        identity: Snapshot and layout revision, part of the cache key.
        root: Starting ordinal, included when present in the layout.
        direction: Follow dependencies (outgoing) or dependents (incoming).
        depth: Maximum hops. Omit for unrestricted reachability.
        target: Optional ordinal for one shortest route of up to 119 hops.
    Returns:
        Shared ordinal mask, containing block IDs and distinct count excluding root.
        An unknown root yields an empty unrestricted selection. Treat cached values as read-only.
    Raises:
        StoreError: A bounded or path query references a missing endpoint, or a
            bounded neighborhood exceeds the scan budget.
    """
    with _read_connection(layout) as db:
        db.execute('PRAGMA temp_store=FILE')
        if direction == 'incoming':
            step = 'SELECT e.source FROM reached r CROSS JOIN incoming_edges e ON e.target=r.ord'
            parameters = (root,)
        else:
            attach_preview(db, preview)
            exclusions = ','.join('?' for _ in _STRUCTURAL)
            step = f"""
                SELECT e.target FROM reached r CROSS JOIN preview.edges e ON e.source=r.ord
                WHERE json_extract(e.data,'$.relation') NOT IN ({exclusions})
            """
            parameters = (root, *_STRUCTURAL)
        maximum = db.execute('SELECT coalesce(max(ord),-1) FROM positions').fetchone()[0]
        nodes = bytearray(maximum + 1)
        if target is not None or depth is not None:
            return _bounded_focus(db, nodes, root, direction, depth, target)
        blocks = set()
        order = []
        total = 0
        # UNION breaks cycles. Start each lookup from the frontier so a small
        # selection does not scan all edges or all positions in the snapshot.
        rows = db.execute(f"""
            WITH RECURSIVE reached(ord) AS (
                SELECT ord FROM positions WHERE ord=?
                UNION
                {step}
            )
            SELECT r.ord,f.id,a.id,a.parent FROM reached r
            CROSS JOIN positions p ON p.ord=r.ord
            JOIN blocks f ON f.id=p.file JOIN blocks a ON a.id=f.parent
        """, parameters)
        for ordinal, file, area, project in rows:
            nodes[ordinal] = 1
            blocks.update((file, area, project))
            total += 1
            if total <= VIEW_LIMIT:
                order.append(ordinal)
    return DependencyFocus(nodes, blocks, max(0, total - 1), tuple(order) if total <= VIEW_LIMIT else ())
