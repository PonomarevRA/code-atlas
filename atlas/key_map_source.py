"""Verify static call sites against bounded working-tree syntax and reopen selected excerpts."""

from collections import Counter
import json
from time import monotonic

from pydantic import BaseModel, ConfigDict, Field

from .execution_path_source import SourceAnalysis
from .flow_languages.host import read_and_describe
from .key_map_c_sites import c_call_sites
from .key_map_capture import Ordinal
from .key_map_sites import SiteLimit, SnapshotSites
from .position_context.call_evidence import python_call_sites
from .position_context.compact import expected_line
from .source_provenance import _hash
from .store import StoreError


MAX_CALLERS = 12
MAX_FILES = 5
MAX_SOURCE_BYTES = 1024 * 1024
MAX_SECONDS = 1.5
MAX_EXCERPT_BYTES = 16 * 1024
_UNAVAILABLE = (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError, AttributeError, ImportError)


class CallSourceInput(BaseModel):
    """A captured call coordinate, never a caller-selected filesystem path."""

    model_config = ConfigDict(extra='forbid')
    snapshotId: str = Field(min_length=1, max_length=128)
    edgeOrdinal: Ordinal
    nodeId: str = Field(min_length=1, max_length=4096)
    line: int = Field(strict=True, ge=1)
    sourceHash: str = Field(pattern='^[0-9a-f]{64}$')


class CallSites:
    """Share checked source reads and syntax analysis within this request only."""

    def __init__(self, service, project, snapshot):
        """Keep the expensive snapshot directory and working tree closed until a call is found."""
        self.service, self.project, self.snapshot = service, project, snapshot
        self.sites = self.analysis = None
        self.failure = None
        self.callers = {}
        self.deadline = monotonic() + MAX_SECONDS

    def _open(self):
        """Avoid repeating failed reads of optional evidence on every later step."""
        if self.sites is None and self.failure is None:
            try:
                root = self.service.store.source_scope(self.project, self.snapshot)
                self.analysis = SourceAnalysis(root, self.snapshot, MAX_FILES, MAX_SOURCE_BYTES, 128)
                self.sites = SnapshotSites(self.service._snapshot(self.project, self.snapshot))
            except SiteLimit:
                self.failure = 'limit'
            except _UNAVAILABLE:
                self.failure = 'source-unavailable'

    def _caller(self, source, digest):
        """Return a status and lexical call counts for one snapshot declaration.

        The digest identifies the captured caller bytes. A matching call name
        and line corroborate a site but do not determine the runtime target.
        """
        if len(self.callers) >= MAX_CALLERS:
            raise SiteLimit
        analysis = self.analysis
        filename = source['file']
        # A provider failure for a caller must not trigger a new parse for every parallel edge.
        self.callers[source['id']] = ('unknown', None)
        # Report limits on this declaration. The shared file and byte counters stay in force.
        for key in ('files', 'bytes', 'ast', 'events'):
            analysis.truncation[key] = False
        if filename.endswith('.c'):
            description = read_and_describe(analysis, source, {'unresolved': []}, c_call_sites)
        else:
            description = analysis.describe(source)
        if not description.get('sourceByteHash'):
            if any(analysis.truncation[k] for k in ('files', 'bytes', 'ast')):
                return 'limit', None
            return 'source-unavailable', None
        if description['sourceByteHash'] != digest or description['file'] != filename:
            return 'source-changed', None
        if analysis.truncation['ast']:
            return 'limit', None
        if description['sourceStatus'] != 'parsed':
            return 'unknown', None
        if filename.lower().endswith('.py'):
            return 'available', python_call_sites(analysis.files[filename], source)
        # A truncated event list cannot prove uniqueness on a line at the cutoff.
        if analysis.truncation['events']:
            return 'limit', None
        sites = Counter()
        for event in description['events']:
            if event.get('kind') in ('call', 'log', 'span'):
                sites[event.get('line'), event.get('callee')] += 1
                if filename.endswith('.c'):
                    sites[event['line'], event['callee'], event['column']] += 1
        return 'available', sites

    def locate(self, source, target, ordinal, confidence):
        """Check the preview endpoints and confidence against the original edge at ordinal.

        Return a status and an optional file coordinate. Failures affect this
        site alone. An invalidated snapshot still aborts the entire response.
        """
        if monotonic() > self.deadline:
            return 'limit', None
        self._open()
        if self.failure:
            return self.failure, None
        try:
            edge = self.sites.edge(ordinal, source['id'], target['id'])
            filename = source['file']
            line = expected_line(edge)
            if (not line or edge.get('confidence') != confidence
                    or (edge.get('source_file') or edge.get('file')) != filename):
                return 'unknown', None
            digest = _hash(self.sites.hashes.get(filename))
            if not digest or source.get('kind') == 'external':
                return 'source-unavailable', None
            # Resolve identity from the edge before checking the lexical name.
            # Same-name declarations elsewhere cannot create a missing edge.
            if source['id'] not in self.callers:
                self.callers[source['id']] = self._caller(source, digest)
            status, sites = self.callers[source['id']]
            if status != 'available':
                return status, None
            label = target['label'].strip('.').split('(', 1)[0].rsplit('.', 1)[-1]
            count = sites[line, label]
            if count > 1:
                return 'ambiguous', None
            if filename.endswith('.c') and not sites[line, label, edge.get('column')]:
                return 'unknown', None
            if not count:
                return 'unknown', None
            return 'available', {'file': filename, 'nodeId': source['id'], 'line': line,
                                 'sourceHash': digest, 'edgeOrdinal': ordinal}
        except SiteLimit:
            return 'limit', None
        except _UNAVAILABLE:
            return 'unknown', None

    def excerpt(self, location):
        """Return up to two context lines on each side of a verified one-based location.

        Reuse the parser's checked input to avoid a second read after the hash
        comparison. Reject oversized excerpts instead of cutting through a line.
        """
        loaded = self.analysis.files[location['file']]
        text = loaded['text'] if isinstance(loaded, dict) else loaded[1].decode('utf-8')
        line = location['line']
        start = max(1, line - 2)
        lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
        excerpt = '\n'.join(lines[start - 1:line + 2])
        if len(excerpt.encode('utf-8')) > MAX_EXCERPT_BYTES:
            raise StoreError('Фрагмент исходника слишком велик.', 413)
        return {**location, 'snapshotId': self.snapshot, 'startLine': start, 'text': excerpt}


def call_source(service, project, body):
    """Reopen a call selected by project, snapshot, edge ordinal and caller coordinate.

    Return the checked excerpt. Missing calls, changed bytes or evidence limits
    raise StoreError without disclosing the current file contents.
    """
    def read(db, metadata, identity):
        """Resolve both endpoints from the pinned index, independent of the visible layout."""
        row = db.execute("""
            SELECT s.id,s.data,t.id,t.data,e.data FROM edges e
            JOIN nodes s ON s.ord=e.source JOIN nodes t ON t.ord=e.target
            WHERE e.ord=?
        """, (body.edgeOrdinal,)).fetchone()
        edge = json.loads(row[4]) if row else {}
        if not row or row[0] != body.nodeId or edge.get('relation') != 'calls':
            raise StoreError('Вызов отсутствует в снимке.', 404)
        source = dict(json.loads(row[1]), id=row[0])
        source['file'] = source.get('file') or source.get('source_file')
        target = dict(json.loads(row[3]), id=row[2])
        # Revalidate on every disclosure. The checkout may change without a new map.
        calls = CallSites(service, project, body.snapshotId)
        status, location = calls.locate(source, target, body.edgeOrdinal, edge.get('confidence'))
        if status == 'limit':
            raise StoreError('Достигнут предел проверки места вызова.', 413)
        if status == 'source-unavailable':
            raise StoreError('Исходник вызова недоступен.', 404)
        if not location or location['line'] != body.line or location['sourceHash'] != body.sourceHash:
            raise StoreError('Место вызова изменилось. Обновите карту.', 409)
        return calls.excerpt(location)

    return service.read_index(project, body.snapshotId, read)
