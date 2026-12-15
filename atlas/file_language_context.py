"""Static file contexts selected by trusted host strategies and bound to captured bytes."""

from collections import Counter
from hashlib import sha256
from pathlib import Path

from . import erlang_source_context, hcl_source_context, lua_source_context
from .project_scopes import _safe_captured_path
from .source_viewer import MAX_SOURCE_BYTES, SourceError, _read_regular_file

FILE_STRATEGIES = {
    'erlang-otp-v1': ('erlang', frozenset({'.erl', '.hrl'}), erlang_source_context.analyze),
    'lua-module-v1': ('lua', frozenset({'.lua'}), lua_source_context.analyze),
    'hcl-infrastructure-v1': ('hcl', frozenset({'.tf', '.hcl'}), hcl_source_context.analyze),
}
# Independent limits keep large infrastructure trees from starving application code.
MAX_FILES = 2048
MAX_BYTES = 64 * 1024 * 1024


def analyze_file(analyze, source):
    """Keep a local parser failure isolated from neighbouring files and checkout requests."""
    try:
        return analyze(source)
    except (ValueError, TypeError, RuntimeError, OverflowError, LookupError, AttributeError, OSError):
        return {'status': 'unavailable', 'truncated': False, 'reason': 'parser-failed'}


def _capture(root, hashes, paths, rule, analyze):
    """Read matching files once. Record unavailable evidence without leaking exception text."""
    files = {}
    skipped = Counter()
    used = 0
    for index, name in enumerate(paths):
        if index >= MAX_FILES or used >= MAX_BYTES:
            skipped['budget'] += len(paths) - index
            break
        if not _safe_captured_path(name) or '\0' in name:
            skipped['unsafe-path'] += 1
            continue
        try:
            source = _read_regular_file(root, Path(name), min(MAX_SOURCE_BYTES, MAX_BYTES - used))
        except (SourceError, OSError) as exc:
            skipped['byte-limit' if getattr(exc, 'status', None) == 413 else 'unreadable'] += 1
            continue
        used += len(source)
        digest = sha256(source).hexdigest()
        if digest != hashes[name]:
            skipped['source-changed'] += 1
            continue
        facts = analyze_file(analyze, source)
        files[name] = {**facts, 'sourceHash': digest}
    counts = Counter(item['status'] for item in files.values())
    truncated_files = sum(item['truncated'] for item in files.values())
    return {'strategy': rule['runtimeAnalysis'], 'modId': rule['modId'],
            'modFingerprint': rule['modFingerprint'], 'files': files,
            'coverage': {'eligible': len(paths), 'captured': len(files), 'statuses': dict(counts),
                         'skipped': dict(skipped), 'truncatedFiles': truncated_files,
                         'truncated': bool(truncated_files or skipped['budget'] or skipped['byte-limit'])}}


def capture_file_contexts(root: Path, metadata: dict, rules: dict) -> dict:
    """Select pinned sources only. Never scan untracked paths or import a module named by a mod."""
    captures = {}
    hashes = metadata.get('sourceFileHashes') or {}
    for rule in rules.get('projectRules', []):
        strategy = FILE_STRATEGIES.get(rule.get('runtimeAnalysis'))
        if not strategy:
            continue
        language, allowed, analyze = strategy
        if rule['language'] != language:
            continue
        suffixes = tuple(allowed.intersection(rule['extensions']))
        paths = sorted(name for name in hashes if name.lower().endswith(suffixes))
        if paths:
            captures[language] = _capture(root, hashes, paths, rule, analyze)
    return captures
