"""Regression cases for web files searched through a leased checkout during a build."""

import asyncio
from hashlib import sha256

import pytest

from atlas.checkout_maps_mcp import register_checkout_tools
from test_checkout_file_search import running_checkout
from test_checkout_maps_api import ToolRegistry


def _proxy_search(checkout, path, query, limit=20):
    """Call the registered tool and exercise the real HTTP route without starting Graphify."""
    client, _, _, _, sid = checkout
    registry = ToolRegistry()

    async def request(method, url, body=None):
        """Forward a private read to the leased test checkout."""
        response = client.request(method, url, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    register_checkout_tools(registry, request)
    return asyncio.run(registry.tools['search_checkout_file'](sid, path, query, limit))


@pytest.mark.parametrize('filename', ['game.mjs', 'game.ts', 'game.tsx'])
def test_menu_binding_and_literal_lines_are_distinct(running_checkout, filename):
    """Keep identifier hits, use sites and text-only matches distinct from graph evidence."""
    source = running_checkout[3].with_name(filename)
    source.write_bytes(b'\xef\xbb\xbfconst menuToggle=document.getElementById("menu-toggle");\r\n'
                       b'mount(menuToggle);\rmenuToggle.setAttribute("aria-expanded", "false");\n'
                       b'const showMenu = () => { const unrelated = 0; };\n')
    result = _proxy_search(running_checkout, filename, 'MENU')
    assert result['sourceHash'] == sha256(source.read_bytes()).hexdigest()
    assert [(row['name'], row['kind']) for row in result['declarations']] == [
        ('menuToggle', 'variable'), ('showMenu', 'callable')]
    assert result['literalMatches'] == {'lines': [1, 2, 3, 4], 'truncated': False}
    assert result['build']['status'] == 'running' and 'edges' not in result
    assert _proxy_search(running_checkout, filename, 'showMenu.unrelated')['total'] == 1
    assert _proxy_search(running_checkout, filename, '')['total'] == 1
    text_only = _proxy_search(running_checkout, filename, 'menu-toggle')
    assert text_only['declarations'] == [] and text_only['literalMatches']['lines'] == [1]


@pytest.mark.parametrize('filename', ['battle.html', 'battle.HTM'])
def test_markup_anchors_and_bindings_do_not_expose_values(running_checkout, filename):
    """Return start-tag locations for UI keys and local assets, never full tags, URLs or labels."""
    source = running_checkout[3].with_name(filename)
    source.write_text('<link href="./menu.css?v=hidden" rel="stylesheet">\n'
                      '<dialog id="menu" class="modal menu" data-msg="ui.menu">Меню</dialog>\n'
                      '<script src="./menu.mjs#hidden"></script>\n'
                      '<script src="https://example.invalid/hidden"></script>\n'
                      '<!-- <dialog id="hidden"> -->\n<input value="hidden">')
    result = _proxy_search(running_checkout, filename, '')
    assert result['language'] == 'html' and 'hidden' not in str(result)
    assert [(row['name'], row['line']) for row in result['declarations']] == [
        ('./menu.css', 1), ('menu', 2), ('ui.menu', 2), ('modal', 2), ('menu', 2), ('./menu.mjs', 3)]
    assert _proxy_search(running_checkout, filename, '#menu')['declarations'][0]['kind'] == 'id'
    # A substring may also occur in a localization key. Only the class row is a CSS hook.
    rows = _proxy_search(running_checkout, filename, '.menu')['declarations']
    assert [(row['kind'], row['name']) for row in rows] == [('data-msg', 'ui.menu'), ('class', 'menu')]
    label = _proxy_search(running_checkout, filename, 'МЕНЮ')
    assert label['total'] == 0 and label['literalMatches']['lines'] == [2]
    assert _proxy_search(running_checkout, filename, 'menu', 1)['literalMatches'] == {
        'lines': [1], 'truncated': True}


def test_css_selectors_exclude_values_and_comments(running_checkout):
    """Find nested media selectors without interpreting colors and comments as selectors."""
    source = running_checkout[3].with_name('menu.css')
    source.write_text('/* #menu */\n@media (width > 20em) {\n#menu .item { color: #abc }\n}\n')
    result = _proxy_search(running_checkout, source.name, '')
    assert [(row['name'], row['line']) for row in result['declarations']] == [('#menu', 3), ('.item', 3)]
    assert _proxy_search(running_checkout, source.name, 'menu')['literalMatches']['lines'] == [1, 3]


@pytest.mark.parametrize('content, status', [(b'\x00', 415), (b'\xff', 415), (b'x' * 1_048_577, 413)],
                         ids=['binary', 'non-utf8', 'oversized'])
def test_markup_preserves_checkout_read_limits(running_checkout, content, status):
    """Never use the markup path to bypass the source-reader limits."""
    client, _, _, source, sid = running_checkout
    source.with_name('screen.html').write_bytes(content)
    response = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': 'screen.html'})
    assert response.status_code == status


def test_large_script_binding_uses_block_reader(running_checkout):
    """Large JS keeps bounded declaration search, without promising literal coverage."""
    source = running_checkout[3].with_name('large.mjs')
    source.write_text('//' + 'x' * 1_050_000 + '\nconst menuToggle = document.querySelector("#menu");')
    result = _proxy_search(running_checkout, source.name, 'menu')
    assert result['declarations'][0]['name'] == 'menuToggle'
    assert result['declarations'][0]['line'] == 2
    assert 'literalMatches' not in result and result['coverage']['blockBytes'] > 0


def test_anchor_budget_does_not_limit_independent_text_scan(running_checkout, monkeypatch):
    """Partial structure must not hide a later literal match or invent a declaration."""
    from atlas import checkout_web_search

    source = running_checkout[3].with_name('menu.html')
    source.write_text('<div id="first"></div>\n<div id="second"></div>')
    monkeypatch.setattr(checkout_web_search, '_MAX_ITEMS', 1)
    result = _proxy_search(running_checkout, source.name, 'second')
    assert result['coverage']['status'] == 'partial'
    assert result['total'] == 0 and result['truncated']
    assert result['literalMatches']['lines'] == [2]
