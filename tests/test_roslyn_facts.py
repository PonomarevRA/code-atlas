"""Roslyn-to-Graphify transport and cross-file binding against the real provider."""
from copy import deepcopy
from pathlib import Path
import runpy

import pytest

from tools.graphify_comparison.adapter import normalize_graph
from atlas.roslyn_facts import graphify_facts


def source(owner, method, *, overload=False):
    """Model the versioned bulk declaration DTO, with one optional overload."""
    result = {'path': owner + '.cs', 'ok': True, 'nodes': [], 'edges': [], 'calls': []}
    declarations = [(owner, owner, 'class', owner), (method, method, 'method', method + '()')]
    if overload:
        declarations.append((method + '-other', method, 'method', method + '(int)'))
    for line, (key, name, kind, signature) in enumerate(declarations, 1):
        result['nodes'].append({
            'id': key, 'name': name, 'kind': kind, 'signature': signature, 'column': 2,
            'label': name if kind == 'class' else '.' + name + '()', 'line': line, 'endLine': line,
            'qualifiedName': owner if kind == 'class' else owner + '.' + name,
            'parameterCount': int(line == 3) if kind == 'method' else None,
        })
        if kind == 'method':
            result['edges'].append({'source': owner, 'target': key, 'relation': 'contains', 'line': line})
    return result


def site(receiver, target=None):
    """Represent a captured member call, bare call, or compiler-selected overload."""
    return {'source': 'Run', 'name': 'Value', 'argumentCount': 0, 'column': 10, 'line': 2,
            'receiver': receiver, 'target': target}


def test_variant_merge_keeps_stable_declarations_and_repeated_sites(tmp_path):
    """Sharing an implementation across projects does not multiply nodes or erase parallel calls."""
    data = source('A', 'Run')
    data['calls'] = [site('B', 'Value'), {**site('B', 'Value'), 'column': 24}]
    call = {'source': 'Run', 'target': 'Value', 'relation': 'calls', 'line': 2}
    data['edges'].extend((call, call))
    original = deepcopy(data)
    owners = [{'project': 'A.csproj', 'framework': 'net8.0'}, {'project': 'B.csproj', 'framework': 'net9.0'}]
    facts = graphify_facts(tmp_path, 'A.cs', [(owner, data) for owner in owners])
    assert data == original
    assert len(facts['nodes']) == 3 and not facts['raw_calls']
    assert facts['nodes'][0]['source_file'] == str(tmp_path / 'A.cs')
    assert all(n['metadata']['roslyn']['contexts'] == owners for n in facts['nodes'])
    bound = [edge for edge in facts['edges'] if edge['relation'] == 'calls']
    assert len(bound) == 2 and bound[0]['metadata']['roslyn'] == {
        'scope': 'batch-local', 'contexts': owners, 'runtimeSelectionKnown': False}


@pytest.mark.parametrize('receiver,overload,expected', [('B', False, True), ('B', True, False),
                                                         ('', False, False), (None, False, False)])
def test_provider_global_binding_has_no_bare_or_overload_guess(tmp_path, monkeypatch, receiver, overload, expected):
    """Resolve explicit receiver evidence via Graphify, keeping unsupported sites unresolved."""
    provider = pytest.importorskip('graphify.extract')
    root = tmp_path / 'source'
    root.mkdir()
    rows = [source('A', 'Run'), source('B', 'Value', overload=overload)]
    rows[0]['calls'] = [site(receiver)]
    cached = {}
    paths = []
    for row in rows:
        path = root / row['path']
        path.write_text('class ' + path.stem + ' {}')
        paths.append(path)
        cached[path] = graphify_facts(root, path.name, [({}, row)])
    monkeypatch.setattr(provider, 'load_cached', lambda path, *args, **kwargs: cached[path])
    monkeypatch.setattr(provider, '_safe_extract_with_xaml_root',
                        lambda *_: pytest.fail('A Roslyn file should not be parsed twice'))
    raw = provider.extract(paths, root=root, cache_root=tmp_path, parallel=False)
    graph = normalize_graph(raw, tmp_path / 'graph.json')
    calls = [(e['source'], e['target']) for e in graph['edges'] if e['relation'] == 'calls']
    assert calls == ([('Run', 'Value')] if expected else [])
    node = next(n for n in graph['nodes'] if n['id'] == 'Run')
    assert (node['file'], node['line'], node['metadata']['roslyn']['signature']) == ('A.cs', 2, 'Run()')


def test_mixed_success_or_foreign_variant_requires_fallback(tmp_path):
    """Never use another path or a partial target to certify this file."""
    valid = source('A', 'Run')
    for invalid in [dict(valid, ok=False), dict(valid, path='B.cs'), dict(valid, nodes=[])]:
        with pytest.raises(ValueError):
            graphify_facts(tmp_path, 'A.cs', [({}, valid), ({}, invalid)])


@pytest.mark.parametrize('project,framework,refs,count,expected', [
    ('A.csproj', 'net8.0', [], 0, 'same-project-candidate'),
    ('B.csproj', 'net8.0', ['B.csproj'], 0, 'project-reference-candidate'),
    ('B.csproj', 'net8.0', [], 0, None),
    ('B.csproj', 'net9.0', ['B.csproj'], 0, None),
    ('B.csproj', 'net8.0', ['B.csproj'], 7, None),
    ('A.csproj', '', [], 0, None),
    ('', 'net8.0', [], 0, None),
])
def test_global_member_calls_require_visible_target_and_arity(tmp_path, monkeypatch, project, framework,
                                                           refs, count, expected):
    """Reproduce the 1.0 name-only edge in the provider and check Atlas's final correction."""
    provider = pytest.importorskip('graphify.extract')
    worker = Path(__file__).parents[1] / 'resources/integrations/graphify/chunk_worker.py'
    guard = runpy.run_path(str(worker))['_CallEvidence']()
    caller, target = source('A', 'Run'), source('B', 'Value')
    caller['calls'] = [dict(site('B'), argumentCount=count)]
    contexts = [{'project': 'A.csproj', 'framework': 'net8.0', 'references': refs},
                {'project': project, 'framework': framework}]
    cached = {}
    for row, context in zip([caller, target], contexts):
        path = tmp_path / row['path']
        path.write_text('class ' + path.stem + ' {}')
        cached[path] = graphify_facts(tmp_path, path.name, [(context, row)])
        guard.remember(cached[path])
    monkeypatch.setattr(provider, 'load_cached', lambda path, *args, **kwargs: cached[path])
    result = provider.extract(list(cached), root=tmp_path, cache_root=tmp_path, parallel=False)
    original, = [e for e in result['edges'] if e['relation'] == 'calls']
    assert original['confidence'] == 'EXTRACTED' and original['confidence_score'] == 1
    guard.reconcile(result)
    calls = [e for e in result['edges'] if e['relation'] == 'calls']
    if expected:
        edge, = calls
        assert edge['confidence'] == 'INFERRED' and edge['confidence_score'] < 0.5
        assert edge['metadata']['roslyn']['scope'] == expected
        assert edge['metadata']['roslyn']['contexts'][0]['targetProject'] == project
    else:
        assert not calls


def test_postglobal_preserves_bound_overload_and_marks_cross_language(tmp_path):
    """Restore both overload owners without promoting unrelated cross-language guesses."""
    worker = Path(__file__).parents[1] / 'resources/integrations/graphify/chunk_worker.py'
    guard = runpy.run_path(str(worker))['_CallEvidence']()
    row = source('B', 'Value', overload=True)
    row['edges'].append({'source': 'Value', 'target': 'Value-other', 'relation': 'calls', 'line': 2})
    result = graphify_facts(tmp_path, 'B.cs', [({}, row)])
    result['nodes'].append({'id': 'py', 'source_file': 'module.py'})
    result['nodes'].append({'id': 'cs', 'source_file': 'module.cs'})
    for other in ['py', 'cs', 'missing']:
        result['edges'].append({'source': 'Value', 'target': other, 'relation': 'calls'})
    guard.remember(result)
    guard.reconcile(result)
    assert {e['target'] for e in result['edges'] if e['relation'] == 'method'} == {'Value', 'Value-other'}
    calls = {e['target']: e for e in result['edges'] if e['relation'] == 'calls'}
    assert set(calls) == {'Value-other', 'py'}
    assert calls['Value-other']['confidence'] == 'EXTRACTED'
    assert calls['py']['confidence'] == 'INFERRED'
    assert calls['py']['metadata']['roslyn']['scope'] == 'cross-language-candidate'
