"""Positive and negative controls for file-local compatibility views."""
from hashlib import sha256

import pytest
from tree_sitter import Language, Parser
import tree_sitter_c
import tree_sitter_scala
import tree_sitter_typescript

from atlas.graphify_adapter import build_graph
from atlas.parser_compat import compatible_tree

C = b'#include "postgres.h"\nvoid scan(void) {\n foreach(item, items) { consume(item); }\n}\n'
TSX = b'export function Panel() { render(); return <p>Look & feel.</p>; }\n'
SCALA = b'''object Suite {
  def check(): Unit = {
    waitFor(() =>
      try { true } catch {
        case _: Throwable => false
      }, "not ready"
    )
  }
}
'''
LANG = {'c': tree_sitter_c.language, 'typescript': tree_sitter_typescript.language_tsx,
        'scala': tree_sitter_scala.language}


@pytest.mark.parametrize('language,source,marker', [
    ('c', C, b'consume'), ('typescript', TSX, b'render'), ('scala', SCALA, b'Throwable')])
def test_views_preserve_identifiers(language, source, marker):
    """Every identifier used for navigation keeps its byte offset even with CRLF."""
    source = source.replace(b'\n', b'\r\n')
    parser = Parser(Language(LANG[language]()))
    assert parser.parse(source).root_node.has_error
    tree, view = compatible_tree(language, source, parser)
    assert view and view['sourceHash'] == sha256(source).hexdigest()
    assert not tree.root_node.has_error
    i = source.index(marker)
    assert tree.root_node.descendant_for_byte_range(i, i + len(marker)).text == marker


@pytest.mark.parametrize('language,source', [
    ('c', C.replace(b'#include', b'// #include')),
    ('c', C.replace(b'foreach', b'process')),
    ('c', C.replace(b'item, items', b'1, 2')),
    ('c', C.replace(b'item, items', b'x++, items')),
    ('c', C.replace(b'foreach(item, items)', b'foreach_node(item, /*note*/ items)')),
    ('typescript', b'let x = <a><b>A & B</b></d>;'),
    ('typescript', b'let x = <a>A & B<c></d></a>;'),
    ('c', b'#define foreach(a,b) custom(a,b)\n' + C),
    ('c', C.replace(b'item, items', b'item, items, extra')),
    ('c', C.replace(b'consume(item);', b'consume(item)')),
    ('typescript', TSX.replace(b'render()', b'render(]')),
    ('typescript', b'const value = <p>{a & }</p>'),
    ('typescript', b'const value = <p>Look & feel</span>'),
    ('scala', SCALA.replace(b'true', b'val a = ;')),
    ('scala', SCALA.replace(b'"not ready"', b'"unclosed')),
])
def test_errors_cannot_be_promoted(language, source):
    """Only explicitly admitted syntax may trigger a compatibility retry."""
    tree, view = compatible_tree(language, source, Parser(Language(LANG[language]())))
    assert tree.root_node.has_error and view is None


def test_provider_publishes_adaptations(tmp_path):
    """Exercise the real worker, validation and warm replay together."""
    root = tmp_path / 'source'
    root.mkdir()
    sources = {'scan.c': C, 'panel.tsx': TSX, 'Suite.scala': SCALA}
    for name, source in sources.items():
        (root / name).write_bytes(source)
    for _ in range(2):
        graph = build_graph(root, tmp_path / 'output', chunk_max_files=1)
        assert graph['metadata']['analysisDiagnostics']['analysisStatus'] == 'complete'
        records = graph['metadata']['parserAdaptations']['files']
        assert {r['path'] for r in records} == set(sources)
        for r in records:
            assert r['sourceHash'] == sha256(sources[r['path']]).hexdigest()
            assert r['lineOffsetsPreserved'] and r['byteOffsetsPreserved']
        assert not any(n['label'] == 'foreach()' for n in graph['nodes'])


def test_comment_inside_macro_does_not_count_as_argument():
    """A comment can annotate the second argument without changing macro arity."""
    source = C.replace(b'item, items', b'item, /*note*/ items')
    tree, view = compatible_tree('c', source, Parser(Language(LANG['c']())))
    assert view and not tree.root_node.has_error
