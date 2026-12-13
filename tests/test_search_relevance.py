"""Search quality, isolated responses and source-stamped reuse for bounded MCP searches."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from atlas import checkout_file_search, store
from atlas.agent_views import search_nodes
from atlas.checkout_compact import compact_checkout_search
from atlas.search_pages import SearchPages
from test_checkout_maps_api import private_api
from test_grouping_cache import legacy_store


def test_name_beats_test_path_before_limit():
    """A late exact definition wins even against hundreds of ID-sorted test matches."""
    nodes = [{'id': f'a{i}', 'file': 'tests/test_launch.py', 'label': 'value'} for i in range(300)]
    nodes.extend([{'id': 'b', 'label': 'launch()', 'file': 'tests/run.py'},
                  {'id': 'z', 'label': 'App.launch()', 'file': 'app.py'}])
    found = search_nodes({'nodes': nodes}, 'LAUNCH', 1)
    assert found['nodes'][0]['id'] == 'z'
    assert found['nodes'][0]['matchReason'] == 'name'
    assert found['total'] == 302 and found['truncated']
    assert search_nodes({'nodes': nodes}, 'test_launch', 1)['nodes'][0]['matchReason'] == 'path'


def test_native_activity_is_released_on_search_failure(monkeypatch):
    """The native scheduling hint ends even when the graph or its proof is invalid."""
    import sys
    from unittest.mock import Mock
    from atlas.search_activity import interactive_search

    foundation = Mock()
    process = foundation.NSProcessInfo.processInfo.return_value
    monkeypatch.setitem(sys.modules, 'Foundation', foundation)
    monkeypatch.delitem(sys.modules, 'AppKit', raising=False)
    with interactive_search():
        process.beginActivityWithOptions_reason_.assert_not_called()
    monkeypatch.setitem(sys.modules, 'AppKit', Mock())
    with pytest.raises(ValueError, match='changed'):
        with interactive_search():
            raise ValueError('changed')
    process.beginActivityWithOptions_reason_.assert_called_once_with(
        foundation.NSActivityUserInitiatedAllowingIdleSystemSleep, 'Code Atlas search')
    process.endActivity_.assert_called_once_with(process.beginActivityWithOptions_reason_.return_value)


def test_caption_and_route_are_distinct_matches_not_edges():
    """Only matching visible control IDs suggest exact route segments, never hidden DOM attributes."""
    graph = {'metadata': {'htmlPreviewText': {'p.html': {'button': 'Обновить карту ↻'}}}, 'edges': [],
             'nodes': [{'id': 'button', 'label': 'button#refresh', 'kind': 'markup', 'file': 'p.html',
                        'htmlFacts': {'tag': 'button'}},
                       {'id': 'handler', 'label': 'handle()', 'file': 'app.py',
                        'entrypointFacts': [{'kind': 'http', 'route': '/projects/{id}/refresh'}]},
                       {'id': 'other', 'label': 'skip()', 'file': 'app.py',
                        'entrypointFacts': [{'kind': 'http', 'route': '/refresh_all'}]}]}
    found = compact_checkout_search(search_nodes(graph, 'обновить карту'))
    button, candidate = found['nodes']
    assert button['matchReason'] == 'ui-caption'
    assert candidate['candidateForControl'] == button['id']
    assert candidate['candidateRoute'] == '/projects/{id}/refresh'
    assert candidate['matchReason'] == 'control-route-candidate'
    assert not graph['edges']
    assert search_nodes(graph, 'Обновить карту', include_hints=False)['total'] == 1
    assert search_nodes(graph, 'Обновить карту', exclude_kinds=['markup'])['total'] == 0


def test_one_large_decode_and_fresh_pages_without_registry_lock(tmp_path, monkeypatch):
    """Cold reads share one private graph, leaving registry operations available while it loads."""
    state, project, _, _ = legacy_store(tmp_path)
    monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 0)
    started, release = Event(), Event()
    reads = []
    original = state._read_graph

    def load(path):
        """Pause the first oversized decode to exercise overlapping requests."""
        reads.append(path)
        started.set()
        assert release.wait(5)
        return original(path)

    monkeypatch.setattr(state, '_read_graph', load)
    try:
        with ThreadPoolExecutor(8) as pool:
            requests = [pool.submit(state.search_project_nodes, project, 'first', '') for _ in range(8)]
            assert started.wait(5)
            assert state.lock.acquire(timeout=1)
            state.lock.release()
            release.set()
            pages = [task.result(timeout=5) for task in requests]
        assert len(reads) == 1 and not state._published_graph
        pages[0]['nodes'].clear()
        assert pages[1]['nodes']
        assert state.search_project_nodes(project, 'first', '') == pages[1]
        assert len(reads) == 1
        state.search_project_nodes(project, 'first', '', 1)
        assert len(reads) == 2
    finally:
        release.set()
        state.close()


def test_large_compact_queries_share_one_index_without_losing_facts(tmp_path, monkeypatch):
    """Different searches share one decode, retain exact ranking, and never affect full previews."""
    state, project, path, graph = legacy_store(tmp_path)
    graph['metadata'].update(snapshotId='first', htmlPreviewText={'index.html': {'control': 'Открыть'}})
    graph['nodes'] = [{'id': str(i), 'kind': 'function', 'label': 'other'} for i in range(260)]
    graph['nodes'].extend([
        {'id': 'control', 'label': 'button#launch', 'kind': 'markup', 'file': 'index.html',
         'htmlFacts': {'tag': 'button'}},
        {'id': 'handler', 'label': 'run()', 'entrypointFacts': [{'kind': 'http', 'route': '/api/launch'}]},
        {'id': 'symbol', 'label': 'Demo.calculate()', 'source_file': 'service.py',
         'comment': 'full only', 'memberFacts': {'name': 'nested-fact'}},
    ])
    store.write_json(path, graph)
    monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 0)
    original = state._read_graph
    reads = []

    def counted(source):
        """Track all actual graph materializations across concurrent searches."""
        reads.append(source)
        return original(source)

    monkeypatch.setattr(state, '_read_graph', counted)
    queries = ['Открыть', 'nested-fact', 'run', 'calculate', 'service.py', 'other', 'absent', '']
    try:
        with ThreadPoolExecutor(8) as pool:
            tasks = [pool.submit(state.search_project_nodes, project, 'first', q, 3, None, True) for q in queries]
            for query, task in zip(queries, tasks):
                assert task.result(timeout=5) == compact_checkout_search(search_nodes(graph, query, 3))
        assert reads == [path] and not state._published_graph
        assert state.search_project_nodes(project, None, 'Открыть', 3, ['markup'], True)['total'] == 0
        full = state.search_project_nodes(project, 'first', 'calculate', 3)
        assert full['nodes'][0]['comment'] == 'full only'
        assert len(reads) == 2
        graph['nodes'][-1]['memberFacts']['name'] = 'updated-fact'
        store.write_json(path, graph)
        assert state.search_project_nodes(project, 'first', 'nested-fact', 3, compact=True)['total'] == 0
        assert state.search_project_nodes(project, 'first', 'updated-fact', 3, compact=True)['total'] == 1
        assert len(reads) == 3
        state._search_pages.clear()
        assert state._search_pages.compact_index is None
    finally:
        state.close()


def test_compact_index_over_budget_falls_back_to_complete_search(tmp_path, monkeypatch):
    """Even a tight memory limit must not produce an empty or partial page."""
    from atlas import compact_search_index
    state, project, _, graph = legacy_store(tmp_path)
    monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 0)
    monkeypatch.setattr(compact_search_index, 'MAX_PACKED_BYTES', 1)
    try:
        graph['metadata']['snapshotId'] = 'first'
        expected = compact_checkout_search(search_nodes(graph, ''))
        assert state.search_project_nodes(project, 'first', '', compact=True) == expected
        assert state._search_pages.compact_index is None
    finally:
        state.close()


def test_stale_large_decode_cannot_enter_new_revision(tmp_path, monkeypatch):
    """A rewrite under an identical snapshot label forces a controlled conflict."""
    state, project, path, graph = legacy_store(tmp_path)
    monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 0)
    original = state._read_graph

    def replace(source):
        """Simulate a producer touching the file after the first read."""
        result = original(source)
        graph['nodes'].append({'id': 'changed', 'file': 'next.js'})
        store.write_json(path, graph)
        return result

    monkeypatch.setattr(state, '_read_graph', replace)
    try:
        with pytest.raises(store.StoreError) as conflict:
            state.search_project_nodes(project, 'first', 'changed')
        assert conflict.value.status == 409
        assert not state._search_pages.pages
    finally:
        state.close()


def test_repeated_pages_respect_byte_and_record_cap(monkeypatch):
    """Oversized responses are not retained, and old pages cannot grow without bound."""
    pages = SearchPages()
    monkeypatch.setattr(pages, 'MAX_BYTES', 70)
    for value in range(25):
        pages.publish(value, {'key': value})
    assert pages.size <= 70 and pages.read(0) is None
    pages.publish(100, {'large': 'x' * 100})
    assert pages.read(100) is None and pages.read(24) == {'key': 24}
    pages.clear()
    assert pages.size == 0 and not pages.pages


def test_compact_search_is_applied_before_http_limit(private_api, monkeypatch):
    """A small result remains accessible even if its full previews exceed the transport budget."""
    client, manager, _, _, _, sid, snapshot = private_api
    response = {'snapshotId': snapshot, 'nodes': [{'id': 'one', 'comment': 'x' * 70000, 'matchReason': 'name'}]}
    monkeypatch.setattr(manager.entries[sid].store, 'search_project_nodes', lambda *args: response)
    url = f'/api/checkout-sessions/{sid}/search'
    body = {'snapshotId': snapshot, 'query': 'one'}
    assert client.post(url, json=body).status_code == 413
    result = client.post(url, json={**body, 'compact': True})
    assert result.status_code == 200
    assert result.json()['nodes'] == [{'id': 'one', 'matchReason': 'name'}]


def test_early_search_hands_off_to_pinned_graph(private_api, monkeypatch):
    """A truncated file lookup keeps file provenance and points at the published revision."""
    client, _, _, _, _, sid, snapshot = private_api
    monkeypatch.setattr(checkout_file_search, 'MAX_AST_NODES', 1)
    result = client.post(f'/api/checkout-sessions/{sid}/file-search',
                         json={'path': 'service.py', 'query': 'first'})
    assert result.status_code == 200
    payload = result.json()
    assert payload['coverage']['astLimited']
    assert payload['nextCalls'][0]['arguments']['snapshotId'] == snapshot
    assert payload['nextCalls'][0]['tool'] == 'search_checkout_nodes'


def test_search_blocks_preserve_cross_block_controls_unicode_and_exclusions(monkeypatch):
    """A later route must survive a caption match, even when unrelated blocks are skipped."""
    from atlas import compact_search_index as module
    nodes = [{'id': str(i), 'kind': 'function', 'label': 'Other'} for i in range(780)]
    nodes[0].update(label='button#send', kind='markup', file='view', htmlFacts={'tag': 'button'})
    nodes[515].update(label='Küche', memberFacts={'name': 'Straße'})
    nodes[-1].update(label='Run', entrypointFacts=[{'kind': 'http', 'route': '/api/send'}])
    graph = {'nodes': nodes, 'metadata': {'htmlPreviewText': {'view': {'0': 'Начать'}}}}
    index = module.build_compact_index(('s',), graph)
    for query in ('начать', 'strasse', 'küche', '', 'other', 'absent', 'other 22'):
        for excluded in ([], ['markup'], ['function']):
            actual = index.search(query, 3, excluded)
            expected = search_nodes(graph, query, 3, excluded)
            assert compact_checkout_search(actual) == compact_checkout_search(expected)
    monkeypatch.setattr(module, 'MAX_BLOCK_TERMS', 12)
    assert module.build_compact_index(('s',), graph) is None
