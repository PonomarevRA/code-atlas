"""Real extraction/member passes share grammar recovery without weakening malformed isolation."""

from copy import deepcopy
from hashlib import sha256
import json

import pytest
from atlas.integrations.graphify.adapter import build_graph
from atlas.integrations.graphify.chunking import read_chunk_report
from atlas.member_graph import enrich_member_graph
from atlas.parser_compat import compatible_tree
from atlas.interface_source import walk

SWIFT = ('// UTF-8 before offsets: пример\r\n'
         'class Example {\r\n'
         ' func value() {\r\n'
         '  let answer = input as? Double ?? 20\r\n'
         ' }\r\n'
         ' func next() { print("ok") }\r\n'
         '}\r\n').encode()
C = b'struct Meter { _Atomic(float) peak; };\nint read_value(void) { return 1; }\n'
CONDITION = ('// UTF-8 before condition: пример\r\n'
             'class Capture {\r\n'
             ' func cleanup() async {\r\n'
             '  do {\r\n'
             '   if try await client.cleanAudio(session) { state = 3 }\r\n'
             '  } catch { state = 0 }\r\n'
             ' }\r\n'
             ' func afterCleanup() { print("ok") }\r\n'
             '}\r\n').encode()


def test_swift_insertions_map_nodes_to_original_bytes_and_points():
    """Member evidence uses original UTF-8/CRLF spans, including declarations after an insertion."""
    from tree_sitter import Language, Parser
    import tree_sitter_swift
    tree, adaptation = compatible_tree('swift', SWIFT, Parser(Language(tree_sitter_swift.language())))
    assert adaptation and adaptation['byteOffsetsMapped']
    assert adaptation['sourceHash'] == sha256(SWIFT).hexdigest()
    assert not tree.root_node.has_error
    identifiers = [node for node in walk(tree.root_node) if node.type == 'simple_identifier']
    for node in identifiers:
        assert node.text == SWIFT[node.start_byte:node.end_byte]
        assert node.start_point.row == SWIFT[:node.start_byte].count(b'\n')
        line_start = SWIFT.rfind(b'\n', 0, node.start_byte) + 1
        assert node.start_point.column == node.start_byte - line_start
    assert any(node.text == b'next' and node.start_point.row == 5 for node in identifiers)


def test_real_worker_recovers_both_grammars_and_keeps_malformed_file_explicit(tmp_path):
    """Recovery preserves originals/hashes, works warm, and never rescues unrelated syntax errors."""
    root = tmp_path / 'repo'
    root.mkdir()
    sources = {'Good.swift': SWIFT, 'Good.c': C, 'GoodCondition.swift': CONDITION,
               'Broken.swift': b'class Broken { func value( {\n',
               'BrokenCondition.swift': b'func broken() { do { if try await call( { } } catch { } }',
               'Broken.c': b'_Atomic(int) unsigned value;\n',
               'healthy.py': b'def healthy():\n    return 3\n'}
    for name, source in sources.items():
        (root / name).write_bytes(source)
    output = tmp_path / 'output'
    graph = build_graph(root, output, chunk_max_files=1)
    diagnostics = graph['metadata']['analysisDiagnostics']
    assert diagnostics['failedFileCount'] == 3
    assert {issue['path'] for issue in diagnostics['issues']} == {'Broken.swift', 'Broken.c', 'BrokenCondition.swift'}
    assert all(issue['code'] == 'PARSE_ERROR' for issue in diagnostics['issues'])
    views = graph['metadata']['parserAdaptations']
    assert views['count'] == 3
    assert {record['path'] for record in views['files']} == {'Good.swift', 'Good.c', 'GoodCondition.swift'}
    condition = next(record for record in views['files'] if record['path'] == 'GoodCondition.swift')
    assert condition['policy'] == 'swift-effect-condition-v2'
    assert condition['sourceHash'] == sha256(CONDITION).hexdigest()
    assert any(node['file'] == 'Good.c' and 'read_value' in node['label'] for node in graph['nodes'])
    assert any(node['file'] == 'Good.swift' and 'next' in node['label'] for node in graph['nodes'])
    enriched = enrich_member_graph(graph, root)
    member = enriched['metadata']['memberGraph']
    assert not any('Good.swift' in warning for warning in member['warnings'])
    assert any(item['file'] == 'Good.swift' and item['byteOffsetsMapped'] for item in member['parserAdaptations'])
    method = next(node for node in enriched['nodes'] if node['file'] == 'Good.swift' and node['label'].endswith('next()'))
    assert method['line'] == 6
    assert method['callableFacts']['sourceHash'] == sha256(SWIFT).hexdigest()
    following = next(node for node in enriched['nodes']
                     if node['file'] == 'GoodCondition.swift' and node['label'].endswith('afterCleanup()'))
    assert following['line'] == 8
    assert following['callableFacts']['sourceHash'] == sha256(CONDITION).hexdigest()
    warm = build_graph(root, output, chunk_max_files=1)
    assert warm['metadata']['parserAdaptations'] == views
    assert warm['metadata']['analysisDiagnostics'] == diagnostics
    assert {name: (root / name).read_bytes() for name in sources} == sources
    report_path = output / 'graphify-out' / 'atlas-chunks.json'
    report = json.loads(report_path.read_text())
    corrupted = deepcopy(report)
    corrupted['parserAdaptations']['files'][0]['sourceHash'] = '0' * 64
    report_path.write_text(json.dumps(corrupted))
    with pytest.raises(ValueError, match='parser adaptation source'):
        read_chunk_report(output)
    obsolete = deepcopy(report)
    obsolete['parserAdaptations']['version'] = 'atlas-parser-views-v4'
    report_path.write_text(json.dumps(obsolete))
    with pytest.raises(ValueError, match='parser adaptation report'):
        read_chunk_report(output)


def test_effect_condition_mapping_preserves_original_utf8_crlf_ranges():
    """The condition and following members retain source byte columns after grouping."""
    from tree_sitter import Language, Parser
    import tree_sitter_swift
    tree, adaptation = compatible_tree('swift', CONDITION, Parser(Language(tree_sitter_swift.language())))
    assert adaptation and adaptation['policy'] == 'swift-effect-condition-v2'
    assert not tree.root_node.has_error
    for node in walk(tree.root_node):
        assert node.text == CONDITION[node.start_byte:node.end_byte]
        assert node.start_point.row == CONDITION[:node.start_byte].count(b'\n')
        start = CONDITION.rfind(b'\n', 0, node.start_byte) + 1
        assert node.start_point.column == node.start_byte - start


def test_csharp_worker_preserves_contextual_identifier_and_constraint_coordinates(tmp_path):
    """Recover real C# tokens in a complete reparse and leave unrelated syntax errors visible."""
    root = tmp_path / 'repo'
    root.mkdir()
    source = (b'class Example<T> where T : class, allows ref struct {\r\n'
              b'  void Forward(bool async) => Sink(async: async);\r\n'
              b'  void Sink(bool async) {}\r\n'
              b'  async Task Run() { await Work(); Forward(true); }\r\n'
              b'  Task Work() => Task.CompletedTask;\r\n'
              b'  string Label = "async";\r\n'
              b'}\r\n')
    path = root / 'Example.cs'
    path.write_bytes(source)
    (root / 'Broken.cs').write_bytes(b'class Broken { void F(bool async) => Sink(async; }\n')
    output = tmp_path / 'out'
    graph = build_graph(root, output, chunk_max_files=1)
    diagnostics = graph['metadata']['analysisDiagnostics']
    assert [issue['path'] for issue in diagnostics['issues']] == ['Broken.cs']
    adaptation, = graph['metadata']['parserAdaptations']['files']
    assert adaptation['path'] == 'Example.cs'
    assert adaptation['sourceHash'] == sha256(source).hexdigest()
    assert adaptation['byteOffsetsPreserved'] is True
    assert path.read_bytes() == source
    labels = {node['label']: node for node in graph['nodes'] if node['file'] == 'Example.cs'}
    forward = next(node for label, node in labels.items() if label.endswith('Forward()'))
    sink = next(node for label, node in labels.items() if label.endswith('Sink()'))
    assert forward['line'] == 2 and sink['line'] == 3
    assert any(edge['source'] == forward['id'] and edge['target'] == sink['id']
               for edge in graph['edges'])
    assert 'zq000' not in json.dumps(graph['nodes'])
    warm = build_graph(root, output, chunk_max_files=1)
    assert warm['metadata']['parserAdaptations'] == graph['metadata']['parserAdaptations']
