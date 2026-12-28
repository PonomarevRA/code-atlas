"""Small, job-scoped orientation and approximate timings for a graph under construction."""

from collections import Counter, OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from math import ceil
from threading import Lock
from time import monotonic

from .language_analysis.runtime import SUFFIXES
from .map_readiness import IDLE_LIMIT_MS, build_readiness, ratio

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


class BuildCancelled(RuntimeError):
    """A retired checkout reached a safe point before its revision was committed."""


def publication_rows(phase, done, total):
    """
    Forward closed batches to the current worker only.

    done and total count rows of a single collection. A retired checkout
    raises BuildCancelled between objects. Standalone writers do no reporting.
    """
    progress = active_progress()
    if progress is not None and progress.stage == 'publication':
        progress.publication(phase, done, total)


class BuildProgress:
    """Track one build. The store serializes phase transitions with its own status reads."""

    def __init__(self, project_id):
        """
        Start timing at submission, including the wait for the worker.

        Args:
            project_id: Key for the last successful duration of this project.
        """
        self.project_id = project_id
        self.start = monotonic()
        # Worker checkpoints can arrive outside the store lock during a status read.
        self._checkpoint_lock = Lock()
        self._last_change = self._stage_started = self.start
        self._stage = 'queued'
        self._stage_ms = {}
        self._publication = None
        self._phase_started = None
        self._phase_ms = {}
        self._cancel_requested = False
        self._cancel_observed = False
        self.outline = None
        self.language_preview = {}
        self._extraction = ('start', 0, None)
        self._analysis = ('pending', 0, 0)
        self.declarations = {}
        self.roslyn = None
        self.compiler_high_water = 0
        with _lock:
            self.previous = _recent.get(project_id)

    @property
    def stage(self):
        """
        Return the current build stage, including the initial queue wait.
        """
        return self._stage

    @stage.setter
    def stage(self, value):
        """
        Reset stage and activity clocks when the worker changes stage.

        Args:
            value: New stage name. Repeating the current stage leaves both clocks intact.
        """
        with self._checkpoint_lock:
            if self._stage != value:
                now = monotonic()
                self._stage_ms[self._stage] = int((now - self._stage_started) * 1000)
                self._stage = value
                self._last_change = self._stage_started = now

    def request_cancel(self):
        """
        Mark a retired checkout for cooperative cancellation without interrupting I/O.
        """
        with self._checkpoint_lock:
            self._cancel_requested = True

    def check_cancelled(self):
        """
        Raise BuildCancelled at a safe boundary of a retired checkout.
        """
        with self._checkpoint_lock:
            if self._cancel_requested:
                self._cancel_observed = True
                raise BuildCancelled('Temporary checkout build cancelled')

    def publication(self, phase, done=0, total=None):
        """
        Record a fixed phase name and optional row counts during publication.

        done and total describe the current collection only. Repeated samples
        cannot refresh the idle clock. A retirement raises BuildCancelled.
        """
        self.check_cancelled()
        with self._checkpoint_lock:
            current = (phase, done, total)
            if self._publication == current:
                return
            now = monotonic()
            if self._publication is None or self._publication[0] != phase:
                if self._publication is not None:
                    previous = self._publication[0]
                    self._phase_ms[previous] = int((now - self._phase_started) * 1000)
                self._phase_started = now
            self._publication = current
            self._last_change = now

    @property
    def extraction(self):
        """
        Return the extraction phase, completed units and optional total as a tuple.
        """
        return self._extraction

    @extraction.setter
    def extraction(self, value):
        """
        Record extraction work even when its rounded percentage stays flat.

        Args:
            value: Phase, completed units and optional total from the extraction worker.
        """
        with self._checkpoint_lock:
            if self._extraction != value:
                self._extraction = value
                self._last_change = monotonic()

    @property
    def analysis(self):
        """
        Return the analysis phase, completed stages and total stages as a tuple.
        """
        return self._analysis

    @analysis.setter
    def analysis(self, value):
        """
        Record phase changes as well as increments in the completed stage count.

        Args:
            value: Phase, completed stages and total stages from the analysis pipeline.
        """
        with self._checkpoint_lock:
            if self._analysis != value:
                self._analysis = value
                self._last_change = monotonic()

    def record_index(self, name, done, total, status='building'):
        """
        Publish index counters and refresh activity only when the worker reports a change.

        Args:
            name: Index being built, either roslyn or declarations.
            done: Files indexed so far.
            total: Number of selected files.
            status: Building by default, or the final preview status after publication.
        """
        percent = ratio(done, total)
        if status == 'unavailable':
            percent = None
        if status == 'building' and percent is not None:
            percent = min(99, percent)
        row = {'status': status, 'percent': percent, 'indexedFiles': done, 'selectedFiles': total}
        with self._checkpoint_lock:
            if name == 'roslyn':
                # Graphify fallback invalidates the preview, but compiler work still counts.
                self.compiler_high_water = max(self.compiler_high_water, percent or 0)
                previous = self.roslyn
                self.roslyn = row
            else:
                previous = self.declarations
                self.declarations = row
            if row != previous:
                self._last_change = monotonic()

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
        """
        Freeze terminal counters and discard all estimates and clocks for active work.

        Args:
            project: Public project metadata after publication or failure.
        Returns:
            Final readiness and total elapsed time without provisional readers.
        """
        result = self.snapshot()
        result.update(eta=None, stage=project['status'])
        result.pop('stageElapsedMs')
        result.pop('idleMs')
        result.pop('earlySearch', None)
        # Only publication confirms a complete map. Preserve partial counters on failure.
        if project['status'] == 'completed':
            ready = build_readiness(project)
            result['readiness'] = {key: ready[key] for key in ('map', 'analysis', 'indexes')}
        else:
            result['stopReason'] = 'cancelled' if self._cancel_observed else 'build-failed'
            result['stoppedStage'] = self.stage
            readiness = result['readiness']
            for part in (readiness['map'], readiness['indexes']['graph'], readiness['analysis']):
                if part['status'] != 'completed':
                    part['status'] = 'failed'
            readiness['indexes'] = {'graph': readiness['indexes']['graph']}
        return result

    def complete(self):
        """
        Remember one successful duration per project when the inventory is comparable.
        """
        if not self._has_inventory():
            return
        with _lock:
            _recent[self.project_id] = (self.outline['inventoryFiles'], monotonic() - self.start)
            _recent.move_to_end(self.project_id)
            if len(_recent) > 128:
                _recent.popitem(last=False)

    def _has_inventory(self):
        """
        Return whether a complete inventory contains at least one source candidate.
        """
        return bool(self.outline and not self.outline['inventoryTruncated'] and self.outline['sourceCandidates'])

    def _eta(self, elapsed, idle, percent):
        """
        Estimate time left, anchoring each forecast to work reported by the worker.

        Args:
            elapsed: Seconds since submission.
            idle: Seconds since the last changed checkpoint.
            percent: Weighted map progress, independent of measured source coverage.
        Returns:
            Approximate range in whole seconds, or None when stale or unsupported.
        """
        if idle * 1000 >= IDLE_LIMIT_MS:
            return None
        if self.outline is not None and not self._has_inventory():
            return None
        # Before inventory completes, the last successful build is the only available hint.
        count = self.outline and self.outline['inventoryFiles']
        comparable = self.previous is not None
        if comparable and count is not None:
            comparable = abs(self.previous[0] - count) <= count * .25
        if comparable:
            duration = self.previous[1]
            low, high, basis = duration * .5, duration * 2, 'previous-build'
        elif count:
            fast_build = 1 + count / 50
            # Ignore startup bursts. Sampling at poll time would stretch a quiet forecast.
            observed = self._last_change - self.start
            if observed >= 2 and 20 <= percent < 100:
                remaining = observed * (100 - percent) / percent
                # Fast extraction can hide expensive later passes. Keep even a fast
                # inventory-based finish within the upper bound of the forecast.
                low = observed + remaining * .5
                high = max(fast_build, observed + remaining * 6)
                basis = 'stage-progress'
            else:
                low, high, basis = fast_build, 10 + count / 3, 'inventory-heuristic'
        else:
            return None
        if high <= elapsed:
            return None
        return {'minSeconds': max(0, int(low - elapsed)), 'maxSeconds': ceil(high - elapsed),
                'basis': basis}

    def snapshot(self):
        """
        Read progress without recording a checkpoint or refreshing the activity clock.

        Returns:
            Readiness, job and stage durations, and time since a worker change in
            milliseconds. The optional ETA describes remaining time in seconds.
        """
        with self._checkpoint_lock:
            now = monotonic()
            elapsed = max(0, now - self.start)
            idle = max(0, now - self._last_change)
            stage_elapsed = max(0, now - self._stage_started)
            readiness = self.readiness()
            result = {'stage': self.stage, 'elapsedMs': int(elapsed * 1000),
                      'timingsMs': {**self._stage_ms, self.stage: int(stage_elapsed * 1000)},
                      'stageElapsedMs': int(stage_elapsed * 1000), 'idleMs': int(idle * 1000),
                      'eta': self._eta(elapsed, idle, readiness['map']['percent']),
                      'readiness': readiness}
            if self._publication is not None:
                phase, done, total = self._publication
                phases = {**self._phase_ms, phase: int((now - self._phase_started) * 1000)}
                result['publication'] = {'phase': phase, 'completedRows': done,
                                         'totalRows': total, 'timingsMs': phases}
            if self._cancel_requested:
                result['cancelRequested'] = True
        if self.outline is not None:
            readers = self.outline.get('fileReaders', {})
            result['outline'] = {k: v for k, v in self.outline.items() if k != 'fileReaders'}
            preview = self.language_preview
            result['earlySearch'] = {name: {**reader, **preview.get(name, {})}
                                     for name, reader in readers.items()}
        return result


def progress_for(store, job, *, include_outline=False):
    """Support lightweight stores without timing telemetry and avoid attaching folders to search hits."""
    if not job or not hasattr(store, 'build_progress'):
        return None
    data = store.build_progress(job['id'])
    if data and not include_outline:
        data.pop('outline', None)
    return data
