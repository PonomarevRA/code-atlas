#!/usr/bin/env python3
"""Fixed-corpus local allocation campaign; no live Atlas data or analyzed-code execution.

Each case runs in a fresh process. Latency samples have tracing disabled; a separate
single request measures traced Python memory. Concurrent requests own separate
hosts/results. RSS is process memory, not tracemalloc or an allocation total.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import resource
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc

CASES = ('organization', 'javascript', 'python', 'disassembly', 'disassembly_unicode')


def canonical(value):
    """Exclude only read timestamps; preserve every source/model semantic field."""
    if isinstance(value, dict):
        return {key: canonical(item) for key, item in value.items() if key != 'sourceReadAt'}
    if isinstance(value, list):
        return [canonical(item) for item in value]
    return value


def digest(value):
    """Compare complete canonical result content outside the timed region."""
    encoded = json.dumps(canonical(value), sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def source_manifest(root):
    """Hash production inputs before/after a phase without publishing creator-local paths."""
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted((root / 'atlas').rglob('*.py'))}


def percentile(values, rank):
    """Use nearest-rank statistics, retaining raw samples for independent checks."""
    return sorted(values)[max(0, math.ceil(len(values) * rank) - 1)]


def corpus(case, folder):
    """Construct deterministic bounded inputs once, before measuring any request."""
    if case == 'organization':
        import networkx as nx
        from atlas.organization_advisory import folder_reviews
        graph = nx.DiGraph()
        folders = {}
        for section in range(8):
            names = [f'feature{section}/unit{i:03d}.py' for i in range(64)]
            graph.add_nodes_from(names)
            folders.update(dict.fromkeys(names, f'feature{section}'))
            for group in range(8):
                for i in range(group * 8, group * 8 + 7):
                    graph.add_edge(names[i], names[i + 1])
                graph.add_edge(names[group * 8 + 7], names[group * 8])
                graph.add_edge(names[group * 8], f'feature{(section + 1) % 8}/unit063.py')
        encoded = json.dumps({'nodes': sorted(graph), 'edges': sorted(graph.edges)}, sort_keys=True)
        return lambda: folder_reviews(graph, folders, complete=True), {'files': 512, 'folders': 8, 'edges': len(graph.edges)}, encoded.encode()
    if case in ('javascript', 'python'):
        from atlas.execution_path_source import SourceAnalysis
        declarations, lines = [], []
        for number in range(200):
            line = len(lines) + 1
            if case == 'javascript':
                lines.extend([f'/** Work item {number}. */', f'function fn_{number}(value = {number}) {{',
                              '  const next = normalize(value);', '  if (next > 0) return publish(next);',
                              '  return reject(value);', '}'])
                line += 1
            else:
                lines.extend([f'def fn_{number}(value={number}):', f'    """Work item {number}."""',
                              '    next_value = normalize(value)', '    if next_value > 0:',
                              '        return publish(next_value)', '    return reject(value)', ''])
            declarations.append({'id': f'raw:fn_{number}', 'label': f'fn_{number}', 'line': line,
                                 'kind': 'function', 'file': 'work.js' if case == 'javascript' else 'work.py'})
        text = '\n'.join(lines) + '\n'
        (folder / declarations[0]['file']).write_text(text, encoding='utf-8')
        def request():
            """One independent request reuses only its own host cache across 200 declarations."""
            host = SourceAnalysis(folder, 'allocation-fixed-corpus', 2, 1024 * 1024, 160)
            result = [host.describe(node) for node in declarations]
            if any(item.get('sourceStatus') != 'parsed' for item in result):
                raise AssertionError('Corpus must be parsed at every exact declaration')
            return result
        return request, {'declarations': 200, 'sourceBytes': len(text.encode()), 'hostReuse': 'within-request'}, text.encode()
    from atlas.documents.provider_disassembly import DisassemblyProvider
    lines = ['allocation-fixture: file format elf64-x86-64', '', 'Disassembly of section .text:', '']
    for number in range(1000):
        address = 0x400000 + number * 0x20
        symbol = f'fn_{number}' + ('_λ' if case == 'disassembly_unicode' else '')
        lines.append(f'{address:016x} <{symbol}>:')
        for offset in range(9):
            lines.append(f'  {address + offset:x}: 90 nop')
        lines.append(f'  {address + 9:x}: c3 retq')
    raw = ('\n'.join(lines) + '\n').encode()
    path = folder / 'listing.objdump'; path.write_bytes(raw)
    return lambda: DisassemblyProvider().parse(path, {'maxNodes': 100000}, {'logicalPath': 'listing.objdump'}), {'functions': 1000, 'instructions': 10000, 'sourceBytes': len(raw)}, raw


def measure(case, repeats, batches):
    """Measure errors, exact output parity, latency and separately traced memory for one case."""
    import psutil
    with tempfile.TemporaryDirectory(prefix='atlas-allocation-corpus-') as scratch:
        request, shape, raw = corpus(case, Path(scratch))
        source_hash = hashlib.sha256(raw).hexdigest()
        warm = request(); expected = digest(warm); del warm
        samples = []
        for _ in range(repeats):
            started = time.perf_counter_ns(); result = request()
            samples.append((time.perf_counter_ns() - started) / 1e6)
            if digest(result) != expected:
                raise AssertionError('Sequential output digest mismatch')
            del result
        concurrent = []
        errors = []
        for _ in range(batches):
            barrier = threading.Barrier(8)
            def invoke():
                """Simultaneously release eight requests; include GIL/queue effects in latency."""
                barrier.wait(timeout=30)
                started = time.perf_counter_ns(); result = request()
                elapsed = (time.perf_counter_ns() - started) / 1e6
                return elapsed, result
            with ThreadPoolExecutor(max_workers=8) as executor:
                futures = [executor.submit(invoke) for _ in range(8)]
                completed = []
                for future in futures:
                    try:
                        completed.append(future.result(timeout=180))
                    except Exception as error:
                        errors.append(type(error).__name__ + ': ' + str(error))
            # Verify only after all timed calls finish, avoiding verifier CPU in peers' latency.
            for elapsed, result in completed:
                concurrent.append(elapsed)
                if digest(result) != expected:
                    errors.append('parallel-digest-mismatch')
            del completed, futures
            result = None
        gc.collect()
        process = psutil.Process()
        rss_before = process.memory_info().rss
        tracemalloc.start()
        result = request()
        traced_current, traced_peak = tracemalloc.get_traced_memory()
        snapshot = tracemalloc.take_snapshot()
        retained_blocks = sum(stat.count for stat in snapshot.statistics('filename'))
        rss_retained = process.memory_info().rss
        del result, snapshot
        gc.collect()
        traced_after_release, _ = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        rss_after_release = process.memory_info().rss
        maximum = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return {'case': case, 'shape': shape, 'corpusSha256': source_hash, 'outputSha256': expected,
                'serial': {'requests': repeats, 'p50Ms': percentile(samples, .5), 'p95Ms': percentile(samples, .95), 'samplesMs': samples},
                'parallel8': {'requests': batches * 8, 'completed': len(concurrent), 'errors': errors,
                              'p50Ms': percentile(concurrent, .5) if concurrent else None,
                              'p95Ms': percentile(concurrent, .95) if concurrent else None, 'samplesMs': concurrent},
                'memory': {'tracedCurrentBytes': traced_current, 'tracedPeakBytes': traced_peak,
                           'retainedTracedBlocks': retained_blocks, 'tracedAfterReleaseBytes': traced_after_release,
                           'rssBeforeTraceBytes': rss_before, 'rssWithResultAndTraceBytes': rss_retained,
                           'rssAfterReleaseBytes': rss_after_release,
                           'processHighWaterRssBytes': maximum if sys.platform == 'darwin' else maximum * 1024,
                           'scope': 'one request; Python tracing excludes native parser allocations; RSS includes tracing overhead and prior samples'}}


def main():
    """Launch each workload in an isolated interpreter with the selected production source root."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--label', required=True)
    parser.add_argument('--case', choices=(*CASES, 'all'), default='all')
    parser.add_argument('--repeats', type=int, default=30)
    parser.add_argument('--parallel-batches', type=int, default=4)
    parser.add_argument('--worker', action='store_true')
    args = parser.parse_args()
    if args.repeats < 1 or args.parallel_batches < 1:
        parser.error('positive request counts required')
    source = args.source_root.resolve()
    sys.path.insert(0, str(source))
    if args.worker:
        result = measure(args.case, args.repeats, args.parallel_batches)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2) + '\n')
        return
    before = source_manifest(source)
    results = []
    args.output.parent.mkdir(parents=True, exist_ok=True)
    cases = CASES if args.case == 'all' else (args.case,)
    for case in cases:
        part = args.output.with_name(args.output.stem + '-' + case + '.json')
        command = [sys.executable, str(Path(__file__).resolve()), '--source-root', str(source), '--output', str(part),
                   '--label', args.label, '--case', case, '--repeats', str(args.repeats),
                   '--parallel-batches', str(args.parallel_batches), '--worker']
        subprocess.run(command, check=True, timeout=900)
        results.append(json.loads(part.read_text()))
        print(case, 'complete', flush=True)
    after = source_manifest(source)
    if before != after:
        raise RuntimeError('Production source changed during measurement; discard phase')
    args.output.with_name(args.output.stem + '-source-manifest.json').write_text(json.dumps(before, indent=2) + '\n')
    result = {'sourceManifestSha256': digest(before), 'sourceFileCount': len(before),
              'protocol': 'atlas-allocation-cycles-v1', 'label': args.label,
              'python': sys.version, 'platform': platform.platform(), 'logicalCpuCount': os.cpu_count(),
              'sourceRoot': source.relative_to(Path(__file__).resolve().parents[2]).as_posix()
                            if source.is_relative_to(Path(__file__).resolve().parents[2]) else 'external-source-root',
              'tracingDuringLatency': False, 'cases': results}
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print('wrote', args.output, flush=True)


if __name__ == '__main__':
    main()
