"""Compare cold Atlas publications, search and graph context on public subtrees."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from benchmark_code_tree_pilot import ROOT, fingerprint

SCOPES = {
    'nats': ('nats-server/server/avl', 'Insert'),
    'postgres': ('postgres/src/backend/utils/mmgr', 'MemoryContextCreate'),
    'efcore': ('efcore/src/EFCore/ChangeTracking', 'DetectChanges'),
    'kafka': ('kafka/clients/src/main/java/org/apache/kafka/common/metrics', 'Sensor'),
    'vscode': ('vscode/src/vs/base/common', 'binarySearch'),
}


def publish(store, source):
    """Wait for publication or surface the original job failure."""
    start = time.perf_counter()
    job = store.add(str(source))['job']
    while job['status'] in ('queued', 'running'):
        time.sleep(0.02)
        job = store.get_job(job['id'])
    if job['status'] != 'completed':
        raise RuntimeError(job.get('error', job['status']))
    return job, round(time.perf_counter() - start, 4)


def worker(source, query):
    """Use a new catalog per process, including the normal enrichment and persistence passes."""
    sys.path.insert(0, str(ROOT))
    from atlas.store import ProjectStore

    with TemporaryDirectory() as tmp:
        store = ProjectStore(Path(tmp))
        try:
            job, seconds = publish(store, source)
            project = job['projectId']
            row = store.projects[project]
            start = time.perf_counter()
            result = store.search_project_nodes(project, job['id'], query, limit=10, compact=True)
            search_ms = round((time.perf_counter() - start) * 1000, 2)
            edges = None
            if result['nodes']:
                node = result['nodes'][0]['id']
                context = store.graph_context_snapshot(project, node, job['id'], 'both', limit=20)
                edges = len(context['edges'])
            return dict(provider=store.graph_provider, status=job['analysisStatus'], errors=job['errorCount'],
                        seconds=seconds, nodes=row['nodeCount'], edges=row['edgeCount'],
                        hits=len(result['nodes']), firstPageEdges=edges, firstSearchMs=search_ms,
                        storageBytes=sum(f.stat().st_size for f in Path(tmp).rglob('*') if f.is_file()))
        finally:
            store.close()


def compare(base, scopes):
    """Check input identity before and after each provider. Include all catalog files on disk."""
    for name, (relative, query) in scopes.items():
        source = (base / relative).resolve(strict=True)
        row = dict(path=relative, query=query, input=fingerprint(source))
        for provider in ('graphify', 'code-tree'):
            env = dict(os.environ, ATLAS_GRAPH_PROVIDER=provider)
            if provider == 'code-tree':
                env['ATLAS_GRAPHIFY_PYTHON'] = '/unavailable-graphify'
            command = [sys.executable, __file__, '--worker', query, str(source)]
            output = subprocess.check_output(command, cwd=ROOT, env=env, timeout=900)
            row[provider] = json.loads(output)
            if fingerprint(source) != row['input']:
                raise RuntimeError('Changed benchmark input')
        print(json.dumps({name: row}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base', type=Path)
    parser.add_argument('--worker')
    parser.add_argument('--full-nats', action='store_true', help='Measure only the whole nats-server repository')
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(worker(args.base, args.worker)))
    else:
        scopes = {'nats-full': ('nats-server', 'NewServerFromConfig')} if args.full_nats else SCOPES
        compare(args.base, scopes)
