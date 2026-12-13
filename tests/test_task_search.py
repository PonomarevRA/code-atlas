"""Task retrieval must separate hints from evidence on exactly one snapshot."""
import json

import pytest

from atlas import store
from atlas.agent_activity.events import operation_context
from atlas.task_search import search_task
from atlas.task_terms import path_classifier, plan
from test_checkout_maps_api import private_api
from test_grouping_cache import legacy_store


@pytest.fixture
def task_map(tmp_path):
    """Two overlapping method names, one direct test and two levels of settings evidence."""
    state, project, path, graph = legacy_store(tmp_path)
    graph['nodes'] = [
        dict(id='alt', kind='method', label='.Send()', file='lib/Other.cs', line=6),
        dict(id='main', kind='method', label='.Send()', file='app/Mailer.cs', line=12),
        dict(id='run', kind='method', label='SendCaller', file='app/Program.cs', line=2),
        dict(id='post', kind='method', label='Post', file='app/Client.cs', line=4),
        dict(id='spec', kind='method', label='SendTest', file='suite/MailerTests.cs', line=8),
        dict(id='unit', kind='method', label='Smoke', file='suite/Checks.cs', line=9,
             testFacts={'framework': 'xunit'}),
        dict(id='settings', kind='file', label='appsettings.json', file='app/appsettings.json'),
        dict(id='cfg', kind='file', label='Send.json', file='app/Send.json', value='secret-string'),
        dict(id='unsafe', kind='file', label='Send', file='../outside'),
    ]
    graph['edges'] = [
        dict(source='main', target='post', relation='calls'),
        dict(source='run', target='main', relation='calls'),
        dict(source='spec', target='main', relation='calls'),
        dict(source='unit', target='main', relation='calls'),
        dict(source='main', target='cfg', relation='reads'),
    ]
    store.write_json(path, graph)
    try:
        yield state, project
    finally:
        state.close()


def test_graph_evidence_and_placement(task_map):
    """Preserve qualified owner ranking, call direction, evidence preference and boundaries."""
    page = search_task(*task_map, 'first', 'Кто вызывает Mailer.Send и какие есть тесты?')
    assert page['mode'] == 'context'
    assert [row['id'] for row in page['matches']] == ['main', 'alt']
    assert [row['id'] for row in page['tests']] == ['spec', 'unit']
    assert all(row['reason'] == 'edge' for row in page['tests'])
    assert [(row['id'], row['reason']) for row in page['configs']] == [
        ('cfg', 'edge'), ('settings', 'same-directory')]
    assert [(row['id'], row['direction']) for row in page['related']] == [
        ('run', 'incoming'), ('post', 'outgoing')]
    assert page['related'][0]['anchorId'] == 'main'
    assert 'secret-string' not in json.dumps(page)
    assert 'outside' not in json.dumps(page)
    assert not page['truncated']


def test_caller_also_matched_by_name(task_map):
    """The calling method remains a graph neighbor even if its name contains the query."""
    page = search_task(*task_map, 'first', 'Кто вызывает Send?')
    assert 'run' in {row['id'] for row in page['matches']}
    caller = next(row for row in page['related'] if row['id'] == 'run')
    assert caller['anchorId'] == 'main' and caller['direction'] == 'incoming'


def test_compact_declaration_route(task_map, monkeypatch):
    """A simple question should not hydrate the context graph even with ambiguous short names."""
    state, project = task_map
    monkeypatch.setattr(state, '_read_snapshot_analysis', lambda *a, **kw: pytest.fail('heavy read'))
    page = search_task(state, project, 'first', 'Какой тип возвращает `Mailer.Send`?', 1)
    assert page['mode'] == 'locate'
    assert page['matches'][0]['file'] == 'app/Mailer.cs'
    assert page['truncated'] and not page['related']


@pytest.mark.parametrize('mode', ['context', 'locate'])
def test_snapshot_bound(task_map, mode):
    """No fallback to a newer publication, even for an empty result."""
    with pytest.raises(store.StoreError) as error:
        search_task(*task_map, 'stale', 'UnknownSymbol', mode=mode)
    assert error.value.status == 409


def test_private_endpoint(private_api):
    """Reject ambiguous inputs and preserve checkout scope over HTTP."""
    client, _, _, _, _, sid, snapshot = private_api
    url = f'/api/checkout-sessions/{sid}/search-task'
    payload = dict(snapshotId=snapshot, question='first')
    for invalid in [dict(mode='other'), dict(limit=True), dict(question='  '),
                    dict(question='как и где'), dict(projectId='other')]:
        assert client.post(url, json=payload | invalid).status_code == 422
    assert client.post(url, json=payload | dict(snapshotId='stale')).status_code == 409
    page = client.post(url, json=payload).json()
    assert page['checkoutSessionId'] == sid and page['snapshotId'] == snapshot
    assert page['matches'][0]['file'] == 'service.py'


def test_task_question_omitted_from_journal():
    """Only log the operation and pin, never a question preview."""
    for path in ('/api/checkout-sessions/foo/search-task', '/api/projects/bar/search-task'):
        event = operation_context({'path': path}, {'question': 'private note'})
        assert 'private note' not in json.dumps(event)


def test_terms_and_file_hints():
    """Preserve explicit identifiers, file paths and ordinary words ending in test."""
    assert plan('Где определён Get?')[0] == ('get',)
    assert plan('Where is CashflowService configured?')[0] == ('cashflowservice',)
    assert plan('Where is `get` declared?')[0] == ('get',)
    classify = path_classifier()
    for path in ('latest/contest.py', 'src/Contest.cs'):
        assert classify(path)[1] == 'matches'
    for path in ('src/SomeTest.java', 'src/a.test.js', 'Foo.Tests/Example.cs', 'test/test_orders.py'):
        assert classify(path)[1] == 'tests'


def test_project_marker_has_no_invented_coordinates(tmp_path):
    """Use only the declared snapshot manifest, once, without fabricating a raw ID or a line."""
    from hashlib import sha256
    state, project, path, graph = legacy_store(tmp_path)
    manifest = 'app/package.json'
    facts = dict(id='project-' + sha256(manifest.encode()).hexdigest()[:16], path='app',
                 discoveryVersion='project-discovery-v1', kind='build-project', label='App',
                 modId='js', ruleId='package', modFingerprint='a' * 64, sourceHash='b' * 64,
                 sourceKind='snapshot-captured-source', manifest=manifest)
    graph['nodes'] = [dict(id=str(n), kind='function', file='app/src/app.js', line=n,
                           label='readConfig', codeProjectFacts=facts) for n in (1, 5)]
    store.write_json(path, graph)
    try:
        page = search_task(state, project, 'first', 'readConfig')
        assert page['configs'] == [dict(id=None, line=None, file=manifest, label='package.json',
                                        kind='file', reason='build-manifest')]
    finally:
        state.close()


def test_detail_question_prefers_one_symbol(task_map):
    """Keep attributes for a named test compact and support explicit expansion of the same question."""
    question = 'Какой атрибут xUnit у теста `SendTest`?'
    compact = search_task(*task_map, 'first', question)
    assert compact['mode'] == 'locate'
    assert compact['tests'] == [dict(file='suite/MailerTests.cs', line=8)]
    assert search_task(*task_map, 'first', question, mode='context')['mode'] == 'context'


def test_response_budget_keeps_valid_anchors(tmp_path):
    """Long optional neighbors can be dropped without silently truncating the raw anchor."""
    state, project, path, graph = legacy_store(tmp_path)
    graph['nodes'].append(dict(id='big', label='x' * 16000, file='other.py', line=4, kind='function'))
    graph['edges'].append(dict(source='big', target='first', relation='calls'))
    store.write_json(path, graph)
    try:
        page = search_task(state, project, 'first', 'First')
        assert page['matches'][0]['id'] == 'first'
        assert page['truncated'] and not page['related']
        assert len(json.dumps(page, ensure_ascii=False).encode()) <= 16000
    finally:
        state.close()
