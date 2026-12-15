"""Regression cases for advisory bridge hints without changing the existing health policy."""

import random

import networkx as nx

from atlas.code_organization import organization_profiles, organization_summary
from atlas.organization_bridges import _visit
from test_code_organization import declaration, profiles
from test_code_health import health_store

PAIRS = [('0', '1'), ('1', '2'), ('2', '0'), ('3', '4'), ('4', '5'), ('5', '3'), ('2', '3')]


def _methods():
    """Two features of three methods each with enough local logic for bridge review."""
    return [dict(declaration(str(i), 'app/main.py', 15), line=i * 10 + 1) for i in range(6)]


def test_bridge_is_not_a_disconnected_group_or_a_penalty():
    """Repeated, reversed and self calls do not change boundary counts or example order."""
    methods = _methods()
    summary = organization_summary(profiles(methods, PAIRS))
    review = summary['decompositionReview']
    assert summary['score'] == 100
    assert review['scoreImpact'] == 'none' and review['mergeRisk'] == 'unknown'
    assert review['filesWithMultipleGroups'] == 0 and not review['files']
    candidate, = review['bridgeCandidates']
    assert candidate['callCoverage'] == 'complete' and candidate['file'] == 'app/main.py'
    assert candidate['kind'] == 'low-crossing-call-groups' and candidate['groupCount'] == 2
    assert [(g['internalPairs'], g['crossingPairs']) for g in candidate['groups']] == [(3, 1), (3, 1)]
    assert [g['examples'][0] for g in candidate['groups']] == [
        {'label': '0', 'line': 1}, {'label': '3', 'line': 31}]
    noisy = PAIRS[::-1] + PAIRS + [('3', '2'), ('0', '0')]
    assert organization_summary(profiles(methods[::-1], noisy))['decompositionReview'] == review


def test_only_verified_calls_can_establish_a_bridge():
    """A missing binding cannot create a bridge. A missing second route is reported as partial."""
    nodes = _methods()
    dependencies = {node['id']: {'status': 'complete'} for node in nodes}
    edges = [{'source': a, 'target': b, 'relation': 'calls'} for a, b in PAIRS]
    edges[-1]['confidence'] = 'INFERRED'
    summary = organization_summary(organization_profiles(nodes, edges, dependencies))
    review = summary['decompositionReview']
    assert review['filesWithMultipleGroups'] == 1 and 'bridgeCandidates' not in review
    edges.append({'source': '1', 'target': '4', 'relation': 'calls'})
    summary = organization_summary(organization_profiles(nodes, edges, dependencies))
    assert summary['score'] is None
    assert summary['decompositionReview']['bridgeCandidates'][0]['callCoverage'] == 'partial'
    nodes[0]['complexity']['status'] = 'partial'
    review = organization_summary(organization_profiles(nodes, edges, dependencies))['decompositionReview']
    assert 'bridgeCandidates' not in review


def test_chain_second_route_small_file_and_weak_pocket_are_not_candidates():
    """A linear control flow, redundant crossing or tiny group cannot trigger extraction."""
    methods = _methods()
    for pairs in ([(str(i), str(i+1)) for i in range(5)], PAIRS + [('1', '4')]):
        assert 'bridgeCandidates' not in organization_summary(profiles(methods, pairs))['decompositionReview']
    for node in methods:
        node['complexity']['statementCount'] = 5
    assert 'bridgeCandidates' not in organization_summary(profiles(methods, PAIRS))['decompositionReview']
    for i, node in enumerate(methods):
        node['complexity']['statementCount'] = 3 if i < 3 else 30
    assert 'bridgeCandidates' not in organization_summary(profiles(methods, PAIRS))['decompositionReview']


def test_bridge_walk_matches_networkx_reference():
    """Compare every nontrivial pocket on bounded connected graphs with varying link density."""
    rng = random.Random(17)
    for count in (6, 12, 50, 120):
        for density in (0, 0.01, 0.05, 0.2):
            graph = nx.gnp_random_graph(count, density, seed=rng)
            graph.add_edges_from((i, rng.randrange(i)) for i in range(1, count))
            found = []
            _visit(0, None, graph.adj, {}, [], found)
            expected = nx.algorithms.connectivity.bridge_components(graph)
            assert set(map(frozenset, found)) == {frozenset(c) for c in expected if len(c) >= 3}


def test_real_parser_reports_groups_then_clears_the_hint_after_a_move(health_store):
    """Check that the bounded agent summary follows a real file split without synthetic edges."""
    from atlas.code_health_service import CodeHealthService
    from atlas.code_health_mcp import bounded_health
    state, _, _, _ = health_store
    service = CodeHealthService(state)
    graph = {'nodes': [], 'edges': []}

    def feature(prefix, bridge):
        """Generate two call triangles joined by one optional call."""
        body = '\n'.join(f'    value += {i}' for i in range(14))
        return '\n\n'.join(f'def {prefix}_{i}(value):\n{body}\n    return ' +
                             (f'{prefix}_{i + 1}(value)' if i < 2 else f'{prefix}_0(value){bridge}')
                             for i in range(3))

    cart, listing = feature('cart', ' + listing_0(value)'), feature('listing', '')
    flat = service.evaluate_contents(graph, {'app.py': (cart + '\n\n' + listing).encode()})
    review = bounded_health(flat)['summary']['organization']['decompositionReview']
    candidate, = review['bridgeCandidates']
    assert {group['examples'][0]['label'] for group in candidate['groups']} == {'cart_0()', 'listing_0()'}
    split = service.evaluate_contents(graph, {'cart/flow.py': cart.encode(), 'listing/flow.py': listing.encode()})
    assert 'bridgeCandidates' not in split['summary']['organization']['decompositionReview']


def test_bridge_budget_limits_files_and_discards_overflow_instead_of_sampling_edges():
    """Dropping the last edge of a crowded graph might invent a cut, so skip that graph."""
    nodes, edges = [], []
    for i in range(4):
        for j in range(6):
            nodes.append(declaration(f'{i}:{j}', f'f{i}.py', 15 + i))
        edges.extend((f'{i}:{a}', f'{i}:{b}') for a, b in PAIRS)
    summary = organization_summary(profiles(nodes, edges))['decompositionReview']
    assert [row['file'] for row in summary['bridgeCandidates']] == ['f3.py', 'f2.py', 'f1.py']
    nodes = [declaration(str(i), 'dense.py', 6) for i in range(52)]
    edges = [(str(i), str(j)) for i in range(52) for j in range(i) if i // 26 == j // 26]
    edges.append(('25', '26'))
    assert 'bridgeCandidates' not in organization_summary(profiles(nodes, edges))['decompositionReview']
