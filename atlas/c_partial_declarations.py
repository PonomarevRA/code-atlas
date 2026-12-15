"""Recover isolated lexical C definitions after the provider has finished linking."""

from hashlib import sha256
from pathlib import Path
import re

from .flow_languages.cpp_support.declarations import function_declarator
from .project_scopes import _safe_captured_path
from .source_viewer import MAX_SOURCE_BYTES, SourceError, _read_regular_file

MAX_FILES = 4096
MAX_BYTES = 128 * 1024 * 1024
MAX_DEFINITIONS = 32768
_NAME = re.compile(rb'[A-Za-z_]\w{0,127}')


def _definitions(root):
    """Only descend through translation-unit and conditional compilation boundaries."""
    pending = [root]
    while pending:
        node = pending.pop()
        if node.is_error or node.is_missing:
            continue
        if node.type in {'translation_unit', 'preproc_if', 'preproc_ifdef', 'preproc_else', 'preproc_elif'}:
            pending.extend(reversed(node.named_children))
        elif node.type == 'function_definition' and not node.has_error:
            decl = function_declarator(node)
            name = decl.child_by_field_name('declarator') if decl else None
            if name and name.type == 'identifier' and _NAME.fullmatch(name.text):
                yield name.text.decode('ascii'), name.start_point, node.end_point.row + 1


def _recover_file(root, entry, parser):
    """Read only the captured bytes and emit no calls or active-branch claims."""
    path = entry['file']
    if not _safe_captured_path(path):
        return
    try:
        source = _read_regular_file(root, Path(path), MAX_SOURCE_BYTES)
    except (SourceError, OSError):
        return
    if len(source) != entry['bytes'] or sha256(source).hexdigest() != entry['sha256'] or b'\0' in source:
        return
    tree = parser.parse(source)
    if not tree.root_node.has_error:
        return
    for name, point, end in _definitions(tree.root_node):
        line, column = point.row + 1, point.column + 1
        key = sha256(f'{path}\0{line}\0{column}\0{name}'.encode()).hexdigest()
        yield {'id': 'partial-c:' + key, 'kind': 'symbol', 'label': name + '()', 'file': path,
               'line': line, 'endLine': end, 'byteColumn': column, 'sourceHash': entry['sha256'],
               'sourceKind': 'partial-c-definition', 'runtimeStatus': 'unknown',
               'description': 'Объявление из файла с ошибками разбора. Связи и условия сборки не проверены.'}


def _publish_counts(metadata, counts, limited):
    """Keep both the bounded issue list and aggregate coverage honest."""
    diagnostics = metadata['chunkAnalysis']['analysisDiagnostics']
    diagnostics['partialCDefinitions'] = {'files': len(counts), 'definitions': sum(counts.values()),
                                          'truncated': limited, 'scope': 'declarations-only'}
    for issue in diagnostics['issues']:
        count = counts.get(issue['path'])
        if count:
            issue['recoveredMemberCount'] = count
            issue['message'] = f'Разбор C неполный. Сохранено объявлений без связей — {count}.'


def _parser():
    """External Graphify interpreters can have bindings absent from the Atlas host."""
    try:
        from tree_sitter import Language, Parser
        import tree_sitter_c
        return Parser(Language(tree_sitter_c.language()))
    except (ImportError, OSError, TypeError, ValueError, AttributeError):
        return None


def recover_c_definitions(graph, root):
    """Use validated inventory positions even beyond the UI diagnostic sample, within fixed budgets."""
    metadata = graph['metadata']
    report = metadata['chunkAnalysis']
    entries = report.get('sourceFiles', [])
    counts = {}
    parser = None
    used = visited = added = 0
    limited = False
    for index in report.get('parseErrorIndices', []):
        entry = entries[index]
        if not entry['file'].lower().endswith('.c'):
            continue
        if visited >= MAX_FILES or added >= MAX_DEFINITIONS or used + entry['bytes'] > MAX_BYTES:
            limited = True
            break
        if entry['bytes'] > MAX_SOURCE_BYTES:
            limited = True
            continue
        if parser is None:
            parser = _parser()
            if parser is None:
                limited = True
                break
            ids = {node['id'] for node in graph['nodes']}
        used += entry['bytes']
        visited += 1
        for node in _recover_file(root, entry, parser):
            if added >= MAX_DEFINITIONS:
                limited = True
                break
            if node['id'] in ids:
                raise ValueError('Conflicting partial C definition identity')
            ids.add(node['id'])
            graph['nodes'].append(node)
            counts[node['file']] = counts.get(node['file'], 0) + 1
            added += 1
    if visited or limited:
        _publish_counts(metadata, counts, limited)
