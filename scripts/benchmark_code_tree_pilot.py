"""Measure Atlas provider extraction in isolated workers on identical input trees.

Run with --provider both for a paired trial, or --provider graphify followed by
--provider code-tree --baseline FIRST_DIRECTORY for repeated candidate trials.
RSS samples include shared pages once per process. The timed region covers only
the adapter call. Source hashing, report generation and ProjectStore are outside.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
INTERVAL = 0.02


def encode(value):
    """Use identical JSON wire encoding when comparing normalized graphs."""
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def raise_walk_error(error):
    """Fail closed when part of an input tree cannot be fingerprinted."""
    raise error


def fingerprint(path):
    """Hash file names and bytes without executing anything in the checkout."""
    result = hashlib.sha256()
    count = size = 0
    for folder, dirs, files in os.walk(path, onerror=raise_walk_error):
        dirs[:] = sorted(d for d in dirs if d != '.git')
        for name in sorted(files):
            file = Path(folder, name)
            if file.is_symlink() or not file.is_file() or name == '.git':
                continue
            result.update(file.relative_to(path).as_posix().encode() + b'\0')
            with file.open('rb') as source:
                digest = hashlib.file_digest(source, 'sha256')
                size += source.tell()
            result.update(digest.digest())
            count += 1
    return dict(sha256=result.hexdigest(), files=count, bytes=size)


def worker(provider, source, work):
    """Isolate provider imports, output and caches in one child process per build."""
    sys.path.insert(0, str(ROOT))
    if provider == 'graphify':
        from tools.graphify_comparison.adapter import build_graph
    else:
        from atlas.code_tree_adapter import build_graph
    output = work / 'build'
    start = time.perf_counter()
    graph = build_graph(source, output)
    elapsed = time.perf_counter() - start
    (work / 'finished').touch()
    meta = graph['metadata']
    raw = meta.get('rawGraphPath')
    raw_bytes = Path(raw).stat().st_size if raw and Path(raw).is_file() else None
    sizes = sum(f.stat().st_size for f in output.rglob('*') if f.is_file())
    record = dict(seconds=round(elapsed, 4), rawGraphBytes=raw_bytes, providerOutputBytes=sizes)
    report, evidence = summarize(graph)
    record.update(report)
    (work / 'metrics.json').write_bytes(encode(record))
    (work / 'evidence.json').write_bytes(encode(evidence))


def extract(provider, source, work):
    """Sample summed resident bytes of worker and descendants up to provider return."""
    import psutil
    command = [sys.executable, '-I', str(Path(__file__).resolve()), '--worker',
               provider, str(source), str(work)]
    peak = samples = misses = 0
    with subprocess.Popen(command, cwd=ROOT) as child:
        process = psutil.Process(child.pid)
        while child.poll() is None and not (work / 'finished').exists():
            try:
                current = process.memory_info().rss
                for item in process.children(recursive=True):
                    current += item.memory_info().rss
                samples += 1
                peak = max(peak, current)
            except (psutil.Error, OSError):
                misses += 1
            time.sleep(INTERVAL)
        if child.wait():
            raise RuntimeError(f'{provider} worker failed')
    metrics = json.loads((work / 'metrics.json').read_bytes())
    metrics.update(sampledPeakTreeRss=peak or None, samples=samples, missedSamples=misses)
    return metrics, json.loads((work / 'evidence.json').read_bytes())


def digest(value):
    """Produce portable audit keys without publishing local path/name pairs."""
    return hashlib.sha256(encode(value)).hexdigest()


def anchor(node):
    """Align source declarations by file, one-based line and terminal name."""
    path, line = node.get('file'), node.get('line')
    if not path or not isinstance(line, int) or line < 1:
        return None
    if node.get('kind') in {'analysis-error', 'external', 'file', 'note'}:
        return None
    label = node.get('label', '')
    if label == path.rsplit('/', 1)[-1]:
        return None
    name = label.split('(', 1)[0].strip().replace('::', '.').rsplit('.', 1)[-1]
    if not name:
        return None
    return path, line, name


def source_keys(graph):
    """Collapse duplicate call sites to directed declaration pairs across providers."""
    identifiers = {n['id'] for n in graph['nodes']}
    if len(identifiers) != len(graph['nodes']):
        raise ValueError('Duplicate node ID')
    located = {}
    for node in graph['nodes']:
        key = anchor(node)
        if key is not None:
            located[node['id']] = key
    calls = set()
    relations = Counter()
    for edge in graph['edges']:
        src, dst = edge['source'], edge['target']
        if src not in identifiers or dst not in identifiers:
            raise ValueError('Dangling graph endpoint')
        relations[edge['relation']] += 1
        if edge['relation'] == 'calls' and src in located and dst in located:
            calls.add((located[src], located[dst]))
    return set(located.values()), calls, relations


# Source-reviewed declaration pairs. A SHA mismatch disables the check for that corpus.
CONTROLS = {
    '482a2dfbfbab2384c837d9e7bd22143122666cd80cec53ef06c232d502e587da': [
        (('common/strings.ts', 412, 'compareIgnoreCase'), ('common/strings.ts', 416, 'compareSubstringIgnoreCase')),
        (('common/strings.ts', 482, 'equals'), ('common/strings.ts', 478, 'equalsIgnoreCase')),
        (('common/strings.ts', 953, 'stripUTF8BOM'), ('common/strings.ts', 949, 'startsWithUTF8BOM')),
        (('common/arrays.ts', 73, 'binarySearch'), ('common/arrays.ts', 92, 'binarySearch2')),
        (('common/arrays.ts', 275, 'delta'), ('common/arrays.ts', 217, 'sortedDiff')),
    ],
    '8c403c82363e090e6a85ec7c44052766827bf98a222e9847f6696d37845aeea2': [
        (('server/server.go', 738, 'New'), ('server/server.go', 756, 'NewServer')),
        (('server/server.go', 743, 'NewServerFromConfig'), ('server/server.go', 756, 'NewServer')),
        (('server/server.go', 743, 'NewServerFromConfig'), ('server/opts.go', 1119, 'ProcessConfigFile')),
        (('server/server.go', 756, 'NewServer'), ('server/opts.go', 6230, 'setBaselineOptions')),
        (('server/server.go', 756, 'NewServer'), ('server/server.go', 1254, 'validateOptions')),
    ],
    '489a9c7a816bab03f98319c643246094f208c6ac754bd5a478b248f30cef1838': [
        (('mmgr/aset.c', 385, 'AllocSetContextCreateInternal'), ('mmgr/mcxt.c', 1153, 'MemoryContextCreate')),
    ],
    'edd66041e7888395da60badf885b6cc9e27635110af93fdac706566ccb8b47f2': [
        (('DbContext.cs', 604, 'SaveChanges'), ('DbContext.cs', 642, 'SaveChanges')),
        (('DbContext.cs', 642, 'SaveChanges'), ('DbContext.cs', 495, 'CheckDisposed')),
        (('DbContext.cs', 642, 'SaveChanges'), ('DbContext.cs', 689, 'TryDetectChanges')),
        (('DbContext.cs', 739, 'SaveChangesAsync'), ('DbContext.cs', 780, 'SaveChangesAsync')),
    ],
    '957e9c9688feb59ecf4753ef1c334a55f414025072727fe2d1be499d7d46bb75': [
        (('utils/Timer.java', 87, 'notExpired'), ('utils/Timer.java', 70, 'isExpired')),
        (('utils/Timer.java', 98, 'updateAndReset'), ('utils/Timer.java', 110, 'reset')),
        (('utils/Timer.java', 210, 'sleep'), ('utils/Timer.java', 166, 'remainingMs')),
        (('utils/Utils.java', 314, 'getNullableSizePrefixedArray'), ('utils/Utils.java', 326, 'getNullableArray')),
    ],
}


def controls(source_hash, evidence):
    """Check a tiny deterministic sample of known directed call pairs, not all sites."""
    expected = CONTROLS.get(source_hash, [])
    calls = set(evidence['calls'])
    return [digest(pair) in calls for pair in expected]


def unique_name_calls(anchors, calls):
    """Ignore line drift only where file/name maps to one declaration in this graph."""
    names = {(path, line, name): (path, name) for path, line, name in anchors}
    counts = Counter(names.values())
    keys = []
    for src, dst in calls:
        if counts[names[src]] == 1 and counts[names[dst]] == 1:
            keys.append(digest((names[src], names[dst])))
    return sorted(keys)


def summarize(graph):
    """Separate compact comparable payload from provider-specific artifacts and logs."""
    anchors, calls, relations = source_keys(graph)
    meta = graph['metadata']
    diagnostics = meta.get('analysisDiagnostics', {})
    hashes = meta.get('sourceFileHashes', {})
    native = meta.get('codeTree', {})
    providers = native.get('providers', {})
    native_errors = sum(p.get('errors', 0) for p in providers.values()) if providers else None
    wire = encode({'nodes': graph['nodes'], 'edges': graph['edges']})
    report = dict(
        provider=meta['provider'], version=meta.get('integration', {}).get('version'),
        normalizedGraphBytes=len(wire), nodes=len(graph['nodes']), edges=len(graph['edges']),
        sourceFiles=len(hashes), anchoredFiles=len({item[0] for item in anchors}),
        anchors=len(anchors), anchoredCallPairs=len(calls), relations=dict(relations),
        status=diagnostics.get('analysisStatus', 'unknown'),
        nativeErrors=native_errors, unresolved=native.get('unresolved'),
        errors=diagnostics.get('errorCount'), failedFiles=diagnostics.get('failedFileCount'),
        omittedEdges=meta.get('omittedEdges'), implicitNodes=meta.get('implicitNodes'),
    )
    evidence = dict(files=sorted(digest(pair) for pair in hashes.items()),
                    anchors=sorted(map(digest, anchors)), calls=sorted(map(digest, calls)),
                    uniqueNameCalls=unique_name_calls(anchors, calls))
    return report, evidence


def agreement(previous, current):
    """Set overlap is cross-provider agreement, not a correctness oracle."""
    result = {}
    for key in ('files', 'anchors', 'calls', 'uniqueNameCalls'):
        left, right = set(previous[key]), set(current[key])
        result[key] = dict(shared=len(left & right), onlyGraphify=len(left - right),
                           onlyCodeTree=len(right - left))
    return result


def run_project(alias, source, args):
    """Keep only aggregate metrics and hashed keys, discarding temporary raw graphs."""
    source = source.resolve(strict=True)
    output = args.output.resolve()
    data = dict(input=fingerprint(source))
    evidence = {}
    if args.baseline:
        path = args.baseline / alias
        previous = json.loads((path / 'report.json').read_bytes())
        if previous['input'] != data['input']:
            raise ValueError(f'Source bytes differ from baseline for {alias}')
        data['graphify'] = previous['graphify']
        evidence['graphify'] = json.loads((path / 'graphify.keys.json').read_bytes())
    target = output / alias
    target.mkdir(mode=0o700, parents=True)
    providers = ('graphify', 'code-tree') if args.provider == 'both' else (args.provider,)
    for provider in providers:
        with tempfile.TemporaryDirectory(prefix='atlas-bench-') as folder:
            data[provider], evidence[provider] = extract(provider, source, Path(folder))
        data[provider]['controls'] = controls(data['input']['sha256'], evidence[provider])
        if data['input'] != fingerprint(source):
            raise ValueError(f'Source changed during analysis of {alias}')
        (target / f'{provider}.keys.json').write_bytes(encode(evidence[provider]))
        print(alias, provider, data[provider]['seconds'], 's', flush=True)
    if len(evidence) == 2:
        data['agreement'] = agreement(evidence['graphify'], evidence['code-tree'])
    (target / 'report.json').write_text(json.dumps(data, indent=2) + '\n')
    return data


def main():
    """Launch independent measurements or compare a candidate with a saved baseline."""
    if sys.argv[1:2] == ['--worker']:
        worker(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', action='append', required=True, metavar='NAME=PATH')
    parser.add_argument('--output', type=Path, required=True, help='Use a fresh directory')
    parser.add_argument('--provider', choices=['graphify', 'code-tree', 'both'], default='both')
    parser.add_argument('--baseline', type=Path, help='Earlier Graphify measurements on the same sources')
    args = parser.parse_args()
    if args.baseline and args.provider != 'code-tree':
        parser.error('--baseline requires --provider code-tree')
    projects = {}
    for raw in args.project:
        name, _, path = raw.partition('=')
        if not re.fullmatch(r'[A-Za-z0-9_-]+', name) or not path or name in projects:
            parser.error('Expected a unique NAME=PATH')
        source = Path(path).resolve(strict=True)
        if not source.is_dir() or args.output.resolve().is_relative_to(source):
            parser.error('Output must be outside all source directories')
        projects[name] = source
    args.output.mkdir(mode=0o700, parents=True)
    results = {}
    for name, source in projects.items():
        results[name] = run_project(name, source, args)
    (args.output / 'summary.json').write_text(json.dumps(results, indent=2) + '\n')


if __name__ == '__main__':
    main()
