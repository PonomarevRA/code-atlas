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
