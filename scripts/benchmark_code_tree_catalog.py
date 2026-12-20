"""Build a fresh Code Tree pilot catalog and compare pinned Atlas context reads."""
import argparse
import json
import os
from pathlib import Path
import resource
from statistics import median
import subprocess
import sys
import time
from unittest.mock import patch

from benchmark_code_tree_pilot import ROOT, fingerprint
from benchmark_code_tree_store import publish

PROJECTS = ('postgres', 'kafka', 'vscode', 'dotnet-runtime')


def peak_bytes():
    """Report the Python process high-water mark separately from the CLI worker."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == 'darwin' else peak * 1024


def query(store, job, node_id):
    """Verify repeated reads of a real call site's neighborhood against a full scan."""
    from atlas.graph_context import read_graph_neighbors
    project, snapshot = job['projectId'], job['id']
    times = []
    for _ in range(4):
        start = time.perf_counter()
        data = store.graph_context_snapshot(project, node_id, snapshot, 'both', 20)
        times.append(round((time.perf_counter() - start) * 1000, 2))
        if len(times) == 1:
            expected = data
        elif data != expected:
            raise RuntimeError('Neighbor projection changed')
    index = store._code_tree_context
    start = time.perf_counter()
    graph = store._published_snapshot(project, Path(store.projects[project]['_graph']))
    reference = read_graph_neighbors(graph, node_id, 'both', 20)
    scan = round((time.perf_counter() - start) * 1000, 2)
    if data != reference:
        raise RuntimeError('Context differs from scan')
    return dict(coldMs=times[0], warmMedianMs=median(times[1:]), scanMs=scan, equal=True,
                mappedBytes=len(index._region) if index._region is not None else 0,
                paged=index._pages is not None, edges=len(data['edges']))


def worker(state, root, check_context):
    """Register one root through ProjectStore, leaving the verified map in the new catalog."""
    sys.path.insert(0, str(ROOT))
    from atlas import store as module
    store = module.ProjectStore(state)
    grouped = module.enrich_graph
    sample = []

    def observe(graph):
        """Select the first caller without retaining the full graph after publication."""
        result = grouped(graph)
        sample.append(next(edge['source'] for edge in result['edges'] if edge['relation'] == 'calls'))
        return result

    before = fingerprint(root)
    try:
        with patch.object(module, 'enrich_graph', observe):
            job, seconds = publish(store, root)
        project = job['projectId']
        row = store.projects[project]
        folder = Path(row['_graph']).parent.parent
        report = dict(input=before, seconds=seconds, pythonPeakBytes=peak_bytes(), status=job['analysisStatus'],
                      errors=job['errorCount'], nodes=row['nodeCount'], edges=row['edgeCount'],
                      projectStorageBytes=sum(p.stat().st_size for p in folder.rglob('*') if p.is_file()))
        if before != fingerprint(root):
            raise RuntimeError('Source changed during publication')
        if check_context:
            report['context'] = query(store, job, sample[0])
        return report
    finally:
        store.close()


def main():
    """Use a new catalog and isolated process per project so peak RSS is comparable."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('research', type=Path)
    parser.add_argument('state', type=Path)
    parser.add_argument('--project', action='append', choices=PROJECTS)
    parser.add_argument('--context', action='append', choices=PROJECTS, default=[])
    parser.add_argument('--worker', choices=PROJECTS, help=argparse.SUPPRESS)
    args = parser.parse_args()
    research, state = args.research.resolve(), args.state.resolve()
    if any(state.is_relative_to((research / name).resolve()) for name in PROJECTS):
        parser.error('Catalog must be outside the project roots')
    if args.worker:
        print(json.dumps(worker(state, research / args.worker, args.worker in args.context)))
        return
    state.mkdir(mode=0o700, parents=True)
    env = dict(os.environ, ATLAS_GRAPH_PROVIDER='code-tree', ATLAS_GRAPHIFY_PYTHON='/missing-graphify')
    for name in dict.fromkeys(args.project or PROJECTS):
        cmd = [sys.executable, __file__, str(research), str(state), '--worker', name]
        if name in args.context:
            cmd.extend(['--context', name])
        result = subprocess.check_output(cmd, cwd=ROOT, env=env, timeout=1800)
        print(json.dumps({name: json.loads(result)}), flush=True)


if __name__ == '__main__':
    main()
