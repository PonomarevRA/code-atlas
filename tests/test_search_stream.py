"""Streaming contracts with explicit demand, snapshot boundaries and transport retries."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event

from fastapi.testclient import TestClient
import pytest

from atlas import search_stream
from atlas.agent_activity.events import operation_context
from atlas.search_stream import Scope, SearchStreams
from atlas.search_stream_api import Start, _lines, register_stream_routes
from atlas.server import create_app
from atlas.store import StoreError
from test_checkout_maps_api import private_api
from test_grouping_cache import legacy_store


PROJECT = 'legacy-fixture'
URL = '/api/projects/legacy-fixture/search-stream'
SCOPE = Scope(False, PROJECT, 'first')
START = dict(snapshotId='first', action='start', query='First', waitMs=1000)


@pytest.fixture
def streams(tmp_path):
    """Use a real store with a controllable monotonic clock for expiry."""
    store, _, _, _ = legacy_store(tmp_path)
    registry = SearchStreams(store, None, lambda: 10)
    try:
        yield registry
    finally:
        registry.close()
        store.close()


@pytest.fixture
def steps(monkeypatch):
    """Record expensive work to prove that early stop avoids finalization."""
    reached = []

    def events(store, project, body, stopped):
        """Keep an exact marker between two independent phases."""
        reached.append('first')
        yield dict(stage='preview', provisional=True, nodes=[dict(id='first')])
        reached.append('full')
        yield dict(stage='final', result=dict(nodes=[dict(id='first')]))

    monkeypatch.setattr(search_stream, '_events', events)
    return reached


def test_replay_parallel_demand_and_terminal_cursor(streams, steps):
    """Concurrent consumers at one cursor share the work and cannot skip a page."""
    key = streams.start(SCOPE, Start(**START))
    with pytest.raises(StoreError) as error:
        streams.read(SCOPE, key, 1, 0)
    assert error.value.status == 409
    with ThreadPoolExecutor(max_workers=8) as pool:
        pages = list(pool.map(lambda _: streams.read(SCOPE, key, 0, 1000), range(8)))
    assert all(p == pages[0] for p in pages) and pages[0]['cursor'] == 1
    assert pages[0]['provisional'] and not pages[0]['done']
    assert steps == ['first']
    final = streams.read(SCOPE, key, 1, 1000)
    assert final['stage'] == 'final' and final['done']
    assert streams.read(SCOPE, key, 1, 0) == final
    assert steps == ['first', 'full']
    with pytest.raises(StoreError):
        streams.read(SCOPE, key, final['cursor'], 0)


def test_idle_cancel_and_foreign_cursor(streams, steps):
    """Neither cancellation nor expiry executes the second phase or exposes another scope."""
    for action in ('cancel', 'expire'):
        key = streams.start(SCOPE, Start(**START))
        page = streams.read(SCOPE, key, 0, 1000)
        for scope in (Scope(True, PROJECT, 'first'), Scope(False, 'other', 'first'),
                      Scope(False, PROJECT, 'next')):
            with pytest.raises(StoreError) as error:
                streams.cancel(scope, key)
            assert error.value.status == 410
        if action == 'cancel':
            assert streams.cancel(SCOPE, key)['stage'] == 'cancelled'
        else:
            streams.clock = lambda: 101
        with pytest.raises(StoreError) as error:
            streams.read(SCOPE, key, page['cursor'], 0)
        assert error.value.status == 410 and not streams.entries
    assert steps == ['first', 'first']


def test_wait_does_not_consume_and_cancel_signals_producer(streams, monkeypatch):
    """An unready producer can run longer than the wait budget without losing the first result."""
    entered, stopped = Event(), Event()

    def delayed(store, project, body, cancelled):
        """Simulate a slow chunk that cooperates with cancellation."""
        entered.set()
        if cancelled.wait(3):
            stopped.set()
        yield dict(stage='final', result={})

    monkeypatch.setattr(search_stream, '_events', delayed)
    key = streams.start(SCOPE, Start(**START))
    pending = streams.read(SCOPE, key, 0, 20)
    assert entered.wait(1)
    assert pending['stage'] == 'waiting' and pending['cursor'] == 0
    assert streams.read(SCOPE, key, 0, 10)['cursor'] == 0
    assert streams.cancel(SCOPE, key)['done']
    assert stopped.wait(1)


def test_rebuilt_snapshot_rejects_replayed_page(streams, steps):
    """No old preview is returned when an application republishes its graph."""
    key = streams.start(SCOPE, Start(**START))
    assert streams.read(SCOPE, key, 0, 1000)['stage'] == 'preview'
    streams.store.projects[PROJECT].pop('_graph')
    with pytest.raises(StoreError) as error:
        streams.read(SCOPE, key, 0, 0)
    assert error.value.status == 409


def test_disconnected_iterator_drops_cursor(streams, steps):
    """Closing the streaming body after one record frees the cursor and avoids the final phase."""
    async def consume_one():
        """Receive a single complete JSON line, then simulate cancellation at the yield boundary."""
        key = streams.start(SCOPE, Start(**START))
        lines = _lines(streams, SCOPE, key, 1000)
        assert json.loads(await anext(lines))['stage'] == 'preview'
        await lines.aclose()

    asyncio.run(consume_one())
    assert not streams.entries and steps == ['first']


def test_http_ndjson_and_validation(tmp_path, steps):
    """The loopback route streams successive records and rejects contradictory parameters."""
    state, _, _, _ = legacy_store(tmp_path)
    state.close()
    app = create_app(tmp_path / 'state')
    app.state.references.start_initial_indexing = lambda: None
    with TestClient(app, base_url='http://127.0.0.1') as client:
        for bad in (dict(waitMs=5001), dict(action='next'), dict(limit=True), dict(query='  '),
                    dict(kind='unexpected'), dict(cursor=0)):
            assert client.post(URL, json=START | bad).status_code == 422
        assert client.post(URL, json=START | dict(snapshotId='stale')).status_code == 409
        with client.stream('POST', URL, json=START, headers={'accept': 'application/x-ndjson'}) as response:
            assert response.headers['content-type'].startswith('application/x-ndjson')
            records = [json.loads(line) for line in response.iter_lines()]
        assert [row['stage'] for row in records] == ['preview', 'final']
        assert steps == ['first', 'full']
        assert 'First' not in json.dumps(operation_context({'path': URL}, START))


def test_checkout_task_stream(private_api, tmp_path):
    """Check temporary task scope, pin, and final context through the real routes."""
    client, manager, _, _, _, sid, snapshot = private_api
    state, _, _, _ = legacy_store(tmp_path)
    registry = SearchStreams(state, manager)
    register_stream_routes(client.app, registry)
    url = f'/api/checkout-sessions/{sid}/search-stream'
    try:
        page = client.post(url, json=START | dict(snapshotId=snapshot, kind='task')).json()
        for _ in range(5):
            assert page['checkoutSessionId'] == sid and page['temporary']
            assert page['snapshotId'] == snapshot
            if page['done']:
                break
            page = client.post(url, json=dict(action='next', streamId=page['streamId'],
                                              snapshotId=snapshot, cursor=page['cursor'])).json()
        assert page['stage'] == 'final'
        assert page['result']['matches'][0]['file'] == 'service.py'
    finally:
        registry.close()
        state.close()


def test_finished_lookups_never_exhaust_capacity(streams, steps):
    """Reuse terminal replay slots while retaining every live search."""
    original = streams.start(SCOPE, Start(**START))
    assert streams.read(SCOPE, original, 0, 1000)['stage'] == 'preview'
    for _ in range(search_stream.MAX_STREAMS + 2):
        key = streams.start(SCOPE, Start(**START))
        assert streams.read(SCOPE, key, 0, 1000)['stage'] == 'preview'
        assert streams.read(SCOPE, key, 1, 1000)['done']
    assert len(streams.entries) == search_stream.MAX_STREAMS
    assert streams.read(SCOPE, original, 1, 1000)['stage'] == 'final'


def test_internal_errors_are_terminal_and_private(streams, monkeypatch):
    """Signal the failure distinctly from an empty result without exposing exception contents."""
    def failed(*args):
        """Simulate a reader failing after a successful start."""
        yield dict(stage='preview', nodes=[dict(id='first')], provisional=True)
        raise RuntimeError('sensitive-path')

    monkeypatch.setattr(search_stream, '_events', failed)
    key = streams.start(SCOPE, Start(**START))
    assert streams.read(SCOPE, key, 0, 1000)['stage'] == 'preview'
    final = streams.read(SCOPE, key, 1, 1000)
    assert final['stage'] == 'error' and final['done'] and final['status'] == 500
    assert 'sensitive-path' not in json.dumps(final)


def test_busy_publication_yields_heartbeat_on_start_and_replay(streams, steps):
    """A graph read under the store lock must not monopolize start or publish an unchecked replay."""
    def start_and_read():
        """Simulate the first POST from another thread while the store is unavailable."""
        key = streams.start(SCOPE, Start(**START))
        return streams.read(SCOPE, key, 0, 20)

    with ThreadPoolExecutor(1) as pool:
        with streams.store.lock:
            first = pool.submit(start_and_read).result(timeout=1)
            assert first['stage'] == 'waiting' and first['cursor'] == 0 and not steps
        key = first['streamId']
        page = streams.read(SCOPE, key, 0, 1000)
        assert page['stage'] == 'preview'
        with streams.store.lock:
            waiting = pool.submit(streams.read, SCOPE, key, 0, 20).result(timeout=1)
            assert waiting == first
        assert streams.read(SCOPE, key, 0, 1000) == page
        assert steps == ['first']


@pytest.mark.parametrize('action', ['cancel', 'rebuild'])
def test_deferred_start_rechecks_before_search(streams, steps, action):
    """Dropping the pin or cancelling a queued search prevents any graph traversal."""
    with ThreadPoolExecutor(1) as pool:
        with streams.store.lock:
            key = pool.submit(streams.start, SCOPE, Start(**START)).result(timeout=1)
            assert streams.read(SCOPE, key, 0, 20)['stage'] == 'waiting'
            if action == 'cancel':
                assert streams.cancel(SCOPE, key)['stage'] == 'cancelled'
            else:
                streams.store.projects[PROJECT].pop('_graph')
    if action == 'rebuild':
        page = streams.read(SCOPE, key, 0, 1000)
        assert page['stage'] == 'error' and page['status'] == 409
    streams.close()
    assert not steps
