"""Read-only progress through real job transitions, scoped HTTP and MCP."""

import asyncio
from threading import Event

from fastapi.testclient import TestClient
import httpx
import pytest

from atlas import agent_mcp, store
from atlas.build_progress import BuildProgress, track_build
from tools.graphify_comparison.adapter import _checkpoint
from atlas.map_readiness import build_readiness, documentation_progress
from atlas.mcp_transport import _pending_progress
from atlas.server import create_app
from test_agent_mcp_scope import tool_data
from test_checkout_maps_api import private_api
from test_jobs import fake_build, wait_for_job


def test_stages_and_watchdog_are_monotonic_and_scoped(tmp_path):
    """Late or invalid checkpoint files cannot advance another build or rewind this one."""
    progress = BuildProgress('a')
    checkpoint = tmp_path / 'progress'
    assert progress.readiness()['map']['percent'] == 0
    progress.stage = 'extraction'
    with track_build(progress):
        checkpoint.write_text('chunks 4 8')
        assert _checkpoint(checkpoint)[1] == 4
        current = progress.readiness()
        assert current['indexes']['graph']['totalChunks'] == 8
        for stale in ('chunks 1 8', 'chunks 10 8', 'plan 20', 'chunks -5 2'):
            checkpoint.write_text(stale)
            _checkpoint(checkpoint)
            assert progress.readiness() == current
    checkpoint.write_text('exported 80')
    _checkpoint(checkpoint)
    assert progress.readiness() == current
    progress.stage = 'enrichment'
    progress.analysis = ('tests-and-entries', 4, 8)
    halfway = progress.readiness()
    assert halfway['analysis']['percent'] == 50
    progress.stage = 'publication'
    assert current['map']['percent'] < halfway['map']['percent'] < progress.readiness()['map']['percent'] < 100
    assert progress.readiness()['indexes']['graph']['percent'] < 100


def test_compiler_fallback_does_not_rewind_map():
    """An unavailable preview must not erase the compiler work from the overall estimate."""
    progress = BuildProgress('fallback')
    progress.stage = 'extraction'
    progress.record_index('roslyn', 32, 64)
    before = progress.readiness()
    assert before['indexes']['roslyn']['percent'] == 50
    progress.record_index('roslyn', 0, 64, 'unavailable')
    after = progress.readiness()
    assert after['indexes']['roslyn']['percent'] is None
    assert after['map']['percent'] == before['map']['percent']


def test_project_progress_tracks_rebuild_and_failure_without_graph_reads(tmp_path, source_project, monkeypatch):
    """A previous snapshot remains distinguishable while a replacement builds or fails."""
    started, release = Event(), Event()

    def extracting(root, output, **options):
        started.set()
        assert release.wait(10)
        graph = fake_build(root, output)
        graph['metadata']['analysisDiagnostics'] = {
            'analysisStatus': 'partial', 'processedFileCount': 3, 'sourceFileCount': 4,
            'excludedDataCount': 0, 'failedFileCount': 1, 'errorCount': 1}
        return graph

    monkeypatch.setattr(store, 'build_graph', extracting)
    app = create_app(tmp_path / 'state')
    app.state.references.start_initial_indexing = lambda: None
    with TestClient(app, base_url='http://127.0.0.1') as client:
        created = client.post('/api/projects', json={'path': str(source_project)}).json()
        job_id = created['job']['id']
        url = '/api/projects/' + created['project']['id']
        try:
            assert started.wait(5)
            data = client.get(url + '/progress').json()
            assert data['stage'] == 'extraction' and data['jobId'] == job_id
            assert data['snapshotId'] is None and 0 < data['map']['percent'] < 100
            assert client.get('/api/jobs/' + job_id).json()['progress']['readiness']['map'] == data['map']
            assert client.get('/api/projects').json()['activeJob']['progress']['stage'] == 'extraction'
        finally:
            release.set()
        terminal = wait_for_job(client, job_id)
        assert terminal['progress']['readiness']['map']['percent'] == 100
        assert terminal['progress']['eta'] is None
        result = client.get(url + '/progress').json()
        assert result['snapshotId'] == job_id and result['map']['status'] == 'ready'
        assert result['indexes']['graph']['percent'] == result['analysis']['percent'] == 100
        assert result['analysis']['coverage']['percent'] == 75
        assert result['analysis']['coverage']['status'] == 'partial'
        assert 'documentation' in result['indexes']
        assert 'healthRefresh' in result
        assert client.get('/api/projects/unknown/progress').status_code == 404

        started.clear()
        release.clear()

        def fail(*args, **options):
            started.set()
            assert release.wait(10)
            raise RuntimeError('failed replacement')

        monkeypatch.setattr(store, 'build_graph', fail)
        second = client.post(url + '/rebuild', json={}).json()['job']['id']
        try:
            assert started.wait(5)
            pending = client.get(url + '/progress').json()
            assert pending['previousSnapshotId'] == job_id and pending['snapshotId'] is None
            assert pending['map']['percent'] < 100
        finally:
            release.set()
        job = wait_for_job(client, second)
        assert job['progress']['readiness']['map']['status'] == 'failed'
        assert job['progress']['readiness']['map']['percent'] < 100
        failed = client.get(url + '/progress').json()
        assert failed['map']['status'] == 'failed' and failed['previousSnapshotId'] == job_id


def test_private_status_poll_uses_no_lease_and_no_graph(private_api, monkeypatch):
    """Checking index readiness must not consume a lease or hide removal of a private session."""
    client, manager, clocks, _, _, session, snapshot = private_api
    path = '/api/checkout-sessions/' + session
    before = manager.status(session)['expiresAt']
    clocks.advance(12)
    monkeypatch.setattr(manager.entries[session].store, '_read_graph', lambda *_: pytest.fail('read graph'))
    result = client.get(path + '/progress').json()
    assert result['sessionId'] == session and result['snapshotId'] == snapshot
    assert result['indexes']['documentation']['status'] == 'not-applicable'
    assert result['map']['percent'] == 100
    assert manager.status(session)['expiresAt'] == before
    client.delete(path)
    assert client.get(path + '/progress').status_code == 410


def test_pending_percentages_whitelist_and_unknown_counts():
    """Untrusted errors cannot smuggle text or booleans into the progress fields."""
    data = _pending_progress({'stage': 'extraction', 'elapsedMs': 1,
        'readiness': {'map': {'percent': 29, 'note': 'private'}, 'analysis': {'percent': True},
                      'indexes': {'graph': {'percent': 101}, 'declarations': {'percent': 60}}}})
    assert data['readiness'] == {'map': {'percent': 29}, 'analysis': {},
                                 'indexes': {'declarations': {'percent': 60}}}
    legacy = build_readiness({'snapshotAvailable': True, 'status': 'completed', 'snapshotId': 'one'})
    assert legacy['analysis']['coverage']['percent'] is None
    assert build_readiness({'status': 'completed'})['map']['percent'] is None
    assert documentation_progress('model-unavailable', None, None)['percent'] is None


def test_mcp_progress_tool_preserves_scope(monkeypatch):
    """Respect bound project connections and never mix permanent and temporary handles."""
    calls = []

    async def request(self, method, path, *args, **kwargs):
        calls.append((method, path))
        return {'map': {'percent': 35}}

    monkeypatch.setattr(agent_mcp.LoopbackTransport, 'request', request)
    sid = 'a' * 32

    async def exercise():
        project = agent_mcp.create_mcp(project_id='one')
        unbound = agent_mcp.create_mcp()
        data = agent_mcp.create_mcp(data_map_id='data')
        for host, args in [(project, {}), (unbound, {'sessionId': sid})]:
            assert tool_data(await host.call_tool('get_map_progress', args))['map']['percent'] == 35
        for host, args in [(project, {'projectId': 'two'}), (project, {'sessionId': sid}),
                           (unbound, {'sessionId': sid, 'projectId': 'one'}), (data, {'projectId': 'one'})]:
            with pytest.raises(Exception, match='проект|sessionId|code-map'):
                await host.call_tool('get_map_progress', args)

    asyncio.run(exercise())
    assert calls == [('GET', '/api/projects/one/progress'), ('GET', f'/api/checkout-sessions/{sid}/progress')]


def test_document_index_counts_after_vector_split_and_before_publication(tmp_path, monkeypatch):
    """Check a running vector writer without blocking status on its database lock."""
    from atlas import document_corpus, semantic_index
    from atlas.semantic_service import SemanticService
    from test_grouping_cache import legacy_store
    from test_semantic_index import FakeEmbedding, corpus
    from test_semantic_service import wait_job

    class Vectors(FakeEmbedding):
        """A deterministic provider which pauses after half the vector batches."""

        def available(self):
            return True

        def metadata(self):
            return self.identity()

        def embed(self, texts):
            if self.embedded:
                halfway.set()
                assert resume.wait(8)
            return super().embed(texts)

    state, project, _, _ = legacy_store(tmp_path)
    halfway, resume = Event(), Event()
    monkeypatch.setattr(document_corpus, 'capture_documentation', lambda *_: corpus('one', 'two'))
    monkeypatch.setattr(semantic_index, 'BATCH_SIZE', 1)
    service = SemanticService(state, embedder=Vectors())
    try:
        job = service.submit(project, 'first')['job']
        assert halfway.wait(8)
        row = service.status(project, 'first')['progress']
        assert row['percent'] == 50 and row['completedChunks'] == 1 and row['totalChunks'] == 2
        assert service.get_job(job['id'])['progress']['percent'] == 50
        resume.set()
        assert wait_job(service, job['id'])['progress']['percent'] == 100
        assert service.status(project, 'first')['progress']['percent'] == 100
    finally:
        resume.set()
        service.close()
        state.close()
