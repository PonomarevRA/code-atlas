"""Time Atlas extraction and replay without changing or copying the working trees."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from benchmark_code_tree_pilot import ROOT, encode, fingerprint

EDITS = {
    'kafka': 'clients/src/main/java/org/apache/kafka/common/utils/Timer.java',
    'postgres': 'src/backend/utils/mmgr/mcxt.c',
    'vscode': 'src/vs/base/common/arrays.ts',
    'dotnet-runtime': 'src/libraries/System.Private.CoreLib/src/System/String.cs',
}


def graph_digest(graph):
    """Check every projected node and directed site in order, outside the timed region."""
    result = sha256()
    for key in ('nodes', 'edges'):
        result.update(key.encode())
        rows = graph[key]
        for start in range(0, len(rows), 512):
            result.update(encode(rows[start:start + 512]))
    return result.hexdigest()


def measure(source, work, phase):
    """Inject a trailing blank line only into the selected input frame for the edit phase."""
    sys.path.insert(0, str(ROOT))
    from atlas import code_tree_adapter as adapter

    original = adapter._read_input

    def read(root, path):
        """Change one file in memory. Its declarations and existing coordinates stay intact."""
        data = original(root, path)
        if phase == 'edit' and path.as_posix() == EDITS[source.name]:
            return data + b'\n'
        return data

    base = work / 'cold/code-tree/graph.ctg' if phase != 'cold' else None
    output = work / phase
    with patch.object(adapter, '_read_input', read):
        started = time.perf_counter()
        graph = adapter.build_graph(source, output, previous_raw=base)
        elapsed = time.perf_counter() - started
    meta = graph['metadata']
    transfer = meta['integration']['transfer']
    if phase != 'cold' and (meta['integration']['mode'] != 'update' or transfer['put'] != int(phase == 'edit')):
        raise RuntimeError(f"Unexpected {phase} stream replay: {meta['integration']}")
    return dict(seconds=round(elapsed, 4), transfer=transfer, nodes=len(graph['nodes']),
                edges=len(graph['edges']), status=meta['analysisDiagnostics']['analysisStatus'],
                nativeErrors=meta['analysisDiagnostics']['nativeErrorCount'],
                inputErrors=meta['analysisDiagnostics']['inputFailureCount'],
                inventoryFiles=meta['inventoryFiles'], truncated=meta['inventoryTruncated'],
                java=meta.get('javaOverloads'), graphDigest=graph_digest(graph),
                rawGraphBytes=Path(meta['rawGraphPath']).stat().st_size,
                outputBytes=sum(p.stat().st_size for p in output.rglob('*') if p.is_file()))


def compare(source):
    """Retain only the cold snapshot and temporary sibling revisions for one project."""
    before = fingerprint(source)
    results = {'input': before, 'edit': EDITS[source.name], 'runs': {}}
    with TemporaryDirectory(prefix='atlas-updates-') as folder:
        for phase in ('cold', 'noop', 'edit'):
            command = [sys.executable, str(Path(__file__).resolve()), str(source), '--worker', phase, folder]
            data = json.loads(subprocess.check_output(command, cwd=ROOT, timeout=900))
            results['runs'][phase] = data
            print(source.name, phase, data['seconds'], file=sys.stderr, flush=True)
        if fingerprint(source) != before:
            raise RuntimeError('Input changed during update measurements')
    results['identicalGraphs'] = len({row['graphDigest'] for row in results['runs'].values()}) == 1
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='Parent directory containing the four checkouts')
    parser.add_argument('--worker', nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    base = args.source.resolve(strict=True)
    if args.worker:
        print(json.dumps(measure(base, Path(args.worker[1]).resolve(strict=True), args.worker[0])))
    else:
        print(json.dumps({name: compare(base / name) for name in EDITS}, indent=2))
