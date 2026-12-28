"""Benchmark real checkout requests through HTTP and an isolated AG Gateway, never a user profile."""

import argparse
import asyncio
from contextlib import AsyncExitStack, contextmanager, ExitStack
from contextvars import ContextVar
from hashlib import sha256
import json
from pathlib import Path
import os
import secrets
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from unittest.mock import patch
from fastapi import FastAPI
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import psutil
from starlette.responses import JSONResponse
import uvicorn

CLOCK = time.monotonic
CURRENT = ContextVar('request', default=None)
SCOPES = {
    'atlas': (
        'atlas/build_progress.py',
        'atlas/map_readiness.py',
        'atlas/code_tree_native.py',
        'atlas/snapshot_pages.py',
    ),
    'tree': ('src/archive.cpp', 'src/archive.hpp', 'src/archive_session.cpp', 'src/archive_session.hpp'),
}
TOOLS = {
    'test-coverage': 'get_checkout_test_coverage',
    'health': 'get_checkout_code_health',
    'describe': 'describe_checkout_node',
}


def emit(**values):
    """Write a bounded event without any response body, input text, or token."""
    print(json.dumps(values, sort_keys=True), flush=True)


def elapsed(start):
    """Return milliseconds elapsed on the shared monotonic clock."""
    return round(1000 * (CLOCK() - start), 3)


def sample():
    """Group the current process and its owned children by role, retaining separate PIDs."""
    owner = psutil.Process()
    values = {}
    for proc in [owner, *owner.children(recursive=True)]:
        try:
            cmd = proc.cmdline()
            if proc.pid == owner.pid:
                tag = 'backend'
            elif 'stdio' in cmd:
                tag = 'bridge'
            elif 'serve' in cmd:
                tag = 'gateway'
            else:
                tag = 'mcp'
            cpu = proc.cpu_times()
            values[f'{tag}-{proc.pid}'] = [
                round((cpu.system + cpu.user) * 1000, 3),
                proc.memory_info().rss,
            ]
        except psutil.NoSuchProcess:
            continue
    return values


def timed(module, name):
    """Measure inclusive server spans. An ASGI context follows each request to its worker."""
    original = getattr(module, name)

    def observe(*args, **kwargs):
        """Accumulate only request-local time, including unsuccessful attempts."""
        start = CLOCK()
        try:
            return original(*args, **kwargs)
        finally:
            metrics = CURRENT.get()
            if metrics is not None:
                metrics[name] = round(metrics.get(name, 0) + elapsed(start), 3)

    return patch.object(module, name, observe)


class LockWait:
    """Record registry-lock waits without changing the underlying recursive lock."""

    def __init__(self, lock):
        """Keep the store's original lock and acquisition semantics."""
        self.lock = lock

    def __getattr__(self, name):
        """Forward operations other than timed context entry and exit."""
        return getattr(self.lock, name)

    def __enter__(self):
        """Time actual acquisition, not work inside critical sections."""
        start = CLOCK()
        self.lock.acquire()
        metrics = CURRENT.get()
        if metrics is not None:
            metrics['lockWait'] = round(metrics.get('lockWait', 0) + elapsed(start), 3)
        return self.lock

    def __exit__(self, *exc):
        """Release the same lock on both success and failure."""
        self.lock.release()


@contextmanager
def serve(root, project, source, full, events):
    """Use real checkout routes and stores on disposable data and a loopback listener."""
    from atlas import checkout_maps_api, store
    from atlas.checkout_maps import CheckoutMaps
    from atlas.checkout_maps import orientation

    sample_root = root / 'source'
    for name in SCOPES[project]:
        target = sample_root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)
    digest = sha256()
    for name in SCOPES[project]:
        digest.update(name.encode() + b'\x00' + (sample_root / name).read_bytes())
    with ExitStack() as stack:
        sessions = CheckoutMaps(root / 'data')
        stack.callback(sessions.close)
        checkout = source if full else sample_root
        sid = sessions.ensure(checkout, 'atlas-profile')['sessionId']
        entry = sessions.entries[sid]
        state = entry.store
        while state.active_job:
            time.sleep(0.05)
        meta = sessions.status(sid)['project']
        assert meta['status'] == 'completed', meta['status']
        snap = meta['snapshotId']
        graph = state.comparison_snapshot(entry.project_id)[1]
        node = next(
            n
            for n in graph['nodes']
            if n.get('file') == SCOPES[project][0]
            and n.get('line')
            and n.get('kind') in ('method', 'function')
        )
        node_id = node['id']
        del graph
        emit(
            project=project,
            subsetHash=digest.hexdigest(),
            snapshot=snap,
            nodes=meta['nodeCount'],
            edges=meta['edgeCount'],
            full=full,
        )
        state.lock = LockWait(state.lock)
        app = FastAPI()
        checkout_maps_api.register_checkout_routes(app, sessions)

        @app.middleware('http')
        async def trace(request, call_next):
            """Capture wall time and worker spans independently of the Gateway."""
            row = {}
            token = CURRENT.set(row)
            start = CLOCK()
            try:
                response = await call_next(request)
                row['httpStatus'] = response.status_code
                row['httpBytes'] = int(response.headers.get('content-length', 0))
                return response
            finally:
                row['serverMs'] = elapsed(start)
                events.append(row)
                CURRENT.reset(token)

        for module, name in [
            (store, 'deepcopy'),
            (store.ProjectStore, '_read_graph'),
            (store.ProjectStore, 'health_snapshot'),
            (checkout_maps_api, 'build_node_description'),
            (orientation, 'analyze_test_coverage'),
            (JSONResponse, 'render'),
        ]:
            stack.enter_context(timed(module, name))
        sock = stack.enter_context(socket.socket())
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        host = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
        thread = Thread(target=host.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            deadline = CLOCK() + 10
            while not host.started:
                if CLOCK() >= deadline or not thread.is_alive():
                    raise RuntimeError('Atlas loopback failed to start')
                time.sleep(0.025)
            yield (port, sid, snap, node_id)
        finally:
            host.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


@contextmanager
def gateway(root, executable, atlas, port):
    """Start a private authenticated Gateway profile with one local Atlas upstream."""
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        gport = sock.getsockname()[1]
    name = 'bench' + secrets.token_hex(7)
    token = 'ATLAS_BENCHMARK_GATEWAY_TOKEN'
    env = {**os.environ, token: secrets.token_hex(32)}
    profiles = root / 'profiles'
    profiles.mkdir()
    backend = dict(
        transport='stdio',
        command=sys.executable,
        args=[
            '-B',
            '-c',
            'import runpy,sys;sys.path.insert(0,sys.argv.pop(1));'
            'runpy.run_module("atlas.agent_mcp",run_name="__main__")',
            str(atlas),
            '--port',
            str(port),
        ],
    )
    config = dict(
        version=1, name=name, access_token_env=token, timeout_seconds=30, backends={'atlas': backend}
    )
    (profiles / f'{name}.json').write_text(json.dumps(config))
    args = [
        '--profiles',
        str(profiles),
        '--state',
        str(root / 'state'),
        '--profile',
        name,
        '--port',
        str(gport),
    ]
    child = subprocess.Popen([str(executable), *args, 'serve'], env=env, stdout=subprocess.DEVNULL)
    try:
        deadline = CLOCK() + 12
        while True:
            if child.poll() is not None or CLOCK() >= deadline:
                raise RuntimeError('Private gateway failed to start')
            try:
                with socket.create_connection(('127.0.0.1', gport), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.08)
        yield StdioServerParameters(
            command=str(executable), args=[*args, 'stdio', '--backend', 'atlas'], env=env
        )
    finally:
        child.terminate()
        try:
            child.wait(8)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


async def run(args, root):
    """Alternate HTTP and Gateway requests, preserving failures in the denominator."""
    events = []
    with serve(root, args.project, args.source, args.full, events) as (port, sid, snap, node):
        with gateway(root, args.gateway, args.code_root, port) as parameters:
            async with AsyncExitStack() as stack:
                sessions = []
                for _ in range(2):
                    reader, writer = await stack.enter_async_context(stdio_client(parameters))
                    session = await stack.enter_async_context(ClientSession(reader, writer))
                    await session.initialize()
                    sessions.append(session)
                names = {t.name for t in (await sessions[0].list_tools()).tools}
                emit(tools=sorted(names.intersection(TOOLS.values())), toolCount=len(names))
                assert names.issuperset(TOOLS.values())
                http = await stack.enter_async_context(httpx.AsyncClient(trust_env=False, timeout=35))
                base = f'http://127.0.0.1:{port}/api/checkout-sessions/{sid}/'
                calls = {
                    'test-coverage': {'section': 'summary'},
                    'health': {
                        'sourceMode': 'working-tree',
                        'files': [SCOPES[args.project][0]],
                        'maxMethods': 4,
                    },
                    'describe': {'nodeId': node, 'limit': 4},
                }
                for clients in (1, 2):
                    for i in range(args.rounds + 1):
                        for route, params in calls.items():
                            payload = {'snapshotId': snap, **params}
                            for direct in [True, False] if i % 2 == 0 else [False, True]:
                                start_index = len(events)
                                before = sample()
                                started = CLOCK()
                                pending = [
                                    one(http, base, sessions[k], sid, route, payload, direct)
                                    for k in range(clients)
                                ]
                                results = await asyncio.gather(*pending)
                                wall = elapsed(started)
                                after = sample()
                                emit(
                                    route=route,
                                    clients=clients,
                                    round=i,
                                    transport='http' if direct else 'gateway',
                                    wallMs=wall,
                                    requests=results,
                                    server=events[start_index:],
                                    processes={
                                        k: [round(v[0] - before.get(k, v)[0], 3), v[1]]
                                        for k, v in after.items()
                                    },
                                )


async def one(http, base, sdk, sid, route, payload, direct):
    """Verify identity and count response body or reserialized CallToolResult bytes."""
    start = CLOCK()
    try:
        async with asyncio.timeout(36):
            if direct:
                response = await http.post(base + route, json=payload)
                size = len(response.content)
                response.raise_for_status()
                data = response.json()
            else:
                result = await sdk.call_tool(TOOLS[route], {**payload, 'sessionId': sid})
                size = len(result.model_dump_json(by_alias=True, exclude_none=True).encode())
                if result.isError:
                    error_text = str(result.content).lower()
                    timeout = 'timed out' in error_text or 'timeout' in error_text
                    return dict(ms=elapsed(start), error='timeout' if timeout else 'mcp', bytes=size)
                data = result.structuredContent or json.loads(result.content[0].text)
            if data['snapshotId'] != payload['snapshotId']:
                return dict(ms=elapsed(start), error='snapshot-mismatch', bytes=size)
            return dict(ms=elapsed(start), bytes=size)
    except (TimeoutError, httpx.TimeoutException):
        return dict(ms=elapsed(start), error='timeout')
    except Exception as error:
        return dict(ms=elapsed(start), error=type(error).__name__)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', choices=list(SCOPES), required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--gateway', type=Path, required=True)
    parser.add_argument('--code-root', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=30)
    parser.add_argument('--full', action='store_true')
    args = parser.parse_args()
    args.code_root = args.code_root.resolve(strict=True)
    args.source = args.source.resolve(strict=True)
    sys.path.insert(0, str(args.code_root))
    with TemporaryDirectory(prefix='atlas-reads-') as directory:
        asyncio.run(run(args, Path(directory)))
