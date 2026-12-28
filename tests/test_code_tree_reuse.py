"""Isolation, invalidation and cancellation of the optional native read cache."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import os
import shutil
from threading import Barrier

import pytest

from atlas import code_tree_adapter as adapter
from atlas import code_tree_files
from atlas.code_tree_reuse import GraphReadCache, projection_key


@pytest.fixture
def native(tmp_path, monkeypatch):
    """Count real C ABI reads and use a separate output sibling for each attempt."""
    binary = os.environ.get('ATLAS_CODE_TREE_BIN')
    if not binary or not Path(binary).is_file():
        pytest.skip('Requires a configured Code Tree CLI and C ABI')
    reads = []
    original = adapter.read_graph

    def observe(*args, **kwargs):
        """A missing entry must take the ordinary verified route."""
        reads.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(adapter, 'read_graph', observe)
    root = tmp_path / 'project'
    root.mkdir()
    (root / 'a.py').write_text('def f(): return 1\ndef g(): return f()\n')
    (root / 'b.py').write_text('import a\n')
    return root, reads


def comparable(graph):
    """Ignore output destination and transfer-only counters, preserving ordered evidence."""
    result = deepcopy(graph)
    meta = result['metadata']
    del meta['rawGraphPath']
    for field in ('mode', 'sourceScan', 'transfer'):
        del meta['integration'][field]
    return result


def test_projection_detaches_mutable_rows_and_retains_native_site_order():
    """No mutable graph or overload data can leak from a returned result to another."""
    graph = dict(nodes=[{'id': 'a'}], edges=[{'evidence': {'line': 4}}], metadata={'tags': []})
    saved = deepcopy(graph)
    cache = GraphReadCache()
    cache.stage(cache.begin(), 'id', graph, [(1, 2, 3, 'm')], [(4, 5, 6, 7)])()
    graph['edges'].clear()
    first, java, csharp = cache.read('id')
    first['metadata']['tags'].append('change')
    first['edges'][0]['evidence'].clear()
    java.clear()
    csharp.clear()
    assert cache.read('id') == (saved, [(1, 2, 3, 'm')], [(4, 5, 6, 7)])
    assert cache.read('other') is None
    assert cache.retained_bytes > 0
    late = cache.stage(cache.begin(), 'late', saved, [], [])
    cache.clear()
    late()
    assert cache.retained_bytes == 0 and cache.read('late') is None
    tiny = GraphReadCache(8)
    tiny.stage(tiny.begin(), 'id', saved, [], [])()
    assert tiny.retained_bytes == 0


def test_reader_identity_includes_provider_path_bytes_profile_and_abi(tmp_path, monkeypatch):
    """Even same-size library replacement must invalidate a verified projection."""
    reader = tmp_path / 'lib'
    reader.write_bytes(b'abc')
    profile = dict(index='CTI021', abi=1, version='0.1.1')
    inventory = dict(files=['a.py'], truncated=False)

    def key():
        """Re-evaluate the provider on every attempted reuse."""
        return projection_key(b'stamp', 'cli', reader, profile, inventory)

    first = key()
    reader.write_bytes(b'xyz')
    assert first != key()
    reader.write_bytes(b'abc')
    profile['abi'] = 2
    assert first != key()
    profile['abi'] = 1
    monkeypatch.delenv('ATLAS_CODE_TREE_VERIFY_SOURCES', raising=False)
    original = key()
    monkeypatch.setenv('ATLAS_CODE_TREE_VERIFY_SOURCES', '1')
    assert original != key()


def test_reuse_requires_same_snapshot_and_successful_publication(native, tmp_path, monkeypatch):
    """Exercise no-op, changed inputs, deletion, settings, CLI identity and cancellation."""
    root, reads = native
    cache = GraphReadCache()
    inventory = dict(files=['a.py', 'b.py'], truncated=False)
    previous = None

    def build(name):
        """Pass only a successfully published sibling as the base."""
        nonlocal previous
        graph = adapter.build_graph(root, tmp_path / name, inventory=inventory,
                                    previous_raw=previous, read_cache=cache)
        previous = graph['metadata']['rawGraphPath']
        return graph

    cold = build('cold')
    reference = comparable(cold)
    cold['nodes'].clear()
    assert comparable(build('repeat')) == reference and len(reads) == 1
    (root / 'a.py').write_text('def h(): return 2\n')
    with monkeypatch.context() as patch:
        def cancel(*_):
            """Interrupt between preparation of native records and final publication."""
            raise InterruptedError('cancelled')
        patch.setattr(code_tree_files, 'complete_file_facts', cancel)
        with pytest.raises(InterruptedError):
            build('interrupted')
        assert not (tmp_path / 'interrupted/code-tree').exists()
    modified = build('modified')
    assert len(reads) == 3 and comparable(modified) != reference
    assert comparable(build('again')) == comparable(modified) and len(reads) == 3
    (root / 'b.py').unlink()
    inventory['files'].remove('b.py')
    removed = build('removed')
    assert len(reads) == 4 and 'b.py' not in removed['metadata']['sourceFileHashes']
    (root / 'tsconfig.json').write_text('{}')
    inventory['files'].append('tsconfig.json')
    build('settings')
    assert len(reads) == 5
    monkeypatch.setenv('ATLAS_CODE_TREE_VERIFY_SOURCES', '1')
    build('verified')
    assert len(reads) == 6
    binary = shutil.copy2(os.environ['ATLAS_CODE_TREE_BIN'], tmp_path / 'alternate')
    monkeypatch.setenv('ATLAS_CODE_TREE_LIB', str(adapter.library_path(os.environ['ATLAS_CODE_TREE_BIN'], root)))
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', str(binary))
    build('provider')
    assert len(reads) == 7
    cache.clear()
    build('evicted')
    assert len(reads) == 8


def test_two_projects_cannot_cross_read_even_with_one_slot(native, tmp_path):
    """Force concurrent starts. Either project may win publication, never the wrong graph."""
    root, _ = native
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'a.py').write_text('def unrelated(): return True\n')
    cache = GraphReadCache()
    barrier = Barrier(2)

    def run(path):
        """Compare both concurrent results with a private cold projection."""
        output = tmp_path / ('out-' + path.name)
        graph = adapter.build_graph(path, output / '0')
        barrier.wait(timeout=20)
        for index in range(1, 4):
            updated = adapter.build_graph(path, output / str(index), read_cache=cache,
                                          previous_raw=graph['metadata']['rawGraphPath'])
            assert comparable(updated) == comparable(graph)
            graph = updated

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(run, [root, other]))
    assert cache.retained_bytes > 0
    cache.clear()
    assert cache.retained_bytes == 0
