"""Static project-context fixtures for JPMS, Go modules and workspaces."""
from hashlib import sha256
import json
from pathlib import Path

import pytest

from atlas import go_project_context, java_project_context
from atlas.project_discovery import capture_project_scopes


def _rules(language, provider):
    """Use the actual builtin project declaration with synthetic freeze provenance."""
    project_root = Path(__file__).resolve().parents[1]
    manifest = json.loads((project_root / 'mods' / f'language-{language}' / 'mod.json').read_text())
    rule, = manifest['analysis']['projectRules']
    assert rule['runtimeAnalysis'] == provider.STRATEGY
    return {'projectRules': [dict(rule, modId=manifest['id'], modFingerprint='a' * 64)]}


def _discover(root, language, provider, source_files):
    """Exercise source-adjacent discovery before capturing the immutable context."""
    rules = _rules(language, provider)
    graph = {'nodes': [{'id': f'node-{index}', 'file': source}
                       for index, source in enumerate(source_files)]}
    captured = capture_project_scopes(graph, root, rules)
    projects = captured['metadata']['projectDiscovery']['projects']
    contexts = provider.capture_contexts(root, projects, rules)
    return captured, projects, contexts


def _write(root, relative, text):
    """Write a synthetic input and return its exact source fingerprint."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode('utf-8')
    path.write_bytes(data)
    return sha256(data).hexdigest()


def test_openjdk_style_descriptor(tmp_path):
    """Capture a Java module and service declarations with exact source positions."""
    descriptor = 'src/java.base/share/classes/module-info.java'
    digest = _write(tmp_path, descriptor, """/* heading
   heading line 2 */
open module java . base {
    requires static transitive java.logging;
    exports java.lang;
    exports jdk.internal.test to
        java.management, java.sql;
    opens java.lang.reflect to test.framework;
    uses java.nio.file.spi.FileSystemProvider;
    provides java.nio.file.spi.FileSystemProvider
        with jdk.internal.fs.Provider;
}
""")
    common = 'src/java.base/share/classes/java/lang/Object.java'
    overlay = 'src/java.base/unix/classes/java/lang/ProcessImpl.java'
    _write(tmp_path, common, 'package java.lang; class Object {}')
    _write(tmp_path, overlay, 'package java.lang; class ProcessImpl {}')
    graph, _, result = _discover(tmp_path, 'java', java_project_context, [common, overlay])
    contexts = result['projects']
    context, = contexts.values()
    assert result['sourceProfile'] is None
    assert context['module'] == 'java.base'
    assert context['openModule'] is True
    assert context['evaluated'] is False
    assert context['status'] == 'declared'
    assert context['line'] == 3
    assert context['sources'] == [{'file': descriptor, 'sourceHash': digest}]
    assert context['requires'] == [{'module': 'java.logging', 'modifiers': ['static', 'transitive'], 'line': 4}]
    assert context['exports'][1] == {'package': 'jdk.internal.test', 'targets': ['java.management', 'java.sql'], 'line': 6}
    assert context['opens'] == [{'package': 'java.lang.reflect', 'targets': ['test.framework'], 'line': 8}]
    assert context['provides'] == [{'service': 'java.nio.file.spi.FileSystemProvider',
                                    'implementations': ['jdk.internal.fs.Provider'], 'line': 10}]
    assert graph['nodes'][1].get('codeProjectFacts', {}).get('buildManifest') is None


def test_java_budget_and_changed_descriptor(tmp_path, monkeypatch):
    """Respect Java directive limits, explicit mod off and a stale source fingerprint."""
    descriptor = 'packages/module-info.java'
    source = 'packages/p/A.java'
    _write(tmp_path, source, 'package p; class A {}')
    _write(tmp_path, descriptor, 'module a { exports p; requires java.xml; }')
    monkeypatch.setattr(java_project_context, 'MAX_DIRECTIVES', 1)
    _, projects, result = _discover(tmp_path, 'java', java_project_context, [source])
    limited, = result['projects'].values()
    assert limited['status'] == 'partial'
    assert limited['reasons'] == ['directive-budget']
    assert limited['requires'] == []
    assert java_project_context.capture_contexts(tmp_path, projects, {})['projects'] == {}
    _write(tmp_path, descriptor, 'module b {}')
    changed, = java_project_context.capture_contexts(
        tmp_path, projects, _rules('java', java_project_context))['projects'].values()
    assert changed['reasons'] == ['project-manifest-changed']
    assert 'module' not in changed


def test_go_std_and_cmd_keep_separate_module_boundaries(tmp_path):
    """Bind the std and cmd descriptors independently and keep workspace evidence scoped."""
    std = 'src/go.mod'
    cmd = 'src/cmd/go.mod'
    std_digest = _write(tmp_path, std, 'module std\n\ngo 1.28\n')
    cmd_digest = _write(tmp_path, cmd, 'module cmd\ngo 1.28\ntoolchain go1.28.1\n')
    work_digest = _write(tmp_path, 'src/go.work', 'go 1.28\nuse (\n  ./cmd // local\n  "../dir with space"\n)\n')
    files = ['src/runtime/proc.go', 'src/cmd/compile/main.go']
    for file in files:
        _write(tmp_path, file, 'package sample')
    _, _, result = _discover(tmp_path, 'go', go_project_context, files)
    contexts = {item['module']['value']: item for item in result['projects'].values()}
    assert set(contexts) == {'std', 'cmd'}
    assert contexts['std']['go'] == {'value': '1.28', 'line': 3}
    assert contexts['cmd']['toolchain'] == {'value': 'go1.28.1', 'line': 3}
    assert contexts['std']['inDeclaredWorkspace'] is False
    assert contexts['cmd']['inDeclaredWorkspace'] is True
    assert contexts['cmd']['workspace']['uses'] == [
        {'path': 'src/cmd', 'line': 3}, {'path': 'dir with space', 'line': 4}
    ]
    assert contexts['std']['sources'] == [{'file': std, 'sourceHash': std_digest},
                                           {'file': 'src/go.work', 'sourceHash': work_digest}]
    assert contexts['cmd']['sources'][0] == {'file': cmd, 'sourceHash': cmd_digest}


def test_go_rejects_external_workspace_targets_and_keeps_unknown(tmp_path):
    """Unsupported workspace targets cannot establish absence from the workspace."""
    _write(tmp_path, 'cmd/go.mod', 'module example.org/test\nrequire (\n go v1.2.3\n)\ngo 1.25.0//comment\n')
    _write(tmp_path, 'go.work', 'use (\n ../outside\n /absolute/location\n "dir\n)\n')
    source = 'cmd/main.go'
    _write(tmp_path, source, 'package main')
    _, _, result = _discover(tmp_path, 'go', go_project_context, [source])
    context, = result['projects'].values()
    assert context['go'] == {'value': '1.25.0', 'line': 5}
    assert context['status'] == 'partial'
    assert context['workspace']['uses'] == []
    assert context['inDeclaredWorkspace'] is None
    assert 'workspace-use-not-captured' in context['reasons']


@pytest.mark.parametrize('language,provider,manifest', [
    ('java', java_project_context, 'module-info.java'),
    ('go', go_project_context, 'go.mod'),
])
def test_context_read_rejects_out_of_root_manifest(tmp_path, language, provider, manifest):
    """Neither collector may follow an absolute path or a parent traversal."""
    rules = _rules(language, provider)
    rule, = rules['projectRules']
    outside = tmp_path / 'outside' / manifest
    _write(tmp_path, f'outside/{manifest}', 'module should.not.be.read {}')
    root = tmp_path / 'repo'
    root.mkdir()
    descriptors = [{'id': manifest_path, 'manifest': manifest_path,
                    'ruleId': rule['id'], 'modId': rule['modId'],
                    'modFingerprint': rule['modFingerprint'],
                    'sourceHash': sha256(outside.read_bytes()).hexdigest()}
                   for manifest_path in (str(outside), '../outside/' + manifest)]
    assert provider.capture_contexts(root, descriptors, rules)['projects'] == {}


def test_runtime_modules_publish_mcp_context_and_respect_catalog_disable(tmp_path):
    """Use real Graphify nodes and builtin activation through normal enrichment and MCP."""
    from atlas.enrichment_pipeline import enrich_snapshot
    from atlas.graph_context import read_graph_node
    from atlas.graphify_adapter import build_graph
    from atlas.mod_analysis import active_analysis_rules
    from atlas.mod_store import ModStore
    from atlas.project_file_inventory import project_file_inventory

    root = tmp_path / 'repo'
    java = 'jdk/src/sample/share/classes/demo/Api.java'
    go = 'go/src/cmd/compile/main.go'
    _write(root, java, 'package demo; public class Api { public int value() { return 7; } }')
    _write(root, 'jdk/src/sample/share/classes/module-info.java', 'module demo { exports demo; }')
    _write(root, go, 'package main\nfunc Value() int { return 7 }\n')
    _write(root, 'go/src/cmd/go.mod', 'module cmd\ngo 1.28\n')
    _write(root, 'go/src/go.work', 'use ./cmd\n')
    mods = ModStore(tmp_path / 'mods')
    inventory = project_file_inventory(root)
    graph = build_graph(root, tmp_path / 'graphify')
    rules = active_analysis_rules(mods, inventory=inventory)
    captured = enrich_snapshot(graph, root, analysis_rules=rules, file_inventory=inventory)
    index = {node['file']: node['id'] for node in captured['nodes'] if node.get('file') in {java, go}}
    java_context = read_graph_node(captured, index[java])['analysisFacts']['languageRuntimeContext']
    go_context = read_graph_node(captured, index[go])['analysisFacts']['languageRuntimeContext']
    assert java_context['module'] == 'demo'
    assert go_context['module']['value'] == 'cmd'
    assert go_context['inDeclaredWorkspace'] is True

    mods.enable('language-java', fingerprint=None, enabled=False)
    mods.enable('language-go', fingerprint=None, enabled=False)
    disabled_rules = active_analysis_rules(mods, inventory=inventory)
    disabled = enrich_snapshot(captured, root, analysis_rules=disabled_rules, file_inventory=inventory)
    assert 'languageRuntimeContexts' not in disabled['metadata']
    for node_id in index.values():
        assert 'languageRuntimeContext' not in read_graph_node(disabled, node_id)['analysisFacts']
