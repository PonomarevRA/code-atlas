"""Start a bounded language preview alongside extraction. Bind final evidence to the worker hashes."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import logging
import os
from pathlib import Path
from itertools import zip_longest
from typing import NamedTuple
from time import monotonic

from .. import early_declarations
from ..source_viewer import MAX_SOURCE_BYTES, SourceError, _read_regular_file
from . import ag_preview
from .runtime import language_name

_LOG = logging.getLogger(__name__)
_MAX_FILES = 4096
_MAX_BYTES = 32 * 1024 * 1024
_MIN_SECONDS = 6
_MAX_SECONDS = 24
_FILES_PER_SECOND = 50
_MAX_ROWS = 100_000
_MARKERS = {
    'python': ('pyproject.toml', 'setup.cfg', 'setup.py'),
    'javascript': ('package.json',),
    'typescript': ('tsconfig.json', 'package.json'),
    'go': ('go.mod',),
    'java': ('pom.xml', 'build.gradle', 'build.gradle.kts'),
}


def _priority(item):
    """Show an actionable error ahead of optimization hints in the short agent brief."""
    return {'error': 0, 'warning': 1}.get(item['severity'], 2)


def _owner(path, language, files):
    """Use the nearest declared project marker only as navigation context."""
    for folder in Path(path).parents:
        for marker in _MARKERS[language]:
            candidate = (folder / marker).as_posix()
            if candidate in files:
                return candidate
    return None


class _Capture(NamedTuple):
    """Retain the minimum evidence needed to summarize a hash-matched file."""

    digest: str
    engine: str
    status: str
    declarations: int
    tests: int
    fixtures: int
    diagnostics: int
    sample: dict | None


def _selection(files, enabled):
    """Rotate through languages so a large alphabetically first folder cannot starve the rest."""
    groups = defaultdict(list)
    for path in files:
        language = language_name(path)
        if language and 'language-' + language in enabled:
            groups[language].append((path, language))
    for batch in zip_longest(*groups.values()):
        for item in batch:
            if item is not None:
                yield item


class Preview:
    """Keep summary counters and one sample per file until the final hashes arrive."""

    def __init__(self, inventory, rules):
        """Respect the selected language mods and the inventory's exclusions."""
        self.files = set(inventory['files'])
        enabled = {mod['id'] for mod in rules.get('mods', [])}
        self.selected = dict(_selection(inventory['files'], enabled))
        # Parsing competes with native extraction. Scale the deadline for larger
        # inventories while retaining a fixed upper bound on the optional pass.
        self.seconds = min(_MAX_SECONDS, max(_MIN_SECONDS, len(self.selected) / _FILES_PER_SECOND))
        self.exhausted = None
        self.limited = inventory.get('truncated', False)
        self.captured = {}
        self.skipped = Counter()
        self.hits = 0
        self.published = False
        self.isolated = ag_preview.SETTING in os.environ

    @staticmethod
    def _limit(index, size, count, deadline):
        """Identify which constraint stopped the preview before the next source read."""
        if index >= _MAX_FILES:
            return 'files'
        if count >= _MAX_ROWS:
            return 'rows'
        if size >= _MAX_BYTES:
            return 'bytes'
        if monotonic() >= deadline:
            return 'seconds'

    def _records(self, root, cache, progress=None, reader=None):
        """Stream declarations into SQLite and retain the first budget that prevented admission."""
        deadline = monotonic() + self.seconds
        size = count = 0
        for index, (path, language) in enumerate(self.selected.items()):
            limit = self._limit(index, size, count, deadline)
            if limit:
                self.exhausted = self.exhausted or limit
                self.skipped['budget'] += len(self.selected) - index
                break
            relative = Path(path)
            if (not path or len(path) > 4096 or relative.is_absolute() or '..' in relative.parts
                    or relative.as_posix() != path or ':' in path or '\\' in path):
                self.skipped['unsafePath'] += 1
                continue
            read_limit = min(MAX_SOURCE_BYTES, _MAX_BYTES - size)
            try:
                content = _read_regular_file(root, relative, read_limit)
            except SourceError as error:
                if error.status == 413 and read_limit < MAX_SOURCE_BYTES:
                    # Only the remaining total was checked. A later, smaller file may still fit.
                    self.exhausted = 'bytes'
                    self.skipped['budget'] += 1
                else:
                    self.skipped['size' if error.status == 413 else 'unreadable'] += 1
                continue
            size += len(content)
            facts, digest, origin = cache.analyze(path, content, reader=reader)
            self.hits += int(origin != 'parsed')
            diagnostics = facts['diagnostics']
            fixtures = sum(row.get('role') == 'fixture' for row in facts['tests'])
            sample = min(diagnostics, key=_priority, default=None)
            self.captured[path] = _Capture(
                digest, facts['engine'], facts['status'], len(facts['declarations']),
                len(facts['tests']) - fixtures, fixtures, len(diagnostics), sample)
            if progress is not None and (len(self.captured) == 1 or len(self.captured) % 32 == 0):
                progress.record_index('declarations', len(self.captured), len(self.selected))
            base = {'sourceHash': digest, 'file': path, 'engine': facts['engine'],
                    'project': _owner(path, language, self.files)}
            yield {**base, 'label': relative.name, 'kind': 'file'}
            count += 1
            for declaration in facts['declarations']:
                if count >= _MAX_ROWS:
                    self.limited = True
                    self.exhausted = self.exhausted or 'rows'
                    break
                yield {**base, **declaration}
                count += 1

    def readiness(self):
        """Summarize only the just-published preview. Skips and parse failures limit coverage."""
        counts = Counter(self.selected.values())
        if not self.published:
            return {name: {'preview': 'unavailable'} for name in counts}
        result = {name: {'preview': 'declarations', 'indexedFiles': 0, 'declarations': 0}
                  for name in counts}
        for path, capture in self.captured.items():
            row = result[self.selected[path]]
            row['indexedFiles'] += 1
            row['declarations'] += capture.declarations
            if capture.status != 'complete':
                row['preview'] = 'partial'
        for name, row in result.items():
            if self.limited or row['indexedFiles'] < counts[name]:
                row['preview'] = 'partial'
            if not row['indexedFiles']:
                row['preview'] = 'unavailable'
        return result

    def publish(self, root, output, cache, progress=None):
        """Optional parsing must not fail the main graph when a grammar cannot load."""
        try:
            session = ag_preview.isolated_reader(root, self.seconds) if self.isolated else nullcontext()
            with session as reader:
                records = self._records(root, cache, progress, reader)
                self.published = early_declarations.publish_languages(output, records)
        except Exception as error:
            _LOG.warning('Language preview unavailable (%s)', type(error).__name__)
        if self.isolated and not self.published:
            self.skipped['agContainerUnavailable'] += 1
        if progress is not None:
            # Replace a small snapshot atomically. Status readers never traverse the live cache.
            progress.language_preview = self.readiness()
            complete = all(row['preview'] == 'declarations' for row in progress.language_preview.values())
            status = 'ready' if complete else 'partial'
            progress.record_index('declarations', len(self.captured), len(self.selected),
                                  status if self.published else 'unavailable')

    def attach(self, graph):
        """Publish only exact source matches, never stale findings or inferred call edges."""
        metadata = graph['metadata']
        hashes = metadata.get('sourceFileHashes', {})
        engines = Counter()
        issues = self.skipped.copy()
        tests = fixtures = findings = declarations = 0
        samples = []
        for path, capture in self.captured.items():
            if hashes.get(path) != capture.digest:
                issues['hashMismatch' if path in hashes else 'outsideGraph'] += 1
                continue
            if capture.status != 'complete':
                issues[capture.status] += 1
            engines[capture.engine] += 1
            tests += capture.tests
            fixtures += capture.fixtures
            findings += capture.diagnostics
            declarations += capture.declarations
            if capture.sample and len(path) <= 240:
                samples.append({'file': path, 'sourceHash': capture.digest, **capture.sample})
        if self.limited:
            issues['truncated'] += 1
        if not self.published:
            issues['previewUnavailable'] += 1
        metadata['languageAnalysis'] = {
            'status': 'partial' if issues else 'complete', 'scope': 'file', 'runtimeVerified': False,
            'previewBackend': 'ag-container' if self.isolated else 'host',
            'selectedFiles': len(self.selected), 'matchedFiles': sum(engines.values()),
            'engines': dict(engines), 'cacheHits': self.hits, 'declarations': declarations,
            'testDeclarations': tests, 'fixtureDeclarations': fixtures, 'diagnosticCount': findings,
            'samples': sorted(samples, key=_priority)[:8],
            'budget': {'maxFiles': _MAX_FILES, 'maxBytes': _MAX_BYTES, 'maxRows': _MAX_ROWS,
                       'maxSeconds': self.seconds, 'exhausted': self.exhausted},
            'limitations': dict(issues), 'earlySearch': self.published,
        }


@contextmanager
def preview(root, output, inventory, rules, cache, *, progress=None):
    """Overlap static reads with Graphify startup and join before job cleanup or publication."""
    index = Preview(inventory, rules)
    if not index.selected:
        yield None
        return
    if progress is not None:
        progress.record_index('declarations', 0, len(index.selected))
        progress.language_preview = {name: {'preview': 'pending'} for name in set(index.selected.values())}
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='language-preview') as executor:
        executor.submit(index.publish, root, output, cache, progress)
        yield index
