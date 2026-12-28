"""Complete file anchors and static Python import sites missing in native snapshots."""
import ast
from codecs import BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from .analysis_diagnostics import PythonImportCoverage
from .architecture_facts import _module_name, python_import_names, resolve_python_imports
from .source_viewer import SourceError, _read_regular_file


@lru_cache(maxsize=1024)
def _imports(root, file, digest):
    """Return sorted name/line pairs and an optional limit code for a verified source digest.

    Cache only source-local facts. Targets must be resolved against each new inventory.
    Reads or digest mismatches raise SourceError so a later scan can retry.
    """
    data = _read_regular_file(root, Path(file), 1 << 20)
    if sha256(data).hexdigest() != digest:
        # A transient mismatch must not poison the cache for the expected digest.
        raise SourceError('Python import source changed', 409)
    # UTF-32 LE starts with the same two bytes as UTF-16 LE.
    if data.startswith((BOM_UTF16_LE, BOM_UTF16_BE, BOM_UTF32_BE)):
        return (), 'UNSUPPORTED_ENCODING'
    if b'import' not in data:
        return (), None
    tree = ast.parse(data.decode('utf-8-sig'), filename=file)
    names = python_import_names(file, tree)
    if len(names) > 512:
        return (), 'NAME_LIMIT'
    if sum(len(name) for name, _ in names) > 16384:
        return (), 'NAME_LENGTH_LIMIT'
    return tuple(sorted(names)), None


def _file_imports(root, file, digest):
    """Read a project file at its expected digest and return lexical sites or one safe reason."""
    try:
        return _imports(root, file, digest)
    except SourceError as error:
        reason = {413: 'FILE_SIZE_LIMIT', 409: 'SOURCE_CHANGED'}
        return (), reason.get(error.status, 'SOURCE_UNAVAILABLE')
    except OSError:
        return (), 'SOURCE_UNAVAILABLE'
    except UnicodeDecodeError:
        return (), 'UNSUPPORTED_ENCODING'
    except SyntaxError:
        return (), 'SYNTAX_ERROR'
    except ValueError:
        return (), 'INVALID_IMPORT'
    except (RecursionError, OverflowError):
        return (), 'PARSE_LIMIT'


def _add_python_imports(graph, root, hashes, files):
    """Add static imports between file IDs and attach a report to the graph in place.

    Resolve only within the hashed inventory. Retain native sites and the first 100,000
    distinct additional edges, counting skipped source files separately.
    """
    coverage = PythonImportCoverage()
    modules = {}
    for file in files:
        name = _module_name(file)
        if name:
            modules[name] = file if name not in modules else None
    found = set()
    for edge in graph['edges']:
        if edge['relation'] in ('imports', 'python-import'):
            found.add((edge['source'], edge['target'], edge.get('source_location')))
    added = 0
    exhausted = False
    for file, source in files.items():
        if exhausted:
            coverage.record(file, source, 'NOT_SCANNED')
            continue
        names, reason = _file_imports(root, file, hashes[file])
        if reason:
            coverage.record(file, source, reason)
            continue
        for target, line in resolve_python_imports(names, file, modules):
            key = source, files[target], f'L{line}'
            if key in found:
                continue
            # Exactly 100,000 additions fit. Only a further distinct site proves a loss.
            if added >= 100_000:
                coverage.record(file, source, 'EDGE_LIMIT')
                graph['metadata']['pythonImportsTruncated'] = True
                exhausted = True
                break
            found.add(key)
            graph['edges'].append({
                'source': source, 'target': files[target], 'relation': 'python-import',
                'source_file': file, 'source_location': key[2], 'confidence': 'EXTRACTED',
                'evidence': {'kind': 'python-import', 'line': line,
                             'sourceHash': hashes[file], 'targetHash': hashes[target]},
            })
            added += 1
    diagnostics = graph['metadata'].setdefault('analysisDiagnostics', {})
    diagnostics['relationCoverage'] = coverage.summary()


def complete_file_facts(graph, root, hashes):
    """Add missing file anchors and record Python import coverage for the hashed input files."""
    pending = {path for path in hashes if path.lower().endswith(('.hrl', '.tf', '.hcl', '.py'))}
    if not pending:
        return
    files = {}
    for node in graph['nodes']:
        file = node['file']
        if node['kind'] == 'file' and file in pending:
            pending.remove(file)
            if file.endswith('.py'):
                files[file] = node['id']
    for file in sorted(pending):
        identifier = 'atlas-file:' + sha256(file.encode()).hexdigest()[:24]
        graph['nodes'].append({
            'id': identifier, 'file': file, 'kind': 'file', 'label': Path(file).name,
            'file_type': 'code', 'name': file, 'line': 1, 'column': 1, 'community': None,
            'provider': 'atlas-inventory', 'sourceHash': hashes[file],
        })
        if file.endswith('.py'):
            files[file] = identifier
    if files:
        _add_python_imports(graph, root, hashes, files)
    graph['metadata'].update(nodeCount=len(graph['nodes']), edgeCount=len(graph['edges']))
