"""Покрытие доступно только для закреплённого проекта, без выполнения его тестов."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

import pytest
from fastapi.testclient import TestClient

from atlas import coverage_api, store
from atlas.server import create_app
from atlas.store import StoreError
from test_grouping_cache import legacy_store


@pytest.fixture
def coverage_client(tmp_path):
    """Публикует маленькую карту C#, сохраняя источник и snapshot для проверки read-only."""
    state, project_id, snapshot, original = legacy_store(tmp_path)
    project = tmp_path / 'source'
    project.mkdir()
    source = project / 'Calculator.cs'
    source.write_text('''class Calculator {
  public int Calculate(int value) {
    if (value > 0) return value;
    return 0;
  }
}
''')
    graph = {'nodes': [{'id': 'calculate', 'label': 'Calculate()', 'kind': 'method',
                        'file': 'Calculator.cs', 'line': 2}], 'edges': [],
             'metadata': original['metadata']}
    store.write_json(snapshot, graph)
    state.projects[project_id]['path'] = str(project)
    store.write_json(state.registry, state.projects)
    state.close()
    app = create_app(tmp_path / 'state')
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        yield client, app, project_id, snapshot, source


def test_coverage_endpoint_actual_analysis_and_snapshot_boundaries(coverage_client):
    """Без runtime-отчёта if остаётся неизвестным; stale и unknown не читают соседние проекты."""
    client, app, project_id, snapshot, source = coverage_client
    before_source, before_graph = source.read_bytes(), snapshot.read_bytes()
    route = f'/api/projects/{project_id}/test-coverage'
    body = {'snapshotId': snapshot.parent.name, 'nodeId': 'calculate'}
    response = client.post(route, json=body)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['projectId'] == project_id
    assert data['snapshotId'] == snapshot.parent.name
    assert any(item['kind'] == 'if' and item['runtime']['status'] == 'unknown'
               for item in data['conditions'])
    assert source.read_bytes() == before_source
    assert snapshot.read_bytes() == before_graph
    assert client.post(route, json={**body, 'snapshotId': 'stale'}).status_code == 409
    assert client.post(route, json={**body, 'nodeId': 'missing'}).status_code == 404
    assert client.post('/api/projects/missing/test-coverage', json=body).status_code == 404


@pytest.mark.parametrize('extra', [
    {'command': 'dotnet test'}, {'path': '/tmp/project'}, {'snapshotId': ''},
    {'reportPaths': ['x'] * 9}, {'reportPaths': [1]}, {'reportPaths': ['']},
    {'reportPaths': ['x' * 1025]}, {'nodeId': ''},
])
def test_coverage_transport_limits_and_no_command_input(coverage_client, extra):
    """Форма API запрещает лишние команды и неограниченные значения до запуска анализатора."""
    client, app, project_id, snapshot, source = coverage_client
    response = client.post(f'/api/projects/{project_id}/test-coverage',
                           json={'snapshotId': snapshot.parent.name, **extra})
    assert response.status_code == 422


def test_coverage_snapshot_race_discards_result(coverage_client, monkeypatch):
    """Публикация карты во время анализа не выдаёт результат с прежними ID как актуальный."""
    client, app, project_id, snapshot, source = coverage_client

    def changed(project, revision):
        """Моделирует изменение snapshot после окончания вычислений."""
        raise StoreError('Карта изменилась', 409)

    monkeypatch.setattr(app.state.store, 'assert_snapshot', changed)
    response = client.post(f'/api/projects/{project_id}/test-coverage',
                           json={'snapshotId': snapshot.parent.name})
    assert response.status_code == 409


def test_coverage_concurrency_limit_releases_slot_after_failure(coverage_client, monkeypatch):
    """Два долгих анализа не блокируют сервер; завершение и ошибка освобождают допуск."""
    client, app, project_id, snapshot, source = coverage_client
    both_started, release = Event(), Event()
    lock, calls = Lock(), []

    def blocked(root, graph, revision, node, reports):
        """Задерживает только тестовый анализ, сохраняя независимость двух запросов."""
        with lock:
            calls.append(node)
            if len(calls) == 2:
                both_started.set()
        assert release.wait(5)
        if node == 'fail':
            raise coverage_api.TestCoverageError('Ошибка отчёта', 400)
        return {'snapshotId': revision}

    monkeypatch.setattr(coverage_api, 'build_test_coverage', blocked)
    route = f'/api/projects/{project_id}/test-coverage'
    body = {'snapshotId': snapshot.parent.name}
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, route, json={**body, 'nodeId': 'fail'})
        second = pool.submit(client.post, route, json=body)
        try:
            assert both_started.wait(3)
            assert client.post(route, json=body).status_code == 429
        finally:
            release.set()
        assert first.result().status_code == 400
        assert second.result().status_code == 200
    assert client.post(route, json=body).status_code == 200


def test_permanent_page_requires_current_analysis(coverage_client):
    """A changed filter restarts the selection. Changed facts reject the continuation."""
    client, _, project_id, snapshot, source = coverage_client
    route = f'/api/projects/{project_id}/test-coverage'
    page = {'section': 'conditions', 'limit': 1}
    body = {'snapshotId': snapshot.parent.name, 'page': page}
    first = client.post(route, json=body).json()
    assert first['pagination']['total'] == 1
    page['offset'] = 1
    assert client.post(route, json=body).status_code == 409
    page.update(analysisId=first['analysisId'], query='value')
    result = client.post(route, json=body).json()
    assert result['pagination']['offset'] == 0 and result['analysisId'] != page['analysisId']
    source.write_text(source.read_text().replace('if (value', 'if (value == 2) return 1;\n    if (value'))
    response = client.post(route, json=body)
    assert response.status_code == 409 and 'analysisId' in response.text


def test_view_and_mcp_find_the_same_step_without_graph_copy(coverage_client, monkeypatch):
    """Prove both transports use a pinned reader, including links into the second page."""
    client, app, project_id, snapshot, source = coverage_client
    (source.parent / 'Workflow.feature').write_text('Feature: Bookmarks\n' + ''.join(
        f'  Scenario: Entry {i}\n    Given {"начальные" if i == 51 else "other"} данные\n'
        for i in range(55)))
    route = f'/api/projects/{project_id}/test-coverage'
    assert client.get('/api/projects').json()['coverageView'] == 1
    monkeypatch.setattr(app.state.store, 'comparison_snapshot', lambda *_: pytest.fail('copied the complete graph'))
    monkeypatch.setattr(app.state.store, 'get_graph', lambda *_: pytest.fail('unexpected full graph'))
    base = {'snapshotId': snapshot.parent.name}

    def read(**fields):
        """An API error should expose the actual HTTP body in a test failure."""
        reply = client.post(route, json={**base, **fields})
        assert reply.status_code == 200, reply.text
        return reply.json()

    query = {'query': 'начальные'}
    page = read(page={'section': 'tests', **query})
    match = read(view=query)
    assert page['pagination']['total'] == match['selection']['tests']['total'] == 1
    identifier = page['records'][0]['id']
    assert [row['id'] for row in match['tests']] == [identifier]
    assert not match['selection']['nodes']
    assert read(view={'query': 'no matches anywhere'})['tests'] == []
    initial = read(view={})
    assert len(initial['tests']) == 50
    last = read(view={'testPage': 1, 'analysisId': initial['analysisId']})
    assert len(last['tests']) == 5 and last['selection']['tests']['page'] == 1
    assert [item['id'] for item in last['selection']['nodes']] == ['calculate']
    target = last['tests'][-1]['id']
    deep = read(view={'testId': target})
    assert deep['selection']['tests']['page'] == 1
    assert deep['tests'][-1]['id'] == target
    direct = read(view={'testId': target, 'query': 'not present'})
    assert direct['selection']['filtersCleared'] and direct['tests'][-1]['id'] == target
    assert direct['analysisId'] == initial['analysisId']
    cid = initial['conditions'][0]['id']
    direct = read(view={'conditionId': cid, 'kind': 'loop'})
    assert direct['selection']['filtersCleared'] and direct['conditions'][0]['id'] == cid
    missing = read(view={'testId': 'unknown', 'query': 'not present'})
    assert not missing['selection'].get('filtersCleared') and not missing['tests']
    reset = read(view={**query, 'analysisId': initial['analysisId'], 'testPage': 1})
    assert reset['selection']['tests']['page'] == 0
    source.write_text(source.read_text().replace('value > 0', 'value > 1'))
    assert client.post(route, json={**base, 'view': {'analysisId': last['analysisId']}}).status_code == 409
    assert client.post(route, json={**base, 'page': {}, 'view': {}}).status_code == 422


def test_view_rejects_publication_during_analysis(coverage_client, monkeypatch):
    """Reject a correctly filtered old page if a new snapshot won the publication race."""
    client, app, project_id, snapshot, _ = coverage_client

    def changed(*args):
        raise StoreError('Карта обновилась', 409)

    monkeypatch.setattr(app.state.store, 'assert_snapshot', changed)
    reply = client.post(f'/api/projects/{project_id}/test-coverage',
                        json={'snapshotId': snapshot.parent.name, 'view': {}})
    assert reply.status_code == 409


def test_locator_projection_keeps_only_required_sort_keys():
    """Large symbol lists need labels for local sorting, never source or unrelated nodes."""
    from atlas.coverage_view import MAX_ORDER_KEYS, SYMBOL_PAGE_SIZE, _targets

    graph = {'nodes': [
        {'id': str(i), 'file': 'a.cs', 'label': 'symbol', 'kind': 'method',
         'codeProjectId': 'app', 'source': 'not for the browser'}
        for i in range(SYMBOL_PAGE_SIZE + 1)
    ]}
    graph['nodes'].append({'id': 'foreign', 'file': 'a.cs', 'codeProjectId': 'other'})
    nodes, keys, omitted = _targets(graph, {'nodeId': '0'}, [], [])
    assert [node['id'] for node in nodes] == ['0'] and 'source' not in nodes[0]
    assert not omitted and len(keys) == SYMBOL_PAGE_SIZE
    assert all(set(key) == {'id', 'file', 'label', 'codeProjectId'} for key in keys)
    graph['nodes'].extend({'id': f'extra-{i}', 'file': 'a.cs', 'codeProjectId': 'app'}
                          for i in range(MAX_ORDER_KEYS))
    assert _targets(graph, {'nodeId': '0'}, [], []) == (nodes, [], True)
