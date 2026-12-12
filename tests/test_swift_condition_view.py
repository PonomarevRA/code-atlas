"""Whole-condition Swift compatibility with explicit source mapping and effect scope."""

from bisect import bisect_left
from pathlib import Path
import platform
import runpy
import shutil
import subprocess
import sys

import pytest
from tree_sitter import Language, Parser
import tree_sitter_swift

MODULE = runpy.run_path(str(Path(__file__).parents[1] / 'resources' / 'integrations'
                           / 'graphify' / 'swift_condition_view.py'))


@pytest.fixture
def parser():
    """Use the production tree-sitter Swift grammar for every regression."""
    return Parser(Language(tree_sitter_swift.language()))


@pytest.mark.parametrize('arguments', ['value', 'session.transcript.session', '', 'session, other: value'])
def test_whole_condition_view_retains_effects_original_bytes_and_lines(parser, arguments):
    """Grouping contains try and await together; each transformed byte remains traceable."""
    source = ('// UTF-8: пример\nfunc run() async throws {\n'
              f' if try await client.cleanAudio({arguments}) {{\n  success()\n }}\n}}\n').encode()
    assert parser.parse(source).root_node.has_error
    result = MODULE['normalize'](source, parser)
    assert result is not None
    view = result['source']
    assert b'if (try await client.cleanAudio(' in view
    assert len(view) == len(source) + len(result['insertions'])
    positions = [position + index for index, position in enumerate(result['insertions'])]
    assert bytes(char for index, char in enumerate(view) if index not in set(positions)) == source
    assert view.count(b'\n') == source.count(b'\n')
    assert not parser.parse(view).root_node.has_error
    for offset in range(len(view)):
        original = offset - bisect_left(positions, offset)
        if offset not in positions:
            assert source[original] == view[offset]


@pytest.mark.parametrize('header', [
    'if try? await client.cleanAudio(value)',
    'if try! await client.cleanAudio(value)',
    'if await client.cleanAudio(value)',
    'if let value = try await client.cleanAudio(session)',
    'if try await client.cleanAudio(value), ready',
    'if try await client.cleanAudio(value) && ready',
    'if try await client.cleanAudio(value) ?? ready',
    'if try await client.cleanAudio({ ready })',
    'if try await client.cleanAudio(getValue())',
    'if try await client.cleanAudio(value + other)',
    'if try await client?.cleanAudio(value)',
    'while try await client.cleanAudio(value)',
    'if (try await client.cleanAudio(value))',
])
def test_other_condition_shapes_are_not_rewritten(parser, header):
    """Bindings, operators, optional effects and ambiguous argument contexts fail closed."""
    source = f'func run() async throws {{\n {header} {{ success() }}\n}}\n'.encode()
    assert MODULE['normalize'](source, parser) is None


def test_unrelated_malformed_source_is_not_accepted(parser):
    """Repairing a known condition cannot hide a separate syntax failure."""
    source = b'func run() async throws { if try await client.cleanAudio(value) { success() } }\nfunc broken( {\n'
    assert MODULE['normalize'](source, parser) is None


@pytest.mark.parametrize('closure', ['{ ready() }', '{ value in ready(value) }'])
def test_legitimate_trailing_closure_retained_when_other_condition_needs_recovery(parser, closure):
    """An existing call closure stays with its call when a different if is repaired."""
    legitimate = f'if try await check() {closure} {{ body() }}'.encode()
    source = (b'func run() async throws { ' + legitimate
              + b'; if try await client.cleanAudio(value) { body() } }')
    result = MODULE['normalize'](source, parser)
    assert result is not None
    assert legitimate in result['source']
    assert len(result['edits']) == 1
    assert not parser.parse(result['source']).root_node.has_error


def test_comment_between_arguments_and_block_is_not_rewritten(parser):
    """Unsupported trivia around the ambiguous boundary remains an explicit failure."""
    source = b'func run() async throws { if try await client.cleanAudio(value) /* comment */ { body() } }'
    assert MODULE['normalize'](source, parser) is None


def test_comment_and_string_spelling_cannot_trigger_a_condition(parser):
    """A text match outside an AST condition is never a reason to insert bytes."""
    source = b'let text = "if try await client.cleanAudio(value) {"\n// if try await client.cleanAudio(value) {\nlet broken =\n'
    assert MODULE['normalize'](source, parser) is None


def test_byte_budget_precedes_native_parse():
    """Large input remains unprocessed rather than allocating an unbounded native tree."""
    class ForbiddenParser:
        """Expose any unexpected parse call."""
        def parse(self, source):
            """Fail if the byte cap is not checked first."""
            raise AssertionError('Oversized parse')

    assert MODULE['normalize'](b' ' * (MODULE['MAX_SOURCE_BYTES'] + 1), ForbiddenParser()) is None


def test_large_malformed_shared_error_parent_is_rejected(parser):
    """Thousands of try expressions under one ERROR cannot become candidate conditions."""
    source = b'func f() { ' + b'try await f(x) ' * 4000 + b'}'
    assert MODULE['normalize'](source, parser) is None


def test_sibling_checks_use_immediate_predecessor_and_shared_budget(monkeypatch):
    """No parent-wide scan occurs, and a long following sibling list stops at its cap."""
    class Node:
        """Provide only bounded sibling access; child materialization is prohibited."""
        def __init__(self, kind, start=0, end=0, parent=None, previous=None, following=None):
            """Describe one parser sibling without building a fake AST."""
            self.type, self.start_byte, self.end_byte = kind, start, end
            self.parent, self.prev_sibling, self.next_sibling = parent, previous, following

        @property
        def children(self):
            """Fail if candidate recognition regresses to scanning the common parent."""
            raise AssertionError('Parent children must not be materialized')

    parent = Node('ERROR')
    previous = Node('if', end=2)
    following = Node('identifier', following=Node('identifier'))
    candidate = Node('try_expression', start=3, parent=parent,
                     previous=previous, following=following)
    direct_if = MODULE['_direct_if']
    monkeypatch.setitem(direct_if.__globals__, 'MAX_AST_NODES', 1)
    budget = [0]
    assert not direct_if(b'if try', candidate, budget)
    assert budget == [2]
    candidate.prev_sibling = Node('identifier')
    budget = [0]
    assert not direct_if(b'if try', candidate, budget)
    assert budget == [0]


def test_native_typecheck_preserves_whole_boolean_effect_scope(parser, tmp_path):
    """Both original and grouped conditions typecheck with a real throwing async client."""
    compiler = shutil.which('swiftc')
    if compiler is None:
        pytest.skip('Native Swift typecheck is optional; runtime does not call it')
    cache = tmp_path / 'swift-module-cache'
    cache.mkdir()
    command = [compiler, '-module-cache-path', str(cache)]
    if sys.platform == 'darwin':
        sdk = subprocess.run(['xcrun', '--sdk', 'macosx', '--show-sdk-path'],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             check=True, timeout=20).stdout.decode().strip()
        command.extend(['-sdk', sdk, '-target', platform.machine() + '-apple-macosx14.0'])
    source = b'''struct Client {
 func cleanAudio(_ session: Int) async throws -> Bool { return session > 0 }
}
func example(_ client: Client, _ session: Int) async throws {
 if try await client.cleanAudio(session) { print("ready") }
}
'''
    view = MODULE['normalize'](source, parser)
    assert view is not None
    for data in (source, view['source']):
        checked = subprocess.run([*command, '-typecheck', '-'], input=data,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        assert checked.returncode == 0, checked.stderr.decode(errors='replace')
