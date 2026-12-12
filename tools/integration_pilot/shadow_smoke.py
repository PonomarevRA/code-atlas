"""Build a real public map and exercise production FastMCP -> ASGI shadow pages."""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import resource
import sys
import tempfile
import threading
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from mcp.server.fastmcp import FastMCP
from atlas.integration_shadow import capture_integration_shadow, load_model
from atlas.integration_shadow_api import register_integration_shadow_routes
from atlas.integration_shadow_mcp import register_integration_shadow_tools
from atlas.integrations.graphify.adapter import build_graph
from atlas.snapshot_objects import write_snapshot
from atlas.store import ProjectStore, StoreError
import atlas.integration_shadow_reader as reader


def digest(value):
    """Hash canonical graph facts incrementally without duplicating the full serialized graph."""
    result = hashlib.sha256()
    for chunk in json.JSONEncoder(sort_keys=True, separators=(',', ':')).iterencode(value):
        result.update(chunk.encode())
    return result.hexdigest()


def metric(values):
    """Summarize a scenario's per-request milliseconds with nearest-rank p95."""
    ordered = sorted(values)
    return {'requests': len(values), 'p50Ms': ordered[len(ordered)//2],
            'p95Ms': ordered[min(len(ordered)-1, int(len(ordered)*.95))]}


def structured(value):
    """Read FastMCP's structured result across supported SDK return conventions."""
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], dict):
        return value[1]
    for block in value:
        text = getattr(block, 'text', None)
        if text:
            return json.loads(text)
    raise ValueError('Missing MCP structured result')


async def requests(store, snapshot):
    """Time real tool/schema dispatch plus production ASGI routing; no network latency claimed."""
    app = FastAPI()
    register_integration_shadow_routes(app, store, None)
    @app.exception_handler(StoreError)
    async def error(request, exception):
        """Use the production host's ordinary error translation boundary."""
        return JSONResponse({'error': str(exception)}, status_code=exception.status)
    transport = ASGITransport(app=app)
    header_reads = []
    original_header = reader._header
    def counted(path):
        """Count actual cold-header work, not cache accesses or graph projections."""
        header_reads.append(str(path))
        return original_header(path)
    reader._header = counted
    try:
        async with AsyncClient(transport=transport, base_url='http://isolated-atlas') as client:
            async def request(method, path, body):
                """Use actual HTTP request/response semantics via in-process ASGI transport."""
                response = await client.request(method, path, json=body)
                response.raise_for_status()
                return response.json()
            def selected(project):
                """Keep the MCP client bound to this task's isolated public map."""
                if project not in (None, 'pilot'):
                    raise ValueError('Foreign project')
                return 'pilot'
            mcp = FastMCP('real-public-shadow-pilot')
            register_integration_shadow_tools(mcp, request, selected)
            async def one(use_mcp):
                """Measure one caller-visible production page with schema validation."""
                start = time.perf_counter()
                if use_mcp:
                    result = structured(await mcp.call_tool('read_integration_candidates',
                                      {'snapshotId': snapshot, 'limit': 5}))
                else:
                    result = await request('POST', '/api/projects/pilot/integration-candidates',
                                           {'snapshotId': snapshot, 'limit': 5})
                assert result['snapshotId'] == snapshot and result['runtimeSelectionKnown'] is False
                return (time.perf_counter()-start)*1000, result
            report = {}
            for name, use_mcp in (('http', False), ('mcp', True)):
                for state in ('cold', 'warm'):
                    if state == 'cold':
                        with reader._CACHE_LOCK:
                            reader._CACHE.clear()
                    before = len(header_reads)
                    cpu = time.process_time()
                    results = await asyncio.gather(*(one(use_mcp) for _ in range(8)))
                    report[name+'-'+state] = {**metric([item[0] for item in results]),
                        'cpuSeconds': time.process_time()-cpu, 'headerReads': len(header_reads)-before,
                        'candidateTotal': results[0][1]['total'], 'responseBytes': len(json.dumps(results[0][1]).encode())}
                    if state == 'cold':
                        assert len(header_reads)-before == 1, 'Cold headers were duplicated'
                    else:
                        assert len(header_reads)-before == 0, 'Warm header cache missed'
            report['sampleCandidates'] = results[0][1]['candidates'][:3]
            return report
    finally:
        reader._header = original_header


def smoke(root, model_path, output):
    """Build, infer once, persist an isolated snapshot and verify read-only concurrent access."""
    output.mkdir(parents=True, exist_ok=True)
    process_cpu = time.process_time()
    child_before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix='public-shadow-extract-') as temporary:
        graph = build_graph(root, Path(temporary))
        build_ms = (time.perf_counter()-start)*1000
        child_after = resource.getrusage(resource.RUSAGE_CHILDREN)
        original = digest({'nodes': graph['nodes'], 'edges': graph['edges']})
        disabled = capture_integration_shadow(graph, root, model_path=None)
        assert disabled['metadata']['integrationShadow']['status'] == 'disabled'
        start = time.perf_counter()
        enabled = capture_integration_shadow(graph, root, model_path=model_path)
        shadow_ms = (time.perf_counter()-start)*1000
        assert enabled['nodes'] is graph['nodes'] and enabled['edges'] is graph['edges']
        assert digest({'nodes': enabled['nodes'], 'edges': enabled['edges']}) == original
        store = ProjectStore(output/'isolated-store')
        snapshot = 'public-shadow-20261211'
        path = store.data_dir/'maps/projects/pilot'/snapshot/'atlas-graph.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        write_snapshot(path, enabled)
        store.projects['pilot'] = {'id': 'pilot', 'name': 'Public GitDiagram pilot', 'path': str(root),
                                   'status': 'completed', '_graph': str(path)}
        def forbidden(*args, **kwargs):
            """Any graph hydration during candidate reads is a test failure."""
            raise AssertionError('Full graph hydrated during shadow read')
        store._published_snapshot = forbidden
        model = load_model(model_path)
        try:
            pages = asyncio.run(requests(store, snapshot))
            assert id(load_model(model_path)) == id(model)
            assert not store._published_graph
        finally:
            store.executor.shutdown(wait=True)
        metadata = graph.get('metadata', {})
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform != 'darwin':
            rss *= 1024
        report = {'scope': 'Real public GitDiagram graph; actual FastMCP tool dispatch to production HTTP ASGI routes; no socket transport',
                  'sourceRoot': str(root), 'modelVersion': model.version,
                  'nodes': len(graph['nodes']), 'edges': len(graph['edges']),
                  'graphBuildMs': build_ms, 'shadowInferenceMs': shadow_ms,
                  'childBuildCpuSeconds': child_after.ru_utime+child_after.ru_stime-child_before.ru_utime-child_before.ru_stime,
                  'processCpuSeconds': time.process_time()-process_cpu, 'processPeakRssBytes': rss,
                  'graphFactsPreserved': True, 'fullGraphHydratedDuringReads': False,
                  'residentModelInstances': 1, 'sourceHashCount': len(metadata.get('sourceFileHashes', {})),
                  'analysisDiagnostics': metadata.get('analysisDiagnostics'),
                  'shadow': {key: value for key, value in enabled['metadata']['integrationShadow'].items() if key != 'candidates'},
                  'scenarios': pages}
        (output/'report.json').write_text(json.dumps(report, indent=2)+'\n')
        print(json.dumps({key: value for key, value in report.items() if key not in ('scenarios','analysisDiagnostics')}))
        return report


def main():
    """Require explicit public source and isolated output paths; never touch installed Atlas state."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    smoke(args.root.resolve(), args.model.resolve(), args.output.resolve())


if __name__ == '__main__':
    main()
