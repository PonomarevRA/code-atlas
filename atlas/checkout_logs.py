"""Link a single diagnostic identifier or JSON event to verified sites in a pinned private graph."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .analysis_diagnostics import diagnostic_summary
from .checkout_coverage import local_coverage
from .checkout_spans import SpanError
from .log_candidates import ChangedSource, LANGUAGES, candidates_for, normalize, verified_bytes
from .log_sites import syntax_sites
from .source_viewer import SourceError
from .store import StoreError


class LogQuery(BaseModel):
    """Bound untrusted event input. Filesystem paths and filters are never accepted as instructions."""
    model_config = ConfigDict(extra='forbid')
    snapshotId: str = Field(min_length=1, max_length=128)
    query: str = Field(min_length=1, max_length=4096)
    limit: int = Field(default=8, ge=1, le=16, strict=True)
    offset: int = Field(default=0, ge=0, le=2048, strict=True)


def _exception_name(name):
    """Accept a qualified class name, never arbitrary text ending with an error-like suffix."""
    if not isinstance(name, str) or len(name) > 128 or not name.endswith(('Error', 'Exception', 'Failure')):
        return None
    parts = name.split('.')
    return parts[-1] if all(part.isidentifier() for part in parts) else None


def _term(raw):
    """Ignore arbitrary JSON payload fields, including file hints and request contents."""
    value = raw.strip()
    field = 'text'
    reason = None
    if value.startswith('{'):
        try:
            event = json.loads(value)
        except (ValueError, RecursionError) as exc:
            raise StoreError('Expected one JSON event or a short literal.', 422) from exc
        for key in ('exception', 'errorType', 'reason'):
            reason = _exception_name(event.get(key))
            if reason:
                break
        for key in ('event', 'stage', 'exception', 'errorType', 'message', 'reason'):
            item = event.get(key)
            if isinstance(item, str) and item.strip():
                value, field = item.strip(), key
                break
        else:
            raise StoreError('Provide an event, stage, exception, errorType, message or reason.', 422)
    if field in ('text', 'exception', 'errorType', 'reason'):
        value = _exception_name(value) or value
    if not 2 <= len(value) <= 256 or not any(c.isalnum() for c in value):
        raise StoreError('Supply a literal or exception name of 2 to 256 characters.', 422)
    return normalize(value), field, reason


def _node_for(nodes, site):
    """Bind the declaration by both name and source line. Ambiguity retains a file anchor."""
    matches = []
    anchor = None
    for node in nodes:
        if node.get('kind') == 'file':
            anchor = node
        elif site.get('owner') and node.get('kind') in ('function', 'method', 'class', 'constructor'):
            name = node.get('name') or node.get('label', '').split('(')[0].split('.')[-1]
            if name == site['owner'] and node.get('line') in (site['ownerLine'], site.get('declarationLine', -1)):
                matches.append(node)
    if len(matches) == 1:
        return matches[0], 'declaration'
    return anchor, 'file'


def _confirmed_sites(root, hashes, path, needle, gaps, reason):
    """Reject stale, unreadable and malformed candidates without exposing their contents."""
    try:
        data = verified_bytes(root, path, hashes[path])
        for index, site in enumerate(syntax_sites(path, data, needle, reason)):
            if index >= 32:
                gaps['siteBudget'] += 1
                break
            yield site
    except ChangedSource:
        gaps['changed'] += 1
    except SpanError as exc:
        gaps[str(exc)] += 1
    except (ValueError, SourceError, OSError, SyntaxError, RecursionError, OverflowError):
        gaps['unavailable'] += 1


def _rank(site):
    """Prefer event emitters and throws over bare literals, then source over tests."""
    test = bool({'test', 'tests', '__tests__'} & set(Path(site['file']).parts))
    return (site['matchKind'] != 'event', test, 'raiseLine' not in site, site['file'], site['matchLine'])


def trace_log(root, graph, snapshot, query, limit, offset=0):
    """Resolve direct evidence only. Runtime causes require logs and are never inferred from a name."""
    needle, field, reason = _term(query)
    metadata = graph.get('metadata', {})
    hashes = metadata.get('sourceFileHashes') or {}
    summary = diagnostic_summary(graph)
    gaps = Counter()
    files = []
    eligible = 0
    stale = []
    if hashes:
        index = candidates_for(root, snapshot, hashes)
        files = index.candidates(needle)
        gaps.update(index.gaps)
        eligible = index.eligible
    else:
        gaps['missingManifest'] += 1
    if len(files) > 64:
        gaps['candidateBudget'] += len(files) - 64
    selected = set(files[:64])
    by_file = defaultdict(list)
    if selected:
        for node in graph['nodes']:
            if node.get('file') in selected:
                by_file[node['file']].append(node)
    sites = []
    for path in files[:64]:
        before = gaps['changed']
        for site in _confirmed_sites(root, hashes, path, needle, gaps, reason):
            node, binding = _node_for(by_file[path], site)
            if node is None:
                gaps['noAnchor'] += 1
                continue
            for lead in site.get('possibleCauses', ()):
                target, kind = _node_for(by_file[path], lead)
                if kind == 'declaration':
                    lead['nodeId'] = target['id']
            sites.append(dict(site, id=node['id'], label=node.get('label'), kind=node['kind'],
                              file=path, line=node.get('line'), binding=binding, sourceByteHash=hashes[path],
                              matchReason='source-literal' if site['matchKind'] != 'exception' else 'exception-type'))
        if gaps['changed'] > before and len(stale) < 5:
            stale.append(path)
    sites.sort(key=_rank)
    page = sites[offset:offset + limit]
    following = offset + limit if offset + limit < len(sites) else None
    summary['coverage']['local'] = local_coverage(root, metadata, (s['file'] for s in page))
    info = dict(field=field, scope='verified syntax in snapshot files', runtimeVerified=False,
                extensions=sorted(LANGUAGES), eligibleFiles=eligible, candidateFiles=len(files),
                limitations=dict(gaps), changedFiles=stale, normalizedSeparators=True)
    if reason:
        info['causeScope'] = 'Possible Python causes only, within try and one local call. Not exhaustive.'
    return dict(summary, snapshotId=snapshot, nodes=page, total=len(sites), offset=offset,
                nextOffset=following, truncated=bool(gaps) or following is not None, literalSearch=info)


def search_logs(entry, snapshot, query, limit, offset=0):
    """Use the interactive view under the existing checkout lease without caching a live answer."""
    def read(root, graph):
        """Verify against the pinned revision selected by the store."""
        return trace_log(root, graph, snapshot, query, limit, offset)
    fingerprint = sha256(query.encode('utf-8', 'surrogatepass')).digest()
    return entry.store._read_snapshot_analysis(entry.project_id, snapshot, read,
                                               description=('log', None, fingerprint, limit, offset))


def on_symbol_miss(entry, result, query, limit):
    """Use a bounded secondary lookup for log-like misses. Never displace symbol matches."""
    value = query.strip()
    if result.get('total') != 0 or not 3 <= len(value) <= 256 or value.startswith('{'):
        return
    if not any(c.isalnum() for c in value):
        return
    if not any(c in value for c in '_- ') and not value.endswith(('Error', 'Exception', 'Failure')):
        return
    evidence = search_logs(entry, result['snapshotId'], value, min(limit, 16))
    result['literalSearch'] = evidence['literalSearch']
    result.setdefault('coverage', {})['local'] = evidence['coverage']['local']
    result['truncated'] = result.get('truncated', False) or evidence['truncated']
    if evidence['nodes']:
        result.update(nodes=evidence['nodes'], total=evidence['total'])
