"""One-hop previews and deeper source-checked dependencies on explicit demand."""

from copy import deepcopy

from .mcp_response_budget import json_bytes
from .position_context import PositionContextError, PositionContextInput
from .position_context.graph import bound
from .position_context.models import VERSION
from .position_context_api import read_position_context
from .store import StoreError
from .task_terms import path_classifier

PREVIEW_NODES = 6
PREVIEW_EDGES = 8
MAX_RESULT_BYTES = 63_000


def _impact(result):
    """Count distinct incoming callers, excluding recursion and preferring direct over indirect.

    A test-like filename is only a navigation hint. The compact engine verifies lexical
    call sites, not runtime binding, execution of tests or coverage of the entire project.
    """
    coverage = result['coverage']
    summary = dict(status='unknown', directCallerCount=None, transitiveCallerCount=None,
                   affectedFiles=[], testCandidates=[], testEvidence='file-name-only',
                   truncated=result['truncated'], scope='returned-incoming-calls')
    if result['status'] != 'resolved' or result['dependencyFreshness']['status'] != 'match':
        return summary

    anchor = result['anchorId']
    callers, direct = set(), set()
    for edge in result['edges']:
        source = edge['source']
        if source == anchor:
            continue
        callers.add(source)
        if edge['target'] == anchor:
            direct.add(source)

    paths = set()
    for node in result['nodes']:
        if node['id'] in callers:
            path = node.get('file') or node.get('source_file')
            if path:
                paths.add(path)
    classify = path_classifier()
    files = sorted(paths)
    if callers:
        status = 'observed'
    else:
        status = 'not-observed'
    if result['truncated'] or coverage.get('missingEndpointEdges') or coverage.get('graphAnalysisStatus') != 'complete':
        status = 'partial'
    summary.update(status=status, directCallerCount=len(direct), transitiveCallerCount=len(callers - direct),
                   affectedFiles=files, testCandidates=[path for path in files if classify(path)[1] == 'tests'])
    return summary


def _read(store, project, request, session_id):
    """Use the ordinary position reader and preserve its HTTP failure classifications."""
    try:
        return read_position_context(store, project, request, session_id=session_id)
    except PositionContextError as error:
        raise StoreError(str(error), error.status) from error


def _frame(result, kind, stage):
    """Keep the original reader's IDs and coverage, reserving room for the stream envelope."""
    if kind == 'impact':
        result = {**result, 'impact': _impact(result)}
    if json_bytes(result) > MAX_RESULT_BYTES:
        if result.get('version') != VERSION:
            raise StoreError('Position result too large. Reduce maxNodes, maxEdges or depth.', 413)
        # Refit only oversized full views. Shared singleflight responses must stay intact.
        try:
            result = bound(deepcopy(result), max_bytes=MAX_RESULT_BYTES)
        except PositionContextError as error:
            raise StoreError(str(error), error.status) from error
    frame = dict(stage=stage, result=result, kind=kind)
    if stage == 'preview':
        frame['provisional'] = True
    return frame


def position_events(store, project, body, stopped, session_id=None):
    """Read direct dependencies first, and verify the same anchor bytes on continuation.

    Each read obtains a detached position response. No graph, source handle or store
    lock remains in the generator during the pause. The caller owns checkout leases.
    """
    if stopped.is_set():
        return
    request = PositionContextInput(
        snapshotId=body.snapshotId, file=body.file, line=body.line, depth=body.depth,
        expectedSourceHash=body.expectedSourceHash, maxNodes=body.maxNodes, maxEdges=body.maxEdges,
        direction='incoming' if body.kind == 'impact' else body.direction,
        view='compact' if body.kind == 'impact' else body.view,
    )
    if request.depth > 1 and request.maxNodes > 1:
        small = request.model_copy(update=dict(depth=1, view='compact',
                                              maxNodes=min(request.maxNodes, PREVIEW_NODES),
                                              maxEdges=min(request.maxEdges, PREVIEW_EDGES)))
        preview = _read(store, project, small, session_id)
        if stopped.is_set():
            return
        if preview['edges']:
            source_hash = preview['sourceProvenance']['currentSourceHash']
            request = request.model_copy(update=dict(expectedSourceHash=source_hash))
            yield _frame(preview, body.kind, 'preview')
        elif request.view == 'compact' and preview['status'] == 'resolved' and not preview['truncated']:
            # With no direct calls there is no reachable second hop. No second read is needed.
            yield _frame({**preview, 'depth': request.depth}, body.kind, 'final')
            return
    if stopped.is_set():
        return
    result = _read(store, project, request, session_id)
    if not stopped.is_set():
        yield _frame(result, body.kind, 'final')
