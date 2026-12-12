"""Verify module-selected Python and JavaScript context through snapshot readers."""

from hashlib import sha256
from pathlib import Path

import pytest

from atlas.enrichment_pipeline import enrich_snapshot
from atlas.graph_context import read_graph_node
from atlas.javascript_runtime import capture_javascript_runtime, javascript_runtime_facts
from atlas.mod_analysis import active_analysis_rules
from atlas.mod_store import ModStore
from atlas.project_discovery import capture_project_scopes
from atlas.project_file_inventory import project_file_inventory
from atlas.python_runtime import capture_python_runtime, python_runtime_facts


PYTHON_HEADER = '#define PY_VERSION "3.16.0a2+dev"\n'
V8_HEADER = """#define V8_MAJOR_VERSION 16
#define V8_MINOR_VERSION 1
#define V8_BUILD_NUMBER 2
#define V8_PATCH_LEVEL 3
"""


def _file(root: Path, file: str, text: str):
    """Write one controlled source or manifest fixture."""
    path = root / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def _node(file, label):
    """Represent one captured path as a small Graphify-style node."""
    return {'id': file, 'label': label, 'kind': 'function', 'file': file, 'line': 1}


def _rules(tmp_path, root):
    """Select the actual bundled mod through the inventory and normal activation code."""
    store = ModStore(tmp_path / 'atlas-data')
    inventory = project_file_inventory(root)
    return store, inventory, active_analysis_rules(store, inventory=inventory)


def _cpython(root):
    """Supply the paired CPython identity witnesses."""
    _file(root, 'Include/patchlevel.h', PYTHON_HEADER)
    _file(root, 'Python/ceval.c', 'int _PyEval_EvalFrameDefault(void) { return 1; }')


def _v8(root):
    """Supply the paired V8 identity witnesses."""
    _file(root, 'include/v8-version.h', V8_HEADER)
    _file(root, 'include/v8.h', '#ifndef INCLUDE_V8_H_\n#define INCLUDE_V8_H_\n#endif\n')


def _facts(snapshot, file):
    """Open the normal snapshot node detail response."""
    return read_graph_node(snapshot, file)['analysisFacts']


def test_cpython_distinguishes_python_library_from_c_implementation(tmp_path):
    """A discovered runtime profile works for Python and non-Python nodes in one tree."""
    root = tmp_path / 'source'
    _cpython(root)
    _file(root, 'Lib/asyncio/task.py', 'def schedule(): return 42\n')
    _file(root, 'Objects/listobject.c', 'int resize(void) { return 1; }')
    files = ['Lib/asyncio/task.py', 'Objects/listobject.c']
    graph = {'nodes': [_node(file, label) for file, label in zip(files, ['schedule()', 'resize()'])], 'edges': []}
    store, inventory, rules = _rules(tmp_path, root)
    snapshot = enrich_snapshot(graph, root, analysis_rules=rules, file_inventory=inventory)
    assert [node['id'] for node in snapshot['nodes']][:2] == files
    library = _facts(snapshot, files[0])['languageRuntimeContext']
    model = _facts(snapshot, files[1])['languageRuntimeContext']
    assert library['sourceProfile']['area']['id'] == 'stdlib'
    assert model['sourceProfile']['area']['id'] == 'object-model'
    assert not library['evaluated'] and not model['evaluated']
    assert library['sourceProfile']['declaredVersion'] == '3.16.0a2+dev'
    assert library['sourceProfile']['sources'][0] == {
        'file': 'Include/patchlevel.h', 'sourceHash': sha256(PYTHON_HEADER.encode()).hexdigest(),
    }
    # Project settings change future captures only.
    store.enable('language-python', None, False)
    disabled = active_analysis_rules(store, inventory=inventory)
    fresh = enrich_snapshot(graph, root, analysis_rules=disabled, file_inventory=inventory)
    assert 'languageRuntimeContext' not in _facts(fresh, files[1])
    (root / 'Include/patchlevel.h').unlink()
    assert _facts(snapshot, files[1])['languageRuntimeContext'] == model


def test_v8_separates_native_torque_and_javascript_layers_when_enabled(tmp_path):
    """The JavaScript mod classifies native engine files from captured relative paths."""
    root = tmp_path / 'source'
    _v8(root)
    expected = {
        'src/builtins/builtins-array.cc': 'builtins',
        'src/builtins/array-foreach.tq': 'torque-source',
        'test/mjsunit/array-foreach.js': 'javascript-tests',
        'src/d8/example.js': 'engine-javascript',
    }
    for file in expected:
        _file(root, file, '')
    store, inventory, rules = _rules(tmp_path, root)
    captures = capture_javascript_runtime(root, [], rules)
    assert captures['sourceProfile']['declaredVersion'] == '16.1.2.3'
    for file, area in expected.items():
        facts = javascript_runtime_facts({'source_file': file}, captures)
        assert facts['sourceProfile']['area']['id'] == area
        assert facts['sourceProfile']['area']['file'] == file
    for invalid in ('src-fake/builtins/array.cc', '../src/main.cc', '/src/main.cc', 'src/main.json'):
        assert javascript_runtime_facts({'file': invalid}, captures) is None
    assert javascript_runtime_facts({'file': 'src/main.cc', 'kind': 'external'}, captures) is None
    store.enable('language-javascript', None, False)
    assert capture_javascript_runtime(root, [], active_analysis_rules(store, inventory=inventory)) == {}


def test_literal_pyproject_and_package_json_facts_are_kept_separate(tmp_path):
    """Ordinary package contexts carry independent manifest declarations, with no tool execution."""
    root = tmp_path / 'source'
    python_manifest = '[project]\nname = "hello"\nrequires-python = ">=3.12"\n[build-system]\nbuild-backend = "hatchling.build"\n'
    javascript_manifest = '{"name":"hello-js","type":"module","engines":{"node":">=22"}}'
    _file(root, 'python/pyproject.toml', python_manifest)
    _file(root, 'javascript/package.json', javascript_manifest)
    _file(root, 'python/src/app/main.py', 'def run(): return 1\n')
    _file(root, 'python/src/core/util.py', 'def util(): return 2\n')
    _file(root, 'javascript/src/main.js', 'export function run() { return 1; }\n')
    files = ('python/src/app/main.py', 'python/src/core/util.py', 'javascript/src/main.js')
    graph = {'nodes': [_node(file, 'run()') for file in files], 'edges': []}
    _, inventory, rules = _rules(tmp_path, root)
    snapshot = enrich_snapshot(graph, root, analysis_rules=rules, file_inventory=inventory)
    python_parent = _facts(snapshot, files[0])['languageRuntimeContext']['project']
    assert _facts(snapshot, files[1])['languageRuntimeContext']['project'] == python_parent
    assert python_parent['declarations'] == {
        'name': 'hello', 'requiresPython': '>=3.12', 'buildBackend': 'hatchling.build',
    }
    assert python_parent['sources'][0]['sourceHash'] == sha256(python_manifest.encode()).hexdigest()
    javascript = _facts(snapshot, files[2])['languageRuntimeContext']
    assert 'sourceProfile' not in javascript
    assert javascript['project']['declarations'] == {'name': 'hello-js', 'type': 'module', 'nodeEngine': '>=22'}
    assert javascript['project']['sources'][0]['sourceHash'] == sha256(javascript_manifest.encode()).hexdigest()
    assert 'languageRuntimeContext' not in _facts(graph, files[0])


def test_changed_and_invalid_manifest_do_not_prove_a_declaration(tmp_path):
    """Discovery binds a manifest hash, and a later divergent or malformed read is explicit."""
    root = tmp_path / 'source'
    path = _file(root, 'pyproject.toml', '[project]\nrequires-python = ">=3.12"\n')
    _file(root, 'main.py', 'print("hello")\n')
    _, _, rules = _rules(tmp_path, root)
    graph = {'nodes': [_node('main.py', 'main()')], 'edges': []}

    def projects():
        return capture_project_scopes(graph, root, rules)['metadata']['projectDiscovery']['projects']

    saved_projects = projects()
    path.write_text('[project]\nrequires-python = ["broken"\n', encoding='utf-8')
    raced, = capture_python_runtime(root, saved_projects, rules)['projects'].values()
    malformed, = capture_python_runtime(root, projects(), rules)['projects'].values()
    assert raced['reasons'] == ['project-manifest-changed'] and not raced['sources']
    assert malformed['reasons'] == ['manifest-unparsed'] and malformed['sources']
    for result in (raced, malformed):
        assert result['status'] == 'partial'
        assert 'declarations' not in result


@pytest.mark.parametrize('kind', ['cpython', 'v8'])
def test_profile_requires_both_regular_identity_markers(tmp_path, kind):
    """Symlink markers cannot identify a runtime or furnish out-of-root source hashes."""
    root = tmp_path / 'source'
    if kind == 'cpython':
        _cpython(root)
        file = 'Python/ceval.c'
        _file(root, 'Lib/sample.py', 'pass\n')
        capture = capture_python_runtime
    else:
        _v8(root)
        file = 'include/v8.h'
        _file(root, 'test/mjsunit/hello.js', '')
        capture = capture_javascript_runtime
    witness = root / file
    outside = _file(tmp_path, 'outside.txt', witness.read_text(encoding='utf-8'))
    witness.unlink()
    witness.symlink_to(outside)
    _, _, rules = _rules(tmp_path, root)
    assert capture(root, [], rules) == {}


def test_project_context_budget_is_explicit(tmp_path, monkeypatch):
    """A capped declaration pass reports omitted project contexts."""
    from atlas import python_javascript_context

    root = tmp_path / 'source'
    files = []
    for package in ('first', 'second'):
        file = package + '/main.py'
        _file(root, file, 'pass\n')
        _file(root, package + '/pyproject.toml', '[project]\nname = "sample"\n')
        files.append(file)
    _, _, rules = _rules(tmp_path, root)
    graph = {'nodes': [_node(file, file) for file in files], 'edges': []}
    projects = capture_project_scopes(graph, root, rules)['metadata']['projectDiscovery']['projects']
    monkeypatch.setattr(python_javascript_context, 'MAX_PROJECTS', 1)
    captured = capture_python_runtime(root, projects, rules)
    assert len(captured['projects']) == 1
    assert captured['truncated'] is True and captured['sourceProfile'] is None
