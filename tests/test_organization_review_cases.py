"""
Controlled comparisons for the decomposition review and the independent H/O/T policy.
"""

import pytest

from atlas.code_health import enrich_code_health
from atlas.code_health_comparison import summarize
from atlas.code_health_source import parse_health_source
from atlas.code_organization import organization_profiles, organization_summary


def assess_orders(price, charge, ship, weight, *, confidence='confirmed'):
    """
    Measure the same pricing and shipping operations under different file layouts.

    Args:
        price: File containing the price calculation.
        charge: File containing its base charge.
        ship: File containing the shipping calculation.
        weight: File containing the parcel weight.
        confidence: Evidence quality for the price-to-charge call only.

    Returns:
        The captured summary, checked against the summary rebuilt from method cards.
    """
    # Parse real bodies. Cross-file bindings are explicit fixture inputs so moving
    # a function never changes which call the analyzer is supposed to observe.
    operations = [
        (price, 'price', 'charge() + 1'),
        (charge, 'charge', '42'),
        (ship, 'ship', 'weight() * 2'),
        (weight, 'weight', '17'),
    ]
    contents = {}
    for path, name, expression in operations:
        contents.setdefault(path, []).append(f'''def {name}():
    """
    Compute the {name} amount for this order.

    Returns:
        The order's {name} amount.
    """
    return {expression}
''')
    methods = {}
    for path, bodies in contents.items():
        parsed = parse_health_source(path, '\n'.join(bodies).encode())
        for method in parsed['methods']:
            methods[method['name']] = method

    edges = []
    for caller, target, binding in [('price', 'charge', confidence), ('ship', 'weight', 'confirmed')]:
        source = methods[caller]
        edges.append({
            'source': source['id'], 'target': methods[target]['id'], 'relation': 'calls',
            'confidence': binding, 'sourceHash': source['complexity']['sourceHash'],
            'span': source['healthCallFacts']['calls'][0]['span'],
        })
    graph = enrich_code_health({'nodes': list(methods.values()), 'edges': edges})
    summary = graph['metadata']['codeHealth']['summary']
    assert summary['methodCount'] == 4
    assert summary['organization'] == summarize(graph['nodes'])['organization']
    return summary


@pytest.mark.parametrize('paths,mixed_files,within,cross', [
    pytest.param(('orders.py',) * 4, 1, 0, 0, id='two-call-groups-in-one-file'),
    pytest.param(('prices.py', 'prices.py', 'shipping.py', 'shipping.py'), 0, 0, 0, id='one-file-per-feature'),
    pytest.param(('api.py', 'values.py', 'api.py', 'values.py'), 0, 1, 0, id='two-calls-share-one-file-pair'),
    pytest.param(('p/api.py', 'p/value.py', 's/api.py', 's/value.py'), 0, 2, 0, id='folders-by-feature'),
    pytest.param(('api/p.py', 'values/p.py', 'api/s.py', 'values/s.py'), 0, 0, 2, id='folders-by-layer'),
])
def test_equal_scores_can_hide_different_change_boundaries(paths, mixed_files, within, cross):
    """
    Check the independent review when all four methods receive maximum scores.

    Args:
        paths: Locations in price, charge, ship, weight order.
        mixed_files: Expected number of files with two multi-method groups.
        within: Distinct directed file pairs within a folder.
        cross: Distinct directed file pairs across folders.
    """
    summary = assess_orders(*paths)
    assert summary['meanHealth'] == summary['organization']['score'] == summary['transparency']['score'] == 100
    review = summary['organization']['decompositionReview']
    assert review['status'] == 'complete'
    assert review['filesWithMultipleGroups'] == mixed_files
    assert review['withinFolderEdges'] == within
    assert review['crossFolderEdges'] == cross
    assert review['mergeRisk'] == 'unknown'
    assert review['scoreImpact'] == 'none'


def test_unresolved_call_preserves_observations_without_claiming_completeness():
    """
    A missing price binding leaves the shipping boundary visible and full scores unknown.
    """
    summary = assess_orders('api/p.py', 'values/p.py', 'api/s.py', 'values/s.py', confidence='ambiguous')
    organization = summary['organization']
    assert summary['meanHealth'] is None
    assert organization['score'] is None
    assert summary['transparency']['score'] is None
    assert organization['coverage']['outgoing']['complete'] == 3
    assert organization['coverage']['local']['complete'] == 4
    review = organization['decompositionReview']
    assert review['status'] == 'partial'
    assert review['crossFolderEdges'] == 1
    assert review['mergeRisk'] == 'unknown'


def test_folder_cycle_is_not_a_method_cycle_or_merge_prediction():
    """
    Two independent one-way calls can form a cycle only after grouping by folders.
    """
    summary = assess_orders('a/price.py', 'b/charge.py', 'b/ship.py', 'a/weight.py')
    organization = summary['organization']
    assert all(row['inCycle'] for row in organization['folders'])
    assert not any(row['metrics']['inCycle'] for row in organization['files'])
    assert (summary['meanHealth'], organization['score'], summary['transparency']['score']) == (97, 80, 93)
    assert organization['decompositionReview']['crossFolderEdges'] == 2
    assert organization['decompositionReview']['mergeRisk'] == 'unknown'


@pytest.mark.parametrize('layout,score,within,cross', [
    ('flat', 85, 20, 0),
    ('feature', 100, 20, 0),
    ('layer', 100, 0, 20),
])
def test_relieving_folder_crowding_alone_does_not_show_call_locality(layout, score, within, cross):
    """
    Keep twenty independent caller-provider pairs unchanged when moving forty files.

    Args:
        layout: One directory, two by feature range, or two by layer.
        score: Expected organization score under the existing crowding rule.
        within: Expected file edges inside folders across the entire selection.
        cross: Expected file edges crossing folders across the entire selection.
    """
    nodes, edges, dependencies = [], [], {}
    for feature in range(20):
        for role in ('api', 'provider'):
            folder = 'src'
            if layout == 'feature':
                folder = f'group{feature // 10}'
            elif layout == 'layer':
                folder = role
            name = f'{role}{feature}'
            nodes.append({'id': name, 'file': f'{folder}/{name}.py', 'complexity': {
                'status': 'complete', 'statementCount': 5, 'branchingCount': 0}})
            dependencies[name] = {'status': 'complete'}
        edges.append({'source': f'api{feature}', 'target': f'provider{feature}', 'relation': 'calls'})
    organization = organization_summary(organization_profiles(nodes, edges, dependencies))
    assert organization['score'] == score
    assert organization['hotspotsTruncated']
    review = organization['decompositionReview']
    assert review['withinFolderEdges'] == within
    assert review['crossFolderEdges'] == cross


def test_outside_targets_count_once_per_directed_pair_from_selected_sources():
    """
    Include known files beyond the selection and reject repeated or incoming-only pairs.
    """
    nodes = [
        {'id': 'submit', 'file': 'orders/submit.py', 'complexity': {
            'status': 'complete', 'statementCount': 4, 'branchingCount': 0}},
        {'id': 'charge', 'file': 'orders/account.py'},
        {'id': 'refund', 'file': 'orders/account.py'},
        {'id': 'notify', 'file': 'mail/notify.py'},
        {'id': 'request', 'file': 'ui/request.py'},
    ]
    edges = [{'source': 'submit', 'target': target, 'relation': 'calls'}
             for target in ('charge', 'refund', 'notify', 'notify')]
    edges.append({'source': 'request', 'target': 'submit', 'relation': 'calls'})
    profiles = organization_profiles(nodes, edges, {'submit': {'status': 'complete'}})
    assert list(profiles) == ['orders/submit.py']
    review = organization_summary(profiles)['decompositionReview']
    assert review['withinFolderEdges'] == 1
    assert review['crossFolderEdges'] == 1


def test_unconfirmed_local_pair_cannot_create_a_second_group():
    """
    Two isolated declarations cannot form a group through an ambiguous call.
    """
    summary = assess_orders('orders.py', 'orders.py', 'orders.py', 'orders.py', confidence='ambiguous')
    review = summary['organization']['decompositionReview']
    assert review['status'] == 'partial'
    assert review['filesWithMultipleGroups'] == 0


def test_empty_selection_cannot_establish_change_boundaries():
    """
    An empty scope offers no evidence for decomposition or future merge conflicts.
    """
    review = organization_summary({})['decompositionReview']
    assert review['status'] == 'unavailable'
    assert review['mergeRisk'] == 'unknown'


@pytest.mark.parametrize('bridge_hash,expected_status,expected_mixed', [
    ('current', 'complete', 0),
    ('stale', 'partial', 1),
])
def test_only_current_calls_can_connect_two_local_groups(bridge_hash, expected_status, expected_mixed):
    """
    Distinguish shared logic from an outdated link between two observed groups.

    Args:
        bridge_hash: Source revision attached to the call connecting the two pairs.
        expected_status: Whether all call evidence is usable.
        expected_mixed: Number of files with multiple observed groups.
    """
    metrics = {'status': 'complete', 'statementCount': 4, 'branchingCount': 0, 'sourceHash': 'current'}
    nodes = [{'id': name, 'file': 'orders.py', 'complexity': metrics}
             for name in ('price', 'charge', 'ship', 'weight')]
    dependencies = {node['id']: {'status': 'complete'} for node in nodes}
    edges = [
        {'source': 'price', 'target': 'charge', 'relation': 'calls'},
        {'source': 'ship', 'target': 'weight', 'relation': 'calls'},
        {'source': 'ship', 'target': 'charge', 'relation': 'calls', 'sourceHash': bridge_hash},
    ]
    profiles = organization_profiles(nodes, edges, dependencies)
    review = organization_summary(profiles)['decompositionReview']
    assert review['status'] == expected_status
    assert review['filesWithMultipleGroups'] == expected_mixed


@pytest.mark.parametrize('legacy_metrics', [{}, {'metrics': {'outgoingFiles': 3}}])
def test_legacy_rows_preserve_scores_without_inventing_boundary_counts(legacy_metrics):
    """
    Older snapshots can still display O while lacking the new boundary evidence.

    Args:
        legacy_metrics: Absent metrics or an old row with only total outgoing files.
    """
    old = {'file': 'old.py', 'folder': '.', 'folderMetrics': {'files': 1}, 'score': 95,
           'status': 'complete', 'findings': [], **legacy_metrics}
    summary = organization_summary({'old.py': old})
    assert summary['score'] == 95
    review = summary['decompositionReview']
    assert review['status'] == 'unavailable'
    assert review['filesWithoutGroupEvidence'] == 1
    assert review['filesWithMultipleGroups'] is None
    assert review['withinFolderEdges'] is None
    assert review['crossFolderEdges'] is None


def test_unparsed_file_has_no_group_evidence():
    """
    Keep a selected but unparsed file separate from a file with no local calls.
    """
    files = {'unknown.py': {'status': 'unavailable'}}
    profiles = organization_profiles([], [], {}, files=files, complete=False)
    review = organization_summary(profiles)['decompositionReview']
    assert review['status'] == 'unavailable'
    assert review['withinFolderEdges'] is None and review['crossFolderEdges'] is None
    assert review['filesWithoutGroupEvidence'] == 1
    assert review['filesWithMultipleGroups'] is None


@pytest.mark.parametrize('size,status,skipped,mixed', [(512, 'complete', 0, 1), (513, 'partial', 1, None)])
def test_local_group_budget_preserves_file_edge_counts(size, status, skipped, mixed):
    """
    The method limit applies to local groups independently of numeric O and file pairs.

    Args:
        size: Number of distinct methods in the selected file.
        status: Completeness of the decomposition review.
        skipped: Files beyond the local analysis limit.
        mixed: Observed file count, unknown if no file can be analyzed.
    """
    metrics = {'status': 'complete', 'statementCount': 1, 'branchingCount': 0}
    nodes = [{'id': str(i), 'file': 'app/orders.py', 'complexity': metrics} for i in range(size)]
    dependencies = {node['id']: {'status': 'complete'} for node in nodes}
    nodes.append({'id': 'send', 'file': 'mail/notify.py'})
    edges = [{'source': left, 'target': right, 'relation': 'calls'}
             for left, right in [('0', '1'), ('2', '3'), ('3', 'send')]]
    profiles = organization_profiles(nodes, edges, dependencies)
    summary = organization_summary(profiles)
    assert summary['status'] == 'complete'
    review = summary['decompositionReview']
    assert review['status'] == status
    assert review['filesWithoutGroupEvidence'] == skipped
    assert review['filesWithMultipleGroups'] == mixed
    assert review['crossFolderEdges'] == 1
    assert review['withinFolderEdges'] == 0


def test_repeated_declaration_ids_cannot_hide_a_shared_method():
    """
    Calls to either diagram occurrence of one method must join the same local group.
    """
    metrics = {'status': 'complete', 'statementCount': 4, 'branchingCount': 0}
    nodes = [{'id': name, 'healthIdentity': name, 'file': 'orders.py', 'complexity': metrics}
             for name in ('price', 'charge', 'ship', 'weight')]
    nodes.append(dict(nodes[1], id='charge-copy'))
    dependencies = {node['id']: {'status': 'complete'} for node in nodes}
    edges = [
        {'source': 'price', 'target': 'charge', 'relation': 'calls'},
        {'source': 'ship', 'target': 'weight', 'relation': 'calls'},
        {'source': 'ship', 'target': 'charge-copy', 'relation': 'calls'},
    ]
    for order in (nodes, nodes[::-1]):
        profiles = organization_profiles(order, edges, dependencies)
        assert profiles['orders.py']['metrics']['declarations'] == 4
        review = organization_summary(profiles)['decompositionReview']
        assert review['filesWithMultipleGroups'] == 0
