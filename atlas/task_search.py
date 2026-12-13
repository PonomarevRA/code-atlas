"""One pinned, source-free task lookup with explicit boundaries between names and graph evidence."""
from bisect import insort
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .analysis_diagnostics import diagnostic_summary
from .mcp_response_budget import bound_list_response
from .project_scopes import _captured_project
from .store import StoreError
from .task_terms import lexical_score, locate_only, member_parts, path_classifier, plan

_GROUPS = ('matches', 'tests', 'configs', 'related')
_SKIP = frozenset(('external', 'analysis-error', 'attribute', 'attribute_scope', 'namespace'))
_PRIORITY = {'calls': 0, 'dispatches_to': 1, 'implements': 2, 'reads': 3, 'writes': 3,
             'references': 4, 'imports': 5, 'method': 6, 'defines': 7, 'contains': 8}


class TaskQuery(BaseModel):
    """Require a ready snapshot. Queries are never executed as code, regexes or file paths."""

    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    snapshotId: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=500)
    mode: Literal['auto', 'context', 'locate'] = 'auto'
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
        """Limit is per group, independent of graph size."""
        self.limit = limit
        self.rows = []
        self.total = 0

    def add(self, rank, node, reason, link=None):
        """Keep the original position as a final tie-breaker, including for duplicate raw IDs."""
        for index, row in enumerate(self.rows):
            if row[3]['id'] == node['id'] and (node['id'] is not None or _path(row[3]) == _path(node)):
                if row[0] <= rank:
                    return
                self.rows.pop(index)
                self.total -= 1
                break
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
        if src in anchors and dst in anchors:
            # A caller often shares the callee's name. Keep the link to the stronger hit.
            if anchors[dst] < anchors[src]:
                anchor, other, direction = dst, src, 'incoming'
            else:
                anchor, other, direction = src, dst, 'outgoing'
        elif src in anchors:
            anchor, other, direction = src, dst, 'outgoing'
        elif dst in anchors:
            anchor, other, direction = dst, src, 'incoming'
        else:
            continue
        rank = (_PRIORITY[relation], int(incoming and direction != 'incoming'), anchors[anchor])
        if other in candidates and candidates[other][0] <= rank:
            continue
        if other not in candidates and len(candidates) >= maximum:
            overflow = True
            continue
        link = dict(anchorId=anchor, direction=direction, relation=relation)
        if edge.get('confidence') in ('INFERRED', 'EXTRACTED', 'AMBIGUOUS'):
            link['confidence'] = edge['confidence']
        candidates[other] = rank, link
    return candidates, overflow


def _manifests(roots, page):
    """Include the captured build marker even when the file has no searchable graph node."""
    seen = {_path(row[3]) for row in page.rows}
    for _, _, _, node, _, _ in roots:
        source = PurePosixPath(_path(node))
        facts = _captured_project(node, source)
        if not facts:
            continue
        if facts['kind'] == 'logical-area':
            build = node['codeProjectFacts'].get('buildProject')
            facts = _captured_project({'codeProjectFacts': build}, source)
        if not facts or facts['kind'] != 'build-project':
            continue
        path = facts['manifest']
        if path not in seen and _path({'file': path}):
            seen.add(path)
            page.add((3, path), dict(id=None, kind='file', file=path, label=PurePosixPath(path).name),
                     'build-manifest')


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
        if node.get('kind') in _SKIP or (identifier in anchors and identifier not in links):
            continue
        path = _path(node)
        if not path:
            continue
        _, group = classify(path)
        if group == 'matches':
            group = 'tests' if node.get('testFacts') else 'related'
        if identifier in links:
            rank, edge = links[identifier]
            pages[group].add((0, *rank), node, 'edge', edge)
        elif group == 'configs' and PurePosixPath(path).parent in parents:
            pages[group].add((2,), node, 'same-directory')
    _manifests(roots, pages['configs'])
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


def _bounded(result):
    """Drop optional evidence before anchors so retained edges always point at a returned hit."""
    bounded = bound_list_response(result, ('configs', 'tests', 'related', 'matches'), budget=16_000)
    if bounded is None or (result['matches'] and not bounded['matches']):
        raise StoreError('Task search result exceeds the response budget.', 413)
    return bounded


def _locate(store, project_id, snapshot_id, terms, shortened, limit):
    """Rank a compact name page without opening the whole graph to expand neighboring nodes."""
    member, _ = member_parts(terms[0])
    page = store.search_project_nodes(project_id, snapshot_id, member, limit=32, compact=True)
    classify = path_classifier()
    candidates = []
    best = 0
    for node in page['nodes']:
        path = _path(node)
        if not path or node.get('kind') in _SKIP:
            continue
        folded, group = classify(path)
        score, reason = lexical_score(node, folded, terms[:1])
        # Only exact names can displace alternatives. Keep every tie up to the page limit.
        tier = 0
        if reason == 'name':
            tier = 2 if score >= 140 else 1
        best = max(tier, best)
        candidates.append((tier, group, node, reason))
    result = {name: [] for name in _GROUPS}
    shown = 0
    for tier, group, node, reason in candidates:
        if tier < best or len(result[group]) >= limit:
            continue
        item = dict(file=_path(node), line=node.get('line'))
        if not tier:
            item.update(label=node.get('label'), reason=reason or node.get('matchReason', 'index'))
        result[group].append(item)
        shown += 1
    return _bounded(dict(result, snapshotId=snapshot_id, mode='locate', sourceKind='snapshot',
                         analysisStatus=page.get('analysisStatus', 'unknown'), total=page['total'],
                         truncated=shortened or page['truncated'] or shown < page['total']))


def search_task(store, project_id, snapshot_id, question, limit=5, mode='auto'):
    """Search one immutable map with singleflight, returning bounded static evidence for a question."""
    terms, shortened, incoming = plan(question)
    if not terms:
        raise StoreError('Уточните имя метода, путь, маршрут или ключевое слово.', 422)

    if mode == 'locate' or (mode == 'auto' and locate_only(question, terms, incoming)):
        return _locate(store, project_id, snapshot_id, terms, shortened, limit)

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
                      runtimeStatus='unknown', queryTerms=list(terms), mode='context', termsTruncated=shortened,
                      total=pages['matches'].total, neighborsTruncated=overflow,
                      truncated=shortened or overflow or any(page.total > limit for page in pages.values()))
        return _bounded(result)

    key = ('task-search-v1', terms, shortened, incoming, limit)
    return store._read_snapshot_analysis(project_id, snapshot_id, read, position_key=key)
