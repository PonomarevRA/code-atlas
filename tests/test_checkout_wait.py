"""Private map status, provisional inventory, polling and build estimates."""

import asyncio
import json

from atlas import build_progress
from atlas.checkout_wait import guide_status, guide_search, StatusPoller
from atlas.mcp_transport import _checkout_build_pending
from atlas.mcp_response_budget import json_bytes

SID = 'a' * 32


def test_retired_status_ends_polling_without_converting_other_failures():
    """Only a known 410 status poll can yield an explicit instruction to reopen a checkout."""
    import httpx
    import pytest
    from atlas.mcp_transport import LoopbackTransport

    async def scenario():
        transport = LoopbackTransport(8765)
        path = '/api/checkout-sessions/' + SID
        error = {'code': 'checkout_map_gone', 'error': 'private detail'}
        mock = httpx.MockTransport(lambda request: httpx.Response(410, json=error))
        async with httpx.AsyncClient(transport=mock) as transport.client:
            data = await transport.request('GET', path)
            assert data['state'] == 'gone' and data['sessionId'] == SID
            assert data['nextCalls'][0]['tool'] == 'ensure_checkout_map'
            assert 'private detail' not in str(data)
            for method, url in [('POST', path), ('GET', path + '/other'), ('GET', path[:-1])]:
                with pytest.raises(ValueError, match='410'):
                    await transport.request(method, url)
            error['code'] = 'other'
            with pytest.raises(ValueError, match='410'):
                await transport.request('GET', path)

    asyncio.run(scenario())


def _status(status='running', snapshot=None, progress=None):
    """Approximate the private store contract including a prior snapshot during rebuild."""
    job = None
    if status in ('queued', 'running'):
        job = {'id': 'job', 'status': status, 'progress': progress or {}}
    return {'state': 'active', 'sessionId': SID, 'activeJob': job,
            'project': {'snapshotId': snapshot, 'snapshotAvailable': bool(snapshot), 'status': status}}


def test_outline_and_estimate_are_bounded_and_do_not_reset_when_overdue(monkeypatch):
    """Never claim full coverage from a truncated inventory, or show zero seconds after overruns."""
    clock = [10]
    monkeypatch.setattr(build_progress, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(build_progress, '_recent', build_progress.OrderedDict())
    item = build_progress.BuildProgress('project')
    assert item.snapshot()['eta'] is None
    files = ['test.py', 'src/main.ts', 'README.md', '.hidden/x.js'] + [f'src{i}/x.go' for i in range(10)]
    item.outline = build_progress.inventory_outline({'files': files})
    progress = item.snapshot()
    assert progress['eta']['basis'] == 'inventory-heuristic'
    assert len(progress['outline']['folders']) <= 6
    assert '.hidden' not in str(progress) and 'test.py' not in str(progress)
    item.outline['inventoryTruncated'] = True
    assert item.snapshot()['eta'] is None
    item.outline['inventoryTruncated'] = False
    clock[0] += 60
    assert item.snapshot()['eta'] is None
    item.complete()
    previous = build_progress.BuildProgress('project')
    assert previous.snapshot()['eta'] == {'basis': 'previous-build', 'minSeconds': 30, 'maxSeconds': 120}
    assert build_progress.BuildProgress('other').snapshot()['eta'] is None
    previous.outline = build_progress.inventory_outline({'files': ['main.ts']})
    assert previous.snapshot()['eta']['basis'] == 'inventory-heuristic'


def test_wait_stops_on_failure_and_never_uses_an_old_snapshot_implicitly():
    """Active session lifecycle and map readiness have distinct meanings."""
    for status in ('queued', 'running'):
        data = guide_status(_status(status, 'old', {'elapsedMs': 21000}))
        assert data['state'] == 'active' and data['mapState'] == 'building'
        assert data['previousSnapshotId'] == 'old'
        assert data['nextCalls'][0]['arguments'] == {'sessionId': SID, 'waitMs': 10000}
    for status, snapshot in [('failed', 'old'), ('completed', None)]:
        data = guide_status(_status(status, snapshot))
        assert data['mapState'] in ('failed', 'unavailable') and 'nextCalls' not in data
    retired = dict(_status(), state='deleting')
    assert guide_status(retired) == retired
    ready = guide_status(_status('completed', 'new'))
    assert ready['mapState'] == 'ready' and ready['nextCalls'][0]['arguments']['snapshotId'] == 'new'


def test_pending_transport_only_forwards_validated_timing():
    """An arbitrary error body must not contribute instructions or paths to the MCP continuation."""
    progress = {'stage': 'extraction', 'elapsedMs': 4000, 'extra': 'private',
                'eta': {'minSeconds': 5, 'maxSeconds': 20, 'basis': 'inventory-heuristic', 'text': 'private'}}
    payload = {'state': 'building', 'code': 'CHECKOUT_MAP_BUILDING', 'checkoutSessionId': SID,
               'buildStatus': 'running', 'jobId': 'xyz', 'projectId': 'abc', 'previousSnapshotId': 'f'*32,
               'retryAfterMs': 1000, 'buildProgress': progress}
    path = f'/api/checkout-sessions/{SID}/search'
    pending = _checkout_build_pending('POST', path, {'query': 'test'}, 409, json.dumps(payload))
    result = guide_search(pending, SID)
    assert 'private' not in str(result) and '5–20' in result['message']
    assert result['previousSnapshotId'] == 'f'*32 and result['retryAfterMs'] == 3000
    progress['eta']['minSeconds'] = True
    assert _checkout_build_pending('POST', path, {'query': 'test'}, 409, json.dumps(payload))['buildProgress']['eta'] is None
    data = guide_search({'state': 'building', 'declarations': ['x' * 1000] * 64}, SID)
    assert data['truncated'] and json_bytes(data) <= 64000


def test_singleflight_status_survives_cancellation_and_returns_isolated_results():
    """Eight waiters share one GET, never a cancelled request or a stale completed lookup."""
    async def scenario():
        """Control the first flight and let the next call observe a completed build."""
        release, started = asyncio.Event(), asyncio.Event()
        calls = []

        async def read(method, session):
            """Block only the first HTTP read."""
            calls.append((method, session))
            started.set()
            await release.wait()
            return guide_status(_status() if len(calls) == 1 else _status('completed', 'new'))

        poller = StatusPoller(read)
        tasks = [asyncio.create_task(poller.poll(SID, 0)) for _ in range(8)]
        await started.wait()
        tasks[0].cancel()
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)
        assert calls == [('GET', SID)]
        assert all(r['mapState'] == 'building' for r in results[1:])
        results[1]['project'].clear()
        assert results[2]['project']
        assert (await poller.poll(SID, 10000))['mapState'] == 'ready'
        assert len(calls) == 2

    asyncio.run(scenario())


def test_wait_returns_on_outline_then_publication(monkeypatch):
    """A long wait returns early as soon as the agent has more information."""
    async def scenario():
        """Advance status deterministically without slowing tests."""
        values = iter([_status(), _status(progress={'outline': {'inventoryFiles': 3}}),
                       _status(progress={'outline': {'inventoryFiles': 3}}), _status('completed', 'snapshot')])

        async def read(method, session):
            """Advance the synthetic build by one step."""
            return guide_status(next(values))

        async def tick(seconds):
            """Observe a bounded pause without waiting in wall time."""
            assert 0 < seconds <= 3

        monkeypatch.setattr(asyncio, 'sleep', tick)
        poller = StatusPoller(read)
        first = await poller.poll(SID, 10000)
        assert first['activeJob']['progress']['outline']['inventoryFiles'] == 3
        assert (await poller.poll(SID, 10000))['mapState'] == 'ready'

    asyncio.run(scenario())
