"""Language mod contracts across the catalog, early search and the frozen graph."""

from hashlib import sha256
import json

import pytest
from pydantic import ValidationError

from atlas import file_language_context as contexts
from atlas.enrichment_pipeline import enrich_snapshot
from atlas.graph_context import read_graph_node
from atlas.graphify_adapter import build_graph
from atlas.mod_analysis import active_analysis_rules
from atlas.mod_analysis_models import AnalysisProjectRule
from atlas.mod_store import ModStore
from atlas.project_file_inventory import project_file_inventory
from test_checkout_file_search import running_checkout
from test_checkout_web_search import _proxy_search

SOURCES = {
    'worker.erl': '-module(worker).\n-export([ping/0]).\nping() -> ok.\n',
    'shared.hrl': '-record(state, {value}).\n',
    'client.lua': 'local x = require "db.client"\nfunction run() return x.fetch() end\n',
    'main.tf': 'resource "aws_s3_bucket" "logs" {}\n',
    'nested/terragrunt.hcl': 'dependency "network" { config_path = "../network" }\n',
}
EXPECTED = {'worker.erl': ('erlang', 'ping/0'), 'shared.hrl': ('erlang', 'state'),
            'client.lua': ('lua', 'run'), 'main.tf': ('hcl', 'resource.aws_s3_bucket.logs'),
            'nested/terragrunt.hcl': ('hcl', 'dependency.network')}


def _prepare(root):
    """Create mixed input with a header, a Lua module and an independent infrastructure folder."""
    for name, text in SOURCES.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text, encoding='utf-8')


def _rules(store, root):
    """Exercise real inventory selection, including opt-out and fingerprint pinning."""
    return active_analysis_rules(store, inventory=project_file_inventory(root))


def test_disabled_language_does_not_claim_neighbor_or_rewrite_a_snapshot(tmp_path):
    """No grammar installation is needed for selection, ownership or version checks."""
    store = ModStore(tmp_path / 'data')
    root = tmp_path / 'repo'
    _prepare(root)
    (root / 'nested/other').mkdir()
    (root / 'nested/other/outputs.tf').write_text('output "name" {}')
    rules = _rules(store, root)
    assert {r['language'] for r in rules['projectRules']} == {'lua', 'erlang', 'hcl'}
    names = [*SOURCES, 'nested/other/outputs.tf']
    graph = {'nodes': [{'id': n, 'file': n, 'label': n} for n in names], 'edges': [],
             'metadata': {'sourceFileHashes': {n: sha256((root/n).read_bytes()).hexdigest() for n in names}}}
    original = enrich_snapshot(graph, root, analysis_rules=rules)
    nested = read_graph_node(original, names[-1])['node']['codeProjectFacts']
    assert nested['kind'] == 'logical-area' and 'buildManifest' not in nested
    for language in ('lua', 'erlang', 'hcl'):
        key = 'language-' + language
        store.enable(key, fingerprint=None, enabled=False)
        off = _rules(store, root)
        assert off['fingerprint'] != rules['fingerprint']
        updated = enrich_snapshot(original, root, analysis_rules=off)
        assert set(updated['metadata']['languageRuntimeContexts']) == {'erlang', 'lua', 'hcl'} - {language}
        assert language in original['metadata']['languageRuntimeContexts']
        fingerprint = next(r['modFingerprint'] for r in rules['projectRules'] if r['modId'] == key)
        store.enable(key, fingerprint=fingerprint, enabled=True)
        assert key in {r['modId'] for r in _rules(store, root)['projectRules']}


@pytest.mark.parametrize('name', SOURCES)
def test_checkout_mod_anchors(running_checkout, name, tmp_path):
    """A running checkout can report static names through the registered MCP tool."""
    language, anchor = EXPECTED[name]
    pytest.importorskip({'erlang': 'tree_sitter_language_pack', 'lua': 'tree_sitter_lua',
                         'hcl': 'tree_sitter_hcl'}[language])
    client, manager, _, source, sid = running_checkout
    manager.entries[sid].store.mods = mods = ModStore(tmp_path / 'data')
    _prepare(source.parent)
    result = _proxy_search(running_checkout, name, anchor.upper())
    assert result['language'] == language and result['sourceKind'] == 'working-tree'
    assert result['coverage']['modId'] == 'language-' + language
    assert result['declarations'][0]['name'] == anchor
    assert result['sourceHash'] == sha256((source.parent / name).read_bytes()).hexdigest()
    assert '../network' not in json.dumps(result)
    mods.enable('language-' + language, fingerprint=None, enabled=False)
    response = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': name})
    assert response.status_code == 415


def test_mixed_graph_and_saved_facts(tmp_path):
    """Use actual Graphify extraction, preserving every input node and relation."""
    pytest.importorskip('tree_sitter_language_pack')
    pytest.importorskip('tree_sitter_hcl')
    root = tmp_path / 'source'
    _prepare(root)
    rules = _rules(ModStore(tmp_path / 'state'), root)
    graph = build_graph(root, tmp_path / 'graph')
    captured = enrich_snapshot(graph, root, analysis_rules=rules)
    assert {n['id'] for n in graph['nodes']} <= {n['id'] for n in captured['nodes']}
    assert all(e in captured['edges'] for e in graph['edges'])
    ids = {n.get('file'): n['id'] for n in captured['nodes']}
    for name, (language, _) in EXPECTED.items():
        (root / name).write_text('changed')
        facts = read_graph_node(captured, ids[name])['analysisFacts']['languageRuntimeContext']
        assert facts['language'] == language and facts['evaluated'] is False
        assert facts['sourceHash'] == sha256(SOURCES[name].encode()).hexdigest()
        assert facts['status'] == 'complete'
    refreshed = contexts.capture_file_contexts(root, graph['metadata'], rules)
    for record in refreshed.values():
        assert not record['files']
        assert record['coverage']['skipped']['source-changed'] == record['coverage']['eligible']


def test_budget_and_unsafe_paths(tmp_path, monkeypatch):
    """A path outside the checkout, a symlink and a byte limit never become facts."""
    root = tmp_path / 'src'
    _prepare(root)
    (root / 'alias.lua').symlink_to(root / 'client.lua')
    rules = _rules(ModStore(tmp_path / 'data'), root)
    hashes = {k: 'x' * 64 for k in ('../bad.lua', 'alias.lua', 'client.lua')}
    monkeypatch.setattr(contexts, 'MAX_BYTES', 4)
    output = contexts.capture_file_contexts(root, {'sourceFileHashes': hashes}, rules)['lua']
    assert not output['files']
    assert output['coverage']['skipped'] == {'unsafe-path': 1, 'unreadable': 1, 'byte-limit': 1}


def test_coverage_counts_truncated_files_separately_from_skips(tmp_path):
    """A file can pass the read budget but exceed the language fact budget."""
    pytest.importorskip('tree_sitter_language_pack')
    root = tmp_path / 'src'
    _prepare(root)
    source = b'-module(demo).\n' + b''.join(
        f'-record(rec{i}, {{field}}).\n'.encode() for i in range(100))
    (root / 'demo.erl').write_bytes(source)
    rules = _rules(ModStore(tmp_path / 'data'), root)
    metadata = {'sourceFileHashes': {'demo.erl': sha256(source).hexdigest()}}
    coverage = contexts.capture_file_contexts(root, metadata, rules)['erlang']['coverage']
    assert coverage['captured'] == coverage['truncatedFiles'] == 1
    assert coverage['truncated'] and not coverage['skipped']


def test_only_the_declared_language_can_use_a_strategy():
    """A custom manifest cannot route a foreign or secret-bearing file into a parser."""
    for lang, ext in [('hcl', '.tfvars'), ('lua', '.lua'), ('hcl', '.json')]:
        with pytest.raises(ValidationError):
            AnalysisProjectRule(id='foreign', language=lang, extensions=[ext], runtimeAnalysis='hcl-infrastructure-v1')


def test_checkout_honors_host_off_without_sharing_custom_mods(tmp_path):
    """A real private store inherits host restrictions and pins without copying the catalog."""
    from atlas.checkout_maps import CheckoutMaps
    from atlas.checkout_mod_search import search_mod_source

    root = tmp_path / 'repo'
    _prepare(root)
    data = tmp_path / 'data'
    host = ModStore(data)
    host.enable('language-erlang', None, False)
    manager = CheckoutMaps(data)
    store, _ = manager._new_store(tmp_path / 'private', None)
    try:
        rules = _rules(store.mods, root)
        assert {r['language'] for r in rules['projectRules']} == {'lua', 'hcl'}
        raw = SOURCES['worker.erl'].encode()
        assert search_mod_source(store.mods, 'worker.erl', raw, 'ping', 5) is None
        lua = next(r for r in rules['projectRules'] if r['language'] == 'lua')
        host.enable('language-lua', lua['modFingerprint'], True)
        host.set_analysis_auto(False)
        assert [r['language'] for r in _rules(store.mods, root)['projectRules']] == ['lua']
        host.enable('language-lua', None, False)
        assert not _rules(store.mods, root)['projectRules']
        assert store.mods.directory != host.directory and not store.mods.state_path.exists()
    finally:
        store.close()
        manager.close()
