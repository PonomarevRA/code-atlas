"""Bounded, immutable position records with on-demand page verification.

The header binds the exact extent and the SHA-256 page directory at EOF.
Opening a view reads only this directory and the requested pages. As with
snapshot files, writers must replace the file, never truncate it in place.
"""

from array import array
from contextlib import contextmanager
import hashlib
import json
import mmap
import os
from pathlib import Path
import stat
from struct import Struct
import sys
from tempfile import NamedTemporaryFile


MAX_INDEX_BYTES = 256 * 1024 * 1024
_MAX_RECORD = 16 * 1024 * 1024
_PAGE = 16 * 1024
_MAGIC = b'ATLPOS3\0'
_HEADER = Struct('<8sII')
_HASH = hashlib.sha256().digest_size
_START = _HEADER.size + _HASH
_UINT = Struct('<I')


class MappedIndexError(ValueError):
    """An absent, stale or damaged derived index must fall back to the snapshot."""


class Writer:
    """Append length-prefixed UTF-8 records, then seal the file before publication."""

    def __init__(self, stream):
        self.stream = stream
        self.end = _START
        self.sealed = False
        self.encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        stream.seek(_START)

    def append(self, value):
        """Return the absolute file offset of a record, retaining JSON field order."""
        data = self.encoder.encode(value).encode('utf-8')
        offset = self.end
        self.end += _UINT.size + len(data)
        if len(data) > _MAX_RECORD or self.end > MAX_INDEX_BYTES:
            raise MappedIndexError('Position data exceeds the index budget')
        self.stream.write(_UINT.pack(len(data)))
        self.stream.write(data)
        return offset

    def addresses(self, offsets):
        """Pack references as little-endian uint32 values for constant-time reads."""
        # A generator may append rows while producing their offsets.
        data = array('I', offsets)
        offset = self.end
        self.end += len(data) * data.itemsize
        if data.itemsize != _UINT.size or self.end > MAX_INDEX_BYTES:
            raise MappedIndexError('Unsupported position address table')
        if sys.byteorder != 'little':
            data.byteswap()
        self.stream.write(data)
        return offset

    def finish(self, manifest):
        """Include checksums in the disk budget and complete the temporary file."""
        location = self.append(manifest)
        stream = self.stream
        stream.seek(_START)
        hashes = bytearray()
        for offset in range(_START, self.end, _PAGE):
            size = min(_PAGE, self.end - offset)
            block = stream.read(size)
            if len(block) != size:
                raise MappedIndexError('Incomplete position page')
            hashes.extend(hashlib.sha256(block).digest())
        if self.end + len(hashes) > MAX_INDEX_BYTES:
            raise MappedIndexError('Position checksums exceed the index budget')
        stream.seek(self.end)
        stream.write(hashes)
        header = _HEADER.pack(_MAGIC, self.end, location)
        stream.seek(0)
        stream.write(header + hashlib.sha256(header + hashes).digest())
        stream.flush()
        if os.fstat(stream.fileno()).st_size != self.end + len(hashes):
            raise MappedIndexError('Incomplete position index')
        self.sealed = True


@contextmanager
def publishing(path: Path):
    """Publish only a sealed sibling file, cleaning up failures and racing writers."""
    stream = NamedTemporaryFile(dir=path.parent, prefix='.position-', delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            writer = Writer(stream)
            yield writer
            if not writer.sealed:
                raise MappedIndexError('Unfinished position index')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class Pages:
    """Verify bytes before using offsets, lengths or payloads from the mapping."""

    def __init__(self, data):
        self.data = data
        self.checked = set()
        magic, self.end, location = _HEADER.unpack_from(data)
        count = (self.end - _START + _PAGE - 1) // _PAGE
        if magic != _MAGIC or self.end <= _START or self.end + count * _HASH != len(data):
            raise MappedIndexError('Invalid position index extent or version')
        self.hashes = data[self.end:]
        digest = hashlib.sha256(data[:_HEADER.size] + self.hashes).digest()
        if digest != data[_HEADER.size:_START]:
            raise MappedIndexError('Invalid position index directory')
        self.manifest, stop = self.record(location)
        if stop != self.end or not isinstance(self.manifest, dict):
            raise MappedIndexError('Invalid position index manifest')

    def _check(self, offset, stop):
        """Check touched pages once per request, including cross-page records."""
        if offset < _START or stop <= offset or stop > self.end:
            raise MappedIndexError('Invalid position record span')
        first = (offset - _START) // _PAGE
        last = (stop - 1 - _START) // _PAGE
        for number in range(first, last + 1):
            if number in self.checked:
                continue
            start = _START + number * _PAGE
            block = self.data[start:min(start + _PAGE, self.end)]
            expected = self.hashes[number * _HASH:(number + 1) * _HASH]
            if hashlib.sha256(block).digest() != expected:
                raise MappedIndexError('Damaged position index page')
            self.checked.add(number)

    def address(self, offset, index=0):
        """Read one checked little-endian unsigned integer at the given slot."""
        offset += index * _UINT.size
        self._check(offset, offset + _UINT.size)
        return _UINT.unpack_from(self.data, offset)[0]

    def record(self, offset):
        """Decode one checked JSON row and return the next sequential address."""
        size = self.address(offset)
        if size > _MAX_RECORD:
            raise MappedIndexError('Oversized position record')
        start = offset + _UINT.size
        stop = start + size
        self._check(start, stop)
        try:
            return json.loads(self.data[start:stop]), stop
        except (ValueError, RecursionError) as error:
            raise MappedIndexError('Invalid position record') from error


@contextmanager
def reading(path: Path):
    """Own a single descriptor and mapping. Preserve exceptions from the caller."""
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        descriptor = os.open(path, flags)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or not _START < info.st_size <= MAX_INDEX_BYTES:
                raise MappedIndexError('Unsupported position file')
            data = mmap.mmap(descriptor, info.st_size, access=mmap.ACCESS_READ)
        finally:
            os.close(descriptor)
    except (OSError, ValueError) as error:
        raise MappedIndexError('Cannot open position index') from error
    with data:
        yield Pages(data)
