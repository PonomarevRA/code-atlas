"""Offline Code Tree extraction for the Atlas pilot, with no Graphify fallback."""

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
from .code_tree_csharp import enrich_csharp_generics
from .code_tree_go import enrich_go_factories, may_have_go_factories
from .code_tree_incremental import base_snapshot, project_frame, save_manifest
from .code_tree_java import enrich_java_overloads
from .code_tree_native import check_library, library_path, read_graph
from .project_file_inventory import project_file_inventory
from .semantic_process import analyzer_environment, outside_checkout
from .source_viewer import SourceError, _read_regular_file

# Deliberate source selection. Inference must never sweep arbitrary data or credentials.
_SUFFIXES = frozenset("""
c h cc cpp cxx hpp hxx hh inc m mm metal cs fs fsx vb java kt kts scala groovy dart
go rs swift py pyi rb php pl pm lua luau erl hrl ex exs jl r clj cljs scm rkt lisp
js jsx mjs cjs ts tsx mts cts vue svelte css scss html htm sh bash zsh ps1 sql graphql
gql abap bsl os 1c asm s nasm masm ll llvm il cil ilasm wat wast zig nim v sv svh vhd vhdl ino pio dts dtsi
lean agda idr rt mlir dasm jit jitasm jitdisasm
sol vy move cairo tact fc tex latex ltx sty cls bib typ adoc rst org md mdx yaml yml toml xml xslt
xsl xq xquery g4 y l lex peg lark ebnf liquid jinja jinja2 hbs antt rattle regex
csproj fsproj vbproj vcxproj props targets proj cmake gradle sln
""".split())
_NAMES = {'CMakeLists.txt', 'tsconfig.json', 'compile_commands.json', 'platformio.ini', 'APKBUILD'}
_SUPPORTED_INDEXES = ('CTI010', 'CTI014', 'CTI019')
_MAX_FILE = 16 * 1024 * 1024
_TIMEOUT = 600


class CodeTreeError(RuntimeError):
    """Extraction failed before a complete Atlas snapshot could be published."""


def selected_provider() -> str:
    """Capture the host selection once when opening a project store."""
    choice = os.environ.get('ATLAS_GRAPH_PROVIDER', 'graphify')
    if choice not in ('graphify', 'code-tree'):
        raise ValueError('ATLAS_GRAPH_PROVIDER must be graphify or code-tree')
    return choice


def executable(root: Path) -> str:
    """Require a trusted absolute binary outside the analyzed checkout."""
    value = os.environ.get('ATLAS_CODE_TREE_BIN', '')
    if not value or not outside_checkout(value, root):
        raise CodeTreeError('Set ATLAS_CODE_TREE_BIN to an absolute executable outside the project')
    path = Path(value).expanduser().resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise CodeTreeError('Code Tree executable is unavailable')
    return str(path)


def _read_input(root: Path, path: Path) -> bytes:
    """Check the same raw bytes that will be hashed and sent to CTSTREAM1."""
    data = _read_regular_file(root, path, _MAX_FILE)
    if data.startswith((b'\xff\xfe\0\0', b'\0\0\xfe\xff')):
        encoding = 'utf-32'
    elif data.startswith((b'\xff\xfe', b'\xfe\xff')):
        encoding = 'utf-16'
    else:
        encoding = 'utf-8'
    text = data.decode(encoding)
    if '\0' in text or (encoding != 'utf-8' and len(text.encode('utf-8')) > _MAX_FILE):
        raise ValueError('non-text or oversized input')
    return data


def _is_source(path: Path) -> bool:
    """Return whether the inventory path names an eligible Code Tree source.

    Only the compound suffix .jit.txt opts a text file into JIT analysis.
    """
    return path.name in _NAMES or path.suffix.lower()[1:] in _SUFFIXES or path.name.endswith('.jit.txt')


def _send_files(stream, root: Path, inventory: dict, previous=None) -> tuple[dict, dict]:
    """Write inventory changes under root to the CLI stream and return the source manifest and diagnostics.

    Send settings first. If they changed since the previous manifest, replay dependent
    sources even when their own contents are unchanged.
    """
    previous = previous or {}
    sent = total = 0
    configs = {name for name in inventory['files'] if project_frame(name)}
    # A deleted or unreadable configuration must also invalidate unchanged sources.
    prior_configs = {name for name in previous if project_frame(name)}
    settings_changed = bool(prior_configs - configs)
    hashes, issues, go_files = {}, [], []
    failed = 0
    stream.write(b'CTSTREAM1\n')
    deleted_settings = prior_configs - configs
    for name in sorted(deleted_settings):
        _delete(stream, name)
    for name in sorted(inventory['files'], key=lambda item: item not in configs):
        path = Path(name)
        if name not in configs and not _is_source(path):
            continue
        if path.is_absolute() or '..' in path.parts or path.as_posix() != name:
            raise CodeTreeError('Invalid source inventory')
        key = name.encode('utf-8')
        try:
            if len(key) > 4096:
                raise ValueError('path too long')
            data = _read_input(root, path)
        except (SourceError, ValueError, OSError):
            if name in prior_configs:
                settings_changed = True
                _delete(stream, name)
                deleted_settings.add(name)
            failed += 1
            if len(issues) < 100:
                issues.append({'path': name, 'code': 'CODE_TREE_INPUT',
                               'nodeId': 'ct-error:' + hashlib.sha256(key).hexdigest(),
                               'message': 'Файл недоступен, превышает лимит или имеет неверную кодировку.'})
            continue
        hashes[name] = hashlib.sha256(data).hexdigest()
        if name.endswith('.go') and may_have_go_factories(data):
            go_files.append(name)
        changed = hashes[name] != previous.get(name)
        if changed and name in configs:
            settings_changed = True
        if not changed and (name in configs or not settings_changed):
            continue
        sent += 1
        total += len(data)
        stream.write(f'PUT {len(key)} {len(data)}\n'.encode('ascii'))
        stream.write(key)
        stream.write(data)
    deleted = previous.keys() - hashes.keys()
    for name in sorted(deleted - deleted_settings):
        _delete(stream, name)
    stream.write(b'END\n')
    partial = failed or inventory['truncated']
    transfer = dict(put=sent, deleted=len(deleted), unchanged=len(hashes) - sent, sourceBytes=total,
                    settingsChanged=bool(previous) and settings_changed)
    return hashes, dict(transfer=transfer, goFactoryFiles=go_files, version=1,
                        analysisStatus='partial' if partial else 'complete',
                        sourceFileCount=len(hashes) + failed, processedFileCount=len(hashes),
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
            if child.wait():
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


def _extract(binary: str, root: Path, folder: Path, inventory: dict, base=None, previous=None) -> tuple[dict, dict]:
    """Create a new independent snapshot without mutating the last published one."""
    if base is None:
        command = [binary, 'stream', 'snapshot', '--semantic', '--infer', '--jobs', '4',
                   '--incremental', '--segmented']
    else:
        command = [binary, 'update', str(base), 'snapshot']
    with _worker(command, folder, stdin=subprocess.PIPE) as child:
        with child.stdin:
            hashes, diagnostics = _send_files(child.stdin, root, inventory, previous)
        if not hashes:
            raise CodeTreeError('Code Tree found no readable supported files')
    return hashes, diagnostics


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
    if (info.get('version'), info['abi']) != ('0.1.0', 1) or info.get('index') not in _SUPPORTED_INDEXES:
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
    if errors:
        # One file can produce multiple errors. CTG1 reports totals per provider only.
        diagnostics.update(analysisStatus='partial', failedFileCount=None, processedFileCount=None)
    if (meta.get('inference') or {}).get('abstained'):
        diagnostics['analysisStatus'] = 'partial'


def build_graph(project_path: Path, output_parent: Path, *, inventory=None, previous_raw=None) -> dict:
    """Translate a private native snapshot and publish its compact CTG only after validation."""
    root, output = project_path.resolve(strict=True), output_parent.resolve()
    if not root.is_dir() or output.is_relative_to(root):
        raise CodeTreeError('Expected a project directory and separate Atlas storage')
    binary = executable(root)
    if inventory is None:
        inventory = project_file_inventory(root, large=True)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        folder = Path(temporary)
        integration = _version(binary, folder)
        library = library_path(binary, root)
        # Identical index versions can describe different facts after a parser update.
        with open(binary, 'rb') as cli:
            engine = hashlib.file_digest(cli, 'sha256').digest()
        base, previous = base_snapshot(previous_raw, output, root, engine=engine)
        hashes, diagnostics = _extract(binary, root, folder, inventory, base, previous)
        integration.update(reader='c-api', mode='update' if base else 'stream',
                           transfer=diagnostics.pop('transfer'))
        java_sites, csharp_sites = [], []
        graph = read_graph(library, folder / 'snapshot', java_sites=java_sites, csharp_sites=csharp_sites)
        target = output / 'code-tree' / 'graph.ctg'
        graph['metadata'].update(rawGraphPath=str(target), sourceFileHashes=hashes, integration=integration,
                                 inventoryTruncated=inventory['truncated'], inventoryFiles=len(inventory['files']))
        _check_coverage(graph, hashes, diagnostics)
        enrich_java_overloads(graph, root, hashes, java_sites)
        enrich_csharp_generics(graph, root, hashes, csharp_sites)
        enrich_go_factories(graph, root, hashes, diagnostics.pop('goFactoryFiles'))
        attach_diagnostics(graph, diagnostics)
        save_manifest(folder / 'snapshot', root, hashes, engine=engine)
        (folder / 'snapshot').rename(target.parent)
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
