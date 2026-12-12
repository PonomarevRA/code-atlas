"""Bounded deferred JSON classification consumes events, not a document tree."""
import builtins
from hashlib import sha256
import io
from pathlib import Path
import runpy
import pytest

PROBE = runpy.run_path(str(Path(__file__).parents[1] / 'resources/integrations/graphify/json_data_probe.py'))


class Source:
    """Expose a readinto-only source and record reusable buffer identities."""

    def __init__(self, content):
        """
        Keep test bytes separate from the streaming reader's measured allocations.

        Args:
            content: Exact synthetic input bytes or the source fixture payload.
        Returns:
            None; assertions verify the documented contract or raise on a mismatch.
        """
        self.content = content
        self.buffers = set()
        self.largest_read = 0
        self.total = 0

    def open(self, mode):
        """
        Provide only bounded readinto; eager reads in the implementation fail the test.

        Args:
            mode: Required binary read mode, rb; any other mode fails the fixture.
        Returns:
            Fresh context-managed reader exposing controlled readinto behavior.
        """
        assert mode == 'rb'
        owner = self

        class Reader(io.BytesIO):
            """Record requested buffers while retaining the ordinary context-manager contract."""
            def readinto(self, buffer):
                """
                Read into the same allocation and account for the admitted byte budget.

                Args:
                    buffer: Caller-owned writable buffer reused by the streaming reader.
                Returns:
                    Number of bytes copied into the supplied buffer.
                """
                owner.buffers.add(id(buffer.obj))
                owner.largest_read = max(owner.largest_read, len(buffer))
                count = super().readinto(buffer)
                owner.total += count
                return count

            def read(self, *args):
                """
                Prevent a hidden eager fallback in the probe.

                Args:
                    *args: Original protocol arguments forwarded or deliberately ignored by this fixture.
                Returns:
                    Never returns; raises AssertionError to reject allocating reads.
                """
                raise AssertionError('The probe must use readinto')
        return Reader(self.content)


def test_probe_reuses_one_buffer_and_hashes_exact_bytes():
    """
    Strings spanning chunks and nested arrays preserve identity without retaining records.
    Returns:
        None; assertions verify the documented contract or raise on a mismatch.
    """
    content = b'[' + b'{"text":"hello \\u263a","n":1},' * 10000 + b'null]'
    source = Source(content)
    assert PROBE['probe_data'](source, len(content)) == sha256(content).hexdigest()
    assert len(source.buffers) == 1
    assert source.largest_read <= 65536
    assert source.total == len(content)


@pytest.mark.parametrize('content', [
    b'[true]garbage', b'["\xff"]', b'["' + b'x' * (1048576 + 1) + b'"]',
    b'[' * 65 + b'0' + b']' * 65, b'{"summary":{},"dependencies":{}}',
    b'{"summary":{},"sha256":{},"boardSha256":1,"journal":{"steps":[]}}',
    b'{"summary":{},"sha256":{},"boardSha256":"x","journal":{"steps":{}}}',
])
def test_invalid_unknown_and_over_budget_documents_are_not_accepted(content):
    """
    Invalid syntax, token/depth limits and unfamiliar envelopes remain explicit failures.

    Args:
        content: Exact synthetic input bytes or the source fixture payload.
    Returns:
        None; assertions verify the documented contract or raise on a mismatch.
    """
    assert PROBE['probe_data'](Source(content), 8 * 1024 * 1024, allow_report=True) is None


def test_byte_budget_stops_after_at_most_one_extra_byte():
    """
    A growing or adversarial source cannot force an unbounded classification read.
    Returns:
        None; assertions verify the documented contract or raise on a mismatch.
    """
    source = Source(b'[' + b' ' * 200000 + b']')
    assert PROBE['probe_data'](source, 100000) is None
    assert source.total == 100001


def test_missing_parser_does_not_accept_unvalidated_data(monkeypatch):
    """
    Older independent runtimes preserve failure when the new optional parser is absent.

    Args:
        monkeypatch: Pytest substitution scope restored after the test.
    Returns:
        None; assertions verify the documented contract or raise on a mismatch.
    """
    original = builtins.__import__

    def importing(name, *args, **kwargs):
        """
        Simulate only the missing streaming dependency; ordinary imports keep working.

        Args:
            name: Relative synthetic report or configuration filename.
            *args: Original protocol arguments forwarded or deliberately ignored by this fixture.
            **kwargs: Original protocol arguments forwarded or deliberately ignored by this fixture.
        Returns:
            Ordinary imported module, except the simulated missing ijson dependency.
        """
        if name == 'ijson':
            raise ImportError('synthetic absence')
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', importing)
    assert PROBE['probe_data'](Source(b'[]'), 10) is None


@pytest.mark.parametrize('backend_name', ['python', 'yajl2_c'])
def test_installed_backend_accepts_memoryview_chunks(monkeypatch, backend_name):
    """
    Exercise both parser contracts where installed, including split UTF-8/escape tokens.

    Args:
        monkeypatch: Pytest substitution scope restored after the test.
        backend_name: Requested ijson backend; unavailable backends are explicitly skipped.
    Returns:
        None; assertions verify the documented contract or raise on a mismatch.
    """
    import ijson
    try:
        backend = ijson.get_backend(backend_name)
    except ImportError:
        pytest.skip('Backend not installed: ' + backend_name)
    monkeypatch.setattr(ijson, 'basic_parse_coro', backend.basic_parse_coro)
    content = b'[' + b' ' * 65530 + '"привет\\n"'.encode() + b']'
    assert PROBE['probe_data'](Source(content), len(content)) == sha256(content).hexdigest()


@pytest.mark.parametrize('content', [
    b'{"summary":{},"sha256":{},"boardSha256":"x","journal":{"steps":[]},"journal":{}}',
    b'{"summary":{},"sha256":{},"boardSha256":"x","journal":{"steps":[],"steps":{}}}',
    b'{"summary":{},"summary":{},"sha256":{},"boardSha256":"x","journal":{"steps":[]}}',
])
def test_ambiguous_duplicate_report_keys_are_rejected(content):
    """
    An earlier array cannot certify a later replacement journal or steps value.

    Args:
        content: Exact synthetic input bytes or the source fixture payload.
    Returns:
        None; assertions verify the documented contract or raise on a mismatch.
    """
    assert PROBE['probe_data'](Source(content), len(content), allow_report=True) is None


@pytest.mark.parametrize('content', [
    b'[]',
    b'{"summary":{},"sha256":{},"boardSha256":"x","journal":{"steps":[]}}',
])
def test_bom_is_accepted_without_changing_original_byte_hash(content):
    """
    Match json.loads bytes compatibility while hashing the original BOM-inclusive input.

    Args:
        content: Exact synthetic input bytes or the source fixture payload.
    Returns:
        None; assertions verify the documented contract or raise on a mismatch.
    """
    content = b'\xef\xbb\xbf' + content
    assert PROBE['probe_data'](Source(content), len(content), allow_report=True) == sha256(content).hexdigest()
