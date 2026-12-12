"""Precise Swift grammar compatibility without accepting malformed source."""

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
                           / 'graphify' / 'swift_parser_view.py'))


@pytest.fixture
def parser():
    """Use the real installed Swift grammar for regression acceptance."""
    return Parser(Language(tree_sitter_swift.language()))


@pytest.mark.parametrize('expression', [
    'let value = object as? Double ?? 20',
    'let value=object as? Double ?? 20',
    'alert.text = result?["message"] as? String ?? "Unavailable"',
    'let value = popup.selectedItem?.representedObject as? String\n            ?? settings.string(forKey: "device")',
])
def test_optional_cast_grouping_preserves_lines_and_maps_insertions(parser, expression):
    """Grouping retains every original byte, including Swift-significant operator spacing."""
    source = ('// UTF-8 keeps byte coordinates: пример\n' + expression + '\n').encode()
    assert parser.parse(source).root_node.has_error
    result = MODULE['normalize'](source, parser)
    assert result is not None and result['policy'] == MODULE['POLICY']
    view = result['source']
    assert len(view) == len(source) + 2 * len(result['edits'])
    assert view.count(b'\n') == source.count(b'\n')
    assert view.count(b'\r') == source.count(b'\r')
    expanded_positions = {position + index for index, position in enumerate(result['insertions'])}
    assert bytes(char for index, char in enumerate(view) if index not in expanded_positions) == source
    assert not parser.parse(view).root_node.has_error


@pytest.mark.parametrize('source', [
    b'let value = (object as? Double) ?? 20\n',
    b'let value = object as? Foundation.String ?? ""\n',
    b'let value = object as! Double ?? 20\n',
    b'let value = object as? Double ??20\n',
    b'let value = object as? [String: Any] ?? [:]\n',
    b'let value = object as? Double? ?? 20\n',
    b'let value = object as? Double /* comment */ ?? 20\n',
    b'let note = "object as? Double ?? 20"\nlet broken =\n',
    b'let value = object as? Double ??\n',
    b'let value = object as? Double ?? 20\nfunc broken( {\n',
])
def test_unsupported_and_malformed_source_does_not_gain_acceptance(parser, source):
    """Clean/unsupported inputs pass through; real errors are never hidden by a broad mask."""
    assert MODULE['normalize'](source, parser) is None


def test_many_independent_casts_have_a_hard_edit_budget(parser):
    """Excessive rewrites fail closed instead of returning a partly normalized file."""
    source = b'\n'.join(f'let value{i} = object as? Double ?? 20'.encode() for i in range(65))
    assert MODULE['normalize'](source, parser) is None


def test_nested_casts_are_not_guessed(parser):
    """The conservative view refuses nested precedence-sensitive repairs."""
    source = b'let value = object as? Double ?? other as? Double ?? 20\n'
    assert MODULE['normalize'](source, parser) is None


@pytest.mark.parametrize('effect', ['try?', 'try!', 'try', 'await', 'try await'])
@pytest.mark.parametrize('operand', ['{effect} produce()', '({effect} produce())'])
def test_effect_scope_is_not_rewritten(parser, effect, operand):
    """Both enclosing and operand-local effects refuse potentially narrowing parentheses."""
    expression = operand.format(effect=effect)
    source = f'let value = {expression} as? Double ?? fallback()\n'.encode()
    assert MODULE['normalize'](source, parser) is None


def test_native_typecheck_valid_try_scope_is_retained(parser, tmp_path):
    """An accepted original must not be replaced by a view that uncovers throwing fallback."""
    compiler = shutil.which('swiftc')
    if compiler is None:
        pytest.skip('Native Swift typecheck is optional; runtime does not invoke it')
    cache = tmp_path / 'swift-module-cache'
    cache.mkdir()
    command = [compiler, '-module-cache-path', str(cache)]
    if sys.platform == 'darwin':
        sdk = subprocess.run(['xcrun', '--sdk', 'macosx', '--show-sdk-path'],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             check=True, timeout=20).stdout.decode().strip()
        # SDK and module-cache defaults can refer to an unavailable host target
        # or unwritable user directory. Use the installed SDK and a stable target.
        command.extend(['-sdk', sdk, '-target', platform.machine() + '-apple-macosx14.0'])
    source = (
        'enum Failure: Error { case expected }\n'
        'func produce() throws -> Any { return 1.0 }\n'
        'func fallback() throws -> Double { throw Failure.expected }\n'
        'func example() {\n'
        ' let value = try? produce() as? Double ?? fallback()\n'
        ' _ = value\n'
        '}\n'
    ).encode()
    checked = subprocess.run([*command, '-typecheck', '-'], input=source,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
    assert checked.returncode == 0, checked.stderr.decode(errors='replace')
    assert MODULE['normalize'](source, parser) is None
    narrowed = source.replace(b'try? produce() as? Double', b'(try? produce() as? Double)')
    rejected = subprocess.run([*command, '-typecheck', '-'], input=narrowed,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
    assert rejected.returncode != 0
    assert b'try' in rejected.stderr


def test_large_source_is_rejected_before_parser_allocation():
    """The source-byte budget is enforced before entering a native parser."""
    class ForbiddenParser:
        """Expose accidental parsing of an over-budget byte string."""
        def parse(self, value):
            """Never allocate a tree in this test."""
            raise AssertionError('Oversized source was parsed')

    assert MODULE['normalize'](b' ' * (MODULE['MAX_SOURCE_BYTES'] + 1), ForbiddenParser()) is None


def test_extraction_uses_real_provider_source_override(tmp_path, parser):
    """The provider sees clean syntax with the original file/line identities."""
    from graphify.extract import _extract_generic, _SWIFT_CONFIG
    path = tmp_path / 'Example.swift'
    source = b'class Example {\n func value() {\n  let value = object as? Double ?? 20\n }\n}\n'
    path.write_bytes(source)
    result = MODULE['normalize'](source, parser)
    assert result is not None
    extracted = _extract_generic(path, _SWIFT_CONFIG, source_override=result['source'])
    assert not extracted.get('parse_errors') and not extracted.get('error')
    assert any(node.get('label', '').endswith('value()') for node in extracted['nodes'])
    assert path.read_bytes() == source


@pytest.mark.parametrize('expression', [
    'let value = object as? Double ?? 20',
    'let value=object as? Double ?? 20',
    'alert.text = result?["message"] as? String ?? "Unavailable"',
    'let value = popup.selectedItem?.representedObject as? String\n            ?? settings.string(forKey: "device")',
])
def test_native_swift_parse_accepts_original_and_view_when_available(parser, expression):
    """Native parsing catches operator-whitespace errors that tree-sitter can miss."""
    compiler = shutil.which('swiftc')
    if compiler is None:
        pytest.skip('Native Swift parser is optional; the runtime adapter does not invoke it')
    source = (expression + '\n').encode()
    normalized = MODULE['normalize'](source, parser)
    assert normalized is not None
    for data in (source, normalized['source']):
        parsed = subprocess.run([compiler, '-frontend', '-parse', '-'], input=data,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        assert parsed.returncode == 0, parsed.stderr.decode(errors='replace')
