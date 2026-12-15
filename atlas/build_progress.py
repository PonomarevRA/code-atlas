"""Small, job-scoped orientation and approximate timings for a graph under construction."""

from collections import Counter, OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from math import ceil
from threading import Lock
from time import monotonic

from .language_analysis.runtime import SUFFIXES
from .map_readiness import build_readiness, ratio

# Only aggregate durations survive temporary session cleanup. Keys contain no paths or owners.
_recent = OrderedDict()
_lock = Lock()
_SOURCE = frozenset('py pyi js jsx ts tsx mjs mts cjs cts cs java go rs swift kt rb cpp h c m mm metal sh php html htm css'.split())


def early_search_capabilities(extensions):
    """Report known file readers independently of preview mods and graph publication."""
    names = {**SUFFIXES, '.c': 'c', '.m': 'objc', '.mm': 'objc', '.metal': 'metal',
             '.sh': 'bash', '.html': 'html', '.htm': 'html', '.css': 'css'}
    result = {}
    for extension, count in extensions.items():
        name = names.get('.' + extension)
        if name:
            row = result.setdefault(name, {'fileSearch': True, 'preview': 'file-only', 'candidates': 0})
            row['candidates'] += count
    return result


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
            'extensions': dict(suffixes.most_common(8)), 'fileReaders': early_search_capabilities(suffixes)}


_current = ContextVar('atlas_build_progress', default=None)


@contextmanager
def track_build(progress):
    """Route worker checkpoints to this build only, including simultaneous private stores."""
    token = _current.set(progress)
    try:
        yield
    finally:
        _current.reset(token)


def active_progress():
    """Return the calling build's reporter, or None for standalone extraction."""
    return _current.get()


class BuildProgress:
    """Track one build. The store serializes phase transitions with its own status reads."""

    def __init__(self, project_id):
        """Start the clock at submission, including the wait for the worker."""
        self.project_id = project_id
        self.start = monotonic()
        self.stage = 'queued'
        self.outline = None
        self.language_preview = {}
        self.extraction = ('start', 0, None)
        self.analysis = ('pending', 0, 0)
        self.declarations = {}
        self.roslyn = None
        self.compiler_high_water = 0
        with _lock:
            self.previous = _recent.get(project_id)

    def record_index(self, name, done, total, status='building'):
        """Publish one immutable counter set; provisional rows are searchable only after commit."""
        percent = ratio(done, total)
        if status == 'unavailable':
            percent = None
        if status == 'building' and percent is not None:
            percent = min(99, percent)
        row = {'status': status, 'percent': percent, 'indexedFiles': done, 'selectedFiles': total}
        if name == 'roslyn':
            # Falling back to Graphify invalidates the preview, but work already done still counts.
            self.compiler_high_water = max(self.compiler_high_water, percent or 0)
            self.roslyn = row
        else:
            self.declarations = row

    def _extraction_percent(self, phase, done, total):
        """Estimate milestones, interpolating measured chunk and compiler counts within each phase."""
        if phase in ('start', 'plan'):
            return self.compiler_high_water // 5
        if phase == 'chunks':
            return 20 + (ratio(done, total) or 0) * 40 // 100
        return {'cache': 60, 'extract': 70, 'resolved': 90, 'exported': 95}.get(phase, 0)

    def readiness(self):
        """Estimate build work by stage. Only a published snapshot is ready for graph queries."""
        stage = self.stage
        phase, done, total = self.extraction
        name, finished, steps = self.analysis
        extracted = self._extraction_percent(phase, done, total)
        analyzed = ratio(finished, steps) or 0
        if stage in ('enrichment', 'publication'):
            extracted = 100
            phase = 'awaiting-publication'
        if stage == 'publication':
            analyzed = 100
        percent = {'queued': 0, 'inventory': 0, 'extraction': 5 + extracted * 55 // 100,
                   'enrichment': 60 + analyzed * 30 // 100, 'publication': 90}[stage]
        status = 'queued' if stage == 'queued' else 'building'
        analysis_status = 'running' if stage == 'enrichment' else 'pending'
        if analyzed == 100:
            analysis_status = 'completed'
        graph = {'status': status,
                 'percent': min(99, extracted), 'basis': 'milestones', 'phase': phase}
        if phase == 'chunks' and total:
            graph.update(completedChunks=done, totalChunks=total)
        indexes = {'graph': graph}
        if self.declarations:
            indexes['declarations'] = dict(self.declarations)
        if self.roslyn:
            indexes['roslyn'] = dict(self.roslyn)
        return {'map': {'status': status,
                        'percent': percent, 'basis': 'weighted-stages'},
                'indexes': indexes,
                'analysis': {'status': analysis_status,
                             'percent': analyzed, 'basis': 'stages', 'phase': name,
                             'completedStages': finished, 'totalStages': steps or None}}

    def finish(self, project):
        """Freeze final counters without retaining provisional readers or exposing an expired ETA."""
        result = self.snapshot()
        result.update(eta=None, stage=project['status'])
        result.pop('earlySearch', None)
        if project['status'] == 'completed':
            ready = build_readiness(project)
            result['readiness'] = {key: ready[key] for key in ('map', 'analysis', 'indexes')}
        else:
            readiness = result['readiness']
            for part in (readiness['map'], readiness['indexes']['graph'], readiness['analysis']):
                if part['status'] != 'completed':
                    part['status'] = 'failed'
            readiness['indexes'] = {'graph': readiness['indexes']['graph']}
        return result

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
        result = {'stage': self.stage, 'elapsedMs': int(elapsed * 1000), 'eta': None,
                  'readiness': self.readiness()}
        if self.outline is not None:
            readers = self.outline.get('fileReaders', {})
            result['outline'] = {k: v for k, v in self.outline.items() if k != 'fileReaders'}
            preview = self.language_preview
            result['earlySearch'] = {name: {**reader, **preview.get(name, {})}
                                     for name, reader in readers.items()}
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
