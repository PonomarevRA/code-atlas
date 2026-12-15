"""Check source provenance and fail-closed recovery of guarded C array elements."""

from hashlib import sha256

import pytest
from tree_sitter import Language, Parser
import tree_sitter_c

from atlas.graphify_adapter import build_graph
from atlas.parser_compat import compatible_tree
from test_checkout_file_search import running_checkout
from test_checkout_web_search import _proxy_search

SOURCE = """// пример
static void setup(void) {
    int entries[] = {
        ITEM(1),
#if defined(FEATURE)
        ITEM(2), ITEM(3),
#endif
        ITEM(4),
    };
}
void run(void) { setup(); }
""".replace('\n', '\r\n').encode()


@pytest.mark.parametrize('guard', [b'#if defined(FEATURE)', b'#ifdef FEATURE', b'#ifndef OTHER'])
def test_conditional_entries_keep_byte_offsets(guard):
    """Only directive text changes, preserving even raw UTF-8 and CRLF offsets."""
    source = SOURCE.replace(b'#if defined(FEATURE)', guard)
    parser = Parser(Language(tree_sitter_c.language()))
    assert parser.parse(source).root_node.has_error
    tree, view = compatible_tree('c', source, parser)
    assert not tree.root_node.has_error
    assert view['sourceHash'] == sha256(source).hexdigest()
    expected = source.replace(guard, b' ' * len(guard)).replace(b'#endif', b' ' * 6)
    assert view['parserViewHash'] == sha256(expected).hexdigest()
    assert tree.root_node.children[-1].start_byte == source.index(b'void run')


@pytest.mark.parametrize('broken', [
    SOURCE.replace(b'#endif', b''),
    SOURCE.replace(b'FEATURE', b'123'),
    SOURCE.replace(b'#endif', b'#else\n  8,\n#endif'),
    SOURCE.replace(b'ITEM(2)', b'ITEM(;)'),
    SOURCE + b'int bad = ;',
    SOURCE.replace(b'ITEM(1),', b'ITEM(1) +'),
    SOURCE.replace(b'ITEM(3),', b'ITEM(3) +'),
    SOURCE.replace(b'#endif', b'#endif junk'),
    SOURCE * 65,
])
def test_uncertain_views_keep_original_errors(broken):
    """Do not launder syntax errors, unsupported guards or excessive retries."""
    parser = Parser(Language(tree_sitter_c.language()))
    tree, view = compatible_tree('c', broken, parser)
    assert view is None
    assert tree.root_node.has_error


def test_file_search_recovers_enclosing_function(running_checkout):
    """The first method is searchable even before a snapshot exists."""
    running_checkout[3].with_name('list.c').write_bytes(SOURCE)
    result = _proxy_search(running_checkout, 'list.c', 'setup')
    assert result['coverage']['status'] == 'complete'
    assert result['coverage']['parserView'] == 'c-conditional-initializer-v1'
    assert result['sourceHash'] == sha256(SOURCE).hexdigest()
    assert [(n['name'], n['line']) for n in result['declarations']] == [('setup', 2)]


def test_chunk_reports_on_cold_and_warm_builds(tmp_path):
    """Publish original evidence and keep a damaged neighbour explicitly failed."""
    root = tmp_path / 'project'
    root.mkdir()
    (root / 'list.c').write_bytes(SOURCE)
    (root / 'broken.c').write_bytes(SOURCE + b'int bad = ;')
    for _ in range(2):
        graph = build_graph(root, tmp_path / 'out', chunk_max_files=1)
        report = graph['metadata']['chunkAnalysis']
        assert [i['path'] for i in report['analysisDiagnostics']['issues']] == ['broken.c']
        record, = report['parserAdaptations']['files']
        assert record['sourceHash'] == sha256(SOURCE).hexdigest()
        assert record['policy'] == 'c-conditional-initializer-v1'
        assert record['byteOffsetsPreserved'] and len(record['edits']) == 2
        assert any(n['label'].rstrip('()') == 'setup' for n in graph['nodes'])
        assert (root / 'list.c').read_bytes() == SOURCE


def test_report_fences_conditional_policy_by_version_and_pairs():
    """A legacy or half-recorded directive pair cannot attest a recovered C file."""
    from atlas.integrations.graphify.chunking import _validate_parser_views

    parser = Parser(Language(tree_sitter_c.language()))
    _, view = compatible_tree('c', SOURCE, parser)
    identity = {'file': 'list.c', 'bytes': len(SOURCE), 'sha256': sha256(SOURCE).hexdigest()}
    record = dict(view, path='list.c', language='c', version='atlas-parser-views-v10',
                  byteOffsetsPreserved=True, lineOffsetsPreserved=True, providerCoordinates='source-lines')
    report = {'version': record['version'], 'count': 1, 'files': [record], 'truncated': False}
    _validate_parser_views(report, [identity])
    with pytest.raises(ValueError, match='source evidence'):
        legacy = 'atlas-parser-views-v9'
        _validate_parser_views(dict(report, version=legacy, files=[dict(record, version=legacy)]), [identity])
    with pytest.raises(ValueError, match='directive pairs'):
        _validate_parser_views(dict(report, files=[dict(record, edits=record['edits'][:1])]), [identity])


def test_description_matches_the_guarded_function_and_reports_limits(tmp_path):
    """The real description pipeline must use C, including for a static void function."""
    from atlas.node_description import build_node_description

    (tmp_path / 'list.c').write_bytes(SOURCE)
    node = {'id': 'setup', 'label': 'setup()', 'file': 'list.c', 'line': 2, 'kind': 'symbol'}
    graph = {'nodes': [node], 'edges': []}
    result = build_node_description(tmp_path, graph, 'setup', 'snapshot')
    assert result['sourceStatus'] == 'parsed'
    assert result['sourceByteHash'] == sha256(SOURCE).hexdigest()
    assert result['signature'] == 'static void setup(void)'
    assert result['parameters'] == [] and result['events'] == []
    assert result['endLine'] == 10
    assert result['unresolved'] and 'C#' not in str(result['unresolved'])

    node['line'] = 11
    stale = build_node_description(tmp_path, graph, 'setup', 'snapshot')
    assert stale['sourceStatus'] == 'unresolved' and not stale['signature']
