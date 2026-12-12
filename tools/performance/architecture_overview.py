"""Read-only architecture pilot on captured graphs and explicit current checkout roots.

Run each project in a fresh process to isolate RSS. Input JSON contains root, graph,
id and name; no repository is registered, rebuilt or executed. Output has aggregate
counts/timings, never source text, hostnames or credentials.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
import json
from pathlib import Path
import resource
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from atlas.architecture_overview import ArchitectureOverviewInput, build_overview, overview_page
from atlas.deployment_index import deployment_index


def measure(operation):
    """Return the real result and elapsed wall-clock milliseconds for one operation."""
    start = time.perf_counter()
    value = operation()
    return value, round((time.perf_counter() - start) * 1000, 3)


def run(config: dict) -> dict:
    """Compare early/full views and eight concurrent reads on the same supplied graph."""
    graph = json.loads(Path(config['graph']).read_text())
    snapshot = graph['metadata']['snapshotId']
    repository = {'id': config['id'], 'name': config['name'], 'path': Path(config['root']),
                  'graph': graph, 'snapshotId': snapshot}
    def overview(discovery):
        """Use the same builder and page encoder as HTTP/MCP without changing the captured graph."""
        view = build_overview([repository], snapshot, [], repository['id'], discovery)
        page = overview_page(view, ArchitectureOverviewInput(snapshotId=snapshot, discovery=discovery, collection='nodes'))
        return view, page
    quick, quick_ms = measure(lambda: overview('configuration'))
    full, full_ms = measure(lambda: overview('full'))
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: measure(lambda: overview('full')), range(8)))
    elapsed = sorted(item[1] for item in results)
    view, page = full
    deploy = deployment_index(repository['path'], snapshot)
    return {'project': config['name'], 'snapshotId': snapshot, 'graphNodes': len(graph['nodes']),
            'graphEdges': len(graph['edges']), 'quickOverviewMs': quick_ms, 'coldFullMs': full_ms,
            'warmEightMs': elapsed, 'warmEightP95Ms': elapsed[-1],
            'warmRevisionEqual': len({item[0][1]['revision'] for item in results}) == 1,
            'overviewKinds': dict(Counter(node['kind'] for node in view['nodes'])),
            'resourceKinds': dict(Counter(node.get('resourceKind') for node in view['nodes'] if node.get('resourceKind'))),
            'quickNodes': len(quick[0]['nodes']), 'fullNodes': len(view['nodes']), 'fullEdges': len(view['edges']),
            'pageBytes': len(json.dumps(page, ensure_ascii=False).encode()),
            'deployment': {key: deploy['coverage'][key] for key in ('candidateFiles', 'readFiles', 'parseErrors', 'unresolvedTemplateFiles', 'factCount')},
            'helmFacts': sum(fact['file'].startswith('helm/') for fact in deploy['facts']),
            'coverage': view['exploration']['coverage'], 'limited': view['exploration']['limited'],
            'maxRssNativeUnits': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            'rssUnits': 'bytes' if sys.platform == 'darwin' else 'KiB',
            'interpretation': 'In-process HTTP/MCP builder workload; timings exclude transport/model/renderer. p95 is nearest-rank of eight samples.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    report = run(json.loads(Path(args.project).read_text()))
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({key: report[key] for key in ('project', 'quickOverviewMs', 'coldFullMs', 'warmEightP95Ms', 'fullNodes', 'fullEdges', 'helmFacts', 'limited')}))
