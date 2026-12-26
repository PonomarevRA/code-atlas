"""
Run bounded Graphify extraction batches before its authoritative global pass.

This script intentionally has no Atlas imports: the independent provider Python
executes the same reviewed code as the embedded runtime. Graphify's final JSON
omits resolver intermediates, so final chunk JSON files must never be concatenated.
"""

import argparse
import importlib
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import runpy
import stat
import sys
import time


VERSION = 'atlas-graphify-chunks-v1'
SUPPORTED_PROVIDER = '0.9.85'
DEFAULT_MAX_FILES = 32
DEFAULT_TARGET_BYTES = 2 * 1024 * 1024
PERSISTENT_LOCAL_SUFFIXES = {'.py', '.cs'}
ROSLYN_WAIT_SECONDS = 7200
MAX_HANDOFF_BYTES = 32 * 1024 * 1024


def _roslyn_info(record):
    """Read the scoped facts supplied by the Atlas parent, absent on provider-only results."""
    return (record.get('metadata') or {}).get('roslyn') or {}


def _project_target(context):
    """Reject loose sources and unknown frameworks rather than treating empty keys as a project."""
    if not isinstance(context, dict):
        return None
    project, framework = context.get('project'), context.get('framework')
    if (isinstance(project, str) and project.endswith('.csproj') and not project.startswith('/')
            and ':' not in project and '\\' not in project and '..' not in project.split('/')
            and isinstance(framework, str) and framework.strip()):
        return project, framework.casefold()
    return None


class _CallEvidence:
    """Limit Graphify's name-based resolution to sites actually seen by the compiler."""

    def __init__(self):
        """Store only possible member lookups and shared project references across files."""
        self.sites = {}
        self.references = {}

    def remember(self, data):
        """Retain the arity and active targets that Graphify drops from generated edges."""
        file_info = _roslyn_info(data['nodes'][0])
        for item in file_info.pop('references', []):
            owner = _project_target(item)
            if owner and owner not in self.references and isinstance(item.get('projects'), list):
                self.references[owner] = frozenset(item['projects'])
        for site in data['raw_calls']:
            receiver = site.get('receiver')
            # The provider has no variable type information on a Roslyn site.
            if not receiver or (receiver != 'this' and not receiver[:1].isupper()):
                continue
            info = _roslyn_info(site)
            key = site['caller_nid'], site['source_location'], site['callee']
            value = (receiver, info.get('argumentCount'), info.get('contexts'))
            # Provider edges lack columns. Never choose between distinct
            # receiver or arity combinations on the same line.
            if key in self.sites and self.sites[key] != value:
                self.sites[key] = None
            else:
                self.sites[key] = value

    def compatible(self, edge, caller, target):
        """Keep exact method names, arities and explicit project/TFM reachability."""
        info = _roslyn_info(target)
        name = info.get('qualifiedName') or ''
        owner, _, method = name.rpartition('.')
        site = self.sites.get((edge['source'], edge.get('source_location'), method))
        if not site or not owner or target.get('kind') != 'method':
            return []
        receiver, count, contexts = site
        if (type(count) is not int or count < 0 or type(info.get('parameterCount')) is not int
                or count != info['parameterCount']):
            return []
        if receiver == 'this':
            if owner != _roslyn_info(caller).get('qualifiedName', '').rpartition('.')[0]:
                return []
        elif receiver != owner and not owner.endswith('.' + receiver):
            return []
        matches = []
        for context in contexts or ():
            source = _project_target(context)
            if not source or context not in (_roslyn_info(caller).get('contexts') or ()):
                continue
            references = self.references.get(source, ())
            for other in info.get('contexts') or ():
                destination = _project_target(other)
                if not destination or source[1] != destination[1]:
                    continue
                if source == destination or destination[0] in references:
                    matches.append({**context, 'targetProject': destination[0]})
        return matches

    def reconcile(self, result):
        """Restore overloaded method ownership and qualify provider guesses after its final pass."""
        nodes = {node['id']: node for node in result['nodes']}
        edges = result['edges']
        write = 0
        for edge in edges:
            info = _roslyn_info(edge)
            if info.pop('deferredMethod', False):
                edge['relation'] = 'method'
            if edge.get('relation') == 'calls' and info.get('scope') != 'batch-local':
                caller = nodes.get(edge['source'], {})
                roslyn_source = _roslyn_info(caller) or str(edge['source']).startswith('roslyn:')
                if roslyn_source and not self.qualify(edge, caller, nodes.get(edge['target'], {})):
                    continue
            edges[write] = edge
            write += 1
        del edges[write:]
        self.sites.clear()

    def qualify(self, edge, caller, target):
        """A possible dependency across batches or languages is never compiler evidence."""
        path = target.get('source_file')
        if not path:
            return False
        if _roslyn_info(target) or str(path).lower().endswith(('.cs', '.csx')):
            contexts = self.compatible(edge, caller, target)
            if not contexts:
                return False
            scope = 'project-reference-candidate' if any(
                item['project'] != item['targetProject'] for item in contexts) else 'same-project-candidate'
        else:
            contexts, scope = [], 'cross-language-candidate'
        edge.update(confidence='INFERRED', confidence_score=0.4, weight=0.4)
        edge.setdefault('metadata', {})['roslyn'] = {
            'scope': scope, 'contexts': contexts, 'runtimeSelectionKnown': False}
        return True


class _RoslynHandoff:
    """Exchange planned C# identities and job-local facts with the trusted Atlas parent."""

    def __init__(self):
        """A missing or explicitly empty handoff leaves the ordinary provider path intact."""
        self.files = {}
        self.pending = set()
        self.db = None
        self.calls = _CallEvidence()

    def request(self, paths, records, report):
        """Send only C# identities from the provider plan and wait for an atomic reply."""
        checkpoint = os.environ.get('ATLAS_CHUNK_PROGRESS')
        if not checkpoint or os.environ.get('ATLAS_ROSLYN_FIRST') != '1':
            return
        selected = [record for record in records if record['file'].lower().endswith('.cs')]
        if not selected:
            return
        directory = Path(checkpoint).parent
        temporary = directory / 'request.tmp'
        temporary.write_text(json.dumps(selected, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        temporary.replace(directory / 'request.json')
        response = directory / 'response.json'
        deadline = time.monotonic() + ROSLYN_WAIT_SECONDS
        while not response.is_file():
            if time.monotonic() >= deadline:
                raise RuntimeError('Roslyn handoff deadline exceeded')
            time.sleep(0.05)
        if response.is_symlink() or response.stat().st_size > MAX_HANDOFF_BYTES:
            raise RuntimeError('Invalid Roslyn response file')
        result = json.loads(response.read_bytes())
        if (not isinstance(result, dict) or not isinstance(result.get('files'), list)
                or not isinstance(result.get('report'), dict)):
            raise RuntimeError('Invalid Roslyn handoff response')
        known = {record['file'] for record in selected}
        for name in result['files']:
            if not isinstance(name, str) or name not in known or name in self.pending:
                raise RuntimeError('Unexpected or duplicate Roslyn source')
            self.pending.add(name)
        report['roslyn'] = result['report']
        if not self.pending:
            return
        self.files = {Path(path): record['file'] for path, record in zip(paths, records)
                      if record['file'] in self.pending}
        database = directory / 'facts.sqlite'
        if database.is_symlink() or not database.is_file():
            raise RuntimeError('Missing Roslyn facts database')
        import sqlite3
        self.db = sqlite3.connect(database.absolute().as_uri() + '?mode=ro&immutable=1', uri=True)

    def load(self, path, root):
        """Decode one original absolute-path payload exactly once in global resolution."""
        name = self.files[path]
        if name not in self.pending:
            raise RuntimeError('Repeated Roslyn input during global resolution')
        row = self.db.execute('SELECT payload FROM facts WHERE file=? AND length(payload)<=?',
                              (name, MAX_HANDOFF_BYTES)).fetchone()
        if not row or not isinstance(row[0], bytes):
            raise RuntimeError('Missing or oversized Roslyn facts')
        data = json.loads(row[0])
        expected = str(root / name)
        if (not isinstance(data, dict) or not data.get('nodes')
                or set(data) != {'nodes', 'edges', 'raw_calls'}):
            raise RuntimeError('Invalid Roslyn extraction result')
        for rows in data.values():
            if not isinstance(rows, list) or any(
                    not isinstance(item, dict) or item.get('source_file') != expected for item in rows):
                raise RuntimeError('Roslyn facts differ from planned file')
        self.calls.remember(data)
        self.pending.remove(name)
        return data

    def close(self):
        """Release SQLite before the parent removes its private job directory."""
        if self.db is not None:
            self.db.close()


def _progress_writer():
    """Report completed work to this invocation's private watchdog, without source data."""
    location = os.environ.get('ATLAS_CHUNK_PROGRESS')
    destination = Path(location) if location else None

    def publish(stage, completed, total=None):
        """Replace a tiny checkpoint atomically. A missed update cannot certify a graph."""
        if destination is None:
            return
        pending = destination.with_suffix('.tmp')
        try:
            suffix = '' if total is None else f' {total}'
            pending.write_text(f'{stage} {completed}{suffix}', encoding='ascii')
            pending.replace(destination)
        except OSError:
            # Concurrent readers may briefly prevent replacement on Windows.
            pass

    return publish


def _regular_source(path):
    """Admit only ordinary files at discovery, without following aliases or opening pipes."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _file_hash(path):
    """
    Hash a complete source through one reusable 64 KiB buffer.

    Args:
        path: Read-only source path exposing a binary stream with readinto.
    Returns:
        SHA-256 hex string of every original byte; unreadable inputs raise OSError.
    """
    digest = sha256()
    buffer = bytearray(65536)
    view = memoryview(buffer)
    with path.open('rb') as source:
        while count := source.readinto(buffer):
            digest.update(view[:count])
    return digest.hexdigest()


def _source_unchanged(root, record):
    """Check the planned path before reading it again, including replaced parent directories."""
    path = root / record['file']
    try:
        return _regular_source(path) and path.resolve(strict=True) == path and _file_hash(path) == record['sha256']
    except (OSError, RuntimeError):
        return False


def plan_chunks(paths, root, *, max_files=DEFAULT_MAX_FILES, target_bytes=DEFAULT_TARGET_BYTES):
    """
    Partition whole files in provider order without changing their project root.

    A single large file remains atomic and is reported as oversized. The byte
    target bounds ordinary batches, not native parser RSS or the global index.
    Returns batches and a source identity for revalidation after resolution.
    """
    if type(max_files) is not int or not 1 <= max_files <= 1024:
        raise ValueError('max_files must be an integer between 1 and 1024')
    if type(target_bytes) is not int or not 1 <= target_bytes <= 64 * 1024 * 1024:
        raise ValueError('target_bytes must be between 1 and 67108864')
    root = Path(root).resolve()
    batches, batch, size, identities = [], [], 0, []
    for value in paths:
        path = Path(value)
        resolved = path.resolve()
        relative = resolved.relative_to(root).as_posix()
        if not _regular_source(path) or resolved != path.absolute():
            raise ValueError('Chunk source must be a regular file: ' + relative)
        source_size = path.stat().st_size
        if batch and (len(batch) >= max_files or size + source_size > target_bytes):
            batches.append(batch)
            batch, size = [], 0
        identity = {'file': relative, 'bytes': source_size, 'sha256': _file_hash(path)}
        batch.append(path)
        identities.append(identity)
        size += source_size
    if batch:
        batches.append(batch)
    return batches, identities


def _chunk_record(paths, root, identities):
    """
    Describe one batch using source identities; no source text enters metadata.
    """
    files, records = [], []
    for path in paths:
        relative = path.resolve().relative_to(root).as_posix()
        files.append(relative)
        records.append(identities[relative])
    encoded = json.dumps(records, sort_keys=True, separators=(',', ':')).encode()
    return {'id': sha256(encoded).hexdigest(), 'files': files,
            'bytes': sum(record['bytes'] for record in records)}


def _support(filename):
    """
    Load a fixed reviewed sibling script in either provider interpreter.
    """
    local = Path(__file__).with_name(filename)
    if filename in ('apple_sources.py', 'parser_views.py', 'v8_cpp_parser_view.py',
                    'csharp_parser_view.py', 'java_flexible_constructor.py'):
        local = local.parents[2] / 'parser-views' / filename
    return runpy.run_path(str(local))


def _persistent_tier(project, output, records, configuration, cache_module):
    """
    Open a bounded compressed namespace without making cache availability mandatory.

    Args:
        project: Canonical source root.
        output: Private extraction directory outside source.
        records: Planned relative file identities.
        configuration: Captured resolver fingerprint.
        cache_module: Pinned vendor cache key implementation.
    Returns:
        Compressed cache instance or an explicit disabled-cache reason.
    """
    try:
        support = _support('provider_cache.py')
        namespace = {'root': str(project), 'configuration': configuration['fingerprint'],
                     'classificationPolicy': 'atlas-file-isolation-v1',
                     'vendorNamespace': cache_module.cache_dir(output, 'ast').name,
                     'files': sorted(record['file'] for record in records)}
        return support['ProviderCache'](output.parent / '_provider-cache',
                                        json.dumps(namespace, sort_keys=True))
    except (OSError, ValueError) as error:
        return {'enabled': False, 'reason': type(error).__name__}


def _private_entries(paths, root, output, cache_module, bypass_suffixes):
    """
    Select only live-file vendor keys; no untrusted cache directory is copied wholesale.
    """
    folder = cache_module.cache_dir(output, 'ast')
    entries = []
    for path in paths:
        if Path(path).suffix in bypass_suffixes or Path(path).suffix.lower() not in PERSISTENT_LOCAL_SUFFIXES:
            continue
        key = cache_module.file_hash(path, root, cache_root=output)
        entries.append((key, folder / (key + '.json')))
    return entries


def run_chunked(project, output, *, max_files=DEFAULT_MAX_FILES, target_bytes=DEFAULT_TARGET_BYTES):
    """
    Warm per-file intermediates in batches, then use unmodified global CLI logic.

    Graphify's public extract function writes its original pre-resolution facts
    into the worker-private cache. Reusing that cache retains raw calls, aliases,
    language-specific resolution and duplicate evidence. Cache-bypass inputs are
    parsed only in the authoritative global pass; warmup cannot reuse their facts.

    Args:
        project: Source root; it is never modified.
        output: Private job directory outside source.
        max_files: Whole-file batch count bound, not a global memory limit.
        target_bytes: Ordinary batch byte target; an atomic file may exceed it.
    Returns:
        Bounded diagnostic report after the authoritative global pass.
    Raises:
        RuntimeError: Provider/root/API integrity, mixed inputs or global resolution fails.
        ValueError: Unsafe source/output or invalid batch configuration.
    """
    installed = version('graphifyy')
    if installed != SUPPORTED_PROVIDER:
        raise RuntimeError('Chunk protocol requires graphifyy ' + SUPPORTED_PROVIDER
                           + '; selected provider is ' + installed)
    import graphify.extract as provider
    import graphify.detect as detector
    import graphify.cache as cache_module
    original_regular_file = detector._is_regular_file
    original = provider.extract
    original_dispatch = provider._get_extractor
    apple_dispatch = _support('apple_sources.py')['objc_extractor'](provider, original_dispatch)
    extract_ejs = _support('ejs_sources.py')['extract_ejs']
    extract_java_template = _support('java_template.py')['extract_java_template']

    def dispatch(path):
        """Route template inputs separately from executable application sources."""
        if path.suffix.lower() == '.java' and 'archetype-resources' in path.relative_to(project).parts:
            return extract_java_template
        return extract_ejs if path.suffix.lower() == '.ejs' else apple_dispatch(path)

    original_file_extract = provider._safe_extract_with_xaml_root
    original_cache_load = provider.load_cached
    issue_policy = _support('analysis_issues.py')
    views = _support('parser_views.py')
    restore_csharp_identifiers = _support('csharp_parser_view.py')['restore_identifiers']
    verify_java_extraction = _support('java_flexible_constructor.py')['verify_extraction']
    is_v8_cpp = _support('v8_cpp_parser_view.py')['is_v8_cpp']
    issues = {}
    adaptations = {}
    project, output = Path(project).resolve(), Path(output).resolve()
    if output == project or project in output.parents:
        raise ValueError('Chunk output must be outside the source project')
    plan_chunks([], project, max_files=max_files, target_bytes=target_bytes)
    configuration_reader = _support('resolution_context.py')['configuration_state']
    configuration = configuration_reader(project)
    report = {'version': VERSION, 'providerVersion': installed,
              'strategy': 'bounded-extraction-global-resolution',
              'globalResolution': 'full-corpus', 'maxFiles': max_files,
              'targetBytes': target_bytes, 'chunkCount': 0, 'fileCount': 0,
              'oversizedFiles': 0, 'cacheBypassFiles': 0, 'chunks': [],
              'fileExtractorCalls': {'chunks': 0, 'global': 0},
              'skippedWarmupFiles': 0, 'diagnosticReplayCalls': 0,
              'seconds': {'chunks': 0, 'global': 0},
              'configurationFingerprint': configuration['fingerprint'],
              'configurationCoverage': configuration['coverage'],
              'persistentEligibleSuffixes': sorted(PERSISTENT_LOCAL_SUFFIXES),
              'persistentContextBypassFiles': 0,
              'sourceFingerprint': sha256(b'[]').hexdigest(),
              'warning': 'Batch limits are not a global resolver or native RSS bound; cache-bypass inputs are extracted only by the global pass.'}
    invocations = 0
    phase = 'chunks'
    progress = _progress_writer()
    roslyn = _RoslynHandoff()
    cache_reads = 0
    persistent, private_entries, source_records = None, [], []
    planned_identities = {}

    def retain_adaptation(record):
        """Keep cached compatibility evidence only for this job's fenced original bytes."""
        if not isinstance(record, dict):
            return False
        if not isinstance(record.get('path'), str):
            return False
        identity = planned_identities.get(record.get('path'))
        if (identity is None or record.get('sourceHash') != identity['sha256']
                or record.get('version') != views['VERSION']
                or record.get('policy') not in views['POLICIES'].get(record.get('language'), ())):
            return False
        adaptations[record['path']] = record
        return True

    def recover_parse(path, relative, result):
        """Retry admitted grammar gaps with line-preserving in-memory parser bytes."""
        if not result.get('parse_errors') or result.get('error'):
            return result
        languages = {'.swift': ('swift', '_SWIFT_CONFIG'), '.c': ('c', '_C_CONFIG'),
                     '.tsx': ('typescript', '_TSX_CONFIG'), '.scala': ('scala', '_SCALA_CONFIG'),
                     '.cs': ('csharp', '_CSHARP_CONFIG'), '.java': ('java', '_JAVA_CONFIG'),
                     '.cc': ('cpp', '_CPP_CONFIG'), '.cpp': ('cpp', '_CPP_CONFIG'),
                     '.cxx': ('cpp', '_CPP_CONFIG'), '.h': ('cpp', '_CPP_CONFIG'),
                     '.hpp': ('cpp', '_CPP_CONFIG'), '.metal': ('metal', '_CPP_CONFIG')}
        selection = languages.get(path.suffix.lower())
        if selection is None:
            return result
        from tree_sitter import Language, Parser
        language, config_name = selection
        config = getattr(provider, config_name)
        module = importlib.import_module(config.ts_module)
        parser = Parser(Language(getattr(module, config.ts_language_fn)()))
        with path.open('rb') as source_file:
            source = source_file.read(1024 * 1024 + 1)
        if (len(source) > 1024 * 1024
                or sha256(source).hexdigest() != planned_identities[relative]['sha256']):
            return result
        if language == 'cpp' and not is_v8_cpp(source):
            return result
        if language == 'cpp' and path.suffix.lower() == '.h' and not parser.parse(source).root_node.has_error:
            normalized = {'source': source, 'edits': [], 'policy': 'v8-cpp-header-grammar-v1'}
        else:
            normalized = views['parser_view'](language, source, parser)
        if normalized is None:
            return result
        recovered = provider._extract_generic(path, config, source_override=normalized['source'])
        if recovered.get('error') or recovered.get('parse_errors') or not recovered.get('nodes'):
            return result
        if language == 'typescript':
            provider._extract_js_rationale(path, recovered)
            provider._rescue_js_dynamic_imports(path, recovered)
        alias = normalized.get('identifierAlias')
        if alias and alias in str(path).lower():
            return result
        if alias:
            recovered = restore_csharp_identifiers(recovered, alias)
        if language == 'java':
            if normalized['delegateAlias'] in str(path).lower():
                return result
            recovered = verify_java_extraction(result, recovered, normalized)
            if recovered is None:
                return result
        record = {'version': views['VERSION'], 'path': relative, 'language': language,
                  'policy': normalized['policy'], 'sourceHash': sha256(source).hexdigest(),
                  'parserViewHash': sha256(normalized['source']).hexdigest(),
                  'byteOffsetsPreserved': not bool(normalized.get('insertions')),
                  'lineOffsetsPreserved': True, 'providerCoordinates': 'source-lines',
                  'edits': normalized['edits'], 'insertions': normalized.get('insertions', [])}
        if language == 'java':
            record['extractionFactsPreserved'] = True
        retain_adaptation(record)
        recovered['_atlasParserView'] = record
        return recovered

    def count_file_extract(*args, **kwargs):
        """
        Count actual provider file-extractor invocations, not estimated AST parses.

        Args:
            args: Pinned provider tuple (extractor, path, root); path belongs to the planned corpus.
            kwargs: Unchanged provider keyword options.
        Returns:
            Successful facts or a private skipped sentinel paired with a public safe diagnostic.
        """
        path = Path(args[1])
        relative = path.resolve().relative_to(project).as_posix()
        planned = planned_identities[relative]['sha256']
        previous_issue = issues.get(relative)
        if phase == 'global' and previous_issue is not None and previous_issue.get('sourceHash') == planned:
            # Reuse only this job's bounded diagnostic. The full source/config
            # fences below still reject publication after a changed input.
            report['diagnosticReplayCalls'] += 1
            return {'nodes': [], 'edges': [], 'error': None, 'skipped': 'atlas-analysis-error'}
        report['fileExtractorCalls'][phase] += 1
        result = original_file_extract(*args, **kwargs)
        result = recover_parse(path, relative, result)
        if phase == 'global' and report['fileExtractorCalls']['global'] % 32 == 0:
            progress('extract', report['fileExtractorCalls']['global'])
        issue = issue_policy['file_issue'](path, project, result)
        if issue is not None:
            if issue.get('sourceHash', planned) != planned:
                raise RuntimeError('Source changed during diagnostic validation: ' + relative)
            issue['sourceHash'] = planned
            issues[issue['path']] = issue
            # No partial AST enters resolution; failures stay out of vendor cache.
            return {'nodes': [], 'edges': [], 'error': None, 'skipped': 'atlas-analysis-error'}
        return result

    def load_valid_cached(*args, **kwargs):
        """
        Ignore legacy cached failure sentinels so a warm job cannot claim full coverage.

        Args:
            args: Unchanged pinned provider cache lookup arguments.
            kwargs: Unchanged root/cache context and lookup options.
        Returns:
            Healthy cached facts, or None to retry a previously diagnosed failure.
        """
        nonlocal cache_reads
        if phase == 'global' and roslyn.files and args[0] in roslyn.files:
            cached = roslyn.load(args[0], project)
        else:
            cached = original_cache_load(*args, **kwargs)
        if phase == 'global':
            cache_reads += 1
            if cache_reads % 128 == 0:
                progress('cache', cache_reads)
        if isinstance(cached, dict) and '_atlasParserView' in cached:
            if not retain_adaptation(cached['_atlasParserView']):
                return None
        if isinstance(cached, dict) and (cached.get('skipped') == 'atlas-analysis-error'
                                        or cached.get('parse_errors') or cached.get('error')):
            return None
        return cached

    def extract_batches(paths, *args, **kwargs):
        """
        Intercept the CLI's AST stage once, preserving exact arguments and root.

        Args:
            paths: Complete ordered source corpus selected by the CLI.
            args: Must be empty under the pinned provider API.
            kwargs: Original extraction context, including the invariant project root.
        Returns:
            Global provider result over valid files with explicit per-file omissions.
        """
        nonlocal invocations, phase, persistent, private_entries, source_records, planned_identities
        invocations += 1
        if invocations != 1:
            raise RuntimeError('Unexpected repeated Graphify extraction stage')
        root = Path(kwargs.get('root') or project).resolve()
        if root != project or args:
            raise RuntimeError('Graphify extraction root or API contract changed')
        batches, records = plan_chunks(paths, root, max_files=max_files, target_bytes=target_bytes)
        source_records = records
        identities = {record['file']: record for record in records}
        planned_identities = identities
        progress('plan', len(records))
        roslyn.request(paths, records, report)
        for path in paths:
            if path in roslyn.files:
                continue
            if provider._get_extractor(Path(path)) is None:
                issue = issue_policy['file_issue'](Path(path), project, {'error': 'atlas-no-extractor'})
                issues[issue['path']] = issue
        vendor_paths = (path for path in paths if path not in roslyn.files)
        private_entries = _private_entries(vendor_paths, root, output, cache_module, provider._JS_CACHE_BYPASS_SUFFIXES)
        persistent = _persistent_tier(project, output, records, configuration, cache_module)
        if not isinstance(persistent, dict):
            for key, destination in private_entries:
                persistent.restore(key, destination)
        report['fileCount'] = len(records)
        report['persistentContextBypassFiles'] = sum(Path(path).suffix.lower() not in PERSISTENT_LOCAL_SUFFIXES for path in paths)
        report['oversizedFiles'] = sum(record['bytes'] > target_bytes for record in records)
        report['cacheBypassFiles'] = sum(Path(path).suffix in provider._JS_CACHE_BYPASS_SUFFIXES for path in paths)
        report['sourceFingerprint'] = sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()
        report['sourceFiles'] = records
        began = time.monotonic()
        for batch in batches:
            # Final graphs are discarded here. Only the provider-owned cached
            # extraction facts are inputs to the authoritative full-corpus pass.
            # These inputs deliberately bypass the provider cache. Extracting
            # them here would repeat identical work without warming anything.
            warmup = [path for path in batch if path not in roslyn.files
                      and Path(path).suffix not in provider._JS_CACHE_BYPASS_SUFFIXES]
            report['skippedWarmupFiles'] += len(batch) - len(warmup)
            if warmup:
                local = original(warmup, **{**kwargs, 'parallel': False, 'max_workers': 1})
                failures = local.get('failed_sources') or local.get('errors')
                if failures:
                    raise RuntimeError('A Graphify chunk could not be extracted completely')
                del local
            report['chunks'].append(_chunk_record(batch, root, identities))
            progress('chunks', len(report['chunks']), len(batches))
        report['chunkCount'] = len(batches)
        report['seconds']['chunks'] = time.monotonic() - began
        phase = 'global'
        began = time.monotonic()
        # One sequential worker keeps extraction accounting and native lifetime
        # deterministic even when cache-bypass files exceed the pool threshold.
        result = original(paths, **{**kwargs, 'parallel': False, 'max_workers': 1})
        if roslyn.pending:
            raise RuntimeError('Graphify did not consume every Roslyn input')
        if roslyn.files:
            roslyn.calls.reconcile(result)
        report['seconds']['global'] = time.monotonic() - began
        progress('resolved', len(records))
        if result.get('failed_sources'):
            raise RuntimeError('Global Graphify resolution contains failed source extraction')
        # Zero program facts is a valid diagnostic-only partial result when all
        # failures are source-local. Runtime/root/resolver integrity failures
        # still raise independently; a count of local failures cannot prove one.
        for record in records:
            if not _source_unchanged(root, record):
                raise RuntimeError('Source changed during chunk analysis: ' + record['file'])
        return result

    # Graphify follows file links even with directory traversal disabled. Apply
    # Atlas admission before the CLI reads or caches any aliases of real sources.
    detector._is_regular_file = _regular_source
    provider._get_extractor = dispatch
    provider.extract = extract_batches
    provider._safe_extract_with_xaml_root = count_file_extract
    provider.load_cached = load_valid_cached
    previous = sys.argv
    try:
        # Atlas certifies the full current corpus even when callers reuse an
        # output directory. CLI incremental detection would hide unchanged
        # sources before our hook; --force retains AST cache reuse but scans all.
        sys.argv = ['graphify', 'extract', str(project), '--force', '--code-only', '--no-cluster',
                    '--out', str(output), '--max-workers', '1']
        try:
            runpy.run_module('graphify', run_name='__main__', alter_sys=True)
        except SystemExit as error:
            if error.code not in (None, 0):
                raise
    finally:
        detector._is_regular_file = original_regular_file
        provider.extract = original
        provider._get_extractor = original_dispatch
        provider._safe_extract_with_xaml_root = original_file_extract
        provider.load_cached = original_cache_load
        sys.argv = previous
        roslyn.close()
    progress('exported', len(source_records))
    # Configuration and source fences cover CLI post-processing as well as AST
    # work. Never export reusable facts or certify a report after mixed inputs.
    if configuration_reader(project)['fingerprint'] != configuration['fingerprint']:
        raise RuntimeError('Resolver configuration changed during chunk analysis')
    for record in source_records:
        if not _source_unchanged(project, record):
            raise RuntimeError('Source changed before chunk publication: ' + record['file'])
    if persistent is not None:
        if isinstance(persistent, dict):
            report['persistentCache'] = persistent
        else:
            for key, source in private_entries:
                # Failure sentinels belong only to this private job cache.
                # Never let a later rebuild restore a previous file failure.
                if not issues:
                    persistent.export(key, source)
            report['persistentCache'] = {'enabled': True, **persistent.summary()}
    ordered_issues = [issues[key] for key in sorted(issues)]
    report['parserAdaptations'] = {'version': views['VERSION'], 'count': len(adaptations),
        'files': [adaptations[key] for key in sorted(adaptations)[:256]],
        'truncated': len(adaptations) > 256}
    source_identities = {record['file']: record for record in source_records}
    for issue in ordered_issues:
        issue['sourceHash'] = source_identities[issue['path']]['sha256']
        issue['sourceKind'] = 'analysis-diagnostic'
    excluded = [item for item in ordered_issues if item.get('excludedData')]
    failed_count = len(ordered_issues) - len(excluded)
    # UI issues are capped at 256. Retain compact inventory positions so later
    # declaration recovery does not depend on alphabetical file order.
    report['parseErrorIndices'] = [i for i, record in enumerate(source_records)
                                   if issues.get(record['file'], {}).get('code') == 'PARSE_ERROR']
    report['analysisDiagnostics'] = {'version': 1, 'policyVersion': issue_policy['POLICY_VERSION'],
        'analysisStatus': 'partial' if issues else 'complete', 'errorCount': len(issues),
        'sourceFileCount': report['fileCount'], 'processedFileCount': report['fileCount'] - len(issues),
        'failedFileCount': failed_count, 'excludedDataCount': len(excluded),
        'issues': ordered_issues[:issue_policy['MAX_ISSUES']],
        'truncated': len(issues) > issue_policy['MAX_ISSUES']}
    report_path = output / 'graphify-out' / 'atlas-chunks.json'
    report_path.write_text(json.dumps(report, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    return report


def main():
    """
    Read only explicit project/output paths and bounded provider batch settings.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project')
    parser.add_argument('output')
    parser.add_argument('--max-files', type=int, default=DEFAULT_MAX_FILES)
    parser.add_argument('--target-bytes', type=int, default=DEFAULT_TARGET_BYTES)
    arguments = parser.parse_args()
    # Match the Atlas launcher. Otherwise Graphify re-execs its bare CLI,
    # losing this worker's hooks when invoked directly outside pytest.
    os.environ.setdefault('PYTHONHASHSEED', '0')
    run_chunked(arguments.project, arguments.output, max_files=arguments.max_files,
                target_bytes=arguments.target_bytes)


if __name__ == '__main__':
    main()
