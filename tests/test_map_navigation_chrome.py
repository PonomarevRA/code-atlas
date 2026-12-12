"""HTML5 DOM regressions: optional map chrome must not contain mandatory navigation."""
from pathlib import Path

import html5lib
import pytest


@pytest.fixture
def map_page():
    """Parse the shipped HTML as HTML5, including the browser's nesting correction."""
    source = Path(__file__).resolve().parents[1] / 'web' / 'index.html'
    root = html5lib.parse(source.read_text(encoding='utf-8'), namespaceHTMLElements=False)
    parents = {child: parent for parent in root.iter() for child in parent}
    return root, parents


def unique_element(root, identifier):
    """Require one actual DOM target; duplicated controls cannot silently satisfy the test."""
    matches = [node for node in root.iter() if node.attrib.get('id') == identifier]
    assert len(matches) == 1, f'Expected exactly one #{identifier}, found {len(matches)}'
    return matches[0]


def ancestors(node, parents):
    """Walk real parsed DOM parents rather than matching source substrings."""
    while node in parents:
        node = parents[node]
        yield node


@pytest.mark.parametrize('identifier', ['architecture-navigation', 'progressive-map-controls'])
def test_required_navigation_survives_collapsed_map_chrome(map_page, identifier):
    """A mode may reveal its own controls even when persisted compact chrome is hidden."""
    root, parents = map_page
    chrome = unique_element(root, 'map-chrome-controls')
    navigation = unique_element(root, identifier)
    chrome.set('hidden', '')
    navigation.attrib.pop('hidden', None)  # The active view reveals its own navigation.
    chain = list(ancestors(navigation, parents))
    assert chrome not in chain
    assert not any('hidden' in ancestor.attrib for ancestor in chain)
    assert unique_element(root, 'workspace-map-content') in chain


@pytest.mark.parametrize(('identifier', 'children'), [
    ('architecture-navigation', ['architecture-breadcrumbs', 'architecture-previous', 'architecture-page', 'architecture-next']),
    ('progressive-map-controls', ['progressive-map-previous', 'progressive-map-next', 'progressive-map-state']),
])
def test_original_controls_stay_in_their_single_navigation_container(map_page, identifier, children):
    """Move the existing controls together; do not introduce a second menu or orphan paging buttons."""
    root, parents = map_page
    container = unique_element(root, identifier)
    for identifier in children:
        child = unique_element(root, identifier)
        assert container in list(ancestors(child, parents))
