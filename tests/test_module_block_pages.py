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


def test_header_sites_have_distinct_counts_and_paged_witnesses_without_promoting_imports():
    """One top-level direction, eight file sites and an internal header beside Python imports."""
    from atlas.module_analysis import project_modules

    graph = _graph()
    graph['nodes'].extend([{'id': 'header', 'file': 'include/api.h', 'kind': 'file'},
                           {'id': 'local', 'file': 'src/private.h', 'kind': 'file'}])
    for index in range(8):
        name = f'src/tools/unit{index}.cpp'
        graph['nodes'].append({'id': name, 'file': name, 'kind': 'file', 'provider': 'native-cpp'})
        graph['edges'].append({'source': name, 'target': 'header', 'source_file': name, 'relation': 'includes',
                               'source_location': f'L{index + 1}', 'confidence': 'EXTRACTED'})
    graph['edges'].extend([dict(graph['edges'][-1]), dict(graph['edges'][-1], target='local', source_location='L10')])
    options = dict(depth=1, grouping='folder')
    page = _read(graph, **options, blockId='src')
    item, = page['items']
    assert not item['outgoing'] and not item['interfaces']
    assert item['outgoingIncludesCount'] == 1
    neighbor, = item['outgoingIncludes']
    assert neighbor['id'] == 'include' and neighbor['count'] == 8
    assert page['coverage']['includes'] == 9 and page['coverage']['crossBlockIncludes'] == 8
    assert page['coverage']['includeCoverage']['duplicates'] == 1
    assert page['coverage']['rawImports'] == _read(graph, **options, collection='imports')['total'] == 2
    sites = _read(graph, **options, collection='includes', blockId='src', limit=8)
    assert sites['nextOffset'] == 8 and sites['total'] == 9
    for line, site in enumerate(sites['items'], 1):
        assert (site['relation'], site['file'], site['line']) == ('includes', f'src/tools/unit{line-1}.cpp', line)
        assert (site['targetFile'], site['provider'], site['confidence']) == ('include/api.h', 'native-cpp', 'EXTRACTED')
    assert _read(graph, **options, collection='includes', offset=8)['items'][0]['targetFile'] == 'src/private.h'
    target, = _read(graph, **options, blockId='include')['items']
    assert target['incomingIncludes'][0]['count'] == 8 and not target['incoming']
    projected = project_modules(graph, folders=['src', 'include'])
    headers = [edge for edge in projected['edges'] if edge['relation'] == 'includes']
    assert sorted(edge['count'] for edge in headers) == [1, 8]


def test_header_sites_reject_nonlocal_stale_and_conflicting_bindings():
    """No ambiguous header becomes an arrow in either projection, regardless of edge order."""
    from atlas.module_analysis import project_modules

    graph = _graph()
    graph['nodes'].extend([{'id': 'header', 'file': 'include/api.h'},
                           {'id': 'other', 'file': 'elsewhere/api.h'},
                           {'id': 'outside', 'kind': 'external', 'file': 'external/api.h'}])
    graph['metadata']['sourceFileHashes'] = {node['file']: 'a' * 64 for node in graph['nodes']}
    edge = {'source': 'ui', 'target': 'header', 'relation': 'includes', 'line': 4}
    graph['edges'].extend([edge, dict(edge, target='other'), dict(edge, target='missing', line=5),
                           dict(edge, target='outside', line=6), dict(edge, line=7, targetHash='b' * 64),
                           dict(edge, line=8, evidence={'resolution': 'ambiguous'})])
    for _ in range(2):
        page = _read(graph, collection='includes')
        assert page['items'] == [] and page['coverage']['partial']
        assert page['coverage']['includeCoverage'] == dict(raw=6, ambiguous=1, uncertain=2,
                                                          external=1, unresolved=1, duplicates=0)
        assert not any(row['relation'] == 'includes' for row in project_modules(graph)['edges'])
        graph['edges'].reverse()


@pytest.mark.parametrize('selected', ['include', 'vendor'])
@pytest.mark.parametrize('reverse', [False, True])
def test_folder_selection_cannot_disambiguate_header_sites(selected, reverse):
    """Filtering either header folder must not turn the shared line into a resolved edge."""
    from atlas.module_analysis import project_modules

    folders = ['src', selected]
    other = 'vendor' if selected == 'include' else 'include'
    graph = {'analysisStatus': 'complete', 'nodes': [
        {'id': 'src', 'file': 'src/u.c'}, {'id': 'include', 'file': 'include/a.h'},
        {'id': 'vendor', 'file': 'vendor/a.h'},
    ], 'edges': []}
    site = {'source': 'src', 'relation': 'includes', 'line': 1, 'confidence': 'EXTRACTED'}
    graph['edges'] = [dict(site, target='include'), dict(site, target='vendor')]
    if reverse:
        graph['edges'].reverse()
    for scope in (None, folders):
        result = project_modules(graph, folders=scope)
        assert result['edges'] == []
        assert result['coverage']['uncertainDependencyCount'] == 1
        assert result['coverage']['status'] == 'partial'

    # Distinct, unambiguous sites still honor the selected folder boundary.
    graph['edges'].extend([dict(site, target=selected, line=2), dict(site, target=other, line=3)])
    result = project_modules(graph, folders=folders)
    edge, = result['edges']
    assert edge['count'] == 1 and edge['rawEdges'][0]['line'] == 2
    assert edge['rawEdges'][0]['target'] == selected
    assert result['counts']['externalDependencies'] == 1
    assert result['coverage']['uncertainDependencyCount'] == 1
