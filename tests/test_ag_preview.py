"""Contract tests for the optional Linux process, with no project execution or Docker requirement."""

from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from time import monotonic

import pytest

from atlas.language_analysis import ag_preview, build, runtime


def worker_command():
    """Test framing with a trusted child, independent of Linux namespace availability."""
    root = str(Path(__file__).resolve().parents[1])
    script = ("import sys;sys.path.insert(0,sys.argv[1]);"
              "from atlas.language_analysis.ag_worker import serve;serve(sys.stdin.buffer,sys.stdout.buffer)")
    return [sys.executable, '-IB', '-c', script, root]


@pytest.mark.skipif(not hasattr(ag_preview.select, 'poll'), reason='requires POSIX pipes')
def test_one_process_cache_and_source_identity():
    """Exercise multiple frames, non-ASCII paths and a request larger than the pipe buffer."""
    cache = runtime.AnalysisCache()
    reader = ag_preview.Reader(worker_command(), monotonic() + 10)
    name = 'тест/test_worker.py'
    data = b'def test_calc(arg=[]): pass\n' + b'#' * 200000
    host, digest, _ = cache.analyze(name, data)
    try:
        assert cache.analyze(name, data, reader=reader) == (host, digest, 'parsed')
        pid = reader.process.pid
        assert cache.analyze('empty.py', b'', reader=reader)[0]['status'] == 'complete'
        assert cache.analyze('bad.py', b'def !', reader=reader)[0]['status'] == 'partial'
        assert reader.process.pid == pid
    finally:
        reader.close()
    assert reader.process.returncode == 0
    second = ag_preview.Reader(worker_command(), monotonic() + 10)
    assert cache.analyze(name, data, reader=second)[2] == 'cached'
    assert second.process is None


@pytest.mark.parametrize('change', ['path', 'digest', 'engine', 'metadata', 'position'])
def test_malformed_result_is_not_accepted(change):
    """The host supplies paths, hashes and project ownership even for an isolated parser."""
    data = b'def fn(): pass'
    name, digest = 'app.py', sha256(data).hexdigest()
    facts = runtime.AnalysisCache().analyze(name, data)[0]
    result = [name, digest, facts]
    if change == 'path':
        result[0] = 'wrong.py'
    elif change == 'digest':
        result[1] = '0' * 64
    elif change == 'engine':
        facts['engine'] = 'other'
    elif change == 'metadata':
        facts['declarations'][0]['sourceHash'] = 'wrong'
    else:
        facts['declarations'][0]['line'] = 0
    with pytest.raises(ValueError):
        ag_preview.checked_reply(json.dumps(result), name, digest)


@pytest.mark.skipif(not hasattr(ag_preview.select, 'poll'), reason='requires POSIX pipes')
def test_timeout_reaps_and_never_caches():
    """A stalled startup must terminate without rerouting the call to the in-process analyzer."""
    reader = ag_preview.Reader([sys.executable, '-I', '-c', 'import time;time.sleep(30)'], monotonic() + 0.1)
    cache = runtime.AnalysisCache()
    try:
        with pytest.raises(TimeoutError):
            cache.analyze('a.py', b'pass', reader=reader)
    finally:
        reader.close()
    assert reader.process.poll() is not None
    assert not cache.entries and not cache.pending


def test_project_runtime_is_not_executed(tmp_path, monkeypatch):
    """An explicit unavailable runtime is observable, never resolved through the checkout."""
    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.setenv(ag_preview.SETTING, str(tmp_path))
    monkeypatch.setattr(runtime, '_run', lambda *args: pytest.fail('host fallback'))
    (tmp_path / 'a.py').write_text('pass')
    index = build.Preview({'files': ['a.py']}, {'mods': [{'id': 'language-python'}]})
    index.publish(tmp_path, tmp_path / 'output', runtime.AnalysisCache())
    graph = {'metadata': {}}
    index.attach(graph)
    meta = graph['metadata']['languageAnalysis']
    assert not index.published and not index.captured
    assert meta['previewBackend'] == 'ag-container'
    assert meta['limitations']['agContainerUnavailable'] == 1
    assert meta['status'] == 'partial'


@pytest.mark.skipif(sys.platform != 'linux' or not os.getenv('ATLAS_TEST_AG_HOME'),
                    reason='requires a prepared Linux ag-container installation')
def test_real_ag_container(tmp_path, monkeypatch):
    """Compare complete declaration indexes and static findings with an actual isolated process."""
    import sqlite3
    from contextlib import closing
    sources = {'test_math.py': 'def test_fn(cache=[]): pass', 'demo.js': 'function foo() {}',
               'lib.ts': 'export const foo = (x:number) => x', 'Main.java': 'class Main {}',
               'demo.go': 'package demo\nfunc main(){}'}
    rules = {'mods': [{'id': 'language-' + runtime.language_name(name)} for name in sources]}
    for name, text in sources.items():
        (tmp_path / name).write_bytes(text.encode())
    cache = runtime.AnalysisCache()
    monkeypatch.delenv(ag_preview.SETTING, raising=False)
    for mode in ('host', 'isolated', 'cached'):
        if mode != 'host':
            monkeypatch.setenv(ag_preview.SETTING, os.environ['ATLAS_TEST_AG_HOME'])
        index = build.Preview({'files': list(sources)}, rules)
        output = tmp_path / mode
        index.publish(tmp_path, output, cache)
        assert index.published and len(index.captured) == len(sources)
        assert all(item.status == 'complete' for item in index.captured.values())
        with closing(sqlite3.connect(output / 'language-declarations.sqlite')) as db:
            rows = list(db.execute('SELECT * FROM declarations ORDER BY file, label'))
        if mode == 'host':
            baseline = rows, index.captured
        else:
            assert (rows, index.captured) == baseline
            assert index.hits == (len(sources) if mode == 'cached' else 0)
