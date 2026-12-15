"""Size-limited delivery of immutable temporary checkout assessments."""

from .code_health_record_page import health_record_page
from .mcp_response_budget import bound_list_response, json_bytes


def _compact_summary(summary: dict, budget: int) -> dict:
    """
    Retain coverage and change boundaries when file examples dominate the summary.

    Args:
        summary: Original assessment totals, including unknowns and null scores.
        budget: UTF-8 bytes reserved for summary facts before node delivery.
    Returns:
        Original summary when possible, otherwise totals without bulky examples.
    """
    if json_bytes(summary) <= budget:
        return summary
    result = {key: summary[key] for key in (
        'methodCount', 'assessedCount', 'unknownCount', 'meanHealth', 'knownMeanHealth', 'minimumHealth',
        'scopeStatus', 'componentCoverage', 'logicInventory', 'documentation', 'transparency', 'readability',
    ) if key in summary}
    organization = summary.get('organization')
    if organization:
        profile = {key: organization[key] for key in (
            'version', 'status', 'score', 'coverage', 'fileCount', 'folderCount',
            'assessedFiles', 'unknownFiles', 'scope', 'decompositionReview',
        ) if key in organization}
        result['organization'] = profile
        review = profile.get('decompositionReview')
        if review and json_bytes(result) > budget:
            trimmed = {**review, 'files': [], 'examplesTruncated': True}
            profile['decompositionReview'] = trimmed
            if trimmed.get('bridgeCandidates') and json_bytes(result) > budget:
                del trimmed['bridgeCandidates']
    if json_bytes(result) > budget:
        # Even a coverage table can grow beyond the preview. Never invent zero scores.
        result = {key: value for key, value in result.items()
                  if not isinstance(value, (dict, list)) and json_bytes(value) <= 256}
        result['metadataTruncated'] = True
    return result


def _record_calls(session_id: str, record_id: str, kind: str, offset: int) -> list[dict]:
    """Route saved evidence back to its sole owner, even for an identically named permanent map."""
    return [{'tool': 'get_checkout_code_health_record', 'arguments': {
        'sessionId': session_id, 'recordId': record_id, 'kind': kind, 'offset': offset,
    }}]


def checkout_record_page(session_id: str, record: dict | None, record_id: str, kind: str,
                         offset: int, limit: int) -> dict:
    """Reuse the bounded record reader without advertising a permanent record URL."""
    page = health_record_page(record, record_id, kind, offset, limit, '')
    page.pop('recordUrl')
    if page.get('metadataTruncated'):
        page['warning'] = 'Metadata abbreviated to fit the private record page.'
    for item in page['items']:
        if item.get('itemTruncated'):
            item['warning'] = 'Row abbreviated to fit the private record page.'
    if page['nextOffset'] is not None:
        page['nextCalls'] = _record_calls(session_id, record_id, kind, page['nextOffset'])
        page['nextCalls'][0]['arguments']['limit'] = limit
    return page


def compact_checkout_health(response: dict, *, budget: int) -> dict | None:
    """
    Deliver an ordered method preview without changing the saved assessment.

    Args:
        response: Oversized health response including project, session and snapshot.
        budget: Maximum encoded JSON bytes including the temporary session envelope.
    Returns:
        A compact response, or None if required metadata alone exceeds the budget.
        Source truncation and delivery truncation remain independent.
    """
    # Keep the stdio agent's schema import independent of the graph engine.
    from .code_health import compact_health

    nodes = response['nodes']
    page = {**response, 'nodes': []}

    # Long paths repeat in scope, hashes and examples. Reserve space for method identities.
    if json_bytes(page) > budget // 2:
        page = {key: response[key] for key in (
            'checkoutSessionId', 'temporary', 'projectId', 'snapshotId', 'assessmentId',
            'assessmentKind', 'recordKind', 'status', 'sourceMode', 'policyVersion',
            'analyzerVersion', 'createdAt', 'measuredAt', 'graphUpdatedAt', 'freshness',
            'truncated', 'behaviourVerification',
        ) if key in response}
        page['metadataTruncated'] = True
        page['summary'] = _compact_summary(response['summary'], budget // 2)

    page.update(nodes=[], responseTruncated=True, sourceScopeTruncated=bool(response.get('truncated')),
                totalStoredItems=len(nodes),
                nextCalls=_record_calls(response['checkoutSessionId'], response['assessmentId'], 'assessment', 0),
                warning='Read saved details via nextCalls. maxMethods limits the original measurement.')
    for node in nodes:
        row = compact_health(node)
        # Parameter lists and labels may contain unbounded source text.
        row.pop('documentationHealth', None)
        for key in ('id', 'label', 'kind', 'file', 'line'):
            if key in node and json_bytes(node[key]) <= 4096:
                row[key] = node[key]
        row['itemTruncated'] = True
        page['nodes'].append(row)
    # Leave space for the optional, explicitly pinned after-edit MCP recommendation.
    return bound_list_response(page, ('nodes',), flag='responseTruncated', budget=budget - 512)


def compact_checkout_plan(response: dict, *, budget: int) -> dict | None:
    """Keep the saved forecast usable when draft summaries or projections exceed the wire budget."""
    page = {key: response[key] for key in (
        'checkoutSessionId', 'temporary', 'projectId', 'baselineAssessmentId', 'planId',
        'recordKind', 'assessmentKind', 'status', 'basis', 'policyVersion', 'createdAt',
        'baselineMeasuredAt', 'truncated', 'behaviourVerification',
    ) if key in response}
    for key in ('baselineSummary', 'projectedSummary'):
        summary = response.get(key)
        page[key] = _compact_summary(summary, budget // 6) if summary is not None else None
    page['assumptions'] = [{'rule': item['rule']} for item in response.get('assumptions', [])]
    freshness = response.get('baselineFreshness', {})
    if json_bytes(freshness) <= budget // 8:
        page['baselineFreshness'] = freshness
    else:
        page['baselineFreshnessCounts'] = {status: sum(value == status for value in freshness.values())
                                           for status in ('current', 'changed', 'unavailable')}
    page.update(responseTruncated=True, metadataTruncated=True, totalStoredItems=len(response['projections']),
                sourceScopeTruncated=bool(response.get('truncated')), projections=[],
                nextCalls=_record_calls(response['checkoutSessionId'], response['planId'], 'plan', 0),
                warning='Forecast preview only. Read saved projections via nextCalls.')
    for item in response['projections']:
        row = {key: item[key] for key in (
            'identity', 'scoreRange', 'beforeScore', 'transparencyRange', 'analysisStatus', 'basis',
        ) if key in item}
        row['itemTruncated'] = True
        page['projections'].append(row)
    return bound_list_response(page, ('projections',), flag='responseTruncated', budget=budget)
