"""Read bounded public GitHub blobs; never execute project code or follow redirects."""
from dataclasses import dataclass
import hashlib
from pathlib import PurePosixPath, Path
import re
import subprocess
import urllib.request


@dataclass(frozen=True)
class Limits:
    """Byte limits apply before decoding and cumulatively, including failed input."""
    file_bytes: int = 262144
    repository_bytes: int = 2097152
    total_bytes: int = 16777216
    timeout_seconds: int = 20
    max_files: int = 2000

    def __post_init__(self):
        """Reject invalid budgets before a read can become unbounded."""
        for value in (self.file_bytes, self.repository_bytes, self.total_bytes, self.timeout_seconds, self.max_files):
            if type(value) is not int or value <= 0:
                raise SourceError('invalid-limit')
        if self.file_bytes > 16 * 1024 * 1024 or self.max_files > 10000:
            raise SourceError('pilot-limit-too-large')


class SourceError(ValueError):
    """A source is unavailable, oversized or lacks required public provenance."""


def validate_source(source):
    """Require a pinned GitHub identity and explicit supported source-license evidence."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*', source.get('repo', '')):
        raise SourceError('invalid-repository')
    if not re.fullmatch(r'[0-9a-f]{40}', source.get('commit', '')):
        raise SourceError('unpinned-commit')
    if source.get('license') not in {'MIT', 'Apache-2.0', 'BSD-3-Clause', 'BSD-2-Clause', 'ISC'}:
        raise SourceError('unsupported-license')
    if not isinstance(source.get('family'), str) or not source['family'].strip() or len(source['family']) > 200:
        raise SourceError('family-required')
    for key in ('license_path',):
        safe_path(source.get(key, ''))
    paths = source.get('paths')
    if not isinstance(paths, list) or not paths:
        raise SourceError('source-paths-required')
    for path in paths:
        safe_path(path)


def safe_path(value):
    """Reject URL delimiters, traversal and Git revision syntax in a relative blob path."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise SourceError('invalid-path')
    path = PurePosixPath(value)
    if path.is_absolute() or '..' in path.parts or str(path) != value or re.search(r'[\\\x00-\x20:?#%]', value):
        raise SourceError('unsafe-path')
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Fail closed rather than forwarding a source request to another host."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _git(checkout, *args):
    """Read Git object metadata without optional locks or fsmonitor helpers."""
    return ['git', '--no-optional-locks', '-c', 'core.fsmonitor=false', '-C', str(checkout), *args]


def read_blob(source, path, limits, local_checkout=None):
    """Return at most file_bytes bytes from an immutable public blob; UTF-8 checked later."""
    safe_path(path)
    if local_checkout is not None:
        origin = subprocess.check_output(_git(local_checkout, 'remote', 'get-url', 'origin'), text=True).strip()
        allowed = {f"https://github.com/{source['repo']}", f"https://github.com/{source['repo']}.git"}
        if origin not in allowed:
            raise SourceError('local-origin-mismatch')
        spec = source['commit'] + ':' + path
        size = int(subprocess.check_output(_git(local_checkout, 'cat-file', '-s', spec), stderr=subprocess.DEVNULL))
        if size > limits.file_bytes:
            raise SourceError('file-byte-limit')
        return subprocess.check_output(_git(local_checkout, 'cat-file', 'blob', spec), timeout=limits.timeout_seconds)
    url = f"https://raw.githubusercontent.com/{source['repo']}/{source['commit']}/{path}"
    opener = urllib.request.build_opener(_NoRedirect())
    request = urllib.request.Request(url, headers={'User-Agent': 'Code-Atlas-integration-pilot/1'})
    with opener.open(request, timeout=limits.timeout_seconds) as response:
        if response.geturl() != url:
            raise SourceError('redirect-rejected')
        parts, size = [], 0
        while True:
            block = response.read(min(32768, limits.file_bytes + 1 - size))
            if not block:
                break
            parts.append(block)
            size += len(block)
            if size > limits.file_bytes:
                raise SourceError('file-byte-limit')
        return b''.join(parts)


def verify_license(source, content):
    """Check a declared license's characteristic text and retain its exact evidence hash."""
    text = content.decode('utf-8').lower()
    signatures = {'MIT': ('permission is hereby granted',), 'Apache-2.0': ('apache license', 'version 2.0'),
                  'BSD-3-Clause': ('redistribution and use', 'neither the name'),
                  'BSD-2-Clause': ('redistribution and use',), 'ISC': ('permission to use, copy, modify',)}
    if not all(marker in text for marker in signatures[source['license']]):
        raise SourceError('license-evidence-mismatch')
    return hashlib.sha256(content).hexdigest()
