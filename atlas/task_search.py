"""One pinned, source-free task lookup with explicit boundaries between names and graph evidence."""
from bisect import insort
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field

from .analysis_diagnostics import diagnostic_summary
from .mcp_response_budget import bound_list_response
from .store import StoreError
from .task_terms import lexical_score, path_classifier, plan

_GROUPS = ('matches', 'tests', 'configs', 'related')
_SKIP = frozenset(('external', 'analysis-error', 'attribute', 'attribute_scope', 'namespace'))
_PRIORITY = {'calls': 0, 'dispatches_to': 1, 'implements': 2, 'reads': 3, 'writes': 3,
             'references': 4, 'imports': 5, 'method': 6, 'defines': 7, 'contains': 8}


class TaskQuery(BaseModel):
    """Require a ready snapshot. Queries are never executed as code, regexes or file paths."""

    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    snapshotId: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=5, ge=1, le=10)


def _path(node):
    """Only show repository-relative coordinates. No source or configuration values are read."""
    value = node.get('file') or node.get('source_file')
    if not isinstance(value, str) or not value or value.startswith(('/', '\\')) or ':' in value:
        return None
    if '..' in value or '\x00' in value:
        return None
    return value


def _item(node, reason):
    """Return original identifiers and coordinates only, without comments or arbitrary node fields."""
    return dict(id=node['id'], label=node.get('label'), kind=node.get('kind'),
                file=_path(node), line=node.get('line'), reason=reason)


class _Page:
    """Bound intermediate matches per category, with exact ordering for ties."""

    def __init__(self, limit):
        self.limit = limit
        self.rows = []
        self.total = 0

    def add(self, rank, node, reason, link=None):
        """Keep the original position as a final tie-breaker, including for duplicate raw IDs."""
        self.total += 1
        key = (rank, node['id'], self.total)
        if len(self.rows) == self.limit and key >= self.rows[-1][:3]:
            return
        insort(self.rows, (*key, node, reason, link))
        if len(self.rows) > self.limit:
            self.rows.pop()

    def items(self):
        """Detach selected coordinates. Only captured edges supply an anchor and a direction."""
        return [_item(node, reason) | (link or {}) for _, _, _, node, reason, link in self.rows]


def _links(graph, anchors, incoming, maximum):
    """Collect a bounded one-hop neighborhood. Prefer direct calls and the first lexical hits."""
    candidates = {}
    overflow = False
    for edge in graph.get('edges', ()):
        src, dst = edge.get('source'), edge.get('target')
        relation = edge.get('relation')
        if src == dst or relation not in _PRIORITY:
            continue
        if src in anchors and dst not in anchors:
            anchor, other, direction = src, dst, 'outgoing'
        elif dst in anchors and src not in anchors:
            anchor, other, direction = dst, src, 'incoming'
        else:
            continue
        rank = (int(incoming and direction != 'incoming'), _PRIORITY[relation], anchors[anchor])
        if other in candidates and candidates[other][0] <= rank:
            continue
        if other not in candidates and len(candidates) >= maximum:
            overflow = True
            continue
        candidates[other] = rank, dict(anchorId=anchor, direction=direction, relation=relation)
    return candidates, overflow


def _expand(graph, pages, classify, incoming):
    """Prefer graph-linked tests/configs and mark adjacent configuration as a hypothesis."""
    roots = pages['matches'].rows
    if not roots:
        return False
    anchors = {entry[3]['id']: i for i, entry in enumerate(roots)}
    links, overflow = _links(graph, anchors, incoming, 4096)
    parents = {PurePosixPath(_path(row[3])).parent for row in roots}
    for node in graph['nodes']:
        identifier = node['id']
        if identifier in anchors or node.get('kind') in _SKIP:
            continue
        path = _path(node)
        if not path:
            continue
        _, group = classify(path)
        if group == 'matches':
            group = 'related'
        if identifier in links:
            rank, edge = links[identifier]
            pages[group].add((0, *rank), node, 'edge', edge)
        elif group == 'configs' and PurePosixPath(path).parent in parents:
            pages[group].add((2,), node, 'same-directory')
    return overflow


def _collect(graph, terms, incoming, limit):
    """Scan once for ranked names, then attach direct neighbors without a full adjacency index."""
    classify = path_classifier()
    pages = {name: _Page(limit) for name in _GROUPS}
    for node in graph['nodes']:
        if node.get('kind') in _SKIP:
            continue
        path = _path(node)
        if not path:
            continue
        folded, group = classify(path)
        if node.get('testFacts') and group == 'matches':
            group = 'tests'
        score, reason = lexical_score(node, folded, terms)
        if score:
            pages[group].add((1, -score), node, reason)
    overflow = _expand(graph, pages, classify, incoming)
    return pages, overflow


def search_task(store, project_id, snapshot_id, question, limit=5):
    """Search one immutable map with singleflight, returning bounded static evidence for a question."""
    terms, shortened, incoming = plan(question)
    if not terms:
        raise StoreError('Уточните имя метода, путь, маршрут или ключевое слово.', 422)

    def read(_root, graph):
        """Never mutate the shared graph or consult a different working-tree revision."""
        pages, overflow = _collect(graph, terms, incoming, limit)
        diagnostics = diagnostic_summary(graph)
        coverage = diagnostics['coverage']
        counts = {key: coverage[key] for key in ('sourceFileCount', 'processedFileCount', 'failedFileCount',
                  'excludedDataCount', 'programExtractionStatus', 'truncated') if key in coverage}
        result = {key: page.items() for key, page in pages.items()}
        result.update(projectId=project_id, snapshotId=snapshot_id, coverage=counts,
                      analysisStatus=diagnostics['analysisStatus'], sourceKind='snapshot',
                      runtimeStatus='unknown', matchedTerms=list(terms), termsTruncated=shortened,
                      total=pages['matches'].total, neighborsTruncated=overflow,
                      truncated=shortened or overflow or any(page.total > limit for page in pages.values()))
        bounded = bound_list_response(result, ('configs', 'tests', 'related', 'matches'), budget=16_000)
        if bounded is None or (result['matches'] and not bounded['matches']):
            raise StoreError('Task search result exceeds the response budget.', 413)
        return bounded

    key = ('task-search-v1', terms, shortened, incoming, limit)
    return store._read_snapshot_analysis(project_id, snapshot_id, read, position_key=key)
