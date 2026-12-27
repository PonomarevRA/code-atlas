"""Worker checkpoint timing and bounded estimates during a live map build."""

from collections import OrderedDict

import pytest

from atlas import build_progress


@pytest.fixture
def clock(monkeypatch):
    """
    Isolate each test from real time and successful jobs in other tests.

    Args:
        monkeypatch: Pytest fixture restoring the module clock and history.
    Returns:
        Mutable monotonic clock in seconds, starting at zero.
    """
    now = [0]
    monkeypatch.setattr(build_progress, 'monotonic', lambda: now[0])
    monkeypatch.setattr(build_progress, '_recent', OrderedDict())
    return now


def test_checkpoint_clocks_follow_worker_changes_between_polls(clock):
    """
    Keep stage and activity clocks independent of polling and percentage rounding.

    Args:
        clock: Job time in seconds.
    """
    job = build_progress.BuildProgress('project')
    clock[0] = 1
    assert job.snapshot()['idleMs'] == 1000
    clock[0] = 2
    job.stage = 'extraction'
    clock[0] = 4
    job.extraction = ('chunks', 1, 1000)
    percent = job.readiness()['map']['percent']
    clock[0] = 6
    job.extraction = ('chunks', 2, 1000)
    clock[0] = 7
    job.stage = 'extraction'
    job.extraction = ('chunks', 2, 1000)
    current = job.snapshot()
    assert current['readiness']['map']['percent'] == percent
    assert current['elapsedMs'] == 7000
    assert current['stageElapsedMs'] == 5000
    assert current['idleMs'] == 1000
    clock[0] = 8
    assert job.snapshot()['idleMs'] == 2000
    for index in ('declarations', 'roslyn'):
        job.record_index(index, 1, 1000)
        assert job.snapshot()['idleMs'] == 0
        clock[0] += 1
        job.record_index(index, 1, 1000)
        assert job.snapshot()['idleMs'] == 1000
        job.record_index(index, 2, 1000)
        assert job.snapshot()['idleMs'] == 0
        clock[0] += 1
    job.stage = 'enrichment'
    assert job.snapshot()['stageElapsedMs'] == job.snapshot()['idleMs'] == 0
    job.analysis = ('dispatch', 1, 8)
    clock[0] += 1
    job.analysis = ('delegate-dispatch', 1, 8)
    clock[0] += 1
    job.analysis = ('delegate-dispatch', 1, 8)
    assert job.snapshot()['stageElapsedMs'] == 2000
    assert job.snapshot()['idleMs'] == 1000


def test_first_build_uses_actual_progress_and_counts_down_from_checkpoint(clock):
    """
    Check the observed poll times of a 50.48 second build with slower late analysis.

    The original trace did not include exact checkpoint times. Simulate work
    before each read to keep observation time separate from progress time.

    Args:
        clock: Job time in seconds.
    """
    job = build_progress.BuildProgress('project')
    job.outline = build_progress.inventory_outline({'files': ['main.py'] * 2886})
    job.stage = 'extraction'
    initial = job.snapshot()['eta']
    assert initial['basis'] == 'inventory-heuristic'
    clock[0] = 10
    job.stage = 'enrichment'
    clock[0] = 14
    job.analysis = ('members', 2, 8)
    clock[0] = 15.425
    current = job.snapshot()
    assert current['readiness']['map']['percent'] == 67
    estimate = current['eta']
    assert estimate['basis'] == 'stage-progress'
    assert 0 < estimate['minSeconds'] <= 35.055 <= estimate['maxSeconds'] < initial['maxSeconds'] / 10
    clock[0] += 3
    polled = job.snapshot()['eta']
    assert polled['maxSeconds'] == estimate['maxSeconds'] - 3
    clock[0] = 39
    job.analysis = ('grouping', 7, 8)
    clock[0] = 40.55
    last = job.snapshot()
    assert last['readiness']['map']['percent'] == 86
    assert last['eta']['minSeconds'] <= 9.93 <= last['eta']['maxSeconds'] < estimate['maxSeconds']


def test_fast_extraction_leaves_time_for_expensive_analysis(clock):
    """
    Cover a 2407-file build observed publishing between 33 and 39 seconds.

    Args:
        clock: Job time in seconds.
    """
    job = build_progress.BuildProgress('archive')
    job.outline = build_progress.inventory_outline({'files': ['main.py'] * 2407})
    clock[0] = 6
    job.stage = 'enrichment'
    clock[0] = 6.885
    job.analysis = ('members', 2, 8)
    for poll in (10.038, 20.075):
        clock[0] = poll
        estimate = job.snapshot()['eta']
        assert estimate['basis'] == 'stage-progress'
        assert poll + estimate['minSeconds'] <= 33
        assert 39 <= poll + estimate['maxSeconds'] < 60


def test_stale_and_overrun_estimates_need_new_progress(clock):
    """
    Drop stale forecasts, recover on progress and omit active clocks after failure.

    Args:
        clock: Job time in seconds.
    """
    job = build_progress.BuildProgress('project')
    job.outline = build_progress.inventory_outline({'files': ['main.py'] * 1000})
    job.stage = 'extraction'
    clock[0] = 10
    job.extraction = ('chunks', 40, 100)
    clock[0] = 69.5
    assert job.snapshot()['eta']['basis'] == 'stage-progress'
    clock[0] = 70
    assert job.snapshot()['idleMs'] == 60_000
    assert job.snapshot()['eta'] is None
    job.stage = 'publication'
    assert job.snapshot()['eta']['basis'] == 'stage-progress'
    clock[0] = 120
    assert job.snapshot()['idleMs'] == 50_000
    assert job.snapshot()['eta'] is None
    final = job.finish({'status': 'failed'})
    assert final['eta'] is None
    assert 'idleMs' not in final and 'stageElapsedMs' not in final
    assert build_progress.BuildProgress('project').snapshot()['eta'] is None


def test_unreliable_inventories_and_similar_successful_builds(clock):
    """
    Require inventory evidence for cold estimates and retain project-local history.

    Args:
        clock: Job time in seconds.
    """
    job = build_progress.BuildProgress('project')
    clock[0] = 15
    job.stage = 'enrichment'
    job.analysis = ('members', 2, 8)
    for inventory in ({'files': ['main.py'], 'truncated': True}, {'files': ['readme.txt']}):
        job.outline = build_progress.inventory_outline(inventory)
        assert job.snapshot()['eta'] is None
    job.outline = build_progress.inventory_outline({'files': ['main.py'] * 100})
    clock[0] = 50
    job.complete()
    next_job = build_progress.BuildProgress('project')
    next_job.outline = build_progress.inventory_outline({'files': ['other.py'] * 105})
    assert next_job.snapshot()['eta'] == {'minSeconds': 25, 'maxSeconds': 100, 'basis': 'previous-build'}
    next_job.outline['inventoryTruncated'] = True
    assert next_job.snapshot()['eta'] is None
    next_job.outline['inventoryTruncated'] = False
    clock[0] += 60
    assert next_job.snapshot()['eta'] is None
