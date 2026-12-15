"""Check the offline Erlang, R and Terraform build contract and real Graphify extraction."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('atlas_grammar_probe', ROOT / 'packaging/graphify_grammars.py')
grammars = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(grammars)


def test_offline_grammar_build_contract():
    """Ensure all provider pins are locked and PyInstaller limits the pack to Erlang and R."""
    for path in ('requirements.lock', 'resources/integrations/graphify/requirements.in'):
        requirements = (ROOT / path).read_text().splitlines()
        for name, version in grammars.INFRASTRUCTURE_PINS.items():
            assert f'{name}=={version}' in requirements
    build = (ROOT / 'packaging/build.py').read_text()
    spec = (ROOT / 'packaging/code_atlas.spec').read_text()
    assert build.index('check_infrastructure_grammars()') < build.index('native_manifest = build_overlay(')
    assert spec.index('check_infrastructure_grammars()') < spec.index('analysis = Analysis(')
    assert set(grammars.PACK_FIXTURES) == {'erlang', 'r'}
    assert 'for language in PACK_FIXTURES:' in spec
    assert "hiddenimports.append('tree_sitter_language_pack.bindings.' + language)" in spec
    assert "if module.name == 'tree_sitter_language_pack':\n        continue" in spec
    for language in grammars.PACK_FIXTURES:
        notice = ROOT / 'packaging/assets' / f'tree-sitter-{language}-NOTICE.txt'
        assert 'Copyright' in notice.read_text()


@pytest.mark.parametrize('missing', grammars.INFRASTRUCTURE_PINS)
def test_missing_dependency_fails_build(monkeypatch, missing):
    """Identify the exact missing package before starting a native build."""
    def version(name):
        """Return the target pin except for one missing distribution."""
        if name == missing:
            raise grammars.metadata.PackageNotFoundError(name)
        return grammars.INFRASTRUCTURE_PINS[name]

    root = SimpleNamespace(has_error=False, named_child_count=1)
    parser = SimpleNamespace(parse=lambda _: SimpleNamespace(root_node=root))
    runtime = SimpleNamespace(get_language=lambda _: 'erlang', Parser=lambda _: parser)
    monkeypatch.setattr(grammars.metadata, 'version', version)
    monkeypatch.setattr(grammars, 'import_module', lambda _: runtime)
    with pytest.raises(RuntimeError, match=missing + '=='):
        grammars.check_infrastructure_grammars()


def test_real_graphify_erlang_r_and_terraform(tmp_path):
    """Require real symbols and edges, since Graphify can return a file node on failure."""
    for module in ('tree_sitter_language_pack', 'tree_sitter_hcl', 'graphify'):
        if importlib.util.find_spec(module) is None:
            pytest.skip('The target build probe requires the locked Graphify environment')
    assert set(grammars.check_infrastructure_grammars()) == {'erlang', 'r', 'hcl'}
    from graphify.extractors.erlang import extract_erlang
    from graphify.extractors.r import extract_r
    from graphify.extractors.terraform import extract_terraform

    erlang = tmp_path / 'probe.erl'
    erlang.write_text('-module(probe).\n-export([ping/0]).\nping() -> ok.\n')
    script = tmp_path / 'probe.r'
    script.write_text('twice <- function(x) { x * 2 }\n')
    terraform = tmp_path / 'probe.tf'
    terraform.write_text('resource "aws_instance" "worker" {\n  ami = "sample"\n}\n')
    samples = [
        (extract_erlang(erlang), 'ping/0'),
        (extract_r(script), 'twice()'),
        (extract_terraform(terraform), 'aws_instance.worker'),
    ]
    for result, label in samples:
        assert not result.get('error')
        assert any(node['label'] == label for node in result['nodes'])
        assert result['edges']
