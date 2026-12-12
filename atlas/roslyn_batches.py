"""Plan bounded compiler calls without binding unrelated projects together."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from .roslyn_engine import invoke
from .semantic_process import SemanticProcessError
from .source_viewer import SourceError, _read_regular_file

MAX_TEXT = 2 * 1024 * 1024
MAX_INPUT = 4 * 1024 * 1024 - 1024
MAX_FILES = 256


def partition(plan, sizes):
    """Keep small projects together. Shared sources and large cohorts use syntax plus global linking."""
    counts, totals = Counter(), Counter()
    syntax = {''}
    groups = defaultdict(list)
    for path, scopes in plan.items():
        owners = {scope['project'] for scope in scopes}
        if len(owners) != 1:
            syntax.update(owners)
        for scope in scopes:
            project = scope['project']
            counts[project] += 1
            totals[project] += sizes[path] + 512
            if counts[project] > MAX_FILES or totals[project] > MAX_TEXT:
                syntax.add(project)
        groups[scopes[0]['project']].append(path)
    return groups, syntax


def _units(root, paths, plan, hashes, bind):
    """Decode each source once. Equivalent syntax variants can share one compiler tree."""
    requests, indexes = [], {}
    for path in paths:
        raw = _read_regular_file(root, Path(path), MAX_TEXT)
        if sha256(raw).hexdigest() != hashes[path]:
            raise SourceError('C# source changed during planning')
        text = raw.decode('utf-8-sig')
        unique = {}
        indexes[path] = []
        for scope in plan[path]:
            cohort = scope['fingerprint'] if bind else (scope['languageVersion'], tuple(scope['defines']))
            if cohort not in unique:
                unique[cohort] = len(requests)
                requests.append({'path': path, 'text': text, 'cohort': scope['fingerprint'],
                                 'languageVersion': scope['languageVersion'], 'defines': scope['defines']})
            indexes[path].append(unique[cohort])
    return requests, indexes


def _pending(root, groups, syntax, plan, hashes, keys, cache, save, rejected):
    """Reuse complete cohorts, reparsing all peers if only some bound results survived eviction."""
    for project, members in groups.items():
        bind = project not in syntax
        units = [members] if bind else ([path] for path in members)
        for paths in units:
            hits = {}
            for path in paths:
                results = cache.get(keys[path])
                if not results or len(results) != len(plan[path]) or results[0]['path'] != path:
                    break
                hits[path] = results
            if len(hits) == len(paths):
                for path, results in hits.items():
                    if all(row['ok'] for row in results):
                        save(path, results, True)
                    else:
                        # A source with no declarations still needs the ordinary provider.
                        rejected['no-declarations'] += 1
                continue
            try:
                requests, indexes = _units(root, paths, plan, hashes, bind)
            except (SourceError, UnicodeError, OSError):
                rejected['unreadable-source'] += len(paths)
                continue
            size = len(json.dumps(requests, ensure_ascii=False, separators=(',', ':')).encode())
            if size > MAX_INPUT or len(requests) > MAX_FILES:
                rejected['request-budget'] += len(paths)
                continue
            yield bind, requests, indexes, size


def _batches(units):
    """Amortize process startup across cohorts without splitting a binding unit."""
    batches = {}
    for bind, requests, indexes, size in units:
        files, positions, total = batches.get(bind, ([], {}, 0))
        if total + size > MAX_INPUT or len(files) + len(requests) > MAX_FILES:
            yield bind, files, positions
            files, positions, total = [], {}, 0
        for path, locations in indexes.items():
            positions[path] = [len(files) + index for index in locations]
        files.extend(requests)
        batches[bind] = files, positions, total + size
    for bind, (files, positions, _) in batches.items():
        yield bind, files, positions


def analyze(command, root, groups, syntax, plan, hashes, keys, cache, save, report, check_deadline):
    """Send only misses to Roslyn. Isolate bad source results and stop retrying a broken engine."""
    rejected = Counter()
    units = _pending(root, groups, syntax, plan, hashes, keys, cache, save, rejected)
    errors = 0
    for bind, files, positions in _batches(units):
        check_deadline()
        report['batches'] += 1
        report['submittedFiles'] += len(positions)
        try:
            rows = invoke(command, files, bind)
        except (ValueError, SemanticProcessError, OSError) as exc:
            errors += 1
            rejected[getattr(exc, 'reason', 'worker-failed')] += len(positions)
            if errors >= 3:
                report['interrupted'] = True
                break
            continue
        errors = 0
        for path, locations in positions.items():
            results = [rows[index] for index in locations]
            bad = next((r for r in results if not r['ok'] or not r['nodes']), None)
            if bad is not None:
                rejected[bad['reason'] or 'empty-syntax'] += 1
                if bad['reason'] == 'no-declarations':
                    cache.put(keys[path], results)
                continue
            if save(path, results, False):
                cache.put(keys[path], results)
    report['fallbackReasons'] = dict(rejected)
