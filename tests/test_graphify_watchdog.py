"""Time bounds for large Graphify jobs, independent of CPU speed."""

from pathlib import Path
import subprocess
import sys

import pytest

from atlas.integrations.graphify import adapter


class ClockedWorker:
    """Advance a virtual clock by one poll and publish scripted worker events."""

    args = ['graphify-chunks']
    returncode = 0

    def __init__(self, path, events):
        """Bind one private progress file and a sequence ending at process exit."""
        self.path = path
        self.events = iter(events)
        self.elapsed = 0

    def monotonic(self):
        """Expose elapsed simulated time without altering the system clock."""
        return self.elapsed

    def communicate(self, timeout):
        """Return the captured result only when no more checkpoints remain."""
        event = next(self.events, None)
        if event is None:
            return 'complete', ''
        self.elapsed += timeout
        self.path.write_bytes(event)
        raise subprocess.TimeoutExpired(self.args, timeout)


def simulate(tmp_path, monkeypatch, events):
    """Use a 200-second polling interval so three unchanged samples exhaust the budget."""
    worker = ClockedWorker(tmp_path / 'progress', events)
    monkeypatch.setattr(adapter, 'time', worker)
    monkeypatch.setattr(adapter, 'POLL_SECONDS', 200)
    return adapter._wait_for_chunks(worker, worker.path)


def test_progress_across_chunks_and_global_resolution(tmp_path, monkeypatch):
    """A long job may advance through global phases whose counters restart at one."""
    result = simulate(tmp_path, monkeypatch, [
        b'plan 10000', b'chunks 1', b'chunks 2', b'chunks 300',
        b'cache 128', b'extract 32', b'resolved 10000', b'exported 10000',
    ])
    assert result.stdout == 'complete'


@pytest.mark.parametrize('bad', [b'chunks 2', b'chunks 1', b'plan 500', b'? 5', b'cache invalid',
                                 b'cache ' + b'9' * 40, b'\xff'])
def test_repeated_regressing_or_corrupt_events_do_not_extend_job(tmp_path, monkeypatch, bad):
    """Only new progress can prevent the idle timeout."""
    with pytest.raises(adapter.GraphifyError, match='600 .*chunks.*2'):
        simulate(tmp_path, monkeypatch, [b'chunks 2', bad, bad, bad])


def test_even_active_workers_have_a_hard_limit(tmp_path, monkeypatch):
    """Advancing counters cannot keep a worker alive forever."""
    monkeypatch.setattr(adapter, 'MAX_BUILD_SECONDS', 725)
    with pytest.raises(adapter.GraphifyError, match='общий лимит 725'):
        simulate(tmp_path, monkeypatch, [f'chunks {i}'.encode() for i in range(1, 6)])


def test_stalled_subprocess_is_reaped_and_progress_removed(tmp_path, monkeypatch):
    """A real sleeping worker is killed even if old jobs left checkpoint files nearby."""
    monkeypatch.setattr(adapter, 'IDLE_SECONDS', 0.3)
    monkeypatch.setattr(adapter, 'POLL_SECONDS', 0.05)
    stale = tmp_path / 'old'
    stale.write_text('exported 123')
    monkeypatch.setenv('ATLAS_CHUNK_PROGRESS', str(stale))
    with pytest.raises(adapter.GraphifyError, match='без продвижения.*start'):
        adapter._run_provider([sys.executable, '-c', 'import time; time.sleep(10)'], tmp_path, True)
    assert list(tmp_path.iterdir()) == [stale]


def test_worker_progress_extends_only_chunked_runs(tmp_path, monkeypatch):
    """Exercise the standalone publisher and drain output beyond the original deadline."""
    worker = Path(__file__).parents[1] / 'resources/integrations/graphify/chunk_worker.py'
    script = """
import runpy, sys, time
publish = runpy.run_path(sys.argv[1])['_progress_writer']()
for index in range(1, 9):
    publish('chunks', index)
    print('x' * 16384, flush=True)
    time.sleep(0.2)
print('finished', file=sys.stderr)
"""
    monkeypatch.setattr(adapter, 'IDLE_SECONDS', 1)
    monkeypatch.setattr(adapter, 'POLL_SECONDS', 0.1)
    command = [sys.executable, '-c', script, str(worker)]
    result = adapter._run_provider(command, tmp_path, True)
    assert result.returncode == 0 and result.stderr.strip() == 'finished'
    assert result.stdout.count('x') == 8 * 16384
    assert not list(tmp_path.iterdir())
    with pytest.raises(subprocess.TimeoutExpired):
        adapter._run_provider(command, tmp_path, False)
