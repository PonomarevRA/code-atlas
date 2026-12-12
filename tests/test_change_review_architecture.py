"""Prove exact architecture identity, cautious absence and detached delivery."""

from hashlib import sha256
import json
import time

from fastapi.testclient import TestClient

from atlas.change_review_architecture import compare_review_architecture
from atlas.change_review_excerpt import capture_excerpts
from atlas.server import create_app


def _node(identifier, kind='project', owner=None, x=0):
    """Build a component with separate presentation coordinates."""
    return {'id': identifier, 'kind': kind, 'label': identifier, 'ownerId': owner, 'x': x}


def _edge(source, target, *, relation='references', line=1, verified=True):
    """Build an observed relation with independent source proof."""
    return {'source': source, 'target': target, 'relation': relation,
            'facts': [['declared', relation]], 'weight': 1, 'verified': verified,
            'evidence': [{'file': 'service.py', 'line': line, 'verified': verified}]}


def _capture(snapshot, nodes, edges, *, complete=True):
    """Wrap a fixed observation in the existing review-side envelope."""
    return {'snapshotId': snapshot, 'architecture': {'status': 'captured',
            'coverage': {'complete': complete}, 'nodes': nodes, 'edges': edges}}


def test_exact_fact_ids_allow_source_shifts_and_ignore_geometry():
    """Count add/remove separately, and keep repositioned exact facts unchanged."""
    owner, common, old, new = [_node(identifier) for identifier in ('owner', 'common', 'old', 'new')]
    stable_relation = _edge('owner', 'common')
    removed_relation = _edge('owner', 'old')
    before = _capture('a', [owner, common, old], [stable_relation, removed_relation])
    after = _capture('b', [owner, {**common, 'x': 300}, new], [
        _edge('owner', 'common', line=2), _edge('owner', 'new', relation='calls')])
    diff = compare_review_architecture(before, after)
    assert diff['before']['snapshotId'] == 'a' and diff['after']['snapshotId'] == 'b'
    assert diff['counts'] == {'unchanged': 1, 'evidenceChanged': 1, 'removed': 1, 'added': 1}
    assert next(node for node in diff['nodes'] if node['id'] == 'common')['status'] == 'unchanged'
    shifted = next(edge for edge in diff['edges'] if edge['target'] == 'common')
    assert shifted['evidenceChanged'] and shifted['status'] == 'unchanged'

    geometry_only = _capture('c', [owner, {**common, 'x': 400}, old], [
        {**stable_relation, 'route': [[12, 24], [400, 24]]}, removed_relation,
    ])
    geometry = compare_review_architecture(before, geometry_only)
    assert geometry['counts'] == {'unchanged': 2, 'evidenceChanged': 0}
    assert all(node['status'] == 'unchanged' for node in geometry['nodes'])


def test_partial_absence_and_ambiguous_rename_are_unknown():
    """Do not guess a rename or an absent relationship in incomplete coverage."""
    owner = _node('owner')
    old, new = [_node(identifier, 'project', 'owner') for identifier in ('old-component', 'new-component')]
    before = _capture('a', [owner, old], [_edge('owner', old['id'])])
    rename = _capture('b', [owner, new], [_edge('owner', new['id'])])
    absent = _capture('c', [owner], [], complete=False)
    assert {edge['status'] for edge in compare_review_architecture(before, rename)['edges']} == {'unknown'}
    assert compare_review_architecture(before, absent)['edges'][0]['status'] == 'unknown'
    assert compare_review_architecture(before, None)['status'] == 'baseline'


def test_unpinned_evidence_and_legacy_reviews_remain_explicit():
    """Missing historical evidence must not fabricate a removal or an empty architecture."""
    nodes = [_node('owner'), _node('configured')]
    before = _capture('a', nodes, [_edge('owner', 'configured', verified=False)])
    after = _capture('b', nodes, [])
    assert compare_review_architecture(before, after)['edges'][0]['status'] == 'unknown'
    legacy = compare_review_architecture({'snapshotId': 'a'}, {'snapshotId': 'b'})
    assert legacy['status'] == 'unavailable'
    assert legacy['before'] == {'snapshotId': 'a', 'coverage': None}


def test_excerpts_omit_sensitive_lines_and_reject_mismatched_sources(tmp_path):
    """Keep only recognizable call syntax from a verified pinned source."""
    source = tmp_path / 'service.py'
    content = ('password = "fixture-only-omitted"\r\n'
               'return requests.get("https://fixture-user:fixture-password@example.test", token)\r\n')
    source.write_bytes(content.encode())
    digest = sha256(content.encode()).hexdigest()

    def edge_at(line, expected):
        """Describe one verified reference with an independently supplied byte hash."""
        edge = _edge('owner', 'resource', line=line)
        edge['evidence'][0]['sourceHash'] = expected
        return edge

    edges = [edge_at(1, digest), edge_at(2, digest), edge_at(2, '0' * 64)]
    capture_excerpts(tmp_path, edges)
    omitted, captured, stale = [edge['evidence'][0] for edge in edges]
    assert omitted['excerptStatus'] == 'omitted' and 'excerpt' not in omitted
    assert captured['excerpt'] == {'text': 'return requests.get(…)', 'redacted': True}
    assert stale['excerptStatus'] == 'unavailable' and 'excerpt' not in stale
    assert 'fixture-password' not in json.dumps(edges)


def test_excerpt_availability_does_not_change_source_evidence():
    """Treat the optional retained text as presentation of the saved reference."""
    nodes = [_node('owner'), _node('resource')]
    old_edge = _edge('owner', 'resource')
    new_edge = _edge('owner', 'resource')
    new_edge['evidence'][0]['excerpt'] = {'text': 'fetch(…)', 'redacted': True}
    before = _capture('a', nodes, [old_edge])
    after = _capture('b', nodes, [new_edge])
    assert compare_review_architecture(before, after)['counts'] == {'unchanged': 1, 'evidenceChanged': 0}


def _snapshot(client, path, previous=None):
    """Wait for a new, published checkout map revision."""
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        state = client.get(path).json()
        project = state['project']
        assert project['status'] != 'failed', state
        if project['snapshotId'] not in (None, previous) and not state['activeJob']:
            return project['snapshotId']
        time.sleep(.1)
    raise AssertionError('Checkout snapshot did not finish.')


def test_architecture_review_retains_snapshot_bound_http_sources(tmp_path):
    """Build real before/after facts, remove the checkout, and still verify both sides."""
    checkout = tmp_path / 'checkout'
    checkout.mkdir()
    program = checkout / 'service.py'
    template = ('import requests\n\ndef route():\n    return requests.get("https://{}.example.test/orders")\n'
                '{}\ndef stable():\n    return requests.get("https://stable.example.test/orders")\n')
    initial = template.format('before', '')
    changed = template.format('after', '\n\n')
    program.write_text(initial)
    with TestClient(create_app(tmp_path / 'atlas'), base_url='http://127.0.0.1:8765') as client:
        maps = '/api/checkout-sessions'
        response = client.post(maps, json={'checkout': str(checkout), 'ownerKey': 'architecture-fixture'})
        assert response.is_success, response.text
        session_id = response.json()['sessionId']
        path = f'{maps}/{session_id}'
        before = _snapshot(client, path)
        nodes = client.post(path + '/search', json={'snapshotId': before, 'query': 'route'}).json()['nodes']
        entry = next(node['id'] for node in nodes if node['label'] == 'route()')
        result = client.post('/api/change-reviews', json={'sessionId': session_id, 'snapshotId': before,
                                                        'nodeId': entry})
        assert result.is_success, result.text
        review = '/api/change-reviews/' + result.json()['reviewId']
        assert client.get(review + '/architecture').json()['status'] == 'baseline'
        program.write_text(changed)
        assert client.post(path + '/rebuild', json={}).is_success
        after = _snapshot(client, path, previous=before)
        result = client.post(review + '/finish', json={'sessionId': session_id, 'snapshotId': after})
        assert result.is_success, result.text
        assert client.delete(path).is_success
        program.unlink()
        checkout.rmdir()
        comparison = client.get(review + '/architecture').json()
    assert comparison['status'] == 'complete'
    assert comparison['before']['coverage']['complete'] and comparison['after']['coverage']['complete']
    assert comparison['counts'] == {'added': 1, 'removed': 1, 'unchanged': 1, 'evidenceChanged': 1}
    assert comparison['before']['snapshotId'] == before and comparison['after']['snapshotId'] == after
    assert {node['label'] for row in comparison['nodes'] if (node := row['before'])} >= {'before.example.test'}
    assert {node['label'] for row in comparison['nodes'] if (node := row['after'])} >= {'after.example.test'}
    retained = next(edge for edge in comparison['edges'] if edge['evidenceChanged'])
    assert retained['status'] == 'unchanged'
    source_expectations = (('before', initial, 'removed', 7), ('after', changed, 'added', 9))
    for side, text, edge_status, source_line in source_expectations:
        replaced = next(edge for edge in comparison['edges'] if edge['status'] == edge_status)
        source_hash = sha256(text.encode()).hexdigest()
        for edge, line in ((replaced, 4), (retained, source_line)):
            [proof] = edge[side]['evidence']
            assert proof['file'] == 'service.py' and proof['verified']
            assert proof['sourceHash'] == source_hash
            assert proof['line'] == line
            assert proof['excerpt'] == {'text': 'return requests.get(…)', 'redacted': True}
    assert 'https://' not in json.dumps(comparison)
