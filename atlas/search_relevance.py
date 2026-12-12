"""Rank captured names and UI captions without adding inferred calls to the graph."""

import re

_TEST_PATH = re.compile(r'(?:^|/)(?:tests?|__tests__|[^/]+\.tests?)(?:/|$)|(?:^|/)test_|\.(?:spec|test)\.', re.I)
_UI_TAGS = {'button', 'a', 'label', 'summary', 'option'}
_MAX_UI_ALIASES = 12


def caption_matches(graph, needle, excluded, excluded_ids):
    """
    Return matches from the passive preview and bounded control IDs for route hints.

    Only captured visible text is inspected. A matching button or link ID can
    suggest a declared endpoint, never prove the action invoked that endpoint.
    Excluded controls cannot seed suggestions.
    """
    captions = graph.get('metadata', {}).get('htmlPreviewText') or {}
    if not needle or not captions or 'markup' in excluded:
        return {}, {}
    hits = {}
    aliases = {}
    for node in graph['nodes']:
        if node.get('kind') != 'markup' or node['id'] in excluded_ids:
            continue
        tag = node.get('htmlFacts', {}).get('tag')
        if tag not in _UI_TAGS:
            continue
        preview = captions.get(node.get('file'), {}).get(node['id'])
        if not isinstance(preview, str) or needle not in preview.casefold():
            continue
        hits[node['id']] = preview.casefold() == needle
        if tag in {'button', 'a'}:
            identifier = (node.get('label') or '').partition('#')[2].casefold()
            if identifier in aliases:
                aliases[identifier] = None  # Ambiguous among matched controls.
            elif len(aliases) < _MAX_UI_ALIASES and re.fullmatch(r'[\w-]{3,80}', identifier):
                aliases[identifier] = node['id']
    return hits, {key: value for key, value in aliases.items() if value}


def route_hint(node, aliases):
    """Match an exact last URL segment to a control ID, returning its source ID as a candidate."""
    entries = node.get('entrypointFacts')
    if not isinstance(entries, list):
        return None
    for fact in entries[:20]:
        if not isinstance(fact, dict) or fact.get('kind') != 'http':
            continue
        route = fact.get('route')
        if not isinstance(route, str) or len(route) > 500:
            continue
        segment = route.rstrip('/').rsplit('/', 1)[-1].casefold()
        if segment in aliases:
            return {'candidateForControl': aliases[segment], 'candidateRoute': route}
    return None


def match_priority(node, needle, captions, hint):
    """
    Score a matching snapshot node and explain the first relevant lexical signal.

    A smaller score ranks higher. Tests keep their normal score for explicit
    test queries. Unqualified names beat path-only matches and ID breaks ties.
    """
    if not needle:
        return 0, 'all'
    if node['id'] in captions:
        return 0 if captions[node['id']] else 1, 'ui-caption'
    if node['id'].casefold() == needle:
        return 0, 'id'
    path = (node.get('file') or node.get('source_file') or '').replace('\\', '/')
    test_penalty = 6 if _TEST_PATH.search(path) and not any(
        token in needle for token in ('test', 'spec', 'тест')) else 0
    label = (node.get('label') or '').casefold()
    if needle == label or needle == label.removesuffix('()').rsplit('.', 1)[-1]:
        return test_penalty, 'name'
    if hint:
        return test_penalty + 2, 'control-route-candidate'
    if needle in label:
        return test_penalty + 1, 'label'
    if needle in path.casefold():
        return test_penalty + 4, 'path'
    if needle in node['id'].casefold():
        return test_penalty + 3, 'id'
    return test_penalty + 2, 'fact'
