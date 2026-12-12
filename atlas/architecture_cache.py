"""Bounded singleflight for immutable architecture models, invalidated by source stamps."""
from collections import OrderedDict
from concurrent.futures import Future
from hashlib import sha256
from pathlib import Path
from threading import RLock
import json

from .deployment_sources import discover
from .infrastructure.index import _candidates
from .store import StoreError
from .architecture_snapshot import project_architecture_source

MAX_BYTES, MAX_ENTRIES = 16 * 1024 * 1024, 4
_CACHE, _PENDING, _LOCK = OrderedDict(), {}, RLock()


def source_revision(snapshots: list[dict], discovery: str) -> tuple:
    """Track new/deleted deployment files and graph-owned source changes without loading their text."""
    revisions = []
    for repository in snapshots:
        root = Path(repository['path']).resolve()
        files, coverage = discover(root)
        manifests = {node.get('file') for node in repository['graph'].get('nodes', [])
                     if isinstance(node.get('file'), str) and
                     (Path(node['file']).suffix.lower() in {'.csproj', '.fsproj', '.vbproj'} or
                      Path(node['file']).name in {'package.json', 'pyproject.toml', 'Cargo.toml'})}
        files = sorted(set(files) | manifests)
        if discovery == 'full':
            files = sorted(set(files) | set(_candidates(root, repository['graph'])))
        stamps = []
        for filename in files:
            try:
                info = (root / filename).stat()
                stamps.append((filename, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino))
            except OSError:
                stamps.append((filename, None))
        graph = repository['graph']
        topology = graph.get('metadata', {}).get('architectureSourceRevision')
        if not topology:
            # Direct/test callers may supply a mutable raw DTO rather than the
            # store's stamped projection. Hash only architecture inputs, not bodies.
            topology = sha256(json.dumps(project_architecture_source(graph), sort_keys=True,
                                          ensure_ascii=False).encode()).hexdigest()
        revisions.append((repository['id'], repository['snapshotId'], topology, str(root),
                          tuple(stamps), tuple(sorted(coverage.items()))))
    return tuple(revisions)


def cached_overview(snapshots: list[dict], discovery: str, identity: tuple, builder) -> dict:
    """Reuse read-only facts for one evidence revision and coalesce concurrent misses.

    A source revision is checked before/after a cold build. No raw source/graph
    is retained. Large results are shared only in flight. Callers must not mutate.
    """
    revision = source_revision(snapshots, discovery)
    key = (identity, discovery, revision)
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key][0]
        future = _PENDING.get(key)
        owner = future is None
        if owner:
            future = _PENDING[key] = Future()
    if not owner:
        return future.result()
    try:
        result = builder()
        if revision != source_revision(snapshots, discovery):
            raise StoreError('Architecture sources changed during analysis; retry.', 409)
        size = len(json.dumps(result, ensure_ascii=False).encode())
    except BaseException as error:
        with _LOCK:
            _PENDING.pop(key, None)
            future.set_exception(error)
        raise
    with _LOCK:
        if size <= MAX_BYTES:
            _CACHE[key] = result, size
            while len(_CACHE) > MAX_ENTRIES or sum(item[1] for item in _CACHE.values()) > MAX_BYTES:
                _CACHE.popitem(last=False)
        _PENDING.pop(key, None)
        future.set_result(result)
    return result
