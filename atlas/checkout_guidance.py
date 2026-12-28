"""Optional MCP continuations based only on evidence in the current checkout response."""

import re
from pathlib import PureWindowsPath

from .mcp_response_budget import MCP_RESPONSE_BYTES, json_bytes

# Catalogue tasks are constant. Repository text and untrusted labels must not become instructions.
_ASYNC_RULES = {
    'python.blocking-sleep', 'python.discarded-coroutine',
    'javascript.async-promise-executor', 'javascript.async-array-predicate',
    'javascript.async-foreach', 'javascript.await-map',
}
_POSITION_FILES = ('.cs', '.py', '.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx')


def _append(result: dict, tool: str, arguments: dict, reason: str) -> dict:
    """Keep wait and pagination instructions first. Never drop evidence to make a hint fit."""
    calls = result.get('nextCalls') or []
    if len(calls) >= 3 or any(call.get('tool') == tool for call in calls):
        return result
    call = {'tool': tool, 'arguments': arguments, 'reason': reason}
    if json_bytes(call) > 2_048:
        return result
    guided = {**result, 'nextCalls': [*calls, call]}
    return guided if json_bytes(guided) <= MCP_RESPONSE_BYTES else result


def _in_session(result: dict, session_id: str | None) -> bool:
    """Reject unscoped, mismatched and permanent responses before forwarding any identity."""
    return bool(session_id and result.get('temporary') is True and result.get('checkoutSessionId') == session_id)


def guide_comparison(result: dict, session_id: str, before_id: str, plan_id: str | None = None) -> dict:
    """Suggest a comparison only for a caller-supplied baseline and this fresh assessment.

    IDs are checked by the session's immutable record reader when the caller follows the hint.
    No process-wide or last-used assessment is selected.
    """
    after_id = result.get('assessmentId')
    if not _in_session(result, session_id) or not before_id or not after_id or before_id == after_id:
        return result
    args = {'sessionId': session_id, 'beforeAssessmentId': before_id, 'afterAssessmentId': after_id}
    if plan_id:
        args['planId'] = plan_id
    return _append(result, 'compare_checkout_code_health', args, 'after-edit')


def _pattern(result: dict, suffix: str) -> dict:
    """Suggest a local card for a concrete analysis signal without claiming measured performance."""
    if suffix == '/file-search':
        diagnostics = (result.get('languageAnalysis') or {}).get('diagnostics') or []
        for item in diagnostics:
            rule = item.get('rule')
            if rule in _ASYNC_RULES:
                task = 'Review async I/O and await semantics'
                if rule in ('javascript.async-foreach', 'javascript.await-map'):
                    task = 'Compare sequential await with bounded concurrency for independent operations'
                return _append(result, 'recommend_code_patterns', {'task': task, 'allocationBasis': 'none'}, rule)
    elif suffix == '/health':
        organization = (result.get('summary') or {}).get('organization') or {}
        review = organization.get('decompositionReview') or {}
        has_groups = (review.get('filesWithMultipleGroups') or 0) > 0
        if has_groups or review.get('bridgeCandidates'):
            return _append(result, 'recommend_code_patterns',
                           {'task': 'Review module boundaries and merge conflicts', 'allocationBasis': 'none'},
                           'filesWithMultipleGroups' if has_groups else 'bridgeCandidates')
    return result


def _describe(result: dict, scope: dict, body: dict) -> dict:
    """Offer the first ranked candidate for inspection, never a claim of unique resolution."""
    nodes = result.get('nodes')
    if body.get('explore') or not nodes or not body.get('query', '').strip():
        return result
    node_id = nodes[0].get('id')
    if not isinstance(node_id, str) or not 1 <= len(node_id) <= 4096:
        return result
    return _append(result, 'describe_checkout_node', {**scope, 'nodeId': node_id}, 'inspect-first-candidate')


def _impact(result: dict, scope: dict, body: dict) -> dict:
    """Pin incoming dependency inspection to a parsed source position before editing."""
    if body.get('cursor') or not body.get('nodeId') or result.get('nodeId') != body['nodeId']:
        return result
    if result.get('sourceStatus') != 'parsed':
        return result
    file, line = result.get('file'), result.get('line')
    if not isinstance(file, str) or not file.lower().endswith(_POSITION_FILES) or type(line) is not int or line < 1:
        return result
    path = PureWindowsPath(file)
    provenance = result.get('sourceProvenance') or {}
    if path.anchor or '..' in path.parts or provenance.get('status') == 'changed':
        return result
    args = {**scope, 'file': file, 'line': line, 'direction': 'incoming', 'view': 'compact'}
    current = provenance.get('currentSourceHash') or result.get('sourceByteHash')
    if isinstance(current, str) and re.fullmatch(r'[a-fA-F0-9]{64}', current):
        args['expectedSourceHash'] = current
    return _append(result, 'get_checkout_position_dependencies', args, 'before-edit-impact')


def _log_source(result, scope):
    """Suggest a hash-pinned inspection without forwarding log data or starting an extra read."""
    node = (result.get('nodes') or [{}])[0]
    digest = node.get('sourceByteHash')
    if node.get('binding') != 'declaration' or not node.get('id'):
        return result
    if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
        return result
    args = dict(scope, nodeId=node['id'], expectedSourceHash=digest)
    return _append(result, 'read_checkout_source', args, 'inspect-log-site')


def guide_next_calls(result: dict, suffix: str, session_id: str | None, body: dict | None) -> dict:
    """Enrich projected reads, without performing another request or changing existing responses.

    File diagnostics can be used during a build. Graph navigation requires a published
    snapshot from this session and the same revision as any caller-supplied pin.
    """
    if not _in_session(result, session_id):
        return result
    if suffix in ('/file-search', '/health'):
        return _pattern(result, suffix)
    if suffix == '/describe' and body and body.get('sections'):
        return result
    routes = ('/search', '/describe', '/architecture', '/module-blocks', '/trace-log')
    if suffix not in routes or not body or result.get('provisional'):
        return result
    snapshot = result.get('snapshotId')
    if not snapshot or body.get('snapshotId') not in (None, snapshot):
        return result
    scope = {'sessionId': session_id, 'snapshotId': snapshot}
    if suffix == '/trace-log':
        return _log_source(result, scope)
    if suffix == '/architecture':
        return _append(result, 'read_checkout_module_blocks', scope, 'inspect-import-boundaries')
    if suffix == '/module-blocks':
        if body.get('blockId') and body.get('collection') == 'blocks':
            item = (result.get('items') or [{}])[0]
            headers = item.get('incomingIncludesCount') or item.get('outgoingIncludesCount')
            collection = 'includes' if headers and not (item.get('incomingCount') or item.get('outgoingCount')) else 'imports'
            args = {**scope, 'collection': collection, 'depth': body['depth'],
                    'grouping': body.get('grouping', 'functional'), 'blockId': body['blockId']}
            reason = 'verify-header-evidence' if collection == 'includes' else 'verify-import-evidence'
            return _append(result, 'read_checkout_module_blocks', args, reason)
        return result
    return _describe(result, scope, body) if suffix == '/search' else _impact(result, scope, body)
