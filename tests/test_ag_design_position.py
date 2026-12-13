"""Regression for a Python class saved as a generic Graphify symbol."""

from hashlib import sha256

import pytest

from atlas.position_context import PositionContextInput, build_position_context


def catalog_graph(root, callers=0, expression='return Catalog()'):
    """Capture a plain class node and one independent source file per caller."""
    sources = {'catalog.py': 'class Catalog:\n    pass\n'}
    nodes = [{'id': 'cls', 'file': 'catalog.py', 'line': 1, 'kind': 'symbol', 'label': 'Catalog'}]
    edges = []
    for index in range(callers):
        name = f'app{index}'
        file = f'{name}.py'
        header = 'import logging\n    ' if index % 2 else 'with managed():\n        '
        sources[file] = f'def {name}():\n    {header}{expression}\n'
        nodes.append({'id': name, 'file': file, 'label': f'{name}()', 'kind': 'function', 'line': 1})
        edges.append({'source': name, 'target': 'cls', 'source_file': file,
                      'source_location': 'L3', 'relation': 'calls'})
    hashes = {}
    for file, text in sources.items():
        (root / file).write_text(text, encoding='utf-8')
        hashes[file] = sha256((root / file).read_bytes()).hexdigest()
    return {'snapshotId': 's', 'metadata': {'sourceFileHashes': hashes}, 'nodes': nodes, 'edges': edges}


def incoming(root, graph, line=1):
    """Match the compact incoming request produced by the agent navigation hint."""
    body = PositionContextInput(file='catalog.py', line=line, snapshotId='s', view='compact',
                                direction='incoming', depth=2,
                                expectedSourceHash=graph['metadata']['sourceFileHashes'].get('catalog.py'))
    return build_position_context(root, graph, body)


def test_large_class_fan_in_keeps_only_verified_calls(tmp_path):
    """Preserve the verified BFS prefix even when another caller exceeds the file budget."""
    graph = catalog_graph(tmp_path, callers=6)
    result = incoming(tmp_path, graph)
    assert result['status'] == 'resolved' and result['anchorId'] == 'cls'
    assert result['truncated']
    assert result['dependencyFreshness'] == {
        'status': 'match', 'verifiedFiles': 5, 'neighborSourceLimitReached': True,
    }
    assert [node['id'] for node in result['nodes']] == ['cls', 'app0', 'app1', 'app2', 'app3']
    assert [edge['source'] for edge in result['edges']] == ['app0', 'app1', 'app2', 'app3']
    for edge in result['edges']:
        assert edge['target'] == 'cls' and edge['callSiteStatus'] == 'lexical-match'
        assert edge['bindingStatus'] == 'snapshot-candidate'
    assert len(graph['edges']) == 6 and len(graph['nodes']) == 7

    (tmp_path / 'app1.py').write_text('def app1(): pass\n')
    stale = incoming(tmp_path, graph)
    assert stale['status'] == 'unknown' and stale['edges'] == []
    assert stale['dependencyFreshness']['status'] == 'changed'


@pytest.mark.parametrize('expression', [
    'return Catalog(), Catalog()', 'return Other()', 'return lambda: Catalog()', 'def nested(): return Catalog()',
])
def test_unverified_python_call_sites_remain_unknown(tmp_path, expression):
    """Reject ambiguous, absent and nested call sites despite exact file hashes."""
    result = incoming(tmp_path, catalog_graph(tmp_path, 1, expression))
    assert result['status'] == 'unknown' and result['edges'] == []
    assert result['dependencyFreshness']['reason'] == 'edge-call-site-unverified'


@pytest.mark.parametrize('override', [{'line': 2}, {'line': None}, {'memberFacts': {'kind': 'field'}},
                                      {'label': 'Other'}, {'kind': 'variable'}])
def test_plain_symbol_needs_exact_class_declaration(tmp_path, override):
    """Never infer an owner by name or by an unrelated field at the same line."""
    graph = catalog_graph(tmp_path)
    graph['nodes'][0].update(override)
    result = incoming(tmp_path, graph)
    assert result['status'] == 'unknown' and result['anchorId'] is None


def test_class_position_retains_ambiguity_and_hash_guards(tmp_path):
    """A plain symbol must still be unique and backed by matching captured bytes."""
    graph = catalog_graph(tmp_path)
    assert incoming(tmp_path, graph, line=2)['status'] == 'not-found'
    graph['nodes'].append(dict(graph['nodes'][0], id='copy'))
    assert incoming(tmp_path, graph)['status'] == 'ambiguous'
    graph['nodes'].pop()
    graph['metadata']['sourceFileHashes'].clear()
    assert incoming(tmp_path, graph)['status'] == 'unknown'


def test_unrelated_functions_do_not_exhaust_description_limit(tmp_path):
    """A late declaration remains verifiable with more than 120 unrelated functions."""
    graph = catalog_graph(tmp_path)
    text = ''.join(f'def helper{i}(): pass\n' for i in range(125)) + 'class Catalog: pass\n'
    (tmp_path / 'catalog.py').write_text(text)
    graph['metadata']['sourceFileHashes']['catalog.py'] = sha256(text.encode()).hexdigest()
    graph['nodes'][0]['line'] = 126
    graph['nodes'][:0] = [{'id': str(i), 'kind': 'function', 'label': f'helper{i}()',
                           'file': 'catalog.py', 'line': i + 1} for i in range(125)]
    result = incoming(tmp_path, graph, line=126)
    assert result['status'] == 'resolved' and result['anchorId'] == 'cls'
    assert not result['candidatesTruncated']
