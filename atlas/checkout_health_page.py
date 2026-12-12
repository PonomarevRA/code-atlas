"""Size-limited delivery of immutable temporary checkout assessments."""

from .code_health import compact_health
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
        'methodCount', 'assessedCount', 'unknownCount', 'meanHealth', 'minimumHealth',
        'scopeStatus', 'componentCoverage', 'logicInventory', 'documentation',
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
            profile['decompositionReview'] = {**review, 'files': [], 'examplesTruncated': True}
    return result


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
                warning='Method details omitted. Narrow files or reduce maxMethods for more detail.')
    for node in nodes:
        row = compact_health(node)
        # Parameter lists and labels may contain unbounded source text.
        row.pop('documentationHealth', None)
        for key in ('id', 'label', 'kind', 'file', 'line'):
            if key in node and json_bytes(node[key]) <= 4096:
                row[key] = node[key]
        row['itemTruncated'] = True
        page['nodes'].append(row)
    return bound_list_response(page, ('nodes',), flag='responseTruncated', budget=budget)
