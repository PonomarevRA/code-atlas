"""Coordinate the optional C# compiler with the exact offline Graphify source plan."""
from collections import Counter
from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import logging
from pathlib import Path
import sqlite3
import time

from . import early_declarations
from .build_progress import active_progress
from .semantic_process import outside_checkout
from .roslyn_batches import analyze, partition
from .roslyn_cache import ResultCache, cache_keys
from .roslyn_engine import resolve_engine
from .roslyn_facts import graphify_facts
from .roslyn_projects import build_plan

_ACTIVE = ContextVar('roslyn_build', default=None)
_LOG = logging.getLogger(__name__)
_MAX_BYTES = 32 * 1024 * 1024


@contextmanager
def activate(root, output, mods, data_dir, inventory, rules):
    """Bind the host to this build thread only. Keep the early index until publication."""
    enabled = any(item['id'] == 'language-csharp' for item in rules.get('mods', []))
    token = _ACTIVE.set((root, output, mods, data_dir, inventory) if enabled else None)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def active():
    """Standalone parity builds without a store keep their original provider contract."""
    return _ACTIVE.get() is not None


def _declarations(db, hashes):
    """Stream job-local names, coordinates and target contexts without exposing graph IDs."""
    for path, blob in db.execute('SELECT file,payload FROM facts'):
        for node in json.loads(blob)['nodes']:
            details = node['metadata']['roslyn']
            for scope in details['contexts']:
                yield {'file': path, 'sourceHash': hashes[path], 'kind': node['kind'],
                       'label': node['label'], 'line': int(node['source_location'][1:]),
                       'signature': details.get('signature'), 'qualifiedName': details.get('qualifiedName'),
                       **scope}


def _extract(directory, records, deadline):
    """Produce provider input from hash-bound compiler output, retaining per-file fallback."""
    root, output, mods, data_dir, inventory = _ACTIVE.get()
    command, engine = resolve_engine(mods, data_dir, inventory)
    if command and not all(outside_checkout(command[i], root) for i in (0, 1, 3)):
        command, engine = [], 'checkout-engine-blocked'
    if not command:
        return [], {'status': 'fallback', 'reason': engine, 'fallbackFiles': len(records)}
    started = time.monotonic()
    hashes = {item['file']: item['sha256'] for item in records}
    sizes = {item['file']: item['bytes'] for item in records}
    plan = build_plan(root, list(hashes))
    groups, syntax = partition(plan, sizes)
    keys = cache_keys(plan, hashes, engine, syntax)
    issues = Counter()
    for scopes in plan.values():
        for scope in scopes:
            issues.update(scope['limitations'])
    accepted = []
    report = {'engine': 'roslyn', 'fingerprint': engine, 'status': 'active', 'cacheHits': 0,
              'batches': 0, 'submittedFiles': 0, 'selectedFiles': len(records),
              'projectCount': len(set(groups) - {''}), 'syntaxOnlyFiles': 0,
              'contextLimitations': dict(issues), 'declarations': 0, 'boundCalls': 0}

    def check_deadline():
        """Stop the compiler stage at the same absolute deadline as its waiting resolver."""
        if time.monotonic() >= deadline:
            raise TimeoutError('Roslyn build deadline reached')

    def save(path, results, hit):
        """Accept only whole files with all variants. Never splice partial trees into Graphify."""
        check_deadline()
        facts = graphify_facts(root, path, list(zip(plan[path], results, strict=True)))
        payload = json.dumps(facts, ensure_ascii=False, separators=(',', ':')).encode()
        if len(payload) > _MAX_BYTES:
            report['oversizedFiles'] = report.get('oversizedFiles', 0) + 1
            return False
        db.execute('INSERT INTO facts VALUES (?,?)', (path, payload))
        accepted.append(path)
        progress = active_progress()
        if progress is not None and len(accepted) % 32 == 0:
            progress.record_index('roslyn', len(accepted), len(records))
        report['cacheHits'] += int(hit)
        report['syntaxOnlyFiles'] += int(plan[path][0]['project'] in syntax)
        report['declarations'] += len(facts['nodes']) - 1
        report['boundCalls'] += sum(e['relation'] == 'calls' for e in facts['edges'])
        return True

    with closing(sqlite3.connect(directory / 'facts.sqlite')) as db, ResultCache(output) as cache:
        db.execute('PRAGMA journal_mode=OFF')
        db.execute('CREATE TABLE facts(file TEXT PRIMARY KEY, payload BLOB)')
        analyze(command, root, groups, syntax, plan, hashes, keys, cache, save, report, check_deadline)
        db.commit()
        if resolve_engine(mods, data_dir, inventory) != (command, engine):
            raise ValueError('Roslyn engine changed during capture')
        report['earlySearch'] = bool(accepted) and early_declarations.publish(output, _declarations(db, hashes))
    report['roslynFiles'] = len(accepted)
    report['fallbackFiles'] = len(records) - len(accepted)
    report['seconds'] = round(time.monotonic() - started, 3)
    if report['fallbackFiles']:
        report['status'] = 'mixed' if accepted else 'fallback'
    return accepted, report


def respond(directory: Path, deadline: float):
    """Answer a private worker request atomically. Optional engine failures leave the provider usable."""
    request = directory / 'request.json'
    if request.is_symlink() or request.stat().st_size > _MAX_BYTES:
        raise ValueError('Invalid compiler request')
    records = json.loads(request.read_bytes())
    for item in records:
        name = Path(item['file'])
        if name.is_absolute() or '..' in name.parts or name.suffix.lower() != '.cs':
            raise ValueError('Invalid compiler source path')
    progress = active_progress()
    if progress is not None and records:
        progress.record_index('roslyn', 0, len(records))
    try:
        selected, report = _extract(directory, records, deadline)
    except TimeoutError:
        raise
    except (OSError, ValueError, RuntimeError, sqlite3.Error, KeyError, TypeError, RecursionError) as error:
        _LOG.warning('Roslyn unavailable during extraction (%s)', type(error).__name__)
        selected = []
        report = {'status': 'fallback', 'reason': type(error).__name__, 'fallbackFiles': len(records)}
    if progress is not None and records:
        status = 'ready' if len(selected) == len(records) else 'partial'
        if not report.get('earlySearch'):
            status = 'unavailable'
        progress.record_index('roslyn', len(selected), len(records), status)
    path = directory / 'response.tmp'
    path.write_text(json.dumps({'files': selected, 'report': report}, ensure_ascii=False), encoding='utf-8')
    path.replace(directory / 'response.json')
