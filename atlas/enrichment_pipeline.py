"""Atlas facts are an ordered extension pipeline over normalized snapshots, never vendor patches."""
from pathlib import Path
from copy import deepcopy
from .map_modules import attach_map_modules
from .interface_dispatch import enrich_interface_dispatch
from .delegate_dispatch import enrich_delegate_dispatch
from .dispatch_declarations import DispatchDeclarations
from .member_graph import enrich_member_graph
from .attribute_graph import enrich_attribute_graph
from .code_health import enrich_code_health
from .project_discovery import capture_project_scopes
from .test_discovery import enrich_test_discovery
from .java_test_calls import enrich_java_test_calls
from .project_scopes import assign_code_projects
from .python_entrypoints import capture_python_entrypoints
from .html_analysis import capture_html
from .project_overview import capture_overview
from .integration_shadow import capture_integration_shadow
from .dotnet_project_context import capture_contexts
from .language_runtime_context import capture_language_runtime_contexts
from .file_language_context import capture_file_contexts
from .analysis_diagnostics import record_recovered_cpp_members
from .c_family_build_facts import attach_c_family_build_facts

PIPELINE_VERSION = 'atlas-features-v11'


def enrich_snapshot(graph: dict, root: Path, *, analysis_rules: dict | None = None, file_inventory: dict | None = None,
                    progress=None, consume=False, trees=None) -> dict:
    """
    Enrich a fresh graph with file-local batches and ordered project passes.

    graph keeps the original normalized symbol identities. root anchors every
    file batch to the same project; analysis_rules and file_inventory are the
    captured project configuration. Returns the enriched snapshot, preserving
    global dispatch/discovery order and each local pass's whole-snapshot budgets.
    With consume=True the caller gives up its fresh extraction so stages can
    reuse mutable rows. Published graphs must use the default copy behavior.
    trees optionally reuses exact-source syntax across dispatch, members,
    attributes and test discovery. The two C# dispatch passes can also share
    unbound declarations. Each pass owns its own bindings and limits.
    """
    def phase(name, completed):
        """Count ordered groups, including the final grouping pass owned by the store."""
        if progress is not None:
            progress.analysis = (name, completed, 8)

    # Keep the standard call signature for existing transforms and integrations.
    ownership = {'consume': True} if consume else {}
    syntax = {'trees': trees} if trees is not None else {}
    phase('discovery', 0)
    rules = analysis_rules or {'projectRules': [], 'testFrameworks': [], 'mods': [], 'fingerprint': ''}
    if rules.get('markupProviders'):
        from .project_file_inventory import project_file_inventory
        graph = capture_html(graph, root, rules, file_inventory or project_file_inventory(root))
    graph = capture_project_scopes(graph, root, rules, **ownership)
    assign_code_projects(graph.get('nodes', []))
    attach_map_modules(graph, root)
    discovery = graph['metadata']['projectDiscovery']
    dotnet_contexts = capture_contexts(root, discovery['projects'], rules)
    if dotnet_contexts:
        graph['metadata']['dotnetProjectContexts'] = dotnet_contexts
    runtime_contexts = capture_language_runtime_contexts(root, discovery['projects'], rules)
    graph['metadata'].pop('languageRuntimeContexts', None)
    if runtime_contexts:
        graph['metadata']['languageRuntimeContexts'] = runtime_contexts
    phase('dispatch', 1)
    declarations = DispatchDeclarations()
    graph = enrich_interface_dispatch(graph, root, dotnet_projects=dotnet_contexts,
                                      declarations=declarations, **ownership, **syntax)
    phase('delegate-dispatch', 1)
    graph = enrich_delegate_dispatch(graph, root, declarations=declarations, **ownership, **syntax)
    # File priorities can differ. Release any unused declarations before local passes.
    del declarations
    stages = [('members', enrich_member_graph), ('attributes', enrich_attribute_graph)]
    for index, (name, transform) in enumerate(stages, start=2):
        phase(name, index)
        graph = transform(graph, root, **ownership, **syntax)
    phase('tests-and-entries', 4)
    record_recovered_cpp_members(graph)
    attach_c_family_build_facts(graph, root)
    graph = enrich_test_discovery(graph, root, rules, **ownership, **syntax)
    graph = capture_python_entrypoints(graph, root, rules)
    graph = enrich_java_test_calls(graph, root, rules, **syntax)
    if any(rule.get('language') == 'csharp' for rule in rules.get('testFrameworks', [])):
        from .dotnet_test_discovery import enrich_dotnet_test_discovery
        graph = enrich_dotnet_test_discovery(graph, root, rules, **syntax)
    phase('code-health', 5)
    graph = enrich_code_health(graph)
    phase('overview', 6)
    graph = capture_overview(graph, root)
    graph = capture_integration_shadow(graph, root)
    # Publish per-file facts after the transforms that copy metadata.
    file_contexts = capture_file_contexts(root, graph['metadata'], rules)
    if file_contexts:
        graph['metadata'].setdefault('languageRuntimeContexts', {}).update(file_contexts)
    graph.setdefault('metadata', {})['analysisMods'] = deepcopy(rules)
    graph.setdefault('metadata', {})['atlasFeatures'] = {'version':PIPELINE_VERSION,
        'stages':['project-discovery', 'language-runtime-contexts', 'map-documents', 'interface-dispatch', 'delegate-dispatch', *[name for name, _ in stages], 'c-family-build-declarations', 'test-discovery', 'python-entrypoints', 'java-test-calls', 'code-health', 'integration-shadow'],
        'inputContract':'normalized-snapshot-v1', 'rawVendorFileMutation':False,
        'stageScopes':{'members':'file-chunks', 'attributes':'file-chunks',
                       'interface-dispatch':'project-index', 'delegate-dispatch':'project-index',
                       'project-discovery':'project-index', 'language-runtime-contexts':'bounded-manifests',
                       'test-discovery':'project-index',
                       'code-health':'global-graph', 'integration-shadow':'bounded-file-candidates'}}
    phase('grouping', 7)
    if trees is not None:
        graph['metadata']['atlasFeatures']['syntaxReuse'] = {
            'hits': trees.hits, 'parsed': trees.parsed, 'sourceHits': trees.source_hits,
        }
    return graph
