"""Exercise hot pages, retained graphs and restart-persistent compact indexes on real CAS objects."""

from contextlib import closing
import json
import os

import pytest

from atlas import compact_search_storage as cache
from atlas import snapshot_object_store as objects
from atlas import store
from atlas.snapshot_objects import MARKER, object_root, read_snapshot, write_snapshot
from atlas.store import ProjectStore, StoreError
from test_map_cleanup import OTHER, PROJECT, SNAPSHOT, fixture, publish_code


def assert_readable(state, project_id):
    """Check compact and full results on a verified graph, populating both page caches."""
    for compact in (True, False):
        result = state.search_project_nodes(project_id, SNAPSHOT, 'f', compact=compact)
        assert result['nodes'][0]['id'] == 'n'


def assert_corrupt(state):
    """A matching warm page, a distinct query and a direct graph read must all fail closed."""
    for compact in (True, False):
        for query in ('f', 'a.py'):
            with pytest.raises(StoreError) as error:
                state.search_project_nodes(PROJECT, SNAPSHOT, query, compact=compact)
            assert error.value.status == 409
    with pytest.raises(StoreError) as error:
        state.comparison_snapshot(PROJECT)
    assert error.value.status == 409


@pytest.mark.parametrize('case', ['small', 'forced', 'ordinary', 'interactive', 'unreliable'])
def test_preserved_size_and_mtime_do_not_hide_object_corruption(fixture, tmp_path, monkeypatch, case):
    """
    Warm the caches on a valid snapshot. Corrupt a single object and then restore it
    from an independently validated copy, leaving the control project unchanged.
    """
    state, _, _, source, directory = fixture
    path = directory / 'atlas-graph.json'
    if case == 'ordinary':
        graph = read_snapshot(path)
        for i in range(33):
            graph['nodes'].append({'id': str(i), 'label': 'pad', 'file': f'{i}.py', 'pad': 'x' * 1024**2})
        write_snapshot(path, graph)
        assert cache.MIN_SOURCE_BYTES == 32 * 1024**2
    elif case in ('forced', 'unreliable'):
        monkeypatch.setattr(cache, 'MIN_SOURCE_BYTES', 1)
    elif case == 'interactive':
        monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 1)
    if case == 'unreliable':
        monkeypatch.setattr(objects, '_object_revision', lambda *args: None)
    control = publish_code(state, source, OTHER) / 'atlas-graph.json'
    before = control.read_bytes()
    assert_readable(state, OTHER)
    assert_readable(state, PROJECT)
    assert (directory / cache.FILENAME).exists() == (case != 'small')
    manifest = json.loads(path.read_bytes())[MARKER]
    reference = manifest['header']
    target = objects.checked_object_path(object_root(path), reference['hash'])
    saved = target.read_bytes()
    previous = target.stat()
    target.write_bytes(saved[:-1] + bytes([saved[-1] ^ 1]))
    os.utime(target, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert (target.stat().st_mtime_ns, target.stat().st_size) == (previous.st_mtime_ns, previous.st_size)
    with pytest.raises(ValueError):
        read_snapshot(path)
    assert_corrupt(state)
    assert_readable(state, OTHER)
    with closing(ProjectStore(state.data_dir)) as reopened:
        assert_corrupt(reopened)
        assert_readable(reopened, OTHER)

    staging = tmp_path / 'isolated'
    replacement = objects.checked_object_path(staging, reference['hash'], create=True)
    replacement.write_bytes(saved)
    verified = objects.read_object(staging, reference)
    replacement.replace(target)
    assert objects.read_object(object_root(path), reference) == verified
    assert_readable(state, PROJECT)
    with closing(ProjectStore(state.data_dir)) as reopened:
        assert_readable(reopened, PROJECT)
        assert_readable(reopened, OTHER)
    assert control.read_bytes() == before
