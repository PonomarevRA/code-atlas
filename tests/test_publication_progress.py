"""Visibility and retirement at the snapshot publication boundary."""

import json
from pathlib import Path
from threading import Event
import time

import pytest

from atlas import build_progress, snapshot_objects, snapshot_pages, store
from atlas.build_progress import BuildCancelled, BuildProgress, track_build
from atlas.checkout_maps import CheckoutMaps
from test_jobs import fake_build


def wait_for_drain(state):
    """
    Wait for the private worker to release its active job and cleanup admission.
    """
    deadline = time.monotonic() + 10
    while state.active_job is not None or state.maintenance.workers:
        if time.monotonic() >= deadline:
            pytest.fail("Private builder did not drain")
        time.sleep(0.01)


def test_only_worker_progress_refreshes_idle_and_reports_bounded_timings(monkeypatch):
    """
    Freeze time to distinguish advancing rows from repeated status polling.
    """
    clock = [0]
    monkeypatch.setattr(build_progress, 'monotonic', lambda: clock[0])
    progress = BuildProgress('private')
    clock[0] = 1
    progress.stage = 'publication'
    progress.publication('nodes', 1, 3)
    clock[0] = 3
    progress.publication('nodes', 1, 3)
    assert progress.snapshot()['idleMs'] == 2000
    clock[0] = 4
    progress.publication('nodes', 2, 3)
    status = progress.snapshot()
    assert status['idleMs'] == 0
    assert status['timingsMs'] == {'queued': 1000, 'publication': 3000}
    assert status['publication']['timingsMs'] == {'nodes': 3000}
    assert status['readiness']['map']['percent'] < 100
    status['publication']['timingsMs']['nodes'] = 0
    clock[0] = 5
    progress.publication('preview')
    assert progress.snapshot()['publication']['timingsMs'] == {'nodes': 4000, 'preview': 0}
    progress.request_cancel()
    # An independent failure before observing retirement is not a cancelled write.
    assert progress.finish({'status': 'failed'})['stopReason'] == 'build-failed'
    with pytest.raises(BuildCancelled):
        progress.publication('registry')
    assert progress.finish({'status': 'failed'})['stopReason'] == 'cancelled'


@pytest.mark.parametrize('paged', [False, True])
def test_closed_batches_only_publish_counts_before_the_manifest(tmp_path, monkeypatch, paged):
    """
    Exercise both physical encodings and stop between two immutable objects.
    """
    monkeypatch.setattr(snapshot_objects, 'PAGE_THRESHOLD', 0 if paged else 500)
    monkeypatch.setattr(snapshot_pages, 'PAGE_ROWS', 1)
    monkeypatch.setattr(snapshot_objects, 'MAX_RECORDS', 1)
    progress = BuildProgress('private')
    progress.stage = 'publication'
    payload = {'nodes': [{'id': str(i), 'file': 'private.py', 'label': 'secret'} for i in range(4)],
               'edges': []}
    target = tmp_path / 'revision' / 'atlas-graph.json'
    original = progress.publication

    def stop_on_second(phase, done, total):
        """Stop after the first closed batch and verify no other work is admitted."""
        original(phase, done, total)
        progress.request_cancel()

    monkeypatch.setattr(progress, 'publication', stop_on_second)
    with track_build(progress), pytest.raises(BuildCancelled):
        snapshot_objects.write_snapshot(target, payload)
    report = progress.snapshot()['publication']
    assert report['phase'] == ('paged-nodes' if paged else 'nodes')
    assert report['completedRows'] == 1 and report['totalRows'] == 4
    assert 'private.py' not in json.dumps(report) and 'secret' not in json.dumps(report)
    assert not target.exists() and not list(tmp_path.rglob('*.tmp'))
    # Context exit detaches cancellation even in the same thread.
    snapshot_objects.write_snapshot(target, payload)
    assert snapshot_objects.read_snapshot(target) == payload


def test_finish_during_publication_keeps_previous_revision_until_cleanup(tmp_path, source_project, monkeypatch):
    """
    Retire an actual private store after writing its new objects but before the registry swap.
    """
    manager = CheckoutMaps(tmp_path / 'data')
    monkeypatch.setattr(store, 'build_graph', fake_build)
    waiting, release = Event(), Event()
    publish = store.publish_progressive_map

    def pause_after_preview(*args, **kwargs):
        """Hold the worker with a private manifest and leave the store lock available."""
        publish(*args, **kwargs)
        waiting.set()
        assert release.wait(10)

    try:
        sid = manager.ensure(source_project, 'publication-test')['sessionId']
        entry = manager.entries[sid]
        state = entry.store
        wait_for_drain(state)
        before = Path(state.projects[entry.project_id]['_graph'])
        contents = before.read_bytes()
        monkeypatch.setattr(store, 'publish_progressive_map', pause_after_preview)
        job = manager.rebuild(sid)['job']['id']
        assert waiting.wait(10)
        status = state.map_progress(entry.project_id)
        assert status['jobId'] == job and status['publication']['phase'] == 'preview'
        assert status['snapshotId'] is None and status['previousSnapshotId'] == before.parent.name
        assert 'nodes' in status['publication']['timingsMs']
        assert manager.finish(sid)['state'] == 'deleting'
        assert state.get_job(job)['progress']['cancelRequested']
        assert entry.path.is_dir()
        release.set()
        wait_for_drain(state)
        finished = state.get_job(job)
        assert finished['status'] == 'failed'
        assert finished['progress']['stopReason'] == 'cancelled'
        assert finished['progress']['stoppedStage'] == 'publication'
        old = json.loads(state.registry.read_text())[entry.project_id]
        assert old['_graph'] == str(before) and job not in old['_publishedSnapshots']
        assert before.read_bytes() == contents
        manager.sweep()
        assert sid not in manager.entries and not entry.path.exists()
    finally:
        release.set()
        manager.close()
