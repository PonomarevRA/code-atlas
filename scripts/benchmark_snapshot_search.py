"""Measure distinct compact searches on an isolated copy of one snapshot.

Run with --snapshot PATH/atlas-graph.json --query A --query B ... .
Use identical inputs and a fresh process for each --code-root. Compare the
fingerprints before comparing latency. No source, query or result text is printed.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import time

from benchmark_cold_graph import stage


def peak_mib():
    """Report process high-water RSS including imports and staging on macOS and Linux."""
    if sys.platform not in ('darwin', 'linux'):
        return None
    import resource
    scale = 2 ** 20 if sys.platform == 'darwin' else 1024
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 1)


def wave(pool, state, project, revision, queries, limit):
    """Start all queries together and verify snapshot identity and nonempty ranked hits."""
    barrier = Barrier(len(queries))

    def search(query):
        """Measure the store call alone, excluding response encoding and tokenization."""
        barrier.wait(timeout=15)
        started = time.perf_counter()
        page = state.search_project_nodes(project, revision, query, limit, [], True)
        elapsed = time.perf_counter() - started
        if page.get('snapshotId') != revision or not page.get('nodes'):
            raise RuntimeError('Empty result or wrong snapshot')
        return elapsed, page

    cpu = time.process_time()
    start = time.perf_counter()
    results = list(pool.map(search, queries))
    wall_ms = round(1000 * (time.perf_counter() - start), 1)
    cpu_ms = round(1000 * (time.process_time() - cpu), 1)
    times = sorted(round(seconds * 1000, 1) for seconds, _ in results)
    stats = dict(wallMs=wall_ms, cpuMs=cpu_ms, peakMiB=peak_mib(), parallel=len(queries),
                 p95Ms=times[ceil(.95 * len(times)) - 1], samplesMs=times)
    return stats, [page for _, page in results]


def measure(state, snapshot, queries):
    """Validate repeatability and that the small page preserves every leading candidate."""
    project = snapshot.parent.parent.name
    revision = snapshot.parent.name
    state.projects[project] = dict(id=project, status='completed', name='benchmark',
                                   path=str(snapshot.parent), _graph=str(snapshot))
    with ThreadPoolExecutor(len(queries)) as pool:
        cold, full = wave(pool, state, project, revision, queries, 120)
        warm, repeat = wave(pool, state, project, revision, queries, 120)
        if full != repeat:
            raise RuntimeError('Results changed between waves')
        _, short = wave(pool, state, project, revision, queries, 5)
    for page, first in zip(full, short, strict=True):
        expected = dict(page, nodes=page['nodes'][:5], truncated=page['total'] > 5)
        if first != expected:
            raise RuntimeError('First page changed ranking, coverage or totals')
    report = dict(cold=cold, warm=warm, snapshotId=revision)
    for name, pages in [('full', full), ('first', short)]:
        encoded = json.dumps(pages, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        report[name] = dict(bytes=len(encoded), digest=sha256(encoded).hexdigest())
    return report


def main():
    """Stage trusted Atlas data only, keeping all runtime writes in a temporary directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', type=Path, required=True)
    parser.add_argument('--query', action='append', required=True)
    parser.add_argument('--code-root', type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    if args.snapshot.name != 'atlas-graph.json' or not args.snapshot.is_file():
        parser.error('Expected an existing atlas-graph.json')
    terms = {q.strip().casefold() for q in args.query}
    if '' in terms or len(terms) != len(args.query) or len(terms) > 16:
        parser.error('Use 1–16 distinct nonempty queries')
    sys.path.insert(0, str(args.code_root.resolve()))
    from atlas.store import ProjectStore

    with tempfile.TemporaryDirectory(prefix='atlas-search-') as name:
        root = Path(name)
        snapshot = stage(args.snapshot.resolve(), root)
        state = ProjectStore(root)
        try:
            print(json.dumps(measure(state, snapshot, args.query)))
        finally:
            state.close()


if __name__ == '__main__':
    main()
