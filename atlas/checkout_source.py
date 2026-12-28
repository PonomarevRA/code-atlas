"""Request-local, hash-checked source slices for temporary checkout maps."""

from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from pydantic_core import to_json

from .checkout_node_pages import CURSOR_PATTERN
from .checkout_spans import Declarations, SpanError
from .mcp_response_budget import MCP_RESPONSE_BYTES, json_bytes
from .source_provenance import source_provenance
from .source_viewer import SourceError, _source_path, read_node_source
from .store import StoreError


class ReadBudget(BaseModel):
    """The byte cap covers the complete Atlas JSON payload, including pagination metadata."""
    model_config = ConfigDict(extra='forbid')
    snapshotId: str = Field(min_length=1, max_length=128)
    maxBytes: int = Field(default=MCP_RESPONSE_BYTES, ge=0, le=MCP_RESPONSE_BYTES, strict=True)
    maxTokens: int | None = Field(default=None, ge=0, le=64000, strict=True)

    @property
    def capacity(self):
        """Use a declared estimate when no model tokenizer is installed."""
        return min(self.maxBytes, self.maxTokens * 3) if self.maxTokens is not None else self.maxBytes


class SourceItem(BaseModel):
    """Select a node from the snapshot, never a caller-controlled filesystem path."""
    model_config = ConfigDict(extra='forbid')
    nodeId: str = Field(min_length=1, max_length=4096)
    expectedSourceHash: str | None = Field(default=None, pattern='^[0-9a-f]{64}$')
    includeDocumentation: bool = Field(default=False, strict=True)


class SourceRequest(ReadBudget, SourceItem):
    """Continue one exact slice under the original node, snapshot and byte identity."""
    cursor: str | None = Field(default=None, pattern=CURSOR_PATTERN)


def measure(payload):
    """Account for the size fields themselves until their decimal widths stop changing."""
    cost = payload['cost'] = {'tokenizer': 'estimate:utf8/3', 'bytes': 0, 'mcpTextBytes': 0, 'estimatedTokens': 0}
    while True:
        size = json_bytes(payload)
        # FastMCP emits indented text in addition to the structured object.
        text_size = len(to_json(payload, indent=2))
        if cost['bytes'] == size and cost['mcpTextBytes'] == text_size:
            return max(size, text_size)
        cost.update(bytes=size, mcpTextBytes=text_size, estimatedTokens=(max(size, text_size) + 2) // 3)


def insufficient():
    """Reject a cap too small even for the mandatory metadata."""
    return StoreError('Insufficient budget for status and source. Increase maxBytes or maxTokens.', 413)


def conflict():
    """Tell clients when a continuation or prior observation must be discarded."""
    return StoreError('Source or cursor changed. Refresh the checkout and restart without cursor.', 409)


def analysis_summary(graph):
    """Keep extraction warnings independent from the requested detail level."""
    diagnostics = graph.get('metadata', {}).get('analysisDiagnostics') or {}
    fields = ('analysisStatus', 'errorCount', 'failedFileCount', 'excludedDataCount', 'truncated')
    summary = {k: diagnostics[k] for k in fields if k in diagnostics}
    return {'analysisStatus': 'unknown', **summary}


def scope(session, snapshot, graph):
    """Use one shared header per request. Source-only reads do not infer dependencies."""
    return dict(checkoutSessionId=session, temporary=True, snapshotId=snapshot,
                analysis=analysis_summary(graph), dependencies='not_requested')


def _stamp(path):
    """Detect replacement, writes and permission changes without reading file bytes twice."""
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class WorkingFile:
    """Pin one safe read and its syntax index for all requested nodes in the file."""

    def __init__(self, root, node, snapshot):
        """Check the file on both sides of the existing no-follow reader."""
        self.root, self.relative = _source_path(root, node)
        self.path = self.root / self.relative
        self.stamp = _stamp(self.path)
        self.source = read_node_source(root, node, snapshot, include_syntax=False)
        self.text = self.source['text']
        self.index = None
        self.verify(node)

    def verify(self, node):
        """Recheck the original locator including symlink retargeting before publication."""
        try:
            if _source_path(self.root, node)[1] != self.relative or _stamp(self.path) != self.stamp:
                raise conflict()
        except (OSError, SourceError) as error:
            raise conflict() from error

    def locate(self, node, docs):
        """Reuse the same syntax tree across nested methods or duplicate items."""
        if self.index is None:
            self.index = Declarations(self.source['file'], self.text)
        return self.index.locate(node, docs)


def locate(root, graph, snapshot, node, item, files):
    """Validate both caller and snapshot hashes before identifying a declaration."""
    if node.get('kind') in ('field', 'file', 'external', 'variable', 'analysis-error', 'attribute'):
        raise SpanError('unsupported_node')
    location = _source_path(root, node)
    if location not in files:
        files[location] = WorkingFile(root, node, snapshot)
    file = files[location]
    if (file.root, file.relative) != location:
        raise conflict()
    source = file.source
    if item.expectedSourceHash and item.expectedSourceHash != source['sourceByteHash']:
        raise conflict()
    freshness = source_provenance(graph, node, source, snapshot)
    if freshness['status'] == 'changed' or freshness['reason'] == 'captured-hash-conflict':
        raise conflict()
    if freshness['status'] != 'match' and not item.expectedSourceHash:
        raise SpanError('missing_snapshot_hash')
    span = file.locate(node, item.includeDocumentation)
    meta = dict(nodeId=item.nodeId, file=source['file'], sourceByteHash=source['sourceByteHash'],
                sourceKind=source['sourceKind'], freshness=freshness['status'],
                line=span.first, endLine=span.last, owners=list(span.owners), conditions=list(span.conditions))
    return file, span, meta


def _page(payload, text, request):
    """Prefer complete lines. A very long line can resume at a Unicode character offset."""
    identity = [payload['checkoutSessionId'], request.snapshotId, request.nodeId,
                payload['sourceByteHash'], request.includeDocumentation, payload['line'], payload['endLine']]
    def bind(offset):
        """Bind the offset too, so editing only the decimal part cannot silently skip text."""
        return sha256(repr(['source-v1', *identity, offset]).encode()).hexdigest()

    start = 0
    if request.cursor:
        binding, offset = request.cursor.split('.')
        start = int(offset)
        if binding != bind(start) or start >= len(text):
            raise conflict()

    def fits(end):
        """Measure actual escaped JSON, not just the source character count."""
        page = text[start:end]
        final = end == len(text)
        first = payload['line'] + text.count('\n', 0, start)
        payload.update(text=page, charOffset=start, complete=final and not start,
                       status='exact' if final and not start else 'partial',
                       pageLine=first, pageEndLine=first + page.count('\n') - int(page.endswith('\n')),
                       nextCursor=None if final else f'{bind(end)}.{end}')
        return measure(payload) <= request.capacity

    if len(text) - start <= request.capacity and fits(len(text)):
        return payload
    lo, hi = start, min(len(text) - 1, start + request.capacity)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid - 1
    if lo == start:
        raise insufficient()
    boundary = text.rfind('\n', start, lo)
    if not fits(boundary + 1 if boundary >= start else lo):
        raise insufficient()
    return payload


def read_source(root: Path, graph, session, request):
    """Publish only an exact syntax slice or a bounded, explicit unavailability result."""
    # The graph index, description reader and batch all resolve duplicate raw IDs last.
    node = next((n for n in reversed(graph['nodes']) if n['id'] == request.nodeId), None)
    if not node:
        raise StoreError('Unknown node in checkout snapshot.', 404)
    base = scope(session, request.snapshotId, graph)
    try:
        file, span, meta = locate(root, graph, request.snapshotId, node, request, {})
    except (SourceError, SpanError, OSError) as error:
        if request.cursor:
            raise conflict() from error
        reason = str(error) if isinstance(error, SpanError) else 'source_unavailable'
        result = dict(base, nodeId=request.nodeId, complete=False, status='unavailable',
                      reason=reason, retry='search_checkout_nodes')
        if reason == 'unsupported_node' and node.get('kind') in ('field', 'variable', 'attribute'):
            result['retry'] = 'describe_checkout_node'
            result['sections'] = ['signature']
        if measure(result) > request.capacity:
            raise insufficient() from error
        return result
    result = _page(dict(base, **meta, status='exact'), file.text[span.start:span.stop], request)
    file.verify(node)
    return result
