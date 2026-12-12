"""Roslyn replay coverage across edits, compiled cohorts, cache limits and file boundaries."""
from copy import deepcopy

import pytest

from atlas import roslyn_cache as cache
from atlas.roslyn_projects import build_plan


def _plan(root):
    """Prepare a chain of three projects plus one independent compilation."""
    for name, dependency in [('App', 'Lib'), ('Lib', 'Core'), ('Core', ''), ('Other', '')]:
        folder = root / name
        folder.mkdir()
        reference = f'<ProjectReference Include="../{dependency}/P.csproj"/>' if dependency else ''
        (folder / 'P.csproj').write_text(f'<Project><ItemGroup>{reference}</ItemGroup></Project>')
    paths = ['App/A.cs', 'App/B.cs', 'Lib/A.cs', 'Core/A.cs', 'Core/B.cs', 'Other/C.cs']
    return build_plan(root, paths), dict.fromkeys(paths, 'a' * 64)


def _results(path='core/Start.cs'):
    """Build a minimal declaration with one cross-file call in a successful response."""
    return [{'path': path, 'ok': True, 'reason': '',
             'nodes': [{'id': 'a', 'name': 'Start', 'kind': 'method', 'label': '.Start()',
                        'signature': 'Start()', 'qualifiedName': 'C.Start',
                        'line': 1, 'column': 2, 'endLine': 2}],
             'edges': [{'source': 'a', 'target': 'b', 'relation': 'calls', 'line': 2}],
             'calls': [{'source': 'a', 'target': 'b', 'name': 'Work', 'receiver': 'w',
                        'argumentCount': 0, 'line': 2, 'column': 8}]}]


def test_cohort_hashes_propagate_source_changes_and_removals(tmp_path):
    """Bindings depend on peers and transitive references, with no invalidation upstream."""
    plan, hashes = _plan(tmp_path)
    before = cache.cache_keys(plan, hashes, 'v1')
    hashes['Core/A.cs'] = 'b' * 64
    edited = cache.cache_keys(plan, hashes, 'v1')
    assert [name for name in before if before[name] == edited[name]] == ['Other/C.cs']
    del plan['App/B.cs']
    del hashes['App/B.cs']
    after = cache.cache_keys(plan, hashes, 'v1')
    assert [name for name in after if edited[name] != after[name]] == ['App/A.cs']
    assert after == cache.cache_keys(dict(reversed(list(plan.items()))), hashes, 'v1')


def test_large_syntax_cohort_reuses_unchanged_files(tmp_path):
    """A syntax-only peer keeps its key, but dependent projects still see the source edit."""
    plan, hashes = _plan(tmp_path)
    syntax_only = {'Core/P.csproj'}
    before = cache.cache_keys(plan, hashes, 'v1', syntax_only)
    hashes['Core/A.cs'] = 'b' * 64
    edited = cache.cache_keys(plan, hashes, 'v1', syntax_only)
    assert [name for name in before if before[name] == edited[name]] == ['Core/B.cs', 'Other/C.cs']
    assert edited['Core/B.cs'] != cache.cache_keys(plan, hashes, 'v1')['Core/B.cs']
    assert edited['Core/B.cs'] != cache.cache_keys(plan, hashes, 'v2', syntax_only)['Core/B.cs']


def test_context_variants_order_and_reference_configuration_change(tmp_path):
    """Framework order and inherited compiler options are part of the identity."""
    plan, hashes = _plan(tmp_path)
    before = cache.cache_keys(plan, hashes, 'v1')
    (tmp_path / 'Core/Directory.Build.props').write_text(
        '<Project><PropertyGroup><TargetFrameworks>net8.0;net9.0</TargetFrameworks></PropertyGroup></Project>')
    plan = build_plan(tmp_path, list(hashes))
    after = cache.cache_keys(plan, hashes, 'v1')
    assert [name for name in before if before[name] == after[name]] == ['Other/C.cs']
    plan['Core/A.cs'].reverse()
    assert after['Core/A.cs'] != cache.cache_keys(plan, hashes, 'v1')['Core/A.cs']


def test_cache_persists_ordered_variants_and_rejects_swapped_blobs(tmp_path):
    """Keys bind the payload itself and prevent a different row being replayed."""
    key, second = 'a' * 64, 'b' * 64
    variants = _results() + _results()
    variants[1]['calls'] = []
    variants[1]['edges'] = []
    with cache.ResultCache(tmp_path / 'first') as writer:
        writer.put(key, variants)
    with cache.ResultCache(tmp_path / 'second') as reader:
        assert reader.get(key) == variants
        reader.put(second, _results('Other.cs'))
        reader.db.execute('UPDATE results SET payload=(SELECT payload FROM results WHERE key=?) WHERE key=?',
                          (second, key))
        assert reader.get(key) is None
        reader.db.execute('UPDATE results SET payload=?', (b'broken',))
        assert reader.get(second) is None


@pytest.mark.parametrize('bad', [
    {'ok': False}, {'reason': 'syntax-error'}, {'nodes': []}, {'fallback': True},
    {'path': '../../Outside.cs'}, {'edges': [{'source': 'absent'}]}, {'calls': [None]},
])
def test_bad_variant_rejects_complete_sequence(tmp_path, bad):
    """Never replay only a successful subset of a file's target frameworks."""
    key = 'a' * 64
    values = _results()
    values.append({**deepcopy(values[0]), **bad})
    with cache.ResultCache(tmp_path / 'test') as writer:
        writer.put(key, values)
        assert writer.get(key) is None


def test_no_declarations_replays_under_the_regular_cohort_key(tmp_path):
    """Keep inactive compiler targets in order and invalidate them when their source changes."""
    plan, hashes = _plan(tmp_path)
    path = 'App/A.cs'
    keys = cache.cache_keys(plan, hashes, 'v1')
    empty = dict(path=path, ok=False, reason='no-declarations', nodes=[], edges=[], calls=[])
    variants = [empty] + _results(path)
    with cache.ResultCache(tmp_path / 'cold') as writer:
        writer.put(keys[path], [empty])
    with cache.ResultCache(tmp_path / 'warm') as reader:
        assert reader.get(keys[path]) == [empty]
        reader.put(keys[path], variants)
        assert reader.get(keys[path]) == variants
        hashes[path] = 'c' * 64
        assert reader.get(cache.cache_keys(plan, hashes, 'v1')[path]) is None


@pytest.mark.parametrize('bad', [
    {'ok': 0}, {'ok': True}, {'reason': 'invalid-define'}, {'reason': 'file-budget'},
    {'nodes': [{}]}, {'edges': [{}]}, {'calls': [{}]}, {'calls': None}, {'fallback': True},
    {'path': '../A.cs'}, {'path': 'A\0.cs'},
])
def test_only_exact_no_declarations_is_replayable(tmp_path, bad):
    """Reject other failures and any purported empty result containing partial facts."""
    empty = dict(path='A.cs', ok=False, reason='no-declarations', nodes=[], edges=[], calls=[])
    key = 'a' * 64
    with cache.ResultCache(tmp_path / 'cold') as writer:
        writer.put(key, [{**empty, **bad}])
        assert writer.get(key) is None


def test_quota_evicts_the_cold_entry_and_bounds_decompression(tmp_path, monkeypatch):
    """A cache hit refreshes age and compressed data cannot exceed the read budget."""
    keys = [name * 64 for name in 'abc']
    with cache.ResultCache(tmp_path / 'first') as writer:
        for key in keys[:2]:
            writer.put(key, _results())
        monkeypatch.setattr(cache, '_MAX_BYTES', writer.size + 10)
        assert writer.get(keys[0]) == _results()
        writer.put(keys[2], _results())
        assert writer.size <= cache._MAX_BYTES
        assert writer.get(keys[1]) is None
        assert writer.get(keys[2]) == _results()
        monkeypatch.setattr(cache, '_MAX_EXPANDED', 128)
        assert writer.get(keys[0]) is None


def test_interrupted_writer_and_busy_cache_are_safe_misses(tmp_path):
    """An incomplete run rolls back and concurrent analysis does not wait for the writer."""
    with pytest.raises(RuntimeError, match='interrupted'):
        with cache.ResultCache(tmp_path / 'first') as writer:
            writer.put('a' * 64, _results())
            with cache.ResultCache(tmp_path / 'second') as concurrent:
                assert concurrent.get('a' * 64) is None
            raise RuntimeError('interrupted')
    with cache.ResultCache(tmp_path / 'third') as reader:
        assert reader.get('a' * 64) is None


def test_redirected_cache_is_never_written(tmp_path):
    """Reject symlinked storage even when the target contains a valid database."""
    other = tmp_path / 'outside'
    other.mkdir()
    folder = tmp_path / '_provider-cache'
    try:
        folder.symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip('Creating symbolic links is unavailable')
    with cache.ResultCache(tmp_path / 'first') as writer:
        writer.put('a' * 64, _results())
        assert writer.get('a' * 64) is None
    assert not list(other.iterdir())


def test_unreadable_cache_is_disposable(tmp_path):
    """An incompatible or corrupt SQLite file must never break the provider."""
    folder = tmp_path / '_provider-cache'
    folder.mkdir()
    path = folder / cache._DATABASE
    path.write_bytes(b'bad sqlite')
    with cache.ResultCache(tmp_path / 'first') as writer:
        writer.put('a' * 64, _results())
        assert writer.get('a' * 64) is None
