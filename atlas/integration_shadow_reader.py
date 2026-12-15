"""Read bounded shadow metadata without hydrating graph nodes or running inference."""

import copy
import json
import re
import threading
from collections import OrderedDict

from .snapshot_objects import MAX_MANIFEST_BYTES, _manifest, object_root
from .snapshot_object_store import checked_object_path, read_object, read_snapshot_bytes
from .store import StoreError

_CACHE_LOCK = threading.Lock()
_CACHE = OrderedDict()
_MAX_CACHE_BYTES = 2 * 1024 * 1024
_MAX_CACHE_ENTRIES = 16


def _stamp(path):
    """Detect replacement or mutation of a managed manifest/header object."""
    current = path.stat()
    return current.st_size, current.st_mtime_ns, current.st_ino


def _header(path):
    """Verify a bounded manifest/header; old oversized monoliths require a rebuild."""
    if path.is_symlink():
        raise ValueError('Snapshot cannot be redirected')
    with path.open('rb') as source:
        prefix = source.read(1024)
        if not re.match(rb'\s*\{\s*"_snapshotManifest"\s*:', prefix):
            raise ValueError('Legacy metadata requires a rebuilt manifest snapshot')
        source.seek(0)
        content = read_snapshot_bytes(source, MAX_MANIFEST_BYTES)
    if content is None:
        raise ValueError('Legacy metadata unavailable within header budget; rebuild snapshot')
    document = json.loads(content)
    manifest = _manifest(document)
    if manifest is None:
        raise ValueError('Missing snapshot manifest')
    header = read_object(object_root(path), manifest['header'])
    if not isinstance(header, dict) or 'nodes' in header or 'edges' in header:
        raise ValueError('Invalid snapshot header')
    return header, checked_object_path(object_root(path), manifest['header']['hash'])


def _captured_shadow(path):
    """Coalesce cold header reads and cache only bounded shadow metadata, never graphs."""
    identity = _stamp(path)
    key = str(path), identity
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None and _stamp(cached[1]) == cached[2]:
            _CACHE.move_to_end(key)
            return cached[0]
        header, header_path = _header(path)
        shadow = (header.get('metadata') or {}).get('integrationShadow')
        if shadow is None:
            shadow = {'status': 'not-captured', 'mode': 'shadow', 'candidates': []}
        if not isinstance(shadow, dict) or not isinstance(shadow.get('candidates'), list):
            raise ValueError('Invalid integration shadow metadata')
        size = len(json.dumps(shadow, ensure_ascii=False).encode('utf-8'))
        if size > _MAX_CACHE_BYTES:
            raise ValueError('Integration shadow metadata exceeds budget')
        header_stamp = _stamp(header_path)
        if _stamp(path) != identity:
            raise ValueError('Snapshot changed during header read')
        _CACHE.pop(key, None)
        while _CACHE and (len(_CACHE) >= _MAX_CACHE_ENTRIES
                          or sum(entry[3] for entry in _CACHE.values()) + size > _MAX_CACHE_BYTES):
            _CACHE.popitem(last=False)
        _CACHE[key] = shadow, header_path, header_stamp, size
        return shadow


def read_shadow_page(store, project_id, snapshot_id, offset=0, limit=20):
    """Pin the selected snapshot around a header-only read and detach one small page.

    Reading never trains, loads a model, touches checkout files or promotes a
    candidate to a static fact. Stored source hashes identify captured bytes;
    their current working-tree freshness has not been rechecked by this call.
    """
    with store.lock:
        path = store._snapshot_path(project_id, '_graph')
        if path.parent.name != snapshot_id:
            raise StoreError('Snapshot changed; refresh the selected map.', 409)
        before = _stamp(path)
    try:
        shadow = _captured_shadow(path)
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise StoreError('Shadow metadata unavailable; rebuild this snapshot.', 409) from error
    candidates = shadow['candidates']
    result = {key: copy.deepcopy(value) for key, value in shadow.items() if key != 'candidates'}
    result.update(projectId=project_id, snapshotId=snapshot_id, offset=offset,
                  total=len(candidates), nextOffset=offset + limit if offset + limit < len(candidates) else None,
                  candidates=copy.deepcopy(candidates[offset:offset + limit]),
                  freshness='captured-not-rechecked', runtimeSelectionKnown=False,
                  warning='Model candidates are hypotheses; scores are not calibrated probabilities or runtime proof.')
    with store.lock:
        current = store._snapshot_path(project_id, '_graph')
        after = _stamp(current)
        if (current != path or current.parent.name != snapshot_id
                or before != after):
            raise StoreError('Snapshot changed during shadow read.', 409)
    if len(json.dumps(result, ensure_ascii=False).encode('utf-8')) > 60_000:
        raise StoreError('Shadow page exceeds response budget; request fewer candidates.', 413)
    return result
