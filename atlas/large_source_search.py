"""Secure block-backed input for large declaration previews; never a source viewer."""
from contextlib import contextmanager
import codecs
import errno
from hashlib import sha256
import os
import stat
from tempfile import TemporaryFile
from threading import BoundedSemaphore
from .source_viewer import SourceError

MAX_LARGE_SOURCE_BYTES = 16 * 1024 * 1024
BLOCK_BYTES = 65536
MAX_SLICE_BYTES = 8192
SLOTS = BoundedSemaphore(2)
MAX_DECLARATION_VISITS = 256


def _find(root, types, source, recursive=False):
    """
    Find a bounded syntax child without materializing a wide named_children list.

    Args:
        root: Subtree to inspect, or None when an optional declarator is absent.
        types: Accepted syntax kinds in source order.
        source: Disk-backed adapter whose truncation flag reports exhausted helper visits.
        recursive: Descend into declarators; otherwise inspect direct children only.
    Returns:
        First matching node, or None with explicit partial coverage on visit exhaustion.
    """
    if root is None:
        return None
    cursor = root.walk()
    if not cursor.goto_first_child():
        return None
    for _ in range(MAX_DECLARATION_VISITS):
        node = cursor.node
        if node.type in types:
            return node
        if recursive and cursor.goto_first_child():
            continue
        while not cursor.goto_next_sibling():
            if not recursive or not cursor.goto_parent() or cursor.node == root:
                return None
    source.truncated = True
    return None


def declaration_parts(node, source, callable_value=False):
    """
    Extract large-input names and parameters without unbounded shared AST helper walks.

    Args:
        node: Type, method or JavaScript/TypeScript variable syntax node.
        source: Disk-backed source whose slices and helper visits are bounded.
        callable_value: Resolve a function-valued variable through at most twelve wrappers.
    Returns:
        Name and parameter text, or empty values for an unrecognized callable binding.
    """
    def text(part):
        """
        Read an optional node through the adapter's existing bounded slice contract.

        Args:
            part: Syntax node to slice, or None for an absent optional expression.
        Returns:
            Bounded decoded UTF-8 text, or an empty string when the node is absent.
        """
        return source[part.start_byte:part.end_byte].decode('utf-8') if part is not None else ''

    name = node.child_by_field_name('name') or node.child_by_field_name('property')
    if name is not None and name.type == 'pattern':
        name = name.child_by_field_name('bound_identifier')
    if name is None:
        declarator = node.child_by_field_name('declarator')
        if declarator is not None:
            name = declarator if declarator.type in {'identifier', 'field_identifier'} else _find(
                declarator, {'identifier', 'field_identifier'}, source, recursive=True)
        else:
            name = _find(node, {'simple_identifier', 'identifier', 'variable_name'}, source)
    label = 'constructor' if node.type == 'secondary_constructor' else text(name).lstrip('$')
    target = node
    if callable_value:
        target = node.child_by_field_name('value')
        wrappers = {'parenthesized_expression', 'as_expression', 'satisfies_expression', 'type_assertion', 'non_null_expression'}
        callables = {'arrow_function', 'function_expression', 'generator_function'}
        for _ in range(12):
            if target is None or target.type not in wrappers:
                break
            target = target.child_by_field_name('expression') or _find(target, wrappers | callables, source)
        if target is None or target.type not in callables:
            return '', ''
    parameters = target.child_by_field_name('parameters')
    if parameters is None:
        parameters = _find(target, {'function_value_parameters', 'formal_parameters', 'parameter_list', 'parameters'}, source)
    declarator = target.child_by_field_name('declarator')
    if parameters is None and declarator is not None:
        parameters = declarator.child_by_field_name('parameters')
    if parameters is None and callable_value:
        parameters = target.child_by_field_name('parameter')
    return label, text(parameters)


def _stamp(info):
    """
    Capture descriptor identity and ordinary edit/replacement timestamps.

    Args:
        info: fstat result from the actual opened file.
    Returns:
        Comparable identity tuple, not proof against an adversarial filesystem.
    """
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _open(root, relative):
    """
    Open a regular POSIX file through nofollow directory descriptors.

    Args:
        root: Already resolved checkout root admitted by file-search path validation.
        relative: Exact non-symlink relative path admitted by that same validation.
    Yields:
        File object pinned to the checked regular file.
    Raises:
        SourceError: Unsafe path, unavailable input, nonregular file or input over 16 MiB.
    """
    directory = file_fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(root, flags)
        for part in relative.parts[:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        file_fd = os.open(relative.parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            raise SourceError('Declaration search requires a regular file.', 415)
        if info.st_size > MAX_LARGE_SOURCE_BYTES:
            raise SourceError('Large declaration input exceeds 16 MiB.', 413)
        stream = os.fdopen(file_fd, 'rb')
        file_fd = None
        with stream:
            yield stream
    except OSError as error:
        raise SourceError('Source is unavailable or its path changed.', 403 if error.errno in {errno.ELOOP, errno.ENOTDIR} else 404) from error
    finally:
        if file_fd is not None:
            os.close(file_fd)
        if directory is not None:
            os.close(directory)


class DiskSource:
    """Expose bounded source slices and Tree-sitter's random-access block callback."""

    def __init__(self, stream):
        """
        Bind one owned normalized temporary stream.

        Args:
            stream: Seekable temporary binary file, closed by its context owner.
        """
        self.stream, self.truncated = stream, False

    def read(self, offset, point):
        """
        Supply a block at the parser's requested normalized byte offset.

        Args:
            offset: Absolute normalized UTF-8 byte position requested by Tree-sitter.
            point: Parser coordinates; byte offsets remain authoritative for seeking.
        Returns:
            At most 64 KiB, or empty bytes at EOF.
        """
        self.stream.seek(offset)
        return self.stream.read(BLOCK_BYTES)

    def __getitem__(self, span):
        """
        Materialize only a bounded declaration-name or parameter slice.

        Args:
            span: Half-open byte slice supplied by existing declaration helpers.
        Returns:
            UTF-8 bytes; oversized slices are clipped and mark coverage partial.
        """
        count = span.stop - span.start
        self.truncated |= count > MAX_SLICE_BYTES
        self.stream.seek(span.start)
        data = self.stream.read(min(count, MAX_SLICE_BYTES))
        if count > MAX_SLICE_BYTES:
            data = data.decode('utf-8', errors='ignore').encode('utf-8')
        return data


def _copy(stream, target):
    """
    Normalize UTF-8 and line endings incrementally while hashing original bytes.

    Args:
        stream: Securely opened source stream pinned to a regular file.
        target: Owned temporary output for normalized UTF-8, or None for verification.
    Returns:
        Exact raw-byte SHA256 with no complete source string retained.
    Raises:
        SourceError: Binary/invalid UTF-8 input or a file growing beyond the budget.
    """
    decoder = codecs.getincrementaldecoder('utf-8-sig')('strict')
    checksum, total, carry = sha256(), 0, ''
    buffer = bytearray(BLOCK_BYTES)
    view = memoryview(buffer)
    while True:
        count = stream.readinto(buffer)
        if not count:
            break
        total += count
        if total > MAX_LARGE_SOURCE_BYTES:
            raise SourceError('Large declaration input exceeds 16 MiB.', 413)
        block = view[:count]
        checksum.update(block)
        if target is not None:
            if 0 in block:
                raise SourceError('Source must be UTF-8 text.', 415)
            text = carry + decoder.decode(block)
            carry = '\r' if text.endswith('\r') else ''
            if carry:
                text = text[:-1]
            target.write(text.replace('\r\n', '\n').replace('\r', '\n').encode('utf-8'))
    if target is not None:
        text = carry + decoder.decode(b'', final=True)
        target.write(text.replace('\r\n', '\n').replace('\r', '\n').encode('utf-8'))
    return checksum.hexdigest()


@contextmanager
def large_source(root, relative):
    """
    Admit at most two full-context previews with raw-source identity fences.

    Args:
        root: Validated canonical checkout root.
        relative: Validated exact repository-relative file path.
    Yields:
        DiskSource adapter and raw-byte SHA256; results require normal context exit.
    Raises:
        SourceError: Busy (503), source change (409), invalid source or input budget.
    """
    if not SLOTS.acquire(blocking=False):
        raise SourceError('Large source preview is busy. Retry shortly.', 503)
    try:
        with TemporaryFile('w+b') as normalized:
            if os.name == 'nt':
                from .windows_source import read_windows_file
                original = read_windows_file(root, relative, MAX_LARGE_SOURCE_BYTES)
                # Windows preserves its existing HANDLE/final-path guards; its bounded
                # buffer is explicit rather than pretending to be streaming input.
                import io
                digest = _copy(io.BytesIO(original), normalized)
                source = DiskSource(normalized)
                source.mode = 'bounded-windows-buffer'
                yield source, digest
                if sha256(read_windows_file(root, relative, MAX_LARGE_SOURCE_BYTES)).hexdigest() != digest:
                    raise SourceError('Source changed during file search. Retry.', 409)
            else:
                with _open(root, relative) as incoming:
                    before = _stamp(os.fstat(incoming.fileno()))
                    digest = _copy(incoming, normalized)
                    source = DiskSource(normalized)
                    source.mode = 'block-backed-temporary-file'
                    yield source, digest
                    if _stamp(os.fstat(incoming.fileno())) != before:
                        raise SourceError('Source changed during file search. Retry.', 409)
                    try:
                        with _open(root, relative) as verified:
                            same = _stamp(os.fstat(verified.fileno())) == before and _copy(verified, None) == digest
                            same &= _stamp(os.fstat(verified.fileno())) == before
                    except SourceError as error:
                        raise SourceError('Source changed during file search. Retry.', 409) from error
                    if not same:
                        raise SourceError('Source changed during file search. Retry.', 409)
    except UnicodeDecodeError as error:
        raise SourceError('Source must be UTF-8 text.', 415) from error
    finally:
        SLOTS.release()
