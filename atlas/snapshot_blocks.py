"""Restartable deflate blocks inside an ordinary single-member gzip page."""

from bisect import bisect_right
from hashlib import sha256
from json import JSONEncoder
import os
import stat
from struct import Struct
import zlib

from .snapshot_object_store import (
    MAX_COMPRESSED_BYTES, MAX_OBJECT_BYTES, checked_object_path,
    publish_object, write_encoded_object,
)

# RFC 1952 FEXTRA subfield AT. Old readers ignore it and inflate one JSON array.
_GZIP = b'\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff'
_PREFIX = Struct('<H2sH')
_TAG = b'AT'
_VERSION = b'\x01'
_ENTRY = Struct('<III32s')  # row count, plaintext length, deflate length, compressed SHA
_FOOTER = Struct('<II')
_LIMIT = 1024
_TARGET = 512 * 1024


def _parts(rows, budget):
    """Encode each row once. Only a single, indivisible row can exceed the target."""
    encode = JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode
    limit = min(budget, _TARGET)
    part = bytearray(b'[')
    count = 0
    for row in rows:
        # A small first row says nothing about the next row's encoded width.
        raw = encode(row).encode('utf-8')
        if len(raw) + 2 > budget:
            raise ValueError('Snapshot object exceeds expanded budget')
        if count and (count == 512 or len(part) + len(raw) + 2 > limit):
            part.extend(b']')
            yield count, bytes(part)
            part = bytearray(b'[')
            count = 0
        if count:
            part.extend(b',')
        part.extend(raw)
        count += 1
    if count:
        part.extend(b']')
        yield count, bytes(part)


def _segments(parts):
    """Produce the exact canonical array without joining all its text in memory."""
    for index, (_, raw) in enumerate(parts):
        left = b'[' if index == 0 else b''
        right = b']' if index == len(parts) - 1 else b','
        yield b''.join((left, memoryview(raw)[1:-1], right))


def _signature(reference, records, trailer):
    """Bind the optional directory to the canonical object and gzip checksum."""
    return sha256(_VERSION + bytes.fromhex(reference['hash']) + records + trailer).digest()


def _emit(target, parts, reference):
    """Stream one member and backfill its small index before atomic publication."""
    payload_size = 1 + 32 + _ENTRY.size * len(parts)
    target.seek(len(_GZIP) + _PREFIX.size + payload_size)
    compressor = zlib.compressobj(6, wbits=-15)
    checksum = 0
    records = bytearray()
    for index, raw in enumerate(_segments(parts)):
        # FULL_FLUSH forgets the preceding dictionary at a byte boundary.
        mode = zlib.Z_FINISH if index + 1 == len(parts) else zlib.Z_FULL_FLUSH
        encoded = compressor.compress(raw) + compressor.flush(mode)
        target.write(encoded)
        checksum = zlib.crc32(raw, checksum)
        records.extend(_ENTRY.pack(parts[index][0], len(raw), len(encoded), sha256(encoded).digest()))
    trailer = _FOOTER.pack(checksum, reference['bytes'])
    target.write(trailer)
    target.seek(0)
    target.write(_GZIP + _PREFIX.pack(payload_size + 4, _TAG, payload_size))
    target.write(_VERSION + _signature(reference, records, trailer) + records)


def publish_group(root, parts, verified):
    """Publish one group. Hash first so unchanged objects bypass compression and I/O."""
    count = sum(n for n, _ in parts)
    if len(parts) == 1:
        ref = write_encoded_object(root, parts[0][1], verified=verified)
    else:
        digest = sha256()
        size = 0
        for raw in _segments(parts):
            digest.update(raw)
            size += len(raw)
        ref = {'hash': digest.hexdigest(), 'bytes': size}

        def matches(previous):
            """Compare a race winner without expanding a second complete page."""
            position = 0
            for segment in _segments(parts):
                if not previous.startswith(segment, position):
                    return False
                position += len(segment)
            return position == len(previous)

        publish_object(root, ref, lambda target: _emit(target, parts, ref), matches, verified)
    return {**ref, 'count': count}


def page_groups(rows, budget):
    """Yield one bounded page of UTF-8 fragments, retaining at most one extra block."""
    parts = []
    size = 0
    for count, raw in _parts(rows, budget):
        if parts and (size + len(raw) - 1 > budget or len(parts) == _LIMIT):
            yield parts
            parts = []
            size = 0
        size += len(raw) - bool(parts)
        parts.append((count, raw))
    if parts:
        yield parts


def _directory(source, reference, count):
    """Validate bounds, checksum and total coverage before using any restart offset."""
    info = os.fstat(source.fileno())
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_COMPRESSED_BYTES:
        raise ValueError('Invalid snapshot page file')
    prefix = source.read(len(_GZIP) + _PREFIX.size)
    if not prefix.startswith(_GZIP) or len(prefix) != len(_GZIP) + _PREFIX.size:
        return None
    extra, tag, length = _PREFIX.unpack_from(prefix, len(_GZIP))
    if (tag != _TAG or extra != length + 4 or length < 33 + 2 * _ENTRY.size
            or (length - 33) % _ENTRY.size or length > 33 + _LIMIT * _ENTRY.size):
        return None
    data = source.read(length)
    if len(data) != length or data[:1] != _VERSION:
        return None
    offset = source.tell()
    if info.st_size <= offset + _FOOTER.size:
        return None
    source.seek(-_FOOTER.size, os.SEEK_END)
    trailer = source.read(_FOOTER.size)
    records = data[33:]
    if (len(trailer) != _FOOTER.size or _FOOTER.unpack(trailer)[1] != reference['bytes']
            or _signature(reference, records, trailer) != data[1:33]):
        return None
    table = []
    row = expanded = 0
    for rows, size, compressed, digest in _ENTRY.iter_unpack(records):
        if not (0 < rows <= count and 0 < size <= MAX_OBJECT_BYTES and compressed > 0):
            return None
        table.append((row, rows, offset, compressed, size, digest))
        row += rows
        offset += compressed
        expanded += size
    if row != count or expanded != reference['bytes'] or offset + _FOOTER.size != info.st_size:
        return None
    return table


def _inflate(source, entry, last):
    """Read one selected range with a hard output ceiling and verify its original bytes."""
    row, _, offset, length, size, digest = entry
    source.seek(offset)
    compressed = source.read(length)
    if len(compressed) != length or sha256(compressed).digest() != digest:
        raise ValueError('Snapshot block integrity check failed')
    decoder = zlib.decompressobj(-15)
    try:
        raw = decoder.decompress(compressed, size + 1)
    except zlib.error as exc:
        raise ValueError('Invalid compressed snapshot block') from exc
    if len(raw) != size or decoder.eof != last or decoder.unused_data or decoder.unconsumed_tail:
        raise ValueError('Snapshot block integrity check failed')
    if not last:
        if not raw.endswith(b','):
            raise ValueError('Invalid snapshot block boundary')
        raw = raw[:-1] + b']'
    return raw if row == 0 else b'[' + raw


def select_blocks(root, reference, count, indices, index):
    """Read sparse rows under a topology stamp covering *every* file revision.

    Only the owner of a verified, revision-pinned topology may opt in. Its
    before/after stamp rejects concurrent changes, including skipped blocks.
    An old or unrecognized directory falls back to the full SHA-checked reader.
    """
    path = checked_object_path(root, reference['hash'])
    with path.open('rb') as source:
        table = _directory(source, reference, count)
        if table is None:
            return None
        starts = [entry[0] for entry in table]
        requests = {}
        for position, row in enumerate(indices):
            if not 0 <= row < count:
                raise ValueError('Invalid snapshot row')
            block = bisect_right(starts, row) - 1
            requests.setdefault(block, []).append((position, row - starts[block]))
        selected = [None] * len(indices)
        for block, slots in requests.items():
            entry = table[block]
            _, rows, _, _, _, digest = entry
            wanted = [row for _, row in slots]
            raw = _inflate(source, entry, block == len(table) - 1)
            values = index.decode(raw, (digest, rows), rows, wanted)
            for (position, _), value in zip(slots, values):
                selected[position] = value
        return selected
