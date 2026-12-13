"""Bounded cached infrastructure evidence shared by execution paths and future map clients."""
from collections import defaultdict, OrderedDict
from concurrent.futures import Future, TimeoutError
from hashlib import sha256
from itertools import islice
from pathlib import Path
from threading import Lock, RLock, Thread
import fnmatch
import os
import re
import time
from ..source_viewer import read_node_source, SourceError
from .syntax import GRAMMARS, Syntax, parse, literal
from .providers import detect_calls, VERSION
from .configuration import configuration, safe_name
from .csharp import declarations, orm_facts
from .handlers import consumer_handlers, targets

MAX_FILES, MAX_BYTES, MAX_FACTS = 1200, 16 * 1024 * 1024, 12000
_CACHE, _LOCK = OrderedDict(), RLock()
_IN_FLIGHT: dict[tuple[str, str, str], Future["InfrastructureIndex"]] = {}
_DIRECTORIES = OrderedDict()
_DIRECTORY_NAME_COUNT = 0
MAX_DIRECTORY_CACHE, MAX_DIRECTORY_NAMES, MAX_DIRECTORY_TOTAL_NAMES = 2048, 256, 4096
_DISCOVERY_IN_FLIGHT = {}
MAX_DISCOVERY_WORKERS, DISCOVERY_WAIT_SECONDS = 2, 0.5
KNOWN_CONFIG_NAMES = ('appsettings.json', 'appsettings.Development.json', 'appsettings.Production.json',
                      'appsettings.Staging.json', 'appsettings.Test.json')


class CandidateFiles(list):
    """Preserve list compatibility while carrying explicit configuration discovery coverage."""
    def __init__(self, files, discovery):
        super().__init__(files)
        self.discovery = discovery


def _discover_directory(directory, key, pending):
    """Run enumeration on one daemon without retaining a request graph or queueing more work."""
    try:
        names = []
        iterator = _configuration_names(directory)
        try:
            while True:
                try:
                    name = next(iterator)
                except StopIteration as finished:
                    status = finished.value or 'complete'
                    break
                if len(names) >= MAX_DIRECTORY_TOTAL_NAMES:
                    status = 'truncated'
                    break
                names.append(name)
        finally:
            iterator.close()
        pending.set_result((tuple(names), status))
    except BaseException as error:
        pending.set_exception(error)
    finally:
        with _LOCK:
            _DISCOVERY_IN_FLIGHT.pop(key, None)


def _bounded_configuration_names(directory):
    """Wait briefly for at most two shared enumerations; stalled OS calls cannot exhaust request workers."""
    key = str(directory)
    with _LOCK:
        cached = _DIRECTORIES.get(key)
    if cached is not None:
        try:
            if cached[0] == _directory_stamp(directory):
                with _LOCK:
                    if key in _DIRECTORIES:
                        _DIRECTORIES.move_to_end(key)
                return cached[1], 'complete'
        except OSError:
            return (), 'unavailable'
    start = False
    with _LOCK:
        pending = _DISCOVERY_IN_FLIGHT.get(key)
        if pending is None:
            if len(_DISCOVERY_IN_FLIGHT) >= MAX_DISCOVERY_WORKERS:
                return (), 'capacity'
            pending = Future()
            _DISCOVERY_IN_FLIGHT[key] = pending
            start = True
    if start:
        try:
            Thread(target=_discover_directory, args=(directory, key, pending),
                   name='infrastructure-discovery', daemon=True).start()
        except Exception:
            with _LOCK:
                _DISCOVERY_IN_FLIGHT.pop(key, None)
            return (), 'unavailable'
    try:
        return pending.result(timeout=DISCOVERY_WAIT_SECONDS)
    except TimeoutError:
        return (), 'timeout'
    except Exception:
        return (), 'unavailable'


def _directory_stamp(directory):
    """Directory identity and change times invalidate cached names on add/delete/rename."""
    info = directory.stat()
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def _configuration_names(directory):
    """Stream adjacent configuration names, avoiding pathlib's eager directory list.

    Only names are cached; callers still verify current file type, containment
    and per-file stamps. Large directories are scanned accurately but not kept
    in this bounded LRU. Failed or concurrently changed scans are never cached.
    """
    global _DIRECTORY_NAME_COUNT
    stamp = _directory_stamp(directory)
    key = str(directory)
    with _LOCK:
        cached = _DIRECTORIES.get(key)
        if cached is not None and cached[0] == stamp:
            _DIRECTORIES.move_to_end(key)
            names = cached[1]
        else:
            names = None
    if names is not None:
        yield from names
        return 'complete'
    names, cacheable = [], True
    with os.scandir(directory) as entries:
        for entry in entries:
            if fnmatch.fnmatch(entry.name, 'appsettings*.json'):
                if len(names) < MAX_DIRECTORY_NAMES:
                    names.append(entry.name)
                else:
                    cacheable = False
                yield entry.name
    if _directory_stamp(directory) != stamp:
        return 'changed'
    if cacheable:
        with _LOCK:
            previous = _DIRECTORIES.pop(key, None)
            if previous is not None:
                _DIRECTORY_NAME_COUNT -= len(previous[1])
            _DIRECTORIES[key] = (stamp, tuple(names))
            _DIRECTORY_NAME_COUNT += len(names)
            while (len(_DIRECTORIES) > MAX_DIRECTORY_CACHE
                   or _DIRECTORY_NAME_COUNT > MAX_DIRECTORY_TOTAL_NAMES):
                _, removed = _DIRECTORIES.popitem(last=False)
                _DIRECTORY_NAME_COUNT -= len(removed[1])
    return 'complete'


def _source_paths(graph):
    """Distinguish browser import references from snapshot-owned source paths.

    Graphify may emit a positionless target labelled "/assets/x.js" with
    file="x.js". Only exclude the reference when the edge corroborates it.
    An independent node for the same path always keeps the file discoverable.
    """
    sources, references = set(), {}
    for node in graph.get('nodes', []):
        filename = node.get('file')
        if not filename or filename in sources:
            continue
        label = node.get('label')
        if (node.get('id') and not node.get('line') and not node.get('source_location')
                and isinstance(label, str) and label.startswith('/') and label.endswith('/' + filename)):
            references[node['id']] = filename
        else:
            sources.add(filename)
    if references:
        for edge in graph.get('edges', []):
            if edge.get('relation') == 'dynamic_import':
                references.pop(edge.get('target'), None)
                if not references:
                    break
        sources.update(references.values())
    return sources


def _candidates(root, graph):
    """Discover only graph-owned source files and adjacent JSON configuration variants, within the root."""
    captured = _source_paths(graph)
    captured = {f for f in captured if not any(p.lower() in {'tests', 'migrations', 'bin', 'obj', 'node_modules'} for p in Path(f).parts)}
    files = {f for f in captured if Path(f).suffix.lower() in GRAMMARS}
    discovery = {'status': 'complete', 'directories': 0, 'timeout': 0, 'unavailable': 0,
                 'capacity': 0, 'truncated': 0, 'changed': 0, 'fallback': 'captured-and-known-exact-paths'}
    for filename in captured:
        path = root / filename
        if fnmatch.fnmatch(path.name, 'appsettings*.json') and path.resolve().is_relative_to(root):
            files.add(filename)
    for directory in sorted({str(Path(f).parent) for f in files}):
        candidate = (root / directory).resolve()
        if not candidate.is_relative_to(root):
            continue
        try:
            names, status = _bounded_configuration_names(candidate)
            discovery['directories'] += 1
            if status != 'complete':
                discovery['status'] = 'partial'
                discovery[status] += 1
                names = (*names, *KNOWN_CONFIG_NAMES)
            for name in names:
                path = candidate / name
                if path.is_file() and path.resolve().is_relative_to(root):
                    files.add(path.relative_to(root).as_posix())
        except OSError:
            discovery['status'] = 'partial'
            discovery['unavailable'] += 1
            continue
    return CandidateFiles(sorted(files), discovery)


def _local_calls(syntax, remaining):
    """Detach local operations before parsing the next file, without binding configuration yet.

    Only C# needs syntax nodes from other files. The providers emit plain facts,
    and the resolver still needs the file, language and source hash. Keep one
    overflow record across the page so the final ordered pass detects truncation.
    """
    from ..architecture_http import http_facts
    facts = list(islice(detect_calls(syntax), remaining))
    for fact in facts:
        fact.pop('callee', None)  # Only C# uses receiver chains to resolve producers.
    remaining -= len(facts)
    http = http_facts(syntax.source, syntax=syntax)[:remaining] if remaining else []
    return facts, http


class InfrastructureIndex:
    """Resource identities and candidates are local facts, never runtime environment selection."""
    def __init__(self, root, graph, snapshot_id, files, *, file_offset=0):
        """Scan graph-owned sources once with shared byte/time/AST budgets and explicit coverage."""
        self.root, self.graph, self.snapshot_id = root, graph, snapshot_id
        self.file_offset = file_offset
        self.facts, self.symbols, self.configurations = defaultdict(list), defaultdict(list), []
        self.sources, self.syntaxes = {}, {}
        self.coverage = {'candidateFiles': len(files), 'readFiles': 0, 'unavailableFiles': 0, 'unavailableSources': [], 'parseErrors': 0, 'limited': False,
                         'maxFiles': MAX_FILES, 'fileOffset': file_offset, 'processedFiles': 0, 'nextFileOffset': None, 'maxBytes': MAX_BYTES, 'maxFacts': MAX_FACTS, 'providerVersion': VERSION}
        self.coverage.update(analysisScope='graph-owned-supported-files', supportedExtensions=sorted(GRAMMARS))
        self.coverage['configurationDiscovery'] = dict(getattr(files, 'discovery', {'status': 'complete'}))
        started = time.monotonic()
        tables, sets, local_calls = self._read_sources(files, started)
        self._analyze_sources(tables, sets, local_calls, started)

    def _read_sources(self, files, started):
        """Read a bounded corpus and retain only explicit declarations/configuration metadata."""
        tables, sets, size, ast_nodes = defaultdict(list), defaultdict(list), 0, 0
        local_calls, remaining = {}, MAX_FACTS + 1
        for filename in files[self.file_offset:self.file_offset + MAX_FILES]:
            if size >= MAX_BYTES or time.monotonic() - started > 25:
                self.coverage['limited'] = True
                break
            try:
                source = read_node_source(self.root, {'file': filename}, self.snapshot_id, include_syntax=False)
                size += len(source['text'].encode('utf-8'))
                if size > MAX_BYTES:
                    self.coverage['limited'] = True
                    break
                self.coverage['processedFiles'] += 1
                self.sources[filename] = source
                self.coverage['readFiles'] += 1
                if filename.endswith('.json'):
                    self.configurations.extend(configuration(source))
                    if len(self.configurations) > 2000:
                        self.configurations = self.configurations[:2000]
                        self.coverage['limited'] = True
                    continue
                syntax = parse(source)
                if syntax is None:
                    continue
                ast_nodes += len(syntax.nodes)
                if ast_nodes > 1500000:
                    self.sources.pop(filename, None)
                    self.coverage['processedFiles'] -= 1
                    self.coverage['limited'] = True
                    break
                if syntax.language != 'csharp':
                    facts, http = _local_calls(syntax, remaining)
                    remaining -= len(facts) + len(http)
                    # Preserve source order and resolution context, releasing
                    # the complete tree and the duplicate UTF-8 byte buffer.
                    self.syntaxes[filename] = Syntax(source, syntax.language, b'', [])
                    local_calls[filename] = facts, http
                    del syntax
                    continue
                self.syntaxes[filename] = syntax
                symbols, mapped_tables, mapped_sets = declarations(syntax)
                for symbol in symbols:
                    self.symbols[symbol['name']].append(symbol)
                for entity, names in mapped_tables.items():
                    tables[entity].extend(names)
                for name, entity in mapped_sets.items():
                    sets[name].extend(entity)
            except SourceError:
                self.coverage['processedFiles'] += 1
                self.coverage['unavailableFiles'] += 1
                if len(self.coverage['unavailableSources']) < 12:
                    self.coverage['unavailableSources'].append(filename)
            except (ImportError, ValueError, RecursionError):
                self.coverage['parseErrors'] += 1
        next_offset = self.file_offset + self.coverage['processedFiles']
        if next_offset < len(files):
            self.coverage['nextFileOffset'] = next_offset
            self.coverage['limited'] = True
        self.coverage['coverageScope'] = 'file-page' if self.file_offset or next_offset < len(files) else 'all-candidates'
        self.coverage['crossPageBindingsComplete'] = self.coverage['coverageScope'] == 'all-candidates'
        return tables, sets, local_calls

    def _analyze_sources(self, tables, sets, local_calls, started):
        """Prepare bindings once, project common facts, then release temporary syntax trees."""
        from ..architecture_http import http_facts
        from .csharp_bindings import ProducerBindings
        from .csharp_orm import expand_contexts, generic_bindings, query_facts
        from .database_bindings import database_candidates
        expand_contexts(self.syntaxes.values(), sets)
        self.databases = database_candidates(self.syntaxes.values(), self.configurations)
        context_types = {record['owner'] for records in sets.values() for record in records}
        generic_tables = generic_bindings(self.syntaxes.values(), tables, context_types)
        self.producers = ProducerBindings(list(self.syntaxes.values()), self.configurations)
        handlers = consumer_handlers(self.syntaxes.values(), self.graph.get('nodes', []))
        self.handlers = {}
        count = 0
        for filename, syntax in self.syntaxes.items():
            if time.monotonic() - started > 35:
                self.coverage['limited'] = True
                break
            if filename in local_calls:
                facts, http = local_calls.pop(filename)
            else:
                facts = list(detect_calls(syntax))
                facts.extend(orm_facts(syntax, sets, tables))
                facts.extend(query_facts(syntax, tables, generic_tables, context_types))
                http = http_facts(self.sources[filename], syntax=syntax)
            for fact in facts:
                if count >= MAX_FACTS:
                    self.coverage['limited'] = True
                    break
                resolved = self._resolve(fact, syntax)
                self.facts[filename].append(resolved)
                if resolved.get('handlerType'):
                    self.handlers[resolved['id']] = targets(syntax, resolved['handlerType'], handlers)
                count += 1
            # HTTP shares this parse/cache with messaging and DB rather than being
            # reparsed for every architecture visit or concurrent overview request.
            for fact in http:
                if count >= MAX_FACTS:
                    self.coverage['limited'] = True
                    break
                self.facts[filename].append(fact)
                count += 1
        self.coverage['facts'] = count
        self.coverage['complete'] = self.file_offset == 0 and not (self.coverage['limited'] or self.coverage['unavailableFiles'] or self.coverage['parseErrors'])
        self.coverage['complete'] &= self.coverage['configurationDiscovery']['status'] == 'complete'
        self._has_mediator = any(re.search(r'\busing\s+MediatR\s*;', source['text'])
                                 for source in self.sources.values())
        # Architecture consumers need byte hashes, not retained raw source text.
        # Keep detached provenance while releasing buffers with the syntax trees.
        self.sources = {filename: {key: value for key, value in source.items() if key != 'text'}
                        for filename, source in self.sources.items()}
        self.syntaxes.clear()
        if not self._has_mediator:
            self.graph = None
        self._dispatches = None
        self._dispatch_lock = Lock()

    def dispatches(self):
        """Build framework edges lazily only when actual sources declare the MediatR namespace."""
        with self._dispatch_lock:
            if self._dispatches is None:
                edges = []
                if self._has_mediator:
                    from .mediator import mediator_edges
                    edges, coverage = mediator_edges(self.root, self.graph)
                    self.coverage['mediator'] = coverage
                self._dispatches = edges
                # Retain the graph on failure for a retry, never after publication.
                self.graph = None
            return self._dispatches

    def _resolve(self, fact, syntax):
        """Resolve literals or unique visible static declarations; otherwise preserve configured candidates."""
        expression = fact.pop('expression', None) or ''
        bound = self.producers.candidates(syntax, fact) if fact['kind'] == 'kafka' and syntax.language == 'csharp' else []
        fact.pop('callee', None)  # Receiver chains can contain connection arguments; never publish them.
        value = safe_name(literal(expression))
        evidence = fact.get('evidence', [])
        if value is None and re.fullmatch(r'[\w.]+', expression):
            symbols = self.symbols.get(expression, [])
            imports = re.findall(r'\busing\s+([\w.]+)\s*;', syntax.source['text'])
            visible = [s for s in symbols if s['file'] == syntax.source['file'] or any(s['qualified'].startswith(i + '.') for i in imports)]
            if len({s['value'] for s in visible}) == 1:
                value = safe_name(visible[0]['value'])
                evidence = [{k: s[k] for k in ('file', 'line')} for s in visible[:4]]
        candidates = bound or (self.databases if fact['kind'] == 'database' else [c for c in self.configurations if c['kind'] == fact['kind']])
        configured_name = None
        if not value and bound and len({c['name'] for c in bound}) == 1:
            configured_name = bound[0]['name']
        # Configurations are alternatives, not a binding to every call in the repository.
        fact.update(name=value or configured_name, status='resolved' if value else 'configured' if configured_name else 'unknown', runtimeSelectionKnown=False,
                    file=syntax.source['file'], sourceHash=syntax.source['sourceByteHash'], evidence=evidence,
                    configurationCandidates=candidates[:12], configurationCandidatesTruncated=len(candidates) > 12,
                    configurationBindingKnown=bool(bound))
        if fact.get('bindingCandidate'):
            fact['status'] = 'candidate'
        identity = f"{fact['file']}:{fact['line']}:{fact.get('column')}:{fact['kind']}:{fact['operation']}:{value or configured_name}:{fact.get('handlerType')}"
        fact['id'] = 'infrastructure:' + sha256(identity.encode()).hexdigest()[:24]
        return fact

    def for_node(self, node, description, limit=30):
        """Return resource operations within a parsed declaration's lexical source interval (including closures)."""
        if description.get('sourceStatus') != 'parsed' or description.get('kind') == 'class':
            return []
        start, end = description.get('line'), description.get('endLine')
        if not start or not end:
            return []
        return [dict(fact) for fact in self.facts.get(node.get('file'), []) if start <= fact['line'] <= end][:limit]

    def node_metadata(self, node, description):
        """Expose per-declaration limits separately from corpus coverage, including closure lexical ownership."""
        facts = self.for_node(node, description, limit=None)
        with self._dispatch_lock:
            coverage = dict(self.coverage)
        return {'infrastructure': facts[:30], 'infrastructureTotal': len(facts), 'infrastructureTruncated': len(facts) > 30,
                'infrastructureCoverage': coverage, 'infrastructureScope': 'lexical-including-closures'}


def infrastructure_index(root, graph, snapshot_id, *, file_offset=0, expected_revision=None):
    """Read one bounded file page, rejecting changed source revisions before cache reuse.

    file_offset addresses sorted candidate files rather than output facts. Each page
    keeps the existing byte/time/AST budgets; cross-page bindings remain incomplete.
    """
    root = Path(root).resolve()
    if type(file_offset) is not int or file_offset < 0:
        raise ValueError('file_offset must be a nonnegative integer')
    files = _candidates(root, graph)
    if file_offset > len(files):
        from ..execution_path import ExecutionPathError
        raise ExecutionPathError('codeOffset exceeds the source candidate count.', 400)
    stamps = []
    for filename in files:
        path = (root / filename).resolve()
        if not path.is_relative_to(root):
            continue
        try:
            stat = path.stat()
            # Replacements and symlink retargets can preserve size and mtime.
            # Reuse the existing resolve/stat work to fence their actual identity.
            stamps.append((filename, str(path), stat.st_dev, stat.st_ino,
                           stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        except OSError:
            stamps.append((filename, None, None))
    revision = sha256(repr((stamps, getattr(files, 'discovery', None))).encode()).hexdigest()
    if expected_revision and expected_revision != revision:
        from ..execution_path import ExecutionPathError
        raise ExecutionPathError('Infrastructure sources changed; restart from codeOffset 0.', 409)
    key = (str(root), snapshot_id, revision, file_offset)
    with _LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            _CACHE.move_to_end(key)
            return cached
        pending = _IN_FLIGHT.get(key)
        owns_build = pending is None
        if pending is None:
            pending = _IN_FLIGHT[key] = Future()
    if not owns_build:
        return pending.result()

    try:
        built = (InfrastructureIndex(root, graph, snapshot_id, files, file_offset=file_offset) if file_offset
                 else InfrastructureIndex(root, graph, snapshot_id, files))
        if hasattr(built, 'coverage'):
            built.coverage['sourceRevision'] = revision
    except BaseException as error:
        with _LOCK:
            del _IN_FLIGHT[key]
            pending.set_exception(error)
        raise

    with _LOCK:
        _CACHE[key] = built
        while len(_CACHE) > 2:
            _CACHE.popitem(last=False)
        del _IN_FLIGHT[key]
        pending.set_result(built)
    return built
