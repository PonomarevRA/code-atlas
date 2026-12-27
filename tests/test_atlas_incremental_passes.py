"""Verify reuse at the lexical, layout and immutable page boundaries."""

from pathlib import Path
import os

import pytest

from atlas import grouping, snapshot_object_store as objects
from atlas.enrichment_chunks import EnrichmentTrees
from atlas.grouping_reuse import GroupingReuse


def test_lexical_cache_reuses_only_exact_bytes_and_grammar():
    """File edits, parser changes and project switches must parse again."""
    from tree_sitter import Language, Parser
    import tree_sitter_c_sharp
    parser = Parser(Language(tree_sitter_c_sharp.language()))
    cache = EnrichmentTrees()
    cache.start(Path('first'))

    def parse(source, grammar='csharp'):
        """Exercise the shared parser contract without requiring snapshot state."""
        return cache.parse('Example.cs', grammar, source, lambda: (parser.parse(source), None))

    original = parse(b'class A {}')
    assert parse(b'class A {}') is original
    assert parse(b'class B {}') is not original
    assert parse(b'class A {}', 'other') is not original
    assert (cache.hits, cache.parsed) == (1, 3)
    cache.start(Path('second'))
    assert parse(b'class A {}') is not original and cache.hits == 0


def test_reuses_layout_when_only_evidence_changes(monkeypatch):
    """Reapply the exact layout to fresh facts and rerun grouping on changed relations."""
    runs = []
    monkeypatch.setattr(grouping, 'get_provider', lambda _: lambda graph: runs.append(1) or [set(graph)])
    graph = {'nodes': [{'id': 'a', 'label': 'a', 'file': 'src/a.go', 'line': 1},
                       {'id': 'b', 'label': 'b', 'file': 'lib/b.go'}],
             'edges': [{'source': 'a', 'target': 'b', 'relation': 'calls'}]}
    cache = GroupingReuse()
    first = grouping.enrich_graph(graph, reuse=cache)
    graph['nodes'][0]['line'] = 5
    second = grouping.enrich_graph(graph, reuse=cache)
    assert len(runs) == 1 and second['metadata']['groupingReused']
    assert first['communities'] == second['communities']
    assert first['communityEdges'] == second['communityEdges']
    assert second['nodes'][0]['line'] == 5 and 'community' not in graph['nodes'][0]
    graph['edges'][0]['relation'] = 'defines'
    assert not grouping.enrich_graph(graph, reuse=cache)['metadata']['groupingReused']
    assert len(runs) == 2


def test_changed_graph_reuses_unaffected_local_coordinates(monkeypatch):
    """Rerun partitioning but skip the spring solver for an identical weighted community."""
    monkeypatch.setattr(grouping, 'get_provider', lambda _: lambda graph: [{'a', 'b'}, {'c', 'd'}])
    calls = []
    positions = grouping._positions

    def observe(graph, identifiers, *, spring_limit):
        """Record the groups that reach the layout solver."""
        calls.append(tuple(identifiers))
        return positions(graph, identifiers, spring_limit)

    monkeypatch.setattr(grouping, '_positions', observe)
    graph = {'nodes': [{'id': node} for node in 'abcd'],
             'edges': [{'source': 'a', 'target': 'b', 'relation': 'calls'},
                       {'source': 'c', 'target': 'd', 'relation': 'calls'}]}
    cache = GroupingReuse()
    grouping.enrich_graph(graph, reuse=cache)
    calls.clear()
    graph['edges'][1]['relation'] = 'defines'
    incremental = grouping.enrich_graph(graph, reuse=cache)
    assert ('a', 'b') not in calls and ('c', 'd') in calls
    del incremental['metadata']['groupingReused']
    assert incremental == grouping.enrich_graph(graph)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX change time required')
def test_verified_pages_are_reused_but_corruption_is_rechecked(tmp_path):
    """Once verified, reuse the same inode revision and reject mutation with kept mtime."""
    root = tmp_path / 'objects'
    cache = objects.VerifiedSnapshotObjects()
    rows = [{'id': 'example', 'line': 1}]
    reference = objects.write_object(root, rows, verified=cache)
    path = objects.checked_object_path(root, reference['hash'])
    if path.stat().st_ctime_ns % 1_000_000_000 == 0:
        pytest.skip('Filesystem reports whole-second change time')
    assert objects.write_object(root, rows, verified=cache) == reference
    assert objects.write_object(root, rows, verified=cache) == reference
    assert (cache.written, cache.checked, cache.hits) == (1, 1, 1)
    info = path.stat()
    path.write_bytes(b'invalid' * (info.st_size // 7) + b'x' * (info.st_size % 7))
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    with pytest.raises(ValueError, match='compression|integrity'):
        objects.write_object(root, rows, verified=cache)
