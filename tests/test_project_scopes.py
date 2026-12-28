"""Принадлежность подпроектам выводится только из манифестов сохранённого графа."""

from copy import deepcopy
import hashlib

import pytest

from atlas import project_scopes
from atlas.grouping import enrich_graph
from atlas.project_scopes import UNASSIGNED_PROJECT, assign_code_projects


def test_nested_projects_exact_path_boundaries_and_unassigned_nodes():
    """Вложенный проект имеет приоритет; префикс имени каталога не создаёт принадлежность."""
    nodes = [
        {"id": "root", "file": "src/App/App.csproj"},
        {"id": "root-code", "file": "src/App/Service.cs"},
        {"id": "nested", "file": "src/App/Child/Child.csproj"},
        {"id": "nested-code", "file": "src/App/Child/Service.cs"},
        {"id": "lookalike", "file": "src/Application/Service.cs"},
        {"id": "external", "kind": "external", "file": "src/App/System.cs"},
        {"id": "empty", "file": ""},
        {"id": "traversal", "file": "src/App/../Other.cs"},
        {"id": "windows", "file": "src\\App\\Windows.cs"},
    ]
    projects = assign_code_projects(nodes)
    by_node = {node["id"]: node["codeProjectId"] for node in nodes}
    assert by_node["root"] == by_node["root-code"] == by_node["windows"]
    assert by_node["nested"] == by_node["nested-code"]
    assert by_node["root"] != by_node["nested"]
    for identifier in ("lookalike", "external", "empty", "traversal"):
        assert by_node[identifier] == UNASSIGNED_PROJECT
    assert sum(project["nodeCount"] for project in projects) == len(nodes)
    assert next(project for project in projects if project["id"] == UNASSIGNED_PROJECT)["nodeCount"] == 4


def test_multiple_manifests_in_one_directory_do_not_invent_ownership():
    """Неоднозначный обычный файл не приписывается произвольному проекту."""
    nodes = [
        {"id": "one", "file": "src/One.csproj"},
        {"id": "two", "file": "src/Two.csproj"},
        {"id": "shared", "file": "src/Shared.cs"},
    ]
    assign_code_projects(nodes)
    assert nodes[0]["codeProjectId"] != nodes[1]["codeProjectId"]
    assert nodes[2]["codeProjectId"] == UNASSIGNED_PROJECT


def test_enrichment_adds_project_catalog_without_mutating_source():
    """Обогащение не меняет исходные узлы и стабильно назначает ID подпроектов."""
    source = {"nodes": [{"id": "manifest", "file": "package.json"}, {"id": "code", "file": "src/a.js"}], "edges": [], "metadata": {}}
    before = deepcopy(source)
    first = enrich_graph(source)
    assert source == before
    second = enrich_graph({**source, "nodes": list(reversed(source["nodes"]))})
    assert first["codeProjects"] == second["codeProjects"]
    assert len(first["codeProjects"]) == 2
    assert first["nodes"][0]["codeProjectId"] == first["nodes"][1]["codeProjectId"]


def _scope(language='typescript', directory='src', **overrides):
    """Create complete synthetic captured folder evidence without reading a checkout."""
    identity = f'{language}:{directory}'
    return {'id': 'logical-' + hashlib.sha256(identity.encode()).hexdigest()[:16],
            'label': directory, 'path': directory, 'kind': 'logical-area',
            'language': language, 'sourceRoot': '.', 'confidence': 'folder-heuristic',
            'ruleId': language + '-projects', 'modId': 'language-' + language,
            'modFingerprint': 'a' * 64, 'sourceKind': 'snapshot-captured-source',
            'discoveryVersion': 'project-discovery-v1', **overrides}


def test_late_member_reuses_only_exact_file_language_and_keeps_facts_separate():
    """A same-folder HTML scope cannot hide the existing owner of one precise TS file."""
    facts = _scope()
    nodes = [{'id': 'captured', 'file': 'src/app.ts', 'codeProjectFacts': facts},
             {'id': 'html', 'file': 'src/index.html', 'codeProjectFacts': _scope('html')},
             {'id': 'late', 'file': 'src\\app.ts', 'memberFacts': {'language': 'typescript'}},
             {'id': 'other-file', 'file': 'src/other.ts'}]
    assign_code_projects(nodes)
    assert nodes[2]['codeProjectId'] == facts['id']
    assert nodes[2]['codeProjectAssignment'] == {
        'basis': 'same-file-captured-consensus', 'confidence': 'captured-file-membership',
        'file': 'src/app.ts', 'language': 'typescript', 'projectId': facts['id']}
    assert 'codeProjectFacts' not in nodes[2]
    assert nodes[3]['codeProjectId'] == UNASSIGNED_PROJECT
    assert nodes[0]['codeProjectFacts'] is facts


@pytest.mark.parametrize('change', [
    {'modFingerprint': 'b' * 64}, {'confidence': 'other-evidence'},
    {'sourceHash': 'c' * 64}, {'label': 'Different source description'},
])
def test_full_descriptor_conflict_blocks_late_member_and_ancestor_fallback(change):
    """Even a shared ID cannot conceal different complete source/provenance descriptors."""
    facts = _scope()
    nodes = [{'id': 'package', 'file': 'package.json'},
             {'id': 'one', 'file': 'src/app.ts', 'codeProjectFacts': facts},
             {'id': 'two', 'file': 'src/app.ts', 'codeProjectFacts': _scope(**change)},
             {'id': 'late', 'file': 'src/app.ts'}]
    assign_code_projects(nodes)
    assert nodes[0]['codeProjectId'] != UNASSIGNED_PROJECT
    assert nodes[1]['codeProjectId'] == nodes[2]['codeProjectId'] == facts['id']
    assert nodes[3]['codeProjectId'] == UNASSIGNED_PROJECT
    assert nodes[3]['codeProjectAssignment']['basis'] == 'conflicting-file-captured-scope'


def test_malformed_same_file_claim_prevents_consensus_laundering():
    """A valid neighbor cannot turn invalid captured evidence into an apparently certain owner."""
    nodes = [{'id': 'one', 'file': 'src/app.ts', 'codeProjectFacts': _scope()},
             {'id': 'broken', 'file': 'src/app.ts', 'codeProjectFacts': _scope(modFingerprint='bad')},
             {'id': 'late', 'file': 'src/app.ts'}]
    assign_code_projects(nodes)
    assert nodes[2]['codeProjectId'] == UNASSIGNED_PROJECT


@pytest.mark.parametrize('change', [
    {'kind': ['logical-area']}, {'label': None}, {'ruleId': 1}, {'modId': []},
    {'sourceRoot': '../src'}, {'buildProjectId': False}, {'modFingerprint': {}},
    {'discoveryVersion': 'other'}, {'sourceKind': True}, {'path': 'outside'},
])
def test_matching_project_id_never_overrides_invalid_facts(change):
    """A malformed row after a valid row must still block same-file inheritance."""
    facts = _scope()
    nodes = [{'id': 'one', 'file': 'src/app.ts', 'codeProjectFacts': facts},
             {'id': 'bad', 'file': 'src/app.ts', 'codeProjectFacts': {**facts, **change}},
             {'id': 'late', 'file': 'src/app.ts'}]
    assign_code_projects(nodes)
    assert nodes[0]['codeProjectId'] == facts['id']
    for node in nodes[1:]:
        assert node['codeProjectId'] == UNASSIGNED_PROJECT
        assert node['codeProjectAssignment']['basis'] == 'conflicting-file-captured-scope'


def test_parent_validation_is_local_to_the_current_path_and_evidence(monkeypatch):
    """Validate equivalent parent facts once and reject an edited parent on the next pass."""
    manifest = 'src/package.json'
    parent = {**_scope(), 'id': 'project-' + hashlib.sha256(manifest.encode()).hexdigest()[:16],
              'manifest': manifest, 'sourceHash': 'b' * 64, 'kind': 'build-project'}
    facts = _scope(buildProject=parent, buildManifest=manifest, buildProjectId=parent['id'])
    nodes = [{'id': 'one', 'file': 'src/app.ts', 'codeProjectFacts': facts},
             {'id': 'two', 'file': 'src/app.ts', 'codeProjectFacts': deepcopy(facts)},
             {'id': 'late', 'file': 'src/app.ts'},
             {'id': 'outside', 'file': 'elsewhere/app.ts', 'codeProjectFacts': facts}]
    checks = []
    validate = project_scopes._valid_captured_identity

    def counted(descriptor, scope):
        """Track full identity checks without replacing the validator."""
        checks.append(descriptor['id'])
        return validate(descriptor, scope)

    monkeypatch.setattr(project_scopes, '_valid_captured_identity', counted)
    assign_code_projects(nodes)
    assert checks == [facts['id'], parent['id']]
    assert nodes[2]['codeProjectId'] == facts['id']
    assert nodes[3]['codeProjectId'] == UNASSIGNED_PROJECT

    nodes[1]['codeProjectFacts']['buildProject']['sourceHash'] = []
    assign_code_projects(nodes)
    assert nodes[2]['codeProjectId'] == UNASSIGNED_PROJECT
    assert nodes[2]['codeProjectAssignment']['basis'] == 'conflicting-file-captured-scope'
    assert parent['sourceHash'] == 'b' * 64


def test_validation_budget_saturation_preserves_full_catalog_and_assignment(monkeypatch):
    """Missing cache capacity changes cost only, including repeated invalid rows."""
    facts = _scope()
    nodes = [{'id': str(i), 'file': f'src/app{i % 3}.ts', 'codeProjectFacts': dict(facts)}
             for i in range(6)]
    nodes[-1]['codeProjectFacts']['sourceRoot'] = 'outside'
    nodes.append({'id': 'late', 'file': 'src/app2.ts'})
    expected = deepcopy(nodes)
    projects = assign_code_projects(expected)
    monkeypatch.setattr(project_scopes, '_MAX_VALIDATED_IDENTITIES', 1)
    assert assign_code_projects(nodes) == projects
    assert nodes == expected
    assert nodes[-1]['codeProjectId'] == UNASSIGNED_PROJECT


@pytest.mark.parametrize('late', [
    {'file': '../src/app.ts'}, {'file': '/src/app.ts'}, {'file': ''},
    {'file': 'src/app.ts', 'kind': 'external'},
    {'file': 'src/app.ts', 'memberFacts': {'language': 'javascript'}},
])
def test_unsafe_external_or_language_conflicting_receivers_do_not_inherit(late):
    """Source membership cannot be transferred through unsafe paths or another language."""
    nodes = [{'id': 'captured', 'file': 'src/app.ts', 'codeProjectFacts': _scope()},
             {'id': 'late', **late}]
    assign_code_projects(nodes)
    assert nodes[1]['codeProjectId'] == UNASSIGNED_PROJECT
    assert 'codeProjectFacts' not in nodes[1]


def test_same_file_consensus_is_order_independent_and_recomputed_without_disk():
    """Reordering and repeating a snapshot read preserve membership and navigation evidence."""
    source = [{'id': 'captured', 'file': 'src/app.ts', 'codeProjectFacts': _scope()},
              {'id': 'same', 'file': 'src/app.ts', 'codeProjectFacts': _scope()},
              {'id': 'late', 'file': 'src/app.ts'}]
    first, reversed_nodes = deepcopy(source), list(reversed(deepcopy(source)))
    assign_code_projects(first)
    assign_code_projects(reversed_nodes)
    assert {node['id']: node for node in first} == {node['id']: node for node in reversed_nodes}
    repeated = deepcopy(first)
    assign_code_projects(repeated)
    assert repeated == first


@pytest.mark.parametrize('filename,manifest,language', [
    ('src/run.py', 'pyproject.toml', 'python'),
    ('web/run.js', 'package.json', 'javascript'),
    ('web/run.jsx', 'package.json', 'javascript'),
    ('web/run.mjs', 'package.json', 'javascript'),
    ('web/run.cjs', 'package.json', 'javascript'),
    ('web/run.ts', 'package.json', 'typescript'),
    ('web/run.tsx', 'package.json', 'typescript'),
])
def test_core_typed_manifest_fallback_distinguishes_python_and_node_without_mod_facts(filename, manifest, language):
    """Saved paths can separate two builds without activating a language/SDK provider."""
    nodes = [{'id': 'python', 'file': 'pyproject.toml'},
             {'id': 'node', 'file': 'package.json'},
             {'id': 'html', 'file': 'index.html', 'codeProjectFacts': _scope('html', '.')},
             {'id': 'ts', 'file': 'types.ts', 'codeProjectFacts': _scope('typescript', '.')},
             {'id': 'source', 'file': filename}]
    before = deepcopy(nodes)
    assign_code_projects(nodes)
    expected = nodes[0 if manifest == 'pyproject.toml' else 1]['codeProjectId']
    assert nodes[-1]['codeProjectId'] == expected
    assert nodes[-1]['codeProjectAssignment'] == {
        'basis': 'saved-manifest-language-compatibility', 'confidence': 'path-heuristic',
        'file': filename, 'language': language, 'projectId': expected, 'manifest': manifest}
    assert 'codeProjectFacts' not in nodes[-1]
    assert nodes[2]['codeProjectFacts'] == before[2]['codeProjectFacts']
    assert nodes[3]['codeProjectFacts'] == before[3]['codeProjectFacts']


def test_nearest_saved_package_wins_without_changing_captured_language_or_provenance():
    """A JS path assigned to a captured TS package does not broaden its SDK declarations."""
    manifest = 'child/package.json'
    facts = {'id': 'project-' + hashlib.sha256(manifest.encode()).hexdigest()[:16],
             'label': 'Captured TS label', 'path': 'child', 'manifest': manifest,
             'kind': 'build-project', 'language': 'typescript', 'sourceHash': 'b' * 64,
             'modId': 'language-typescript', 'ruleId': 'typescript-projects',
             'modFingerprint': 'a' * 64, 'sourceKind': 'snapshot-captured-source',
             'discoveryVersion': 'project-discovery-v1'}
    nodes = [{'id': 'root', 'file': 'package.json'},
             {'id': 'child-marker', 'file': manifest},
             {'id': 'captured-ts', 'file': 'child/source.ts', 'codeProjectFacts': facts},
             {'id': 'js', 'file': 'child/source.js'}]
    projects = assign_code_projects(nodes)
    assert nodes[-1]['codeProjectId'] == facts['id'] != nodes[0]['codeProjectId']
    captured = next(project for project in projects if project['id'] == facts['id'])
    assert {key: captured[key] for key in facts} == facts
    assert 'languages' not in captured
    assert 'codeProjectFacts' not in nodes[-1]


def test_nearest_incompatible_build_boundary_blocks_compatible_ancestor():
    """A child Python build cannot silently donate its JS file to an ancestor package."""
    nodes = [{'id': 'root', 'file': 'package.json'},
             {'id': 'child', 'file': 'child/pyproject.toml'},
             {'id': 'source', 'file': 'child/run.js'}]
    assign_code_projects(nodes)
    assert nodes[-1]['codeProjectId'] == UNASSIGNED_PROJECT
    assert nodes[-1]['codeProjectAssignment']['basis'] == 'no-compatible-saved-manifest'


def test_nearest_logical_boundary_cannot_become_a_build_or_fall_back_to_ancestor():
    """A folder scope stops the search but cannot substitute for a saved package marker."""
    nodes = [{'id': 'root', 'file': 'package.json'},
             {'id': 'html', 'file': 'child/index.html', 'codeProjectFacts': _scope('html', 'child')},
             {'id': 'source', 'file': 'child/run.js'}]
    assign_code_projects(nodes)
    assert nodes[-1]['codeProjectId'] == UNASSIGNED_PROJECT


def test_opaque_explicit_ambiguity_blocks_even_a_compatible_saved_package():
    """The presence of a package path cannot explain an opaque captured provider conflict."""
    nodes = [{'id': 'root', 'file': 'package.json'},
             {'id': 'child', 'file': 'child/package.json'},
             {'id': 'scope', 'file': 'child/app.ts', 'codeProjectFacts':
              _scope('typescript', 'child', boundaryStatus='ambiguous-build-providers')},
             {'id': 'source', 'file': 'child/run.js'}]
    assign_code_projects(nodes)
    assert nodes[-1]['codeProjectId'] == UNASSIGNED_PROJECT


def test_conflicting_saved_build_provenance_blocks_typed_fallback():
    """Different captured fingerprints for one package cannot be resolved by input order."""
    manifest = 'child/package.json'
    facts = {'id': 'project-' + hashlib.sha256(manifest.encode()).hexdigest()[:16],
             'label': 'Child', 'path': 'child', 'manifest': manifest,
             'kind': 'build-project', 'language': 'typescript', 'sourceHash': 'b' * 64,
             'modId': 'language-typescript', 'ruleId': 'typescript-projects',
             'modFingerprint': 'a' * 64, 'sourceKind': 'snapshot-captured-source',
             'discoveryVersion': 'project-discovery-v1'}
    nodes = [{'id': 'root', 'file': 'package.json'},
             {'id': 'child', 'file': manifest},
             {'id': 'one', 'file': 'child/one.ts', 'codeProjectFacts': facts},
             {'id': 'two', 'file': 'child/two.ts', 'codeProjectFacts': {**facts, 'modFingerprint': 'c' * 64}},
             {'id': 'source', 'file': 'child/run.js'}]
    assign_code_projects(nodes)
    assert nodes[-1]['codeProjectId'] == UNASSIGNED_PROJECT


@pytest.mark.parametrize('node', [
    {'file': '../app.js'}, {'file': '/app.js'}, {'file': ''},
    {'file': 'app.js', 'kind': 'external'}, {'file': 'app.js', 'kind': 'analysis-error'},
    {'file': 'app.js', 'kind': 'skill'}, {'file': 'app.js', 'kind': 'memory'},
    {'file': 'app.js', 'memberFacts': {'language': 'python'}},
    {'file': 'unknown.mts'}, {'file': 'unknown.cts'},
])
def test_typed_fallback_excludes_unsafe_unresolved_and_noncode_sources(node):
    """The narrow compatibility matrix cannot turn a reference or document into JS analysis."""
    nodes = [{'id': 'node', 'file': 'package.json'},
             {'id': 'python', 'file': 'pyproject.toml'}, {'id': 'source', **node}]
    assign_code_projects(nodes)
    assert nodes[-1]['codeProjectId'] == UNASSIGNED_PROJECT
    assert 'codeProjectFacts' not in nodes[-1]
