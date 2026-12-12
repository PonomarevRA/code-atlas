"""Small, job-scoped orientation and approximate timings for a graph under construction."""

from collections import Counter, OrderedDict
from math import ceil
from threading import Lock
from time import monotonic

# Only aggregate durations survive temporary session cleanup. Keys contain no paths or owners.
_recent = OrderedDict()
_lock = Lock()
_SOURCE = frozenset('py pyi js jsx ts tsx mjs mts cjs cts cs java go rs swift kt rb cpp h c php'.split())


def inventory_outline(inventory):
    """Summarize already discovered names without reading files or inferring dependencies."""
    folders, suffixes = Counter(), Counter()
    for path in inventory['files']:
        suffix = path.rsplit('.', 1)[-1].lower()
        if suffix not in _SOURCE or '.' not in path:
            continue
        folder, separator, _ = path.partition('/')
        folders[folder if separator else '.'] += 1
        suffixes[suffix] += 1
    visible = [{'folder': name, 'files': count} for name, count in folders.most_common(6)
               if name == '.' or (len(name) <= 80 and name.isprintable() and not name.startswith('.'))]
    return {'scope': 'inventory', 'provisional': True, 'inventoryFiles': len(inventory['files']),
            'inventoryTruncated': bool(inventory.get('truncated')), 'sourceCandidates': sum(suffixes.values()),
            'folders': visible, 'otherFolders': len(folders) - len(visible),
            'extensions': dict(suffixes.most_common(8))}


class BuildProgress:
    """Track one build. The store serializes phase transitions with its own status reads."""

    def __init__(self, project_id):
        """Start the clock at submission, including the wait for the worker."""
        self.project_id = project_id
        self.start = monotonic()
        self.stage = 'queued'
        self.outline = None
        with _lock:
            self.previous = _recent.get(project_id)

    def complete(self):
        """Learn only from successful builds, keeping at most one observation per checkout."""
        if self.outline is None:
            return
        with _lock:
            _recent[self.project_id] = (self.outline['inventoryFiles'], monotonic() - self.start)
            _recent.move_to_end(self.project_id)
            if len(_recent) > 128:
                _recent.popitem(last=False)

    def snapshot(self):
        """Estimate a range, withhold stale, overrun or unsupported estimates instead of counting to zero."""
        elapsed = max(0, monotonic() - self.start)
        result = {'stage': self.stage, 'elapsedMs': int(elapsed * 1000), 'eta': None}
        if self.outline is not None:
            result['outline'] = self.outline
        count = self.outline and self.outline['inventoryFiles']
        if self.previous and (count is None or abs(self.previous[0] - count) <= count * .25):
            duration = self.previous[1]
            basis = 'previous-build'
            low, high = duration * .5, duration * 2
        elif count and not self.outline['inventoryTruncated'] and self.outline['sourceCandidates']:
            # Deliberately broad cold-start heuristic. File size and enabled engines are unknown.
            low, high, basis = 1 + count / 50, 10 + count / 3, 'inventory-heuristic'
        else:
            return result
        if high > elapsed:
            result['eta'] = {'minSeconds': max(0, int(low - elapsed)),
                             'maxSeconds': ceil(high - elapsed), 'basis': basis}
        return result


def progress_for(store, job, *, include_outline=False):
    """Support lightweight stores without timing telemetry and avoid attaching folders to search hits."""
    if not job or not hasattr(store, 'build_progress'):
        return None
    data = store.build_progress(job['id'])
    if data and not include_outline:
        data.pop('outline', None)
    return data
