"""Position and impact frames on real Python declarations and snapshot edges."""

from hashlib import sha256
from threading import Event

import pytest

from atlas import search_stream_position as stream
from atlas.position_context import PositionContextInput
from atlas.position_context_api import read_position_context
from atlas.search_stream_models import Start
from atlas.store import StoreError
from test_position_context_api import PROGRAM, position_api


def request(**changes):
    """Build a strict stream request for a function with both direct and indirect callers."""
    fields = dict(action='start', kind='position', snapshotId='one', file='sample.py', line=8)
    return Start(**(fields | changes))


def stable(value):
    """Compare evidence across separate source reads without comparing wall clocks."""
    if isinstance(value, dict):
        return {key: stable(item) for key, item in value.items() if key not in ('currentReadAt', 'sourceReadAt')}
    if isinstance(value, list):
        return [stable(item) for item in value]
    return value


@pytest.mark.parametrize('view', ['compact', 'full'])
@pytest.mark.parametrize('direction', ['both', 'outgoing', 'incoming'])
def test_final_matches_position_reader(position_api, view, direction):
    """The preview is one hop and the final reply matches a separate full-budget request."""
    _, store, _, _, _ = position_api
    body = request(view=view, direction=direction)
    preview, final = stream.position_events(store, store.project, body, Event())
    assert preview['provisional'] and preview['stage'] == 'preview'
    assert preview['result']['depth'] == 1
    assert 'top' not in {node['id'] for node in preview['result']['nodes']}
    assert final['kind'] == 'position' and final['stage'] == 'final'
    normal = PositionContextInput(snapshotId='one', file='sample.py', line=8, view=view, direction=direction)
    assert stable(final['result']) == stable(read_position_context(store, store.project, normal))


def test_impact_on_checkout_distinguishes_test_candidates(position_api):
    """Include actual upstream callers and test-like paths without declaring tests passed."""
    _, store, manager, _, sid = position_api
    (store.root / 'test_sample.py').write_text(PROGRAM)
    store.graph['nodes'][0]['file'] = 'test_sample.py'
    entry = manager.entries[sid]
    with manager.access(sid):
        preview, final = stream.position_events(entry.store, entry.project_id, request(kind='impact'), Event(), sid)
    assert preview['result']['impact']['directCallerCount'] == 1
    assert preview['result']['impact']['transitiveCallerCount'] == 0
    result = final['result']
    assert result['temporary'] and result['checkoutSessionId'] == sid
    assert 'leaf' not in {node['id'] for node in result['nodes']}
    assert result['direction'] == 'incoming' and result['view'] == 'compact'
    summary = result['impact']
    assert summary['status'] == 'partial'
    assert (summary['directCallerCount'], summary['transitiveCallerCount']) == (1, 2)
    assert summary['affectedFiles'] == ['sample.py', 'test_sample.py']
    assert summary['testCandidates'] == ['test_sample.py']
    assert summary['testEvidence'] == 'file-name-only'


@pytest.mark.parametrize('changes', [dict(depth=1), dict(maxNodes=1), dict(direction='incoming', line=2)])
def test_no_extra_work_without_deeper_calls(position_api, changes):
    """Do not wait for a second call on a leaf, one-hop request or anchor-only budget."""
    _, store, _, _, _ = position_api
    final, = stream.position_events(store, store.project, request(**changes), Event())
    assert final['stage'] == 'final'
    assert store.reads == 1


def test_cancellation_prevents_second_traversal(position_api):
    """Cancel before first access or while paused on the first compact frame."""
    _, store, _, _, _ = position_api
    stopped = Event()
    events = stream.position_events(store, store.project, request(kind='impact'), stopped)
    assert next(events)['stage'] == 'preview'
    assert store.reads == 1
    stopped.set()
    assert not list(events)
    assert not list(stream.position_events(store, store.project, request(), stopped))
    assert store.reads == 1


def test_resume_checks_editor_hash_and_publication(position_api):
    """Only immutable matching source can extend previously emitted position evidence."""
    _, store, _, _, _ = position_api
    edited = stream.position_events(store, store.project, request(kind='impact'), Event())
    changed = stream.position_events(store, store.project, request(), Event())
    assert next(edited)['stage'] == next(changed)['stage'] == 'preview'
    (store.root / 'sample.py').write_text(PROGRAM + '# edited')
    with pytest.raises(StoreError) as error:
        next(edited)
    assert error.value.status == 409
    (store.root / 'sample.py').write_text(PROGRAM)
    store.snapshot = 'two'
    with pytest.raises(StoreError) as error:
        next(changed)
    assert error.value.status == 409


def test_stale_neighbor_withholds_impact(position_api):
    """A changed upstream caller must not be summarized from the older snapshot."""
    _, store, _, _, _ = position_api
    (store.root / 'caller.py').write_text(PROGRAM)
    store.graph['nodes'][0]['file'] = 'caller.py'
    events = stream.position_events(store, store.project, request(kind='impact'), Event())
    assert next(events)['stage'] == 'preview'
    (store.root / 'caller.py').write_text(PROGRAM + '# stale')
    result = next(events)['result']
    assert result['status'] == 'unknown'
    assert result['edges'] == [] and result['impact']['affectedFiles'] == []
    assert result['impact']['status'] == 'unknown' and result['impact']['directCallerCount'] is None


def test_unverified_neighbors_are_not_treated_as_a_leaf(position_api):
    """Unknown results may hide deeper edges and a different truncation status."""
    _, store, _, _, _ = position_api
    (store.root / 'caller.py').write_text(PROGRAM + '# stale')
    store.graph['nodes'][1]['file'] = 'caller.py'
    event, = stream.position_events(store, store.project, request(direction='incoming', maxNodes=2), Event())
    normal = PositionContextInput(snapshotId='one', file='sample.py', line=8, direction='incoming',
                                  maxNodes=2, view='compact')
    assert event['stage'] == 'final'
    assert event['result']['status'] == 'unknown'
    assert event['result']['truncated']
    assert stable(event['result']) == stable(read_position_context(store, store.project, normal))


def test_untrusted_input_and_bounded_result(position_api, monkeypatch):
    """Preserve hash, source and budget errors without slicing a raw identifier."""
    _, store, _, _, _ = position_api
    for changes, status in [(dict(expectedSourceHash=sha256(b'edited').hexdigest()), 409),
                            (dict(file='missing.py'), 404)]:
        with pytest.raises(StoreError) as error:
            next(stream.position_events(store, store.project, request(**changes), Event()))
        assert error.value.status == status
    monkeypatch.setattr(stream, 'MAX_RESULT_BYTES', 300)
    with pytest.raises(StoreError) as error:
        next(stream.position_events(store, store.project, request(), Event()))
    assert error.value.status == 413


def test_full_view_fits_cursor_without_mutating_shared_evidence(position_api, monkeypatch):
    """Leave room for the cursor by dropping an optional record from a private copy."""
    _, store, _, _, _ = position_api
    normal = PositionContextInput(snapshotId='one', file='sample.py', line=8, view='full')
    shared = read_position_context(store, store.project, normal)
    shared['sourceEvidence']['events'].append({'description': 'a' * 1500})
    budget = stream.json_bytes(shared) - 1000
    monkeypatch.setattr(stream, 'MAX_RESULT_BYTES', budget)
    frame = stream._frame(shared, 'position', 'final')
    result = frame['result']
    assert stream.json_bytes(result) <= budget
    assert result['truncated'] and result['sourceEvidence']['truncated']
    assert result['anchorId'] == shared['anchorId'] and result['edges'] == shared['edges']
    assert len(result['sourceEvidence']['events']) + 1 == len(shared['sourceEvidence']['events'])
