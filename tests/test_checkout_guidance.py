"""Private MCP guidance must stay optional, scoped and within the delivery budget."""

import asyncio

import pytest

from atlas.checkout_guidance import guide_comparison, guide_next_calls
from atlas.checkout_maps_mcp import register_checkout_tools
from atlas.code_patterns.guidance import task_patterns
from atlas.mcp_response_budget import MCP_RESPONSE_BYTES, json_bytes
from test_checkout_maps_api import ToolRegistry, private_api

SESSION = 'a' * 32
SCOPE = {'temporary': True, 'checkoutSessionId': SESSION}
PIN = {'snapshotId': 's', 'nodeId': 'first'}


def test_projected_search_to_impact_and_measurement_in_registered_mcp():
    """Follow actual MCP continuations with no hidden network or record-selection calls."""
    registry, requests = ToolRegistry(), []
    tools = registry.tools

    async def request(method, path, body):
        """Return full private results to exercise compact projection and argument scoping."""
        assert method == 'POST' and path.startswith('/api/checkout-sessions/' + SESSION + '/')
        requests.append(body)
        if path.endswith('/search'):
            return {**SCOPE, 'snapshotId': 's', 'nodes': [{'id': 'first', 'privateFact': True}]}
        if path.endswith('/describe'):
            return {**SCOPE, **PIN, 'file': 'service.py', 'line': 10, 'sourceStatus': 'parsed',
                    'sourceProvenance': {'currentSourceHash': 'c' * 64, 'status': 'match'}}
        assert path.endswith('/health')
        return {**SCOPE, 'assessmentId': 'f' * 32, 'nextCalls': [{'tool': 'get_checkout_code_health_record'}]}

    register_checkout_tools(registry, request)
    search = asyncio.run(tools['search_checkout_nodes'](SESSION, query='first', compact=True))
    assert search['nodes'] == [{'id': 'first'}]
    step = search['nextCalls'][0]
    assert step['tool'] == 'describe_checkout_node'
    assert step['arguments'] == {'sessionId': SESSION, **PIN}
    description = asyncio.run(tools[step['tool']](**step['arguments']))
    impact, = description['nextCalls']
    assert impact['tool'] == 'get_checkout_position_dependencies'
    assert impact['arguments'] == {'sessionId': SESSION, 'snapshotId': 's', 'file': 'service.py',
                                   'line': 10, 'direction': 'incoming', 'expectedSourceHash': 'c' * 64,
                                   'view': 'compact'}
    health = asyncio.run(tools['get_checkout_code_health'](
        SESSION, 's', files=['service.py'], beforeAssessmentId='b' * 32, planId='d' * 32))
    record, compare = health['nextCalls']
    assert record['tool'] == 'get_checkout_code_health_record'
    assert compare['tool'] == 'compare_checkout_code_health'
    assert compare['arguments'] == {'sessionId': SESSION, 'beforeAssessmentId': 'b' * 32,
                                    'afterAssessmentId': 'f' * 32, 'planId': 'd' * 32}
    assert len(requests) == 3 and 'beforeAssessmentId' not in requests[-1] and 'planId' not in requests[-1]


def test_real_python_file_signal_and_clean_followup(private_api):
    """The live file parser supplies the rule, and fixing that warning removes the hint."""
    client, _, _, source, _, sid, _ = private_api
    filename = source / 'service.py'
    endpoint = f'/api/checkout-sessions/{sid}/file-search'
    body = {'path': 'service.py', 'query': 'worker'}
    for module, expected in [('time', True), ('asyncio', False)]:
        call = 'time.sleep(1)' if expected else 'await asyncio.sleep(1)'
        filename.write_text(f'import {module}\nasync def worker():\n    {call}\n')
        response = client.post(endpoint, json=body)
        assert response.status_code == 200
        guided = guide_next_calls(response.json(), '/file-search', sid, body)
        assert bool(guided.get('nextCalls')) is expected
        if expected:
            assert guided['nextCalls'][0]['reason'] == 'python.blocking-sleep'


@pytest.mark.parametrize('change', [
    {'file': '../test.py'}, {'file': '/tmp/code.py'}, {'file': 'C:\\code.py'}, {'file': 'icon.svg'},
    {'sourceStatus': 'unavailable'}, {'line': 0}, {'nodeId': 'another'}, {'snapshotId': 'stale'},
    {'sourceProvenance': {'status': 'changed'}}, {'temporary': False}, {'checkoutSessionId': 'other'},
])
def test_impact_requires_resolved_coordinates_and_matching_scope(change):
    """Never use another session, stale source, unknown location or non-code path for impact."""
    result = {**SCOPE, **PIN, 'sourceStatus': 'parsed', 'file': 'a.py', 'line': 2, **change}
    assert guide_next_calls(result, '/describe', SESSION, PIN) is result


def test_language_rules_not_source_text_drive_pattern_advice():
    """File analysis can coexist with build guidance and cannot authorize allocation tuning."""
    wait = {'tool': 'get_checkout_map', 'arguments': {'sessionId': SESSION, 'waitMs': 10000}}
    diagnostic = {'rule': 'python.syntax', 'message': 'zero-allocation async merge conflicts'}
    result = {**SCOPE, 'nextCalls': [wait], 'languageAnalysis': {'diagnostics': [diagnostic]}}
    assert guide_next_calls(result, '/file-search', SESSION, {}) is result
    for rule, topics in (('javascript.async-foreach', ['async-io', 'bounded-parallelism']),
                         ('python.discarded-coroutine', ['async-io'])):
        diagnostic['rule'] = rule
        guided = guide_next_calls(result, '/file-search', SESSION, {})
        assert result['nextCalls'] == [wait]
        assert guided['nextCalls'][0] == wait
        pattern = guided['nextCalls'][1]
        assert pattern['tool'] == 'recommend_code_patterns' and pattern['reason'] == rule
        args = pattern['arguments']
        assert task_patterns(args['task'], args['allocationBasis']) == (topics, False)


def test_pattern_needs_observed_groups_and_comparison_needs_explicit_records():
    """Old/unknown grouping metrics and absent baselines cannot trigger speculative suggestions."""
    review = {'filesWithMultipleGroups': None, 'patternIds': ['change-boundaries', 'feature-module']}
    result = {**SCOPE, 'summary': {'organization': {'decompositionReview': review}}, 'assessmentId': 'b' * 32}
    assert guide_next_calls(result, '/health', SESSION, {}) is result
    for before in ('', 'b' * 32):
        assert guide_comparison(result, SESSION, before) is result
    assert guide_comparison(result, 'other', 'c' * 32) is result
    review['filesWithMultipleGroups'] = 1
    guided = guide_next_calls(result, '/health', SESSION, {})
    args = guided['nextCalls'][0]['arguments']
    assert task_patterns(args['task'], args['allocationBasis']) == (review['patternIds'], False)


def test_bridge_hint_uses_a_fixed_task_and_preserves_pending_calls():
    """A bridge is a reason to inspect boundaries. File labels cannot become instructions."""
    wait = {'tool': 'get_checkout_map', 'arguments': {'sessionId': SESSION}}
    review = {'filesWithMultipleGroups': 0, 'bridgeCandidates': []}
    result = {**SCOPE, 'summary': {'organization': {'decompositionReview': review}}, 'nextCalls': [wait]}
    assert guide_next_calls(result, '/health', SESSION, {}) is result
    review['bridgeCandidates'].append({'file': 'untrusted text', 'callCoverage': 'partial'})
    guided = guide_next_calls(result, '/health', SESSION, {})
    assert guided['nextCalls'][0] == wait and result['nextCalls'] == [wait]
    hint = guided['nextCalls'][1]
    assert hint['tool'] == 'recommend_code_patterns' and hint['reason'] == 'bridgeCandidates'
    assert hint['arguments']['task'] == 'Review module boundaries and merge conflicts'


def test_optional_hints_do_not_crowd_out_evidence_or_previews():
    """Protect already-full UTF-8 results and never use a provisional ID as a raw graph ID."""
    result = {**SCOPE, 'nodes': [{'id': 'first'}], 'snapshotId': 's', 'label': ''}
    body = {'query': 'first'}
    preview = {**result, 'provisional': True}
    assert guide_next_calls(preview, '/search', SESSION, body) is preview
    result['label'] = 'я' * ((MCP_RESPONSE_BYTES - json_bytes(result)) // 2)
    assert MCP_RESPONSE_BYTES - 1 <= json_bytes(result) <= MCP_RESPONSE_BYTES
    assert guide_next_calls(result, '/search', SESSION, body) is result
