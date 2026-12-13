"""Demand-driven static execution paths, projected before leaving the pinned snapshot."""
from .analysis_diagnostics import diagnostic_summary
from .execution_path import ExecutionPathError, build_execution_path
from .mcp_response_budget import json_bytes
from .position_context.source import relative_name
from .store import StoreError

PREVIEW_NODES = 6
MAX_RESULT_BYTES = 63_000


def _step(root, row):
    """Expose coordinates and freshness without source excerpts, comments or runtime values."""
    step = {key: row.get(key) for key in ('nodeId', 'depth', 'kind', 'line', 'endLine', 'sourceStatus')}
    filename = relative_name(root, row.get('file'))
    step['file'] = filename if filename and filename != '.' and ':' not in filename else None
    label = str(row.get('label') or '')
    step['label'] = label[:160]
    if len(label) > 160:
        step['labelTruncated'] = True
    provenance = row['sourceProvenance']
    step['sourceProvenance'] = {key: provenance.get(key) for key in (
        'status', 'reason', 'sourceKind', 'capturedSourceHash', 'currentSourceHash', 'currentReadAt')}
    return step


def _edge(row):
    """Preserve direction, candidate confidence and line provenance, never raw expressions."""
    return {key: row.get(key) for key in (
        'source', 'target', 'relation', 'confidence', 'graphConfidence', 'sourceLine', 'lineKind')}


def _fit(root, path, result):
    """Keep the longest connected BFS prefix, then fit extra edges in original order.

    The canonical traversal discovers each non-root step at its first incoming edge.
    Reserve that edge with its target so a dense root cannot hide how a step was reached.
    """
    steps, edges = result['steps'], result['edges']
    root_id = path['rootNodeId']
    parent = {}
    for index, edge in enumerate(path['edges']):
        if edge['target'] != root_id:
            parent.setdefault(edge['target'], index)
    # The counts already hold their upper bounds. Allow two JSON separator bytes per item.
    remaining = MAX_RESULT_BYTES - json_bytes(result)
    kept, required = set(), set()
    for row in path['steps']:
        step = _step(root, row)
        cost = json_bytes(step) + 2
        identifier = step['nodeId']
        if identifier != root_id:
            index = parent[identifier]
            cost += json_bytes(_edge(path['edges'][index])) + 2
        if cost > remaining:
            break
        remaining -= cost
        steps.append(step)
        kept.add(identifier)
        if identifier != root_id:
            required.add(index)
    if not steps:
        raise StoreError('Execution path root exceeds the response budget.', 413)
    for index, edge in enumerate(path['edges']):
        if index in required:
            edges.append(_edge(edge))
        elif edge['source'] in kept and edge['target'] in kept:
            item = _edge(edge)
            cost = json_bytes(item) + 2
            if cost <= remaining:
                remaining -= cost
                edges.append(item)
    result['returnedNodes'] = len(steps)
    result['returnedEdges'] = len(edges)
    if len(steps) < len(path['steps']) or len(edges) < len(path['edges']):
        result['truncation']['responseBytes'] = True
        result['truncated'] = True


def _project(root, graph, path, preview):
    """Mark omitted infrastructure and incomplete analysis separately from traversal limits."""
    coverage = path['infrastructureCoverage']
    result = {
        'version': 'atlas-execution-path/compact-v1',
        'snapshotId': path['snapshotId'], 'rootNodeId': path['rootNodeId'],
        'scope': 'snapshot-calls' if preview else 'execution-path',
        'runtimeStatus': 'unknown', 'orderKind': path['orderKind'],
        'analysisStatus': diagnostic_summary(graph)['analysisStatus'],
        'sourceProvenance': _step(root, path['steps'][0])['sourceProvenance'],
        'infrastructureCoverage': {key: coverage[key] for key in (
            'status', 'limited', 'candidateFiles', 'processedFiles', 'parseErrors',
            'unavailableFiles', 'sourceRevision') if key in coverage},
        'totalReachableNodes': path['totalReachableNodes'],
        'returnedNodes': len(path['steps']), 'returnedEdges': len(path['edges']),
        'limits': path['limits'], 'truncation': dict(path['truncation'], responseBytes=False),
        'truncated': any(path['truncation'].values()) or bool(coverage.get('limited')),
        'steps': [], 'edges': [],
    }
    _fit(root, path, result)
    return result


def _read(store, project, body, preview):
    """Coalesce identical overlapping reads only, rechecking the publication on each request."""
    depth = 1 if preview else body.maxDepth
    limit = min(PREVIEW_NODES, body.maxNodes) if preview else body.maxNodes

    def analyze(root, graph):
        """Keep the shared topology private. Reduced nodes retain all path and hash inputs."""
        if graph['metadata'].get('snapshotId') != body.snapshotId:
            raise StoreError('Snapshot changed during execution path search.', 409)
        path = build_execution_path(root, graph, body.nodeId, body.snapshotId,
                                    depth, limit, snapshot_calls_only=preview)
        return _project(root, graph, path, preview)

    key = ('execution-stream-v1', body.nodeId, depth, limit, preview)
    try:
        return store._read_snapshot_analysis(project, body.snapshotId, analyze, position_key=key)
    except ExecutionPathError as error:
        raise StoreError(str(error), error.status) from error


def execution_events(store, project, body, stopped):
    """Yield a bounded call neighborhood first. Only the next demand admits infrastructure work."""
    if stopped.is_set():
        return
    if body.maxDepth > 1 or body.maxNodes > PREVIEW_NODES:
        preview = _read(store, project, body, True)
        if stopped.is_set():
            return
        yield dict(stage='preview', kind='execution', provisional=True, result=preview)
    if not stopped.is_set():
        result = _read(store, project, body, False)
        if not stopped.is_set():
            yield dict(stage='final', kind='execution', result=result)
