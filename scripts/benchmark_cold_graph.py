#!/usr/bin/env python3
"""Replay pinned checkout requests on private copies, never the active Atlas service.

Run with --snapshot PATH/atlas-graph.json --source CHECKOUT --node ID to test
description. Add --query Catalog for compact search or --position FILE LINE to
verify incoming dependencies. Use --prime to time a single call before the waves.
By default the first eight requests start with a cold process cache. OS pages
may be warm. The harness excludes setup, MCP, Gateway and map builds.
A nonzero exit means at least one deadline, identity or resource check failed.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
from math import ceil
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import psutil

SESSION = 'f' * 32


def options():
    """Take a snapshot and the corresponding checkout; never load source as a Python module."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--node', required=True, help='Expected node ID even for search.')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--query', help='Compact search instead of description.')
    action.add_argument('--position', nargs=2, metavar=('FILE', 'LINE'),
                        help='Incoming dependencies at a source line instead of description.')
    parser.add_argument('--compact-position', action='store_true', help='Request compact dependency evidence.')
    parser.add_argument('--prime', action='store_true', help='Measure a single first request before waves.')
    parser.add_argument('--parallel', type=int, default=8)
    parser.add_argument('--waves', type=int, default=4)
    parser.add_argument('--rss-mib', type=int, default=2048)
    parser.add_argument('--deadline', type=float, default=30, help='Seconds per verified response.')
    parser.add_argument('--timeout', type=float, default=120, help='Overall worker time limit in seconds.')
    parser.add_argument('--code-root', type=Path, default=Path(__file__).resolve().parents[1],
                        help='Trusted Atlas checkout for before/after comparisons.')
    parser.add_argument('--worker', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not (1 <= args.parallel <= 32 and 1 <= args.waves <= 100 and args.rss_mib > 0
            and 0 < args.deadline <= args.timeout <= 3600):
        parser.error('Invalid load or limits')
    if not args.source.is_dir() or args.snapshot.name != 'atlas-graph.json' or not args.snapshot.is_file():
        parser.error('Expected an atlas-graph.json and a source directory')
    if args.compact_position and not args.position:
        parser.error('--compact-position requires --position')
    if args.position and (not args.position[1].isdecimal() or int(args.position[1]) < 1):
        parser.error('Expected a positive line number')
    return args


def operation(args):
    """Use the published route name for the selected probe."""
    if args.position:
        return 'position-dependencies'
    return 'search' if args.query else 'describe'


def copy_objects(snapshot, target):
    """Stage only the current manifest's checked objects, excluding prior revisions."""
    from atlas.snapshot_objects import _manifest, _read_document, _references, object_root, MAX_MANIFEST_BYTES
    from atlas.snapshot_object_store import checked_object_path

    with snapshot.open('rb') as stream:
        if b'"_snapshotManifest"' not in stream.read(80):
            return
    if snapshot.stat().st_size > MAX_MANIFEST_BYTES:
        raise ValueError('Snapshot manifest exceeds limit')
    manifest = _manifest(_read_document(snapshot))
    root = object_root(snapshot)
    for ref in _references(manifest):
        src = checked_object_path(root, ref['hash'])
        dst = checked_object_path(target, ref['hash'], create=True)
        if not dst.exists():
            shutil.copy2(src, dst)


def stage(snapshot, temp):
    """Keep immutable object layout and existing sidecars, isolating all cache writes."""
    project = snapshot.parent.parent
    target = temp / 'maps' / 'projects' / project.name
    revision = target / snapshot.parent.name
    revision.mkdir(parents=True)
    for file in snapshot.parent.iterdir():
        if file.is_file() and not file.is_symlink() and file.suffix in ('.json', '.sqlite'):
            shutil.copy2(file, revision / file.name)
    copy_objects(snapshot, target / '_objects')
    return revision / snapshot.name


def request(client, args, barrier):
    """Count only replies for this exact revision, owner and requested symbol."""
    snapshot_id = args.snapshot.parent.name
    payload = dict(snapshotId=snapshot_id)
    if args.query:
        payload.update(query=args.query, compact=True, limit=10)
    elif args.position:
        payload.update(file=args.position[0], line=int(args.position[1]), direction='incoming', depth=2)
        if args.compact_position:
            payload.update(view='compact')
    else:
        payload.update(nodeId=args.node)
    action = operation(args)
    barrier.wait(timeout=10)
    start = time.perf_counter()
    try:
        response = client.post(f'/api/checkout-sessions/{SESSION}/{action}', json=payload)
        result = response.json()
        valid = (response.status_code == 200 and result.get('snapshotId') == snapshot_id
                 and result.get('checkoutSessionId') == SESSION)
        status = f'unverified-{response.status_code}'
        if valid and args.query:
            if any(row['id'] == args.node for row in result['nodes']):
                status = 'verified'
        elif valid and args.position:
            if (result.get('status') == 'resolved' and result.get('anchorId') == args.node
                    and result.get('view', 'full') == position_view(args)):
                status = 'verified'
            elif result.get('status') in ('unknown', 'not-found', 'ambiguous'):
                status = result['status']
        elif valid and result.get('nodeId') == args.node and result.get('sourceStatus') == 'parsed':
            status = 'verified'
    except Exception as error:
        status = type(error).__name__
        if isinstance(getattr(error, 'status', None), int):
            status += f'-{error.status}'
    elapsed = time.perf_counter() - start
    if status == 'verified' and elapsed > args.deadline:
        status = 'late'
    return status, round(elapsed * 1000, 2)


def position_view(args):
    """Distinguish detailed evidence from compact dependency checks in saved reports."""
    if args.position:
        return 'compact' if args.compact_position else 'full'
    return None


def worker(args):
    """Mount only checkout routes with a fixed lease on the staged ProjectStore."""
    sys.path.insert(0, str(args.code_root.resolve()))
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from atlas.checkout_maps_api import register_checkout_routes
    from atlas.store import ProjectStore
    from atlas.position_context_api import register_position_context_routes

    project = args.snapshot.parent.parent.name
    store = ProjectStore(args.worker)
    store.projects[project] = dict(id=project, name='fixture', path=str(args.source.resolve()),
                                   status='completed', _graph=str(args.snapshot))
    entry = SimpleNamespace(project_id=project, store=store)
    app = FastAPI()
    sessions = SimpleNamespace(access=lambda _: nullcontext(entry))
    register_checkout_routes(app, sessions)
    register_position_context_routes(app, store, sessions)
    try:
        with TestClient(app) as client, ThreadPoolExecutor(args.parallel) as pool:
            measurements = [args.parallel] * args.waves
            if args.prime:
                measurements.insert(0, 1)
            for width in measurements:
                barrier = threading.Barrier(width)
                start = time.process_time()
                calls = [pool.submit(request, client, args, barrier) for _ in range(width)]
                results = [call.result() for call in calls]
                print(json.dumps(dict(samples=results, cpuMs=round(1000 * (time.process_time() - start), 1))),
                      flush=True)
    finally:
        store.close()


def summarize(samples, planned):
    """Do not hide late or rejected requests behind a successful-only percentile."""
    valid = sorted(value for status, value in samples if status == 'verified')
    errors = {}
    for status, _ in samples:
        if status != 'verified':
            errors[status] = errors.get(status, 0) + 1
    stats = dict(planned=planned, verified=len(valid), missing=planned - len(samples), errors=errors)
    if valid:
        stats.update(p50Ms=valid[ceil(.50 * len(valid)) - 1], p95Ms=valid[ceil(.95 * len(valid)) - 1])
    return stats


def monitor(command, output, args):
    """Sample worker RSS every 25ms and stop only this subprocess if its budget expires."""
    peak, failure = 0, None
    start = time.monotonic()
    with output.open('w') as stream, subprocess.Popen(command, stdout=stream) as child:
        try:
            process = psutil.Process(child.pid)
            while child.poll() is None:
                try:
                    peak = max(peak, process.memory_info().rss)
                except psutil.NoSuchProcess:
                    continue
                if peak > args.rss_mib * 2**20:
                    failure = 'rss-limit'
                elif time.monotonic() - start > args.timeout:
                    failure = 'timeout'
                if failure:
                    break
                time.sleep(.025)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
    return peak, failure or child.returncode or None


def benchmark(args):
    """Measure an isolated checkout and report incomplete waves explicitly."""
    sys.path.insert(0, str(args.code_root.resolve()))
    with tempfile.TemporaryDirectory(prefix='atlas-cold-') as name:
        temp = Path(name)
        file = stage(args.snapshot.resolve(), temp)
        output = temp / 'waves.jsonl'
        command = [sys.executable, '-I', '-B', str(Path(__file__).resolve()), *sys.argv[1:],
                   '--worker', str(temp), '--snapshot', str(file)]
        peak, failure = monitor(command, output, args)
        waves = [json.loads(row) for row in output.read_text().splitlines() if row.endswith('}')]
    prime = waves.pop(0)['samples'][0] if args.prime and waves else None
    samples = [sample for wave in waves for sample in wave['samples']]
    stats = summarize(samples, args.parallel * args.waves)
    print(json.dumps(dict(snapshotId=args.snapshot.parent.name, operation=operation(args), positionView=position_view(args),
                          prime=prime, failure=failure, peakMiB=round(peak / 2**20, 1),
                          parallel=args.parallel, deadlineSec=args.deadline, stats=stats, waves=waves)))
    return int(bool(failure or stats['verified'] != stats['planned']
                    or (args.prime and (not prime or prime[0] != 'verified'))))


if __name__ == '__main__':
    args = options()
    if args.worker:
        worker(args)
    else:
        raise SystemExit(benchmark(args))
