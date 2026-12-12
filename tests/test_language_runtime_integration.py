"""Regression cases for captured language ownership at MCP read time."""
from atlas.language_runtime_context import language_runtime_context_for_node


def test_a_nearby_go_module_is_not_c_source_evidence():
    """Navigation fallback can group a C file without making it a Go symbol."""
    go = {'language': 'go', 'evaluated': False, 'manifest': 'src/go.mod'}
    graph = {'metadata': {'languageRuntimeContexts': {'go': {'projects': {'std': go}}}}}
    node = {'kind': 'function', 'codeProjectId': 'std'}
    assert language_runtime_context_for_node(graph, {**node, 'file': 'src/runtime/cgo/bridge.c'}) is None
    assert language_runtime_context_for_node(graph, {**node, 'file': '../other.go'}) is None
    assert language_runtime_context_for_node(graph, {**node, 'file': 'src/runtime/chan.go'}) == go
    conflict = {**node, 'file': 'src/runtime/chan.go', 'memberFacts': {'language': 'cpp'}}
    assert language_runtime_context_for_node(graph, conflict) is None


def test_synthetic_go_member_uses_the_captured_logical_areas_build_owner():
    """Reuse the stored same-file assignment and never promote a heuristic."""
    go = {'language': 'go', 'evaluated': False, 'manifest': 'src/go.mod'}
    graph = {'metadata': {
        'languageRuntimeContexts': {'go': {'projects': {'std': go}}},
        'projectDiscovery': {'projects': [{'id': 'area', 'language': 'go', 'buildProjectId': 'std'}]},
    }}
    node = {'kind': 'method', 'file': 'src/runtime/chan.go', 'codeProjectId': 'area',
            'codeProjectAssignment': {'projectId': 'area', 'language': 'go', 'basis': 'same-file-captured-consensus'}}
    assert language_runtime_context_for_node(graph, node) == go
    node['codeProjectAssignment']['basis'] = 'saved-manifest-language-compatibility'
    assert language_runtime_context_for_node(graph, node) is None
