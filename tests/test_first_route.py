"""Contracts for onboarding, optional evidence and explicit private session handoff."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event

import pytest

from atlas.checkout_maps.orientation import ReadingRoute, _verify_steps
from atlas.checkout_maps_mcp import register_checkout_tools
from atlas.progressive_map import write_progressive_map
from atlas.store import StoreError
from test_checkout_maps_api import private_api, ToolRegistry
from test_position_context import fixture, query
from test_project_overview_cache import overview_store, PROJECT, SNAPSHOT


def test_preview_overview_skips_full_graph_and_detaches(overview_store, monkeypatch):
    """The first page can open with no graph hydration, even when reused by another caller."""
    store, _, path = overview_store
    write_progressive_map(store.data_dir, path, store._read_graph(path))
    monkeypatch.setattr(store, '_read_graph', lambda *_: pytest.fail('full hydration'))
    data = store.project_overview(PROJECT, SNAPSHOT)
    data['areas'].clear()
    assert store.project_overview(PROJECT, SNAPSHOT)['areas']


def test_shared_failure_retry(overview_store, monkeypatch):
    """Unexpected cold failures must drain pending reads and permit immediate retries."""
    store, _, _ = overview_store
    with monkeypatch.context() as patch:
        def fail(*args):
            """Interrupt a cold read before caching any evidence."""
            raise ValueError('injected')
        patch.setattr(store, '_overview_source_stamp', fail)
        with pytest.raises(ValueError, match='injected'):
            store.project_overview(PROJECT)
    assert not store._overview_pending
    assert store.project_overview(PROJECT)['snapshot']['available']


def test_private_brief_and_tests_via_mcp(private_api):
    """Exercise exact MCP proxies through a local host, including rejection of a crossed scope."""
    client, _, _, _, registry, sid, revision = private_api
    original = registry.read_bytes()
    tools = ToolRegistry()

    async def request(method, path, body=None):
        """Forward requests through the same HTTP validation used by a real private session."""
        response = client.request(method, path, json=body)
        assert response.is_success, response.text
        return response.json()

    register_checkout_tools(tools, request)
    for name in ('get_checkout_brief', 'get_checkout_test_coverage'):
        result = asyncio.run(tools.tools[name](sid, revision))
        assert result['snapshotId'] == revision and result['checkoutSessionId'] == sid
        assert 'coverageUrl' not in result and result['temporary']
    base = '/api/checkout-sessions/' + sid
    assert client.post(base + '/brief', json={'snapshotId':'old'}).status_code == 409
    step = {'nodeId':'first','file':'service.py','line':1,'sourceHash':'a'*64}
    route = {'projectId':'other','version':1,'snapshotId':revision,'steps':[step]}
    assert client.post(base + '/brief', json={'snapshotId':revision,'route':route}).status_code == 409
    assert client.post(base + '/test-coverage', json={'snapshotId':revision,'offset':1}).status_code == 409
    assert registry.read_bytes() == original


def test_received_branch_preserves_order_and_checks_each_hash(tmp_path):
    """A different origin revision must be disclosed. A change to either step rejects the route."""
    text = 'def a(): return b()\ndef b(): return 3\n'
    graph, digest = fixture(tmp_path, text, [('a','a',1),('b','b',2)])
    route = ReadingRoute(version=1, projectId='project', snapshotId='old', steps=[
        {'nodeId': key, 'file':'code.py','line':i,'sourceHash':digest} for i,key in enumerate('ab', 1)])
    result = _verify_steps(tmp_path, graph, route, 's')
    assert result['revisionChanged'] and [s['nodeId'] for s in result['steps']] == ['a','b']
    route.steps[1].sourceHash = '0'*64
    with pytest.raises(StoreError, match='hash'):
        _verify_steps(tmp_path, graph, route, 's')
    route.steps[1].sourceHash = digest
    (tmp_path/'code.py').write_text(text+'# changed')
    with pytest.raises(StoreError, match='hash'):
        _verify_steps(tmp_path, graph, route, 's')


@pytest.mark.parametrize('view', ['compact','full'])
def test_lexical_hints_never_create_graph_links(tmp_path, view):
    """Distinguish a unique factory assignment from shadowing an outer name."""
    text = 'def app():\n    store = Store()\n    def run():\n        return store.build()\n    return run\n'
    graph,_ = fixture(tmp_path,text,[('run','run',3)])
    graph['nodes'].append({'id':'build','file':'other.py','line':42,'label':'build()',
                           'callableFacts':{'declaringType':'Store'},'memberFacts':{'name':'build'}})
    data = query(tmp_path,graph,4,view=view)
    assert data['status']=='resolved' and not data['edges']
    calls = data['coverage']['calls']
    assert calls['withoutTarget']==1 and calls['candidates'][0]['nodeId']=='build'
    text = text.replace('run():','run(store):')
    (tmp_path/'code.py').write_text(text)
    graph['nodes'][0]['complexity']['sourceHash'] = sha256(text.encode()).hexdigest()
    assert not query(tmp_path,graph,4,view=view)['coverage']['calls']['candidates']


def test_executor_callback_is_not_a_direct_call(tmp_path):
    """Only mark the function passed to submit as a candidate, never a proven invocation."""
    text = 'class Job:\n    def run(self):\n        self.executor.submit(self.work)\n    def work(self): pass\n'
    graph,_ = fixture(tmp_path,text,[('run','run',2),('work','work',4)])
    graph['nodes'][1].update(callableFacts={'declaringType':'Job'},memberFacts={'name':'work'})
    data = query(tmp_path,graph,3,view='compact')
    assert not data['edges']
    assert data['coverage']['calls']['candidates'][0]['kind']=='submitted-callback'


def test_missed_callbacks_have_a_bounded_lookup(monkeypatch):
    """Missing targets still consume the attempt budget and share a single node traversal."""
    import ast
    from types import SimpleNamespace
    from atlas.position_context import call_evidence

    class Nodes(dict):
        """Count whole graph scans even when no node matches."""
        scans = 0

        def values(self):
            """Count each lookup pass."""
            self.scans += 1
            return super().values()

    text = 'class Job:\n def run(self):\n' + '  pool.submit(self.missing)\n' * 40
    monkeypatch.setattr(call_evidence, 'parsed_tree', lambda *_: ast.parse(text))
    analysis = SimpleNamespace(files={'job.py': {'text': text}})
    events = [{'kind': 'call', 'callee': 'submit', 'line': line} for line in range(3, 43)]
    selection = {'file': 'job.py', 'astAvailable': True, 'status': 'resolved',
                 'sourceEvidence': {'sourceStatus': 'parsed', 'line': 2, 'events': events}}
    nodes = Nodes()
    result = call_evidence.call_coverage(selection, analysis, nodes, True)
    assert nodes.scans == 1 and not result['candidates']
    assert result['analysisLimited'] and result['status'] == 'partial'
    # Calls omitted by upstream analysis cannot become new candidates.
    events.clear()
    assert not call_evidence.call_coverage(selection, analysis, nodes, True)['candidates']
    assert nodes.scans == 1


def test_overlapping_overviews_share_one_detached_read(overview_store, monkeypatch):
    """A second waiter must join without holding the registry lock and own its response."""
    from concurrent.futures import Future
    store, _, _ = overview_store
    original = store._overview_evidence
    entered, joined = Event(), Event()
    reads = []

    class WaitingFuture(Future):
        """Signal a join deterministically without relying on sleep timing."""
        def result(self, timeout=None):
            """Only the waiter can observe a pending future."""
            if not self.done():
                joined.set()
            return super().result(timeout)

    def read(*args):
        """Hold the owner until a peer has observed the shared result handle."""
        reads.append(args)
        entered.set()
        assert joined.wait(4)
        return original(*args)

    monkeypatch.setattr('atlas.store.Future', WaitingFuture)
    monkeypatch.setattr(store, '_overview_evidence', read)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(store.project_overview, PROJECT, SNAPSHOT)
        assert entered.wait(3)
        second = pool.submit(store.project_overview, PROJECT, SNAPSHOT)
        left, right = first.result(timeout=6), second.result(timeout=6)
    assert len(reads) == 1 and left == right
    left['areas'].clear()
    assert right['areas'] and not store._overview_pending


def test_shadow_overview_reports_counts_only(overview_store):
    """A hypothesis cannot turn into a source fact, a start or a disclosed model payload."""
    from atlas.project_overview import snapshot_overview
    store, _, path = overview_store
    graph = store._read_graph(path)
    before = snapshot_overview(graph, SNAPSHOT)
    graph['metadata']['integrationShadow'] = {'status': 'ready', 'candidates': [{'payload': 'opaque'}]}
    after = snapshot_overview(graph, SNAPSHOT)
    assert before['integrationShadow']['hypothesisCount'] == 0
    assert after['integrationShadow'] == {'hypothesisCount': 1, 'mode': 'shadow', 'status': 'ready'}
    assert before['suggestedStarts'] == after['suggestedStarts']


def test_test_candidates_are_paged_separately_from_coverage():
    """Only marked test files appear and changing query cannot silently resume a page."""
    from atlas.checkout_maps.orientation import TestsQuery
    from atlas.checkout_maps.test_locations import candidate_page
    paths = ['tests/test_jobs.py', 'src/jobs.py', 'jobs.test.ts', 'jobs.js']
    graph = {'nodes': [{'id': str(i), 'file': path, 'line': 1, 'label': 'test_jobs()'}
                       for i, path in enumerate(paths)]}
    body = TestsQuery(section='candidates', snapshotId='s', query='jobs', limit=1)
    first = candidate_page('p', graph, body)
    assert first['coverageStatus'] == 'unknown' and first['pagination']['total'] == 2
    assert first['candidates'][0]['file'] == paths[0]
    body.offset = first['pagination']['nextOffset']
    body.analysisId = first['analysisId']
    second = candidate_page('p', graph, body)
    assert second['candidates'][0]['file'] == paths[2] and second['pagination']['nextOffset'] is None
    body.query = 'other'
    with pytest.raises(StoreError, match='scope'):
        candidate_page('p', graph, body)


def test_corrupt_extra_areas_fall_back_to_snapshot(overview_store):
    """Structurally invalid JSON must not poison future checkout brief reads."""
    import sqlite3
    from contextlib import closing
    from atlas.progressive_map import _preview_path
    store, _, path = overview_store
    write_progressive_map(store.data_dir, path, store._read_graph(path))
    with closing(sqlite3.connect(_preview_path(store.data_dir, path))) as db:
        db.execute('UPDATE orientation_v1 SET data=?',
                   ('{"areas":[],"moreAreas":"corrupt","suggestedStarts":[],"purpose":{}}',))
        db.commit()
    assert store.project_overview(PROJECT, SNAPSHOT)['areas']
