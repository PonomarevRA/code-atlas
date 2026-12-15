"""Integration gates for import boundaries, move suggestions and paged evidence."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, BoundedSemaphore, Event
from time import sleep

import pytest

from atlas.module_analysis import ModuleAnalysisError, block_page
from atlas.module_blocks import ModuleBlocksInput, read_blocks
from atlas.store import StoreError
from test_grouping_cache import legacy_store


def _graph():
    """Two siblings are related; a similar filename without any edges stays separate."""
    return {
        'nodes': [
            {'id': 'ui', 'file': 'web/index.js'},
            {'id': 'a', 'file': 'core/orders_load.py', 'line': 5, 'label': 'load()', 'kind': 'function'},
            {'id': 'b', 'file': 'core/orders_price.py', 'line': 7, 'label': 'price()', 'kind': 'function'},
            {'id': 'extra', 'file': 'core/orders_debug.py'},
        ],
        'edges': [
            {'source': 'ui', 'target': 'a', 'line': 1, 'relation': 'imports'},
            {'source': 'a', 'target': 'b', 'line': 2, 'relation': 'imports'},
            {'source': 'a', 'target': 'b', 'line': 8, 'relation': 'calls'},
        ],
        'metadata': {'analysisStatus': 'complete'},
    }


def _read(graph, **options):
    """Inspect the same snapshot with the public request defaults."""
    return block_page.block_page(graph, ModuleBlocksInput(snapshotId='first', **options))


def test_functional_refinement_retains_crossing_sites_and_offers_folder_fallback():
    graph = _graph()
    page = _read(graph, limit=1)
    assert page['nextOffset'] == 1 and page['total'] == 3
    item = _read(graph, blockId='core::orders')['items'][0]
    assert item['fileCount'] == 2 and item['incomingCount'] == 1
    assert item['incoming'][0]['evidence'][0]['file'] == 'web/index.js'
    assert item['interfaces'][0]['name'] == 'load()'
    proposal, = item['recommendations']
    assert proposal['functions'] == ['load()', 'price()']
    assert proposal['suggestedFolder'] == 'core/orders'
    assert proposal['files'] == ['core/orders_load.py', 'core/orders_price.py']
    assert _read(graph, grouping='folder')['total'] == 2
    assert _read(graph, blockId='core::orders', collection='imports')['total'] == 2
    assert _read(graph, blockId='core::orders', collection='interfaces')['total'] == 1
    with pytest.raises(ModuleAnalysisError, match='Unknown block'):
        _read(graph, grouping='folder', blockId='core::orders')


@pytest.mark.parametrize('source', ['node', 'edge', 'evidence'])
def test_conflicting_target_does_not_create_imports_interfaces_or_advice(source):
    graph = _graph()
    graph['metadata']['sourceFileHashes'] = {'core/orders_price.py': 'a' * 64}
    if source == 'node':
        graph['nodes'][2]['sourceByteHash'] = 'b' * 64
    else:
        for edge in graph['edges'][1:]:
            record = edge if source == 'edge' else edge.setdefault('evidence', {})
            record['targetHash'] = 'c' * 64
    page = _read(graph, blockId='core')
    assert page['coverage']['uncertain'] == 1
    assert not page['items'][0]['recommendations']


def test_shared_helper_with_many_external_callers_is_not_an_isolated_pair():
    graph = _graph()
    for i in range(15):
        graph['nodes'].append({'id': str(i), 'file': f'web/{i}.js'})
        graph['edges'].append({'source': str(i), 'target': 'b', 'relation': 'calls'})
    assert not _read(graph, blockId='core::orders')['items'][0]['recommendations']


def test_barrel_import_is_bounded_and_next_site_remains_reachable():
    graph = _graph()
    for i in range(800):
        graph['nodes'].append({'id': str(i), 'file': 'core/orders_price.py'})
        graph['edges'].append({'source': 'a', 'target': str(i), 'relation': 'imports', 'line': 2})
    page = _read(graph, collection='imports', limit=1)
    evidence, = page['items']
    assert evidence['truncated'] and evidence['factCount'] == 801 and len(evidence['facts']) == 16
    assert _read(graph, collection='imports', offset=page['nextOffset'])['items'][0]['file'] == 'web/index.js'


def test_singleflight_admission_cancellation_and_stale_snapshot(tmp_path, monkeypatch):
    """Only the owner spends admission and callers receive separate results."""
    store, pid, _, _ = legacy_store(tmp_path)
    slots = BoundedSemaphore(1)
    event = Event()
    body = ModuleBlocksInput(snapshotId='first')
    calls = []
    original = block_page.build_import_graph
    barrier = Barrier(8)

    def count(*args, **kwargs):
        """Keep this projection open until all simultaneous calls have started."""
        calls.append(1)
        sleep(.1)
        return original(*args, **kwargs)

    def run(index):
        """Enter as an independent subscriber."""
        barrier.wait(timeout=5)
        return read_blocks(store, pid, body, Event(), slots)

    monkeypatch.setattr(block_page, 'build_import_graph', count)
    try:
        with slots, pytest.raises(ModuleAnalysisError, match='busy'):
            read_blocks(store, pid, body, event, slots)
        event.set()
        with pytest.raises(ModuleAnalysisError, match='cancelled'):
            read_blocks(store, pid, body, event, slots)
        with pytest.raises(StoreError):
            read_blocks(store, pid, ModuleBlocksInput(snapshotId='old'), Event(), slots)
        with ThreadPoolExecutor(8) as pool:
            pages = list(pool.map(run, range(8)))
        assert calls == [1]
        pages[0]['items'].clear()
        assert pages[1]['items']
    finally:
        store.close()


def test_folder_advice_does_not_shadow_an_existing_python_module():
    """The conflicting module need not be in the inferred group itself."""
    graph = _graph()
    graph['nodes'].append({'id': 'orders', 'file': 'core/orders.py'})
    detail = _read(graph, blockId='core::orders')['items'][0]
    advice, = detail['recommendations']
    assert advice['suggestedFolder'] is None and 'другое имя' in advice['reason']
