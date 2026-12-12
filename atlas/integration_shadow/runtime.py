"""Bounded file-level shadow inference; neither graph identity nor static evidence is rewritten."""
import hashlib
import os
import stat
from pathlib import Path, PurePosixPath
from .features import MAX_TEXT_CHARS
from .model import load_model

EXTENSIONS = {'.py': 'python', '.ts': 'typescript', '.tsx': 'typescript', '.js': 'javascript',
              '.mjs': 'javascript', '.cs': 'csharp', '.yaml': 'yaml', '.yml': 'yaml',
              '.json': 'json', '.toml': 'toml', '.xml': 'xml'}
MAX_FILE_BYTES = 256 * 1024


def _read(root, filename, remaining):
    """Read a bounded regular repository-relative source, rejecting escapes and symlinks."""
    relative = PurePosixPath(filename)
    if relative.is_absolute() or '..' in relative.parts or '\\' in filename:
        raise ValueError('Unsafe source path')
    limit = min(MAX_FILE_BYTES, remaining)
    directory = os.open(root, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    descriptor = None
    try:
        # Directory descriptors retain the checked ancestry if a checkout is renamed.
        for part in relative.parts[:-1]:
            child = os.open(part, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
                            | getattr(os, 'O_NOFOLLOW', 0), dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(relative.name, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0), dir_fd=directory)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ValueError('Source is not regular or exceeds byte budget')
        with os.fdopen(descriptor, 'rb', closefd=False) as source:
            content = source.read(limit + 1)
        after = os.fstat(descriptor)
        if (len(content) > limit or
                (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)):
            raise ValueError('Source changed or exceeded byte budget')
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(directory)
    return content


def capture_integration_shadow(graph, root, *, model_path=None, max_files=1200,
                               max_candidates=200, max_bytes=8 * 1024 * 1024, threshold=0.65):
    """Add opt-in metadata candidates with working-tree hash/span; never modify nodes or edges.

    Each candidate describes a file prefix, not a proved operation at an arbitrary symbol.
    Scores are uncalibrated and runtime selection always remains unknown.
    """
    selected = model_path or os.environ.get('CODE_ATLAS_INTEGRATION_MODEL')
    metadata = dict(graph.get('metadata') or {})
    result = {'version': 1, 'status': 'disabled', 'candidates': [],
              'runtimeSelectionKnown': False, 'mode': 'shadow', 'calibrationStatus': 'not-validated',
              'featureScope': 'first768tokens-of-first16384characters'}
    metadata['integrationShadow'] = result
    output = {**graph, 'metadata': metadata}
    if not selected:
        return output
    if not (1 <= max_files <= 10000 and 1 <= max_candidates <= 2000
            and 1 <= max_bytes <= 64 * 1024 * 1024 and 0 <= threshold <= 1):
        result.update(status='unavailable', reason='invalid-budget')
        return output
    try:
        model = load_model(selected)
    except (OSError, ValueError, TypeError, RecursionError):
        result.update(status='unavailable', reason='model-unavailable')
        return output
    root = Path(root).resolve()
    files = {}
    for node in graph.get('nodes', []):
        filename = str(node.get('file') or node.get('source_file') or '')
        if Path(filename).suffix.lower() in EXTENSIONS:
            identifiers = files.setdefault(filename, [])
            if len(identifiers) < 4:
                identifiers.append(str(node.get('id', '')))
    coverage = {'candidateFiles': len(files), 'readFiles': 0, 'unavailableFiles': 0,
                'bytes': 0, 'limited': False, 'textLimitedFiles': 0}
    result.update(status='complete', modelVersion=model.version, coverage=coverage)
    for index, filename in enumerate(sorted(files)):
        if index >= max_files or len(result['candidates']) >= max_candidates or coverage['bytes'] >= max_bytes:
            coverage['limited'] = True
            break
        try:
            content = _read(root, filename, max_bytes - coverage['bytes'])
            text = content.decode('utf-8-sig')
        except (OSError, ValueError, UnicodeError, NotImplementedError):
            coverage['unavailableFiles'] += 1
            continue
        coverage['readFiles'] += 1
        coverage['bytes'] += len(content)
        if len(text) > MAX_TEXT_CHARS:
            coverage['textLimitedFiles'] += 1
        text = text[:MAX_TEXT_CHARS]
        predictions = model.predict(text, EXTENSIONS[Path(filename).suffix.lower()])
        predictions = [prediction for prediction in predictions if prediction['score'] >= threshold and prediction['status'] == 'model-candidate']
        if predictions:
            digest = hashlib.sha256(content).hexdigest()
            result['candidates'].append({'id': 'integration-candidate:' + hashlib.sha256((filename + ':' + digest).encode()).hexdigest()[:24],
                'file': filename, 'sourceHash': digest, 'sourceKind': 'working-tree',
                'span': {'startLine': 1, 'endLine': len(text.splitlines()) or 1},
                'featureScope': result['featureScope'],
                'relatedNodeIds': files[filename], 'predictions': predictions,
                'status': 'model-candidate', 'runtimeSelectionKnown': False,
                'warning': 'File-level pattern; not a proved operation, declaration owner or configuration binding.'})
    if coverage['limited'] or coverage['unavailableFiles'] or coverage['textLimitedFiles']:
        result['status'] = 'partial'
    return output
