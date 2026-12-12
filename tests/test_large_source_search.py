"""Large source previews retain one complete syntax context with bounded Python buffers."""
from hashlib import sha256
import os
from pathlib import Path
import pytest
from atlas.large_source_search import large_source, MAX_LARGE_SOURCE_BYTES, SLOTS
from atlas.source_viewer import SourceError
from atlas import checkout_file_search
from test_checkout_file_search import running_checkout


def test_wide_cpp_signature_avoids_unbounded_shared_helpers(tmp_path, monkeypatch):
    """
    Keep C++ declarator extraction bounded even when its parameters exceed AST visits.

    Args:
        tmp_path: Isolated source root; C++ grammar is tested internally, not enabled by this test.
        monkeypatch: Refuse shared helpers that materialize full sibling lists.
    """
    def forbidden(*args):
        """
        Fail if the large-input path calls the unbounded shared declaration helpers.

        Args:
            args: Unused arguments of the shared helper being guarded.
        Raises:
            AssertionError: A large preview invoked an eager shared helper.
        """
        raise AssertionError('large preview must use bounded declaration helpers')

    monkeypatch.setattr(checkout_file_search, 'declaration_name', forbidden)
    monkeypatch.setattr(checkout_file_search, 'method_parameters', forbidden)
    from tree_sitter import Language, Parser
    import tree_sitter_cpp
    from atlas.member_languages import LANGUAGES

    raw = '//' + 'x' * 1100000 + '\nint work(' + ','.join('int p' + str(i) for i in range(12000)) + ') { return 1; }'
    (tmp_path / 'wide.cpp').write_text(raw)
    parser = Parser(Language(tree_sitter_cpp.language()))
    with large_source(tmp_path, Path('wide.cpp')) as (source, _):
        payload = checkout_file_search._search_declarations(parser.parse(source.read), source, LANGUAGES['.cpp'], 'work', 10)
    assert payload['declarations'][0]['name'] == 'work'
    assert payload['coverage']['status'] == 'partial'
    assert payload['coverage']['visitedAstNodes'] <= payload['coverage']['maxAstNodes']
    assert source.truncated is True


@pytest.mark.parametrize('name,prefix,body', [
    ('Big.py', '#', '\nclass Big:\n    def work(self, value):\n        return value\n'),
    ('Big.mjs', '//', '\nclass Big { work(value) { return value; } }\n'),
    ('Big.cs', '//', '\nclass Big { int work(int value) { return value; } }\n'),
])
def test_four_megabyte_sources_keep_class_context(running_checkout, name, prefix, body):
    """
    Find the actual method inside a class following a comment larger than the viewer budget.

    Args:
        running_checkout: Real leased checkout fixture with a controlled map builder.
        name: Existing supported source-language extension.
        prefix: Valid comment prefix for that language.
        body: Valid class and method, never executed by this test.
    """
    client, _, _, source, sid = running_checkout
    raw = (prefix + 'x' * (4 * 1024 * 1024) + body).encode()
    source.with_name(name).write_bytes(raw)
    response = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': name, 'query': 'Big.work'})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['sourceHash'] == sha256(raw).hexdigest()
    assert result['declarations'][0]['owner'] == 'Big'
    assert result['declarations'][0]['name'] == 'work'
    assert result['coverage']['status'] == 'complete'
    assert result['coverage']['inputMode'] == 'block-backed-temporary-file'
    assert result['coverage']['blockBytes'] == 65536


def test_normalization_preserves_raw_hash_and_line_across_blocks(running_checkout):
    """
    Normalize split CRLF and multibyte UTF-8 while retaining original-byte provenance.

    Args:
        running_checkout: Leased source root with HTTP endpoint.
    """
    client, _, _, source, sid = running_checkout
    raw = b'\xef\xbb\xbf//' + b'x' * (65536 - 6) + b'\r\n'
    raw += ('//Я' * 400000 + '\r\nclass Big { work() {} }\r').encode()
    source.with_name('unicode.mjs').write_bytes(raw)
    result = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': 'unicode.mjs', 'query': 'work'})
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload['sourceHash'] == sha256(raw).hexdigest()
    assert payload['declarations'][0]['line'] == 3


def test_signature_slice_limit_is_explicit(running_checkout):
    """
    A clipped declaration must mark partial coverage rather than claim complete parameter text.

    Args:
        running_checkout: Leased source root with HTTP endpoint.
    """
    client, _, _, source, sid = running_checkout
    content = '//' + 'x' * 1100000 + '\nclass Big { work(' + ','.join('value' + str(i) for i in range(3000)) + ') {} }'
    source.with_name('params.mjs').write_text(content)
    result = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': 'params.mjs', 'query': 'work'})
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload['coverage']['status'] == 'partial'
    assert payload['coverage']['textLimited'] is True
    assert payload['declarations'][0]['textTruncated'] is True


def test_changed_source_is_rejected_after_parsing(running_checkout, monkeypatch):
    """
    A concurrent source edit invalidates the response despite a successfully parsed private copy.

    Args:
        running_checkout: Leased source root with HTTP endpoint.
        monkeypatch: Insert a deterministic edit immediately after declaration traversal.
    """
    client, _, _, source, sid = running_checkout
    path = source.with_name('change.mjs')
    path.write_text('//' + 'x' * 1100000 + '\nclass Big {}')
    original = checkout_file_search._search_declarations

    def changing(*args):
        """
        Traverse the pinned copy, then replace its source before verification.

        Args:
            args: Unchanged internal traversal arguments.
        Returns:
            The stale traversal result, which the route must reject.
        """
        result = original(*args)
        path.write_text('class Changed {}')
        return result

    monkeypatch.setattr(checkout_file_search, '_search_declarations', changing)
    response = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': path.name})
    assert response.status_code == 409


@pytest.mark.skipif(os.name == 'nt', reason='POSIX descriptor-specific guards')
def test_descriptor_guards_and_large_input_budget(tmp_path):
    """
    Reject symlinks, FIFO and over-budget files before parsing or blocking reads.

    Args:
        tmp_path: Owned isolated source root for descriptor tests.
    """
    (tmp_path / 'real.py').write_text('pass')
    (tmp_path / 'link.py').symlink_to(tmp_path / 'real.py')
    os.mkfifo(tmp_path / 'fifo.py')
    with (tmp_path / 'huge.py').open('wb') as stream:
        stream.truncate(MAX_LARGE_SOURCE_BYTES + 1)
    for name, status in [('link.py', 403), ('fifo.py', 415), ('huge.py', 413)]:
        with pytest.raises(SourceError) as error:
            with large_source(tmp_path, Path(name)):
                raise AssertionError('Unsafe input was admitted')
        assert error.value.status == status


def test_large_slots_do_not_queue(running_checkout):
    """
    Additional callers receive explicit retryable busy status when both parser slots are owned.

    Args:
        running_checkout: Leased source root with HTTP endpoint.
    """
    client, _, _, source, sid = running_checkout
    source.with_name('busy.py').write_text('#' + 'x' * 1100000)
    assert SLOTS.acquire(False)
    assert SLOTS.acquire(False)
    try:
        result = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': 'busy.py'})
        assert result.status_code == 503
    finally:
        SLOTS.release()
        SLOTS.release()


def test_wide_class_keeps_ast_visit_budget(running_checkout):
    """
    Report an incomplete traversal of a wide class instead of allocating all sibling wrappers.

    Args:
        running_checkout: Leased source root with HTTP endpoint.
    """
    client, _, _, source, sid = running_checkout
    content = '//' + 'x' * 1100000 + '\nclass Big {\n' + 'work() {}\n' * 10000 + '}'
    source.with_name('wide.mjs').write_text(content)
    response = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': 'wide.mjs', 'limit': 2})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['coverage']['astLimited'] is True
    assert result['coverage']['visitedAstNodes'] <= checkout_file_search.MAX_AST_NODES
    assert result['coverage']['status'] == 'partial'


@pytest.mark.parametrize('bad', [b'\0', b'\xff'])
def test_large_binary_or_invalid_utf8_releases_slots(running_checkout, bad):
    """
    Reject invalid large text without leaking either large-preview slot.

    Args:
        running_checkout: Leased source root with HTTP endpoint.
        bad: Binary NUL or invalid UTF-8 byte after the first input block.
    """
    client, _, _, source, sid = running_checkout
    path = source.with_name('invalid.mjs')
    path.write_bytes(b'//' + b'x' * 1100000 + bad)
    endpoint = f'/api/checkout-sessions/{sid}/file-search'
    for _ in range(3):
        assert client.post(endpoint, json={'path': path.name}).status_code == 415
    path.write_text('//' + 'x' * 1100000 + '\nclass Healthy {}')
    assert client.post(endpoint, json={'path': path.name}).status_code == 200


@pytest.mark.parametrize('replacement', ['identical', 'symlink'])
def test_second_open_catches_replaced_path(running_checkout, monkeypatch, replacement):
    """
    An unchanged original descriptor does not authorize a replaced filesystem path.

    Args:
        running_checkout: Leased source root with HTTP endpoint.
        monkeypatch: Replace the path deterministically after traversing the private copy.
        replacement: Byte-identical regular replacement or a substituted symbolic link.
    """
    client, _, _, source, sid = running_checkout
    path = source.with_name('replace.mjs')
    raw = ('//' + 'x' * 1100000 + '\nclass Big {}').encode()
    path.write_bytes(raw)
    original = checkout_file_search._search_declarations

    def replacing(*args):
        """
        Preserve source bytes but change the path object after parsing.

        Args:
            args: Unchanged internal declaration traversal arguments.
        Returns:
            A result that must be refused by descriptor/path verification.
        """
        result = original(*args)
        fresh = path.with_suffix('.next')
        fresh.write_bytes(raw)
        path.unlink()
        if replacement == 'identical':
            fresh.rename(path)
        else:
            path.symlink_to(fresh)
        return result

    monkeypatch.setattr(checkout_file_search, '_search_declarations', replacing)
    response = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': path.name})
    assert response.status_code == 409
