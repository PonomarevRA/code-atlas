"""Small status DTOs. Work completed, file coverage and snapshot availability are independent."""

from copy import deepcopy

IDLE_LIMIT_MS = 60_000


def wait_advice(progress, status=None):
    """Separate the next bounded check from the estimated time until graph publication.

    A long stage can be healthy even when no counter has moved. Report the gap
    and prompt a diagnostic check, without inferring failure or a permission error.
    """
    stage = progress.get('stage') or ('queued' if status == 'queued' else 'unknown')
    idle = progress.get('idleMs')
    elapsed = progress.get('elapsedMs')
    quiet = idle is not None and idle >= IDLE_LIMIT_MS
    if stage == 'queued':
        activity = 'queued'
    elif idle is None:
        activity = 'unknown'
    else:
        activity = 'quiet' if quiet else 'recent'
    wait = 1000
    # File and HTTP error projections intentionally omit the inventory outline.
    measured = progress.get('readiness', {}).get('map', {}).get('percent')
    if progress.get('outline') or measured or (elapsed or 0) >= 15_000:
        wait = 10_000
    elif (elapsed or 0) >= 3000:
        wait = 3000
    if stage == 'publication' and not quiet:
        wait = min(wait, 3000)
    return {'action': 'check-progress' if quiet else 'wait', 'activity': activity,
            'stage': stage, 'elapsedMs': elapsed, 'stageElapsedMs': progress.get('stageElapsedMs'),
            'idleMs': idle, 'eta': None if quiet else progress.get('eta'), 'waitMs': wait}


def ratio(done, total):
    """Report only measured fractions with a meaningful denominator, rounded down."""
    if type(total) is int and type(done) is int and 0 <= done <= total and total > 0:
        return done * 100 // total
    return None


def file_coverage(project):
    """Keep unknown counts on old snapshots and never count deferred data as analyzed code."""
    keys = ('processedFileCount', 'sourceFileCount', 'failedFileCount', 'excludedDataCount')
    counts = {key: project.get(key) for key in keys}
    processed, total, failed, excluded = counts.values()
    valid = (project.get('analysisStatus') in ('partial', 'complete')
             and all(type(v) is int and v >= 0 for v in counts.values())
             and processed + failed + excluded == total)
    return {**counts, 'percent': ratio(processed, total) if valid else None,
            'status': project.get('analysisStatus', 'unknown')}


def build_readiness(project, job=None):
    """Describe the requested build separately from any still-readable older snapshot."""
    project = project or {}
    job = job or {}
    status = job.get('status') or project.get('status', 'unavailable')
    snapshot = project.get('snapshotId') if project.get('snapshotAvailable') else None
    progress = job.get('progress') or {}
    current = deepcopy(progress.get('readiness', {}))
    if status == 'completed' and snapshot:
        current = {'map': {'status': 'ready', 'percent': 100, 'basis': 'published'},
                   'indexes': {'graph': {'status': 'ready', 'percent': 100}},
                   'analysis': {'status': 'completed', 'percent': 100, 'coverage': file_coverage(project)}}
    elif status not in ('running', 'queued') or not current:
        state = status if status in ('running', 'queued', 'failed') else 'unavailable'
        value = {'status': state, 'percent': 0 if state == 'queued' else None}
        current = {'map': value, 'indexes': {'graph': dict(value)}, 'analysis': dict(value)}
    eta = None
    if status in ('running', 'queued'):
        current['wait'] = wait_advice(progress, status)
        eta = current['wait']['eta']
    telemetry = {key: deepcopy(progress[key]) for key in
                 ('timingsMs', 'publication', 'cancelRequested', 'stopReason', 'stoppedStage') if key in progress}
    return {'projectId': project.get('id'), 'jobId': job.get('id'), **telemetry,
            'snapshotId': snapshot if status == 'completed' else None,
            'previousSnapshotId': snapshot if status != 'completed' else None,
            'stage': progress.get('stage') if status in ('running', 'queued') else current['map']['status'],
            'elapsedMs': progress.get('elapsedMs'), 'eta': eta, **current}


def documentation_progress(status, job, index):
    """Use actual completed vector batches. Reserve the last percent for manifest publication."""
    job = job or {}
    if status == 'ready' and index:
        return {'status': status, 'percent': 100, 'chunks': index.get('chunkCount'),
                'truncated': bool(index.get('truncated'))}
    progress = job.get('progress') or {}
    percent = 0 if status in ('queued', 'deferred', 'not-indexed') else None
    return {'status': status, 'percent': progress.get('percent', percent),
            'phase': job.get('phase'), 'completedChunks': progress.get('completedChunks'),
            'totalChunks': progress.get('totalChunks'), 'publishedIndexAvailable': bool(index)}


def checkout_progress(metadata):
    """Use checkout metadata only. In particular, never acquire a useful-read lease."""
    data = build_readiness(metadata.get('project'), metadata.get('activeJob'))
    data.update(sessionId=metadata['sessionId'], temporary=True, state=metadata['state'])
    if metadata['state'] != 'active':
        data = {**build_readiness({}), 'sessionId': metadata['sessionId'], 'temporary': True,
                'state': metadata['state'], 'projectId': metadata['projectId']}
    data['indexes']['documentation'] = {'status': 'not-applicable', 'percent': None}
    return data


def project_progress(store, semantic, health, engines, project_id):
    """Attach optional work only to its own published revision. Never start a build or engine."""
    from .semantic_embeddings import SemanticIndexError

    result = store.map_progress(project_id)
    snapshot = result['snapshotId']
    result['temporary'] = False
    if not snapshot:
        state = 'pending' if result['map']['status'] in ('building', 'queued', 'running') else 'unavailable'
        result['indexes']['documentation'] = {'status': state, 'percent': None}
        return result
    try:
        index = semantic.status(project_id, snapshot)
        result['indexes']['documentation'] = index['progress']
    except SemanticIndexError:
        result['indexes']['documentation'] = {'status': 'unavailable', 'percent': None}
    refresh = health.status(project_id, snapshot, verify_overlay=False)
    status = refresh['status']
    percent = 100 if status == 'completed' else refresh.get('percent')
    if status in ('unavailable', 'superseded', 'interrupted', 'failed'):
        percent = None
    result['healthRefresh'] = {'status': status, 'percent': percent, 'basis': 'milestones'}
    # Optional engines operate only on requested targets. Their status says nothing
    # about the fraction of repository files that have semantic evidence.
    observation = engines.status(project_id, snapshot)
    result['semanticEnrichment'] = {'status': observation['enrichment'], 'scope': 'selected-targets',
                                    'percent': None}
    store.assert_snapshot(project_id, snapshot)
    return result
