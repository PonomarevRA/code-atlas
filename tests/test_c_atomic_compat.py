"""C11 scalar atomic recovery is byte preserving and never accepts a damaged file."""

import importlib.util
from pathlib import Path
import shutil
import subprocess

import pytest
from tree_sitter import Language, Parser
import tree_sitter_c


_PATH = Path(__file__).resolve().parents[1] / 'resources/integrations/graphify/c_atomic_compat.py'
_SPEC = importlib.util.spec_from_file_location('atlas_test_c_atomic_compat', _PATH)
_COMPAT = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_COMPAT)


@pytest.fixture
def parser():
    """Use the real installed C grammar, not a fake error classifier."""
    return Parser(Language(tree_sitter_c.language()))


@pytest.mark.parametrize('scalar', ['float', 'int', 'unsigned long', 'long double', '_Bool'])
def test_scalar_atomic_view_retains_original_locations(parser, scalar):
    """C11 atomic scalar forms have a clean view with identical length and newline bytes."""
    source = f'struct Meter {{\n    _Atomic({scalar}) peak;\n}};\n'.encode()
    assert parser.parse(source).root_node.has_error
    result = _COMPAT.normalize(source, parser)
    assert result['policy'] == 'c11-atomic-scalar-v1'
    assert not parser.parse(result['source']).root_node.has_error
    assert len(result['source']) == len(source)
    assert [i for i, value in enumerate(source) if value == 10] == [i for i, value in enumerate(result['source']) if value == 10]
    assert source.endswith(b'peak;\n};\n')
    changed = {i for i, (before, after) in enumerate(zip(source, result['source'])) if before != after}
    recorded = {edit['startByte'] for edit in result['edits']}
    assert changed == recorded and len(changed) == 2
    assert all(edit['endByte'] == edit['startByte'] + 1 for edit in result['edits'])
    assert all(source[i] in b'()' and result['source'][i] == 32 for i in changed)


def test_global_atomic_and_multiline_type_are_supported(parser):
    """The same token-safe form works at file scope and retains type whitespace."""
    source = b'_Atomic(\nunsigned long\n) counter;\nint read(void) { return 1; }\n'
    result = _COMPAT.normalize(source, parser)
    assert result and not parser.parse(result['source']).root_node.has_error
    assert result['source'].count(b'\n') == source.count(b'\n')


def test_comments_strings_and_ordinary_identifiers_are_unchanged(parser):
    """A nearby true atomic declaration must not rewrite lookalikes elsewhere."""
    source = (b'/* _Atomic(float) is documentation */\n'
              b'char *caption = "_Atomic(float)";\n'
              b'struct Meter { _Atomic(float) peak; };\n'
              b'int use(void) { return item_Atomic(1); }\n')
    result = _COMPAT.normalize(source, parser)
    assert result['source'].startswith(b'/* _Atomic(float) is documentation */\nchar *caption = "_Atomic(float)";')
    assert result['source'].endswith(b'int use(void) { return item_Atomic(1); }\n')
    assert len(result['edits']) == 2


@pytest.mark.parametrize('source', [
    b'struct Meter { _Atomic(float) peak; int bad( ; };',
    b'struct Meter { _Atomic(int*) pointer; };',
    b'struct Meter { _Atomic(float) peak; _Atomic(int*) pointer; };',
    b'struct Meter { _Atomic(const int) peak; };',
    b'struct Meter { _Atomic(float) peak; _Atomic(int float) wrong; };',
    b'struct Meter { _Atomic(float) peak; int broken = ; };',
])
def test_unrelated_errors_or_unsupported_types_stay_failed(parser, source):
    """Whole-view reparsing prevents one supported token from laundering other damage."""
    assert parser.parse(source).root_node.has_error
    assert _COMPAT.normalize(source, parser) is None


def test_clean_qualifier_form_needs_no_adaptation(parser):
    """Already valid syntax stays on the provider's original fast path."""
    assert _COMPAT.normalize(b'struct Meter { _Atomic float peak; };', parser) is None


def test_adaptation_budgets_are_hard_limits(parser):
    """Oversized source or too many atomic forms cannot expand fallback work indefinitely."""
    assert _COMPAT.normalize(b' ' * (_COMPAT.MAX_SOURCE_BYTES + 1), parser) is None
    source = b'\n'.join(f'_Atomic(float) item{index};'.encode() for index in range(_COMPAT.MAX_ATOMIC_SPECIFIERS + 1))
    assert _COMPAT.normalize(source, parser) is None


@pytest.mark.parametrize('source', [
    b'_Atomic(int) unsigned x;',
    b'unsigned _Atomic(int) x;',
    b'long _Atomic(int) x;',
    b'_Atomic(int) /* type comment */ unsigned x;',
    b'unsigned /* type comment */ _Atomic(int) x;',
    b'struct Meter { _Atomic(int) long peak; };',
])
def test_outer_fundamental_type_words_are_never_laundered(parser, source):
    """Invalid original specifiers cannot be accepted by merging them into the operand."""
    assert _COMPAT.normalize(source, parser) is None


@pytest.mark.parametrize('source', [
    b'const _Atomic(int) x;',
    b'static volatile _Atomic(int) *x;',
    b'_Atomic(int) const x;',
    b'int value(void) { return sizeof(_Atomic(int)); }',
    b'_Atomic(int) value(_Atomic(int) x) { return x; }',
    b'typedef _Atomic(int) AtomicInt;',
])
def test_outer_qualifiers_and_declaration_contexts_remain_supported(parser, source):
    """The owner guard keeps valid qualifiers, return types, parameters and type operands."""
    result = _COMPAT.normalize(source, parser)
    assert result is not None
    assert not parser.parse(result['source']).root_node.has_error


@pytest.mark.parametrize('source,valid', [
    (b'_Atomic(int) unsigned x;', False),
    (b'unsigned _Atomic(int) x;', False),
    (b'long _Atomic(int) x;', False),
    (b'_Atomic(int) /* type comment */ unsigned x;', False),
    (b'const _Atomic(int) x;', True),
    (b'static volatile _Atomic(int) *x;', True),
    (b'int value(void) { return sizeof(_Atomic(int)); }', True),
    (b'_Atomic(int) value(_Atomic(int) x) { return x; }', True),
])
def test_native_clang_original_and_accepted_view_agree(parser, source, valid):
    """An available independent C compiler validates positive and malformed specifier cases."""
    clang = shutil.which('clang')
    if clang is None:
        pytest.skip('Native clang unavailable; grammar-level cases remain covered')
    command = [clang, '-fsyntax-only', '-std=c11', '-x', 'c', '-']
    original = subprocess.run(command, input=source, capture_output=True, timeout=10)
    assert (original.returncode == 0) is valid
    result = _COMPAT.normalize(source, parser)
    if not valid:
        assert result is None
        return
    assert result is not None
    view = subprocess.run(command, input=result['source'], capture_output=True, timeout=10)
    assert view.returncode == original.returncode == 0
