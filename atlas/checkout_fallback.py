"""Read-only, revision-pinned guidance when private checkout slots are full."""

import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path, PurePath
import re
import stat
import time

from .project_discovery_io import discovery_directory
from .project_file_inventory import MAX_FILES, SKIP_DIRECTORIES


def _unchanged_since(root, cutoff):
    """Reject evidence of edits or incomplete inspection, without executing Git or project code.

    This metadata check is a veto, not proof of byte equality. Include directory
    changes to catch deletions, and ctime for edits that preserve a file's mtime.
    Never follow links inside the checkout or start an unbounded inventory.
    """
    deadline = time.monotonic() + 0.75
    pending = [PurePath('.')]
    remaining = MAX_FILES
    while pending:
        if time.monotonic() >= deadline:
            return False
        relative = pending.pop()
        with discovery_directory(root, relative) as directory:
            info = os.stat(directory)
            if max(info.st_mtime, info.st_ctime) > cutoff:
                return False
            with os.scandir(directory) as entries:
                for entry in entries:
                    remaining -= 1
                    if remaining < 0 or time.monotonic() >= deadline:
                        return False
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        if entry.name in SKIP_DIRECTORIES:
                            continue
                        pending.append(relative / entry.name)
                    elif not stat.S_ISREG(info.st_mode):
                        return False
                    if max(info.st_mtime, info.st_ctime) > cutoff:
                        return False
    return True


def _compatible_snapshot(checkout, catalog):
    """Match the server's canonical checkout identity and emit no other catalog entries."""
    root = Path(checkout).expanduser()
    if not root.is_absolute():
        return None
    root = root.resolve(strict=True)
    project_id = sha256(str(root).encode()).hexdigest()[:16]
    if not isinstance(catalog, dict) or not isinstance(catalog.get('projects'), list):
        return None
    job = catalog.get('activeJob')
    if job is not None and (not isinstance(job, dict) or not job.get('projectId') or job['projectId'] == project_id):
        return None
    matches = [row for row in catalog['projects'] if isinstance(row, dict) and row.get('id') == project_id]
    if len(matches) != 1:
        return None
    project = matches[0]
    snapshot = project.get('snapshotId')
    if (project.get('path') != str(root) or project.get('status') != 'completed'
            or project.get('snapshotAvailable') is not True or project.get('error')
            or not isinstance(snapshot, str) or not re.fullmatch('[a-f0-9]{32}', snapshot)):
        return None
    published = datetime.fromisoformat(project['updatedAt'])
    if published.tzinfo is None or published > datetime.now(timezone.utc):
        return None
    # Legacy registrations only expose publication time. New ones also let
    # us veto edits made between the initial inventory and publication.
    started = datetime.fromisoformat(project.get('snapshotStartedAt', project['updatedAt']))
    if started.tzinfo is None or started > published or not _unchanged_since(root, started.timestamp()):
        return None

    analysis = project.get('analysisStatus')
    args = {'projectId': project_id, 'snapshotId': snapshot, 'compact': True}
    return {
        'state': 'permanent', 'mapState': 'ready', 'temporary': False, 'readOnly': True,
        'reason': 'checkout_map_capacity', 'projectId': project_id, 'snapshotId': snapshot,
        'updatedAt': published.isoformat(), 'freshness': 'metadata-only',
        'checkedSince': started.isoformat(),
        'analysisStatus': analysis if analysis in ('complete', 'partial') else 'unknown',
        'message': (
            'Лимит временных карт достигнут. Выбран постоянный снимок этой рабочей копии для чтения. '
            'Используйте search_nodes и describe_node с projectId и snapshotId. '
            'Сверяйте результат с исходниками. Временная сессия не создана, закрывать её не нужно.'
        ),
        'nextCalls': [{'tool': 'search_nodes', 'arguments': args, 'requires': ['query']}],
    }


async def permanent_fallback(request, checkout):
    """Keep normal capacity guidance when the optional local catalog or checkout is unavailable."""
    try:
        catalog = await asyncio.wait_for(request('GET', '/api/projects', None), timeout=1)
        return await asyncio.wait_for(asyncio.to_thread(_compatible_snapshot, checkout, catalog), timeout=1)
    except (asyncio.TimeoutError, OSError, ValueError, TypeError, KeyError, OverflowError, RuntimeError):
        return None
