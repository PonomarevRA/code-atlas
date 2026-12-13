"""Private replay contract. No production maps, tokenizers or network calls required."""

from hashlib import sha256
import json
import shutil

import pytest

from atlas.snapshot_objects import write_snapshot
from scripts import benchmark_task_search as bench


@pytest.fixture
def suite(tmp_path):
    """Freeze a real declaration and an independent one-node snapshot."""
    data = b'public async Task<int> SendReport() { return 7; }\n'
    (tmp_path / 'Reports.cs').write_bytes(data)
    snapshot = tmp_path / 'maps' / 'projects' / '0123456789abcdef' / 'a1234567' / 'atlas-graph.json'
    snapshot.parent.mkdir(parents=True)
    node = dict(id='one', label='SendReport()', kind='function', file='Reports.cs', line=1)
    write_snapshot(snapshot, dict(nodes=[node], edges=[], metadata={}))
    expected = dict(file='Reports.cs', line=1, value='Task<int>')
    case = dict(question='What type does `Reports.SendReport` return?', kind='return',
                sha256=sha256(data).hexdigest(), expected=expected)
    return dict(root=tmp_path, cases=[case], snapshot=snapshot)


@pytest.mark.parametrize('backend', ['rg', 'definitions', 'atlas'])
def test_equal_evidence_anonymous_metrics(suite, backend):
    """Replay the same fact against each backend and ensure no paths or answers escape."""
    if backend != 'atlas' and not shutil.which('rg'):
        pytest.skip('CLI requires ripgrep')
    result = bench.run(suite, backend, None, rounds=2)
    for row, in result['rounds']:
        assert row['status'] == 'correct'
        assert row['fallback'] is False
        assert row['sourceReads'] == 1
        assert row['tokens'] is None
        assert row['bytes'] > 0
    assert 'Report' not in json.dumps(result)
    assert 'Task<int>' not in json.dumps(result)


@pytest.mark.parametrize('field,value', [('file', 'Other.cs'), ('line', 2), ('value', 'void')])
def test_wrong_answer_is_not_retried(suite, field, value):
    """A wrong location counts as a failure even if its value is correct."""
    case = suite['cases'][0]
    case['expected'][field] = value
    hit = dict(matches=[dict(file='Reports.cs', line=1)])
    result = bench.measure(suite['root'], case, lambda _: hit, None)
    assert result['status'] == 'incorrect'
    assert not result['fallback']


def test_retry_charges_misses(suite, monkeypatch):
    """Capture both first pass and total costs when only the fallback finds evidence."""
    def retry(root, question, definitions):
        """Stand in for the shared rg fallback without reading the hidden answer."""
        assert definitions
        return dict(matches=[dict(file='Reports.cs', line=1)])

    monkeypatch.setattr(bench, 'baseline', retry)
    result = bench.measure(suite['root'], suite['cases'][0], lambda _: {}, None)
    assert result['status'] == 'correct'
    assert result['fallback']
    assert result['beforeRetry']['status'] == 'unresolved'
    assert result['beforeRetry']['bytes'] < result['bytes']
    assert result['beforeRetry']['elapsedMs'] <= result['elapsedMs']


def test_abstention_and_error_remain_distinct(suite):
    """Exceptions are counted and never translated to zero-hit results."""
    def fail(_):
        """Simulate a tool exception containing private details."""
        raise TimeoutError('private')

    args = suite['root'], suite['cases'][0]
    assert bench.measure(*args, lambda _: {}, None, retry=False)['status'] == 'unresolved'
    row = bench.measure(*args, fail, None)
    assert row['status'] == 'TimeoutError'
    assert 'private' not in json.dumps(row)


def test_validate_frozen_source_and_candidate_boundary(suite):
    """Reject stale source hashes before timing and paths outside the checkout."""
    root = suite['root']
    (root / 'Reports.cs').write_bytes(b'changed')
    with pytest.raises(ValueError, match='drift'):
        bench.run(suite, 'atlas', None, rounds=1)
    with pytest.raises(ValueError):
        bench.source(root, '../file.c')


def test_adjacent_evidence():
    """Use actual declaration attributes and literal values inside the named function."""
    assert bench.resolve(['[Theory]', 'public void Run() {}'], 1, 'Run', 'test', '') == (0, 'Theory')
    assert bench.resolve(['void __noreturn stop(int code)'], 0, 'stop', 'return', '') == (0, 'void')
    script = ['profile() {', '  mode="fast"', '}']
    assert bench.resolve(script, 0, 'profile', 'setting', 'mode `profile`') == (1, 'fast')
    script.insert(1, '}')
    assert bench.resolve(script, 0, 'profile', 'setting', 'mode `profile`') is None
