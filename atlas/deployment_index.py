"""Shared, bounded deployment facts; cached results never retain raw config documents."""
from collections import OrderedDict
from concurrent.futures import Future
from pathlib import Path, PurePosixPath
from threading import RLock
import json

from .deployment_facts import configuration_facts, source_documents
from .deployment_bindings import configmaps
from .deployment_sources import discover
from .documents.models import DocumentError
from .source_viewer import read_node_source, SourceError

MAX_BYTES, MAX_FACTS, MAX_CACHE_BYTES = 8 * 1024 * 1024, 4000, 16 * 1024 * 1024
_CACHE, _PENDING, _LOCK = OrderedDict(), {}, RLock()


def _chart(filename: str, charts: set[str]) -> str | None:
    """Use nearest captured Chart.yaml, never directory-name or project-name similarity."""
    for parent in PurePosixPath(filename).parents:
        if str(parent / 'Chart.yaml') in charts:
            return str(parent)
    return None


def _chart_values(records: dict, charts: set[str]) -> dict:
    """Index public YAML documents from parsed records by their nearest captured chart.

    Templates reuse this index. A values file can contain both usable profiles
    and Secret documents, so filter individual documents before resolving paths.
    """
    profiles = {}
    for filename, record in records.items():
        path = PurePosixPath(filename)
        if not path.name.lower().startswith('values') or path.suffix.lower() not in {'.yaml', '.yml'}:
            continue
        chart = _chart(filename, charts)
        if chart is None:
            continue
        documents = record['documents']
        for index, document in enumerate(documents):
            if str(document.get('kind', '')).lower() == 'secret':
                continue
            profiles.setdefault(chart, []).append({
                'source': record['source'], 'lines': record['lines'], 'document': document,
                'index': index, 'multiple': len(documents) > 1,
            })
    return profiles


def _build(root: Path, snapshot_id: str, files: list[str], discovery: dict) -> dict:
    """Read each bounded input once; fail individual files without removing other facts."""
    coverage = {**discovery, 'readFiles': 0, 'parseErrors': 0, 'unavailableFiles': 0,
                'limited': discovery['discoveryLimited'], 'errors': [], 'provider': 'deployment-v1',
                'scope': 'repository-deployment-files', 'runtimeSelectionKnown': False,
                'unresolvedTemplateFiles': 0, 'unsupportedFiles': 0}
    records, hashes, size = {}, {}, 0
    for filename in discovery.get('unavailablePaths', ()):
        coverage['errors'].append({'file': filename, 'code': 'DIRECTORY_UNAVAILABLE'})
    for filename in files:
        try:
            source = read_node_source(root, {'file': filename}, snapshot_id, include_syntax=False)
            size += len(source['text'].encode('utf-8'))
            if size > MAX_BYTES:
                coverage['limited'] = True
                break
            hashes[filename] = source['sourceByteHash']
            coverage['readFiles'] += 1
            documents, lines, templates = source_documents(source)
            # A static source projection is not a rendered chart. Even simple
            # value references can affect namespaces/conditions we do not bind.
            if '{{' in source['text']:
                coverage['unresolvedTemplateFiles'] += 1
            records[filename] = {'source': source, 'documents': documents,
                                 'lines': lines, 'templates': templates}
        except SourceError:
            coverage['unavailableFiles'] += 1
            if len(coverage['errors']) < 24:
                coverage['errors'].append({'file': filename, 'code': 'SOURCE_UNAVAILABLE'})
        except (DocumentError, ValueError, RecursionError, ImportError) as error:
            unsupported = getattr(error, 'code', '') == 'UNRESOLVED_TEMPLATE_BRANCH'
            coverage['unsupportedFiles' if unsupported else 'parseErrors'] += 1
            if len(coverage['errors']) < 24:
                coverage['errors'].append({'file': filename, 'code': getattr(error, 'code', 'INVALID_CONFIGURATION')})
    charts = {filename for filename in files if PurePosixPath(filename).name == 'Chart.yaml'}
    bindings = configmaps(records, charts)
    profiles = _chart_values(records, charts)
    facts, seen = [], set()
    for filename, record in records.items():
        values = profiles.get(_chart(filename, charts), []) if record['templates'] else []
        try:
            projected = configuration_facts(record['source'], record['documents'], record['lines'], record['templates'], values,
                                            bindings=bindings, charts=charts)
        except (ValueError, RecursionError, DocumentError):
            coverage['parseErrors'] += 1
            if len(coverage['errors']) < 24:
                coverage['errors'].append({'file': filename, 'code': 'PROJECTION_LIMIT'})
            continue
        for fact in projected:
            if fact['id'] in seen:
                continue
            if len(facts) >= MAX_FACTS:
                coverage['limited'] = True
                break
            seen.add(fact['id'])
            facts.append(fact)
    coverage['complete'] = not (coverage['limited'] or coverage['parseErrors'] or coverage['unavailableFiles'] or coverage['unavailableDirectories'] or coverage['unresolvedTemplateFiles'] or coverage['unsupportedFiles'])
    coverage['factCount'] = len(facts)
    return {'facts': facts, 'sourceHashes': hashes, 'coverage': coverage}


def deployment_index(root: Path, snapshot_id: str) -> dict:
    """Singleflight a source-stamped deployment corpus; retain only bounded sanitized results.

    Snapshot identity and all discovered file stamps fence reuse. Consumers must
    verify sourceHashes before publication, as source content is working-tree data.
    New/deleted files change the discovery key. Caller mutations require a copy.
    """
    root = Path(root).resolve()
    files, coverage = discover(root)
    stamps = []
    for filename in files:
        try:
            stat = (root / filename).stat()
            stamps.append((filename, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        except OSError:
            stamps.append((filename, None))
    key = (str(root), snapshot_id, tuple(stamps), tuple(sorted(coverage.items())))
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key][0]
        pending = _PENDING.get(key)
        owner = pending is None
        if owner:
            pending = _PENDING[key] = Future()
    if not owner:
        return pending.result()
    try:
        result = _build(root, snapshot_id, files, coverage)
        size = len(json.dumps(result, ensure_ascii=False).encode('utf-8'))
    except BaseException as error:
        with _LOCK:
            _PENDING.pop(key, None)
            pending.set_exception(error)
        raise
    with _LOCK:
        if size <= MAX_CACHE_BYTES:
            _CACHE[key] = result, size
            while len(_CACHE) > 4 or sum(item[1] for item in _CACHE.values()) > MAX_CACHE_BYTES:
                _CACHE.popitem(last=False)
        _PENDING.pop(key, None)
        pending.set_result(result)
    return result
