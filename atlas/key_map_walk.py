"""Directed, level-by-level traversal of the enriched Atlas snapshot."""

from dataclasses import dataclass
import json

from .key_node_map import _STRUCTURAL
from .store import StoreError


VIEW_LIMIT = 120
MAX_DEPTH = VIEW_LIMIT - 1
EDGE_BUDGET = 1_000_000
_BATCH = 256


@dataclass(frozen=True)
class Walk:
    """Ordinals follow exploration order, including the root. Failures carry no partial path."""

    status: str
    ordinals: tuple[int, ...]


def _peers(db, frontier, direction):
    """Stream indexed neighbors in frontier order, including peers outside the viewport."""
    if direction == 'incoming':
        # The layout already deduplicated and excluded structural edges.
        query = """
            SELECT f.value,e.source FROM json_each(?) f
            CROSS JOIN incoming_edges e ON e.target=f.value
        """
        args = ()
    else:
        marks = ','.join('?' for _ in _STRUCTURAL)
        query = f"""
            SELECT f.value,e.target FROM json_each(?) f
            CROSS JOIN preview.edges e INDEXED BY edges_by_endpoints ON e.source=f.value
            WHERE e.source<>e.target AND json_extract(e.data,'$.relation') NOT IN ({marks})
        """
        args = _STRUCTURAL
    for offset in range(0, len(frontier), _BATCH):
        batch = json.dumps(frontier[offset:offset + _BATCH])
        yield from db.execute(query, (batch, *args))


def _route(parent, target):
    """Reconstruct only the winning chain, even for a wide search."""
    result = []
    while target is not None:
        result.append(target)
        target = parent[target]
    result.reverse()
    return Walk('found', tuple(result))


def walk(db, root, direction, depth, target=None):
    """Find a shortest directed path or a bounded neighborhood in edge units.

    Mark nodes at discovery, so cycles and competing predecessors cannot
    lengthen a route. At the depth boundary only an unseen neighbor proves
    that a longer route might exist. Never present a budget stop as absence.
    """
    for ordinal in (root, target):
        if ordinal is not None and not db.execute('SELECT 1 FROM positions WHERE ord=?', (ordinal,)).fetchone():
            raise StoreError('Узел отсутствует в этом снимке.', 404)
    if root == target:
        return Walk('found', (root,))
    frontier = [root]
    parent = {root: None}
    remaining = EDGE_BUDGET
    for distance in range(depth + 1):
        if not frontier or (distance == depth and target is None):
            break
        following = []
        for source, peer in _peers(db, frontier, direction):
            if not remaining:
                if target is None:
                    raise StoreError('Слишком много связей. Уменьшите глубину обхода.', 400)
                return Walk('budget-exhausted', ())
            remaining -= 1
            if peer in parent:
                continue
            if distance == depth:
                return Walk('depth-exhausted', ())
            parent[peer] = source
            if peer == target:
                return _route(parent, target)
            following.append(peer)
        frontier = following
    if target is not None:
        return Walk('no-path', ())
    return Walk('found', tuple(parent))
