"""Bounded block search inputs for large snapshots. Never retain the full graph."""

import json
import zlib
from dataclasses import dataclass

from .agent_views import ranked_page, searchable_coordinates
from .search_relevance import caption_matches
from .analysis_facts import searchable_fact_strings
from .fact_search_index import MAX_FACT_INDEX_BYTES


MAX_ROWS = 200_000
BLOCK_ROWS = 256
MAX_BLOCKS = (MAX_ROWS + BLOCK_ROWS - 1) // BLOCK_ROWS
MAX_BLOCK_COORDINATES = 4 * 1024 * 1024
MAX_BLOCK_TERMS = 1024 * 1024
MAX_JSON_BYTES = 64 * 1024 * 1024
MAX_PACKED_BYTES = 6 * 1024 * 1024


def _inflate(block, maximum):
    """Bound each decoded frame including disk cache reads, rejecting trailing or incomplete streams."""
    stream = zlib.decompressobj()
    try:
        data = stream.decompress(block, maximum + 1)
    except zlib.error as error:
        raise ValueError('Corrupt compact search block') from error
    if len(data) > maximum or not stream.eof or stream.unused_data or stream.unconsumed_tail:
        raise ValueError('Invalid compact search block')
    return data


def _row(node):
    """Keep lexical coordinates and only the extra fields used for captions and route hints."""
    row = {key: node[key] for key in ('id', 'label', 'kind', 'file', 'source_file', 'line') if key in node}
    if node.get('kind') == 'markup':
        row['htmlFacts'] = {'tag': node.get('htmlFacts', {}).get('tag')}
    entries = node.get('entrypointFacts')
    if isinstance(entries, list):
        row['entrypointFacts'] = [
            {'kind': 'http', 'route': item.get('route')} for item in entries[:20]
            if isinstance(item, dict) and item.get('kind') == 'http'
        ]
    return row


@dataclass(frozen=True)
class SearchBlock:
    """Compressed coordinates and a case-folded filter aligned with the same slice of nodes."""

    rows: bytes | memoryview
    terms: bytes | memoryview
    has_controls: bool

    def coordinates(self):
        """Decode coordinates only for selected blocks and enforce their row limit."""
        rows = json.loads(_inflate(self.rows, MAX_BLOCK_COORDINATES))
        if not isinstance(rows, list) or not 1 <= len(rows) <= BLOCK_ROWS:
            raise ValueError('Invalid coordinate count')
        return rows


def _terms(window):
    """Bound even highly compressible facts before joining up to 256 rows."""
    block = bytearray()
    for node in window:
        # Neither delimiter occurs in UTF-8. Substrings cannot cross facts or nodes.
        if block:
            block.append(254)
        block.extend(searchable_coordinates(node).encode('utf-8', 'surrogatepass'))
        for value in searchable_fact_strings(node):
            block.append(255)
            block.extend(value.encode('utf-8', 'surrogatepass'))
            if len(block) > MAX_BLOCK_TERMS:
                return None
        if len(block) > MAX_BLOCK_TERMS:
            return None
    return zlib.compress(block, 1)


@dataclass(frozen=True)
class CompactSearchIndex:
    """Bounded projection for one immutable snapshot and its overlay revisions."""

    identity: tuple
    header: bytes | memoryview
    blocks: tuple

    def _controls(self):
        """Pass only potential markup controls to the cross-block caption matcher."""
        for block in self.blocks:
            if block.has_controls:
                yield from block.coordinates()

    def _candidates(self, needle, excluded, captions, aliases):
        """Stream a single decoded block at a time, including nonlexical UI matches."""
        for block in self.blocks:
            include_ui = block.has_controls and (captions or aliases)
            folded = _inflate(block.terms, MAX_BLOCK_TERMS) if needle else b''
            if needle not in folded and not include_ui:
                continue
            rows = block.coordinates()
            fields = folded.split(b'\xfe', BLOCK_ROWS) if needle else [b''] * len(rows)
            for row, text in zip(rows, fields, strict=True):
                if str(row.get('kind', '')).casefold() in excluded:
                    continue
                hit = needle in text
                if hit or include_ui:
                    yield row, hit

    def search(self, query, limit, excluded):
        """Apply the shared ranking to candidate blocks, including UI hints from other files."""
        needle = query.strip().casefold()
        kinds = {kind.casefold() for kind in excluded or ()}
        graph = {'metadata': json.loads(_inflate(self.header, MAX_JSON_BYTES)), 'nodes': self._controls()}
        captions, aliases = caption_matches(graph, needle, kinds, set())
        encoded = needle.encode('utf-8', 'surrogatepass')
        candidates = self._candidates(encoded, kinds, captions, aliases)
        return ranked_page(graph, needle, limit, captions, aliases, candidates)


def build_compact_index(identity, graph):
    """Admit all blocks or fall back to full search. Never silently omit a suffix of the map."""
    nodes = graph['nodes']
    if len(nodes) > MAX_ROWS:
        return None
    metadata = graph['metadata']
    header = {key: metadata[key] for key in ('snapshotId', 'htmlPreviewText', 'analysisDiagnostics',
                                              'analysisMods') if key in metadata}
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(',', ':'))
    raw = encoder.encode(header).encode()
    size = len(raw)
    packed = zlib.compress(raw, 1)
    if size > MAX_JSON_BYTES or len(packed) > MAX_PACKED_BYTES:
        return None
    row_size, term_size = len(packed), 0
    blocks = []
    captions = header.get('htmlPreviewText') or {}
    caption_ids = {key for values in captions.values() if isinstance(values, dict) for key in values}
    for start in range(0, len(nodes), BLOCK_ROWS):
        window = nodes[start:start + BLOCK_ROWS]
        rows = [_row(node) for node in window]
        raw = encoder.encode(rows).encode()
        size += len(raw)
        if size > MAX_JSON_BYTES or len(raw) > MAX_BLOCK_COORDINATES:
            return None
        coordinates = zlib.compress(raw, 1)
        folded = _terms(window)
        if folded is None:
            return None
        row_size += len(coordinates)
        term_size += len(folded)
        if row_size > MAX_PACKED_BYTES or term_size > MAX_FACT_INDEX_BYTES:
            return None
        controls = bool(captions) and any(
            row.get('id') in caption_ids or row.get('entrypointFacts') for row in rows)
        blocks.append(SearchBlock(coordinates, folded, controls))
    return CompactSearchIndex(identity, packed, tuple(blocks))
