"""Only the registry commit makes a completed graph readable by snapshot ID."""

import ast
from contextlib import closing
from pathlib import Path

import pytest

from atlas import store
from atlas.code_health_models import HealthQuery
from atlas.code_health_service import CodeHealthService
from atlas.map_cleanup import reset_catalogs
from atlas.project_storage import snapshot_directory, storage_report
from test_jobs import fake_build


def build_revision(repository, project, name, *, expected='completed'):
    """Queue a distinct source revision and wait for the single worker to finish publication."""
    (project / 'service.py').write_text(f'def {name}():\n    return 1\n')
    request = repository.add(str(project))
    repository.executor.submit(lambda: None).result(timeout=10)
    job = repository.get_job(request['job']['id'])
    assert job['status'] == expected, job
    return job


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Provide a real Python source and a deterministic extractor for the normal enrichment pipeline."""
    def extract(root, output, **options):
        """Use each source declaration as its own graph node, with the same label as Code Tree."""
        graph = fake_build(root, output, **options)
        name = ast.parse((root / 'service.py').read_text()).body[0].name
        graph['nodes'][0].update(id=name, label=name, line=1)
        return graph

    monkeypatch.setattr(store, 'build_graph', extract)
    source = tmp_path / 'src'
    source.mkdir()
    return source


def baseline(health, project_id, revision):
    """Create a persisted snapshot assessment using the same method scope as the report."""
    return health.assess(project_id, HealthQuery(snapshotId=revision))


def assert_visible(repository, project_id, revision, name):
    """Verify that report and baseline both read the exact method captured by this revision."""
    health = CodeHealthService(repository)
    for result in (health.report(project_id, revision), baseline(health, project_id, revision)):
        assert result['snapshotId'] == revision
        assert result['status'] == 'complete'
        assert [node['label'] for node in result['nodes']] == [name]


def assert_hidden(repository, project_id, revision):
    """Reject a known but uncommitted ID at the store, report and baseline boundaries."""
    health = CodeHealthService(repository)
    for read in (repository.health_snapshot, health.report, lambda p, r: baseline(health, p, r)):
        with pytest.raises(store.StoreError) as error:
            read(project_id, revision)
        assert error.value.status == 404


@pytest.mark.parametrize('failure', ['rules', 'registry'])
def test_rejected_revision_never_enters_history(tmp_path, project, monkeypatch, failure):
    """Keep A and C across restart, even when B failed after all of its artifacts were written."""
    state = tmp_path / 'state'
    with closing(store.ProjectStore(state)) as repository:
        first = build_revision(repository, project, 'first')
        project_id = first['projectId']
        publish = store.publish_progressive_map
        write = store.write_json

        def change_rules(*args, **kwargs):
            """Invalidate frozen rules immediately before the final fingerprint check."""
            publish(*args, **kwargs)
            repository.mods.set_analysis_auto(False)

        def fail_commit(path, value):
            """Allow queue and failure persistence but fail the candidate registry replacement."""
            if path == repository.registry and value[project_id]['status'] == 'completed':
                raise OSError('registry unavailable')
            write(path, value)

        with monkeypatch.context() as patch:
            if failure == 'rules':
                patch.setattr(store, 'publish_progressive_map', change_rules)
            else:
                patch.setattr(store, 'write_json', fail_commit)
            rejected = build_revision(repository, project, 'rejected', expected='failed')
        expected = 'Analysis mods changed' if failure == 'rules' else 'registry unavailable'
        assert expected in rejected['error']
        directory = snapshot_directory(state, project_id, rejected['id'])
        assert (directory / 'atlas-graph.json').is_file()
        assert repository.list_projects()['projects'][0]['snapshotId'] == first['id']
        assert_visible(repository, project_id, first['id'], 'first')
        assert_hidden(repository, project_id, rejected['id'])

    with closing(store.ProjectStore(state)) as reopened:
        assert_hidden(reopened, project_id, rejected['id'])
        last = build_revision(reopened, project, 'last')
        assert_hidden(reopened, project_id, rejected['id'])

    report = storage_report(state)
    assert report['snapshotCount'] == 3
    assert report['publishedSnapshotCount'] == 2
    assert report['unpublishedSnapshotCount'] == 1
    with closing(store.ProjectStore(state)) as reopened:
        assert reopened.list_projects()['projects'][0]['snapshotId'] == last['id']
        assert_visible(reopened, project_id, first['id'], 'first')
        assert_visible(reopened, project_id, last['id'], 'last')
        assert_hidden(reopened, project_id, rejected['id'])


@pytest.mark.parametrize('layout', ['.', 'projects', 'maps/projects'])
def test_legacy_registration_confirms_only_its_pointer(tmp_path, project, layout):
    """Carry a pre-history current graph across migration without promoting detached neighbors."""
    state = tmp_path / 'state'
    with closing(store.ProjectStore(state)) as repository:
        first = build_revision(repository, project, 'first')
        project_id = first['projectId']
        registration = repository.projects[project_id]
        registry = repository.registry
        original = Path(registration['_graph'])
        graph = repository._read_graph(original)

    legacy = state / layout / project_id / first['id'] / 'atlas-graph.json'
    original.unlink()
    store.write_json(legacy, graph)
    unknown = 'e' * 32
    graph['metadata']['snapshotId'] = unknown
    store.write_json(legacy.parent.parent / unknown / legacy.name, graph)
    registration.pop('_publishedSnapshots', None)
    registration['_graph'] = str(legacy)
    store.write_json(registry, {project_id: registration})
    before = registry.read_bytes()
    with closing(store.ProjectStore(state)) as repository:
        assert_visible(repository, project_id, first['id'], 'first')
        assert_hidden(repository, project_id, unknown)
        assert registry.read_bytes() == before
        last = build_revision(repository, project, 'last')

    with closing(store.ProjectStore(state)) as repository:
        assert_visible(repository, project_id, first['id'], 'first')
        assert_visible(repository, project_id, last['id'], 'last')
        assert_hidden(repository, project_id, unknown)


def test_history_cannot_follow_directory_links_or_survive_explicit_clear(tmp_path, project):
    """An old pointer cannot redirect a report to another revision or outlive a map reset."""
    with closing(store.ProjectStore(tmp_path / 'state')) as repository:
        first = build_revision(repository, project, 'first')
        project_id = first['projectId']
        old = Path(repository.projects[project_id]['_graph']).parent
        build_revision(repository, project, 'last')
        current = Path(repository.projects[project_id]['_graph']).parent
        old.rename(old.with_name('moved'))
        old.symlink_to(current, target_is_directory=True)
        assert_hidden(repository, project_id, first['id'])
        selected = [{'kind': 'code', 'id': project_id}]
        cleared, _ = reset_catalogs(repository.projects, {}, selected)
        assert '_publishedSnapshots' not in cleared[project_id]
        assert '_publishedSnapshots' in repository.projects[project_id]
