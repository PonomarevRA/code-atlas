"""Roslyn worker exchange through the standalone provider process and real Graphify CLI."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import time

import pytest

from tools.graphify_comparison.chunking import read_chunk_report
from atlas.roslyn_facts import graphify_facts


SCRIPTS = Path(__file__).parents[1] / 'resources/integrations/graphify'


def _facts(root, name):
    """Build the same pre-resolution record shapes as the host with a distinct ID."""
    declaration = {'id': 'roslyn:example', 'label': 'Example', 'kind': 'class', 'name': 'Example',
                   'signature': 'Example', 'qualifiedName': 'Example', 'endLine': 1, 'column': 7, 'line': 1}
    result = {'path': name, 'ok': True, 'nodes': [declaration], 'edges': [], 'calls': []}
    return graphify_facts(root, name, [({'project': 'Example.csproj'}, result)])


def _respond(directory, files, payloads):
    """Publish the complete SQLite store before signaling that its contents are immutable."""
    if payloads is not None:
        db = sqlite3.connect(directory / 'facts.sqlite')
        try:
            db.execute('CREATE TABLE facts(file TEXT PRIMARY KEY, payload BLOB)')
            for path, data in payloads.items():
                db.execute('INSERT INTO facts VALUES (?, ?)', (path, json.dumps(data).encode()))
            db.commit()
        finally:
            db.close()
    temp = directory / 'response.tmp'
    temp.write_text(json.dumps({'files': files, 'report': {'success': len(files)}}))
    temp.replace(directory / 'response.json')


@pytest.mark.parametrize('success', [True, False])
def test_isolated_provider_uses_only_accepted_files(tmp_path, success):
    """Roslyn bypasses both provider passes and vendor cache. Other files stay on Graphify."""
    pytest.importorskip('graphify')
    root, output = tmp_path.resolve() / 'src', tmp_path.resolve() / 'output'
    root.mkdir()
    output.mkdir()
    (root / 'Example.cs').write_text('class Example {}')
    (root / 'Other.cs').write_text('class Other {}')
    (root / 'util.py').write_text('def work(): return 42\n')
    env = dict(os.environ, ATLAS_ROSLYN_FIRST='1', ATLAS_CHUNK_PROGRESS=str(output / 'progress'))
    env.pop('PYTEST_CURRENT_TEST', None)
    env.pop('PYTHONHASHSEED', None)
    command = [sys.executable, '-I', str(SCRIPTS / 'runner.py'), 'graphify-chunks',
               str(root), str(output), '--max-files', '1']
    with subprocess.Popen(command, cwd=output, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            request = output / 'request.json'
            deadline = time.monotonic() + 20
            while not request.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert request.is_file()
            records = json.loads(request.read_bytes())
            assert {row['file'] for row in records} == {'Example.cs', 'Other.cs'}
            for row in records:
                content = (root / row['file']).read_bytes()
                assert row == {'file': row['file'], 'bytes': len(content),
                               'sha256': hashlib.sha256(content).hexdigest()}
            _respond(output, ['Example.cs'] if success else [],
                     {'Example.cs': _facts(root, 'Example.cs')} if success else None)
            _, stderr = child.communicate(timeout=20)
            assert child.returncode == 0, stderr[-1000:]
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    report = read_chunk_report(output)
    assert report['roslyn'] == {'success': int(success)}
    assert report['skippedWarmupFiles'] == int(success)
    assert report['fileExtractorCalls'] == {'chunks': 3 - int(success), 'global': 0}
    assert report['persistentCache']['exportedEntries'] == 3 - int(success)
    graph = json.loads((output / 'graphify-out/graph.json').read_bytes())
    assert sum(node['id'] == 'roslyn:example' for node in graph['nodes']) == int(success)
    assert report['analysisDiagnostics']['processedFileCount'] == 3


@pytest.fixture
def exchange(tmp_path, monkeypatch):
    """Obtain the standalone API without invoking its CLI entry point."""
    module = runpy.run_path(str(SCRIPTS / 'chunk_worker.py'))
    monkeypatch.setenv('ATLAS_ROSLYN_FIRST', '1')
    monkeypatch.setenv('ATLAS_CHUNK_PROGRESS', str(tmp_path / 'progress'))
    return module['_RoslynHandoff']()


@pytest.mark.parametrize('files', [['Other.cs'], ['Example.cs', 'Example.cs'], ['Example.cs']])
def test_unexpected_or_missing_result_is_fatal(tmp_path, exchange, files):
    """Foreign identities, duplicate claims and missing stores cannot certify a build."""
    _respond(tmp_path, files, None)
    with pytest.raises(RuntimeError):
        exchange.request([tmp_path / 'Example.cs'], [{'file': 'Example.cs'}], {})


@pytest.mark.parametrize('mode', ['empty', 'foreign', 'repeat'])
def test_exactly_once_and_path_pinned(tmp_path, exchange, mode):
    """Reject missing facts, mismatched origins and second delivery of the same AST."""
    path = tmp_path / 'Example.cs'
    facts = _facts(tmp_path, 'Example.cs' if mode == 'repeat' else 'Foreign.cs')
    _respond(tmp_path, [path.name], {} if mode == 'empty' else {path.name: facts})
    exchange.request([path], [{'file': path.name}], {})
    try:
        if mode == 'repeat':
            assert exchange.load(path, tmp_path) == facts
        with pytest.raises(RuntimeError):
            exchange.load(path, tmp_path)
    finally:
        exchange.close()


def test_no_csharp_or_disabled_skips_exchange(tmp_path, exchange, monkeypatch):
    """Non-C# maps and opt-out builds never wait for the coordinator."""
    exchange.request([tmp_path / 'file.py'], [{'file': 'file.py'}], {})
    monkeypatch.delenv('ATLAS_ROSLYN_FIRST')
    exchange.request([tmp_path / 'file.cs'], [{'file': 'file.cs'}], {})
    assert not (tmp_path / 'request.json').exists()
