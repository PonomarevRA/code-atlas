"""Cross-mode lifecycle checks over private HTTP and source-aware cursors."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json

import pytest

from atlas.search_stream import SearchStreams
from atlas.search_stream_api import register_stream_routes
from atlas.store import write_json
from test_checkout_maps_api import private_api
from test_grouping_cache import legacy_store


@pytest.fixture
def checkout(private_api, tmp_path):
    """Populate an isolated real checkout store with a three-function call chain."""
    client, manager, _, root, _, sid, snapshot = private_api
    functions = {'top': 'mid()', 'mid': 'last()', 'last': '1'}
    graph = dict(metadata={'snapshotId': snapshot}, nodes=[], edges=[])
    for name, expr in functions.items():
        path = root / (name + '.py')
        path.write_text(f'def {name}():\n    return {expr}\n')
        graph['nodes'].append(dict(id=name, label=name + '()', kind='function', file=path.name, line=1,
                                   commentSource=dict(sourceKind='snapshot-captured-source',
                                                      sourceHash=sha256(path.read_bytes()).hexdigest())))
        if expr.endswith('()'):
            graph['edges'].append(dict(source=name, target=expr[:-2], relation='calls',
                                       source_location='L2', confidence=1))
    with manager.access(sid) as entry:
        write_json(entry.store._snapshot_path(entry.project_id, '_graph'), graph)
    state, _, _, _ = legacy_store(tmp_path)
    streams = SearchStreams(state, manager)
    register_stream_routes(client.app, streams)
    try:
        yield client, f'/api/checkout-sessions/{sid}/search-stream', snapshot, root, streams
    finally:
        streams.close()
        state.close()


def start(kind, snapshot):
    """Start from opposite ends of the same chain for caller and path searches."""
    body = dict(action='start', kind=kind, snapshotId=snapshot, waitMs=3000)
    if kind == 'execution':
        return dict(body, nodeId='top')
    return dict(body, file='last.py', line=1, direction='incoming')


@pytest.mark.parametrize('kind', ['position', 'impact', 'execution'])
def test_private_ndjson_stream(checkout, kind):
    """Verify wire framing, session ownership and one-hop versus deeper results."""
    client, url, snapshot, _, streams = checkout
    response = client.post(url, json=start(kind, snapshot), headers={'accept': 'application/x-ndjson'})
    assert response.status_code == 200
    pages = [json.loads(line) for line in response.iter_lines()]
    assert all(p['temporary'] and p['snapshotId'] == snapshot and p['checkoutSessionId'] in url for p in pages)
    preview, final = [p for p in pages if p['stage'] != 'waiting']
    assert preview['provisional'] and not preview['done']
    assert final['stage'] == 'final' and final['kind'] == kind
    assert len(preview['result']['edges']) == 1
    assert len(final['result']['edges']) == 2
    assert not streams.entries


@pytest.mark.parametrize('kind', ['position', 'impact', 'execution'])
def test_changed_neighbor_cannot_be_replayed_or_expanded(checkout, kind):
    """Changing a file other than the anchor invalidates issued evidence under the same map ID."""
    client, url, snapshot, root, _ = checkout
    page = client.post(url, json=start(kind, snapshot)).json()
    assert page['stage'] == 'preview'
    (root / 'mid.py').write_text('def mid():\n    return 7\n')
    read = dict(action='next', streamId=page['streamId'], snapshotId=snapshot, waitMs=3000)
    assert client.post(url, json=dict(read, cursor=0)).status_code == 409
    final = client.post(url, json=dict(read, cursor=page['cursor'])).json()
    assert final['stage'] == 'error' and final['status'] == 409
    assert final['done'] and 'result' not in final


def test_singleflight_continuation(checkout, monkeypatch):
    """Eight retries for the second page should invoke the expensive adapter exactly once."""
    from atlas import search_stream_execution
    client, url, snapshot, _, _ = checkout
    preview = client.post(url, json=start('execution', snapshot)).json()
    assert preview['stage'] == 'preview'
    calls = []
    original = search_stream_execution.build_execution_path

    def counted(*args, **kwargs):
        """Count only full path traversals after obtaining the preview."""
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(search_stream_execution, 'build_execution_path', counted)
    read = dict(action='next', streamId=preview['streamId'], snapshotId=snapshot,
                cursor=preview['cursor'], waitMs=3000)
    with ThreadPoolExecutor(8) as pool:
        pages = list(pool.map(lambda _: client.post(url, json=read).json(), range(8)))
    assert all(page == pages[0] for page in pages)
    assert pages[0]['stage'] == 'final' and calls == [True]


def test_cross_mode_validation_and_scope(checkout):
    """Reject mixed parameters before allocating cursors or reading sources."""
    client, url, snapshot, _, streams = checkout
    for invalid in [dict(query='x'), dict(nodeId='top'), dict(direction='both'), dict(view='full'),
                    dict(line=0), dict(file=''), dict(depth=9), dict(maxEdges=241), dict(limit=5)]:
        assert client.post(url, json=start('impact', snapshot) | invalid).status_code == 422
    assert not streams.entries
    wrong_hash = dict(start('position', snapshot), expectedSourceHash='a' * 64)
    page = client.post(url, json=wrong_hash).json()
    assert page['stage'] == 'error' and page['status'] == 409 and 'result' not in page


@pytest.mark.parametrize('kind, page_number, name', [('position', 1, 'last.py'), ('impact', 2, 'mid.py'),
                                                     ('execution', 2, 'mid.py')])
def test_edit_while_materializing_frame(checkout, monkeypatch, kind, page_number, name):
    """A fresh timestamp must never replace earlier evidence if an edit races publication."""
    from atlas import search_stream
    client, url, snapshot, root, _ = checkout
    body = start(kind, snapshot)
    if page_number == 2:
        first = client.post(url, json=body).json()
        body = dict(action='next', streamId=first['streamId'], snapshotId=snapshot,
                    cursor=first['cursor'], waitMs=3000)
    original = search_stream.capture_sources

    def edit_then_capture(*args):
        """Simulate an edit after the engine read, immediately before source stamps are saved."""
        (root / name).write_text('def changed(): pass\n')
        return original(*args)

    monkeypatch.setattr(search_stream, 'capture_sources', edit_then_capture)
    frame = client.post(url, json=body).json()
    assert frame['stage'] == 'error' and frame['status'] == 409 and 'result' not in frame


def test_busy_checkout_rejects_reused_session_id(checkout):
    """A delayed first page cannot bind to a different checkout with the same session ID."""
    client, url, snapshot, _, streams = checkout
    manager = streams.sessions
    body = dict(start('execution', snapshot), waitMs=20)
    with ThreadPoolExecutor(1) as pool:
        with manager.lock:
            first = pool.submit(client.post, url, json=body).result(timeout=1).json()
            assert first['stage'] == 'waiting' and first['cursor'] == 0
            entry = manager.entries[first['checkoutSessionId']]
            original = entry.store
            entry.store = streams.store
        try:
            read = dict(action='next', streamId=first['streamId'], snapshotId=snapshot,
                        cursor=0, waitMs=1000)
            frame = client.post(url, json=read).json()
            assert frame['stage'] == 'error' and frame['status'] == 410
            assert 'result' not in frame and entry.leases == 0
        finally:
            with manager.lock:
                entry.store = original


def test_replay_checks_session_after_source_stats(checkout, monkeypatch):
    """Retirement while file stamps are being verified invalidates even a cached page."""
    from atlas import search_stream
    client, url, snapshot, _, streams = checkout
    page = client.post(url, json=start('execution', snapshot)).json()
    assert page['stage'] == 'preview'
    original = search_stream.check_stamps

    def retire_after_check(*args):
        """Close the old session between file validation and returning the page."""
        original(*args)
        streams.sessions.finish(page['checkoutSessionId'])

    monkeypatch.setattr(search_stream, 'check_stamps', retire_after_check)
    read = dict(action='next', streamId=page['streamId'], snapshotId=snapshot, cursor=0)
    assert client.post(url, json=read).status_code == 410


def test_private_replay_renews_only_verified_reads(checkout, private_api):
    """Busy heartbeats do not prolong the lifetime of an idle checkout."""
    client, url, snapshot, _, streams = checkout
    _, manager, clocks, _, _, sid, _ = private_api
    page = client.post(url, json=start('execution', snapshot)).json()
    assert page['stage'] == 'preview'
    read = dict(action='next', streamId=page['streamId'], snapshotId=snapshot, cursor=0, waitMs=20)
    entry = manager.entries[sid]
    initial = entry.deadline
    clocks.advance(10)
    with ThreadPoolExecutor(1) as pool, entry.store.lock:
        waiting = pool.submit(client.post, url, json=read).result(timeout=1).json()
        assert waiting['stage'] == 'waiting' and waiting['cursor'] == 0
        assert entry.deadline == initial and entry.leases == 0
    assert client.post(url, json=read).json() == page
    assert entry.deadline == initial + 10 and entry.leases == 0


def test_cancel_before_locked_read_does_not_renew_checkout(checkout, private_api, monkeypatch):
    """Cancellation before a deferred snapshot check completes never counts as useful work."""
    from threading import Event
    client, url, snapshot, _, streams = checkout
    _, manager, clocks, _, _, sid, _ = private_api
    entry = manager.entries[sid]
    initial = entry.deadline
    clocks.advance(10)
    entered = Event()
    original = entry.store.assert_snapshot

    def mark_worker(*args):
        """Signal when the worker holds its lease but cannot yet validate the revision."""
        entered.set()
        original(*args)

    monkeypatch.setattr(entry.store, 'assert_snapshot', mark_worker)
    with ThreadPoolExecutor(1) as pool, entry.store.lock:
        body = dict(start('execution', snapshot), waitMs=20)
        first = pool.submit(client.post, url, json=body).result(timeout=1).json()
        assert first['stage'] == 'waiting' and entered.wait(1)
        cancel = dict(action='cancel', streamId=first['streamId'], snapshotId=snapshot)
        assert client.post(url, json=cancel).json()['stage'] == 'cancelled'
    streams.close()
    assert entry.deadline == initial and entry.leases == 0
