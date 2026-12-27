"""Lexical path mapping for external reports. Never reads files or resolves links."""

import re
from urllib.parse import unquote, urlsplit

from .limits import mapping, text

_DRIVE = re.compile(r'^[A-Za-z]:/')
_ESCAPE = re.compile(r'%[a-fA-F0-9]{2}')


def _decode(uri: str) -> str:
    """
    Decode a local artifact URI once. Return an empty path for ambiguous references.

    URI schemes other than local file, network shares, traversal and control
    characters are not source paths. PVS uses |?| as a repository root marker.
    """
    if not uri or not uri.isprintable() or uri != uri.strip():
        return ''
    path = uri.replace('\\', '/')
    if path.lower().startswith('file:///|?|/'):
        path = path[8:]
    if not _DRIVE.match(path) and not path.startswith('|?|/'):
        try:
            parts = urlsplit(path)
        except ValueError:
            return ''
        if (parts.scheme not in ('', 'file') or parts.netloc or parts.query or parts.fragment
                or path.startswith('//') or (parts.scheme and not parts.path.startswith('/'))):
            return ''
        path = parts.path
    try:
        path = unquote(path, errors='strict').replace('\\', '/')
    except UnicodeError:
        return ''
    if path.startswith('/|?|/'):
        path = path[1:]
    if path.startswith('/') and _DRIVE.match(path[1:]):
        path = path[1:]
    if not path.isprintable() or _ESCAPE.search(path) or path.startswith('//') or '..' in path.split('/'):
        return ''
    if ':' in path[2:] or (':' in path and not _DRIVE.match(path)):
        return ''
    return path


def _absolute(path: str) -> bool:
    """
    Detect local POSIX and Windows absolute paths regardless of the import host.
    """
    return path.startswith('/') or bool(_DRIVE.match(path))


class SourcePaths:
    """Resolve one run's originalUriBaseIds against an explicit local source root."""

    def __init__(self, source_root: str, bases: dict):
        """
        Keep a lexical source_root and the SARIF base table, without filesystem access.
        """
        self.root = _decode(text(source_root))
        self.bases = mapping(bases)

    def resolve(self, location: dict) -> str:
        """
        Return a relative path or an empty string if location cannot be safely mapped.

        Only follow bounded, acyclic base chains. No suffix or basename matching.
        """
        path = _decode(text(location.get('uri')))
        if not path:
            return ''
        base_id = text(location.get('uriBaseId'))
        seen = set()
        while base_id:
            if base_id in seen or len(seen) >= 16 or base_id not in self.bases or _absolute(path):
                return ''
            seen.add(base_id)
            base = mapping(self.bases[base_id])
            prefix = _decode(text(base.get('uri')))
            if not prefix or len(prefix) + len(path) > 4096:
                return ''
            path = prefix.rstrip('/') + '/' + path
            base_id = text(base.get('uriBaseId'))
        if path.startswith('|?|/'):
            path = path[4:]
            if _absolute(path):
                return ''
        if _absolute(path):
            if not _absolute(self.root):
                return ''
            prefix = self.root.rstrip('/') + '/'
            head = path[:len(prefix)]
            # A Windows drive letter may change case in a file URI.
            if _DRIVE.match(prefix):
                head, prefix = head.lower(), prefix.lower()
            if head != prefix:
                return ''
            path = path[len(prefix):]
        parts = [part for part in path.split('/') if part not in ('', '.')]
        if not parts or any(':' in part or part == '|?|' for part in parts):
            return ''
        return '/'.join(parts)
