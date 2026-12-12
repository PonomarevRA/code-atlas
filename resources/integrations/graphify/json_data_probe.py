"""Validate deferred JSON artifacts as events without retaining their document tree."""
from hashlib import sha256

BUFFER_BYTES = 65536
MAX_DEPTH = 64
MAX_DECODED_TOKEN_CHARS = 1048576
REPORT_KEYS = frozenset({'summary', 'sha256', 'boardSha256', 'journal'})


class _Shape:
    """Keep only root field kinds and the journal steps kind while consuming all events."""

    def __init__(self):
        """
        Create constant-size state without retaining source values or journal steps.

        Returns:
            None; initializes only the shape counters and recognized field kinds.
        """
        self.depth = 0
        self.root_kind = None
        self.root_key = None
        self.journal_key = None
        self.keys = set()
        self.kinds = {}
        self.steps = False
        self.steps_seen = False

    def send(self, item):
        """
        Validate one parser event and remember only the recognized envelope's kinds.

        Args:
            item: Pair of ijson event name and decoded value; values are not retained.
        Returns:
            None; updates bounded shape state or raises ValueError on an invalid shape
            or depth/decoded-token budget. Token validation follows parser allocation.
        """
        event, value = item
        if isinstance(value, str) and len(value) > MAX_DECODED_TOKEN_CHARS:
            raise ValueError('JSON token exceeds probe budget')
        if event == 'map_key':
            if self.depth == 1:
                if value not in REPORT_KEYS or value in self.keys:
                    raise ValueError('Unknown artifact shape')
                self.root_key = value
                self.keys.add(value)
                if len(self.keys) > len(REPORT_KEYS):
                    raise ValueError('Unknown artifact shape')
            elif self.depth == 2 and self.root_key == 'journal':
                self.journal_key = value if value == 'steps' else None
                if value == 'steps':
                    if self.steps_seen:
                        raise ValueError('Duplicate journal steps')
                    self.steps_seen = True
            return
        if event in {'end_map', 'end_array'}:
            self.depth -= 1
            return
        if self.depth == 0:
            self.root_kind = event
        if self.depth == 1 and self.root_key in REPORT_KEYS:
            self.kinds[self.root_key] = event
        if self.depth == 2 and self.root_key == 'journal' and self.journal_key == 'steps':
            self.steps = event == 'start_array'
        if event in {'start_map', 'start_array'}:
            self.depth += 1
            if self.depth > MAX_DEPTH:
                raise ValueError('JSON depth exceeds probe budget')

    def recognized(self, allow_report):
        """
        Accept root arrays or the explicit journal report, never arbitrary objects.

        Args:
            allow_report: Whether this generated path permits the explicit report envelope.
        Returns:
            Boolean indicating an accepted shape after full JSON syntax validation.
        """
        if self.root_kind == 'start_array':
            return True
        return (allow_report and self.root_kind == 'start_map' and self.keys == REPORT_KEYS
                and all(self.kinds.get(key) == 'start_map' for key in ('summary', 'sha256', 'journal'))
                and self.kinds.get('boardSha256') == 'string' and self.steps)


def probe_data(path, max_bytes, *, allow_report=False):
    """
    Return the validated data hash or None on invalid, unknown or oversized input.

    One reusable 64 KiB buffer bounds input staging. The synchronous event sink
    retains no source values or JSON containers. The caller's byte cap bounds
    parser staging; the 1 MiB decoded-string check runs after token allocation.
    Older independent runtimes without ijson keep an explicit failure instead
    of accepting an unvalidated artifact.

    Args:
        path: Read-only source exposing open('rb') and a stream with readinto.
        max_bytes: Maximum admitted source bytes; at most one extra byte is read.
        allow_report: Permit the explicit journal envelope as well as root arrays.
    Returns:
        Original-byte SHA-256 hex string for validated data, otherwise None.
        An initial UTF-8 BOM is parsed compatibly while remaining part of the hash.
    """
    try:
        import ijson
    except ImportError:
        return None
    parser = None
    try:
        shape = _Shape()
        parser = ijson.basic_parse_coro(shape, use_float=False)
        content_hash = sha256()
        buffer = bytearray(BUFFER_BYTES)
        view = memoryview(buffer)
        total = 0
        first = True
        with path.open('rb') as stream:
            while True:
                count = stream.readinto(view[:min(BUFFER_BYTES, max_bytes - total + 1)])
                if not count:
                    break
                total += count
                if total > max_bytes:
                    return None
                block = view[:count]
                content_hash.update(block)
                if first and block[:3] == b'\xef\xbb\xbf':
                    parser.send(block[3:])
                else:
                    parser.send(block)
                first = False
        parser.close()
        parser = None
        if shape.recognized(allow_report):
            return content_hash.hexdigest()
    except (OSError, ValueError, UnicodeError, RecursionError, ijson.JSONError):
        return None
    finally:
        if parser is not None:
            try:
                parser.close()
            except Exception:
                pass
    return None
