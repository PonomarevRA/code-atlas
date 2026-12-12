"""Ограниченный обзор сохранённой карты без чтения текущего checkout."""

from collections import defaultdict
from hashlib import sha256
from pathlib import PurePosixPath
from pathlib import Path
import re

from .overview_reading import capture_reading


_AREA_LIMIT = 256
_ROLE_TITLES = {
    'source': 'Приложение', 'tests': 'Тесты', 'tools': 'Инструменты',
    'examples': 'Примеры', 'docs': 'Документация', 'vendor': 'Зависимости',
    'generated': 'Созданные файлы',
}
_BOUNDARIES = {
    'web': 'Интерфейс', 'ui': 'Интерфейс', 'frontend': 'Интерфейс',
    'api': 'API', 'controllers': 'API', 'backend': 'Сервер',
    'infra': 'Инфраструктура', 'infrastructure': 'Инфраструктура',
    'storage': 'Хранение', 'database': 'Хранение', 'domain': 'Предметная область',
}



def capture_overview(graph: dict, root: Path) -> dict:
    """
    Сохраняет авторское описание манифеста или короткую выдержку README при сборке.

    Args:
        graph: Строящийся снимок; добавляется только metadata.projectOverview.
        root: Корень checkout. Только фиксированные корневые файлы до 64 КиБ без ссылок.
    Returns:
        Тот же граф с захваченным текстом либо явным неизвестным назначением.
    """
    graph.setdefault('metadata', {})['projectOverview'] = capture_reading(root)
    return graph


def _role(parts) -> str:
    """Assign the same path-based role to every node in one source file."""
    if parts & {'vendor', 'node_modules', 'third_party', 'third-party'}:
        return 'vendor'
    if parts & {'artifacts', 'benchmark-results', 'test-results', 'generated'} or {'docs', 'reports'} <= parts:
        return 'generated'
    if parts & {'tests', 'test', '__tests__'}:
        return 'tests'
    if parts & {'examples', 'example', 'samples', 'sample'}:
        return 'examples'
    if parts & {'tools', 'scripts', 'packaging', '.github', 'benchmarks'}:
        return 'tools'
    if parts & {'docs', 'documentation'}:
        return 'docs'
    return 'source'


def source_role(path: str) -> str:
    """Classify a repository path for navigation without asserting business semantics."""
    return _role({part.lower() for part in PurePosixPath(path).parts})


def _list_resource(discovery):
    """Use a short MCP list operation as a vocabulary hint, never as proof of an HTTP call."""
    best = None
    for entry in discovery.get('entries', []):
        if entry.get('kind') != 'mcp' or entry.get('unresolved') or not entry.get('handlerNodeIds'):
            continue
        label = entry.get('label', '')
        if not label.startswith('list_') or source_role(entry.get('file', '')) != 'source':
            continue
        rank = (len(label), entry.get('file', ''), entry.get('line', 0), label)
        if best is None or rank < best:
            best = rank
    return best[-1][5:] if best else None


def _add_start(choices, node, filename, sid, resource_hint):
    """Keep the highest-ranked mapped handler per protocol, falling back to an explicit main."""
    node_id, line = node.get('id'), node.get('line')
    if not isinstance(node_id, str) or not node_id or len(node_id) > 1024 or type(line) is not int or line < 1:
        return
    for entry in node.get('entrypointFacts') or ():
        kind = entry.get('kind')
        if kind not in ('http', 'mcp') or entry.get('unresolved') or entry.get('file') != filename:
            continue
        if entry.get('handlerNodeIds') != [node_id] or not entry.get('label') or not entry.get('id'):
            continue
        label = entry['label'][:180]
        # Prefer short literal routes without parameters and tools that read data.
        method = entry.get('httpMethod') or 'MCP'
        if kind == 'http':
            resource = label.rstrip('/').split('/')[-1]
            rank = ('{' in label, method != 'GET', resource != resource_hint, '.' in resource,
                    label.count('/'), len(label), filename, line)
        else:
            rank = (not label.startswith('list_'), not label.startswith(('get_', 'search_')),
                    len(label), filename, line)
        if kind in choices and choices[kind][0] <= rank:
            continue
        evidence = {'kind': 'snapshot-handler', 'path': filename, 'line': line, 'endLine': line,
                    'snapshotId': sid, 'registrationLine': entry.get('line')}
        start = {'id': entry['id'], 'entryId': entry['id'], 'action': 'graph', 'nodeId': node_id,
                 'file': filename, 'line': line, 'title': f'{method} {label}',
                 'reason': 'Открыть объявленный обработчик', 'provenance': [evidence]}
        digest = entry.get('sourceHash')
        if isinstance(digest, str) and re.fullmatch('[a-f0-9]{64}', digest):
            start['sourceHash'] = evidence['sourceHash'] = digest
        choices[kind] = rank, start

    if node.get('label') not in ('main()', 'Main()', 'create_app()'):
        return
    rank = (filename.count('/'), filename, line)
    if 'main' not in choices or choices['main'][0] > rank:
        choices['main'] = rank, {
            'id': 'main', 'action': 'graph', 'nodeId': node_id, 'file': filename, 'line': line,
            'title': node['label'], 'reason': 'Возможная точка запуска по имени объявления',
            'provenance': [{'kind': 'snapshot-name-match', 'path': filename, 'line': line,
                            'endLine': line, 'snapshotId': sid}],
        }


def _area(role, directory, group, sid, capacity):
    """Return bounded navigation IDs, keeping one representative for secondary pages."""
    name = _ROLE_TITLES[role]
    if role == 'source':
        for part in directory.lower().split('/'):
            if part in _BOUNDARIES:
                name = _BOUNDARIES[part]
                break
    return {'id': 'area-' + sha256((role + ':' + directory).encode()).hexdigest()[:16],
            'title': directory if directory != '.' else 'Файлы в корне',
            'path': directory, 'role': role, 'reason': 'Группа по сохранённым путям файлов',
            'responsibility': name, 'nodeCount': group['count'], 'fileCount': group['files'],
            'nodeIds': group['ids'][:capacity],
            'provenance': [{'kind': 'snapshot-path-rule', 'snapshotId': sid}]}


def _orientation(graph, snapshot_id):
    """Classify each distinct path once and choose starts in the same graph traversal."""
    groups = defaultdict(lambda: {'files': 0, 'ids': [], 'count': 0})
    file_groups = {}
    choices = {}
    resource_hint = _list_resource(graph.get('metadata', {}).get('entrypointDiscovery') or {})
    for node in graph.get('nodes', []):
        filename = node.get('file') or node.get('source_file')
        if not isinstance(filename, str) or not filename or len(filename) > 2000:
            continue
        if filename not in file_groups:
            path = PurePosixPath(filename.replace('\\', '/'))
            if path.is_absolute() or '..' in path.parts or ':' in filename:
                continue
            role = _role({part.lower() for part in path.parts})
            directory = '/'.join(path.parts[:-1][:2]) or '.'
            group = groups[(role, directory)]
            group['files'] += 1
            file_groups[filename] = (group, role)
        group, role = file_groups[filename]
        group['count'] += 1
        identifier = node.get('id')
        if isinstance(identifier, str) and len(identifier) <= 4096 and len(group['ids']) < 16:
            group['ids'].append(identifier)
        if role == 'source' and (node.get('entrypointFacts') or node.get('label') in ('main()', 'Main()', 'create_app()')):
            _add_start(choices, node, filename, snapshot_id, resource_hint)
    ordered = sorted(groups, key=lambda key: (key[0] != 'source', -groups[key]['count'], key))
    areas = []
    for key in ordered[:_AREA_LIMIT]:
        capacity = 16 if len(areas) < 24 else 1
        areas.append(_area(*key, groups[key], snapshot_id, capacity))
    starts = [choices[kind][1] for kind in ('http', 'mcp', 'main') if kind in choices]
    return areas, len(ordered), starts


def _pinned(item, sid):
    """Detach excerpt coordinates and attach the publishing snapshot ID."""
    return {**item, 'provenance': [{**origin, 'snapshotId': sid} for origin in item.get('provenance', [])]}


def snapshot_overview(graph: dict, snapshot_id: str) -> dict:
    """
    Выбирает статическое свидетельство обзора, не удерживая полный граф.

    Args:
        graph: Прочитанный канонический снимок; производное здоровье не требуется.
        snapshot_id: Ревизия путей, raw-ID и захваченного авторского описания.
    Returns:
        Только ограниченные области, назначение, диагностика и границы их происхождения.
    """
    metadata = graph.get('metadata', {})
    diagnostics = metadata.get('analysisDiagnostics', {})
    discovery = metadata.get('entrypointDiscovery') or {}
    shadow = metadata.get('integrationShadow')
    if not isinstance(shadow, dict) or not isinstance(shadow.get('candidates'), list):
        shadow = {'status': 'not-captured', 'candidates': []}
    areas, count, starts = _orientation(graph, snapshot_id)
    overview = metadata.get('projectOverview', {})
    captured = overview.get('purpose')
    purpose = captured if isinstance(captured, dict) else {'text': None, 'status': 'unknown', 'provenance': []}
    notes = []
    for note in overview.get('readingNotes', [])[:3]:
        item = _pinned(note, snapshot_id)
        if item['kind'] == 'startup':
            starts.insert(0, {**item, 'id': 'startup', 'action': 'excerpt',
                              'reason': 'Прочитать раздел README из снимка'})
        else:
            notes.append(item)
    return {'analysisStatus': diagnostics.get('analysisStatus', 'unknown'),
            'purpose': _pinned(purpose, snapshot_id), 'areas': areas[:24], 'moreAreas': areas[24:],
            **({'languageAnalysis': metadata['languageAnalysis']} if 'languageAnalysis' in metadata else {}),
            'integrationShadow': {'status': shadow.get('status', 'unknown'), 'mode': 'shadow',
                                  'hypothesisCount': len(shadow['candidates'])},
            'entrypointDiscovery': {'status': discovery.get('status', 'unknown'),
                                    'coverage': discovery.get('coverage', {})},
            'suggestedStarts': starts[:3], 'readingNotes': notes, 'diagnostics': diagnostics,
            'coverage': {'areasTruncated': count > 24, 'areaCount': count, 'areaDirectoryTruncated': count > len(areas),
                         'purposeCaptured': purpose.get('status') == 'captured',
                         'worktreeFreshnessKnown': False},
            'limitations': ['Роли областей определены по сохранённым путям, а не по бизнес-смыслу.',
                            'Назначение неизвестно, если текст не был сохранён при сборке.']}


def compose_project_overview(project: dict, captured: dict | None, job: dict | None = None) -> dict:
    """
    Соединяет сохранённое свидетельство с текущим состоянием регистрации и задачи.

    Args:
        project: Свежие публичные поля регистрации закреплённой ревизии.
        captured: Статическое свидетельство той же ревизии либо None при недоступной карте.
        job: Свежая последняя задача регистрации либо None.
    Returns:
        DTO прежнего формата; вызывающий копирует вложенные свидетельства перед выдачей наружу.
    """
    snapshot_id = project.get('snapshotId')
    available = captured is not None
    running = project.get('status') in {'queued', 'running'}
    failed = project.get('status') == 'failed'
    if available:
        state = 'refreshing_with_snapshot' if running else 'build_failed_with_snapshot' if failed else 'ready'
    elif running:
        state = 'building_no_snapshot'
    elif failed:
        state = 'build_failed_no_snapshot'
    else:
        state = 'missing_snapshot' if snapshot_id else 'not_built'
    evidence = captured if available else {'analysisStatus': 'unavailable',
        'purpose': {'text': None, 'status': 'unknown', 'provenance': []}, 'areas': [],
        'suggestedStarts': [], 'diagnostics': {},
        'coverage': {'areasTruncated': False, 'purposeCaptured': False, 'worktreeFreshnessKnown': False},
        'limitations': ['Роли областей определены по сохранённым путям, а не по бизнес-смыслу.',
                        'Назначение неизвестно, если текст не был сохранён при сборке.']}
    error = None
    if failed:
        error = {'code': 'BUILD_FAILED', 'message': 'Последняя сборка завершилась ошибкой. Можно запустить её повторно.', 'retryable': True}
    return {'apiVersion': 1, 'projectId': project['id'], 'snapshotId': snapshot_id,
            'state': state,
            'project': {'id': project['id'], 'name': project.get('name', project['id'])},
            'snapshot': {'available': available, 'builtAt': project.get('updatedAt'), 'stale': available and (running or failed)},
            'build': {'status': project.get('status'), 'jobId': (job or {}).get('id'), 'stage': (job or {}).get('stage'), 'error': error},
            **evidence}


def build_project_overview(project: dict, graph: dict | None, job: dict | None = None) -> dict:
    """
    Сохраняет прежний чистый интерфейс построения обзора из уже прочитанной карты.

    Args:
        project: Публичные поля регистрации, включая snapshotId.
        graph: Доступная закреплённая карта либо None при отсутствии снимка.
        job: Последняя известная задача регистрации либо None.
    Returns:
        Прежний DTO без чтения диска и автоматического запуска сборки.
    """
    captured = snapshot_overview(graph, project.get('snapshotId')) if graph is not None else None
    return compose_project_overview(project, captured, job)
