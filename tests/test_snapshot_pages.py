"""Large-map storage tests with tiny page thresholds and real object verification."""
import json

import pytest

from atlas import snapshot_objects as store, snapshot_pages as pages
from atlas.integration_shadow_reader import _header
from atlas.snapshot_object_store import canonical_bytes, checked_object_path


@pytest.fixture
def paged(tmp_path, monkeypatch):
    """Force the large-map path without allocating millions of records."""
    monkeypatch.setattr(store, 'PAGE_THRESHOLD', 3)
    monkeypatch.setattr(pages, 'PAGE_ROWS', 2)
    monkeypatch.setattr(pages, 'HEADER_CHARS', 9)
    path = tmp_path / 'project' / 'revision' / 'atlas-graph.json'
    payload = {'nodes': [{'id': str(i), 'file': 'Код.cs'} for i in range(5)],
               'edges': [{'source': '1', 'target': '3'}] * 3,
               'metadata': {'integrationShadow': {'status': 'off'}, 'path': '📁/Проект'},
               'extension': ['a', 1, None]}
    manifest = store.write_snapshot(path, payload)
    return path, payload, manifest


def test_large_map_preserves_metadata_order_and_parallel_edges(paged):
    """Round-trip Unicode across header fragments and preserve the lightweight shadow reader."""
    path, payload, manifest = paged
    assert manifest['version'] == pages.VERSION
    assert len(manifest['parts']) > 1
    assert [page['count'] for page in manifest['nodes']] == [2, 2, 1]
    assert store.read_snapshot(path) == payload
    assert store.snapshot_source_stamp(path)[1] == len(canonical_bytes(payload))
    assert _header(path)[0]['metadata']['integrationShadow'] == payload['metadata']['integrationShadow']


@pytest.mark.parametrize('section', ['parts', 'nodes', 'edges'])
def test_missing_page_invalidates_both_stamp_and_read(paged, section):
    """No missing header fragment or graph page may silently reduce coverage."""
    path, _, manifest = paged
    checked_object_path(store.object_root(path), manifest[section][-1]['hash']).unlink()
    with pytest.raises(OSError):
        store.snapshot_source_stamp(path)
    with pytest.raises(OSError):
        store.read_snapshot(path)


@pytest.mark.parametrize('damage', ['count', 'length', 'extra', 'negative', 'empty', 'hash'])
def test_invalid_manifest_is_rejected(paged, damage):
    """Validate both declared budgets and the actual page shape."""
    path, _, manifest = paged
    if damage == 'count':
        manifest['edges'][0]['count'] = 1
    elif damage == 'length':
        manifest['logicalBytes'] += 1
    elif damage == 'extra':
        manifest['nodes'][0]['extra'] = 1
    elif damage == 'negative':
        manifest['parts'][0]['bytes'] = -1
    elif damage == 'empty':
        manifest['parts'] = []
    else:
        manifest['header']['hash'] = 'z' * 64
    path.write_text(json.dumps({store.MARKER: manifest}))
    with pytest.raises(ValueError):
        store.read_snapshot(path)


def test_size_limit_preserves_prior_manifest(paged, monkeypatch):
    """An oversized replacement cannot replace the last complete map."""
    path, payload, _ = paged
    before = path.read_bytes()
    monkeypatch.setattr(pages, 'MAX_TOTAL_BYTES', 300)
    with pytest.raises(ValueError):
        store.write_snapshot(path, payload)
    assert path.read_bytes() == before


def test_paged_edges_can_exceed_file_owned_record_limit(tmp_path, monkeypatch):
    """Preserve all edges in pages, subject to their own independent limit."""
    monkeypatch.setattr(store, 'PAGE_THRESHOLD', 3)
    monkeypatch.setattr(store, 'MAX_RECORD_COUNT', 2)
    monkeypatch.setattr(pages, 'MAX_NODES', 2)
    monkeypatch.setattr(pages, 'MAX_EDGES', 3)
    path = tmp_path / 'revision' / 'atlas-graph.json'
    nodes = [{'id': 'a'}, {'id': 'b'}]
    edges = [{'source': 'a', 'target': 'b', 'relation': relation}
             for relation in ('calls', 'references', 'dispatches_to')]
    payload = {'nodes': nodes, 'edges': edges}
    assert store.write_snapshot(path, payload)['version'] == pages.VERSION
    assert store.read_snapshot(path) == payload
    with pytest.raises(ValueError, match='2/2 nodes, 4/3 edges'):
        store.write_snapshot(path, {**payload, 'edges': [*edges, edges[0]]})
    assert store.read_snapshot(path) == payload


def test_wide_header_even_without_graph_rows(tmp_path, monkeypatch):
    """A large header alone can exceed the old per-object limit."""
    monkeypatch.setattr(store, 'MAX_OBJECT_BYTES', 128)
    payload = {'nodes': [], 'edges': [], 'x': 'Ж' * 128}
    path = tmp_path / 'revision' / 'atlas-graph.json'
    assert store.write_snapshot(path, payload)['version'] == pages.VERSION
    assert store.read_snapshot(path) == payload


@pytest.mark.parametrize('budget', [1_024, 2_100])
def test_few_records_use_pages_when_restored_facts_exceed_file_owned_budget(tmp_path, monkeypatch, budget):
    """Use pages when the logical size or the file-owned reader's accounting exceeds its budget."""
    monkeypatch.setattr(store, 'MAX_EXPANDED_BYTES', budget)
    facts = {'description': 'ф' * 200}
    payload = {'nodes': [{'id': str(i), 'codeProjectFacts': facts} for i in range(4)], 'edges': []}
    path = tmp_path / 'revision' / 'atlas-graph.json'
    assert store.write_snapshot(path, payload)['version'] == pages.VERSION
    assert store.read_snapshot(path) == payload
