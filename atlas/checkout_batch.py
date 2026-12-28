"""Budgeted, ordered source reads on one pinned checkout snapshot."""

from dataclasses import dataclass
from typing import Annotated

from pydantic import Field

from .checkout_sections import Sections, describe_sections
from .checkout_source import (ReadBudget, SourceItem, WorkingFile, insufficient,
                              locate, measure, scope)
from .checkout_spans import Span, SpanError
from .execution_path import ExecutionPathError
from .source_viewer import SourceError, reuse_checked_sources
from .store import StoreError


class BatchItem(SourceItem):
    """Source is always requested. Optional sections add the corresponding description."""
    required: bool = Field(default=True, strict=True)
    priority: int = Field(default=0, ge=0, le=100, strict=True)
    sections: Sections | None = None


BatchItems = Annotated[list[BatchItem], Field(min_length=1, max_length=8)]


class BatchRequest(ReadBudget):
    """Bound the number of unique source files, syntax trees and description analyses."""
    items: BatchItems


@dataclass
class _Slice:
    """Keep references, not copies of source text, while considering budget choices."""
    file: WorkingFile
    span: Span
    meta: dict
    description: dict | None = None
    error: str | None = None


def _check(cancelled):
    """Stop between expensive reads and before publishing results on disconnect."""
    if cancelled.is_set():
        raise StoreError('Checkout batch cancelled.', 499)


def _collect(root, graph, request, cancelled):
    """Pin all selected files before resolving call sites that may reference one another."""
    wanted = {item.nodeId for item in request.items}
    nodes = {n['id']: n for n in graph['nodes'] if n['id'] in wanted}
    files, slices, statuses = {}, {}, []
    snapshot = request.snapshotId
    for index, item in enumerate(request.items):
        _check(cancelled)
        status = dict(nodeId=item.nodeId, status='unavailable', complete=False)
        statuses.append(status)
        node = nodes.get(item.nodeId)
        if not node:
            status['reason'] = 'unknown_node'
            continue
        try:
            file, span, meta = locate(root, graph, snapshot, node, item, files)
        except StoreError as error:
            if error.status != 409:
                raise
            status['reason'] = 'source_conflict'
        except SpanError as error:
            status['reason'] = str(error)
        except (OSError, SourceError):
            status['reason'] = 'source_unavailable'
        else:
            slices[index] = _Slice(file, span, meta)
            status.update(status='deferred', sourceByteHash=meta['sourceByteHash'])

    descriptions = {}
    with reuse_checked_sources(snapshot, {k: f.source for k, f in files.items()}):
        for index, part in slices.items():
            _check(cancelled)
            item = request.items[index]
            if not item.sections:
                continue
            key = item.nodeId, tuple(item.sections)
            if key not in descriptions:
                try:
                    facts = describe_sections(root, graph, item.nodeId, snapshot, item.sections, checked=part.file)
                    # Envelope identity also applies to the nested description.
                    facts.pop('snapshotId', None)
                    descriptions[key] = facts
                except (ExecutionPathError, StoreError):
                    # An analyzer with a different anchor must not take other items down.
                    # Concurrent snapshot replacement is checked separately by the store.
                    descriptions[key] = None
            part.description = descriptions[key]
            if part.description is None:
                part.error = 'description_unavailable'
            elif part.description['selection']['unavailable']:
                part.error = 'sections_unavailable'
            if part.error:
                statuses[index]['reason'] = part.error
                statuses[index]['unavailableSections'] = (
                    part.description['selection']['unavailable'] if part.description else item.sections)
            if part.description:
                # Reserve the known limitations before selecting optional text or details.
                details = part.description
                fields = ('warning', 'unresolved', 'analysisIssue', 'omittedNotices')
                notices = {key: details[key] for key in fields if details.get(key)}
                limited = [key for key, value in (details.get('truncation') or {}).items() if value]
                if limited:
                    notices['truncated'] = limited
                if notices:
                    statuses[index]['notices'] = notices
    return nodes, statuses, slices


def _fragments(parts, rows):
    """Merge intersecting character intervals only within the same verified file."""
    groups = {}
    for index in sorted(parts):
        part = parts[index]
        groups.setdefault(part.file, []).append(index)
    fragments = []
    for file, indices in groups.items():
        start = stop = 0
        for index in sorted(indices, key=lambda i: parts[i].span.start):
            span = parts[index].span
            if span.start >= stop:
                start, stop = span.start, span.stop
                fragments.append({'file': file.source['file'], 'line': span.first, 'endLine': span.last})
            elif span.stop > stop:
                stop = span.stop
                fragments[-1]['endLine'] = span.last
            rows[index].update(fragment=len(fragments) - 1, charOffset=span.start - start,
                               charLength=span.stop - span.start)
            fragments[-1]['text'] = file.text[start:stop]
    return fragments


def _render(header, items, statuses, parts):
    """Materialize the actual JSON envelope, including all statuses and continuation costs."""
    rows = [dict(status) for status in statuses]
    for index, part in parts.items():
        row = rows[index]
        row.update(part.meta, complete=not part.error, status='partial' if part.error else 'exact')
        if part.error:
            row['reason'] = part.error
        if part.description is not None:
            row.pop('notices', None)  # The description already contains the original warnings.
            row['description'] = part.description

    deferred = [i for i, row in enumerate(rows) if row['status'] == 'deferred']
    complete = all(row['complete'] for row in rows)
    result = dict(header, items=rows, fragments=_fragments(parts, rows),
                  complete=complete, status='complete' if complete else 'partial')
    if deferred:
        result['budget'] = {
            'requiredMissing': [i for i in deferred if items[i].required],
            'retry': 'Repeat deferred items with expectedSourceHash=sourceByteHash. For a large item use '
                     'read_checkout_source with cursor and describe_checkout_node with the same sections.',
        }
    return result


def read_batch(root, graph, session, request, cancelled):
    """Reserve status space. Prefer required items, then descending priority and request order."""
    _check(cancelled)
    if not request.capacity:
        raise insufficient()
    nodes, statuses, slices = _collect(root, graph, request, cancelled)
    items = request.items
    header = scope(session, request.snapshotId, graph)
    if any(item.sections for item in items):
        header['dependencies'] = 'see_requested_sections'
    chosen = {}
    result = _render(header, items, statuses, chosen)
    if measure(result) > request.capacity:
        raise insufficient()
    order = sorted(slices, key=lambda i: (not items[i].required, -items[i].priority, i))
    missing = False
    for index in order:
        _check(cancelled)
        if missing and not items[index].required:
            break
        trial = {**chosen, index: slices[index]}
        candidate = _render(header, items, statuses, trial)
        if measure(candidate) <= request.capacity:
            chosen, result = trial, candidate
        elif items[index].required:
            missing = True
    for index, part in slices.items():
        part.file.verify(nodes[items[index].nodeId])
    _check(cancelled)
    return result
