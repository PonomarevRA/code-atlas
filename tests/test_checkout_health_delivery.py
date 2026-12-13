"""Private record scope, oversize previews, and executable MCP continuations."""

import asyncio

from atlas.checkout_maps_mcp import register_checkout_tools
from atlas.code_health_comparison import compare_assessments
from atlas.mcp_response_budget import json_bytes
from test_checkout_maps_api import ToolRegistry, private_api


def _checkout_call(client):
    """Send MCP arguments through actual HTTP routes and enforce the two wire budgets."""
    registry = ToolRegistry()

    async def request(method, path, body=None):
        """Use the fixture server without a second checkout or a permanent project."""
        response = client.request(method, path, json=body)
        assert response.status_code == 200, response.text[:300]
        assert len(response.content) <= 64_000
        return response.json()

    register_checkout_tools(registry, request)

    def invoke(tool, arguments):
        """Exercise the same explicit argument shape emitted by nextCalls."""
        result = asyncio.run(registry.tools[tool](**arguments))
        assert json_bytes(result) <= 64_000
        return result

    return invoke


def _all_items(invoke, call):
    """Check that each page advances through its original section without gaps."""
    items = []
    while True:
        result = invoke(call['tool'], call['arguments'])
        assert result['offset'] == len(items)
        items.extend(result['items'])
        if result['nextOffset'] is None:
            return items
        assert result['nextOffset'] == len(items) and len(result['items']) > 0
        call = result['nextCalls'][0]


def test_large_forecast_comparison_and_immutable_pages(private_api):
    """Use actual analysis and enough methods to overflow forecast and comparison independently."""
    client, manager, _, checkout, _, sid, snapshot = private_api
    invoke = _checkout_call(client)
    source = ''.join(f'def task_{i}():\n    return service.read({i})\n\n' for i in range(72))
    path = checkout / 'service.py'
    path.write_text(source)
    entry = manager.entries[sid]
    records = entry.health.records
    measured = invoke('get_checkout_code_health', {
        'sessionId': sid, 'snapshotId': snapshot, 'files': ['service.py'], 'maxMethods': 72})
    baseline = measured['assessmentId']
    original = records.read(entry.project_id, baseline)
    assert measured['responseTruncated'] and not measured['sourceScopeTruncated']
    assert _all_items(invoke, measured['nextCalls'][0]) == original['nodes']
    forecast = invoke('plan_checkout_code_changes', {
        'sessionId': sid, 'baselineAssessmentId': baseline, 'intent': 'Measure a bounded draft',
        'drafts': [{'file': 'service.py', 'content': source.replace('.read(', '.fetch(')}]})
    plan = records.read(entry.project_id, forecast['planId'], 'plan')
    assert json_bytes(plan) > 64_000
    assert forecast['responseTruncated'] and forecast['assessmentKind'] == 'estimated'
    assert forecast['totalStoredItems'] == 72 and forecast['baselineAssessmentId'] == baseline
    assert forecast['projectedSummary']['meanHealth'] == plan['projectedSummary']['meanHealth']
    assert forecast['projections'][0]['scoreRange'] == plan['projections'][0]['scoreRange']
    assert path.read_text() == source
    path.unlink()  # All remaining tools must work from retained evidence alone.
    assert _all_items(invoke, forecast['nextCalls'][0]) == plan['projections']

    comparison = compare_assessments(original, original, plan=plan)
    assert json_bytes(comparison) > 64_000
    identity = original['nodes'][0]['healthIdentity']
    args = {'sessionId': sid, 'beforeAssessmentId': baseline, 'afterAssessmentId': baseline,
            'identityMap': {identity: identity}, 'planId': forecast['planId']}
    summary = invoke('compare_checkout_code_health', args)
    assert summary['responseTruncated'] and summary['verdict'] == comparison['verdict']
    assert summary['planId'] == forecast['planId'] and summary['changes'][0]['delta'] == comparison['changes'][0]['delta']
    assert summary['nextCalls'][0]['arguments']['identityMap'] == args['identityMap']
    assert _all_items(invoke, summary['nextCalls'][0]) == comparison['changes']
    for section, count in summary['sectionCounts'].items():
        assert count == len(comparison[section])
        page = {'tool': 'compare_checkout_code_health', 'arguments': {**args, 'detailSection': section}}
        assert _all_items(invoke, page) == comparison[section]


def test_private_record_reader_rejects_cross_session_and_invalid_pages(private_api):
    """Private stores remain distinct even when owners target the same project and path."""
    client, manager, _, checkout, _, sid, _ = private_api
    owner = manager.entries[sid]
    record = owner.health.records.save(owner.project_id, {'nodes': [{'healthIdentity': 'private'}]})
    other = manager.ensure(str(checkout), 'other-reader', None)['sessionId']
    resource = '/health/records/' + record['assessmentId'] + '/page'
    prefix = '/api/checkout-sessions/'
    for url in (prefix + other + resource, prefix + sid + resource + '?kind=plan'):
        page = client.get(url).json()
        assert page['verdict'] == 'UNKNOWN' and page['items'] == [] and 'recordUrl' not in page
    page = client.get(prefix + sid + resource).json()
    assert page['items'] == record['nodes'] and page['checkoutSessionId'] == sid
    for invalid in ('?limit=0', '?limit=21', '?offset=-1', '?kind=other'):
        assert client.get(prefix + sid + resource + invalid).status_code == 422
    args = {'beforeAssessmentId': record['assessmentId'], 'afterAssessmentId': record['assessmentId']}
    for invalid in ({'offset': 1}, {'detailSection': 'raw'}, {'detailSection': 'changes', 'offset': True}):
        assert client.post(prefix + sid + '/compare', json=args | invalid).status_code == 422


def test_explicit_after_edit_measurement_preserves_comparison_and_record_calls(private_api):
    """A retained baseline links to the new assessment even alongside record paging."""
    client, _, _, checkout, _, sid, snapshot = private_api
    invoke = _checkout_call(client)
    path = checkout / 'service.py'
    path.write_text(''.join(f'def task_{i}():\n    return {i}\n' for i in range(50)))
    args = {'sessionId': sid, 'snapshotId': snapshot, 'files': ['service.py'], 'maxMethods': 50}
    before = invoke('get_checkout_code_health', args)
    path.write_text(path.read_text().replace('return 0', 'return 99'))
    after = invoke('get_checkout_code_health', {**args, 'beforeAssessmentId': before['assessmentId']})
    calls = {call['tool']: call['arguments'] for call in after['nextCalls']}
    assert calls['get_checkout_code_health_record']['recordId'] == after['assessmentId']
    compare_args = calls['compare_checkout_code_health']
    assert compare_args == {'beforeAssessmentId': before['assessmentId'],
                            'afterAssessmentId': after['assessmentId'], 'sessionId': sid}
    assert invoke('compare_checkout_code_health', compare_args)['changes'][0]['kind'] == 'changed'


def test_unicode_metadata_and_oversize_row_do_not_block_following_changes(private_api, monkeypatch):
    """A huge warning must not mask verdict, scope uncertainty or the following finding."""
    client, manager, _, _, _, sid, _ = private_api
    entry = manager.entries[sid]
    record = entry.health.records.save(entry.project_id, {'nodes': [], 'truncated': True})
    large = 'ёж\n' * 26_000
    summary = {'methodCount': 1, 'meanHealth': None, 'componentCoverage': {'x': large}}
    result = {'status': 'partial', 'verdict': 'REVIEW', 'beforeAssessmentId': record['assessmentId'],
              'afterAssessmentId': record['assessmentId'], 'beforeSummary': summary, 'afterSummary': summary,
              'findings': [{'code': 'issue', 'message': large}, {'code': 'last'}], 'changes': []}
    monkeypatch.setattr('atlas.checkout_maps_api.compare_assessments', lambda *args, **kwargs: dict(result))
    invoke = _checkout_call(client)
    page = invoke('compare_checkout_code_health', {
        'sessionId': sid, 'beforeAssessmentId': record['assessmentId'], 'afterAssessmentId': record['assessmentId']})
    assert page['verdict'] == 'REVIEW' and page['sourceScopeTruncated']
    assert page['metadataTruncated'] and page['beforeSummary']['meanHealth'] is None
    assert _all_items(invoke, page['nextCalls'][0]) == [
        {'code': 'issue', 'itemTruncated': True}, {'code': 'last'}]


def test_summary_can_guide_checkout_comparison(private_api):
    """Keep summary-only delivery and the explicit baseline in one MCP request."""
    client, _, _, checkout, _, sid, snapshot = private_api
    invoke = _checkout_call(client)
    args = {'sessionId': sid, 'snapshotId': snapshot, 'files': ['service.py']}
    before = invoke('get_checkout_code_health', args)
    (checkout / 'service.py').write_text('def run(): return 42\n')
    after = invoke('get_checkout_code_health', {**args, 'beforeAssessmentId': before['assessmentId'],
                                               'summaryOnly': True})
    assert after['responseMode'] == 'summary' and 'nodes' not in after
    calls = {call['tool']: call['arguments'] for call in after['nextCalls']}
    comparison = calls['compare_checkout_code_health']
    assert comparison['beforeAssessmentId'] == before['assessmentId']
    assert comparison['afterAssessmentId'] == after['assessmentId']
