"""One architecture model for native/browser views and bounded permanent/checkout MCP reads."""
from collections import Counter
from hashlib import sha256
import json
from typing import Literal
from pydantic import Field

from .api_models import FederationInput
from .architecture_enrichment import enrich_architecture
from .architecture_cache import cached_overview
from .mcp_response_budget import bound_list_response
from .store import StoreError
from .system_federation import build_federated_architecture


class ArchitectureOverviewInput(FederationInput):
    """Select a pinned overview page; revision prevents mixed working-tree continuations."""
    collection: Literal['nodes', 'edges', 'issues'] = 'nodes'
    query: str = Field(default='', max_length=500)
    offset: int = Field(default=0, ge=0, le=100000, strict=True)
    limit: int = Field(default=20, ge=1, le=20, strict=True)
    codeOffset: int = Field(default=0, ge=0, le=100000, strict=True)
    expectedCodeRevision: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    expectedRevision: str | None = Field(default=None, min_length=1, max_length=128)


def build_overview(snapshots: list[dict], snapshot_id: str, visited: list[str],
                   primary_id: str, discovery='full', *, federation_builder=build_federated_architecture,
                   enricher=enrich_architecture, adapter_revision=None, code_offset=0, expected_code_revision=None) -> dict:
    """Reuse immutable source-bound overviews; cache hits never imply runtime observations."""
    if (code_offset or expected_code_revision) and discovery != 'full':
        raise StoreError('Code continuation requires discovery=full.', 400)
    if code_offset and not expected_code_revision:
        raise StoreError('Code continuation requires expectedCodeRevision.', 400)
    def build():
        """Keep repository scopes and primary visits in one shared cold computation."""
        return _build_overview(snapshots, snapshot_id, visited, primary_id, discovery,
                               federation_builder=federation_builder, enricher=enricher,
                               code_offset=code_offset, expected_code_revision=expected_code_revision)
    identity = (snapshot_id, primary_id, tuple(sorted(set(visited))), id(federation_builder), id(enricher), adapter_revision, code_offset, expected_code_revision)
    return cached_overview(snapshots, discovery, identity, build)


def _build_overview(snapshots: list[dict], snapshot_id: str, visited: list[str],
                    primary_id: str, discovery: str, *, federation_builder, enricher, code_offset=0, expected_code_revision=None) -> dict:
    """Enrich explicit repositories independently; callers receive a read-only shared DTO."""
    result = federation_builder(snapshots, snapshot_id)
    discovery_by_repository, primary_exploration = [], None
    for repository in snapshots:
        visits = visited if repository['id'] == primary_id else []
        if repository['id'] == primary_id and (code_offset or expected_code_revision):
            from .infrastructure.index import infrastructure_index

            def page_index(root, graph, snapshot):
                """Read one source-fenced page; other repositories retain their default scope."""
                return infrastructure_index(root, graph, snapshot, file_offset=code_offset,
                                            expected_revision=expected_code_revision)

            result = enricher(result, repository, visits, discovery=discovery, index_builder=page_index)
        else:
            result = enricher(result, repository, visits, discovery=discovery)
        discovery_by_repository.append({'repositoryId': repository['id'], **result['discovery'],
                                         'code': result['exploration']['coverage'],
                                         'limited': result['exploration']['limited'],
                                         'omittedFactCount': result['exploration']['omittedFactCount']})
        if repository['id'] == primary_id:
            primary_exploration = result['exploration']
    result['exploration'] = primary_exploration or result.get('exploration', {})
    result['discovery'] = {'phase': discovery, 'codePending': discovery == 'configuration',
                           'perRepository': discovery_by_repository}
    result['coverage']['complete'] = all(item['code'].get('complete') for item in discovery_by_repository) and not result['coverage'].get('limited') and not result['coverage'].get('parseErrors')
    return result


def overview_page(view: dict, body: ArchitectureOverviewInput) -> dict:
    """Return facts and source proof within 64 KB; never silently skip an oversized item.

    The revision binds all overview source/configuration evidence and repository
    snapshots. Callers restart pagination on a 409 rather than combining revisions.
    """
    revision = sha256(json.dumps(view, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if body.expectedRevision and body.expectedRevision != revision:
        raise StoreError('Architecture evidence changed; restart from offset 0.', 409)
    nodes = view['nodes']
    labels = {node['id']: node.get('label', '') for node in nodes}
    if body.collection == 'issues':
        values = []
        for repository in view['discovery']['perRepository']:
            for item in repository['deployment'].get('errors', []):
                values.append({'repositoryId': repository['repositoryId'], **item})
    else:
        values = view[body.collection]
    terms = body.query.casefold().split()
    if terms:
        selected = []
        for item in values:
            searchable = ' '.join(str(item.get(key, '')) for key in
                                  ('label', 'kind', 'host', 'logicalName', 'configurationKey', 'file', 'code', 'relation'))
            if body.collection == 'edges':
                searchable += ' ' + labels.get(item['source'], '') + ' ' + labels.get(item['target'], '')
                searchable += ' ' + ' '.join(str(evidence.get('file', '')) for evidence in item.get('evidence', []))
            if all(term in searchable.casefold() for term in terms):
                selected.append(item)
        values = selected
    payload = {'snapshotId': view['snapshotId'], 'architectureVersion': 2, 'revision': revision,
               'sourceKind': view['sourceKind'], 'counts': view['counts'], 'coverage': view['coverage'],
               'discovery': view['discovery'], 'runtimeSelectionKnown': False,
               'kinds': dict(Counter(node['kind'] for node in nodes)),
               'collection': body.collection, 'query': body.query, 'offset': body.offset,
               'total': len(values), 'nextOffset': max(len(values), 999999),
               'warning': view.get('warning'), 'items': values[body.offset:body.offset + body.limit]}
    page = bound_list_response(payload, ('items',), flag='deliveryTruncated', budget=62000)
    if page is None or (payload['items'] and not page['items']):
        raise StoreError('Architecture item exceeds the response budget; narrow the scope.', 413)
    end = body.offset + len(page['items'])
    page['nextOffset'] = end if end < len(values) else None
    return page
