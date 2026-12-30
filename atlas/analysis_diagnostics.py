"""Diagnostic facts are separate from program declarations and executable relationships."""

from collections import Counter
from copy import deepcopy
from pathlib import PurePosixPath
import re


_IMPORT_REASONS = {
    'FILE_SIZE_LIMIT': 'Файл больше 1 МиБ.',
    'NAME_LIMIT': 'В файле больше 512 сочетаний имени импорта и номера строки.',
    'NAME_LENGTH_LIMIT': 'Суммарная длина имён импорта превышает 16 384 символа.',
    'EDGE_LIMIT': 'Достигнут предел в 100 000 добавленных связей.',
    'NOT_SCANNED': 'Импорты не проверены после достижения предела в 100 000 связей.',
    'SOURCE_CHANGED': 'Содержимое файла изменилось после чтения исходников.',
    'SOURCE_UNAVAILABLE': 'Не удалось прочитать исходный файл.',
    'UNSUPPORTED_ENCODING': 'Для разбора импортов требуется UTF-8.',
    'SYNTAX_ERROR': 'Синтаксическая ошибка помешала разобрать файл.',
    'INVALID_IMPORT': 'Не удалось определить модуль относительно корня проекта.',
    'PARSE_LIMIT': 'Превышены возможности синтаксического анализатора.',
}


class PythonImportCoverage:
    """Count each affected file once and keep a bounded sample separate from parser failures."""

    def __init__(self):
        """Start a fresh report for this snapshot, even when names come from the cache."""
        self.counts = Counter()
        self.issues = []

    def record(self, file, source_id, code):
        """Count one omission by reason and sample the affected file with its graph ID."""
        self.counts[code] += 1
        if len(self.issues) < 8:
            shortened = len(file) > 160
            path = '…' + file[-159:] if shortened else file
            self.issues.append(dict(file=path, fileTruncated=shortened, sourceNodeId=source_id, code=code,
                                    message=_IMPORT_REASONS[code]))

    def summary(self):
        """Return a bounded report of unchecked files. The number of missing edges is unknown."""
        affected = sum(self.counts.values())
        coverage = dict(relation='python-import', status='partial' if affected else 'complete',
                        scope='static imports between unambiguous .py modules in the input inventory',
                        affectedFileCount=affected, reasonCounts=dict(self.counts),
                        issues=self.issues, truncated=affected > len(self.issues))
        if affected:
            coverage['message'] = ('Импорты Python извлечены частично. '
                                   'Отсутствие связи не доказывает отсутствие зависимости.')
        return coverage


def safe_file_path(path):
    """Accept only printable, portable, checkout-relative source names from a snapshot."""
    if not isinstance(path, str) or not 0 < len(path) <= 4096 or not path.isprintable():
        return False
    relative = PurePosixPath(path)
    return bool(relative.parts and not relative.is_absolute() and '..' not in relative.parts
                and ':' not in path and '\\' not in path and relative.as_posix() == path)


def file_coordinate(path):
    """Keep display paths bounded and distinguish a suffix from an actionable full path."""
    if len(path) > 200:
        return {'path': '…' + path[-199:], 'pathTruncated': True}
    return {'path': path}


def valid_issue_code(code):
    """Accept only the provider protocol's bounded machine codes."""
    return isinstance(code, str) and re.fullmatch('[A-Z][A-Z0-9_]{0,63}', code) is not None


def consistent_file_counts(diagnostics):
    """Require an exhaustive partition of detected files before interpreting missing issues."""
    failed = diagnostics.get('failedFileCount')
    deferred = diagnostics.get('excludedDataCount')
    processed = diagnostics.get('processedFileCount')
    total = diagnostics.get('sourceFileCount')
    counts = failed, deferred, processed, total
    return (all(type(count) is int and count >= 0 for count in counts)
            and failed + deferred + processed == total
            and diagnostics.get('analysisStatus') in ('complete', 'partial'))


def issue_sample(diagnostics):
    """Project a small set of actionable file coordinates without worker errors or source text."""
    if diagnostics.get('analysisStatus') != 'partial':
        return {}
    rows = diagnostics.get('issues') or []
    if not isinstance(rows, list):
        return {'issues': [], 'issuesTruncated': True}
    issues = []
    for row in rows[:8]:
        if not isinstance(row, dict) or not safe_file_path(row.get('path')):
            continue
        path, code, node_id = row['path'], row.get('code'), row.get('nodeId')
        if not valid_issue_code(code):
            continue
        if not isinstance(node_id, str) or not re.fullmatch(r'(ct-error|atlas-analysis-error):[0-9a-f]{64}', node_id):
            continue
        item = {**file_coordinate(path), 'code': code, 'nodeId': node_id}
        if valid_issue_code(row.get('reason')):
            item['reason'] = row['reason']
        if type(row.get('byteOffset')) is int and 0 <= row['byteOffset'] <= 2**31 - 1:
            item['byteOffset'] = row['byteOffset']
        for key in ('line', 'column', 'count'):
            if type(row.get(key)) is int and 0 < row[key] <= 2**31 - 1:
                item[key] = row[key]
        if row.get('excludedData') is True:
            item['excludedData'] = True
        issues.append(item)
    truncated = bool(diagnostics.get('truncated')) or len(issues) < len(rows)
    if not consistent_file_counts(diagnostics) or diagnostics.get('nativeDetails') == 'unavailable':
        truncated = True
    elif len(issues) != diagnostics['failedFileCount'] + diagnostics['excludedDataCount']:
        truncated = True
    return {'issues': issues, 'issuesTruncated': truncated}


def diagnostic_summary(graph: dict) -> dict:
    """
    Separate detected-file extraction from deferred data before response budgeting.

    Args:
        graph: Published snapshot containing optional analysisDiagnostics metadata.
    Returns:
        Original overall status and counters plus bounded extraction/data coverage.
        Deferred data never becomes analyzed; legacy or inconsistent counts stay unknown.
    """
    diagnostics = graph.get('metadata', {}).get('analysisDiagnostics') or {}
    coverage = {key: diagnostics[key] for key in
                ('sourceFileCount', 'processedFileCount', 'failedFileCount', 'excludedDataCount', 'truncated')
                if key in diagnostics}
    coverage.update(issue_sample(diagnostics))
    failed, deferred = diagnostics.get('failedFileCount'), diagnostics.get('excludedDataCount')
    if consistent_file_counts(diagnostics):
        # A deferred data report is not a failed code parser, and is not analyzed data.
        # Keep the original overall partial status so clients cannot lose that boundary.
        coverage['programExtractionStatus'] = 'partial' if failed else 'complete'
        coverage['deferredDataStatus'] = 'not-analyzed' if deferred else 'none-reported'
        coverage['scope'] = 'detected-files; extraction only, not resolved runtime behavior'
        coverage['message'] = (f'Ошибок извлечения файлов: {failed}; файлов для отдельного анализа данных: {deferred}. '
                               'Отложенные данные не означают потерю программных функций; связи могут быть неполными.')
    if 'nativeDetails' in diagnostics:
        coverage['nativeDetails'] = diagnostics['nativeDetails']
    recovered = diagnostics.get('filesWithRecoveredMembers')
    if recovered:
        coverage['filesWithRecoveredMembers'] = recovered
        coverage['message'] = (coverage.get('message', '')
                               + f' Из них объявления восстановлены в {recovered} файлах.').strip()
    partial_c = diagnostics.get('partialCDefinitions')
    if partial_c:
        coverage['partialCDefinitions'] = dict(partial_c)
        coverage['message'] = (coverage.get('message', '')
                               + f" Объявлений C без связей — {partial_c['definitions']} в {partial_c['files']} файлах.").strip()
    compiler = diagnostics.get('compilerDeclarationCoverage')
    if compiler:
        coverage['compilerDeclarationCoverage'] = deepcopy(compiler)
    relations = diagnostics.get('relationCoverage')
    if relations:
        coverage['relationCoverage'] = deepcopy(relations)
    return {'analysisStatus': diagnostics.get('analysisStatus', 'unknown'),
            'errorCount': diagnostics.get('errorCount', 0), 'coverage': coverage,
            **{key: diagnostics.get(key) for key in ('sourceFileCount', 'processedFileCount',
                                                    'failedFileCount', 'excludedDataCount')}}


def attach_diagnostics(graph: dict, diagnostics: dict) -> None:
    """
    Attach bounded diagnostic file nodes without inventing declarations or code edges.
    Partial relations affect overall status while file counts remain the worker's own.

    Args:
        graph: Newly normalized graph owned by the build; mutated in place.
        diagnostics: Standalone worker's bounded, safe issue report.
    Returns:
        None. Identifier collisions fail publication rather than overwrite provider facts.
    Raises:
        ValueError: Diagnostic namespace collides with an existing provider ID.
    """
    metadata = graph.setdefault('metadata', {})
    relations = metadata.get('analysisDiagnostics', {}).get('relationCoverage')
    published = deepcopy(diagnostics)
    if relations:
        published['relationCoverage'] = deepcopy(relations)
        if relations.get('status') != 'complete':
            published['analysisStatus'] = 'partial'
    metadata['analysisDiagnostics'] = published
    ids = {node['id'] for node in graph['nodes']}
    for issue in diagnostics.get('issues', []):
        identifier = issue['nodeId']
        if identifier in ids:
            raise ValueError('Analysis diagnostic identifier collision')
        ids.add(identifier)
        graph['nodes'].append({'id': identifier, 'kind': 'analysis-error',
            'label': issue['path'], 'file': issue['path'], 'line': issue.get('line'),
            'description': issue['message'], 'analysisIssue': deepcopy(issue),
            'sourceKind': 'analysis-diagnostic', 'runtimeStatus': 'not-applicable'})
    graph['metadata']['diagnosticNodeCount'] = len(diagnostics.get('issues', []))
    graph['metadata']['programNodeCount'] = len(graph['nodes']) - len(diagnostics.get('issues', []))
    graph['metadata']['nodeCount'] = len(graph['nodes'])

def record_recovered_cpp_members(graph: dict) -> None:
    """Distinguish validated lexical declarations from whole-file extraction failures."""
    diagnostics = (graph.get('metadata') or {}).get('analysisDiagnostics') or {}
    issues = {issue['path']: issue for issue in diagnostics.get('issues', [])
              if issue.get('code') == 'PARSE_ERROR'}
    if not issues:
        return
    counts, diagnostic_nodes = {}, {}
    for node in graph.get('nodes', []):
        file = node.get('file')
        if file not in issues:
            continue
        if node.get('kind') == 'analysis-error':
            diagnostic_nodes[file] = node
        elif (node.get('memberFacts') or {}).get('language') == 'cpp':
            counts[file] = counts.get(file, 0) + 1
    if not counts:
        return
    diagnostics['filesWithRecoveredMembers'] = len(counts)
    for file, count in counts.items():
        issue = issues[file]
        issue['recoveredMemberCount'] = count
        issue['message'] = (f'Полный разбор ограничен синтаксисом. '
                            f'Сохранено объявлений из корректных участков: {count}.')
        node = diagnostic_nodes.get(file)
        if node is not None:
            node['analysisIssue'] = dict(issue)
            node['description'] = issue['message']
