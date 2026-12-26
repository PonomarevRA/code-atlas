"""Replay a Code Tree C# cursor manifest through an isolated Atlas HTTP application.

Run as python -m tools.benchmark_value_trace SOURCE SNAPSHOT POINTS. Supply only
trusted local indexes. The large graph is never serialized into an Atlas response.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
from pathlib import Path
import resource
import shutil
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from fastapi.testclient import TestClient

from atlas.server import create_app

_SNAPSHOT = '1' * 32


def workload(points, quick=False):
    """Match Code Tree qa/trace_load.py or replay the fixed 128-call development slice."""
    if quick:
        if len(points) < 1024:
            raise ValueError('The short comparison needs a manifest of at least 1,024 cursors')
        sample = points[:1024:8]
        for point in sample[:64]:
            yield 'navigate', [point], 'backward'
        for _ in range(32):
            yield 'repeat', [sample[3]], 'backward'
        for point in sample[64:80]:
            yield 'both', [point], 'both'
        for start in range(0, 128, 8):
            yield 'batch', sample[start:start + 8], 'backward'
        return
    for point in points:
        yield 'navigate', [point], 'backward'
        for _ in range(4):
            yield 'repeat', [point], 'backward'
        yield 'both', [point], 'both'
    for start in range(0, len(points) - 7, 8):
        batch = points[start:start + 8]
        yield 'batch', batch, 'both'
        yield 'repeatBatch', batch, 'both'


def prepare(home, root, snapshot):
    """Copy four native files and register only a fixture pointer in the temporary store."""
    folder = home / 'maps' / 'projects' / 'demo' / _SNAPSHOT
    index = folder / 'code-tree'
    index.mkdir(parents=True)
    for name in ('graph.ctg', 'facts.cti', 'symbols.cts', 'bindings.ctb'):
        shutil.copyfile(snapshot / name, index / name)
    graph = folder / 'atlas-graph.json'
    graph.write_text('{}')
    project = dict(id='demo', name='demo', path=str(root.resolve()), status='completed',
                   _graph=str(graph), _rawGraph=str(index / 'graph.ctg'))
    (home / 'projects.json').write_text(json.dumps({'demo': project}))


def peak_mib():
    """Return process high-water RSS, including Atlas, the HTTP test client and native mappings."""
    scale = 1048576 if sys.platform == 'darwin' else 1024
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 2)


def measure(client, manifest, quick):
    """Time request plus client decoding. Exclude only the cache counter from result equality."""
    data = manifest.read_bytes()
    points = json.loads(data)
    digest = sha256()
    counts = Counter()
    timings = defaultdict(list)
    elapsed = []
    before = peak_mib()
    for label, group, direction in workload(points, quick):
        body = dict(snapshotId=_SNAPSHOT, points=group, direction=direction, budget=250)
        start = perf_counter_ns()
        response = client.post('/api/projects/demo/trace-value', json=body)
        response.raise_for_status()
        trace = response.json()['trace']
        duration = (perf_counter_ns() - start) / 1e6
        timings[label].append(duration)
        elapsed.append(duration)
        counts[trace['status']] += 1
        trace.pop('parsedFiles')
        digest.update(json.dumps(trace, sort_keys=True, separators=(',', ':')).encode())
    return dict(input=sha256(data).hexdigest(), result=digest.hexdigest(), n=len(elapsed),
                status=counts, baselineMiB=before, peakMiB=peak_mib(), totalMs=round(sum(elapsed), 2),
                coldMs=round(elapsed[0], 3), p50Ms=round(median(elapsed), 3),
                p95Ms=round(sorted(elapsed)[math.ceil(.95 * len(elapsed)) - 1], 3),
                medianMs={key: round(median(values), 3) for key, values in timings.items()})


def main():
    """Use a fresh data directory, leaving the user's registered projects and source tree untouched."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('root', 'snapshot', 'manifest'):
        parser.add_argument(name, type=Path)
    parser.add_argument('--quick', action='store_true')
    args = parser.parse_args()
    with TemporaryDirectory() as temp:
        home = Path(temp).resolve() / 'state'
        prepare(home, args.root, args.snapshot)
        with TestClient(create_app(data_dir=home), base_url='http://127.0.0.1:8765') as client:
            client.get('/api/health').raise_for_status()
            print(json.dumps(measure(client, args.manifest, args.quick)))


if __name__ == '__main__':
    main()
