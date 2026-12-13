"""MCP continuations for checkout builds. Waiting never starts or extends a build."""

import asyncio
from copy import deepcopy

from .map_readiness import build_readiness
from .mcp_response_budget import bound_list_response, json_bytes


def _guidance(session, progress):
    """Distinguish a suggested polling interval from a low-confidence time to publication."""
    elapsed = progress.get('elapsedMs', 0)
    eta = progress.get('eta')
    wait = 1000
    if progress.get('outline') or elapsed >= 15000:
        wait = 10000
    elif elapsed >= 3000:
        wait = 3000
    if progress.get('stage') == 'publication':
        wait = min(wait, 3000)
    readiness = progress.get('readiness') or {}
    percent = readiness.get('map', {}).get('percent')
    completion = f' Около {percent}%.' if type(percent) is int and 0 <= percent < 100 else ''
    estimate = 'Оценка пока недоступна.'
    if eta:
        estimate = f"Ориентировочно осталось {eta['minSeconds']}–{eta['maxSeconds']} с."
    return {
        'retryAfterMs': wait,
        'message': (
            f'Карта строится.{completion} {estimate} Вызовите get_checkout_map с waitMs={wait} сейчас. '
            'Повторяйте ожидание в этой сессии, пока идёт сборка. '
            'Если путь известен, сразу используйте search_checkout_file (включая HTML). '
            'Предварительные объявления без snapshotId могут быть неполными. '
            'После публикации повторите исходный поиск с project.snapshotId для проверки связей.'
        ),
        'nextCalls': [
            {'tool': 'get_checkout_map', 'arguments': {'sessionId': session, 'waitMs': wait}},
            {'tool': 'search_checkout_file', 'arguments': {'sessionId': session}, 'requires': ['path']},
        ],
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
        guidance = _guidance(session, job.get('progress') or {})
        guidance['nextCalls'].append({'tool': 'search_checkout_nodes',
                                     'arguments': {'sessionId': session, 'compact': True}, 'requires': ['query']})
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
    guidance = _guidance(session, progress)
    if data.get('message'):
        guidance['message'] = data['message'] + ' ' + guidance['message']
    if data.get('previousSnapshotId'):
        guidance['message'] += ' Для чтения старой карты явно передайте previousSnapshotId как snapshotId.'
    if data.get('scope') == 'file':
        guidance['nextCalls'] = guidance['nextCalls'][:1]
    result = {**data, 'mapState': 'building', **guidance}
    # File rows and their total must stay consistent even at the transport limit.
    if data.get('scope') == 'file':
        return result if json_bytes(result) <= 64_000 else data
    return bound_list_response(result, ('declarations',)) or data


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

    async def poll(self, session, wait_ms):
        """Return on publication, failure, retirement, job change or first folder outline."""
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
            elif first_job != job['id'] or (outline and not had_outline):
                return deepcopy(data)
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 2, 3)
