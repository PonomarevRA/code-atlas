"""Attach report locations to bounded Atlas evidence without promoting an inferred edge."""

import json
import re
from pathlib import PurePosixPath

from ..api_models import ValueTraceInput
from ..position_context import PositionContextError, PositionContextInput
from ..position_context_api import read_position_context
from ..source_viewer import SourceError, read_node_source
from ..store import StoreError


def _valid_column(text, column, kind):
    """Allow the one-past-end boundary but never the middle of a UTF-16 surrogate pair."""
    if not column:
        return True
    offset = column - 1
    if kind == 'unicodeCodePoints' or text.isascii():
        return offset <= len(text)
    for char in text:
        if offset <= 0:
            break
        offset -= 2 if ord(char) > 0xffff else 1
    return offset == 0


def _region_error(store, project, snapshot, item):
    """Check both boundaries on exactly the bytes matched by the position engine."""
    if not any(item.get(key) for key in ('column', 'endLine', 'endColumn')):
        return None
    try:
        root = store.source_scope(project, snapshot)
        source = read_node_source(root, item, snapshot, include_syntax=False)
    except SourceError:
        return 'position_source_unavailable'
    if source['sourceByteHash'] != item['sha256']:
        return 'position_source_changed'
    start = item['line']
    end = item.get('endLine') or start
    if end > source['totalLines']:
        return 'invalid-region'
    lines = source['text'].replace('\r\n', '\n').replace('\r', '\n').split('\n', end)
    for line, key in ((start, 'column'), (end, 'endColumn')):
        if not _valid_column(lines[line-1], item.get(key), item['columnKind']):
            return 'invalid-region'
    return None


def _binding(context, digest):
    """Only matching report bytes, snapshot and current source support an exact binding."""
    if context['sourceProvenance']['status'] == 'changed':
        return 'stale'
    if context['status'] == 'ambiguous':
        return 'ambiguous'
    if not context.get('anchorId'):
        return 'unmapped'
    if digest and context['status'] == 'resolved' and context['sourceProvenance']['status'] == 'match':
        return 'exact'
    return 'candidate'


def _steps(context):
    """Order both directed searches by distance; retain each parent and call-site evidence."""
    nodes = {node['id']: node for node in context['nodes']}
    edges = {edge['edgeHash']: edge for edge in context['edges']}
    steps = []
    for direction, peer, parent in [('incoming', 'source', 'target'), ('outgoing', 'target', 'source')]:
        section = context[direction]
        for key in section['edges']:
            edge = edges.get(key)
            if not edge or edge[peer] not in nodes:
                continue
            node = nodes[edge[peer]]
            # Ignore back-edges in the explanation; they remain in the dependency API.
            depth = section['depths'].get(node['id'])
            parent_depth = section['depths'].get(edge[parent], 0)
            if depth != parent_depth + 1:
                continue
            filename = node.get('file') or node.get('source_file') or ''
            label = (node.get('label') or '')[:160]
            steps.append({'direction': direction, 'depth': depth, 'nodeId': node['id'],
                          'parentId': edge[parent], 'label': label,
                          'parentLabel': (nodes.get(edge[parent], {}).get('label') or '')[:160],
                          'file': filename, 'line': node.get('line'),
                          'callSite': edge.get('source_location') or edge.get('line'),
                          'relation': edge.get('relation'), 'confidence': edge.get('confidence'),
                          'testCandidate': direction == 'incoming' and (
                              _test_path(filename) or label.lower().lstrip('.').startswith('test_'))})
    return steps


def _test_path(name):
    """Only a path-based suggestion, never a coverage assertion."""
    return bool(re.search(r'(^|[./_-])(__tests__|tests?|specs?)([./_-]|$)|Tests?\.', name))


def _value_path(traces, project, snapshot, finding):
    """Use the existing native C# reader only for a compatible one-based coordinate."""
    if not finding['file'].lower().endswith('.cs') or not finding.get('column'):
        return {'status': 'unsupported-position'}
    if finding.get('columnKind') != 'utf16CodeUnits':
        return {'status': 'unsupported-column-kind'}
    try:
        point = f"{finding['file']}:{finding['line']}:{finding['column']}"
        body = ValueTraceInput(snapshotId=snapshot, points=[point], budget=60)
        result = traces.run(project, body)
        if len(result.body) > 16_000:
            return {'status': 'truncated', 'point': point}
        return json.loads(result.body)['trace']
    except (ValueError, StoreError):
        return {'status': 'unavailable'}


def explain(store, project, body, detail, traces):
    """Keep original analyzer flows apart from inferred snapshot paths and C# value traces."""
    item = detail['item']
    detail.update(binding='unmapped', steps=[], truncated=detail['linksTruncated'])
    filename, line = item.get('file'), item.get('line')
    if not filename or not line or len(filename) > 4096 or '..' in PurePosixPath(filename).parts:
        return detail
    digest = item.get('sha256') or None
    request = PositionContextInput(snapshotId=body.snapshotId, file=filename, line=line,
                                   expectedSourceHash=digest, depth=body.depth, maxNodes=16, maxEdges=24)
    try:
        context = read_position_context(store, project, request, paths_only=True)
    except PositionContextError as exc:
        detail['reason'] = exc.code
        if exc.code == 'position_source_changed':
            detail['binding'] = 'stale'
        return detail
    binding = _binding(context, digest)
    if binding == 'exact':
        error = _region_error(store, project, body.snapshotId, item)
        if error:
            detail['reason'] = error
            binding = 'stale' if error == 'position_source_changed' else 'unmapped'
    detail.update(binding=binding, graphStatus=context['coverage']['graphAnalysisStatus'],
                  truncated=detail['truncated'] or context['truncated'])
    if binding in {'candidate', 'exact'}:
        detail.update(anchorId=context['anchorId'], steps=_steps(context))
        if body.includeValue:
            detail['valueTrace'] = (_value_path(traces, project, body.snapshotId, item)
                                    if binding == 'exact' else {'status': 'unverified-source'})
    return detail
