"""Equivalence, bounded reads and failure isolation of the mmap position index."""

from copy import deepcopy
import errno
import os

import pytest

from atlas.position_context import PositionContextError, mapped_pages
from atlas.position_context.graph import index
from atlas.position_context.mapped import MappedIndexError, read_index, write_index
from test_position_cache import _facts, _sample
from test_position_context import fixture, query


@pytest.mark.parametrize('mode', ['full', 'compact'])
@pytest.mark.parametrize('direction', ['both', 'incoming', 'outgoing'])
def test_mapped_matches_raw_requests_and_current_sources(tmp_path, mode, direction):
    """Preserve every field except read timestamps across limits, aliases and source edits."""
    graph = _sample(tmp_path)
    graph['nodes'][0]['file'] = str(tmp_path / 'code.py')
    graph['nodes'][2]['source_file'] = '.\\' + graph['nodes'][2].pop('file')
    graph['edges'][0]['evidence'] = {'signature': 'mid(x)'}
    graph['edges'].append({'relation': 'calls', 'source': 'end', 'target': 'mid', 'line': 8})
    graph['edges'] += [None, {'relation': 'writes'}, {'relation': 'calls', 'target': 0}]
    graph['nodes'].append({'id': 'узел\0' + 'z' * 700, 'file': '../outside.py'})
    before = deepcopy(graph)
    path = tmp_path / 'index'
    assert write_index(path, tmp_path, graph, 'revision')
    assert graph == before
    with read_index(path, tmp_path, 'revision') as mapped:
        assert mapped['metadata'] == graph['metadata']
        assert mapped['snapshotId'] == graph['snapshotId']
        assert list(index(mapped)) == list(index(graph))
        lookup = mapped.lookup
        assert [item['id'] for item in lookup.files['code.py']] == ['top', 'mid', 'end']
        assert list(lookup.adjacency['incoming']['mid']) == [graph['edges'][i] for i in (0, 1, 4)]
        assert lookup.missing == 2
        for depth, max_nodes, max_edges in ((1, 3, 1), (2, 2, 10), (3, 20, 20)):
            opts = dict(view=mode, direction=direction, depth=depth, maxNodes=max_nodes, maxEdges=max_edges)
            expected = query(tmp_path, graph, 5, **opts)
            assert _facts(query(tmp_path, mapped, 5, **opts)) == _facts(expected)
        source = tmp_path / 'code.py'
        source.write_text(source.read_text().replace('    end()', '    pass'))
        actual = query(tmp_path, mapped, 5, **opts)
        assert actual['status'] == 'unknown'
        assert _facts(actual) == _facts(query(tmp_path, graph, 5, **opts))


def test_mapped_page_reads_are_selective_and_closed(tmp_path, monkeypatch):
    """Verify the fast path does not decode unrelated nodes or copy checkout text."""
    graph = _sample(tmp_path)
    secret = 'omit-this-source-payload'
    graph['nodes'][1].update(source=secret, description=secret, health={'documentation': secret})
    for n in range(2000):
        graph['nodes'].append({'id': f'other-{n}', 'file': f'other-{n}.py', 'label': 'x' * 512})
    path = tmp_path / 'index'
    assert write_index(path, tmp_path, graph, 'key')
    assert secret.encode() not in path.read_bytes()
    original = mapped_pages.Pages.record
    visited = set()

    def counted(pages, offset):
        """Track the actual IDs decoded from the mapping."""
        value, stop = original(pages, offset)
        if isinstance(value, dict) and 'id' in value:
            visited.add(value['id'])
        return value, stop

    monkeypatch.setattr(mapped_pages.Pages, 'record', counted)
    with pytest.raises(PositionContextError) as error:
        with read_index(path, tmp_path, 'key') as mapped:
            pages = mapped.lookup.nodes.pages
            assert not pages.data.closed
            assert query(tmp_path, mapped, 5)['anchorId'] == 'mid'
            assert visited == {'top', 'mid', 'end'}
            assert len(pages.checked) < path.stat().st_size // mapped_pages._PAGE
            query(tmp_path, mapped, 5, expectedSourceHash='0' * 64)
    assert error.value.code == 'position_source_changed'
    assert pages.data.closed


def test_mapped_preserves_scan_threshold_and_duplicate_records(tmp_path):
    """The 10,001st duplicate consumes the same BFS budget as a distinct record."""
    graph = _sample(tmp_path)
    graph['edges'] = [graph['edges'][0]] * 10001 + [graph['edges'][2]]
    path = tmp_path / 'index'
    assert write_index(path, tmp_path, graph, 'key')
    with read_index(path, tmp_path, 'key') as mapped:
        result = query(tmp_path, mapped, 5)
        assert result['coverage']['scanLimitReached'] and result['truncated']
        assert _facts(result) == _facts(query(tmp_path, graph, 5))


def test_mapped_order_for_callback_candidates(tmp_path):
    """Python callback hints still see declarations in graph order."""
    code = ('class Worker:\n    def execute(self):\n        pool.submit(self.run)\n'
            '    def run(self):\n        pass\n')
    graph, _ = fixture(tmp_path, code, [('w', 'execute', 2), ('r', 'run', 4)])
    graph['nodes'][1].update(memberFacts={'name': 'run'}, callableFacts={'declaringType': 'Worker'})
    path = tmp_path / 'index'
    assert write_index(path, tmp_path, graph, 'key')
    with read_index(path, tmp_path, 'key') as mapped:
        result = query(tmp_path, mapped, 3)
        assert result['coverage']['calls']['candidates'][0]['nodeId'] == 'r'
        assert _facts(result) == _facts(query(tmp_path, graph, 3))


def test_mapped_aliases_keep_graph_order(tmp_path):
    """On a symlink request merge physical and lexical names in graph order."""
    graph = _sample(tmp_path)
    alias = tmp_path / 'alias.py'
    alias.symlink_to('code.py')
    extra = dict(graph['nodes'][1], id='first', file='alias.py')
    graph['nodes'].insert(0, extra)
    path = tmp_path / 'index'
    assert write_index(path, tmp_path, graph, 'key')
    with read_index(path, tmp_path, 'key') as mapped:
        actual = query(tmp_path, mapped, 5, file=alias.name)
        assert actual['status'] == 'ambiguous'
        assert [row['id'] for row in actual['candidates']] == ['first', 'mid']
        assert _facts(actual) == _facts(query(tmp_path, graph, 5, file=alias.name))


@pytest.mark.parametrize('conflict', [False, True])
def test_mapped_file_hashes_are_lazy_and_keep_raw_spelling(tmp_path, conflict):
    """Read only relevant file hashes, preserving conflict and date precedence."""
    graph = _sample(tmp_path)
    anchor = graph['nodes'][1]
    digest = anchor['complexity']['sourceHash']
    if not conflict:
        anchor.pop('complexity')
    hashes = {f'folder/f{i}.py': '1' * 64 for i in range(20000)}
    hashes.update({'./code.py': '0' * 64 if conflict else digest, 'code.py': digest})
    graph['metadata'].update(sourceFileHashes=hashes, snapshotCreatedAt='snapshot',
                             graphUpdatedAt='updated', createdAt='created', unrelated='large-payload')
    path = tmp_path / 'index'
    assert write_index(path, tmp_path, graph, 'key')
    assert b'large-payload' not in path.read_bytes()
    with read_index(path, tmp_path, 'key') as mapped:
        cache = mapped['metadata']['sourceFileHashes']
        assert not cache
        actual = query(tmp_path, mapped, 5)
        assert set(cache) == {'./code.py', 'code.py'}
        assert actual['sourceProvenance']['snapshotCreatedAt'] == 'snapshot'
        reason = 'captured-hash-conflict' if conflict else 'file-byte-hashes-equal'
        assert actual['sourceProvenance']['reason'] == reason
        assert _facts(actual) == _facts(query(tmp_path, graph, 5))


def test_mapped_explicit_typescript_endpoints(tmp_path):
    """A wrong endpoint must not become a successful unique name match."""
    graph, _ = fixture(tmp_path, 'function run() { return 1; }\n', [('r', 'run', 1)], filename='code.ts')
    graph['nodes'][0].update(startByte=0, endByte=100, endColumn=100)
    path = tmp_path / 'index'
    assert write_index(path, tmp_path, graph, 'key')
    with read_index(path, tmp_path, 'key') as mapped:
        assert mapped.lookup.nodes['r']['endByte'] == 100
        actual = query(tmp_path, mapped, 1, file='code.ts')
        assert actual['anchorId'] is None
        assert _facts(actual) == _facts(query(tmp_path, graph, 1, file='code.ts'))


@pytest.mark.skipif(os.name != 'posix', reason='Opening a directory as a file descriptor requires POSIX')
def test_mapped_directory_rejection_closes_each_descriptor(tmp_path, monkeypatch):
    """Repeated invalid lookups must release even a descriptor that cannot become a stream."""
    opened = []
    original = os.open

    def capture(path, flags):
        """Retain the actual descriptor number for an immediate closed-state check."""
        descriptor = original(path, flags)
        opened.append(descriptor)
        return descriptor

    monkeypatch.setattr(mapped_pages.os, 'open', capture)
    for attempt in range(12):
        with pytest.raises(MappedIndexError):
            with read_index(tmp_path, tmp_path, 'bad'):
                pytest.fail('accepted a directory')
        assert len(opened) == attempt + 1
        with pytest.raises(OSError) as closed:
            os.fstat(opened[-1])
        assert closed.value.errno == errno.EBADF


def test_mapped_rejects_stale_missing_truncated_and_damaged_files(tmp_path):
    """No stale stamp, bad header, changed page, trailer or symlink may supply facts."""
    path = tmp_path / 'index'

    def reject(root=tmp_path, identity='key'):
        """Access a node as page verification is deferred until first use."""
        with pytest.raises(MappedIndexError):
            with read_index(path, root, identity) as mapped:
                mapped.lookup.nodes['mid']

    reject()
    graph = _sample(tmp_path)
    graph['nodes'].append({'id': 'padding', 'label': 'x' * 50000})
    assert write_index(path, tmp_path, graph, 'key')
    reject(identity='different')
    reject(root=tmp_path / 'another')
    published = path.read_bytes()
    for content in (b'', published[:32], published[:-1], published + b'x'):
        path.write_bytes(content)
        reject()
    for location in (0, published.index(b'mid'), -1):
        changed = bytearray(published)
        changed[location] ^= 1
        path.write_bytes(changed)
        reject()
    if hasattr(os, 'O_NOFOLLOW'):
        original = tmp_path / 'original'
        original.write_bytes(published)
        path.unlink()
        path.symlink_to(original)
        reject()


def test_mapped_rejects_invalid_graph_and_bounds_final_size(tmp_path, monkeypatch):
    """Check source graph validation and account for checksums before replacing a file."""
    graph = _sample(tmp_path)
    path = tmp_path / 'index'
    assert write_index(path, tmp_path, graph, 'key')
    published = path.read_bytes()
    for bad in (dict(graph, nodes=graph['nodes'] * 2), dict(graph, nodes=[{'id': 'a'}] * 100001),
                dict(graph, edges=[None] * 500001), dict(graph, metadata=[]),
                dict(graph, nodes=[{'id': 'test', 'declarationFacts': 3}])):
        with pytest.raises(PositionContextError):
            index(bad)
        assert not write_index(path, tmp_path, bad, 'key')
    monkeypatch.setattr(mapped_pages, 'MAX_INDEX_BYTES', len(published) - 1)
    assert not write_index(path, tmp_path, graph, 'key')
    assert path.read_bytes() == published
    with pytest.raises(MappedIndexError):
        with read_index(path, tmp_path, 'key'):
            pytest.fail('over-budget file accepted')
    assert not list(tmp_path.glob('.position-*'))
    monkeypatch.setattr(mapped_pages, 'MAX_INDEX_BYTES', len(published))
    assert write_index(path, tmp_path, graph, 'key')
    assert path.stat().st_size == len(published)


def test_mapped_rejects_other_layout_and_unsealed_publication(tmp_path):
    """A valid page container for a different lookup cannot masquerade as inline rows."""
    path = tmp_path / 'index'
    with mapped_pages.publishing(path) as writer:
        writer.finish(dict(identity='key', root=str(tmp_path), graph={'metadata': {}},
                           nodes=1, missing=0, table=60, buckets=1, hasHashes=False))
    with pytest.raises(MappedIndexError, match='directory'):
        with read_index(path, tmp_path, 'key'):
            pytest.fail('accepted a different layout without a node table start')
    published = path.read_bytes()
    with pytest.raises(MappedIndexError, match='Unfinished'):
        with mapped_pages.publishing(path) as writer:
            writer.append({'id': 'unpublished'})
    assert path.read_bytes() == published
    assert not list(tmp_path.glob('.position-*'))


@pytest.mark.skipif(os.name == 'nt', reason='Windows can deny replacement while a file is mapped')
def test_replacing_index_preserves_existing_mapping(tmp_path):
    """A replacement observed by new readers cannot change a pinned reader's edges."""
    graph = _sample(tmp_path)
    path = tmp_path / 'index'
    assert write_index(path, tmp_path, graph, 'first')
    with read_index(path, tmp_path, 'first') as old:
        assert write_index(path, tmp_path, dict(graph, edges=[]), 'next')
        with read_index(path, tmp_path, 'next') as new:
            assert query(tmp_path, new, 5)['incoming']['nodes'] == []
            assert query(tmp_path, old, 5)['incoming']['nodes'] == ['top']
