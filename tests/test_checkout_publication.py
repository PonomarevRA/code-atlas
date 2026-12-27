"""Agent wait contracts across progress, provisional results and pinned graph searches."""

import asyncio

import pytest

from atlas.checkout_maps_mcp import register_checkout_tools
from atlas.checkout_wait import guide_search, guide_status
from atlas.map_readiness import build_readiness, checkout_progress
from atlas.mcp_transport import _pending_progress
from test_checkout_maps_api import ToolRegistry

SID = 'a' * 32
ETA = {'minSeconds': 4, 'maxSeconds': 35, 'basis': 'stage-progress'}


def _metadata(status='running', idle=200, job_id='new'):
    """Model an in-flight replacement while an older published snapshot still exists."""
    progress = {'stage': 'enrichment', 'elapsedMs': 80_000, 'stageElapsedMs': 70_000,
                'idleMs': idle, 'eta': ETA, 'readiness': {
                    'map': {'status': 'building', 'percent': 67}, 'indexes': {}, 'analysis': {}}}
    job = {'status': status, 'id': job_id, 'progress': progress} if status == 'running' else None
    project = {'id': 'project', 'status': status, 'snapshotAvailable': True,
               'snapshotId': job_id if status == 'completed' else 'old'}
    return {'sessionId': SID, 'temporary': True, 'state': 'active', 'activeJob': job, 'project': project}


def _search(states, requests):
    """Run the real MCP handlers against a scripted sequence of loopback responses."""
    registry = ToolRegistry()
    sequence = iter(states)

    async def request(method, path, body):
        """Expose all requests so a hidden rebuild or unpinned search fails the test."""
        requests.append((method, path, body))
        if method == 'GET':
            assert path == '/api/checkout-sessions/' + SID
            return next(sequence)
        assert method == 'POST' and path.endswith('/search') and body['snapshotId']
        assert 'waitMs' not in body
        return {'checkoutSessionId': SID, 'temporary': True, 'snapshotId': body['snapshotId'],
                'nodes': [{'id': 'found', 'label': 'item', 'detail': 'private'}]}

    register_checkout_tools(registry, request)
    return registry.tools['search_checkout_nodes']


def test_wait_advice_is_consistent_for_early_and_status_reads():
    """All progress paths distinguish a suggested 10-second check from the ETA in seconds."""
    meta = _metadata()
    job = meta['activeJob']
    progress = job['progress']
    expected = guide_status(meta)['wait']
    assert expected == {'stage': 'enrichment', 'activity': 'recent', 'action': 'wait',
                        'elapsedMs': 80_000, 'stageElapsedMs': 70_000, 'idleMs': 200,
                        'eta': ETA, 'waitMs': 10_000}
    assert checkout_progress(meta)['wait'] == expected
    assert build_readiness(meta['project'], job)['wait'] == expected
    for early in ({'state': 'building', 'buildProgress': _pending_progress(progress)},
                  {'scope': 'file', 'build': {'jobId': 'new', 'status': 'running', 'progress': progress}}):
        response = guide_search(early, SID)
        assert response['wait'] == expected
        assert '4–35' in response['message'] and '67%' in response['message']
        assert response['nextCalls'][0]['arguments'] == {'sessionId': SID, 'waitMs': 10_000}
    assert 'wait' not in checkout_progress(_metadata('completed'))
    assert 'wait' not in checkout_progress(_metadata('failed'))


def test_silence_is_diagnostic_not_failure_or_permission_claim():
    """A quiet build can recover. A new counter resumes the regular wait recommendation."""
    data = guide_status(_metadata(idle=60_000))
    assert data['mapState'] == 'building'
    assert data['wait']['activity'] == 'quiet' and data['wait']['eta'] is None
    assert data['readiness']['eta'] is None
    assert data['wait']['action'] == 'check-progress'
    assert data['nextCalls'][0] == {'tool': 'get_map_progress', 'arguments': {'sessionId': SID}}
    assert '60 с' in data['message'] and '4–35' not in data['message']
    assert guide_status(_metadata(idle=0))['wait']['action'] == 'wait'
    assert build_readiness({}, {'status': 'queued'})['wait']['activity'] == 'queued'
    assert build_readiness({}, {'status': 'running'})['wait']['activity'] == 'unknown'


def test_pending_error_does_not_forward_arbitrary_timing():
    """Only validated counters and the whitelisted ETA survive the HTTP 409 boundary."""
    progress = _metadata()['activeJob']['progress']
    raw = dict(progress, idleMs=True, stageElapsedMs=81_000, activity='untrusted', eta=dict(ETA, text='raw'))
    clean = _pending_progress(raw)
    assert clean['eta'] == ETA
    assert not {'stageElapsedMs', 'idleMs', 'activity'} & clean.keys()


def test_wait_skips_outline_then_searches_only_new_publication(monkeypatch):
    """Unlike status polling, a dependency lookup remains pending at the first outline."""
    async def tick(seconds):
        """Advance scripted status responses without wall-clock delays."""
        assert 0 < seconds <= 3

    monkeypatch.setattr(asyncio, 'sleep', tick)
    middle = _metadata()
    middle['activeJob']['progress']['outline'] = {'inventoryFiles': 2000}
    requests = []
    search = _search([_metadata(), middle, _metadata('completed')], requests)
    result = asyncio.run(search(SID, 'item', compact=True, waitMs=10_000))
    assert [row[0] for row in requests] == ['GET', 'GET', 'GET', 'POST']
    assert requests[-1][2] == {'snapshotId': 'new', 'query': 'item', 'limit': 5, 'compact': True}
    assert result['snapshotId'] == 'new' and result['nodes'] == [{'id': 'found', 'label': 'item'}]
    assert result['nextCalls'][0]['arguments']['snapshotId'] == 'new'


def test_timeout_is_resumable_in_same_session_without_an_empty_result():
    """Replaying the first proposed call must be sufficient to finish the original query."""
    requests = []
    search = _search([_metadata(), _metadata()], requests)
    result = asyncio.run(search(SID, 'узел', compact=True, limit=8, waitMs=1))
    assert result['state'] == result['mapState'] == 'building'
    assert result['previousSnapshotId'] == 'old'
    assert 'nodes' not in result and 'total' not in result and 'snapshotId' not in result
    assert all(method == 'GET' for method, _, _ in requests)
    call = result['nextCalls'][0]
    assert call == {'tool': 'search_checkout_nodes', 'arguments': {
        'sessionId': SID, 'query': 'узел', 'limit': 8, 'compact': True, 'waitMs': 10000}}
    search = _search([_metadata('completed')], requests)
    assert asyncio.run(search(**call['arguments']))['snapshotId'] == 'new'
    assert requests[-1][2]['query'] == 'узел'


@pytest.mark.parametrize('terminal', [_metadata('failed'), {'sessionId': SID, 'state': 'gone',
                                                            'mapState': 'unavailable'}])
def test_terminal_state_does_not_search_an_old_snapshot(terminal):
    """Neither build failure nor retirement can cause an automatic fallback."""
    requests = []
    result = asyncio.run(_search([terminal], requests)(SID, 'item', waitMs=10000))
    assert result['mapState'] in ('failed', 'unavailable')
    assert len(requests) == 1 and requests[0][0] == 'GET'


def test_explicit_pin_never_waits_and_other_sessions_are_rejected():
    """Explicit old snapshot reads stay possible, and auto-pinning respects session isolation."""
    requests = []
    search = _search([dict(_metadata('completed'), sessionId='b' * 32)], requests)
    assert asyncio.run(search(SID, 'item', 'old', waitMs=10000))['snapshotId'] == 'old'
    assert len(requests) == 1 and requests[0][0] == 'POST'
    with pytest.raises(ValueError, match='different session'):
        asyncio.run(search(SID, 'item', waitMs=10000))
