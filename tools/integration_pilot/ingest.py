"""Bounded pinned-public-code collector with cleaned shards and durable checkpoints.

Run: python -m tools.integration_pilot.ingest manifest.json OUTPUT [--local owner/repo=CHECKOUT]
No raw source is written to disk. A checkpoint acknowledges only atomically written shards.
"""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
import re
import subprocess
from collections import Counter

from .cleaning import clean_text, candidate_text, near_key, weak_labels
from .sources import Limits, SourceError, read_blob, validate_source, verify_license


EXTENSIONS = {'.py': 'python', '.ts': 'typescript', '.tsx': 'typescript', '.js': 'javascript',
              '.mjs': 'javascript', '.cs': 'csharp', '.yaml': 'yaml', '.yml': 'yaml', '.json': 'json', '.toml': 'toml'}


def atomic_json(path, value):
    """Publish UTF-8 data with rename; remove only this call's temporary file on error."""
    path = Path(path)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(value, handle, ensure_ascii=False, indent=None if path.suffix == ".jsonl" else 2)
            handle.write("\n")
            handle.flush()
            import os
            os.fsync(handle.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def family_split(family):
    """Keep every declared template/fork family within one deterministic split."""
    bucket = int(hashlib.sha256(family.encode()).hexdigest()[:8], 16) % 100
    if bucket < 60:
        return 'train'
    if bucket < 75:
        return 'dev'
    if bucket < 85:
        return 'calibration'
    return 'test'


def budgeted_read(source, path, limits, local, reader, state):
    """Reserve worst-case bytes even on failed reads, preventing error-driven budget bypass."""
    repo = source['repo']
    reserved = state.setdefault('reserved_bytes', 0)
    per_repo = state.setdefault('repository_reserved_bytes', {})
    if reserved + limits.file_bytes > limits.total_bytes or per_repo.get(repo, 0) + limits.file_bytes > limits.repository_bytes:
        raise SourceError('aggregate-byte-limit')
    state['reserved_bytes'] += limits.file_bytes
    per_repo[repo] = per_repo.get(repo, 0) + limits.file_bytes
    content = reader(source, path, limits, local)
    if len(content) > limits.file_bytes:
        raise SourceError('file-byte-limit')
    state['bytes'] += len(content)
    state['repository_bytes'][repo] = state['repository_bytes'].get(repo, 0) + len(content)
    return content


def collect(manifest, output, *, limits=None, local_checkouts=None, reader=read_blob):
    """Collect selected blobs with per-file isolation, bounded counts and restart checkpoints.

    Source labels are weak votes only. Unsupported/unreadable files get explicit issues,
    never empty negative training rows. Local public Git object reads require matching origin.
    """
    limits = limits or Limits()
    local_checkouts = local_checkouts or {}
    sources = manifest.get('sources', [])
    if not sources or len(sources) > 200:
        raise SourceError('manifest-source-limit')
    planned = []
    for source in sources:
        validate_source(source)
        if len(planned) + len(source['paths']) > limits.max_files:
            raise SourceError('manifest-file-limit')
        for path in source['paths']:
            planned.append((source, path))
    if len(planned) > limits.max_files:
        raise SourceError('manifest-file-limit')
    fingerprint = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    checkpoint = output / 'checkpoint.json'
    state = {'version': 1, 'manifest_sha256': fingerprint, 'cursor': 0, 'rows': 0, 'bytes': 0,
             'repository_bytes': {}, 'issues': [], 'shards': [], 'duplicates': 0}
    if checkpoint.exists():
        if checkpoint.is_symlink() or checkpoint.stat().st_size > 16 * 1024 * 1024:
            raise SourceError('unsafe-checkpoint')
        state = json.loads(checkpoint.read_text())
        if state['manifest_sha256'] != fingerprint:
            raise SourceError('checkpoint-manifest-mismatch')
    elif any(output.iterdir()):
        raise SourceError('output-must-be-empty-or-owned-checkpoint')
    atomic_json(checkpoint, state)
    seen, seen_family = set(), {}
    for shard in state['shards']:
        if not re.fullmatch(r'sample-[0-9]{6}\.jsonl', shard.get('name', '')):
            raise SourceError('unsafe-checkpoint-shard')
        shard_path = output / shard['name']
        if shard_path.is_symlink() or shard_path.stat().st_size > 128 * 1024:
            raise SourceError('unsafe-checkpoint-shard')
        content = shard_path.read_bytes()
        if hashlib.sha256(content).hexdigest() != shard['sha256']:
            raise SourceError('checkpoint-shard-mismatch')
        row = json.loads(content)
        seen.add(row['dedup_key'])
        seen_family[row['dedup_key']] = row['family']
    licenses = {}
    for cursor, (source, path) in enumerate(planned):
        if cursor < state['cursor']:
            continue
        repo = source['repo']
        try:
            identity_key = (repo, source['commit'], source['license_path'])
            if identity_key not in licenses:
                content = budgeted_read(source, source['license_path'], limits, local_checkouts.get(repo), reader, state)
                licenses[identity_key] = verify_license(source, content)
                evidence = {'repo': repo, 'commit': source['commit'], 'path': source['license_path'],
                            'license': source['license'], 'sha256': licenses[identity_key], 'text': content.decode('utf-8')}
                atomic_json(output / ('license-' + licenses[identity_key] + '.json'), evidence)
            content = budgeted_read(source, path, limits, local_checkouts.get(repo), reader, state)
            text = content.decode('utf-8-sig')
            if '\x00' in text or Path(path).suffix not in EXTENSIONS:
                raise SourceError('unsupported-source')
            cleaned, redactions = clean_text(text)
            key = near_key(cleaned)
            if key in seen:
                state['duplicates'] += 1
                if seen_family[key] != source['family']:
                    state['issues'].append({'repo': repo, 'path': path, 'reason': 'cross-family-duplicate-quarantined'})
            else:
                snippet, truncated = candidate_text(cleaned)
                identity = f"{repo}@{source['commit']}:{path}"
                row = {'sample_id': hashlib.sha256(identity.encode()).hexdigest(), 'family': source['family'],
                       'repo': repo, 'commit': source['commit'], 'path': path, 'source_sha256': hashlib.sha256(content).hexdigest(),
                       'license': source['license'], 'license_path': source['license_path'], 'license_sha256': licenses[identity_key],
                       'language': EXTENSIONS[Path(path).suffix], 'text': snippet, 'labels': weak_labels(snippet),
                       'label_source': 'weak-patterns-v1;not-independent-gold', 'split': family_split(source['family']),
                       'clean_sha256': hashlib.sha256(cleaned.encode()).hexdigest(), 'dedup_key': key,
                       'text_truncated': truncated, 'redactions': redactions, 'cleaning_status': 'heuristic-needs-review'}
                name = f"sample-{cursor:06d}.jsonl"
                # A crash may leave this exact unacknowledged row. Replace only this collector-owned name.
                atomic_json(output / name, row)
                state['shards'].append({'name': name, 'sha256': hashlib.sha256((output / name).read_bytes()).hexdigest()})
                seen.add(key)
                seen_family[key] = source['family']
                state['rows'] += 1
        except (OSError, UnicodeError, SourceError, ValueError, subprocess.SubprocessError) as error:
            state['issues'].append({'repo': repo, 'path': path, 'reason': str(error)[:160], 'status': 'unavailable-not-negative'})
        state['cursor'] = cursor + 1
        atomic_json(checkpoint, state)
    splits = Counter()
    corpus = output / 'corpus.jsonl'
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=output, delete=False) as target:
        temporary = Path(target.name)
        try:
            for shard in state['shards']:
                row = json.loads((output / shard['name']).read_bytes())
                splits[row['split']] += 1
                target.write(json.dumps(row, ensure_ascii=False) + '\n')
            target.flush()
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(corpus)
    finally:
        temporary.unlink(missing_ok=True)
    summary = {k: v for k, v in state.items() if k != 'shards'}
    summary.update(splits=dict(splits), raw_staging_files=0, caveat='Weak labels; family hash splits may need a larger corpus. Normalized exact dedup only; semantic near-clone audit still required.')
    atomic_json(output / 'summary.json', summary)
    return summary


def main():
    """Run an explicit bounded collection; local mappings read immutable public Git objects."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--local', action='append', default=[])
    args = parser.parse_args()
    mappings = dict(item.split('=', 1) for item in args.local)
    summary = collect(json.loads(args.manifest.read_text()), args.output, local_checkouts=mappings)
    print(json.dumps({key: summary[key] for key in ('rows', 'bytes', 'splits', 'duplicates')}, indent=2))


if __name__ == '__main__':
    main()
