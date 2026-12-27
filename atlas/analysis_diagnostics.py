"""Diagnostic facts are separate from program declarations and executable relationships."""

from copy import deepcopy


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
    failed, deferred = diagnostics.get('failedFileCount'), diagnostics.get('excludedDataCount')
    processed, total = diagnostics.get('processedFileCount'), diagnostics.get('sourceFileCount')
    counts = (failed, deferred, processed, total)
    if (all(type(count) is int and count >= 0 for count in counts)
            and failed + deferred + processed == total
            and diagnostics.get('analysisStatus') in {'complete', 'partial'}):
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
