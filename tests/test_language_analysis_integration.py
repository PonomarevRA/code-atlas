"""Language preview contracts across early search, publication and working-tree reads."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from threading import Barrier
import time

from atlas import early_declarations as early
from atlas.language_analysis import build, runtime
from atlas.project_file_inventory import project_file_inventory
from atlas.store import ProjectStore, snapshot_directory
from test_checkout_file_search import running_checkout


def test_singleflight_isolated_results_and_content_invalidation(monkeypatch):
    """Eight waiters share one parse, yet neither mutations nor old contents leak across calls."""
    cache = runtime.AnalysisCache()
    start = Barrier(8)
    calls = []
    original = runtime._run

    def counted(path, content, tree):
        """Keep work in progress long enough for concurrent readers to join."""
        calls.append(path)
        time.sleep(0.03)
        return original(path, content, tree)

    def request(_):
        """Contend on the same captured bytes."""
        start.wait(timeout=10)
        return cache.analyze('test_sample.py', b'def test_order(data=[]): pass')

    monkeypatch.setattr(runtime, '_run', counted)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(request, range(8)))
    assert calls == ['test_sample.py']
    assert len({digest for _, digest, _ in results}) == 1
    assert [origin for _, _, origin in results].count('parsed') == 1
    assert not cache.pending
    results[0][0]['tests'].clear()
    assert results[1][0]['tests'][0]['name'] == 'test_order'
    assert cache.analyze('test_sample.py', b'def test_order(): pass')[2] == 'parsed'
    assert cache.analyze('lib.py', b'def test_order(data=[]): pass')[0]['tests'] == []
    monkeypatch.setattr(runtime, '_MAX_ITEMS', 1)
    cache.analyze('last.py', b'def last(): pass')
    assert len(cache.entries) == 1


def test_early_mixed_match_and_stale_hash_exclusion(tmp_path):
    """Both independently published indexes survive and exact names win across languages."""
    root = tmp_path / 'repo'
    root.mkdir()
    (root / 'pyproject.toml').touch()
    (root / 'test_app.py').write_text('def run(data=[]): pass\n')
    (root / 'broken.py').write_text('def broken(:\n')
    (root / 'skip.ts').write_text('class Run {}')
    (root / 'outside.py').symlink_to(tmp_path / 'missing')
    state = ProjectStore(tmp_path / 'state')
    pid, job = 'a' * 16, 'b' * 32
    output = snapshot_directory(state.data_dir, pid, job)
    try:
        state.projects[pid] = {'id': pid, 'status': 'running'}
        state.active_job = job
        state.jobs[job] = {'id': job, 'projectId': pid, 'status': 'running'}
        inventory = project_file_inventory(root)
        inventory['files'].append('outside.py')
        with build.preview(root, output, inventory, {'mods': [{'id': 'language-python'}]}, state.language_cache) as index:
            assert index is not None
        assert early.publish(output, [{'file': 'Service.cs', 'kind': 'method', 'label': '.Running()'}])
        response = early.search(state, pid, 'run', 5)
        assert response['provisional'] and response['matchMode'] == 'exact-name'
        row, = response['declarations']
        assert row['engine'] == 'cpython-ast' and row['project'] == 'pyproject.toml'
        assert row['sourceHash'] == sha256((root / 'test_app.py').read_bytes()).hexdigest()
        assert 'id' not in row and 'snapshotId' not in response
        assert early.search(state, pid, 'running', 5)['declarations'][0]['engine'] == 'roslyn'
        graph = {'metadata': {'sourceFileHashes': {'test_app.py': '0' * 64,
                  'broken.py': sha256((root / 'broken.py').read_bytes()).hexdigest()}}}
        index.attach(graph)
        report = graph['metadata']['languageAnalysis']
        assert report['matchedFiles'] == 1 and report['status'] == 'partial'
        assert report['limitations'] == {'unreadable': 1, 'hashMismatch': 1, 'partial': 1}
        assert [x['rule'] for x in report['samples']] == ['python.syntax']
        assert 'skip.ts' not in index.selected
    finally:
        early.cleanup(output)
        state.active_job = None
        state.close()
    assert not list(output.glob('*.sqlite'))


def test_build_incremental_against_real_graphify(tmp_path):
    """Rebuild a mixed source corpus unchanged, then fix one JS warning and remove a test."""
    root = tmp_path / 'mixed'
    root.mkdir()
    files = {
        'test_app.py': 'import pytest\n@pytest.fixture\ndef db(): return 42\n\ndef test_app(db, data=[]): assert db\n',
        'routes.js': 'export function route(items) { items.forEach(async x => await save(x)); }\n',
        'types.ts': 'export interface Model { id: string }\nexport const handler = (a:Model)=> a.id;\n',
        'Demo.java': 'class Demo { boolean ready(String word) { return word=="ready"; } }\n',
        'work.go': 'package main\nfunc work() { for { defer close(); } }\n',
    }
    for path, content in files.items():
        (root / path).write_text(content)
    store = ProjectStore(tmp_path / 'state')
    try:
        job = store.add(str(root))['job']
        pid = job['projectId']
        for iteration, hits in enumerate((0, 5, 3)):
            if iteration == 2:
                (root / 'routes.js').write_text('export const add = a => a+1;')
                (root / 'test_app.py').unlink()
            if iteration:
                job = store.rebuild(pid)['job']
            deadline = time.monotonic() + 60
            while store.list_projects()['activeJob']:
                assert time.monotonic() < deadline
                time.sleep(0.025)
            assert store.get_job(job['id'])['status'] == 'completed'
            summary = store.project_overview(pid, job['id'])['languageAnalysis']
            assert summary['earlySearch'] and summary['cacheHits'] == hits
            assert summary['matchedFiles'] == len(summary['engines']) == (4 if iteration == 2 else 5)
            assert summary['diagnosticCount'] == (2 if iteration == 2 else 4)
            assert summary['testDeclarations'] == summary['fixtureDeclarations'] == int(iteration != 2)
            assert summary['runtimeVerified'] is False
            if iteration == 2:
                assert 'test_app.py' not in json.dumps(summary)
            assert not (snapshot_directory(store.data_dir, pid, job['id']) / early._LANGUAGES).exists()
    finally:
        store.close()


def test_checkout_review_works_during_build_and_after_edit(running_checkout):
    """Return file-wide advice with the live hash even when the symbol search has no hits."""
    client, manager, _, source, sid = running_checkout
    endpoint = f'/api/checkout-sessions/{sid}/file-search'
    manager.entries[sid].store.language_cache = runtime.AnalysisCache()
    path = source.with_name('test_orders.py')
    path.write_text('import pytest\n@pytest.mark.parametrize("a,b", [(1,)])\ndef test_total(db, a, b): pass')
    result = client.post(endpoint, json={'path': path.name, 'query': 'absent'}).json()
    assert result['total'] == 0 and result['sourceHash'] == sha256(path.read_bytes()).hexdigest()
    data = result['languageAnalysis']
    assert data['tests'][0]['fixtures'] == ['db']
    assert data['diagnostics'][0]['rule'] == 'pytest.param-count'
    path.write_text('def test_total(): pass')
    updated = client.post(endpoint, json={'path': path.name}).json()
    assert updated['sourceHash'] != result['sourceHash']
    assert updated['languageAnalysis']['diagnostics'] == []
    source.with_name('lib.mts').write_text('export const fun = (rows: number[]) => rows.filter(async x => x);')
    js = client.post(endpoint, json={'path': 'lib.mts'}).json()
    assert js['languageAnalysis']['diagnostics'][0]['rule'].startswith('javascript.')
    assert js['languageAnalysis']['engine'] == 'tree-sitter-typescript'


def test_budget_and_failed_grammar_do_not_suppress_other_results(tmp_path, monkeypatch):
    """Unavailable grammars are retryable and never poison cached facts."""
    from atlas.language_analysis import python
    cache = runtime.AnalysisCache()
    original = python.analyze
    monkeypatch.setattr(python, 'analyze', lambda *_: 1 / 0)
    assert cache.analyze('tool.py', b'pass')[0]['status'] == 'unavailable'
    assert not cache.pending and not cache.entries
    monkeypatch.setattr(python, 'analyze', original)
    assert cache.analyze('tool.py', b'pass')[0]['status'] == 'complete'
    for name in ('one.py', 'two.py'):
        (tmp_path / name).write_bytes(b'pass')
    monkeypatch.setattr(build, '_MAX_FILES', 1)
    index = build.Preview(project_file_inventory(tmp_path), {'mods': [{'id': 'language-python'}]})
    index.publish(tmp_path, tmp_path / 'out', cache)
    assert index.skipped == {'budget': 1}


def test_long_file_review_prefers_requested_case_and_keeps_streaming(running_checkout):
    """Truncation preserves a requested test and large sources retain their existing reader."""
    client, _, _, source, sid = running_checkout
    endpoint = f'/api/checkout-sessions/{sid}/file-search'
    test = source.with_name('test_long.py')
    test.write_text(''.join(f'def test_item_{i}(db): pass\n' for i in range(60)))
    report = client.post(endpoint, json={'path': test.name, 'query': 'test_item_59'}).json()
    hints = report['languageAnalysis']
    assert hints['truncated'] and hints['testsCount'] == 60
    assert hints['tests'][0]['name'] == 'test_item_59'
    test.write_text('#' + 'x' * 1_048_576 + '\ndef test_item_59(): pass\n')
    large = client.post(endpoint, json={'path': test.name}).json()
    assert large['declarations'][0]['name'] == 'test_item_59'
    assert large['languageAnalysis']['reason'] == 'size'


def test_mixed_preview_balances_languages_and_prioritizes_errors(tmp_path, monkeypatch):
    """With a tight budget, a second language gets a turn before the first fills the queue."""
    for name in ('a.py', 'b.py', 'c.py'):
        (tmp_path / name).write_bytes(b'def route(cache=[]): pass')
    (tmp_path / 'last.ts').write_bytes(b'const invalid = ;')
    inventory = project_file_inventory(tmp_path)
    index = build.Preview(inventory, {'mods': [{'id': 'language-python'}, {'id': 'language-typescript'}]})
    monkeypatch.setattr(build, '_MAX_FILES', 2)
    index.publish(tmp_path, tmp_path / 'out', runtime.AnalysisCache())
    assert list(index.captured) == ['a.py', 'last.ts']
    hashes = {name: sha256((tmp_path / name).read_bytes()).hexdigest() for name in inventory['files']}
    graph = {'metadata': {'sourceFileHashes': hashes}}
    index.attach(graph)
    summary = graph['metadata']['languageAnalysis']
    assert summary['limitations']['budget'] == 2
    assert summary['samples'][0]['severity'] == 'error'
