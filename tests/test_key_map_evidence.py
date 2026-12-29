"""Snapshot-pinned evidence on the full-map path API, including native Code Tree sites."""

from hashlib import sha256
import json

import pytest

from atlas.code_tree_adapter import build_graph
from atlas.progressive_map import write_progressive_map
from atlas.snapshot_objects import write_snapshot
from test_code_tree_pilot import binary
from test_progressive_map import project


BASE = '/api/projects/example/map-key-'


def _path(client, root=0, target=1, **options):
    """Read the selected route and fail with the HTTP payload on malformed fixtures."""
    params = {'snapshotId': 'rev1', 'dependencyRoot': root, 'dependencyTarget': target,
              'includeSteps': True, **options}
    response = client.get(BASE + 'path', params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _open(client, location, **changes):
    """Open one selected line, optionally simulating stale or tampered client state."""
    fields = {k: location[k] for k in ('edgeOrdinal', 'sourceHash', 'line', 'nodeId')}
    return client.post(BASE + 'source', json={'snapshotId': 'rev1', **fields, **changes})


def _publish(project, root, graph, inline=False):
    """Serve a plain, chunked or paged snapshot through the production HTTP routes."""
    client, store, snapshot, _ = project
    store.projects['example']['path'] = str(root)
    graph['metadata']['snapshotId'] = snapshot.parent.name
    if inline:
        snapshot.write_text(json.dumps(graph), encoding='utf-8')
    else:
        write_snapshot(snapshot, graph)
    write_progressive_map(store.data_dir, snapshot, graph)
    return client


def _fixture(project, root, text='def start():\n    resolve()\n    resolve()\n'):
    """Two same-name targets, two real calls, one parallel import and a structural link."""
    graph = project[-1]
    for node, name in zip(graph['nodes'], ('start', 'resolve', 'resolve')):
        node.update(file=node['id'] + '.py', label=name + '()', line=1, kind='function')
    (root / 'a.py').write_text(text, encoding='utf-8')
    graph['metadata']['sourceFileHashes'] = {'a.py': sha256(text.encode()).hexdigest()}
    graph['edges'] = [
        {'source': 'a', 'target': 'b', 'relation': 'calls', 'source_location': f'L{line}',
         'confidence': 'EXTRACTED', 'source_file': 'a.py'} for line in (2, 3)
    ] + [
        {'source': 'a', 'target': 'b', 'relation': 'imports'},
        {'source': 'a', 'target': 'b', 'relation': 'defines'},
        {'source': 'a', 'target': 'c', 'relation': 'dispatches_to', 'confidence': 'INFERRED'},
    ]
    return graph


@pytest.mark.parametrize('storage', ['objects', 'pages', 'inline'])
def test_step_identity_and_opt_in(project, tmp_path, monkeypatch, storage):
    """Keep raw direction on incoming paths and never promote a parallel non-call to a call."""
    if storage == 'pages':
        monkeypatch.setattr('atlas.snapshot_objects.PAGE_THRESHOLD', 0)
    graph = _fixture(project, tmp_path)
    client = _publish(project, tmp_path, graph, inline=storage == 'inline')
    monkeypatch.setattr('atlas.progressive_map.read_snapshot', lambda *_: pytest.fail('full graph'))
    monkeypatch.setattr(project[1], 'comparison_snapshot', lambda *_: pytest.fail('full graph'))
    previous = _path(client, includeSteps=False)
    assert set(previous) == {'snapshotId', 'distance', 'nodes', 'found', 'status'}
    assert 'fileBlock' not in previous['nodes'][0]
    response = _path(client, 1, 0, dependencyDirection='incoming')
    assert response['analysis'] == {'status': 'partial', 'omittedEdges': 0, 'truncated': False}
    assert [node['id'] for node in response['nodes']] == ['b', 'a']
    assert all(isinstance(node['fileBlock'], int) for node in response['nodes'])
    step, = response['steps']
    assert (step['source'], step['target'], step['direction']) == ('a', 'b', 'incoming')
    calls, imports = step['relations']
    assert (calls['status'], calls['confidence'], calls['candidate']) == ('available', 'EXTRACTED', False)
    assert [site['line'] for site in calls['locations']] == [2, 3]
    assert all(site['nodeId'] == 'a' and site['file'] == 'a.py' for site in calls['locations'])
    assert imports['relation'] == 'imports' and not imports['locations'] and imports['status'] == 'not-call'
    dispatch, = _path(client, 0, 2)['steps'][0]['relations']
    assert dispatch['candidate'] and dispatch['relation'] == 'dispatches_to' and not dispatch['locations']
    assert _path(client, 0, 0)['steps'] == []
    assert _path(client, 1, 2)['steps'] == []
    assert _path(client, dependencyDepth=0)['status'] == 'depth-exhausted'


def test_source_revalidates_all_coordinates(project, tmp_path):
    """Never emit bytes for a changed caller, an unrelated ordinal, an arbitrary path or a stale snapshot."""
    client = _publish(project, tmp_path, _fixture(project, tmp_path))
    site = _path(client)['steps'][0]['relations'][0]['locations'][0]
    result = _open(client, site).json()
    assert result['text'].splitlines()[site['line'] - result['startLine']] == '    resolve()'
    assert result['snapshotId'] == 'rev1' and result['sourceHash'] == site['sourceHash']
    assert _open(client, site, nodeId='b').status_code == 404
    assert _open(client, site, edgeOrdinal=2).status_code == 404
    assert _open(client, site, file='other.py').status_code == 422
    assert _open(client, site, snapshotId='old').status_code == 409
    assert _open(client, site, line=1).status_code == 409
    assert _open(client, site, sourceHash='0' * 64).status_code == 409
    (tmp_path / 'a.py').write_text('def start():\n    resolve()\n    resolve()\n# changed\n')
    assert _open(client, site).status_code == 409
    changed = _path(client)['steps'][0]['relations'][0]
    assert changed['status'] == 'source-changed' and not changed['locations']


def test_ambiguous_or_missing_site_never_uses_declaration(project, tmp_path):
    """A marker at the declaration line and ambiguous same-line calls cannot prove a site."""
    graph = _fixture(project, tmp_path, text='def start():\n    resolve(); resolve()\n')
    graph['edges'][1].update(source_location='L1', confidence='INFERRED')
    client = _publish(project, tmp_path, graph)
    ambiguous, invalid, _ = _path(client)['steps'][0]['relations']
    assert ambiguous['status'] == 'ambiguous' and not ambiguous['locations']
    assert invalid['status'] == 'unknown' and not invalid['locations'] and invalid['candidate']


def test_same_name_call_targets_keep_separate_sites(project, tmp_path):
    """Two same-name method destinations must not share locations through label matching."""
    graph = _fixture(project, tmp_path, text='def start():\n    first.resolve()\n    second.resolve()\n')
    graph['edges'][1].update(target='c', confidence='INFERRED')
    client = _publish(project, tmp_path, graph)
    for target, line in ((1, 2), (2, 3)):
        step, = _path(client, 0, target)['steps']
        calls, = [r for r in step['relations'] if r['relation'] == 'calls']
        assert [site['line'] for site in calls['locations']] == [line]
        assert calls['candidate'] == (target == 2)


def test_partial_source_failure_and_edge_limits(project, tmp_path, monkeypatch):
    """A single unavailable caller or a dense first pair does not suppress following steps."""
    graph = _fixture(project, tmp_path)
    second = b'def resolve():\n    resolve()\n'
    (tmp_path / 'b.py').write_bytes(second)
    graph['metadata']['sourceFileHashes']['b.py'] = sha256(second).hexdigest()
    graph['edges'] = graph['edges'][:2] + [
        {'source': 'b', 'target': 'c', 'relation': 'calls', 'source_location': 'L2', 'source_file': 'b.py'}]
    (tmp_path / 'a.py').unlink()
    client = _publish(project, tmp_path, graph)
    monkeypatch.setattr('atlas.key_map_evidence.MAX_EDGES_PER_STEP', 1)
    response = _path(client, 0, 2)
    first, last = response['steps']
    assert first['relations'][0]['status'] == 'source-unavailable'
    assert first['truncated'] and response['analysis']['truncated']
    assert last['relations'][0]['locations'][0]['line'] == 2
    monkeypatch.setattr('atlas.key_map_sites.MAX_CHUNKS', 0)
    for step in _path(client, 0, 2)['steps']:
        assert step['truncated'] and step['relations'][0]['status'] == 'limit'


def test_long_path_reads_one_index_batch_without_source_access(project, tmp_path, monkeypatch):
    """The 119-hop route stays within SQLite limits and non-call evidence needs no working tree."""
    graph = project[-1]
    graph['nodes'] = [{'id': str(i), 'label': str(i)} for i in range(120)]
    graph['edges'] = [{'source': str(i), 'target': str(i+1), 'relation': 'imports'} for i in range(119)]
    client = _publish(project, tmp_path, graph)
    monkeypatch.setattr(project[1], 'source_scope', lambda *_: pytest.fail('unexpected source read'))
    result = _path(client, 119, 0, dependencyDirection='incoming')
    assert [step['source'] for step in result['steps']] == [str(i) for i in reversed(range(119))]
    assert not result['analysis']['truncated']


def test_verification_budget_and_partial_locations(project, tmp_path, monkeypatch):
    """An unverifiable marker does not hide another site. Source limits cannot change reachability."""
    graph = _fixture(project, tmp_path)
    graph['edges'][0]['source_file'] = 'other.py'
    client = _publish(project, tmp_path, graph)
    verified = _path(client)['steps'][0]['relations'][0]
    assert verified['unverified'] == ['unknown'] and verified['status'] == 'available'
    assert [site['line'] for site in verified['locations']] == [3]
    monkeypatch.setattr('atlas.key_map_source.MAX_SOURCE_BYTES', 1)
    result = _path(client)
    assert result['found'] and result['analysis']['truncated']
    assert result['steps'][0]['relations'][0]['status'] == 'limit'
    assert _open(client, verified['locations'][0]).status_code == 413


def test_source_rechecks_snapshot_after_verification(project, tmp_path, monkeypatch):
    """A concurrent publication before the final snapshot fence must withhold the excerpt."""
    from atlas.key_map_source import CallSites
    client = _publish(project, tmp_path, _fixture(project, tmp_path))
    site = _path(client)['steps'][0]['relations'][0]['locations'][0]
    original = CallSites.excerpt

    def publish_during_read(self, location):
        """Simulate replacing the canonical document after reading the source."""
        excerpt = original(self, location)
        project[2].write_text('{}')
        return excerpt

    monkeypatch.setattr(CallSites, 'excerpt', publish_during_read)
    response = _open(client, site)
    assert response.status_code == 409 and 'resolve()' not in response.text


def test_native_call_sites(project, tmp_path, binary):
    """Exercise real Code Tree caller coordinates and confidence on Python, C# and C."""
    root = tmp_path / 'repo'
    root.mkdir()
    (root / 'Case.cs').write_text('class Case {\n static void F() {\n  G();\n  G();\n }\n static void G() {}\n}\n')
    (root / 'case.py').write_text('def f():\n    g()\n    g()\n\ndef g():\n    pass\n')
    (root / 'example.c').write_text('int end(int x) {return x;}\nint start(int x) {\n return end(x);\n}\n')
    graph = build_graph(root, tmp_path / 'out')
    client = _publish(project, root, graph)
    index = {node['name']: i for i, node in enumerate(graph['nodes'])}
    for start, end, lines in [('F', 'G', [3, 4]), ('f', 'g', [2, 3]), ('start', 'end', [3])]:
        route = _path(client, index[start], index[end])
        relation, = route['steps'][0]['relations']
        assert relation['candidate'] == (relation['confidence'] == 'INFERRED')
        assert [item['line'] for item in relation['locations']] == lines
        for site in relation['locations']:
            snippet = _open(client, site).json()
            assert end + '(' in snippet['text'].splitlines()[site['line'] - snippet['startLine']]


@pytest.mark.parametrize('line,column,expected', [
    (3, 9, 'available'), (3, 8, 'unknown'), (4, 6, 'unknown'), (7, 9, 'unknown'),
])
def test_c_site_requires_exact_token_and_owner(project, tmp_path, line, column, expected):
    """An unrelated parse error must not obscure a clean call or promote text in comments."""
    text = ('broken ???;\nint start(void) {\n return resolve();\n  // resolve();\n}\n'
            'int other(void) {\n return resolve();\n}\n')
    graph = _fixture(project, tmp_path)
    graph['nodes'][0].update(file='a.c', line=2)
    graph['edges'] = [dict(graph['edges'][0], source_file='a.c', source_location=f'L{line}', column=column)]
    graph['metadata']['sourceFileHashes'] = {'a.c': sha256(text.encode()).hexdigest()}
    (tmp_path / 'a.c').write_text(text)
    client = _publish(project, tmp_path, graph)
    relation, = _path(client)['steps'][0]['relations']
    assert relation['status'] == expected and relation['candidate']
    assert [site['line'] for site in relation['locations']] == ([3] if expected == 'available' else [])
