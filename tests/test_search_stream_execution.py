"""Streamed execution paths preserve ordinary traversal semantics and early cancellation."""
from hashlib import sha256
import json
from threading import Event

import pytest

from atlas import search_stream_execution as stream
from atlas.api_models import ExecutionPathInput
from atlas.execution_path import build_execution_path
from atlas.mcp_response_budget import json_bytes
from atlas.search_stream_models import Start
from atlas.store import StoreError, write_json
from test_execution_path import method_project
from test_execution_path_snapshot_read import path_app, path_endpoint, path_store


def _request(**fields):
    """Use the production stream input and the snapshot published by the fixture."""
    return Start(**(dict(action='start', kind='execution', nodeId='start', snapshotId='first') | fields))


@pytest.mark.parametrize('node_id', ['start', 'service'])
def test_final_matches_execution_path_api(path_store, node_id):
    """Compare step order and edge confidence with the ordinary HTTP adapter."""
    state, project, _, _ = path_store
    request = _request(nodeId=node_id)
    preview, final = stream.execution_events(state, project, request, Event())
    assert preview['provisional'] and preview['stage'] == 'preview'
    assert preview['result']['scope'] == 'snapshot-calls'
    assert preview['result']['limits']['maxDepth'] == 1
    assert preview['result']['infrastructureCoverage']['status'] == 'not-requested'
    assert final['kind'] == 'execution' and final['stage'] == 'final'
    result = final['result']
    endpoint = path_endpoint(path_app(state, build_execution_path, shared=True))
    expected = endpoint(project, ExecutionPathInput(snapshotId='first', nodeId=node_id,
                                                    maxDepth=request.maxDepth, maxNodes=request.maxNodes))
    assert result['snapshotId'] == 'first' and result['rootNodeId'] == node_id
    assert result['runtimeStatus'] == 'unknown'
    assert result['returnedNodes'] == expected['returnedNodes']
    assert result['totalReachableNodes'] == expected['totalReachableNodes']
    assert result['edges'] == [stream._edge(row) for row in expected['edges']]
    for actual, baseline in zip(result['steps'], expected['steps'], strict=True):
        for key in ('nodeId', 'depth', 'file', 'line', 'sourceStatus', 'kind'):
            assert actual[key] == baseline[key]
        for key in ('currentSourceHash', 'capturedSourceHash', 'status'):
            assert actual['sourceProvenance'][key] == baseline['sourceProvenance'][key]
    assert 'FakeCall' not in json.dumps(result)
    assert 'ADJACENT_METHOD_SECRET' not in json.dumps(result)


def test_demand_stops_before_infrastructure(path_store, monkeypatch):
    """Neither early stop nor an already-cancelled request can enter full graph expansion."""
    state, project, _, _ = path_store
    calls = []

    def spy(*args, **kwargs):
        """Detect full traversal independently from its visible response."""
        calls.append(kwargs['snapshot_calls_only'])
        return build_execution_path(*args, **kwargs)

    monkeypatch.setattr(stream, 'build_execution_path', spy)
    cancelled = Event()
    frames = stream.execution_events(state, project, _request(), cancelled)
    assert next(frames)['result']['edges']
    cancelled.set()
    assert list(frames) == []
    assert list(stream.execution_events(state, project, _request(), cancelled)) == []
    assert calls == [True]


def test_narrow_direct_final_and_snapshot_errors(path_store):
    """Small requests do not need a duplicate pass. Stale and unknown IDs keep their HTTP codes."""
    state, project, _, _ = path_store
    final, = stream.execution_events(state, project, _request(maxDepth=1, maxNodes=1), Event())
    assert final['stage'] == 'final'
    assert final['result']['returnedNodes'] == 1 and final['result']['truncated']
    for request, status in ((_request(snapshotId='stale'), 409), (_request(nodeId='missing'), 404)):
        with pytest.raises(StoreError) as error:
            next(stream.execution_events(state, project, request, Event()))
        assert error.value.status == status


def test_stale_source_is_not_labeled_verified(path_store, method_project):
    """An old captured hash and new working bytes stay distinct on all compact steps."""
    state, project, path, graph = path_store
    root, _, source = method_project
    captured = sha256(source.encode()).hexdigest()
    graph['metadata']['sourceFileHashes'] = {'Service.cs': captured}
    write_json(path, graph)
    (root / 'Service.cs').write_text(source + '\n')
    for frame in stream.execution_events(state, project, _request(), Event()):
        result = frame['result']
        assert result['sourceProvenance']['status'] == 'changed'
        assert result['sourceProvenance']['capturedSourceHash'] == captured
        assert all(row['sourceProvenance']['status'] == 'changed' for row in result['steps'])


def test_dense_response_budget_keeps_connected_nodes(path_store):
    """When edges and long IDs exceed the budget, no dangling IDs or detached nodes remain."""
    state, project, path, graph = path_store
    for number in range(110):
        identifier = str(number) + 'д' * 250
        graph['nodes'].append(dict(id=identifier, label='Next', kind='method', file='Service.cs', line=13))
        for _ in range(3):
            graph['edges'].append(dict(source='start', relation='calls', target=identifier))
    write_json(path, graph)
    _, final = stream.execution_events(state, project, _request(maxNodes=120), Event())
    result = final['result']
    assert json_bytes(result) <= stream.MAX_RESULT_BYTES
    assert result['truncated'] and result['truncation']['responseBytes']
    nodes = {step['nodeId'] for step in result['steps']}
    assert result['returnedNodes'] == len(nodes) > 1
    assert all(e['source'] in nodes and e['target'] in nodes for e in result['edges'])
    assert {e['target'] for e in result['edges']} | {'start'} == nodes
