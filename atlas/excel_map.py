"""Optional offline Excel input for project maps, separate from the Code Tree stream."""

from pathlib import Path

from .documents.providers import resolve_provider
from .excel_projection import project_workbook
from .source_viewer import _read_regular_file

_MAX_BOOKS = 64
_MAX_BYTES = 64 * 1024 * 1024
_MAX_NODES = 100_000
_MAX_EDGES = 300_000
_BOOK_LIMITS = {'max_source_bytes': 16 * 1024 * 1024, 'max_expanded_bytes': 48 * 1024 * 1024,
                'max_zip_entries': 4096, 'max_xml_elements': 700_000, 'max_text_bytes': 8 * 1024 * 1024}


def workbook_graph(inventory):
    """Start an Excel-only snapshot without inventing native code files or a CTG."""
    diagnostics = dict(analysisStatus='partial' if inventory['truncated'] else 'complete',
                       sourceFileCount=0, processedFileCount=0, failedFileCount=0,
                       excludedDataCount=0, errorCount=0, issues=[], truncated=inventory['truncated'])
    return {'nodes': [], 'edges': [], 'metadata': {
        'provider': 'Excel', 'mode': 'excel', 'rawGraphPath': None, 'sourceFileHashes': {},
        'inventoryFiles': len(inventory['files']), 'inventoryTruncated': inventory['truncated'],
        'analysisDiagnostics': diagnostics,
    }}


def _workbooks(inventory):
    """Select project-relative XLSX paths, excluding Excel's temporary owner files."""
    for name in inventory['files']:
        path = Path(name)
        if path.suffix.lower() != '.xlsx' or path.name.startswith('~$'):
            continue
        if path.is_absolute() or '..' in path.parts or path.as_posix() != name:
            raise ValueError('Invalid workbook inventory path')
        yield name


def _parse(source, file):
    """Reuse the captured bytes for validation and parsing without staging a workbook on disk."""
    provider = resolve_provider(file)
    tree = provider.parse_bytes(source, Path(file).name, dict(_BOOK_LIMITS))
    if 'xlsx_missing_worksheet' in tree['coverage']['reasonCodes']:
        raise ValueError('xlsx_missing_worksheet')
    nodes, edges = project_workbook(file, tree)
    return nodes, edges, tree['coverage']['formulaStats']


def add_workbooks(graph, root, inventory):
    """Attach complete workbook projections to a fresh graph within project budgets.

    Read each file with the source reader's no-symlink policy. A bad workbook
    cannot discard code or leave dangling cells. Fail an Excel-only build with
    no valid workbook, preserving the previous revision in the store.
    """
    metadata = graph['metadata']
    files = list(_workbooks(inventory))
    report = dict(files=len(files), processed=0, failed=0, skipped=0, nodes=0, edges=0,
                  formulas=0, dependencies=0, partialFormulas=0, warnings=[], evaluated=False)
    remaining = _MAX_BYTES
    for index, file in enumerate(files):
        if index >= _MAX_BOOKS or remaining <= 0 or report['nodes'] >= _MAX_NODES or report['edges'] >= _MAX_EDGES:
            report['skipped'] = len(files) - index
            break
        try:
            source = _read_regular_file(root, Path(file), min(remaining, _BOOK_LIMITS['max_source_bytes']))
            remaining -= len(source)
            nodes, edges, stats = _parse(source, file)
        except Exception as error:
            # Provider errors may contain workbook contents. Publish only a safe category.
            report['failed'] += 1
            report['warnings'].append({'file': file, 'code': 'XLSX_READ', 'type': type(error).__name__})
            continue
        if report['nodes'] + len(nodes) > _MAX_NODES or report['edges'] + len(edges) > _MAX_EDGES:
            report['skipped'] += 1
            report['warnings'].append({'file': file, 'code': 'XLSX_GRAPH_LIMIT'})
            continue
        graph['nodes'].extend(nodes)
        graph['edges'].extend(edges)
        report['processed'] += 1
        report['nodes'] += len(nodes)
        report['edges'] += len(edges)
        for key in ('formulas', 'dependencies', 'partialFormulas'):
            report[key] += stats[key]
    if metadata.get('provider') == 'Excel' and not report['processed']:
        if files:
            raise ValueError('Не удалось разобрать книги Excel. Проверьте формат и размер файлов .xlsx.')
        raise ValueError('В проекте нет поддерживаемых исходников или книг .xlsx.')
    if metadata.get('provider') == 'Code Tree':
        metadata['mode'] = 'code-and-excel'
    metadata.update(excel=report, nodeCount=len(graph['nodes']), edgeCount=len(graph['edges']))
    metadata['programNodeCount'] = len(graph['nodes']) - metadata.get('diagnosticNodeCount', 0)
    diagnostics = metadata['analysisDiagnostics']
    for field, value in (('sourceFileCount', len(files)), ('processedFileCount', report['processed']),
                         ('failedFileCount', report['failed']), ('errorCount', report['failed']),
                         ('excludedDataCount', report['skipped'])):
        diagnostics[field] = diagnostics.get(field, 0) + value
    if report['failed'] or report['skipped'] or report['partialFormulas']:
        diagnostics['analysisStatus'] = 'partial'
