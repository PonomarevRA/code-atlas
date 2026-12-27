"""Verify module activation, conservative C# DI evidence and literal project context."""
from copy import deepcopy
from hashlib import sha256

from atlas.enrichment_pipeline import enrich_snapshot
from atlas.execution_path import build_execution_path
from atlas.graph_context import read_graph_node
from comparison_provider import build_graph
from atlas.mod_analysis import active_analysis_rules
from atlas.mod_store import ModStore
from atlas.project_file_inventory import project_file_inventory

SOURCE = """using Microsoft.Extensions.DependencyInjection;
namespace Demo;
public interface IJob { void Run(); }
public class Alpha : IJob { public void Run() {} }
public class Beta : IJob { public void Run() {} }
public class Entry
{
    private readonly IJob job;
    public Entry(IJob job) { this.job = job; }
    public void Start() { job.Run(); }
}
public class Setup
{
    public void Register(IServiceCollection services)
    {
        services.AddScoped<IJob, Alpha>();
        services.TryAddSingleton<IJob, Beta>();
        services.AddTransient<IJob>(s => new Alpha());
    }
    public void NotARegistration(Other services) { services.AddScoped<IJob, Alpha>(); }
}
public class Other { public void AddScoped<X, Y>() {} }
"""


def _fixture(tmp_path, source=SOURCE):
    """Prepare a restored-context-free repository and extract real Graphify IDs."""
    root = tmp_path / 'repo'
    (root / 'src').mkdir(parents=True)
    (root / 'src/Program.cs').write_text(source)
    (root / 'Directory.Build.props').write_text(
        '<Project><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>')
    (root / 'src/App.csproj').write_text(
        '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><ProjectReference Include="../Other.csproj" />'
        '<ProjectReference Include="../../Escape.csproj" /></ItemGroup></Project>')
    inventory = project_file_inventory(root)
    rules = active_analysis_rules(ModStore(tmp_path / 'data'), inventory=inventory)
    graph = build_graph(root, tmp_path / 'graphify')
    return root, inventory, rules, graph


def _edge_proofs(graph):
    """Return only explicit DI-backed dispatch evidence."""
    return [edge['evidence'] for edge in graph['edges'] if edge.get('evidence', {}).get('diRegistrations')]


def test_dotnet_module_exposes_registrations_without_selecting_runtime_target(tmp_path):
    """Both typed candidates survive and the factory remains explicitly unresolved."""
    root, inventory, rules, graph = _fixture(tmp_path)
    # Vendor graphs can already contain dispatch edges without source evidence.
    contract = next(n for n in graph['nodes'] if n['label'].endswith('Run()') and n['line'] == 3)
    impl = next(n for n in graph['nodes'] if n['label'].endswith('Run()') and n['line'] == 4)
    if not any(e['source'] == contract['id'] and e['target'] == impl['id'] and e['relation'] == 'dispatches_to'
               for e in graph['edges']):
        graph['edges'].append({'source':contract['id'], 'target':impl['id'], 'relation':'dispatches_to',
                               'confidence':'INFERRED'})
    enabled = enrich_snapshot(deepcopy(graph), root, analysis_rules=rules, file_inventory=inventory)
    enabled['metadata']['snapshotId'] = 'test'
    proof = _edge_proofs(enabled)
    assert {item['implementationType'] for item in proof} == {'Demo.Alpha', 'Demo.Beta'}
    assert all(item['diCandidateCount'] == 3 and item['diUnresolvedCount'] == 1 for item in proof)
    assert all(item['runtimeSelectionKnown'] is False for item in proof)
    register = next(node for node in enabled['nodes'] if node.get('dotnetRegistrations'))
    node_details = read_graph_node(enabled, register['id'])
    assert node_details['analysisFacts']['dotnetProjectContext']['targetFrameworks'] == ['net8.0']
    assert {'file': 'Directory.Build.props',
            'sourceHash': sha256((root / 'Directory.Build.props').read_bytes()).hexdigest()} in (
                node_details['analysisFacts']['dotnetProjectContext']['sources'])
    context = node_details['analysisFacts']['dotnetProjectContext']
    assert [ref['manifest'] for ref in context['projectReferences']] == ['Other.csproj']
    assert 'project-reference-not-evaluated' in context['reasons']
    facts = register['dotnetRegistrations']
    assert len(facts) == 3
    assert facts[-1]['mode'] == 'factory-or-overload' and facts[-1]['implementationType'] is None
    start = next(node for node in enabled['nodes'] if node['label'].endswith('Start()'))
    result = build_execution_path(root, enabled, start['id'], 'test')
    assert result['dotnetProjectContext']['targetFrameworks'] == ['net8.0']
    assert {registration['lifetime'] for edge in _edge_proofs(result)
            for registration in edge['diRegistrations']['items']} == {'scoped', 'singleton'}
    legacy = deepcopy(rules)
    for rule in legacy['projectRules']:
        rule.pop('dotnetAnalysis', None)
    baseline = enrich_snapshot(graph, root, analysis_rules=legacy, file_inventory=inventory)
    assert 'dotnetProjectContexts' not in baseline['metadata']
    assert not _edge_proofs(baseline)
    assert [(e['source'], e['target'], e['relation']) for e in enabled['edges']] == [
        (e['source'], e['target'], e['relation']) for e in baseline['edges']]


def test_dotnet_module_omits_stale_source_and_conditional_target(tmp_path):
    """A changed source and unknown MSBuild condition cannot establish build facts."""
    root, inventory, rules, graph = _fixture(tmp_path)
    with (root / 'src/Program.cs').open('a') as source:
        source.write('\n// Changed after Graphify capture.')
    (root / 'src/App.csproj').write_text(
        '<Project><PropertyGroup Condition="true"><TargetFramework>net10.0</TargetFramework>'
        '</PropertyGroup></Project>')
    result = enrich_snapshot(graph, root, analysis_rules=rules, file_inventory=inventory)
    context, = result['metadata']['dotnetProjectContexts'].values()
    assert context['status'] == 'partial'
    assert context['targetFrameworks'] == []
    assert 'property-not-evaluated:TargetFramework' in context['reasons']
    assert result['metadata']['dotnetDI']['truncated']
    assert result['metadata']['dotnetDI']['registrationCount'] == 0
    assert not _edge_proofs(result)


def test_publication_rejects_dotnet_input_changed_after_capture(tmp_path, monkeypatch):
    """A partial preview cannot authorize publishing a mixed-revision .NET snapshot."""
    from contextlib import closing
    from atlas import store

    root, _, _, graph = _fixture(tmp_path)

    def extract(project, output, **options):
        """Replay a captured graph while replacing the project settings before enrichment."""
        (project / 'src/App.csproj').write_text('<Project />')
        return graph

    monkeypatch.setattr(store, 'build_graph', extract)
    with closing(store.ProjectStore(tmp_path / 'data')) as repository:
        job = repository.add(str(root))['job']
        repository.executor.submit(lambda: None).result(timeout=10)
        result = repository.get_job(job['id'])
        assert result['status'] == 'failed'
        assert 'src/App.csproj' in result['error']
