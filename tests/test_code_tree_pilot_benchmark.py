"""Regression checks for source alignment, directed calls and replay isolation."""
import json
from types import SimpleNamespace

import pytest

from scripts import benchmark_code_tree_pilot as bench


def graph(offset=0):
    """Model one source edge reported twice plus aliases with no source."""
    return {
        'metadata': {'provider': 'fixture', 'sourceFileHashes': {'sample.py': 'hash'}},
        'nodes': [
            dict(id='file', file='sample.py', line=1, label='sample.py'),
            dict(id='a', file='sample.py', line=10 + offset, label='.run()'),
            dict(id='b', file='sample.py', line=20 + offset, label='Service::write'),
            dict(id='missing', kind='external', label='other'),
        ],
        'edges': [dict(source='a', target='b', relation='calls')] * 2
                 + [dict(source='b', target='missing', relation='calls')],
    }


def test_directed_pairs_and_line_drift():
    """Count duplicate and external edges separately from anchored declaration pairs."""
    metrics, left = bench.summarize(graph())
    assert metrics['anchors'] == 2
    assert metrics['relations']['calls'] == 3
    assert metrics['anchoredCallPairs'] == 1
    moved = graph(1)
    _, right = bench.summarize(moved)
    comparison = bench.agreement(left, right)
    assert comparison['calls']['shared'] == 0
    assert comparison['uniqueNameCalls']['shared'] == 1
    moved['edges'] = [dict(source='b', target='a', relation='calls')]
    _, reversed_keys = bench.summarize(moved)
    assert bench.agreement(left, reversed_keys)['uniqueNameCalls']['shared'] == 0


def test_overloads_do_not_join_and_source_details_stay_local():
    """Do not silently merge a second declaration with the same name."""
    value = graph()
    value['nodes'].append(dict(id='c', file='sample.py', line=99, label='write()'))
    metrics, keys = bench.summarize(value)
    assert not keys['uniqueNameCalls']
    assert 'sample.py' not in json.dumps([metrics, keys])
    assert bench.controls('unknown', keys) == []


def test_integrity_failure_rejected():
    """Never report a graph with an endpoint missing from nodes."""
    value = graph()
    value['nodes'].pop()
    with pytest.raises(ValueError, match='Dangling'):
        bench.summarize(value)


def test_changed_source_rejected_before_candidate(tmp_path):
    """Even a same-length source edit must invalidate an earlier measurement."""
    base = tmp_path / 'baseline' / 'fixture'
    base.mkdir(parents=True)
    source = tmp_path / 'source'
    source.mkdir()
    file = source / 'sample.py'
    file.write_text('a()')
    (base / 'report.json').write_text(json.dumps(dict(input=bench.fingerprint(source))))
    file.write_text('b()')
    args = SimpleNamespace(output=tmp_path / 'report', baseline=base.parent)
    with pytest.raises(ValueError, match='Source bytes differ'):
        bench.run_project('fixture', source, args)
