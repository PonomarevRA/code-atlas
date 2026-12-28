"""Bounded snapshot header projection for ordinary checkout searches and status polls."""

from functools import lru_cache
import json
from pathlib import Path

from .analysis_diagnostics import issue_sample
from .checkout_coverage import local_coverage
from .map_storage import checked_path
from .project_storage import snapshot_directory
from .snapshot_object_store import MAX_OBJECT_BYTES, read_object, read_snapshot_bytes
from .snapshot_objects import MAX_MANIFEST_BYTES, _manifest, object_root


@lru_cache(maxsize=4)
def _metadata(path, revision):
    """
    Cache only immutable diagnostics and file digests for a specific manifest revision.

    Never rehydrate nodes, edges or health tables for an optional freshness check.
    Paged headers use their verified fragments, subject to the same 16 MiB
    expansion cap as a single ordinary header. Oversized headers stay unknown.
    """
    with path.open('rb') as stream:
        if not stream.read(80).startswith(b'{"_snapshotManifest":'):
            return {}
        stream.seek(0)
        document = read_snapshot_bytes(stream, MAX_MANIFEST_BYTES)
    if document is None:
        return {}
    manifest = _manifest(json.loads(document))
    root = object_root(path)
    if 'parts' in manifest:
        parts = manifest['parts']
        if sum(part['bytes'] for part in parts) > MAX_OBJECT_BYTES:
            return {}
        header = json.loads(''.join(read_object(root, part) for part in parts))
    else:
        header = read_object(root, manifest['header'])
    metadata = header['metadata']
    if not isinstance(metadata, dict) or metadata.get('snapshotId') != path.parent.name or revision != _revision(path):
        raise ValueError('Changed snapshot header')
    return {key: metadata[key] for key in ('sourceFileHashes', 'analysisDiagnostics')
            if isinstance(metadata.get(key), dict)}


def _revision(path):
    """Invalidate retained headers on replacement, including same-size restored files."""
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def _published(data_dir, project_id, snapshot_id):
    """Read only the selected checkout's managed snapshot. Old formats provide no extra proof."""
    try:
        if Path(data_dir).is_symlink():
            return {}
        folder = snapshot_directory(data_dir, project_id, snapshot_id)
        path = checked_path(folder, 'atlas-graph.json', directory=False)
        return _metadata(path, _revision(path))
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {}


def checkout_status(status):
    """Expose a ready partial snapshot's safe coordinates without renewing the checkout lease."""
    project = status.get('project') or {}
    if (status.get('state') == 'active' and project.get('status') == 'completed'
            and project.get('snapshotAvailable') and project.get('analysisStatus') == 'partial'):
        metadata = _published(status['path'], project['id'], project['snapshotId'])
        diagnostics = metadata.get('analysisDiagnostics')
        coverage = issue_sample(diagnostics or {}) or {'issues': [], 'issuesTruncated': True}
        return {**status, 'coverage': coverage}
    return status


def add_search_coverage(entry, result):
    """Check this page after cache lookup. A verified literal fallback may already have checked it."""
    coverage = result.setdefault('coverage', {})
    if 'local' in coverage:
        return
    nodes = result.get('nodes') or []
    metadata = _published(entry.path, entry.project_id, result['snapshotId']) if nodes else {}
    files = (node.get('file') for node in nodes)
    coverage['local'] = local_coverage(Path(entry.record['checkout']), metadata, files)
