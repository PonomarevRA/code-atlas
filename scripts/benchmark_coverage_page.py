"""Compare coverage API costs in isolated copies of an existing, trusted local test map.

Use a fresh process for each mode/client count. Run on the same host with identical
source files. The ASGI test client includes server encoding and response buffering
in RSS, but no browser DOM or network transit. No source or response text is logged.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import resource
import shutil
import statistics
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import time

from fastapi.testclient import TestClient


def copy_registry(source: Path, root: Path) -> None:
    """Point only disposable copies at the relocated maps. Preserve the checkout path."""
    projects = json.loads((source / 'projects.json').read_text())
    if len(projects) != 1:
        raise ValueError('Supply a single-project test registry')
    project = next(iter(projects.values()))
    for key in ('_graph', '_rawGraph', '_mcpGraph'):
        if project.get(key):
            relative = Path(project[key]).resolve().relative_to((source / 'maps').resolve())
            project[key] = str(root / 'maps' / relative)
    shutil.copytree(source / 'maps', root / 'maps')
    (root / 'projects.json').write_text(json.dumps(projects))


def request(client, endpoint, snapshot, mode, start_gate):
    """Measure repeated analysis after the project selector is already populated."""
    payload = {'snapshotId': snapshot, 'reportPaths': []}
    start_gate.wait(timeout=10)
    started = time.perf_counter()
    size = 0
    if mode == 'legacy':
        graph = client.get(endpoint + '/graph').raise_for_status()
        size = len(graph.content)
        del graph
    else:
        payload['view'] = {}
    reply = client.post(endpoint + '/test-coverage', json=payload).raise_for_status()
    data = reply.json()
    if data.get('snapshotId') != snapshot or (mode == 'pages' and 'selection' not in data):
        raise RuntimeError('Unexpected revision or response shape')
    return [round(1000 * (time.perf_counter() - started), 3), size + len(reply.content)]


def measure(app, mode, clients, waves):
    """Synchronize each wave, recording individual latency and per-process resource use."""
    with TestClient(app, base_url='http://127.0.0.1:8765') as client, ThreadPoolExecutor(clients) as pool:
        project = client.get('/api/projects').raise_for_status().json()['projects'][0]
        endpoint = '/api/projects/' + project['id']
        snapshot = project['snapshotId']
        for index in range(waves + 1):
            gate = Barrier(clients)
            start_cpu = time.process_time()
            jobs = [pool.submit(request, client, endpoint, snapshot, mode, gate) for _ in range(clients)]
            events = [job.result() for job in jobs]
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            yield dict(mode=mode, clients=clients, snapshot=snapshot, round=index, events=events,
                       cpuMs=round(1000 * (time.process_time() - start_cpu), 3),
                       rss=rss if sys.platform == 'darwin' else rss * 1024)


def summarize(rows):
    """Exclude the first cold wave and use the nearest-rank p95 over warm requests."""
    times = sorted(value for row in rows[1:] for value, _ in row['events'])
    sizes = [size for row in rows[1:] for _, size in row['events']]
    return dict(count=len(times), p50Ms=statistics.median(times), p95Ms=times[math.ceil(.95 * len(times)) - 1],
                medianBytes=statistics.median(sizes), peakMiB=round(max(row['rss'] for row in rows) / 2**20, 2),
                cpuMsPerRequest=round(sum(row['cpuMs'] for row in rows[1:]) / len(times), 2))


def main():
    """Load one specific Atlas checkout and measure only the selected page contract."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('registry', type=Path)
    parser.add_argument('--atlas-root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--mode', choices=('legacy', 'pages'), required=True)
    parser.add_argument('--clients', type=int, choices=(1, 2), default=1)
    parser.add_argument('--waves', type=int, default=30)
    parser.add_argument('--rss-limit-mib', type=int, default=5120)
    args = parser.parse_args()
    if args.waves < 1 or args.rss_limit_mib < 1:
        parser.error('Positive waves and RSS limit required')
    sys.path.insert(0, str(args.atlas_root.resolve()))
    from atlas.server import create_app
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve() / 'state'
        root.mkdir()
        copy_registry(args.registry.resolve(), root)
        rows = []
        for row in measure(create_app(root), args.mode, args.clients, args.waves):
            print(json.dumps(row), flush=True)
            rows.append(row)
            if row['rss'] > args.rss_limit_mib * 2**20:
                raise MemoryError('Stopping after a wave above the peak RSS limit')
        print(json.dumps(summarize(rows)), file=sys.stderr)


if __name__ == '__main__':
    main()
