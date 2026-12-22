"""Compute outgoing reachability against a captured snapshot, once per focus."""

from functools import lru_cache

from .key_map_layout import attach_preview
from .key_node_map import _STRUCTURAL
from .progressive_map import _read_connection


@lru_cache(maxsize=3)
def read_dependencies(layout, preview, identity, root):
    """Return a compact ordinal mask and containing blocks from a cycle-safe traversal."""
    with _read_connection(layout) as db:
        db.execute('PRAGMA temp_store=FILE')
        attach_preview(db, preview)
        maximum = db.execute('SELECT coalesce(max(ord),-1) FROM positions').fetchone()[0]
        nodes = bytearray(maximum + 1)
        blocks = set()
        total = 0
        exclusions = ','.join('?' for _ in _STRUCTURAL)
        rows = db.execute(f"""
            WITH RECURSIVE reached(ord) AS (
                SELECT ord FROM positions WHERE ord=?
                UNION
                SELECT e.target FROM reached r CROSS JOIN preview.edges e ON e.source=r.ord
                WHERE json_extract(e.data,'$.relation') NOT IN ({exclusions})
            )
            SELECT r.ord,f.id,a.id,a.parent FROM reached r
            JOIN positions p ON p.ord=r.ord
            JOIN blocks f ON f.id=p.file JOIN blocks a ON a.id=f.parent
        """, (root, *_STRUCTURAL))
        for ordinal, file, area, project in rows:
            nodes[ordinal] = 1
            blocks.update((file, area, project))
            total += 1
    return nodes, blocks, max(0, total - 1)
