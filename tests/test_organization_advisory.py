"""Contract cases for observed folder islands, independent of numeric health policy."""

from copy import deepcopy

import networkx as nx

from atlas.organization_advisory import folder_reviews
from atlas.code_organization import organization_profiles, organization_summary


def test_two_multi_file_islands_are_reviewed_without_inventing_folder_names():
    graph = nx.DiGraph([('src/api.js', 'src/model.js'), ('src/jobs.py', 'src/store.py')])
    graph.add_node('src/config.py')
    original = deepcopy(graph)
    result = folder_reviews(graph, dict.fromkeys(graph, 'src'), complete=True)['src']
    assert result['observedGroupCount'] == 2
    assert result['unassignedFileCount'] == 1
    assert [g['fileCount'] for g in result['groups']] == [2, 2]
    assert all(g['targetFolder'] is None for g in result['groups'])
    assert result['requiresOwnerReview'] and result['semanticCohesion'] == 'unknown'
    assert nx.utils.graphs_equal(graph, original)


def test_independent_files_and_a_connected_folder_are_not_forced_into_modules():
    graph = nx.DiGraph(); graph.add_nodes_from(f'src/{i}.py' for i in range(30))
    assert folder_reviews(graph, dict.fromkeys(graph, 'src'), complete=True)['src']['groups'] == []
    graph.add_edges_from((f'src/{i}.py', f'src/{i+1}.py') for i in range(29))
    assert folder_reviews(graph, dict.fromkeys(graph, 'src'), complete=True)['src']['groups'] == []


def test_health_summary_exposes_review_without_modifying_scores():
    nodes = [{'id': str(i), 'file': f'src/{i}.py', 'complexity': {
        'status': 'complete', 'statementCount': 4, 'branchingCount': 0}} for i in range(4)]
    edges = [{'source': '0', 'target': '1', 'relation': 'calls'},
             {'source': '2', 'target': '3', 'relation': 'calls'}]
    result = organization_profiles(nodes, edges, {n['id']: {'status': 'complete'} for n in nodes})
    assert all(row['score'] == 100 for row in result.values())
    assert organization_summary(result)['folders'][0]['modularityReview']['observedGroupCount'] == 2


def test_budget_and_output_truncation_are_explicit():
    graph = nx.DiGraph(); graph.add_nodes_from(f'{i}.py' for i in range(513))
    result = folder_reviews(graph, dict.fromkeys(graph, '.'), complete=False)['.']
    assert result['status'] == 'unavailable' and result['truncated']
    graph = nx.DiGraph([(f'{i}a.py', f'{i}b.py') for i in range(6)])
    result = folder_reviews(graph, dict.fromkeys(graph, '.'), complete=False)['.']
    assert len(result['groups']) == 4 and result['observedGroupCount'] == 6
    assert result['truncated'] and not result['evidenceComplete']


def test_shared_external_dependency_stays_visible_before_a_folder_move():
    graph = nx.DiGraph([('src/a.js', 'src/b.js'), ('src/c.py', 'src/d.py'),
                        ('src/a.js', 'shared/db.py'), ('src/c.py', 'shared/db.py'),
                        ('entry/run.js', 'src/b.js')])
    folders = {name: name.split('/')[0] for name in graph}
    result = folder_reviews(graph, folders, complete=False)['src']
    first = result['groups'][0]['boundary']
    assert first['incomingFileEdges'] == 1 and first['outgoingFileEdges'] == 1
    assert {'source': 'src/a.js', 'target': 'shared/db.py'} in first['examples']
    assert not result['evidenceComplete'] and result['requiresOwnerReview']
    assert 'shared state' in result['reviewQuestions'][1]


def test_candidates_do_not_use_ambiguous_calls_and_mcp_keeps_review_evidence():
    from atlas.code_health_mcp import bounded_health
    nodes = [{'id': str(i), 'file': f'src/{i}.py', 'complexity': {
        'status': 'complete', 'statementCount': 4, 'branchingCount': 0}} for i in range(4)]
    edges = [{'source': '0', 'target': '1', 'relation': 'calls'},
             {'source': '2', 'target': '3', 'relation': 'calls'},
             {'source': '1', 'target': '2', 'relation': 'calls', 'confidence': 'ambiguous'}]
    result = organization_profiles(nodes, edges, {n['id']: {'status': 'complete'} for n in nodes})
    response = bounded_health({'summary': {'organization': organization_summary(result)}, 'nodes': []})
    review = response['summary']['organization']['folders'][0]['modularityReview']
    assert review['observedGroupCount'] == 2 and not review['evidenceComplete']
    assert all(g['boundary']['outgoingFileEdges'] == 0 for g in review['groups'])


def test_bounded_traversal_matches_directed_reference_on_shuffled_folder_graphs():
    """Cycles, isolated nodes and cross-folder edges cannot change folder membership."""
    import random
    from atlas.organization_advisory import _folder_groups
    for seed in range(30):
        rng = random.Random(seed)
        names = [f'{folder}/{index}.py' for folder in ('api', 'jobs', 'shared') for index in range(24)]
        rng.shuffle(names)
        graph = nx.DiGraph(); graph.add_nodes_from(names)
        for _ in range(120):
            graph.add_edge(rng.choice(names), rng.choice(names))
        for folder in ('api', 'jobs', 'shared'):
            members = [name for name in names if name.startswith(folder + '/')]
            expected = sorted(sorted(group) for group in nx.weakly_connected_components(graph.subgraph(members)) if len(group) > 1)
            assert sorted(_folder_groups(graph, members)) == expected


def test_folder_review_is_deterministic_under_node_and_edge_insertion_order():
    pairs = [('src/a.py', 'src/b.py'), ('src/b.py', 'src/a.py'),
             ('src/c.py', 'src/d.py'), ('shared/db.py', 'src/c.py')]
    first, second = nx.DiGraph(pairs), nx.DiGraph(reversed(pairs))
    parents = {name: name.split('/')[0] for name in first}
    assert folder_reviews(first, parents, complete=False) == folder_reviews(second, parents, complete=False)
