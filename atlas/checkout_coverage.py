"""Separate file-level extraction evidence from current working-tree freshness."""

from hashlib import sha256
from pathlib import Path
import re

from .analysis_diagnostics import consistent_file_counts, file_coordinate, safe_file_path, valid_issue_code
from .source_viewer import MAX_SOURCE_BYTES, SourceError, _read_regular_file


MAX_FILES = 8
MAX_BYTES = 2 * MAX_SOURCE_BYTES


def _issues(diagnostics):
    """Index bounded worker reports. Missing coordinates cannot clear unrelated files."""
    issues = {}
    incomplete = bool(diagnostics.get('truncated')) or not consistent_file_counts(diagnostics)
    rows = diagnostics.get('issues') or []
    if not isinstance(rows, list):
        return issues, True
    for row in rows[:256]:
        if isinstance(row, dict) and safe_file_path(row.get('path')):
            issues[row['path']] = row.get('code')
    if not incomplete and len(issues) != diagnostics['failedFileCount'] + diagnostics['excludedDataCount']:
        incomplete = True
    relations = diagnostics.get('relationCoverage') or {}
    rows = relations.get('issues') or []
    if not isinstance(rows, list):
        return issues, True
    if relations.get('truncated') or len(rows) > 8 or relations.get('affectedFileCount', len(rows)) != len(rows):
        incomplete = True
    for row in rows[:8]:
        if not isinstance(row, dict) or row.get('fileTruncated') or not safe_file_path(row.get('file')):
            incomplete = True
            continue
        issues.setdefault(row['file'], row.get('code'))
    return issues, incomplete


def _check_file(root, path, expected, remaining):
    """Compare raw file bytes to a full captured digest through the no-follow source reader."""
    if not isinstance(expected, str) or not re.fullmatch('[0-9a-fA-F]{64}', expected):
        return 'unknown', 'missing-hash', 0
    if not remaining:
        return 'unknown', 'byte-limit', 0
    try:
        data = _read_regular_file(root, Path(path), min(MAX_SOURCE_BYTES, remaining))
    except SourceError as exc:
        reason = 'byte-limit' if exc.status == 413 else 'unavailable'
        return 'unknown', reason, 0
    matched = sha256(data).hexdigest() == expected.lower()
    return 'match' if matched else 'changed', None, len(data)


def local_coverage(root, metadata, files):
    """
    Check unique result files only, stopping at eight files or 2 MiB of source.

    The caller supplies a pinned snapshot's metadata and its trusted checkout
    root. A match establishes file identity only. An empty result says nothing
    about coverage, and freshness never carries over from a cached search page.
    """
    hashes = metadata.get('sourceFileHashes') or {}
    issues, incomplete = _issues(metadata.get('analysisDiagnostics') or {})
    seen, rows = set(), []
    truncated = False
    used = 0
    for path in files:
        if not safe_file_path(path):
            truncated = True
            continue
        if path in seen:
            continue
        if len(rows) >= MAX_FILES:
            truncated = True
            break
        seen.add(path)
        freshness, reason, size = _check_file(root, path, hashes.get(path), MAX_BYTES - used)
        used += size
        row = {**file_coordinate(path), 'freshness': freshness}
        if reason:
            row['reason'] = reason
            truncated |= reason == 'byte-limit'
        if path in issues or freshness == 'changed':
            row['status'] = 'partial'
            code = issues.get(path)
            if valid_issue_code(code):
                row['code'] = code
        elif incomplete or freshness == 'unknown':
            row['status'] = 'unknown'
        else:
            row['status'] = 'covered'
        rows.append(row)
    statuses = {row['status'] for row in rows}
    checks = {row['freshness'] for row in rows}
    status = 'covered' if not truncated and statuses == {'covered'} else 'unknown'
    freshness = 'match' if not truncated and checks == {'match'} else 'unknown'
    return {'scope': 'returned-files-only', 'files': rows, 'truncated': truncated,
            'status': 'partial' if 'partial' in statuses else status,
            'freshness': 'changed' if 'changed' in checks else freshness, 'checkedBytes': used}
