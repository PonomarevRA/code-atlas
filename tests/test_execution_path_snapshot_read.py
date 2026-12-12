"""Trusted path reads share immutable snapshots and copy only their bounded results."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from atlas import server, store
from atlas.api_models import ExecutionPathInput
from atlas.execution_path import build_execution_path
from atlas.graph_analysis_api import register_graph_analysis_routes
from atlas.infrastructure.index import infrastructure_index
from test_execution_path import method_project
from test_grouping_cache import legacy_store
from test_jobs import fake_build


@pytest.fixture
def path_store(tmp_path, method_project):
    """
    Publish a real source fixture while keeping its store owned by one test.
    """
    root, graph, _ = method_project
    state, project_id, graph_path, _ = legacy_store(tmp_path)
    store.write_json(graph_path, graph)
    state.projects[project_id]['path'] = str(root)
    store.write_json(state.registry, state.projects)
    try:
        yield state, project_id, graph_path, graph
    finally:
        state.close()


def path_app(state, builder, *, shared=False):
    """
    Register only the analysis boundary and preserve its controlled HTTP errors.
    """
    app = FastAPI()

    @app.exception_handler(store.StoreError)
    async def store_error(request, error):
        """
        Expose snapshot conflicts as HTTP409 without a full composition-root startup.
        """
        return JSONResponse({'error': str(error)}, status_code=error.status)

    register_graph_analysis_routes(app, state, path_builder=builder,
                                   path_reads_shared_graph=shared)
    return app


def path_endpoint(app):
    """
    Return the raw endpoint so result aliasing is tested before JSON serialization.
    """
    for route in app.routes:
        if route.path == '/api/projects/{project_id}/execution-path':
            return route.endpoint
    raise AssertionError('Execution-path route was not registered')


def stable_facts(value):
    """
    Remove only safe-reader timestamps when comparing independent real analyses.
    """
    if isinstance(value, dict):
        return {key: stable_facts(item) for key, item in value.items()
                if key not in {'sourceReadAt', 'currentReadAt'}}
    if isinstance(value, list):
        return [stable_facts(item) for item in value]
    return value


def test_production_path_copies_no_full_graph_and_preserves_facts(tmp_path, method_project, monkeypatch):
    """
    The real composition root shares builtin input without changing graph or path facts.
    """
    root, graph, _ = method_project
    state, project_id, graph_path, _ = legacy_store(tmp_path)
    store.write_json(graph_path, graph)
    state.projects[project_id]['path'] = str(root)
    store.write_json(state.registry, state.projects)
    pinned_root, pinned_graph = state.comparison_snapshot(project_id)
    expected = build_execution_path(pinned_root, pinned_graph, 'start', 'first', 2, 3)
    state.close()
    captured = graph_path.read_bytes()

    def bounded_copy(value):
        """
        Reject whole-map copying on the normal production execution-path route.
        """
        assert not (isinstance(value, dict) and 'nodes' in value and 'edges' in value)
        return deepcopy(value)

    monkeypatch.setattr(store, 'deepcopy', bounded_copy)
    with TestClient(server.create_app(tmp_path / 'state'), base_url='http://127.0.0.1:8765') as client:
        response = client.post(f'/api/projects/{project_id}/execution-path',
                               json={'snapshotId': 'first', 'nodeId': 'start', 'maxDepth': 2, 'maxNodes': 3})
        assert response.status_code == 200, response.text
        assert stable_facts(response.json()) == stable_facts(expected)
        with client.app.state.store.lock:
            published = client.app.state.store._published_snapshot(project_id, graph_path)
            assert published['nodes'] == graph['nodes']
            assert published['edges'] == graph['edges']
    assert graph_path.read_bytes() == captured


def test_default_custom_path_builder_keeps_private_mutable_graph(path_store):
    """
    Direct registration cannot opt arbitrary builders into shared mutable state by accident.
    """
    state, project_id, graph_path, graph = path_store
    graph['nodes'][0]['nested'] = {'value': 'captured'}
    store.write_json(graph_path, graph)
    observed = []

    def mutable_builder(root, snapshot, node_id, snapshot_id, max_depth, max_nodes):
        """
        Mutate nested input to expose a mistakenly shared custom-builder graph.
        """
        observed.append(snapshot['nodes'][0]['nested']['value'])
        snapshot['nodes'][0]['nested']['value'] = 'builder only'
        snapshot['metadata']['builderOnly'] = True
        return {'rootNodeId': node_id, 'snapshotId': snapshot_id}

    endpoint = path_endpoint(path_app(state, mutable_builder))
    body = ExecutionPathInput(snapshotId='first', nodeId='start')
    assert endpoint(project_id, body) == endpoint(project_id, body)
    assert observed == ['captured', 'captured']
    with state.lock:
        published = state._published_snapshot(project_id, graph_path)
        assert published['nodes'][0]['nested']['value'] == 'captured'
        assert 'builderOnly' not in published['metadata']


def test_server_adapter_captures_late_builder_before_its_private_copy(path_store, monkeypatch):
    """
    A replacement during copying cannot redirect invocation or mutate published input.
    """
    state, project_id, graph_path, _ = path_store
    endpoint = path_endpoint(path_app(state, server._build_path_from_shared_snapshot, shared=True))
    calls = []

    def late_builder(root, snapshot, node_id, snapshot_id, max_depth, max_nodes):
        """
        Exercise the mutability supported by the server's replacement adapter.
        """
        snapshot['nodes'][0]['label'] = 'replacement only'
        calls.append(node_id)
        return {'rootNodeId': node_id, 'snapshotId': snapshot_id}

    def unexpected_builder(*args):
        """
        Fail if the adapter looks up the global callable again after copying.
        """
        raise AssertionError('Builder changed between identity check and invocation')

    def replaced_during_copy(snapshot):
        """
        Change the global only after the adapter must have captured its callable.
        """
        monkeypatch.setattr(server, 'build_execution_path', unexpected_builder)
        return deepcopy(snapshot)

    monkeypatch.setattr(server, 'build_execution_path', late_builder)
    monkeypatch.setattr(server, 'deepcopy', replaced_during_copy)
    result = endpoint(project_id, ExecutionPathInput(snapshotId='first', nodeId='start'))
    assert result['rootNodeId'] == 'start'
    assert calls == ['start']
    with state.lock:
        assert state._published_snapshot(project_id, graph_path)['nodes'][0]['label'] == 'Start'


@pytest.mark.parametrize('copy_stage', ['result', 'custom-input'])
def test_path_copy_does_not_block_pinned_source_lookup(path_store, monkeypatch, copy_stage):
    """
    A source lookup completes while bounded output or custom input copying remains paused.
    """
    state, project_id, _, _ = path_store
    copying, release, source_done = Event(), Event(), Event()

    def readonly_builder(root, snapshot, node_id, snapshot_id, max_depth, max_nodes):
        """
        Return one shared nested fact so bounded copy-out is required.
        """
        return {'rootNodeId': node_id, 'fact': snapshot['nodes'][0]}

    def paused_copy(value):
        """
        Pause only result copying and reject any complete input-map deepcopy.
        """
        assert not (isinstance(value, dict) and 'nodes' in value and 'edges' in value)
        if copy_stage == 'result' and isinstance(value, dict) and 'rootNodeId' in value:
            copying.set()
            assert release.wait(5)
        return deepcopy(value)

    def paused_custom_input(snapshot):
        """
        Hold a late replacement's private input copy outside the registry lock.
        """
        copying.set()
        assert release.wait(5)
        return deepcopy(snapshot)

    def source_lookup():
        """
        Mark completion only after acquiring the same global store lock as production source reads.
        """
        result = state.source_snapshot(project_id, 'start', 'first')
        source_done.set()
        return result

    builder = readonly_builder
    if copy_stage == 'custom-input':
        monkeypatch.setattr(server, 'build_execution_path', readonly_builder)
        monkeypatch.setattr(server, 'deepcopy', paused_custom_input)
        builder = server._build_path_from_shared_snapshot
    endpoint = path_endpoint(path_app(state, builder, shared=True))
    monkeypatch.setattr(store, 'deepcopy', paused_copy)
    with ThreadPoolExecutor(max_workers=2) as workers:
        path = workers.submit(endpoint, project_id, ExecutionPathInput(snapshotId='first', nodeId='start'))
        try:
            assert copying.wait(5)
            source = workers.submit(source_lookup)
            assert source_done.wait(5), 'Source lookup waited for path copying'
            assert not release.is_set()
        finally:
            release.set()
        assert source.result(timeout=5)[1]['id'] == 'start'
        assert path.result(timeout=5)['rootNodeId'] == 'start'


@pytest.mark.parametrize('stale_metadata', [False, True])
def test_shared_path_rejects_stale_selection_before_builder(path_store, monkeypatch, stale_metadata):
    """
    Both pinned registry identity and captured metadata are checked before analysis starts.
    """
    state, project_id, graph_path, _ = path_store
    calls = []

    def reader(*args):
        """
        Record any forbidden analysis of a stale revision.
        """
        calls.append(True)
        return {}

    selected = 'older'
    if stale_metadata:
        with state.lock:
            published = state._published_snapshot(project_id, graph_path)
        monkeypatch.setattr(state, '_published_snapshot',
                            lambda *args: {**published, 'metadata': {'snapshotId': 'other'}})
        selected = 'first'
    endpoint = path_endpoint(path_app(state, reader, shared=True))
    with pytest.raises(store.StoreError) as rejected:
        endpoint(project_id, ExecutionPathInput(snapshotId=selected, nodeId='start'))
    assert rejected.value.status == 409
    assert calls == []


@pytest.mark.parametrize('publication_stage', ['analysis', 'result-copy'])
def test_shared_path_rejects_concurrent_publication(path_store, monkeypatch, publication_stage):
    """
    Publication during analysis or output copying makes the old response fail with409.
    """
    state, project_id, graph_path, _ = path_store
    entered, release = Event(), Event()
    newer_path = graph_path.parent.parent / 'newer' / graph_path.name
    store.write_json(newer_path, fake_build(graph_path.parent, newer_path.parent))

    def held_reader(root, snapshot, node_id, snapshot_id, max_depth, max_nodes):
        """
        Keep the pinned old graph alive while the registry points to another snapshot.
        """
        if publication_stage == 'analysis':
            entered.set()
            assert release.wait(5)
        assert snapshot['nodes'][0]['id'] == 'start'
        return {'rootNodeId': node_id}

    def held_output(value):
        """
        Pause bounded response ownership transfer after analysis already returned.
        """
        if publication_stage == 'result-copy' and isinstance(value, dict) and 'rootNodeId' in value:
            entered.set()
            assert release.wait(5)
        return deepcopy(value)

    endpoint = path_endpoint(path_app(state, held_reader, shared=True))
    monkeypatch.setattr(store, 'deepcopy', held_output)
    with ThreadPoolExecutor(max_workers=1) as workers:
        reading = workers.submit(endpoint, project_id, ExecutionPathInput(snapshotId='first', nodeId='start'))
        try:
            assert entered.wait(5)
            with state.lock:
                state.projects[project_id]['_graph'] = str(newer_path)
                state._published_snapshot(project_id, newer_path)
        finally:
            release.set()
        with pytest.raises(store.StoreError) as rejected:
            reading.result(timeout=5)
    assert rejected.value.status == 409


def test_shared_path_detaches_nested_infrastructure_cache_results(path_store):
    """
    Mutating raw endpoint output cannot alter facts retained by the shared infrastructure index.
    """
    state, project_id, graph_path, _ = path_store
    root = graph_path.parent / 'python-source'
    root.mkdir()
    (root / 'producer.py').write_text('import kafka\ndef send():\n producer.send("assets", value=payload)\n')
    graph = {'nodes': [{'id': 'send', 'label': 'send()', 'kind': 'function',
                        'file': 'producer.py', 'line': 2}], 'edges': [], 'metadata': {}}
    store.write_json(graph_path, graph)
    state.projects[project_id]['path'] = str(root)
    endpoint = path_endpoint(path_app(state, server._build_path_from_shared_snapshot, shared=True))
    body = ExecutionPathInput(snapshotId='first', nodeId='send')
    first = endpoint(project_id, body)
    expected = stable_facts(first)
    first['infrastructureCoverage']['configurationDiscovery']['status'] = 'response only'
    first['steps'][0]['infrastructure'][0]['evidence'].append({'file': 'response only'})
    second = endpoint(project_id, body)
    assert stable_facts(second) == expected
    with state.lock:
        published = state._published_snapshot(project_id, graph_path)
    index = infrastructure_index(root, published, 'first')
    assert index.coverage['configurationDiscovery']['status'] == 'complete'
    assert index.facts['producer.py'][0]['evidence'] == []
    assert published['nodes'] == graph['nodes']


def test_eight_shared_builtin_paths_preserve_graph_and_independent_results(path_store, monkeypatch):
    """
    Concurrent builtin paths share immutable input while each caller owns its returned tree.
    """
    state, project_id, graph_path, graph = path_store
    endpoint = path_endpoint(path_app(state, server._build_path_from_shared_snapshot, shared=True))

    def bounded_copy(value):
        """
        Reject a full input copy even when concurrent callers overlap.
        """
        assert not (isinstance(value, dict) and 'nodes' in value and 'edges' in value)
        return deepcopy(value)

    monkeypatch.setattr(store, 'deepcopy', bounded_copy)
    body = ExecutionPathInput(snapshotId='first', nodeId='start', maxDepth=2, maxNodes=3)
    with ThreadPoolExecutor(max_workers=8) as workers:
        futures = [workers.submit(endpoint, project_id, body) for _ in range(8)]
        results = [future.result(timeout=10) for future in futures]
    expected = stable_facts(results[0])
    assert all(stable_facts(result) == expected for result in results)
    results[0]['steps'][0]['events'].append({'kind': 'response only'})
    assert all(stable_facts(result) == expected for result in results[1:])
    with state.lock:
        published = state._published_snapshot(project_id, graph_path)
        assert published['nodes'] == graph['nodes']
        assert published['edges'] == graph['edges']
