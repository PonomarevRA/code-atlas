"""Profile build_graph on fixed source sets and verify the complete ordered result."""
import argparse
import hashlib
from itertools import chain
import json
from pathlib import Path
import resource
import sys
from tempfile import TemporaryDirectory
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from atlas import code_tree_adapter as adapter


def fingerprint(graph):
    """Omit only the publication path and transport counters that differ on a cold build."""
    meta = graph['metadata'].copy()
    meta.pop('rawGraphPath')
    meta['integration'] = {k: v for k, v in meta['integration'].items()
                           if k not in ('mode', 'transfer', 'sourceScan')}
    digest = hashlib.sha256()
    for part in chain((meta,), graph['nodes'], graph['edges']):
        digest.update(json.dumps(part, sort_keys=True, separators=(',', ':')).encode())
        digest.update(b'\n')
    return digest.hexdigest()


def measure(root, inventory, output, cache, rounds):
    """Time each complete adapter call separately from the correctness oracle."""
    previous = None
    reference = None
    reads = 0
    original = adapter.read_graph

    def counted(*args, **kwargs):
        """Observe native reads without changing returned rows."""
        nonlocal reads
        reads += 1
        return original(*args, **kwargs)

    adapter.read_graph = counted
    try:
        for index in range(rounds + 1):
            if not sys.stdin.readline():
                break
            cpu = time.process_time()
            start = time.perf_counter()
            graph = adapter.build_graph(root, output / str(index), inventory=inventory,
                                        previous_raw=previous, read_cache=cache)
            elapsed = time.perf_counter() - start
            cpu = time.process_time() - cpu
            previous = graph['metadata']['rawGraphPath']
            state = fingerprint(graph)
            if reference is not None and state != reference:
                raise RuntimeError('Ordered result changed from the cold build')
            reference = state
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            print(json.dumps(dict(round=index, mode='cache' if cache else 'native',
                                  files=len(inventory['files']), digest=state, reads=reads,
                                  put=graph['metadata']['integration']['transfer']['put'],
                                  ms=round(elapsed * 1000, 3), cpu=round(cpu * 1000, 3),
                                  rssMiB=round(rss / (1048576 if sys.platform == 'darwin' else 1024), 2),
                                  retained=cache.retained_bytes if cache else 0)), flush=True)
            del graph
    finally:
        adapter.read_graph = original


def trial(args):
    """Alternate two isolated processes and preserve their individual resource peaks."""
    from contextlib import ExitStack
    import subprocess
    with ExitStack() as stack:
        workers = []
        for mode in ('native', 'cache'):
            command = [sys.executable, '-B', __file__, str(args.source), '--worker', mode,
                       '--pattern', args.pattern, '--rounds', str(args.rounds)]
            workers.append(stack.enter_context(subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)))
        for index in range(args.rounds + 1):
            observations = []
            for worker in workers[::(-1 if bool(index % 2) != args.reverse else 1)]:
                print(index, file=worker.stdin, flush=True)
                row = json.loads(worker.stdout.readline())
                print(json.dumps(row), flush=True)
                observations.append(row)
            if observations[0]['digest'] != observations[1]['digest']:
                raise RuntimeError('Cache and native results differ')


def main():
    """Run a paired experiment on an explicit, trusted local source directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--pattern', default='**/*')
    parser.add_argument('--rounds', type=int, default=30)
    parser.add_argument('--reverse', action='store_true')
    parser.add_argument('--worker', choices=('native', 'cache'))
    args = parser.parse_args()
    if not args.worker:
        return trial(args)
    root = args.source.resolve(strict=True)
    files = sorted(file.relative_to(root).as_posix() for file in root.glob(args.pattern) if file.is_file())
    cache = adapter.GraphReadCache() if args.worker == 'cache' else None
    with TemporaryDirectory() as folder:
        measure(root, dict(files=files, truncated=False), Path(folder), cache, args.rounds)


if __name__ == '__main__':
    main()
