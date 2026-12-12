"""Find possible Python and JavaScript tests without asserting coverage or running them."""

from hashlib import sha256
import json
import re

from ..store import StoreError

_JS_TEST = re.compile(r'\.(?:test|spec)\.[cm]?[jt]sx?$|^test_[^.]+\.[cm]?[jt]sx?$', re.I)


def _convention(path, name):
    """Report the exact naming signal, excluding helpers and unmarked production files."""
    basename = path.rsplit('/', 1)[-1]
    if basename.endswith('.py') and (basename.startswith('test_') or basename.endswith('_test.py')):
        if name.removesuffix('()').rsplit('.', 1)[-1].startswith('test_'):
            return 'python-test-name'
    elif _JS_TEST.search(basename):
        return 'js-test-file'
    return None


def candidate_page(project_id, graph, body):
    """Page lexical matches for one query in snapshot order. No candidate is a proven test link."""
    if body.nodeId:
        raise StoreError('Test candidates are repository-wide. Use query instead of nodeId.', 422)
    needle = body.query.strip().casefold()
    scope = ['test-candidates-v1', project_id, body.snapshotId, needle]
    analysis = sha256(json.dumps(scope).encode()).hexdigest()
    if body.analysisId is not None and body.analysisId != analysis:
        raise StoreError('Test candidate scope changed. Start at offset=0.', 409)
    total = used = 0
    items = []
    for node in graph['nodes']:
        path = node.get('file') or node.get('source_file') or ''
        name = node.get('label') or ''
        signal = _convention(path, name)
        if not signal or not node.get('line') or needle not in (path + ' ' + name).casefold():
            continue
        total += 1
        if total <= body.offset or len(items) >= body.limit:
            continue
        item = {'nodeId': node['id'], 'file': path, 'line': node['line'], 'label': name[:180],
                'reason': signal, 'status': 'candidate'}
        used += len(json.dumps(item))
        if used > 48000:
            if not items:
                raise StoreError('Test location exceeds the response limit.', 413)
            continue
        items.append(item)
    end = body.offset + len(items)
    return {'projectId': project_id, 'snapshotId': body.snapshotId, 'analysisId': analysis,
            'section': body.section, 'sourceKind': 'snapshot', 'runtimeStatus': 'unknown',
            'coverageStatus': 'unknown', 'candidates': items,
            'pagination': {'offset': body.offset, 'total': total, 'nextOffset': end if end < total else None}}
