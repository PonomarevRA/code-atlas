"""MCP continuations for checkout builds. Waiting never starts or extends a build."""

import asyncio
from copy import deepcopy

from .map_readiness import build_readiness, wait_advice
from .mcp_response_budget import bound_list_response, json_bytes


_STAGES = {'queued': 'в очереди', 'inventory': 'обход файлов', 'extraction': 'извлечение графа',
           'enrichment': 'анализ связей', 'publication': 'публикация снимка'}
_ESTIMATES = {'stage-progress': 'по текущему темпу', 'previous-build': 'по прошлой сборке',
              'inventory-heuristic': 'грубая оценка по числу файлов'}


def _timing(progress, advice):
    """Describe measured time and the basis for an uncertain ETA without promising a deadline."""
    stage = _STAGES.get(advice['stage'], 'этап уточняется')
    readiness = progress.get('readiness') or {}
    percent = readiness.get('map', {}).get('percent')
    parts = [f'Карта строится ({stage}).']
    if type(percent) is int and 0 <= percent < 100:
        parts.append(f'Около {percent}%.')
    if advice['elapsedMs'] is not None:
        parts.append(f"Прошло {advice['elapsedMs'] // 1000} с.")
    if advice['action'] == 'check-progress':
        parts.append(f"Счётчики не менялись {advice['idleMs'] // 1000} с. Срок неизвестен.")
        return ' '.join(parts)
    eta = advice['eta']
    if eta:
        basis = _ESTIMATES.get(eta.get('basis'), 'приблизительно')
        parts.append(f"Осталось примерно {eta['minSeconds']}–{eta['maxSeconds']} с ({basis}).")
    else:
        parts.append('Оценки оставшегося времени пока нет.')
    return ' '.join(parts)


def _guidance(session, progress, advice):
    """Make the next call actionable even without access to the Atlas skill."""
    wait = advice['waitMs']
    check = {'tool': 'get_checkout_map', 'arguments': {'sessionId': session, 'waitMs': wait}}
    calls = [check]
    action = (f'Вызовите get_checkout_map с waitMs={wait} без дополнительной паузы. '
              'Это лимит одного ожидания. Для связей можно сразу вызвать search_checkout_nodes '
              'с тем же sessionId, запросом и waitMs.')
    if advice['action'] == 'check-progress':
        calls.insert(0, {'tool': 'get_map_progress', 'arguments': {'sessionId': session}})
        action = ('Проверьте get_map_progress, состояние очереди и доступ к исходникам. '
                  'Долгий этап сам по себе не означает ошибку. Не запускайте сборку повторно.')
    else:
        calls.append({'tool': 'search_checkout_file', 'arguments': {'sessionId': session}, 'requires': ['path']})
    return {
        'wait': advice, 'retryAfterMs': wait,
        'message': (
            f'{_timing(progress, advice)} {action} '
            'Объявления и хеши файлов не подтверждают связи. Проверяйте их на новом snapshotId.'
        ),
        'nextCalls': calls,
    }


def guide_status(data):
    """Keep the original session state and distinguish an older snapshot from the requested build."""
    if data.get('state') != 'active' or not data.get('sessionId'):
        return data
    session = data['sessionId']
    project = data.get('project') or {}
    job = data.get('activeJob') or {}
    snapshot = project.get('snapshotId') if project.get('snapshotAvailable') else None
    status = job.get('status') or project.get('status')
    data = {**data, 'readiness': build_readiness(project, job)}
    if status in ('queued', 'running') and job.get('id'):
        advice = data['readiness']['wait']
        guidance = _guidance(session, job.get('progress') or {}, advice)
        if advice['action'] == 'wait':
            args = {'sessionId': session, 'compact': True, 'waitMs': advice['waitMs']}
            guidance['nextCalls'].insert(1, {'tool': 'search_checkout_nodes',
                                             'arguments': args, 'requires': ['query']})
        if snapshot:
            guidance['previousSnapshotId'] = snapshot
        return {**data, 'mapState': 'building', **guidance}
    if status == 'completed' and snapshot:
        args = {'sessionId': session, 'snapshotId': snapshot}
        return {**data, 'mapState': 'ready', 'nextCalls': [{'tool': 'get_checkout_brief', 'arguments': args}]}
    if status == 'failed' or status == 'completed':
        return {**data, 'mapState': 'failed' if status == 'failed' else 'unavailable',
                'message': 'Ожидание завершено. Проверьте project.error и доступность снимка.'}
    return data


def guide_search(data, session):
    """Keep file evidence usable while directing dependency questions back to the same build."""
    build = data.get('build') or {}
    if data.get('state') == 'building':
        progress = data.get('buildProgress') or {}
    elif build.get('jobId') and build.get('status') in ('queued', 'running'):
        progress = build.get('progress') or {}
    else:
        return data
    advice = wait_advice(progress, data.get('buildStatus') or build.get('status'))
    guidance = _guidance(session, progress, advice)
    if data.get('message'):
        guidance['message'] = data['message'] + ' ' + guidance['message']
    if data.get('previousSnapshotId'):
        guidance['message'] += ' Для чтения старой карты явно передайте previousSnapshotId как snapshotId.'
    if data.get('scope') == 'file' and advice['action'] == 'wait':
        guidance['nextCalls'] = guidance['nextCalls'][:1]
    result = {**data, 'mapState': 'building', **guidance}
    # File rows and their total must stay consistent even at the transport limit.
    if data.get('scope') == 'file':
        return result if json_bytes(result) <= 64_000 else data
    return bound_list_response(result, ('declarations',)) or data


def pending_search(status, body):
    """Resume a caller-supplied search without retaining its text in server state.

    Only the requesting agent's validated arguments may become a continuation.
    A status timeout supplies neither an empty result set nor an older snapshot.
    """
    if status.get('mapState') != 'building':
        return status
    job = status['activeJob']
    result = {'state': 'building', 'checkoutSessionId': status['sessionId'], 'temporary': True,
              'jobId': job['id'], 'buildStatus': job['status']}
    for key in ('mapState', 'projectId', 'previousSnapshotId', 'readiness', 'wait',
                'retryAfterMs', 'message', 'nextCalls'):
        if key in status:
            result[key] = status[key]
    advice = status['wait']
    if advice['action'] == 'wait':
        args = {'sessionId': status['sessionId'], 'query': body['query'], 'limit': body['limit'],
                'compact': body.get('compact', False), 'waitMs': advice['waitMs']}
        again = {'tool': 'search_checkout_nodes', 'arguments': args}
        result['nextCalls'] = [again, status['nextCalls'][0]]
        result['message'] = (f"{_timing(job.get('progress') or {}, advice)} "
                             "Поиск ещё не выполнен. Повторите первый вызов из nextCalls без паузы. "
                             "После публикации он выполнит поиск с новым snapshotId.")
    return result


class StatusPoller:
    """Share in-flight status GETs within this MCP connection, never cache a completed response."""

    def __init__(self, read):
        """Keep sessions isolated and retain tasks only while a request is running."""
        self.read = read
        self.pending = {}

    def _fetch(self, session):
        """Observe errors even when every reader cancelled before the shared request finished."""
        def forget(task):
            """Release only this flight, leaving any subsequent poll intact."""
            if self.pending.get(session) is task:
                del self.pending[session]
            if not task.cancelled():
                task.exception()

        task = self.pending.get(session)
        if task is None or task.done():
            task = asyncio.create_task(self.read('GET', session))
            self.pending[session] = task
            task.add_done_callback(forget)
        return task

    async def poll(self, session, wait_ms, *, until_published=False):
        """Stop at job changes and terminal states. Only status readers need the first outline."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_ms / 1000
        first_job = None
        had_outline = False
        delay = 1
        while True:
            data = await asyncio.shield(self._fetch(session))
            remaining = deadline - loop.time()
            if data.get('mapState') != 'building' or remaining <= 0:
                return deepcopy(data)
            job = data['activeJob']
            outline = (job.get('progress') or {}).get('outline')
            if first_job is None:
                first_job = job['id']
                had_outline = bool(outline)
            elif first_job != job['id'] or (not until_published and outline and not had_outline):
                return deepcopy(data)
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 2, 3)
