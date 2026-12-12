"""Identity offset optimization preserves exact UTF-8 spans and input limits."""
from array import array
from bisect import bisect_right

import pytest

from atlas.documents.models import DocumentError
from atlas.documents.text_source import TextSource


@pytest.mark.parametrize('text', ['', 'one', 'one\n', 'one\r\ntwo\r\n',
    '\n\n', '\r', 'a\v\fb\x85c\u2028d', 'é\r\n😀\nend', 'ascii\nλ'])
def test_all_spans_match_original_character_and_utf8_coordinates(tmp_path, text):
    """Exercise every interval, including empty/end/CRLF and Unicode fallback."""
    path = tmp_path / 'captured.txt'
    raw = text.encode('utf-8')
    path.write_bytes(raw)
    source = TextSource(path, {})
    expected_lines = [0] + [index + 1 for index, value in enumerate(text) if value == '\n']
    assert source.line_offsets == expected_lines
    assert isinstance(source.byte_offsets, range if text.isascii() else array)
    for start in range(len(text) + 1):
        for end in range(start, len(text) + 1):
            span = source.span(start, end)
            assert span['byteStart'] == len(text[:start].encode('utf-8'))
            assert span['byteEnd'] == len(text[:end].encode('utf-8'))
            assert raw[span['byteStart']:span['byteEnd']].decode('utf-8') == text[start:end]
            assert span['lineStart'] == bisect_right(expected_lines, start)
            assert span['lineEnd'] == bisect_right(expected_lines, max(start, end - 1))
    assert path.read_bytes() == raw


def test_ascii_identity_does_not_bypass_input_or_encoding_limits(tmp_path):
    """Input validation still runs before either coordinate representation exists."""
    path = tmp_path / 'captured.txt'
    path.write_bytes(b'ascii')
    with pytest.raises(DocumentError) as error:
        TextSource(path, {'maxInputBytes': 2})
    assert error.value.code == 'INPUT_LIMIT'
    path.write_bytes(b'\xff')
    with pytest.raises(DocumentError) as error:
        TextSource(path, {})
    assert error.value.code == 'ENCODING_UNSUPPORTED'
