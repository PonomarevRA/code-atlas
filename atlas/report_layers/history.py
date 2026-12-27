"""Bounded change coupling from commit paths, never interpreted as a program edge."""

from collections import Counter, defaultdict
import re

from ..ci_health_git import GitInputError, _path, git
from ..position_context.source import relative_name
from ..store import StoreError


MAX_COMMIT_FILES = 30
_LOG_BYTES = 8 * 1024 * 1024
_BOUNDARY = re.compile(rb'(?:^|\x00)\x00([0-9a-f]{40}|[0-9a-f]{64})\x00\n')


def commits(root, head, limit):
    """Parse a NUL-delimited, project-relative log with no patch, signature or author data."""
    data = git(root, '-c', 'log.showSignature=false', 'log', '--no-ext-diff', '--no-textconv',
               '--no-decorate', '--no-renames', '--no-merges', '--no-notes', '--name-only',
               '--relative', '--pretty=format:%x00%H%x00', '-z', f'--max-count={limit}',
               head, '--', '.', output_limit=_LOG_BYTES)
    sections = _BOUNDARY.split(data)
    for i in range(1, len(sections), 2):
        raw = sections[i+1].rstrip(b'\x00')
        # Avoid materializing hundreds of thousands of names for a bulk import.
        if raw.count(b'\x00') >= MAX_COMMIT_FILES:
            yield sections[i].decode('ascii'), None
            continue
        names = {_path(name) for name in raw.split(b'\x00')}
        yield sections[i].decode('ascii'), names - {None}


def rank(history, filename):
    """Order repeated co-edits by Jaccard overlap, with support and stable path tie breaks."""
    counts, pairs = Counter(), Counter()
    examples = defaultdict(list)
    scanned = skipped = 0
    for commit, files in history:
        scanned += 1
        if files is None:
            skipped += 1
            continue
        counts.update(files)
        if filename not in files:
            continue
        for other in files - {filename}:
            pairs[other] += 1
            if len(examples[other]) < 3:
                examples[other].append(commit)
    touches = counts[filename]
    candidates = []
    for name, shared in pairs.items():
        if shared < 2:
            continue
        score = shared / (touches + counts[name] - shared)
        candidates.append({'file': name, 'shared': shared, 'peerTouches': counts[name],
                           'score': round(score, 4), 'examples': examples[name]})
    candidates.sort(key=lambda row: (-row['score'], -row['shared'], row['file']))
    return {'file': filename, 'scanned': scanned, 'skipped': skipped, 'touches': touches,
            'items': candidates, 'kind': 'git-cochange', 'maxFilesPerCommit': MAX_COMMIT_FILES}


def change_history(store, project, body):
    """Resolve HEAD once and disclose only file paths represented in the selected map."""
    root = store.source_scope(project, body.snapshotId)
    if _path(body.file.encode()) != body.file:
        raise StoreError('Нужен относительный путь файла проекта.', 422)
    try:
        head = git(root, 'rev-parse', '--verify', 'HEAD^{commit}', output_limit=128).strip()
        if not re.fullmatch(rb'[0-9a-f]{40}|[0-9a-f]{64}', head):
            raise GitInputError('Unknown Git HEAD')
        result = rank(commits(root, head.decode('ascii'), body.commits), body.file)
    except GitInputError as exc:
        raise StoreError('История Git недоступна или превышен лимит чтения.', 422) from exc

    wanted = {item['file'] for item in result['items']} | {body.file}

    def visible(path, graph):
        """Return at most one representative per candidate file, including the requested anchor."""
        found = {}
        for node in graph['nodes']:
            raw = node.get('file') or node.get('source_file')
            if not isinstance(raw, str):
                continue
            # Most graph paths are already canonical. Avoid Path construction per symbol.
            name = raw
            if raw.startswith(('/', './')) or '\\' in raw or '/./' in raw:
                name = relative_name(path, raw)
            if name in wanted and (name not in found or node.get('kind') == 'file'):
                found[name] = node['id']
        return found

    if hasattr(store, '_read_snapshot_analysis'):
        ids = store._read_snapshot_analysis(project, body.snapshotId, visible)
    else:
        ids = visible(*store.comparison_snapshot(project))
    if body.file not in ids:
        raise StoreError('Файл не представлен на снимке.', 404)
    rows = [{**item, 'nodeId': ids[item['file']]} for item in result['items'] if item['file'] in ids]
    return {**result, 'head': head.decode('ascii'), 'items': rows[:body.limit],
            'truncated': len(rows) > body.limit, 'window': body.commits,
            'interpretation': 'Local Git HEAD window, independent of snapshot time. Historical correlation only.'}
