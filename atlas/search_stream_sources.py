"""Cheap invalidation of working-tree evidence between cursor reads.

Actual content hashes and call-site checks belong to the analysis engines. These
private stamps catch edits during an idle cursor, including symlink retargeting.
No file contents are kept or included in the stream envelope by this guard.
"""
from .source_viewer import SourceError, _source_path
from .store import StoreError


def _stamp(root, name):
    """Use the same path boundary as source analysis, including nested symlinks."""
    try:
        base, relative = _source_path(root, {'file': name})
        info = (base / relative).stat()
    except (OSError, SourceError, ValueError):
        return None
    return base, relative, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def capture_anchor(store, project, body):
    """Pin the requested source before the first graph read can race a working-tree edit."""
    if body.kind not in ('position', 'impact'):
        return {}
    root = store.source_scope(project, body.snapshotId)
    return {body.file: _stamp(root, body.file)}


def capture_sources(store, project, snapshot, event):
    """Collect file identities only for evidence returned by a source-aware reader."""
    if event.get('kind') not in ('position', 'impact', 'execution'):
        return {}
    result = event['result']
    root = store.source_scope(project, snapshot)
    entries = [result.get('position', {})]
    entries.extend(result.get('steps', ()))
    entries.extend(result.get('nodes', ()))
    stamps = {}
    for entry in entries:
        name = entry.get('file') or entry.get('source_file')
        if isinstance(name, str) and name and name not in stamps:
            stamps[name] = _stamp(root, name)
    return stamps


def check_sources(store, project, snapshot, stamps):
    """Require a fresh search after edits instead of replaying obsolete working-tree edges."""
    if not stamps:
        return
    root = store.source_scope(project, snapshot)
    for name, previous in stamps.items():
        if previous != _stamp(root, name):
            raise StoreError('Source changed during traversal. Start a new search.', 409)
