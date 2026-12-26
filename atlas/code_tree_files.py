"""Complete file anchors and static Python import sites missing in native snapshots."""
import ast
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from .architecture_facts import _module_name, python_import_names, resolve_python_imports
from .source_viewer import SourceError, _read_regular_file


@lru_cache(maxsize=1024)
def _imports(root, file, digest):
    """Cache lexical names only. Newly added modules must be resolved against the new inventory."""
    data = _read_regular_file(root, Path(file), 1 << 20)
    if sha256(data).hexdigest() != digest or b'import' not in data:
        return ()
    tree = ast.parse(data.decode('utf-8-sig'), filename=file)
    names = python_import_names(file, tree)
    if len(names) > 512 or sum(len(name) for name, _ in names) > 16384:
        return ()
    return tuple(sorted(names))


def _add_python_imports(graph, root, hashes, files):
    """Publish file-to-file imports independently of calls or runtime module loading."""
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
    for file, source in files.items():
        try:
            names = _imports(root, file, hashes[file])
        except (OSError, SourceError, SyntaxError, ValueError, RecursionError, OverflowError):
            continue
        for target, line in resolve_python_imports(names, file, modules):
            key = source, files[target], f'L{line}'
            if key in found:
                continue
            found.add(key)
            graph['edges'].append({
                'source': source, 'target': files[target], 'relation': 'python-import',
                'source_file': file, 'source_location': key[2], 'confidence': 'EXTRACTED',
                'evidence': {'kind': 'python-import', 'line': line,
                             'sourceHash': hashes[file], 'targetHash': hashes[target]},
            })
            added += 1
            if added >= 100000:
                graph['metadata']['pythonImportsTruncated'] = True
                return


def complete_file_facts(graph, root, hashes):
    """Give scanned language-mod inputs an address even when no symbol was extracted."""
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
    if len(files) > 1:
        _add_python_imports(graph, root, hashes, files)
    graph['metadata'].update(nodeCount=len(graph['nodes']), edgeCount=len(graph['edges']))
