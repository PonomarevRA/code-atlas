"""Owned loopback fixture for the real pattern page; never touches installed Atlas state."""
import argparse
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import tempfile

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

from atlas.grouping import GROUPING_VERSION
from atlas.pattern_map_api import register_pattern_map_routes
from atlas.progressive_map import write_progressive_map
from atlas.source_viewer import read_node_source
from atlas.store import ProjectStore, StoreError
from atlas.color_schemes import scheme_catalog, scheme_styles


def fixture_app(directory):
    """Serve actual frontend/API modules with deterministic temporary source and snapshot data."""
    root = Path(directory)
    store = ProjectStore(root / 'state')
    nodes = []
    for file in range(120):
        path = root / 'src' / f'File{file}.cs'
        path.parent.mkdir(exist_ok=True)
        path.write_text('\n'.join(f'// captured fixture line {line}' for line in range(1, 100)), encoding='utf-8')
        for symbol in range(30):
            nodes.append({'id': f'n{file}:{symbol}', 'label': f'Method{symbol}()', 'kind': 'method',
                          'file': f'src/File{file}.cs', 'line': symbol + 1, 'codeProjectId': f'P{file % 5}',
                          'community': 'group', 'description': 'deferred-heavy-fact-' * 100})
    # A malicious captured label is plain text in both the DOM list and canvas.
    nodes[0]['label'] = '<img src=x onerror="window.injected=true">'
    graph = {'nodes': nodes, 'edges': [{'source': f'n{i}:0', 'target': f'n{(i + 1) % 120}:0', 'relation': 'calls'} for i in range(120)],
             'communities': [{'id': 'group', 'nodeCount': len(nodes)}], 'communityEdges': [],
             'codeProjects': [{'id': f'P{i}', 'label': f'Project {i}', 'nodeCount': 720} for i in range(5)],
             'metadata': {'snapshotId': 'fixture-rev', 'groupingVersion': GROUPING_VERSION,
                          'groupingProvider': 'graphistry', 'analysisStatus': 'partial'}}
    snapshot = store.data_dir / 'fixture-rev' / 'atlas-graph.json'
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    store.projects['fixture'] = {'id': 'fixture', 'path': str(root), '_graph': str(snapshot)}
    write_progressive_map(store.data_dir, snapshot, graph)
    empty = {**graph, 'nodes': [], 'edges': [], 'communities': [], 'codeProjects': [],
             'metadata': {**graph['metadata'], 'snapshotId': 'fixture-empty'}}
    empty_path = store.data_dir / 'fixture-empty' / 'atlas-graph.json'
    empty_path.parent.mkdir()
    empty_path.write_text(json.dumps(empty), encoding='utf-8')
    store.projects['empty'] = {'id': 'empty', '_graph': str(empty_path)}
    write_progressive_map(store.data_dir, empty_path, empty)
    raw = {node['id']: node for node in nodes}

    @asynccontextmanager
    async def lifespan(_app):
        """Stop store-owned workers on fixture shutdown."""
        yield
        store.close()

    app = FastAPI(lifespan=lifespan)

    @app.exception_handler(StoreError)
    async def error(_request, exc):
        """Match the product error envelope."""
        return JSONResponse({'error': str(exc)}, status_code=exc.status)

    register_pattern_map_routes(app, store)

    @app.post('/api/projects/fixture/source')
    def source(body: dict):
        """Exercise the shared reader through its real scoped source protocol."""
        if body.get('snapshotId') != 'fixture-rev' or body.get('nodeId') not in raw:
            raise StoreError('Снимок изменился.', 409)
        return read_node_source(root, raw[body['nodeId']], 'fixture-rev')

    @app.get('/api/color-schemes')
    def schemes():
        """Expose the product's real built-in palettes without executable mods."""
        return scheme_catalog(None, safe=True)

    @app.get('/api/color-schemes/styles.css')
    def styles():
        """Serve the matching stylesheet used by the installed page."""
        from fastapi.responses import Response
        return Response(scheme_styles(scheme_catalog(None, safe=True)), media_type='text/css')

    if os.environ.get('AG_DESIGN_AUDIT_DIR'):
        app.mount('/__audit', StaticFiles(directory=os.environ['AG_DESIGN_AUDIT_DIR']))
    app.mount('/', StaticFiles(directory=Path(__file__).resolve().parents[1] / 'web', html=True))
    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=18432)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='atlas-pattern-fixture-') as directory:
        uvicorn.run(fixture_app(directory), host='127.0.0.1', port=args.port, log_level='warning')
