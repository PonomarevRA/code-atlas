"""Paginate node details when the legacy response exceeds the checkout budget."""

from hashlib import sha256
from hmac import compare_digest
import json

from .mcp_response_budget import MCP_RESPONSE_BYTES, json_bytes

DETAIL_BYTES = 12_000
PAGE_BYTES = MCP_RESPONSE_BYTES - 4_000
CURSOR_PATTERN = r'^[a-f0-9]{64}\.[1-9][0-9]{0,8}$'

IDENTITY_FIELDS = ('nodeId', 'snapshotId', 'label', 'kind', 'file', 'line', 'endLine',
                   'sourceKind', 'sourceStatus', 'sourceHash', 'sourceByteHash',
                   'sourceProvenance', 'analysisStatus', 'factualSummary', 'counts',
                   'truncation', 'warning')
DETAIL_ORDER = ('calls', 'incomingCallSites', 'readabilityRecommendations', 'controlFlow',
                'methodFlow', 'events')
READ_TIMESTAMPS = ('sourceReadAt', 'currentReadAt')


class DescriptionCursorError(ValueError):
    """The requested continuation belongs to different details or has ended."""


def _stable_details(details: dict) -> dict:
    """Drop current read timestamps in paged mode; the actual source hashes remain."""
    stable = {key: value for key, value in details.items() if key not in READ_TIMESTAMPS}
    provenance = stable.get('sourceProvenance')
    if isinstance(provenance, dict):
        stable['sourceProvenance'] = {key: value for key, value in provenance.items()
                                      if key not in READ_TIMESTAMPS}
    return stable


def _rows(path: list, value):
    """Keep whole values where possible; split strings by Unicode character range."""
    if isinstance(value, str) and len(value) > 2_000 and json_bytes(value) > DETAIL_BYTES:
        for index in range(0, len(value), 2_000):
            yield {'path': path, 'textOffset': index, 'textLength': len(value),
                   'text': value[index:index + 2_000]}
        return
    if isinstance(value, dict) and json_bytes(value) > DETAIL_BYTES:
        for key, item in sorted(value.items()):
            yield from _rows([*path, key], item)
    elif isinstance(value, list) and json_bytes(value) > DETAIL_BYTES:
        for index, item in enumerate(value):
            yield from _rows([*path, index], item)
    else:
        yield {'path': path, 'value': value}


def _checksum(digest, offset, selected):
    """Bind selected pages to their offset, preserving the legacy checksum unchanged."""
    if not selected:
        return digest
    return sha256(f'sections-v1:{digest}:{offset}'.encode()).hexdigest()


def _cursor_offset(cursor: str | None, digest: str, total: int, selected=False) -> int:
    """Check the cursor against this session, snapshot, node and current source bytes."""
    if cursor is None:
        return 0
    checksum, offset = cursor.split('.', 1)
    number = int(offset)
    if not compare_digest(checksum, _checksum(digest, number, selected)) or number >= total:
        raise DescriptionCursorError('Порция описания устарела. Запросите текущий снимок или начните без cursor.')
    return number


def checkout_description_page(details: dict, session_id: str, snapshot_id: str, node_id: str,
                              cursor: str | None = None, limit: int = 12) -> dict:
    """Preserve small legacy descriptions and return reconstructible pages for large ones."""
    scope = {'checkoutSessionId': session_id, 'temporary': True}
    full = {**scope, **details}
    if cursor is None and json_bytes(full) <= MCP_RESPONSE_BYTES:
        return full
    stable = _stable_details(details)
    serialized = json.dumps([session_id, snapshot_id, node_id, stable], ensure_ascii=False,
                            sort_keys=True, separators=(',', ':'))
    digest = sha256(serialized.encode('utf-8')).hexdigest()
    # The selection (including its schema version) participates in the digest above.
    identity = IDENTITY_FIELDS
    if 'selection' in stable:
        identity += ('selection', 'analyzerVersion', 'unresolved', 'analysisIssue')
    summary = {key: stable[key] for key in identity
               if key in stable and json_bytes(stable[key]) <= 2_500}
    summary.update(nodeId=node_id, snapshotId=snapshot_id)
    keys = [key for key in DETAIL_ORDER if key in stable]
    keys.extend(sorted(stable.keys() - set(keys)))
    records = [row for key in keys if key not in summary for row in _rows([key], stable[key])]
    selected = 'selection' in stable
    offset = _cursor_offset(cursor, digest, len(records), selected)
    page = []
    projection = {'mode': 'paged', 'offset': offset, 'totalDetails': len(records), 'nextCursor': None}
    response = {**scope, **summary, 'truncated': True, 'projection': projection, 'details': page}
    size = json_bytes(response)
    for row in records[offset:offset + limit]:
        row_size = json_bytes(row) + (2 if page else 0)
        if size + row_size > PAGE_BYTES:
            break
        page.append(row)
        size += row_size
    next_offset = offset + len(page)
    if not page and next_offset < len(records):
        raise DescriptionCursorError('Поле описания превышает бюджет страницы; сузьте чтение до файла.')
    if next_offset < len(records):
        projection['nextCursor'] = f'{_checksum(digest, next_offset, selected)}.{next_offset}'
    projection['detailsRemaining'] = next_offset < len(records)
    return response
