"""Index canonical snapshot rows after integrity checks, without retaining decoded pages."""

from array import array
from collections import OrderedDict
import ctypes
from functools import lru_cache
import json
import os

from .native_graph import load_library
from .snapshot_object_store import read_object_content


@lru_cache(maxsize=1)
def _kernel(library):
    """Bind only the versioned operation. An older shared library can still serve grouping."""
    try:
        locate = library.atlas_page_offsets_v1
    except AttributeError:
        return None
    locate.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_uint32), ctypes.c_size_t]
    locate.restype = ctypes.c_int
    return locate


def _index(raw: bytes, count: int):
    """Verify every object before using byte slices. Return None for a noncompact layout."""
    if not raw.startswith(b'[{') or not raw.endswith(b'}]'):
        return None
    # The native scanner validates JSON syntax. Validate non-ASCII strings even
    # in unselected rows, before the cache can trust any structural offsets.
    ascii_only = raw.isascii()
    text = None if ascii_only else raw.decode('utf-8')
    starts = array('I', [0]) * (count + 1)
    if starts.itemsize == 4 and os.environ.get('ATLAS_NATIVE_PAGES') != '0':
        locate = _kernel(load_library())
        if locate is not None:
            output = (ctypes.c_uint32 * len(starts)).from_buffer(starts)
            if locate(raw, len(raw), output, len(starts)) == 0:
                return starts
            return None

    # Python's decoder reports character offsets. Only encode the current row
    # for Unicode pages, so offsets after a multibyte value stay byte-exact.
    if text is None:
        text = raw.decode('ascii')
    decoder = json.JSONDecoder()
    start = byte = 1
    for row in range(count):
        if start >= len(text) or text[start] != '{':
            return None
        starts[row] = byte
        _, end = decoder.raw_decode(text, start)
        if end >= len(text) or text[end] != (']' if row + 1 == count else ','):
            return None
        byte = end + 1 if ascii_only else byte + len(text[start:end].encode('utf-8')) + 1
        start = end + 1
    if byte != len(raw):
        return None
    starts[count] = byte
    return starts


def _decode_page(raw, count):
    """Apply the canonical reader's validation to legacy or unsupported layouts."""
    batch = json.loads(raw)
    if not isinstance(batch, list) or len(batch) != count or any(not isinstance(row, dict) for row in batch):
        raise ValueError('Invalid snapshot page contents')
    return batch


class RowIndex:
    """Bound the offset cache per active PageDirectory, released with its revision."""

    def __init__(self, budget=2 * 1024 * 1024):
        """Limit both packed offset bytes and overhead from many short pages."""
        self.budget = budget
        self.tables = OrderedDict()
        self.size = 0

    def _remember(self, key, table):
        """Evict least recently used arrays. No source content survives this request."""
        size = len(table) * table.itemsize
        if size > self.budget:
            return
        while self.size + size > self.budget or len(self.tables) >= 512:
            _, old = self.tables.popitem(last=False)
            self.size -= len(old) * old.itemsize
        self.tables[key] = table
        self.size += size

    def select(self, root, ref, count, indices):
        """Read, verify and decode only the requested rows, preserving order and multiplicity."""
        raw = read_object_content(root, ref)
        return self.decode(raw, (ref['hash'], count), count, indices)

    def decode(self, raw, key, count, indices):
        """Share the bounded offset cache between verified pages and restart blocks."""
        table = self.tables.get(key)
        if table is None:
            table = _index(raw, count)
            if table is None:
                batch = _decode_page(raw, count)
                return [batch[i] for i in indices]
            self._remember(key, table)
        else:
            self.tables.move_to_end(key)
        return [json.loads(raw[table[i]:table[i + 1] - 1]) for i in indices]
