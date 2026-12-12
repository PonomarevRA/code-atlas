"""Opt-in similarity navigation over the captured map. Never synthesize dependency edges."""
from collections import OrderedDict
from copy import deepcopy
from heapq import nsmallest
import json
from threading import Lock

from .hnsw import HnswIndex, similarity
from .mcp_response_budget import bound_list_response
from .progressive_map import ProgressiveMap, _normalized_source_path, _read_overview, _source_identity
from .store import StoreError

_MAX_ITEMS = 10_000
_MAX_TEXT = 4_000_000
_MIN_INDEX = 512
_PATH = "coalesce(nullif(json_extract(data,'$.file'),''), json_extract(data,'$.source_file'))"
# Prefer replacing a previous symbol list over rebuilding either parent index.
_CACHE = OrderedDict()
_LOCK = Lock()


def _projects(db, snapshot):
    """Reuse the verified inventory including captured ownership and ambiguous groups."""
    _, overview = _read_overview(db, snapshot)
    for project in overview['codeProjects']:
        name = project.get('label') or project['id']
        path = project.get('path') or ''
        yield {'codeProjectId': project['id'], 'label': name, 'path': path,
               'fileCount': project.get('fileCount', 0)}, f'{name} {path}'


def _files(db, owner, spans):
    """Collect ordinal bounds in first-occurrence order during the file inventory read."""
    sql = f'SELECT {_PATH}, min(ord), max(ord) FROM nodes WHERE project=? GROUP BY 1 ORDER BY min(ord)'
    for raw, first, last in db.execute(sql, (owner,)):
        path = _normalized_source_path(raw)
        if not path:
            continue
        if path in spans:
            # Legacy separators can split a single file across several SQL groups.
            start, end = spans[path]
            spans[path] = (min(first, start), max(last, end))
            continue
        spans[path] = (first, last)
        name = path.rsplit('/', 1)[-1]
        yield {'codeProjectId': owner, 'file': path, 'label': name}, f'{name} {path}'


def _symbols(db, owner, path, span):
    """Read a bounded range when available, still checking ownership and normalized paths."""
    sql = f'SELECT ord,id,community,data,{_PATH} FROM nodes WHERE project=?'
    args = [owner]
    if span is not None:
        sql += ' AND ord BETWEEN ? AND ?'
        args.extend(span)
    sql += f' AND instr({_PATH},?)>0 ORDER BY ord'
    args.append(path.rsplit('/', 1)[-1])
    for ordinal, node_id, group, data, raw in db.execute(sql, args):
        if _normalized_source_path(raw) != path:
            continue
        node = json.loads(data)
        if node.get('kind') == 'file':
            continue
        name = node.get('label') or node_id
        yield {'codeProjectId': owner, 'file': path, 'label': name, 'id': node_id,
               'line': node.get('line'), 'kind': node.get('kind'), 'groupId': group,
               '_ordinal': ordinal}, name.lstrip('.').removesuffix('()')


def _page_offset(db, row):
    """Resolve the rank in the same project and group ordering as /map-group."""
    args = [row['codeProjectId'], row.pop('_ordinal')]
    sql = 'SELECT count(*) FROM nodes WHERE project=? AND ord<?'
    if row['groupId'] is not None:
        sql += ' AND community=?'
        args.append(row['groupId'])
    return db.execute(sql, args).fetchone()[0]


class _Catalog:
    """Immutable candidate set with an optional HNSW graph and exact-name lookup."""

    def __init__(self, items, *, use_graph, spans):
        """Bound retained strings and fall back to a scan for small or high-entropy scopes."""
        self.rows = []
        self.labels = []
        self.names = {}
        self._recent = OrderedDict()
        self._lock = Lock()
        self.cut = False
        length = 0
        for row, title in items:
            length += len(title)
            if len(self.rows) >= _MAX_ITEMS or length > _MAX_TEXT:
                self.cut = True
                break
            self.names.setdefault(row['label'].casefold(), []).append(len(self.rows))
            self.rows.append(row)
            self.labels.append(title)
        # A truncated inventory may have missed later aliases for the same path.
        self.spans = {} if self.cut else spans
        self.index = None
        if use_graph and len(self.rows) >= _MIN_INDEX:
            try:
                self.index = HnswIndex(self.labels)
            except ValueError:
                # The vocabulary or bit-vector budget was exceeded. Keep bounded exact ranking.
                self.index = None

    def _rank(self, query, limit):
        """Preserve exact labels and refine the shortlist using the display name."""
        exact = self.names.get(query.casefold(), ())
        if len(exact) >= limit:
            return [(-1.0, i) for i in exact[:limit]]
        if self.index is None:
            candidates = {i: similarity(query, title) for i, title in enumerate(self.labels)}
        else:
            candidates = dict(self.index.search(query, limit=max(64, limit), ef=max(64, limit)))
            for i in exact:
                candidates[i] = 1.0
            if not candidates:
                candidates = dict.fromkeys(range(min(limit, len(self.rows))), 0.0)

        def rank(i):
            """Break equal scores in the persisted inventory order."""
            name = self.rows[i]['label']
            if name.casefold() == query.casefold():
                return -1.0, i
            return -max(similarity(query, name), candidates[i]), i

        return nsmallest(limit, map(rank, candidates))

    def ranked(self, db, query, limit):
        """Resolve page positions once per bounded ranking in this immutable scope."""
        key = (query, limit)
        with self._lock:
            if key in self._recent:
                self._recent.move_to_end(key)
                return [row.copy() for row in self._recent[key]]

        # The request flight already excludes duplicate work. Other queries can
        # rank and read their own SQLite connections without holding the LRU lock.
        matches = []
        for score, index in self._rank(query, limit):
            row = dict(self.rows[index], score=round(-score, 5))
            if '_ordinal' in row:
                row['groupOffset'] = _page_offset(db, row)
            matches.append(row)
        with self._lock:
            self._recent[key] = matches
            if len(self._recent) > 32:
                self._recent.popitem(last=False)
        return [row.copy() for row in matches]


def _cached(key):
    """Look up only a fully built catalog for this document and scope."""
    with _LOCK:
        catalog = _CACHE.get(key)
        if catalog is not None:
            _CACHE.move_to_end(key)
        return catalog


def _remember(key, catalog):
    """Keep up to three scopes, preferentially discarding cheap symbol scans."""
    with _LOCK:
        if key not in _CACHE and len(_CACHE) >= 3:
            oldest = next(iter(_CACHE))
            for candidate in _CACHE:
                if candidate[3] is not None:
                    oldest = candidate
                    break
            del _CACHE[oldest]
        _CACHE[key] = catalog


def _catalog(store, db, snapshot, identity, owner, file):
    """Share a build across different queries, independently of completed slot eviction."""
    key = (snapshot, identity, owner, file)

    def build():
        """Resolve file bounds only from a complete inventory of the same revision."""
        cached = _cached(key)
        if cached is not None:
            return cached
        spans = {}
        if file:
            parent = _cached((snapshot, identity, owner, None))
            span = parent.spans.get(file) if parent else None
            items = _symbols(db, owner, file, span)
        elif owner:
            items = _files(db, owner, spans)
        else:
            items = _projects(db, snapshot)
        catalog = _Catalog(items, use_graph=file is None, spans=spans)
        _remember(key, catalog)
        return catalog

    return _cached(key) or store._search_pages.share(('catalog', key), build)


def explore(store, project_id, snapshot_id, query, *, limit=10, code_project_id=None, file=None):
    """Descend by explicit ownership. Similar names are suggestions, never evidence of a call."""
    if not snapshot_id or not query.strip() or not 1 <= limit <= 120:
        raise StoreError('Укажите снимок, запрос и допустимое число результатов.', 400)
    if file is not None and (not code_project_id or not file or _normalized_source_path(file) != file):
        raise StoreError('Укажите подпроект и относительный путь из карты.', 400)
    service = ProgressiveMap(store)
    snapshot = service._snapshot(project_id, snapshot_id)
    level = 'symbols' if file else 'files' if code_project_id else 'projects'

    def read(db, metadata, identity):
        """Use an immutable SQLite snapshot, with identity checked again after ranking."""
        catalog = _catalog(store, db, snapshot, identity, code_project_id, file)
        rows = catalog.ranked(db, query.strip(), limit)
        result = {'snapshotId': snapshot_id, 'level': level, 'sourceKind': 'map-similarity',
                  'approximate': True, 'algorithm': 'hnsw' if catalog.index else 'scan',
                  'analysisStatus': metadata.get('analysisStatus'), 'results': rows,
                  'scopeTruncated': catalog.cut, 'truncated': catalog.cut or len(catalog.rows) > len(rows),
                  'message': 'Сходство имён и путей. Связи проверяйте по графу. Нулевая оценка означает отсутствие совпадения.'}
        return bound_list_response(result, ('results',), budget=62_000)

    # Case affects trigram boundaries. Only identical queries may share a flight.
    try:
        identity = _source_identity(snapshot)
        key = ('explore', project_id, snapshot, identity, code_project_id, file, query.strip(), limit)
        result = store._search_pages.share(key, lambda: service.read_index(project_id, snapshot_id, read))
        if service._snapshot(project_id, snapshot_id) != snapshot or _source_identity(snapshot) != identity:
            raise StoreError('Карта обновилась. Повторите запрос.', 409)
        return deepcopy(result)
    except (OSError, ValueError) as error:
        raise service._unavailable() from error
