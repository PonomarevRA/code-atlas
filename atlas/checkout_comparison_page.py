"""Private, read-only comparison pages derived from the same immutable measurements."""

from typing import Literal, get_args

from pydantic import Field, model_validator

from .checkout_health_page import _compact_summary
from .code_health_models import HealthCompareQuery
from .mcp_response_budget import json_bytes

DetailSection = Literal['changes', 'findings', 'planComparison', 'ambiguousIdentities']


class CheckoutComparison(HealthCompareQuery):
    """Select a section within a checkout comparison without changing permanent project APIs."""
    detailSection: DetailSection | None = None
    offset: int = Field(default=0, strict=True, ge=0, le=100_000)

    @model_validator(mode='after')
    def require_section(self):
        """A nonzero offset is meaningful only within one ordered section."""
        if self.offset and not self.detailSection:
            raise ValueError('Specify detailSection when requesting a comparison offset.')
        return self


def _continuation(session_id: str, query: CheckoutComparison, section: str, offset: int) -> dict:
    """Preserve exact renames and optional forecast across independent page requests."""
    args = {'sessionId': session_id, 'beforeAssessmentId': query.beforeAssessmentId,
            'afterAssessmentId': query.afterAssessmentId, 'detailSection': section, 'offset': offset}
    if query.planId:
        args['planId'] = query.planId
    if query.identityMap:
        args['identityMap'] = query.identityMap
    return {'tool': 'compare_checkout_code_health', 'arguments': args}


def _preview(item):
    """Keep ordered, complete identities and measured deltas, avoiding large evidence payloads."""
    if json_bytes(item) <= 1024:
        return item
    if not isinstance(item, dict):
        return {'itemTruncated': True}
    row = {'itemTruncated': True}
    for key in ('identity', 'afterIdentity', 'kind', 'before', 'after', 'delta', 'expected',
                'actual', 'withinRange', 'code', 'severity', 'file', 'line', 'message'):
        if key in item and json_bytes(item[key]) <= 512:
            row[key] = item[key]
    return row


def comparison_page(response: dict, query: CheckoutComparison, *, budget: int) -> dict:
    """Deliver totals and previews or page one explicit detail section within the JSON budget.

    All counts describe saved assessments only. Renames can be large, so pagination
    advertises one directly executable call at a time; section names remain visible.
    """
    sections = [key for key in get_args(DetailSection) if key in response]
    page = {key: value for key, value in response.items() if key not in sections}
    for key in ('beforeSummary', 'afterSummary'):
        page[key] = _compact_summary(response[key], budget // 6)
    page['sectionCounts'] = {key: len(response[key]) for key in sections}
    page['metadataTruncated'] = any(page[key] is not response[key] for key in ('beforeSummary', 'afterSummary'))
    page['responseTruncated'] = True
    page['nextCalls'] = []
    section = query.detailSection
    session_id = response['checkoutSessionId']
    if section is None:
        page['warning'] = 'Comparison preview. Repeat with detailSection from sectionCounts and the same IDs and identityMap.'
        for key in sections:
            values = response[key]
            if values and not page['nextCalls']:
                page['nextCalls'].append(_continuation(session_id, query, key, 0))
            page[key] = [_preview(item) for item in values[:3]]
        return page

    values = response.get(section, [])
    page.update(itemSection=section, offset=query.offset, items=[], nextOffset=None)
    continuation = _continuation(session_id, query, section, query.offset)
    # Allow for delimiters, the final offset and continuation metadata.
    remaining = budget - json_bytes(page) - json_bytes(continuation) - 128
    for item in values[query.offset:query.offset + 20]:
        size = json_bytes(item)
        if size > remaining:
            if not page['items']:
                page['items'].append(_preview(item))
            break
        page['items'].append(item)
        remaining -= size + 2
    following = query.offset + len(page['items'])
    if following < len(values):
        page['nextOffset'] = following
        page['nextCalls'].append(_continuation(session_id, query, section, following))
    return page
