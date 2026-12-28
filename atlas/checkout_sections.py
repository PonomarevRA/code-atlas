"""Opt-in description projection. Keep the original field paths and uncertainty."""

from typing import Annotated, Literal, get_args

from pydantic import Field

from .checkout_source import WorkingFile, analysis_summary, conflict
from .checkout_spans import SpanError
from .node_description import build_node_description
from .source_provenance import source_provenance
from .source_viewer import SourceError, reuse_checked_sources

Section = Literal['signature', 'documentation', 'incoming', 'outgoing', 'callSites',
                  'branches', 'types', 'complexity', 'health', 'analyzers']
Sections = Annotated[list[Section], Field(min_length=1, max_length=len(get_args(Section)))]

_FIELDS = {
    'signature': ('signature', 'parameters', 'returnType', 'callableFacts', 'attributeFacts'),
    'documentation': ('documentation', 'comment', 'commentScope', 'commentSource'),
    'callSites': ('incomingCallSites', 'events', 'logSites'),
    'branches': ('controlFlow', 'methodFlow', 'astExploration'),
    'types': ('typeContext', 'parameterFacts', 'memberFacts', 'fieldFacts'),
    'complexity': ('complexity',),
    'health': ('health', 'readabilityRecommendations'),
    'analyzers': ('analysisContext', 'analysisFacts', 'flowProvider', 'codeProjectFacts',
                  'project', 'infrastructure', 'infrastructureTotal', 'infrastructureScope',
                  'testFacts', 'testContainerFacts', 'dataFacts', 'entrypointFacts', 'htmlFacts', 'semanticFacts'),
}
_RESTRICTED = {key for keys in _FIELDS.values() for key in keys} | {'calls'}
_NOTICE = {'warning', 'warnings', 'error', 'errors', 'unresolved', 'unsupported', 'limited',
           'diUnresolvedCount', 'ambiguous',
           'limitations', 'truncated', 'partial', 'unavailable', 'missing'}


def _notices(value, path, notices):
    """Retain limitations even inside omitted records, without duplicating the whole records."""
    if isinstance(value, dict):
        for name, child in value.items():
            field = f'{path}.{name}'
            if name in _NOTICE or name.endswith('Truncated'):
                if child:
                    notices[field] = child
            elif name in ('runtimeSelectionKnown', 'signatureKnown') and child is False:
                notices[field] = False
            elif name == 'confidence' and child in ('unknown', 'candidate', 'ambiguous'):
                notices[field] = child
            elif name == 'status' and child in ('partial', 'error', 'failed', 'unknown', 'unavailable', 'unresolved'):
                notices[field] = child
            else:
                _notices(child, field, notices)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _notices(child, f'{path}.{index}', notices)


def _available(details, section, keys):
    """A placeholder produced after a source failure is not a usable fact."""
    if section == 'signature':
        return bool(details.get('signature') or (details.get('callableFacts') or {}).get('signature'))
    if section in ('health', 'complexity'):
        facts = details.get(section)
        return bool(facts) and facts.get('status') not in ('unavailable', 'failed', 'not-applicable', 'unknown')
    if section == 'types':
        return bool(details.get('typeContext') or details.get('memberFacts') or details.get('fieldFacts')
                    or (details.get('parameterFacts') or {}).get('parameters'))
    if section in ('branches', 'documentation', 'callSites'):
        if details.get('sourceStatus') in ('failed', 'unavailable', 'unresolved'):
            return section == 'callSites' and bool(details.get('incomingCallSites'))
    return any(details.get(key) is not None for key in keys)


def select_sections(details: dict, sections: list[Section]) -> dict:
    """Project after analysis. Missing evidence differs from a known, empty list."""
    requested = list(dict.fromkeys(sections))
    selected = {key: value for key, value in details.items() if key not in _RESTRICTED}
    missing = []
    for section in requested:
        if section in ('incoming', 'outgoing'):
            calls = details.get('calls') or {}
            if section in calls:
                selected.setdefault('calls', {})[section] = calls[section]
            else:
                missing.append(section)
            continue
        keys = _FIELDS[section]
        if not _available(details, section, keys):
            missing.append(section)
        for key in keys:
            if key in details:
                selected[key] = details[key]

    notices = {}
    for name, value in details.items():
        if name not in selected:
            _notices(value, name, notices)
    for direction, edges in (details.get('calls') or {}).items():
        if 'calls' in selected and direction not in requested:
            _notices(edges, 'calls.' + direction, notices)
    if notices:
        selected['omittedNotices'] = notices
    context = details.get('analysisContext')
    if context and 'analyzers' not in requested:
        fields = ('version', 'fingerprint', 'status', 'truncated')
        selected['analysisContext'] = {k: context[k] for k in fields if k in context}
    selected['selection'] = {
        'version': 1, 'sections': requested, 'unavailable': missing,
        'omitted': [name for name in get_args(Section) if name not in requested],
        'fetch': 'describe_checkout_node with the same IDs, new sections and no cursor',
        'runtime': 'unknown',
    }
    return selected


def _validate_anchor(file, node, details):
    """Never allow the broader legacy name lookup to substitute a different parsed method."""
    if details.get('sourceStatus') != 'parsed' or details.get('kind') not in ('method', 'function', 'class'):
        return
    try:
        span = file.locate(node, False)
    except SpanError as error:
        if str(error) == 'unsupported_language':
            # Other description providers have no exact reader yet. Require a matching locator.
            if node.get('line') and details.get('line') == node['line']:
                return
        raise conflict() from error
    if not span.first <= (details.get('line') or 0) <= span.last or details.get('endLine') != span.last:
        raise conflict()


def describe_sections(root, graph, node_id, snapshot, sections, *, checked=None):
    """Reject stale targets even if an analyzer could find a same-named declaration."""
    node = next((n for n in reversed(graph['nodes']) if n['id'] == node_id), None)
    file = checked
    if file is None and node and node.get('kind') not in ('external', 'analysis-error'):
        try:
            file = WorkingFile(root, node, snapshot)
        except (SourceError, OSError):
            # The legacy builder can still report missing source and graph-only facts.
            file = None
    if file:
        provenance = source_provenance(graph, node, file.source, snapshot)
        if provenance['status'] == 'changed' or provenance['reason'] == 'captured-hash-conflict':
            raise conflict()

    def build():
        """Project assignment is expensive and contributes only to analyzer details."""
        return build_node_description(root, graph, node_id, snapshot, infer_project='analyzers' in sections)

    if file and checked is None:
        with reuse_checked_sources(snapshot, {(file.root, file.relative): file.source}):
            details = build()
    else:
        details = build()
    if details.get('sourceByteHash') and (not file or details['sourceByteHash'] != file.source['sourceByteHash']):
        raise conflict()
    if file:
        _validate_anchor(file, node, details)
    result = select_sections(details, sections)
    result['selection']['analysis'] = analysis_summary(graph)
    if file:
        file.verify(node)
    return result
