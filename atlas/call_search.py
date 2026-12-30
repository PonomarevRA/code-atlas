"""Bounded search plans for immutable As Git previews, with a direct fallback."""

from collections import OrderedDict
from hashlib import sha256
import sqlite3
from threading import Lock
from time import perf_counter_ns

from .call_map import PAGE, _HAS_CALL, _node, _search


# An estimate, not a deadline. A cold search never pays for a second representation.
_MIN_ROWS = 10_000
_MAX_PAGES = 32
_MAX_BYTES = 12 << 20


def _coordinates(db):
    """Use exactly the direct reader's endpoint predicate, including asymmetric indexes."""
    for ordinal, label, path in db.execute(f"""
        SELECT n.ord, json_extract(n.data,'$.label'),
               coalesce(nullif(json_extract(n.data,'$.file'),''),json_extract(n.data,'$.source_file'))
        FROM preview.nodes n WHERE {_HAS_CALL} ORDER BY n.ord
    """):
        yield ordinal, str(label or '').casefold(), str(path or '').casefold()


def _compile(db, budget):
    """Stream from the pinned transaction. Build no file and expose no partial table."""
    index = sqlite3.connect(':memory:', check_same_thread=False)
    try:
        index.execute('PRAGMA temp_store=MEMORY')
        size = index.execute('PRAGMA page_size').fetchone()[0]
        index.execute(f'PRAGMA max_page_count={max(1, budget // size)}')
        index.execute('CREATE TABLE endpoints(ord INTEGER PRIMARY KEY, label TEXT, file TEXT)')
        index.executemany('INSERT INTO endpoints VALUES(?,?,?)', _coordinates(db))
        index.commit()
        pages = index.execute('PRAGMA page_count').fetchone()[0]
        return index, pages * size, index.total_changes
    except Exception:
        index.close()
        raise


def _lookup(index, needle, offset):
    """Order equal names by snapshot ordinal before taking an extra row for pagination."""
    rows = index.execute("""
        SELECT ord FROM endpoints WHERE instr(label,:q)>0 OR instr(file,:q)>0
        ORDER BY trim(label,'.()')=:q DESC,ord LIMIT :size OFFSET :offset
    """, dict(q=needle, size=PAGE + 1, offset=offset)).fetchall()
    return tuple(row[0] for row in rows[:PAGE]), len(rows) > PAGE


def _hydrate(db, page, trace):
    """Only hydrate rows of this page. Missing rows invalidate the cached result."""
    ordinals, more = page
    if not ordinals:
        return dict(matches=[], more=more)
    marks = ','.join('?' for _ in ordinals)
    rows = {}
    for row in db.execute(f'SELECT ord,id,data FROM preview.nodes WHERE ord IN ({marks})', ordinals):
        if not rows and trace is not None:
            trace.first_row()
        rows[row[0]] = _node(row)
    if len(rows) != len(ordinals):
        raise LookupError('Call endpoint no longer exists')
    return dict(matches=[rows[key] for key in ordinals], more=more)


class CallSearch:
    """Keep one bounded projection per map service. Never serialize unrelated readers."""

    def __init__(self, budget=_MAX_BYTES):
        """Hold ordinals only in the page cache. User queries never become stored text."""
        self.lock = Lock()
        self.budget = budget
        self.index = None
        self.identity = None
        self._reset(None)

    def _reset(self, identity):
        """Invalidate the ordinal namespace and all prior cost observations together."""
        if self.index is not None:
            self.index.close()
        self.index = None
        self.identity = identity
        self.pages = OrderedDict()
        self.direct_ms = 0.0
        self.size = self.rows = 0
        self.disabled = False

    def read(self, db, metadata, identity, query, offset, trace):
        """Competing requests may use their own verified snapshot while an index builds."""
        if not self.lock.acquire(blocking=False):
            if trace is not None:
                trace.plan['decision'] = 'busy'
            return _search(db, query, offset, trace)
        try:
            scope = (identity, metadata['snapshotId'])
            if self.identity != scope:
                self._reset(scope)
            return self._page(db, metadata, query, offset, trace)
        finally:
            self.lock.release()

    def _page(self, db, metadata, query, offset, trace):
        """Choose a cached page, an amortized projection, or a single direct scan."""
        needle = query.casefold()
        key = (sha256(needle.encode()).digest(), offset)
        page = self.pages.get(key)
        plan = trace.plan if trace is not None else {}
        try:
            if page is not None:
                self.pages.move_to_end(key)
                plan.update(strategy='page-cache', decision='repeat')
                return _hydrate(db, page, trace)
            self._consider(db, metadata, plan)
            if self.index is not None:
                page = _lookup(self.index, needle, offset)
                plan.update(strategy='compact', indexBytes=self.size, candidateRows=self.rows)
                result = _hydrate(db, page, trace)
        except (sqlite3.Error, LookupError, MemoryError):
            # A failed optimization is not evidence of an empty page.
            self._reset(self.identity)
            self.disabled = True
            plan.update(strategy='direct', decision='fallback')
        if self.index is None:
            start = perf_counter_ns()
            result = _search(db, query, offset, trace)
            self.direct_ms += (perf_counter_ns() - start) / 1e6
            page = (tuple(row['ord'] for row in result['matches']), result['more'])
        self.pages[key] = page
        if len(self.pages) > _MAX_PAGES:
            self.pages.popitem(last=False)
        return result

    def _consider(self, db, metadata, plan):
        """Compare prior distinct scan time with a conservative per-node build estimate."""
        nodes = metadata.get('nodeCount') or 0
        # Local cold-build samples for this projection are measured in microseconds per node.
        estimate_ms = nodes * 0.003
        plan.update(estimatedBuildMs=estimate_ms, previousScanMs=self.direct_ms)
        if self.index is not None:
            plan['decision'] = 'ready'
        elif self.disabled or nodes < _MIN_ROWS or not self.budget:
            plan['decision'] = 'ineligible'
        elif len(self.pages) < 2 or self.direct_ms < estimate_ms:
            plan['decision'] = 'cold'
        else:
            start = perf_counter_ns()
            self.index, self.size, self.rows = _compile(db, self.budget)
            plan.update(decision='amortize', buildMs=(perf_counter_ns() - start) / 1e6)
