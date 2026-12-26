"""Contracts for the read-only, snapshot-bound functional import graph."""

from copy import deepcopy
from threading import Event

import pytest

from atlas.module_analysis import ModuleAnalysisError
from atlas.module_analysis import import_graph
from atlas.module_analysis.import_graph import build_import_graph


def _fixture():
    """Model Graphify's paired module and symbol edges for one import statement."""
    return {
        'metadata': {'analysisDiagnostics': {'analysisStatus': 'complete'}},
        'nodes': [
            {'id': 'app', 'file': 'src/app/main.ts'},
            {'id': 'file', 'file': 'src/lib/api.ts', 'label': 'lib/api.ts', 'kind': 'symbol'},
            {'id': 'get', 'file': 'src/lib/api.ts', 'label': 'get()', 'line': 5},
            {'id': 'other', 'file': 'src/lib/helpers.ts'},
            {'id': 'root', 'file': 'index.ts'},
        ],
        'edges': [
            {'source': 'app', 'target': 'file', 'relation': 'imports_from', 'source_location': 'L3'},
            {'source': 'app', 'target': 'get', 'relation': 'imports', 'line': 3},
            {'source': 'app', 'target': 'get', 'relation': 'imports', 'line': 3},
            {'source': 'file', 'target': 'other', 'relation': 're_exports', 'line': 7},
            {'source': 'app', 'target': 'file', 'relation': 'dynamic_import', 'line': 9},
            {'source': 'file', 'target': 'app', 'relation': 'calls', 'line': 4},
        ],
    }


def test_import_sites_deduplicate_and_preserve_order_provenance_and_isolated_files():
    """File and symbol facts at the same line count once. Same-folder imports remain visible."""
    graph = _fixture()
    original = deepcopy(graph)
    result = build_import_graph(graph)
    assert graph == original
    graph['nodes'].reverse()
    graph['edges'].reverse()
    assert result == build_import_graph(graph)
    assert [b['id'] for b in result['blocks']] == ['.', 'src/app', 'src/lib']
    assert result['blocks'][2]['interfaces'] == [
        {'name': 'get()', 'line': 5, 'file': 'src/lib/api.ts', 'nodeId': 'get', 'basis': 'imported-symbol'}]
    assert result['blocks'][2]['files'] == ['src/lib/api.ts', 'src/lib/helpers.ts']
    assert len(result['imports']) == 3
    assert result['coverage']['duplicates'] == 1
    assert not result['coverage']['partial']
    edge, = result['edges']
    assert (edge['source'], edge['target'], edge['count']) == ('src/app', 'src/lib', 2)
    left, right = edge['evidence']
    assert [left['line'], right['line']] == [3, 9]
    assert {fact['targetNodeId'] for fact in left['facts']} == {'file', 'get'}
    assert right['deferred']
    shallow = build_import_graph(graph, depth=1)
    assert not shallow['edges'] and len(shallow['imports']) == 3
    assert not shallow['blocks'][1]['interfaces']


def test_uncertain_imports_and_missing_ownership_stay_out_of_topology():
    """Never promote stale hashes, ambiguous resolution or synthetic modules to local facts."""
    graph = _fixture()
    graph['metadata']['sourceFileHashes'] = {'src/app/main.ts': 'a' * 64}
    graph['nodes'].extend([
        {'id': 'external', 'kind': 'external', 'file': 'outside.js'},
        {'id': 'bad', 'file': '../escape.py'},
        {'id': 'stub', 'file': 'playwright', 'kind': 'symbol', '_origin': 'ast'},
    ])
    graph['edges'] = [
        {'source': 'app', 'target': 'get', 'relation': 'imports', 'confidence': 'INFERRED'},
        {'source': 'app', 'target': 'get', 'relation': 'imports', 'sourceHash': 'b' * 64},
        {'source': 'app', 'target': 'get', 'relation': 'imports', 'source_file': 'wrong.ts'},
        {'source': 'app', 'target': 'external', 'relation': 'imports'},
        {'source': 'app', 'target': 'bad', 'relation': 'imports'},
        {'source': 'app', 'target': 'missing', 'relation': 'imports'},
        {'source': 'app', 'target': 'stub', 'relation': 'dynamic_import'},
    ]
    result = build_import_graph(graph)
    assert not result['edges'] and not result['imports']
    assert result['blocks'][0]['files'] == ['index.ts']
    coverage = result['coverage']
    assert coverage['status'] == 'partial' and coverage['external'] == 1
    assert coverage['uncertain'] == 3 and coverage['unresolved'] == 3
    assert coverage['unknownNodes'] == 1


def test_visibility_does_not_promote_unexported_js_or_python_naming_conventions():
    """Visibility of a member alone does not show that a JS module exports it."""
    graph = _fixture()
    graph['edges'] = []
    graph['nodes'].extend([
        {'id': 'js', 'file': 'client.js', 'memberFacts': {'language': 'javascript', 'visibility': 'public', 'name': 'x'}},
        {'id': 'py', 'file': 'main.py', 'memberFacts': {'visibility': 'public', 'visibilityKind': 'naming-convention', 'name': 'run'}},
        {'id': 'go', 'file': 'main.go', 'memberFacts': {'visibility': 'public', 'visibilityKind': 'package-export', 'name': 'Open'}},
        {'id': 'ts', 'file': 'index.ts', 'exported': True, 'label': 'read'},
    ])
    result = build_import_graph(graph)
    assert [i['name'] for i in result['blocks'][0]['interfaces']] == ['read', 'Open']
    assert 'no-import-evidence' in result['coverage']['unknownReasons']


def test_cancel_and_limits_are_distinct_from_absent_imports(monkeypatch):
    """Cancellation and resource exhaustion never produce misleading empty data."""
    cancel = Event()
    cancel.set()
    with pytest.raises(ModuleAnalysisError) as error:
        build_import_graph(_fixture(), cancel_event=cancel)
    assert error.value.status == 499
    with pytest.raises(ModuleAnalysisError) as error:
        build_import_graph(_fixture(), depth=True)
    assert error.value.status == 400
    monkeypatch.setattr(import_graph, 'MAX_IMPORTS', 2)
    with pytest.raises(ModuleAnalysisError) as error:
        build_import_graph(_fixture())
    assert error.value.status == 413


def test_real_graphify_imports_and_reexports(tmp_path):
    """Capture Python and TypeScript files without executing them, using real provider output."""
    pytest.importorskip('graphify')
    from graphify.extract import extract
    from tools.graphify_comparison.adapter import normalize_graph

    sources = {
        'app/main.py': 'from lib.api import run\nimport lib.api\nimport os\nrun()\n',
        'lib/api.py': 'def run(): return 1\n',
        'lib/__init__.py': '',
        'web/index.ts': "import {get} from '../app/client';\nget();\n",
        'app/client.ts': 'export function get(){ return 42; }\n',
        'facade/index.ts': "export { get } from '../app/client';",
    }
    paths = []
    for name, source in sources.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(source)
        paths.append(path)
    raw = extract(paths, cache_root=tmp_path, root=tmp_path, parallel=False)
    graph = normalize_graph(raw, tmp_path / 'graph.json')
    result = build_import_graph(graph)
    assert {(e['source'], e['target']): e['count'] for e in result['edges']} == {
        ('app', 'lib'): 2, ('web', 'app'): 1, ('facade', 'app'): 1}
    assert {i['name'] for b in result['blocks'] for i in b['interfaces']} == {'run()', 'get()'}
    assert result['coverage']['external'] == 1
