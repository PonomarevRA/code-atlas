"""End-to-end C# builds using the actual project queue, Roslyn bridge and Graphify provider."""
from hashlib import sha256
import json
from pathlib import Path
import runpy
from threading import Event
import time

import pytest

from atlas import early_declarations, roslyn_batches, roslyn_engine
from atlas.project_storage import snapshot_directory
from atlas.source_provenance import source_provenance
from atlas.source_viewer import read_node_source
from atlas.store import ProjectStore, StoreError


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Keep the live provider and all of its caches inside a throwaway Atlas installation."""
    pytest.importorskip('graphify')
    from atlas import roslyn_build
    from comparison_provider import build_graph
    from atlas.mod_analysis import active_analysis_rules

    instance = ProjectStore(tmp_path / 'state')

    def comparison_build(project, output, *, inventory, previous_raw):
        """Isolate the historical Roslyn handoff in this comparison fixture."""
        rules = active_analysis_rules(instance.mods, inventory=inventory)
        with roslyn_build.activate(project, output, instance.mods, instance.data_dir, inventory, rules):
            return build_graph(project, output)

    monkeypatch.setattr('atlas.store.build_graph', comparison_build)
    try:
        yield instance
    finally:
        instance.executor.shutdown(wait=True)


def configure(store, **paths):
    """Select the isolated bridge without touching user-wide engine settings."""
    settings = {'version': 1, 'mods': {'semantic-csharp': {key: str(path) for key, path in paths.items()}}}
    (store.data_dir / 'semantic-engine-settings.json').write_text(json.dumps(settings))


@pytest.fixture
def real_worker(tmp_path, store):
    """Compile the Atlas host via the installed SDK; never execute or restore the subject projects."""
    host = roslyn_engine._dotnet({})
    if not host:
        pytest.skip('dotnet not installed')
    root = host.resolve().parent
    compilers = sorted((root / 'sdk').glob('8.*/Roslyn/bincore'))
    if not compilers or not list((root / 'packs/Microsoft.NETCore.App.Ref').glob('8.*/ref/net8.0')):
        pytest.skip('The Atlas bridge requires SDK 8 and reference assemblies')
    sdk = compilers[-1].parents[1]
    script = Path(__file__).parents[1] / 'resources/semantic-csharp/build_worker.py'
    bridge = runpy.run_path(str(script))['build_worker'](host, sdk, tmp_path / 'bridge')
    configure(store, dotnetPath=host, sdkPath=sdk, workerPath=bridge)


def write(root, relative, text):
    """Return a path suitable for byte-level provenance checks."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def published(store, job):
    """Wait for publication including cleanup, then read the normal snapshot without grouping."""
    deadline = time.monotonic() + 90
    while store.list_projects()['activeJob']:
        if time.monotonic() > deadline:
            pytest.fail(f"Build timeout: {store.get_job(job['id'])}")
        time.sleep(0.02)
    result = store.get_job(job['id'])
    assert result['status'] == 'completed', result
    _, graph = store.comparison_snapshot(job['projectId'])
    assert graph['metadata']['snapshotId'] == job['id']
    report = graph['metadata']['chunkAnalysis']['roslyn']
    if report.get('fallbackReasons', {}).get('process-monitor-unavailable'):
        pytest.skip('Host does not allow process monitoring')
    return graph, report


def test_graphify_fallback_without_dotnet(tmp_path, store):
    """Missing host leaves a genuine searchable C# graph and a stable fallback reason."""
    root = tmp_path / 'repo'
    write(root, 'App.csproj', '<Project Sdk="Microsoft.NET.Sdk"/>')
    write(root, 'App.cs', 'class Entry { public int Calculate() => 3; }')
    configure(store, dotnetPath=tmp_path / 'missing' / 'dotnet')
    job = store.add(str(root))['job']
    graph, report = published(store, job)
    assert report['status'] == 'fallback' and report['reason'] == 'dotnet-missing'
    assert report['fallbackFiles'] == 1
    page = store.search_project_nodes(job['projectId'], job['id'], 'Calculate')
    assert any('Calculate' in node['label'] for node in page['nodes'])
    assert not any(node['id'].startswith('roslyn:') for node in graph['nodes'])


@pytest.fixture
def checkout(tmp_path):
    """Include two linked C# projects, one independent project and an unrelated Python source."""
    root = tmp_path / 'repo'
    manifest = '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>'
    write(root, 'Lib/Lib.csproj', manifest + '</Project>')
    write(root, 'App/App.csproj', manifest +
          '<ItemGroup><ProjectReference Include="../Lib/Lib.csproj"/></ItemGroup></Project>')
    write(root, 'Other/Other.csproj', manifest + '</Project>')
    source = write(root, 'Lib/Numbers.cs', '''class Numbers {
#if NET8_0
    public static int Calculate() => 5;
#else
    public static int Unavailable() => 2;
#endif
}''')
    write(root, 'Lib/Start.cs', 'class Start { public int Run() => Numbers.Calculate(); }')
    write(root, 'Lib/Usings.cs', 'global using System;')
    write(root, 'App/Main.cs', 'class Consumer { public int Fetch() => Numbers.Calculate(); }')
    write(root, 'Other/Tools.cs', 'class Independent { public int Transform() => 42; }')
    write(root, 'tools.py', 'def helper():\n    return 17\n')

    return root, source


@pytest.fixture
def submissions(real_worker, monkeypatch):
    """Track actual submissions, including repeated calls or unexpected rebuilds."""
    calls = []
    invoke = roslyn_batches.invoke

    def track(command, files, bind):
        """Observe actual compiler submissions; cache-hit counters alone cannot prove skipped work."""
        calls.extend(file['path'] for file in files)
        return invoke(command, files, bind)

    monkeypatch.setattr(roslyn_batches, 'invoke', track)
    return calls


def start_and_search(store, root, source, monkeypatch):
    """Query the live SQLite index while the provider waits for its real Roslyn response."""
    publish = early_declarations.publish
    ready, resume = Event(), Event()

    def pause(output, records):
        """Keep Graphify waiting only after the actual SQLite declaration transaction committed."""
        result = publish(output, records)
        ready.set()
        if not resume.wait(30):
            raise TimeoutError('Declaration search did not release the provider')
        return result

    monkeypatch.setattr(early_declarations, 'publish', pause)
    job = store.add(str(root))['job']
    pid = job['projectId']
    try:
        deadline = time.monotonic() + 60
        while not ready.wait(0.05):
            if not store.list_projects()['activeJob']:
                _, report = published(store, job)
                pytest.fail(f'No early index: {report}')
            assert time.monotonic() < deadline
        preview = early_declarations.search(store, pid, 'Calculate', 8)
        assert preview['jobId'] == job['id'] and preview['provisional']
        row, = preview['declarations']
        assert row['framework'] == 'net8.0' and row['project'] == 'Lib/Lib.csproj'
        assert row['sourceHash'] == sha256(source.read_bytes()).hexdigest()
        assert 'id' not in row and 'snapshotId' not in preview
        assert early_declarations.search(store, pid, 'Unavailable', 8)['declarations'] == []
    finally:
        resume.set()

    return job


def test_compiler_build_incremental_search_and_provenance(store, checkout, submissions, monkeypatch):
    """Read live declarations, replay unchanged cohorts and recompile a changed project and its consumer."""
    root, source = checkout
    job = start_and_search(store, root, source, monkeypatch)
    pid = job['projectId']
    graph, cold = published(store, job)
    assert cold['roslynFiles'] == 4 and cold['fallbackReasons'] == {'no-declarations': 1}
    assert sorted(submissions) == ['App/Main.cs', 'Lib/Numbers.cs', 'Lib/Start.cs', 'Lib/Usings.cs', 'Other/Tools.cs']
    assert early_declarations.search(store, pid, 'Calculate', 8) is None
    assert not (snapshot_directory(store.data_dir, pid, job['id']) / 'early-declarations.sqlite').exists()
    assert any('helper' in node['label'] for node in graph['nodes'])
    assert not any('Unavailable' in node['label'] for node in graph['nodes'])
    method, = [node for node in graph['nodes'] if node['label'] == '.Calculate()']
    assert any(e['target'] == method['id'] and e['relation'] == 'calls' and
               e.get('metadata', {}).get('roslyn', {}).get('scope') == 'batch-local' for e in graph['edges'])
    submissions.clear()
    warm = store.rebuild(pid)['job']
    graph, report = published(store, warm)
    assert not submissions and report['cacheHits'] == 4 and report['submittedFiles'] == 0
    assert report['fallbackReasons'] == {'no-declarations': 1}

    def provenance():
        """Compare a real source read to the still-published revision."""
        path, node = store.source_snapshot(pid, method['id'], warm['id'])
        description = read_node_source(path, node, warm['id'], include_syntax=False)
        return source_provenance(graph, node, description, warm['id'])

    assert provenance()['status'] == 'match'
    source.write_text('class Numbers { public static int Revised() => 6; }')
    assert provenance()['status'] == 'changed'
    changed, report = published(store, store.rebuild(pid)['job'])
    assert sorted(submissions) == ['App/Main.cs', 'Lib/Numbers.cs', 'Lib/Start.cs', 'Lib/Usings.cs']
    assert report['cacheHits'] == 1
    assert any(n['label'] == '.Revised()' for n in changed['nodes'])
    assert not any(n['id'] == method['id'] for n in changed['nodes'])
    with pytest.raises(StoreError) as stale:
        store.source_snapshot(pid, method['id'], warm['id'])
    assert stale.value.status == 409


def test_independent_edits_and_manifest_only_changes(store, checkout, submissions):
    """A define changes active syntax even if the C# source hash itself stays the same."""
    root, _ = checkout
    job = store.add(str(root))['job']
    published(store, job)
    submissions.clear()
    tools = write(root, 'Other/Tools.cs', """class Independent {
#if CUSTOM
    public int Experimental() => 43;
#else
    public int Stable() => 42;
#endif
}""")
    graph, report = published(store, store.rebuild(job['projectId'])['job'])
    assert submissions == ['Other/Tools.cs'] and report['cacheHits'] == 3
    labels = {n['label'] for n in graph['nodes']}
    assert '.Stable()' in labels and '.Experimental()' not in labels
    submissions.clear()
    manifest = root / 'Other/Other.csproj'
    manifest.write_text(manifest.read_text().replace(
        '</PropertyGroup>', '<DefineConstants>CUSTOM</DefineConstants></PropertyGroup>'))
    changed, report = published(store, store.rebuild(job['projectId'])['job'])
    assert submissions == ['Other/Tools.cs'] and report['cacheHits'] == 3
    labels = {n['label'] for n in changed['nodes']}
    assert '.Experimental()' in labels and '.Stable()' not in labels
    for snapshot in (graph, changed):
        assert snapshot['metadata']['sourceFileHashes']['Other/Tools.cs'] == sha256(tools.read_bytes()).hexdigest()
