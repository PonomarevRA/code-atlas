"""As Git reads a directed call projection, independently of the viewport and whole-graph API."""
from atlas.progressive_map import write_progressive_map
from test_progressive_map import project  # noqa: F401 - reuse the registered project fixture

URL = '/api/projects/example/map-calls'


def publish(project, edges):
    """Publish repeated names in different files and a method with no edges."""
    client, store, snapshot, graph = project
    graph['nodes'] = [
        {'id': str(i), 'label': 'Запрос()' if i < 2 else f'Parse{i}()', 'kind': 'method',
         'line': i + 1, 'file': f'src/Module_{i}.cs', 'community': 'g'} for i in range(64)]
    graph['edges'] = [{'source': str(a), 'target': str(b), 'relation': rel, 'confidence': fact}
                      for a, b, rel, fact in edges]
    write_progressive_map(store.data_dir, snapshot, graph)
    return client


def test_count_before_paging_and_discard_other_relations(project, monkeypatch):
    """Calls hidden behind 40 other edges remain visible, including self-loops and parallel evidence."""
    edges = [(i, 0, 'uses', 'INFERRED') for i in range(1, 45)]
    edges += [(i, 0, 'calls', 'INFERRED') for i in range(45, 54)]
    edges += [(51, 0, 'calls', 'EXTRACTED'), (0, 0, 'calls', 'INFERRED'), (0, 1, 'calls', 'EXTRACTED')]
    client = publish(project, edges)

    def reject(*_):
        """A valid index must not need the full document."""
        raise AssertionError('Full read')

    monkeypatch.setattr('atlas.progressive_map.read_snapshot', reject)
    args = {'snapshotId': 'rev1', 'ordinal': 0}
    result = client.get(URL, params=args).json()
    assert result['snapshotId'] == 'rev1' and result['analysisStatus'] == 'partial'
    assert result['node']['ord'] == 0
    assert result['incoming']['total'] == 10
    first = result['incoming']['items']
    assert len(first) == result['pageSize'] == 6
    assert first[0]['ord'] == 51 and first[0]['count'] == 2
    assert first[0]['extracted'] == first[0]['inferred'] == 1
    assert first[1]['ord'] == 0 and first[1]['expandable'] and not first[0]['expandable']
    assert [(n['ord'], n['expandable']) for n in result['outgoing']['items']] == [(0, True), (1, False)]
    page = client.get(URL, params={**args, 'direction': 'incoming', 'incoming': 6}).json()
    assert 'outgoing' not in page
    assert [n['ord'] for n in first + page['incoming']['items']] == [51, 0, 45, 46, 47, 48, 49, 50, 52, 53]
    assert client.get(URL, params={**args, 'incoming': 10}).status_code == 400
    assert client.get(URL, params={**args, 'ordinal': 300}).status_code == 404
    assert client.get(URL, params={**args, 'ordinal': -1}).status_code == 422
    assert client.get(URL, params={'snapshotId': 'stale'}).status_code == 409


def test_search_is_literal_paged_and_uses_both_endpoints(project):
    """Duplicate names, Unicode, punctuation and direction must not erase valid symbols."""
    client = publish(project, [(i, 1, 'calls', None) for i in [0, *range(2, 14)]] + [(15, 1, 'uses', None)])

    def get(**params):
        """Read one bounded request."""
        return client.get(URL, params={'snapshotId': 'rev1', **params}).json()

    assert [n['id'] for n in get(query='зАПРОС')['matches']] == ['0', '1']
    assert [n['ord'] for n in get(query='module_1.cs')['matches']] == [1]
    assert get(query='Module%1.cs')['matches'] == []
    assert get(query='Parse15')['matches'] == []
    assert get(query='Parse')['more']
    assert not get(query='Parse', offset=6)['more']
    assert get(query='Parse12')['matches'][0]['ord'] == 12
    assert get()['node']['ord'] in range(14)
    assert get(ordinal=1)['incoming']['total'] == 13


def test_empty_projection(project):
    """Non-call relations do not masquerade as calls."""
    client = publish(project, [(1, 2, 'inherits', None)])
    result = client.get(URL, params={'snapshotId': 'rev1'}).json()
    assert result['node'] is None and not result['starts']


def test_explain_is_opt_in_and_has_no_source_or_query(project):
    """Instrumentation must preserve every field, including partial status and page order."""
    client = publish(project, [(i, 0, 'calls', 'INFERRED') for i in range(1, 15)])
    for params in [dict(query='Parse', offset=6), dict(query='NeverLogged'), {}, dict(ordinal=0, direction='incoming')]:
        args = {'snapshotId': 'rev1', **params}
        plain = client.get(URL, params=args).json()
        instrumented = client.get(URL, params={**args, 'explain': True}).json()
        plan = instrumented.pop('explain')
        assert plain == instrumented and 'explain' not in plain
        assert plan['elapsedMs'] >= 0 and plan['inputNodes'] == 64
        assert 'NeverLogged' not in str(plan) and 'Module_' not in str(plan)
        if params.get('query') == 'Parse':
            assert plan['returnedRows'] == 6 and plan['more']
            assert 0 <= plan['firstRowMs'] <= plan['elapsedMs']
        elif params.get('query'):
            assert plan['returnedRows'] == 0 and 'firstRowMs' not in plan
        elif 'ordinal' in params:
            assert plan['distinctPeers'] == {'incoming': 14} and plan['returnedRows'] == 6
