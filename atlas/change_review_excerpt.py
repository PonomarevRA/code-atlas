"""Save one redacted source line per captured architecture relation."""

from hashlib import sha256
from pathlib import PurePosixPath
import re

from .source_viewer import SourceError, _read_regular_file


_MAX_FILES = 16
_MAX_BYTES_PER_FILE = 128 * 1024
_MAX_LINE_LENGTH = 320
# Allowlisted syntax keeps arbitrary identifiers, comments, and configuration out of reviews.
_CLIENT = r'(?:requests|httpx|axios|HttpClient|client|httpClient|_httpClient|producer|_producer|channel|_channel)'
_METHOD = (
    r'(?:get|post|put|delete|patch|head|request|fetch|send|execute|query|publish|produce|'
    r'GetAsync|PostAsync|PutAsync|DeleteAsync|SendAsync|ExecuteAsync|QueryAsync|'
    r'PublishAsync|ProduceAsync|BasicPublish|BasicPublishAsync)'
)
_CALL_LINE = re.compile(
    r'(?P<call>(?:return +)?(?:await +)?(?:' + _CLIENT + r'\.)?' + _METHOD + r'\()'
    r'(?P<arguments>.*)\)(?P<suffix>;?)\Z'
)


def _redacted_call(line):
    """Retain recognizable call syntax and omit all arbitrary argument text."""
    line = line.strip()
    if not line or len(line) > _MAX_LINE_LENGTH or not line.isprintable():
        return None
    match = _CALL_LINE.fullmatch(line)
    if match is None:
        return None
    arguments = match['arguments']
    return {'text': match['call'] + ('…' if arguments else '') + ')' + match['suffix'],
            'redacted': bool(arguments)}


def _source_lines(root, proof):
    """Return normalized lines only when the original bytes match the pinned digest."""
    try:
        payload = _read_regular_file(root, PurePosixPath(proof['file']), _MAX_BYTES_PER_FILE)
        if sha256(payload).hexdigest() != proof['sourceHash']:
            return 'unavailable', None
        lines = re.split(r'\r\n|\n|\r', payload.decode('utf-8-sig'))
    except (SourceError, UnicodeDecodeError):
        return 'unavailable', None
    return 'verified', lines


def capture_excerpts(root, edges):
    """Attach excerpts to selected verified references within a per-side read budget."""
    files = {}
    for edge in edges:
        for proof in edge['evidence']:
            if not proof['verified'] or not proof['line']:
                continue
            address = proof['file'], proof['sourceHash']
            if address not in files and len(files) < _MAX_FILES:
                files[address] = _source_lines(root, proof)
            status, lines = files.get(address, ('limited', None))
            if status == 'verified':
                index = proof['line'] - 1
                excerpt = _redacted_call(lines[index]) if index < len(lines) else None
                if excerpt:
                    proof['excerpt'] = excerpt
                    break
                status = 'omitted'
            proof['excerptStatus'] = status
