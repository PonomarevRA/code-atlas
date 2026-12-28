"""Isolate a real cold build and an unchanged rebuild. Output aggregate stage data only."""

import argparse
import functools
import json
import resource
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def usage():
    """Process CPU and max RSS. Child figures aggregate terminated subprocesses."""
    out = {}
    for who, key in [(resource.RUSAGE_SELF, 'host'), (resource.RUSAGE_CHILDREN, 'children')]:
        info = resource.getrusage(who)
        out[key] = dict(
            cpuMs=round(1000 * (info.ru_utime + info.ru_stime), 3),
            peakMiB=round(info.ru_maxrss / (1048576 if sys.platform == 'darwin' else 1024), 2),
        )
    return out


def emit(**data):
    """Flush each non-source checkpoint so a timeout retains previous progress."""
    print(json.dumps(data, sort_keys=True), flush=True)


def trace(module, name):
    """Wrap a single phase; parent timings include nested phases."""
    method = getattr(module, name)

    @functools.wraps(method)
    def observed(*args, **kwargs):
        """Retain elapsed and CPU time on success and exception paths."""
        start = time.monotonic()
        cpu = time.process_time()
        try:
            return method(*args, **kwargs)
        finally:
            emit(
                phase=name,
                elapsedMs=round(1000 * (time.monotonic() - start), 3),
                cpuMs=round(1000 * (time.process_time() - cpu), 3),
                usage=usage(),
            )

    return patch.object(module, name, observed)


def measure(source, store_root):
    """Create an isolated registry, replay its current snapshot and drain all workers."""
    from atlas import store, code_tree_adapter, code_tree_files, code_tree_topology_storage

    with ExitStack() as stack:
        for module, names in [
            (
                store,
                'project_file_inventory build_graph enrich_snapshot enrich_graph '
                'encode_health_payloads write_snapshot publish_progressive_map',
            ),
            (code_tree_adapter, '_extract read_graph'),
            (code_tree_files, 'complete_file_facts'),
            (code_tree_topology_storage, 'publish_topology'),
            (store.ProjectStore, '_persist_update'),
        ]:
            for name in names.split():
                stack.enter_context(trace(module, name))
        state = store.ProjectStore(store_root)
        stack.callback(state.close)
        project = None
        for mode in ('cold', 'repeat'):
            started = time.monotonic()
            emit(mode=mode, usage=usage())
            result = state.add(str(source)) if mode == 'cold' else state.rebuild(project)
            project = result['job']['projectId']
            job_id = result['job']['id']
            stage = None
            while True:
                job = state.get_job(job_id)
                p = job.get('progress', {})
                observed = (p.get('stage'), p.get('publication', {}).get('phase'))
                if stage != observed:
                    emit(
                        stage=observed,
                        elapsedMs=p.get('elapsedMs'),
                        idleMs=p.get('idleMs'),
                        usage=usage(),
                    )
                    stage = observed
                # A completed job may still own the worker slot until follow-ups drain.
                if job['status'] in ('failed', 'completed') and state.active_job is None:
                    break
                time.sleep(0.2)
            entry = state.projects[project]
            emit(
                status=job['status'],
                jobId=job_id,
                snapshot=job_id if job['status'] == 'completed' else None,
                elapsedMs=p['elapsedMs'],
                wallMs=round((time.monotonic() - started) * 1000, 1),
                nodes=entry.get('nodeCount'),
                edges=entry.get('edgeCount'),
                usage=usage(),
                phaseTimes=p.get('timingsMs', {}),
                publication=p.get('publication'),
            )
            if job['status'] != 'completed':
                raise RuntimeError('Build failed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('code_root', type=Path)
    parser.add_argument('source', type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.code_root.resolve(strict=True)))
    with TemporaryDirectory(prefix='atlas-build-468-') as temp:
        measure(args.source.resolve(strict=True), Path(temp))
