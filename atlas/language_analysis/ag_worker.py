"""Read bounded captures in a read-only ag-container. No checkout or output directory."""

from hashlib import sha256
import json
import os
from pathlib import Path
import struct
import sys

HEADER = struct.Struct('!II')
SIZE = struct.Struct('!I')
MAX_REPLY = 4 << 20
READY = b'ATLAS-PREVIEW-1\n'
SOURCES = (
    '__init__', 'source_viewer', 'syntax_traversal', 'interface_source', 'member_languages',
    'member_schema', 'documentation_ownership', 'member_declarations', 'mcp_response_budget',
    'language_analysis/__init__', 'language_analysis/runtime', 'language_analysis/ag_worker',
    'language_analysis/python', 'language_analysis/python_pytest', 'language_analysis/javascript',
    'language_analysis/javascript_checks', 'language_analysis/java_go',
)


def revision(root):
    """Identify the installed parser sources without importing any checkout code."""
    digest = sha256()
    for name in SOURCES:
        digest.update(sha256((root / (name + '.py')).read_bytes()).digest())
    return digest.hexdigest()


def serve(incoming, outgoing):
    """Process one file at a time. Echo its digest so stale replies cannot be indexed."""
    from .runtime import _run
    outgoing.write(READY)
    outgoing.flush()
    while header := incoming.read(HEADER.size):
        name_size, length = HEADER.unpack(header)
        if not 0 < name_size <= 16384 or length > 1 << 20:
            raise ValueError('Invalid preview request')
        path = incoming.read(name_size).decode('utf-8')
        content = incoming.read(length)
        if len(content) != length:
            raise EOFError('Incomplete preview input')
        facts = _run(path, content, None)
        result = [path, sha256(content).hexdigest(), facts]
        data = json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode()
        if len(data) > MAX_REPLY:
            data = b''
        outgoing.write(SIZE.pack(len(data)))
        outgoing.write(data)
        outgoing.flush()


def main():
    """Require the dedicated root, unprivileged user and network denial before accepting bytes."""
    import socket
    if os.getuid() != 1000 or os.getgid() != 1000 or not Path('/app/atlas').is_dir():
        raise SystemExit(1)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM):
            raise SystemExit(1)
    except PermissionError:
        pass
    serve(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == '__main__':
    main()
