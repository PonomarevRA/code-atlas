"""Paged, directed static calls for the As Git view of a verified snapshot."""
import json
from dataclasses import dataclass

from .store import StoreError

PAGE = 6
_CALL = "json_extract(e.data,'$.relation')='calls'"
# incoming_edges omits loops and contains other semantic relations. Always check
# the ordered pair in the preview, including for a method that calls itself.
_HAS_OUT = f"EXISTS (SELECT 1 FROM preview.edges e WHERE e.source=n.ord AND {_CALL})"
_HAS_IN = f"""EXISTS (
    SELECT 1 FROM incoming_edges i CROSS JOIN preview.edges e
    WHERE i.target=n.ord AND e.source=i.source AND e.target=i.target AND {_CALL}
)"""
_HAS_CALL = f"({_HAS_OUT} OR {_HAS_IN})"


def _node(row):
    """Return only declaration coordinates and identity. Ordinals are local to this snapshot."""
    ordinal, key, raw = row[:3]
    node = json.loads(raw)
    return {'ord': ordinal, 'id': key, 'label': str(node.get('label') or key)[:500],
            'file': str(node.get('file') or node.get('source_file') or '')[:1000],
            'line': node.get('line'), 'kind': str(node.get('kind') or '')[:80]}


def _starts(db):
    """Prefer well-connected symbols, with a fallback for sparse snapshots and pure recursion."""
    rows = db.execute(f"""
        WITH ranked AS (SELECT ord,score FROM positions ORDER BY score DESC,ord LIMIT 128)
        SELECT n.ord,n.id,n.data FROM ranked r JOIN preview.nodes n ON n.ord=r.ord
        WHERE {_HAS_CALL}
        ORDER BY ({_HAS_OUT} AND {_HAS_IN}) DESC,r.score DESC,n.ord LIMIT ?
    """, (PAGE,)).fetchall()
    if not rows:
        rows = db.execute(f"""
            SELECT n.ord,n.id,n.data FROM preview.edges e CROSS JOIN preview.nodes n
            WHERE {_CALL} AND n.ord=e.source LIMIT 1
        """).fetchall()
    return [_node(row) for row in rows]


def _search(db, query, offset):
    """Match literal Unicode names and paths. Rank exact names above snippets in stable order."""
    db.create_function('fold', 1, lambda value: str(value or '').casefold(), deterministic=True)
    rows = db.execute(f"""
        SELECT n.ord,n.id,n.data FROM preview.nodes n
        WHERE (instr(fold(json_extract(n.data,'$.label')), :q)>0
            OR instr(fold(coalesce(nullif(json_extract(n.data,'$.file'),''),
                                   json_extract(n.data,'$.source_file'))), :q)>0)
            AND {_HAS_CALL}
        ORDER BY trim(fold(json_extract(n.data,'$.label')),'.()')=:q DESC,n.ord
        LIMIT :size OFFSET :offset
    """, {'q': query.casefold(), 'offset': offset, 'size': PAGE + 1}).fetchall()
    return {'matches': [_node(row) for row in rows[:PAGE]], 'more': len(rows) > PAGE}


def _branch(db, ordinal, incoming, offset):
    """Group parallel calls by peer before paging and keep the evidence counts for that pair."""
    if incoming:
        # Include the root explicitly because the reverse index excludes self-edges.
        source = """(SELECT source FROM incoming_edges WHERE target=:root
                     UNION ALL SELECT :root) i CROSS JOIN preview.edges e
                     ON e.source=i.source AND e.target=:root"""
        remote = 'e.source'
        expandable = f'''{_HAS_IN} OR EXISTS (
            SELECT 1 FROM preview.edges e WHERE e.source=n.ord AND e.target=n.ord AND {_CALL}
        )'''
    else:
        source = 'preview.edges e'
        remote = 'e.target'
        expandable = _HAS_OUT
    condition = _CALL if incoming else f'e.source=:root AND {_CALL}'
    rows = db.execute(f"""
        WITH peers AS (
            SELECT {remote} AS peer,count(*) AS frequency,
                sum(json_extract(e.data,'$.confidence') IS 'EXTRACTED') AS extracted,
                sum(json_extract(e.data,'$.confidence') IS 'INFERRED') AS inferred
            FROM {source} WHERE {condition} GROUP BY {remote}
        ), page AS (
            SELECT *,count(*) OVER() AS total FROM peers
            ORDER BY frequency DESC,peer LIMIT :size OFFSET :offset
        )
        SELECT n.ord,n.id,n.data,p.frequency,p.extracted,p.inferred,p.total,({expandable})
        FROM page p JOIN preview.nodes n ON n.ord=p.peer ORDER BY p.frequency DESC,p.peer
    """, {'root': ordinal, 'offset': offset, 'size': PAGE}).fetchall()
    if offset and not rows:
        raise StoreError('Страница вызовов за пределами списка.', 400)
    return {'total': rows[0][6] if rows else 0, 'offset': offset,
            'items': [{**_node(row), 'count': row[3], 'extracted': row[4], 'inferred': row[5],
                       'expandable': bool(row[7])} for row in rows]}


@dataclass(frozen=True)
class CallMap:
    """One request against the existing key-map and attached preview, both read-only."""

    ordinal: int | None = None
    query: str = ''
    offset: int = 0
    incoming: int = 0
    outgoing: int = 0
    direction: str = 'both'

    def read(self, db, metadata):
        """Return either a search page or the requested sides of one call neighborhood."""
        result = {'analysisStatus': metadata.get('analysisStatus'), 'omittedEdges': metadata.get('omittedEdges', 0),
                  'pageSize': PAGE}
        if self.query.strip():
            return {**result, **_search(db, self.query.strip(), self.offset)}
        if self.ordinal is None:
            result['starts'] = _starts(db)
            if not result['starts']:
                return {**result, 'node': None}
            node = result['starts'][0]
        else:
            row = db.execute('SELECT ord,id,data FROM preview.nodes WHERE ord=?', (self.ordinal,)).fetchone()
            if row is None:
                raise StoreError('Узел не найден в снимке.', 404)
            node = _node(row)
        result['node'] = node
        for side in ('incoming', 'outgoing'):
            if self.direction in ('both', side):
                result[side] = _branch(db, node['ord'], side == 'incoming', getattr(self, side))
        return result
