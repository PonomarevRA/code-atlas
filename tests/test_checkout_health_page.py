"""Private health delivery keeps source coverage independent of the wire budget."""

import pytest

from atlas.checkout_health_page import compact_checkout_health
from atlas.mcp_response_budget import json_bytes
from test_checkout_maps_api import private_api


@pytest.mark.parametrize('limit', [1, 9, 12])
def test_private_health_preserves_measurement(private_api, limit):
    """
    Return small assessments verbatim and preserve identities in oversized previews.

    Args:
        private_api: Isolated HTTP client, session manager and writable source fixture.
        limit: One method fits, nine truncate the source, twelve cover all declarations.
    """
    client, manager, _, source, _, sid, snapshot = private_api
    functions = []
    for index in range(6):
        functions.append(f'def task_{index}():\n    return helper_{index}()\n')
        functions.append(f'def helper_{index}():\n    return service.read({index})\n')
    (source / 'service.py').write_text('\n'.join(functions))
    response = client.post(f'/api/checkout-sessions/{sid}/health', json={
        'snapshotId': snapshot, 'sourceMode': 'working-tree', 'files': ['service.py'], 'maxMethods': limit,
    })
    assert response.status_code == 200, response.text
    page = response.json()
    assert len(response.content) <= 64_000 and json_bytes(page) <= 64_000
    assert page['checkoutSessionId'] == sid and page['temporary'] is True
    assert page['snapshotId'] == snapshot
    entry = manager.entries[sid]
    original = entry.health.records.read(entry.project_id, page['assessmentId'])
    if limit == 1:
        assert page == {'checkoutSessionId': sid, 'temporary': True, **original}
        return

    assert json_bytes(original) > 64_000
    assert page['responseTruncated'] is True
    assert page['sourceScopeTruncated'] == page['truncated'] == (limit < 12)
    assert page['status'] == original['status']
    assert page['summary'] == original['summary']
    assert page['summary']['organization']['decompositionReview']['files']
    assert page['summary']['unknownCount'] > 0
    assert page['totalStoredItems'] == len(page['nodes']) == limit
    assert 'maxMethods' in page['warning'] and 'recordUrl' not in page
    for row, full in zip(page['nodes'], original['nodes'], strict=True):
        assert row['healthIdentity'] == full['healthIdentity']
        assert row['id'] == full['id'] and row['line'] == full['line']
        assert row['health']['score'] is None and row['health']['unknownReasons']
        assert row['itemTruncated'] and 'complexity' not in row and 'complexity' in full


@pytest.mark.parametrize('field', ['files', 'bridgeCandidates'])
def test_private_health_bounds_unicode_and_large_examples(field):
    """
    Preserve aggregate uncertainty and whole identities when even the summary overflows.
    """
    large = 'ёж\n' * 20_000
    review = {'status': 'partial', 'mergeRisk': 'unknown', field: [{'file': large}]}
    coverage = {'local': {'complete': 0, 'unknown': 1, 'total': 1}}
    organization = {'coverage': coverage, 'decompositionReview': review, 'files': [large]}
    nodes = [{'healthIdentity': str(i), 'label': 'ф' * 900, 'line': i} for i in range(120)]
    response = {'checkoutSessionId': 'a' * 32, 'temporary': True, 'assessmentId': 'b' * 32,
                'snapshotId': 'c' * 32, 'status': 'partial', 'truncated': True,
                'summary': {'organization': organization, 'unknownCount': 120},
                'nodes': nodes, 'warnings': [large]}
    page = compact_checkout_health(response, budget=64_000)
    assert json_bytes(page) <= 64_000
    assert page['metadataTruncated'] and page['responseTruncated'] and page['sourceScopeTruncated']
    assert page['summary']['unknownCount'] == 120
    assert page['summary']['organization']['coverage'] == coverage
    assert page['summary']['organization']['decompositionReview'] == {
        'status': 'partial', 'mergeRisk': 'unknown', 'files': [], 'examplesTruncated': True,
    }
    assert 0 < len(page['nodes']) < page['totalStoredItems'] == len(nodes)
    assert [row['healthIdentity'] for row in page['nodes']] == [str(i) for i in range(len(page['nodes']))]
    assert review[field] == [{'file': large}] and response['warnings'] == [large]
