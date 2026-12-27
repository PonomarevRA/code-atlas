"""Bounded loopback HTTP transport shared for one MCP server lifespan."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
import os
import re
from uuid import uuid4

import httpx
from .browser_errors import BrowserSessionError

MAX_HTTP_RESPONSE_BYTES = 16 * 1024 * 1024


def _retired_checkout_status(method, path, status, content):
    """Translate only a confirmed missing session on a status poll into a terminal lifecycle state."""
    if method != 'GET' or status != 410 or not re.fullmatch('/api/checkout-sessions/[0-9a-f]{32}', path):
        return None
    try:
        payload = json.loads(content)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get('code') != 'checkout_map_gone':
        return None
    return {
        'sessionId': path.rsplit('/', 1)[1], 'temporary': True,
        'state': 'gone', 'mapState': 'unavailable', 'code': 'checkout_map_gone',
        'instruction': 'Stop polling this ID. Use the original checkout and ownerKey to ensure a map again.',
        'nextCalls': [{'tool': 'ensure_checkout_map', 'requires': ['checkout', 'ownerKey']}],
    }


class CheckoutSlotsFull(ValueError):
    """Signal a recognized capacity conflict to checkout admission tools alone."""

    def __init__(self, capacity, eligible, wait):
        """Keep bounded counters only. The client owns the retry arguments."""
        super().__init__('Temporary checkout catalog full.')
        self.capacity = capacity
        self.eligible = eligible
        self.wait = wait


def _checkout_capacity(method, path, status, content):
    """Reject malformed or unrelated 429s, including throttling by other Atlas operations."""
    base = '/api/checkout-sessions'
    if status != 429 or method != 'POST' or path not in (base, base + '/ensure-with-reclaim'):
        return None
    try:
        data = json.loads(content)
    except ValueError:
        return None
    if (not isinstance(data, dict) or data.get('code') != 'checkout_map_capacity'
            or data.get('state') != 'capacity'):
        return None
    capacity, eligible, wait = (data.get(key) for key in ('capacity', 'eligibleCount', 'retryAfterMs'))
    if (type(capacity) is not int or not 1 <= capacity <= 8
            or type(eligible) is not int or not 0 <= eligible <= capacity
            or type(wait) is not int or not 0 <= wait <= 60_000
            or (wait == 0) != (path == base and eligible > 0)):
        return None
    return CheckoutSlotsFull(capacity, eligible, wait)


class CheckoutBuildPending(ValueError):
    """Bounded building metadata from an exact temporary graph-search request."""

    def __init__(self, details):
        """Preserve the server's session and build IDs for an actionable MCP result."""
        super().__init__('The temporary checkout map is building.')
        self.details = details


def _checkout_build_pending(method, path, body, status, content):
    """Recognize only an unpinned checkout-search conflict with the exact pending schema."""
    parts = path.split('/')
    if (status != 409 or method != 'POST' or not body or body.get('snapshotId') is not None
            or len(parts) != 5 or parts[1:3] != ['api', 'checkout-sessions'] or parts[4] != 'search'):
        return None
    try:
        payload = json.loads(content)
    except ValueError:
        return None
    if (not isinstance(payload, dict) or payload.get('code') != 'CHECKOUT_MAP_BUILDING'
            or payload.get('state') != 'building' or payload.get('checkoutSessionId') != parts[3]
            or payload.get('buildStatus') not in ('queued', 'running')
            or type(payload.get('retryAfterMs')) is not int or not 1 <= payload['retryAfterMs'] <= 30_000):
        return None
    for key in ('projectId', 'jobId'):
        if not isinstance(payload.get(key), str) or not 1 <= len(payload[key]) <= 128:
            return None
    details = {key: payload[key] for key in ('code', 'state', 'checkoutSessionId', 'projectId',
                                            'buildStatus', 'jobId', 'retryAfterMs')}
    previous = payload.get('previousSnapshotId')
    if isinstance(previous, str) and len(previous) == 32 and all(c in '0123456789abcdef' for c in previous):
        details['previousSnapshotId'] = previous
    progress = payload.get('buildProgress')
    if isinstance(progress, dict):
        clean = _pending_progress(progress)
        if clean:
            details['buildProgress'] = clean
    return details


def _pending_progress(progress):
    """Only carry bounded timing fields from a 409. Never forward arbitrary error contents."""
    stage, elapsed = progress.get('stage'), progress.get('elapsedMs')
    if stage not in ('queued', 'inventory', 'extraction', 'enrichment', 'publication'):
        return None
    if type(elapsed) is not int or not 0 <= elapsed <= 2**53:
        return None
    clean = {'stage': stage, 'elapsedMs': elapsed, 'eta': None}
    for field in ('stageElapsedMs', 'idleMs'):
        duration = progress.get(field)
        if type(duration) is int and 0 <= duration <= elapsed:
            clean[field] = duration
    eta = progress.get('eta')
    if isinstance(eta, dict) and eta.get('basis') in ('previous-build', 'inventory-heuristic', 'stage-progress'):
        low, high = eta.get('minSeconds'), eta.get('maxSeconds')
        if type(low) is int and type(high) is int and 0 <= low <= high <= 2**31:
            clean['eta'] = {'minSeconds': low, 'maxSeconds': high, 'basis': eta['basis']}
    readiness = progress.get('readiness')
    if isinstance(readiness, dict):
        def measured(section):
            """Reject boolean, out-of-range and non-integer error fields."""
            value = section.get('percent') if isinstance(section, dict) else None
            if type(value) is int and 0 <= value <= 100:
                return {'percent': value}
            return {}

        indexes = readiness.get('indexes')
        allowed = {}
        if isinstance(indexes, dict):
            for name in ('graph', 'declarations', 'roslyn'):
                row = measured(indexes.get(name))
                if row:
                    allowed[name] = row
        clean['readiness'] = {'map': measured(readiness.get('map')),
                              'analysis': measured(readiness.get('analysis')), 'indexes': allowed}
    return clean


def _error_message(content: bytes) -> str:
    """Expose short field-level validation guidance without echoing rejected source/input values."""
    fallback = "проверьте снимок и выбранные узлы"
    try:
        error = json.loads(content)
    except ValueError:
        return fallback
    if not isinstance(error, dict):
        return fallback
    detail = error.get("error") or error.get("detail")
    if isinstance(detail, str):
        return detail[:400]
    if isinstance(detail, list):
        messages = []
        for item in detail[:4]:
            if not isinstance(item, dict) or not isinstance(item.get("msg"), str):
                continue
            location = item.get("loc")
            field = ".".join(str(part)[:80] for part in location[:6]) if isinstance(location, list) else "request"
            messages.append(f"{field}: {item['msg'][:160]}")
        if messages:
            return "; ".join(messages)[:400]
    return fallback


class LoopbackTransport:
    """Reuse connections during stdio service; direct tool calls use a closed temporary client."""

    def __init__(self, port: int):
        """Keep pending reads private to this local server session."""
        self.base = f"http://127.0.0.1:{port}"
        self.client = None
        self._searches = {}
        self.activity_session = uuid4().hex
        configured_client = os.environ.get("ATLAS_MCP_CLIENT_KIND", "unknown")
        self.activity_client = configured_client if configured_client in {"codex", "cursor", "claude"} else "unknown"

    def _new_client(self, timeout: float = 30):
        """Keep proxy/redirect isolation and bound pooled sockets independently of request timeouts."""
        return httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout,
                                 limits=httpx.Limits(max_connections=16, max_keepalive_connections=8,
                                                     keepalive_expiry=15))

    @asynccontextmanager
    async def lifespan(self, server):
        """Own all pooled sockets until the MCP server shuts down or startup fails."""
        async with self._new_client() as client:
            self.client = client
            try:
                yield
            finally:
                self.client = None
                pending = list(self._searches.values())
                self._searches.clear()
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

    async def search_nodes(self, path: str, body: dict) -> dict:
        """Share only overlapping pinned searches within the current stdio session.

        The full request includes the project, snapshot, scope, query and filters.
        Unpinned calls can observe a new build or initiate recovery on the server.
        """
        if not body.get('snapshotId'):
            return await self.request('POST', path, body)
        key = (path, json.dumps(body, sort_keys=True))

        def forget(completed):
            """Release the flight even if every waiter left before an HTTP failure."""
            if self._searches.get(key) is completed:
                del self._searches[key]
            if not completed.cancelled():
                completed.exception()

        # No await between lookup and publication on the stdio event loop.
        task = self._searches.get(key)
        if task is None or task.done():
            task = asyncio.create_task(self.request('POST', path, body))
            self._searches[key] = task
            task.add_done_callback(forget)
        # Cancelling one MCP call must not cancel another caller's HTTP read.
        result = await asyncio.shield(task)
        return deepcopy(result)

    async def request(self, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
        """Read bounded decoded bytes from the fixed origin with an explicit per-call timeout."""
        try:
            if self.client is not None:
                return await self._request(self.client, method, path, body, timeout)
            async with self._new_client(timeout) as client:
                return await self._request(client, method, path, body, timeout)
        except httpx.TimeoutException:
            if path.startswith('/api/browser-sessions'):
                raise BrowserSessionError('Browser request timed out; capture may still complete', 504) from None
            raise ValueError("Запрос Atlas не успел завершиться. Сервер может продолжать анализ; повторите запрос позже.") from None
        except httpx.HTTPError:
            if path.startswith('/api/browser-sessions'):
                raise BrowserSessionError('Local Atlas is unavailable', 502) from None
            raise ValueError("Локальный Atlas недоступен. Запустите приложение на выбранном порту.") from None

    async def _request(self, client, method, path, body, timeout):
        """Limit collected decoded bytes before JSON parsing; decoder internals remain owned by httpx."""
        headers = {"X-Atlas-MCP-Session": self.activity_session, "X-Atlas-MCP-Client": self.activity_client}
        async with client.stream(method, self.base + path, json=body, timeout=timeout, headers=headers) as response:
            if response.is_redirect:
                raise ValueError("Перенаправления Atlas не разрешены")
            content = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                if len(content) + len(chunk) > MAX_HTTP_RESPONSE_BYTES:
                    raise ValueError("Ответ Atlas превышает допустимый размер")
                content.extend(chunk)
            if response.status_code >= 400:
                if path.startswith('/api/browser-sessions'):
                    # Never parse page-dependent error text or reflect remote recovery fields.
                    raise BrowserSessionError('Browser request rejected by Atlas', response.status_code)
                retired = _retired_checkout_status(method, path, response.status_code, content)
                if retired is not None:
                    return retired
                full = _checkout_capacity(method, path, response.status_code, content)
                if full is not None:
                    raise full
                pending = _checkout_build_pending(method, path, body, response.status_code, content)
                if pending is not None:
                    raise CheckoutBuildPending(pending)
                message = _error_message(content)
                raise ValueError(f"Atlas отклонил запрос (HTTP {response.status_code}): {message}")
            try:
                result = json.loads(content)
            except ValueError:
                raise ValueError("Atlas вернул некорректный JSON. Проверьте порт и версию локального приложения.") from None
            if not isinstance(result, dict):
                raise ValueError("Atlas вернул неожиданный формат. Проверьте версию локального приложения и MCP.")
            return result
