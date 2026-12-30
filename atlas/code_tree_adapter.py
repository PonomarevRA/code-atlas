"""Offline extraction through the native Code Tree provider."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading

from .analysis_diagnostics import attach_diagnostics
from .code_tree_diagnostics import MAX_ISSUES, input_issue, merge_native_errors
from .code_tree_csharp import enrich_csharp_generics
from .code_tree_formats import accepts_content, is_source, needs_probe, project_frame, source_encoding
from .code_tree_go import enrich_go_factories, may_have_go_factories
from .code_tree_incremental import (
    SourceRecord, base_snapshot, read_fenced_source, save_manifest, source_identity,
)
from .code_tree_java import enrich_java_overloads
from .code_tree_native import check_library, engine_digest, library_path, read_graph
from .code_tree_provider import active_engine
from .code_tree_reuse import GraphReadCache, projection_key
from .prepared_sources import SourceCapture, capture_session
from .project_file_inventory import project_file_inventory
from .semantic_process import analyzer_environment, discover_executable, outside_checkout
from .source_viewer import SourceError
from .sql_encodings import decode_legacy_sql

# Source checkouts can use older providers. Bundles and migrations need the current writer.
CURRENT_INDEX = 'CTI021'
_SUPPORTED_INDEXES = ('CTI010', 'CTI011', 'CTI012', 'CTI013', 'CTI014', 'CTI019', 'CTI020', CURRENT_INDEX)
# Qualify CLI and index together. A new reader format does not extend an already tested CLI.
_CLI_INDEXES = {
    '0.1.0': _SUPPORTED_INDEXES,
    '0.1.1': _SUPPORTED_INDEXES,
    '0.1.2': ('CTI021',),
    '0.1.3': ('CTI021',),
    '0.1.4': ('CTI021',),
    '0.1.5': ('CTI021',),
    # 0.1.6 aborts the entire stream on incomplete SQL literals in host code.
    '0.1.7': ('CTI021',),
}
_MAX_FILE = 16 * 1024 * 1024
_TIMEOUT = 600


class CodeTreeError(RuntimeError):
    """Extraction failed before a complete Atlas snapshot could be published."""


class _ReplayRequired(CodeTreeError):
    """An incremental worker needs inputs not retained in its source-free base."""


def executable(root: Path) -> str:
    """Require a trusted absolute binary outside the analyzed checkout."""
    managed = active_engine()
    value = str(managed.binary) if managed else os.environ.get('ATLAS_CODE_TREE_BIN')
    if value is None:
        found = discover_executable('code-tree')
        value = str(found) if found else ''
    if not value or not outside_checkout(value, root):
        raise CodeTreeError('Set ATLAS_CODE_TREE_BIN to an absolute executable outside the project, or add Code Tree to PATH')
    path = Path(value).expanduser().resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise CodeTreeError('Code Tree executable is unavailable')
    return str(path)


class _ExcludedInput(ValueError):
    """A candidate whose contents identify a different, unsupported file format."""


def _read_input(root: Path, path: Path) -> tuple[bytes, SourceRecord]:
    """Hash checkout bytes before preparing the native text frame."""
    data, identity = read_fenced_source(root, path, _MAX_FILE)
    if not accepts_content(path, data):
        raise _ExcludedInput('Not a Code Tree source')
    return data, SourceRecord(hashlib.sha256(data).hexdigest(), identity,
                              path.suffix == '.go' and may_have_go_factories(data))


def _source_frame(path: Path, raw: bytes) -> tuple[bytes, str | None]:
    """Keep native BOM handling. Only transcode a verified legacy SQL fallback."""
    if path.suffix == '.blend':
        return raw, None
    encoding = source_encoding(raw)
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        legacy = decode_legacy_sql(path, raw) if encoding == 'utf-8' else None
        if legacy is None:
            raise
        text, codec = legacy
        return text.encode('utf-8'), codec
    if '\0' in text or (encoding != 'utf-8' and len(text.encode('utf-8')) > _MAX_FILE):
        raise ValueError('non-text or oversized input')
    return raw, None


def has_code_inputs(inventory: dict, root: Path) -> bool:
    """Keep workbook-only folders offline when their only candidates are non-source data."""
    probes = []
    for name in inventory['files']:
        path = Path(name)
        if is_source(path):
            if not needs_probe(path):
                return True
            probes.append(path)
    # Avoid additional reads on mixed projects with unambiguous code.
    for path in probes:
        try:
            data, _ = read_fenced_source(root, path, _MAX_FILE)
        except (SourceError, ValueError, OSError):
            return True  # Preserve the normal pipeline's input diagnostics.
        if accepts_content(path, data):
            return True
    return False


def _send_files(stream, root: Path, inventory: dict, previous=None, *,
                capture: SourceCapture | None = None) -> tuple[dict, dict]:
    """Stream one scan and optionally retain all inputs after its final frame succeeds."""
    with capture_session(capture) as active:
        sources, diagnostics = _write_files(stream, root, inventory, previous, active)
        if active is not None:
            active._publish(root, diagnostics)
        return sources, diagnostics


def _write_files(stream, root: Path, inventory: dict, previous, capture: SourceCapture | None) -> tuple[dict, dict]:
    """Write inventory changes under root to the CLI stream and return the source manifest and diagnostics.

    Send settings first. If they changed since the previous manifest, replay dependent
    sources even when their own contents are unchanged.
    """
    previous = previous or {}
    sent = total = 0
    reused = read = read_bytes = 0
    configs = {name for name in inventory['files'] if project_frame(name)}
    # A deleted or unreadable configuration must also invalidate unchanged sources.
    prior_configs = {name for name in previous if project_frame(name)}
    settings_changed = bool(prior_configs - configs)
    sources, issues, go_files = {}, [], []
    transcoded = {}
    failed = 0
    stream.write(b'CTSTREAM1\n')
    deleted_settings = prior_configs - configs
    for name in sorted(deleted_settings):
        _delete(stream, name)
    for name in sorted(inventory['files'], key=lambda item: item not in configs):
        path = Path(name)
        if name not in configs and not is_source(path):
            continue
        if path.is_absolute() or '..' in path.parts or path.as_posix() != name:
            raise CodeTreeError('Invalid source inventory')
        key = name.encode('utf-8')
        try:
            if len(key) > 4096:
                raise ValueError('path too long')
            old = previous.get(name)
            if (old is not None and old.identity is not None and (name in configs or not settings_changed)
                    and source_identity(root, path) == old.identity):
                data, source = None, old
                reused += 1
            else:
                data, source = _read_input(root, path)
                frame, codec = _source_frame(path, data)
                if codec:
                    # Check the conversion again on subsequent scans, even if the
                    # system converter has changed or is no longer available.
                    source = SourceRecord(source.digest, None, source.go_factory)
                    transcoded[name] = codec
                read += 1
                read_bytes += len(data)
        except _ExcludedInput:
            continue
        except (SourceError, ValueError, OSError) as error:
            if name in prior_configs:
                settings_changed = True
                _delete(stream, name)
                deleted_settings.add(name)
            failed += 1
            if len(issues) < MAX_ISSUES:
                issues.append(input_issue(name, error))
            continue
        sources[name] = source
        if capture is not None:
            capture._add(root, name, data, source.digest)
        if source.go_factory:
            go_files.append(name)
        changed = old is None or source.digest != old.digest
        if changed and name in configs:
            settings_changed = True
        if data is None or (not changed and (name in configs or not settings_changed)):
            continue
        sent += 1
        total += len(frame)
        stream.write(f'PUT {len(key)} {len(frame)}\n'.encode('ascii'))
        stream.write(key)
        stream.write(frame)
    deleted = previous.keys() - sources.keys()
    for name in sorted(deleted - deleted_settings):
        _delete(stream, name)
    stream.write(b'END\n')
    partial = failed or inventory['truncated']
    transfer = dict(put=sent, deleted=len(deleted), unchanged=len(sources) - sent, sourceBytes=total,
                    settingsChanged=bool(previous) and settings_changed)
    source_scan = dict(reused=reused, read=read, readBytes=read_bytes)
    if transcoded:
        source_scan['transcodedSql'] = transcoded
    return sources, dict(transfer=transfer, sourceScan=source_scan, goFactoryFiles=go_files, version=1,
                        analysisStatus='partial' if partial else 'complete',
                        sourceFileCount=len(sources) + failed, processedFileCount=len(sources),
                        errorCount=failed, failedFileCount=failed, excludedDataCount=0,
                        issues=issues, truncated=failed > len(issues) or inventory['truncated'])


@contextmanager
def _worker(command, folder, *, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=_TIMEOUT):
    """Enforce a deadline even while the host is blocked on a pipe."""
    with subprocess.Popen(command, cwd=folder, env=analyzer_environment(), stdin=stdin,
                          stdout=stdout, stderr=subprocess.DEVNULL) as child:
        timer = threading.Timer(timeout, child.kill)
        timer.start()
        try:
            yield child
            status = child.wait()
            if status == 75 and command[1] == 'update':
                raise _ReplayRequired('Code Tree requires a fresh source stream')
            if status:
                raise CodeTreeError(f'Code Tree {command[1]} failed or timed out')
        except BrokenPipeError as error:
            raise CodeTreeError('Code Tree stopped reading input') from error
        finally:
            timer.cancel()
            if child.poll() is None:
                child.kill()


def detect_language(root: Path, fragment: str, context: str = '') -> dict:
    """Recognize a single string with the pilot CLI, without loading or updating a map."""
    command = [executable(root), 'detect-language']
    if context:
        command.extend(['--context', context])
    with tempfile.TemporaryDirectory(prefix='atlas-detect-') as work:
        with _worker(command, work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, timeout=5) as child:
            with child.stdin:
                child.stdin.write(fragment.encode('utf-8'))
            payload = child.stdout.read(1025)
            if len(payload) > 1024:
                raise CodeTreeError('Too much detection output')
    result = json.loads(payload)
    if not isinstance(result, dict) or set(result) != {'language', 'score', 'reason'}:
        raise CodeTreeError('Invalid detection fields')
    for field in ('language', 'reason'):
        if not isinstance(result[field], str) or not re.fullmatch('[a-z][a-z0-9_-]{0,63}', result[field]):
            raise CodeTreeError('Invalid detection label')
    if type(result['score']) is not int or not 0 <= result['score'] <= 100:
        raise CodeTreeError('Invalid detection score')
    return result


def _delete(stream, path: str) -> None:
    """Remove a former path, including the old half of a rename."""
    key = path.encode()
    stream.write(f'DEL {len(key)} 0\n'.encode('ascii'))
    stream.write(key)


def _extract(binary: str, root: Path, folder: Path, inventory: dict, base=None, previous=None,
             *, capture: SourceCapture | None = None) -> tuple[dict, dict]:
    """Create a new independent snapshot without mutating the last published one."""
    if base is None:
        command = [binary, 'stream', 'snapshot', '--semantic', '--infer', '--jobs', '4',
                   '--incremental', '--segmented']
    else:
        command = [binary, 'update', str(base), 'snapshot']
    with _worker(command, folder, stdin=subprocess.PIPE) as child:
        with child.stdin:
            # The graph build owns publication until the native worker and validation finish.
            sources, diagnostics = _write_files(child.stdin, root, inventory, previous, capture)
        if not sources:
            raise CodeTreeError('Code Tree found no readable supported files')
    return sources, diagnostics


def _version(binary: str, folder: Path) -> dict:
    """Probe the CLI in the isolated folder and return its version, ABI and index format.

    Raise CodeTreeError before sending source files if the reported format is unsupported.
    """
    with _worker([binary, '--version'], folder, stdout=subprocess.PIPE, timeout=10) as child:
        payload = child.stdout.read(4097)
        if len(payload) > 4096:
            raise CodeTreeError('Invalid Code Tree version output')
    info = json.loads(payload)
    if not isinstance(info, dict) or type(info.get('abi')) is not int:
        raise CodeTreeError('Unsupported Code Tree executable')
    version = info.get('version')
    if not isinstance(version, str) or info['abi'] != 1:
        raise CodeTreeError('Unsupported Code Tree executable')
    allowed = _CLI_INDEXES.get(version, ())
    # Only the explicit installer exercises stream, update and C API together.
    # Shell overrides and frozen builds retain the strict release allowlist.
    managed = active_engine()
    if managed and Path(binary) == managed.binary and re.fullmatch(r'0\.1\.(0|[1-9][0-9]*)', version):
        allowed = (CURRENT_INDEX,)
    if info.get('index') not in allowed:
        raise CodeTreeError('Unsupported Code Tree executable')
    return {'version': info['version'], 'abi': info['abi'], 'index': info.get('index')}


def check_installation() -> dict:
    """Validate the host pair at startup. Each build checks its own checkout boundary again."""
    with tempfile.TemporaryDirectory(prefix='atlas-ct-check-') as work:
        folder = Path(work)
        binary = executable(folder)
        info = _version(binary, folder)
        check_library(library_path(binary, folder))
        return info


def _check_coverage(graph: dict, hashes: dict, diagnostics: dict) -> None:
    """Validate file totals without treating parser error counts as distinct failed files."""
    meta = graph['metadata']['codeTree']
    providers = meta.get('providers')
    if not isinstance(providers, dict):
        raise CodeTreeError('Missing native coverage')
    files = errors = 0
    for counts in providers.values():
        if not isinstance(counts, dict) or any(
                type(counts.get(k)) is not int or counts[k] < 0 for k in ('files', 'errors')):
            raise CodeTreeError('Invalid native coverage')
        files += counts['files']
        errors += counts['errors']
    if files != len(hashes) or any(node['file'] not in hashes for node in graph['nodes']):
        raise CodeTreeError('Export is inconsistent with the input stream')
    diagnostics['nativeErrorCount'] = errors
    diagnostics['inputFailureCount'] = diagnostics['failedFileCount']
    diagnostics['errorCount'] += errors
    try:
        merge_native_errors(meta.get('diagnostics'), providers, hashes, diagnostics)
    except ValueError as error:
        raise CodeTreeError(str(error)) from error
    if (meta.get('inference') or {}).get('abstained'):
        diagnostics['analysisStatus'] = 'partial'


def build_graph(project_path: Path, output_parent: Path, *, inventory=None, previous_raw=None,
                read_cache: GraphReadCache | None = None, capture: SourceCapture | None = None) -> dict:
    """Build the graph, publishing any requested in-memory capture only on complete success."""
    with capture_session(capture) as active:
        try:
            return _build_graph(project_path, output_parent, inventory, previous_raw, read_cache, active)
        except _ReplayRequired:
            # The rejected update was in a private directory, now discarded. Never
            # combine files captured before this point with the new complete scan.
            if active is not None:
                active._restart_stream()
            graph = _build_graph(project_path, output_parent, inventory, None, read_cache, active)
            graph['metadata']['integration']['replayed'] = True
            return graph


def _build_graph(project_path, output_parent, inventory, previous_raw, read_cache, capture) -> dict:
    """Translate a private native snapshot and publish its compact CTG only after validation."""
    root, output = project_path.resolve(strict=True), output_parent.resolve()
    if not root.is_dir() or output.is_relative_to(root):
        raise CodeTreeError('Expected a project directory and separate Atlas storage')
    generation = read_cache.begin() if read_cache is not None else None
    binary = executable(root)
    if inventory is None:
        inventory = project_file_inventory(root, large=True)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        folder = Path(temporary)
        integration = _version(binary, folder)
        library = library_path(binary, root)
        # A parser upgrade can change facts while preserving the disk and C API versions.
        engine = engine_digest(binary, library)
        integration['engineFingerprint'] = engine.hex()
        base, previous = base_snapshot(previous_raw, output, root, engine=engine)
        sources, diagnostics = _extract(binary, root, folder, inventory, base, previous, capture=capture)
        hashes = {name: source.digest for name, source in sources.items()}
        integration.update(reader='c-api', mode='update' if base else 'stream',
                           transfer=diagnostics.pop('transfer'), sourceScan=diagnostics.pop('sourceScan'))
        snapshot = folder / 'snapshot'
        restored = None
        if read_cache is not None:
            # This directory is private until rename. Reuse requires a byte-identical
            # native result even when the incremental manifest reports no changes.
            stamp = save_manifest(snapshot, root, sources, engine=engine)
            key = projection_key(stamp, binary, library, integration, inventory)
            transfer = integration['transfer']
            if base and not (transfer['put'] or transfer['deleted'] or transfer['settingsChanged']):
                restored = read_cache.read(key)
        if restored is not None:
            graph, java_sites, csharp_sites = restored
        else:
            java_sites, csharp_sites = [], []
            graph = read_graph(library, snapshot, java_sites=java_sites, csharp_sites=csharp_sites)
            if read_cache is not None:
                cache_commit = read_cache.stage(generation, key, graph, java_sites, csharp_sites)
        target = output / 'code-tree' / 'graph.ctg'
        graph['metadata'].update(rawGraphPath=str(target), sourceFileHashes=hashes, integration=integration,
                                 inventoryTruncated=inventory['truncated'], inventoryFiles=len(inventory['files']))
        _check_coverage(graph, hashes, diagnostics)
        from .code_tree_files import complete_file_facts
        complete_file_facts(graph, root, hashes)
        enrich_java_overloads(graph, root, hashes, java_sites)
        enrich_csharp_generics(graph, root, hashes, csharp_sites)
        enrich_go_factories(graph, root, hashes, diagnostics.pop('goFactoryFiles'))
        attach_diagnostics(graph, diagnostics)
        if read_cache is None:
            save_manifest(snapshot, root, sources, engine=engine)
        snapshot.rename(target.parent)
        if read_cache is not None and restored is None:
            cache_commit()
    if capture is not None:
        capture._publish(root, graph['metadata']['analysisDiagnostics'])
    return graph


def query_snapshot(store, project_id, snapshot_id, question, node_id):
    """Serve legacy HTTP consumers through the same revision checks as Atlas MCP."""
    from .graph_context import GraphContextError
    from .store import StoreError

    if node_id is None:
        result = store.search_project_nodes(project_id, snapshot_id, question, limit=12, compact=True)
        tools = ['search_nodes']
    else:
        try:
            result = store.graph_context_snapshot(project_id, node_id, snapshot_id, 'both', limit=20)
        except GraphContextError as error:
            raise StoreError(str(error), error.status) from error
        tools = ['get_neighbors']
    store.assert_snapshot(project_id, snapshot_id)
    return {'text': json.dumps(result, ensure_ascii=False, indent=2)[:32000],
            'provider': 'Atlas · Code Tree', 'tools': tools, 'snapshotId': snapshot_id}
