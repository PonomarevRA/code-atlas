"""EJS scriptlets use static JavaScript syntax and original file coordinates."""

from pathlib import Path
import runpy

import pytest

from comparison_provider import build_graph

pytest.importorskip("graphify", reason="Historical extractor comparison only")

EJS = runpy.run_path(str(Path(__file__).parents[1] / 'resources' / 'integrations'
                         / 'graphify' / 'ejs_sources.py'))


def test_scriptlet_markers_preserve_references_without_fabricating_calls(tmp_path):
    """Markup, escaped delimiters, comments and string contents never become symbols."""
    path = tmp_path / 'part.ejs'
    path.write_bytes((
        '<h2>Пример: bogus()</h2>\r\n'
        '<%# skip() %><%%=literal()%%><%_ if (rows.length) { _%>\r\n'
        '<% function display(s) { return fmt(s) } // ignored() %><%- display(rows[0]); -%>\r\n'
        '<%= user.name %><%= true %><%= "hidden()" %><% } %>\r\n'
        '<% if (ok) %><%= a.b() %><% else %><%= include("no-file") %>'
    ).encode())
    result = EJS['extract_ejs'](path)
    assert [(n['label'], n['source_location']) for n in result['nodes']] == [
        ('part.ejs', 'L1'), ('EJS function · display', 'L3'),
        ('EJS helper · fmt', 'L3'), ('EJS helper · display', 'L3'),
        ('EJS output · user.name', 'L4'), ('EJS helper · a.b', 'L5'),
        ('EJS helper · include', 'L5')]
    assert result['raw_calls'] == []
    assert {e['relation'] for e in result['edges']} == {'contains'}
    assert {e['source'] for e in result['edges']} == {result['nodes'][0]['id']}
    assert {e['target'] for e in result['edges']} == {n['id'] for n in result['nodes'][1:]}


@pytest.mark.parametrize('broken', [
    b'<% missing(', b'<%# missing', b'<% if (ok) { %>', b'<%= %>', b'<%= x(] %>',
    b'<% invalid = ; %>', b'<p>\x00</p>', b'\xff',
])
def test_invalid_template_discards_all_facts(tmp_path, broken):
    """Partial syntax cannot publish a preceding successful helper."""
    path = tmp_path / 'broken.ejs'
    path.write_bytes(b'<%= prior(value) %>' + broken)
    assert EJS['extract_ejs'](path) == {'nodes': [], 'edges': [], 'parse_errors': True}


@pytest.mark.parametrize('data,limit', [
    (b'a' * (EJS['_MAX_BYTES'] + 1), 'source byte'),
    (b'<%# %>' * (EJS['_MAX_TAGS'] + 1), 'tag'),
    (b'<%= f() %>' * (EJS['_MAX_NODES'] + 1), 'symbol'),
])
def test_bounds_are_explicit_failures(tmp_path, data, limit):
    """A limit is distinct from a syntax error, with no partial evidence."""
    path = tmp_path / 'large.ejs'
    path.write_bytes(data)
    assert EJS['extract_ejs'](path) == {
        'nodes': [], 'edges': [], 'error': f'EJS {limit} limit'}


def test_worker_keeps_ejs_references_relative_and_isolates_bad_file(tmp_path):
    """Check the published graph on cold and cached builds, including empty partials."""
    root = tmp_path / 'repo'
    root.mkdir()
    (root / 'valid.ejs').write_text(
        '<% for (const row of rows) { %>\n<%= fmt(row) %><%= fmt(row) %><% } %>')
    (root / 'static.ejs').write_text('<h1>Not found</h1>')
    (root / 'empty.ejs').write_text('')
    (root / 'bad.ejs').write_text('<%= decoy() %><% if ( %>')
    for _ in range(2):
        graph = build_graph(root, tmp_path / 'out')
        issue, = graph['metadata']['analysisDiagnostics']['issues']
        assert (issue['path'], issue['code']) == ('bad.ejs', 'PARSE_ERROR')
        helpers = [n for n in graph['nodes'] if n['label'] == 'EJS helper · fmt']
        assert len(helpers) == len({n['id'] for n in helpers}) == 2
        assert all(n['file'] == 'valid.ejs' and n['line'] == 2 for n in helpers)
        labels = {node['label'] for node in graph['nodes']}
        assert {'static.ejs', 'empty.ejs', 'valid.ejs'} <= labels
        assert not any('decoy' in name for name in labels)
        assert all(e['relation'] == 'contains' and e['source_file'] == 'valid.ejs'
                   for e in graph['edges'])
