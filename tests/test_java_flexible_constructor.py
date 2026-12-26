"""Verify the fail-closed Java parser view against the pinned Graphify extractor."""

from hashlib import sha256
from pathlib import Path
import runpy

import pytest
from tree_sitter import Language, Parser
import tree_sitter_java


MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1]
    / 'resources' / 'parser-views' / 'java_flexible_constructor.py'))
SOURCE = b'''class B {
    B(int input) {
        int value = normalize(input);
        this(adjust(value), true);
    }
    B(int value, boolean flag) {}
    static int normalize(int input) { return input; }
    static int adjust(int value) { return value; }
}
'''


def _parser():
    """Use exactly the Java grammar used by the bundled extractor."""
    return Parser(Language(tree_sitter_java.language()))


def test_java_constructor_view_preserves_pinned_extraction_without_placeholder(tmp_path):
    """The alias never becomes an edge and all genuine source coordinates are retained."""
    pytest.importorskip('graphify')
    from graphify.extract import _extract_generic, _JAVA_CONFIG
    path = tmp_path / 'B.java'
    path.write_bytes(SOURCE)
    previous = sha256(path.read_bytes()).hexdigest()
    parser = _parser()
    assert parser.parse(SOURCE).root_node.has_error
    view = MODULE['normalize'](SOURCE, parser)
    assert view['delegationLines'] == [4]
    assert len(SOURCE) == len(view['source'])
    assert SOURCE.splitlines()[3][:8] == view['source'].splitlines()[3][:8]
    edit, = view['edits']
    begin, end = edit['startByte'], edit['endByte']
    assert SOURCE[begin:end] == b'this'
    assert view['source'][:begin] == SOURCE[:begin]
    assert view['source'][end:] == SOURCE[end:]
    assert not parser.parse(view['source']).root_node.has_error

    original = _extract_generic(path, _JAVA_CONFIG)
    assert original['parse_errors']['first_error_line'] == 4
    recovered = _extract_generic(path, _JAVA_CONFIG, source_override=view['source'])
    marker, = [call for call in recovered['raw_calls'] if call['callee'] == view['delegateAlias']]
    assert marker['source_location'] == 'L4'
    verified = MODULE['verify_extraction'](original, recovered, view)
    assert verified == {key: value for key, value in original.items() if key != 'parse_errors'}
    assert view['delegateAlias'] not in str(verified)
    calls = {edge['source_location'] for edge in verified['edges'] if edge['relation'] == 'calls'}
    assert calls == {'L3', 'L4'}
    assert sha256(path.read_bytes()).hexdigest() == previous


@pytest.mark.parametrize('source', [
    b'class A { A() { this(0); } A(int value) {} }',
    b'class A { A() { check(); this(0); int broken = ; } A(int value) {} }',
    b'class A { A() { if (true) { this(0); } } A(int value) {} }',
    b'class A { A() { this(0); check(); this(1); } A(int value) {} }',
    b'class A { A() { check(); this(0); this(1); } A(int value) {} }',
    b'class A { void method() { check(); this(0); } }',
    b'class A { A() { check(); super(); } }',
])
def test_java_constructor_view_fails_closed_outside_the_approved_subset(source):
    """Unsupported syntax and already valid files must keep their original result."""
    assert MODULE['normalize'](source, _parser()) is None


def test_java_view_rejects_extractor_drift(tmp_path):
    """A changed provider cannot quietly add edges or omit source facts through the alias."""
    pytest.importorskip('graphify')
    from graphify.extract import _extract_generic, _JAVA_CONFIG
    path = tmp_path / 'B.java'
    path.write_bytes(SOURCE)
    view = MODULE['normalize'](SOURCE, _parser())
    original = _extract_generic(path, _JAVA_CONFIG)
    recovered = _extract_generic(path, _JAVA_CONFIG, source_override=view['source'])
    recovered['edges'].append({'source': 'alias', 'target': 'invented', 'relation': 'calls'})
    assert MODULE['verify_extraction'](original, recovered, view) is None


def test_chunk_build_keeps_java_source_and_never_resolves_delegate_alias(tmp_path):
    """Check graph publication, source evidence and the cross-file alias collision case."""
    from comparison_provider import build_graph

    root = tmp_path / 'repo'
    root.mkdir()
    original = root / 'B.java'
    unrelated = root / 'Unrelated.java'
    original.write_bytes(SOURCE)
    view = MODULE['normalize'](SOURCE, _parser())
    alias = view['delegateAlias']
    unrelated.write_text(f'class Unrelated {{ static void {alias}(int value, boolean flag) {{}} }}')
    result = build_graph(root, tmp_path / 'graphify')
    metadata = result['metadata']['chunkAnalysis']
    diagnostics = metadata['analysisDiagnostics']
    assert diagnostics['analysisStatus'] == 'complete'
    assert diagnostics['errorCount'] == 0
    adaptation, = metadata['parserAdaptations']['files']
    assert adaptation['version'] == 'atlas-parser-views-v11'
    assert adaptation['path'] == 'B.java'
    assert adaptation['sourceHash'] == sha256(SOURCE).hexdigest()
    assert adaptation['parserViewHash'] == sha256(view['source']).hexdigest()
    assert adaptation['byteOffsetsPreserved'] and adaptation['lineOffsetsPreserved']
    assert adaptation['extractionFactsPreserved']
    assert adaptation['edits'] == view['edits']
    assert original.read_bytes() == SOURCE
    alias_nodes = {node['id'] for node in result['nodes'] if alias in node['label']}
    assert alias_nodes
    assert not [edge for edge in result['edges'] if edge['relation'] == 'calls' and edge['target'] in alias_nodes]


def test_chunk_build_retains_unrelated_java_parse_error(tmp_path):
    """A second genuine syntax error prevents publication of a recovered file."""
    from comparison_provider import build_graph

    root = tmp_path / 'repo'
    root.mkdir()
    (root / 'Valid.java').write_text('class Valid { static int value() { return 7; } }')
    broken = root / 'B.java'
    source = SOURCE.replace(b'this(adjust(value), true);', b'this(adjust(value), true); int broken = ;')
    broken.write_bytes(source)
    result = build_graph(root, tmp_path / 'graphify')
    metadata = result['metadata']['chunkAnalysis']
    assert metadata['parserAdaptations']['count'] == 0
    diagnostics = metadata['analysisDiagnostics']
    assert diagnostics['analysisStatus'] == 'partial'
    assert diagnostics['errorCount'] == 1
    issue, = diagnostics['issues']
    assert issue['path'] == 'B.java' and issue['code'] == 'PARSE_ERROR'
    assert issue['sourceHash'] == sha256(source).hexdigest()
    assert broken.read_bytes() == source
