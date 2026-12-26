"""Guard Maven archetype boundaries without using generated projects or Maven itself."""

from hashlib import sha256
from pathlib import Path
import runpy

import pytest

from comparison_provider import build_graph

pytest.importorskip("graphify", reason="Historical extractor comparison only")


MODULE = runpy.run_path(str(Path(__file__).parents[1] / 'resources/integrations/graphify/java_template.py'))
EXTRACT = MODULE['extract_java_template']
HEADER = b'package ${package};\r\n'
SOURCE = (b'/* License */\r\n// Example\r\n' + HEADER +
          b'import tools.Helper;\r\n'
          b'public class Example {\r\n'
          b'    public static void main(String[] args) {\r\n'
          b'        Helper helper = new Helper() {\r\n'
          b'            public void run() { Helper.call(); }\r\n'
          b'        };\r\n'
          b'    }\r\n'
          b'}\r\n')


def _template(root, contents):
    """Create a Maven-style tree with a literal template, never substituting a package."""
    path = root / 'archetype-resources' / 'src' / 'main' / 'java' / 'Example.java'
    path.parent.mkdir(parents=True)
    path.write_bytes(contents)
    return path


def test_original_positions_and_names_without_runtime_edges(tmp_path):
    """Keep only real declarations and source coordinates, including an anonymous method."""
    path = _template(tmp_path, SOURCE)
    result = EXTRACT(path)
    assert path.read_bytes() == SOURCE
    assert result['edges'] == result['raw_calls'] == []
    assert all(node['template'] == 'maven-archetype' for node in result['nodes'])
    assert [(node['label'], node['source_location']) for node in result['nodes']] == [
        ('Example.java', 'L1'), ('Java template class · Example', 'L5'),
        ('Java template method · main()', 'L6'), ('Java template method · run()', 'L8')]


@pytest.mark.parametrize('body', [
    b'', b'import tools.Helper;', b'package valid; class A {}', b'class A {} package other;',
    b'class A { void ok() {} void bad( }', b'class ${name} {}', b'class A {}\x00',
    b'class A {} // \xff', b'class Good {} /* broken', b'class A {}\nvoid orphan() {}',
])
def test_malformed_or_unsupported_unit_discards_all_facts(tmp_path, body):
    """Reject partial trees, misplaced directives, missing classes and invalid encodings."""
    assert EXTRACT(_template(tmp_path, HEADER + body)) == {
        'nodes': [], 'edges': [], 'parse_errors': True}


@pytest.mark.parametrize('extra,limit', [
    (b' ' * MODULE['_MAX_BYTES'], 'source byte'),
    (b'class ' + b'A' * 257 + b' {}', 'identifier byte'),
    (b''.join(f'class C{i} {{}}'.encode() for i in range(MODULE['_MAX_SYMBOLS'])), 'symbol'),
])
def test_template_limit_is_not_silent_truncation(tmp_path, extra, limit):
    """A valid prefix before a limit cannot certify the rest of a template."""
    path = _template(tmp_path, SOURCE + extra)
    assert EXTRACT(path) == {'nodes': [], 'edges': [], 'error': f'Java template {limit} limit'}


def test_plain_java_in_archetype_uses_provider(tmp_path):
    """Maven text inside a comment or literal must not override native Java analysis."""
    pytest.importorskip('graphify')
    from graphify.extract import extract_java
    path = _template(tmp_path, b'/*\n' + HEADER + b'*/\npackage demo;\n'
                     b'class Example { String text = "package ${package};"; void work() {} }\n')
    result = EXTRACT(path)
    assert result == extract_java(path)
    assert result['edges'] and not result.get('parse_errors')


def test_worker_isolates_invalid_java_and_preserves_template_hash(tmp_path):
    """Verify the provider dispatch and cache use the project-relative directory boundary."""
    root = tmp_path / 'repo'
    source = _template(root, SOURCE)
    relative = source.relative_to(root).as_posix()
    (root / 'Example.java').write_bytes(SOURCE)
    bad = source.with_name('Bad.java')
    bad.write_bytes(HEADER + b'class Bad { void broken( }')
    for _ in range(2):
        graph = build_graph(root, tmp_path / 'job')
        analysis = graph['metadata']['chunkAnalysis']
        records = {row['file']: row for row in analysis['sourceFiles']}
        assert records[relative]['sha256'] == sha256(SOURCE).hexdigest()
        issues = analysis['analysisDiagnostics']['issues']
        assert {(row['path'], row['code']) for row in issues} == {
            ('Example.java', 'PARSE_ERROR'), (bad.relative_to(root).as_posix(), 'PARSE_ERROR')}
        nodes = [node for node in graph['nodes'] if node.get('template') == 'maven-archetype']
        assert len(nodes) == 4 and {node['file'] for node in nodes} == {relative}
        assert sorted(node['line'] for node in nodes) == [1, 5, 6, 8]
        assert graph['edges'] == []
