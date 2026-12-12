"""YAML memory supports automatic runtime selection, honest manual fallback and Atlas nodes."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from atlas.map_modules import contribute_memory, _strings

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def validator():
    """Use the installed optional skill when the checkout does not include local tools."""
    default = ROOT / '.agents/skills/agent-memory/scripts/validate_memory.py'
    script = Path(os.environ.get('ATLAS_AGENT_MEMORY_VALIDATOR', default)).resolve()
    if not script.is_file():
        pytest.skip('Set ATLAS_AGENT_MEMORY_VALIDATOR to the installed agent-memory validator')
    return script


def test_project_memory_automatically_selects_a_yaml_runtime(validator):
    """Start without site packages; the shipped CLI may use an existing trusted environment."""
    result = subprocess.run([sys.executable, '-I', '-S', '-B', str(validator), str(ROOT), '--mode', 'compatible', '--json'],
                            capture_output=True, text=True, timeout=30)
    report = json.loads(result.stdout)
    if any(row['code'] == 'parser_unavailable' for row in report['findings']):
        pytest.skip('No optional PyYAML runtime is available for automated YAML checking')
    assert result.returncode == 0, result.stdout + result.stderr
    assert report['errors'] == 0 and report['objects'] > 0
    assert 'validating with PyYAML' in result.stderr


def test_explicit_missing_parser_is_a_read_only_diagnostic(validator):
    """Manual work stays possible, while the helper never labels unparsed YAML as validated."""
    registry = ROOT / 'docs/agent-memory/registry.a2a.yaml'
    before = registry.read_bytes()
    result = subprocess.run([sys.executable, '-I', '-S', '-B', str(validator), str(ROOT), '--json', '--no-runtime-discovery'],
                            capture_output=True, text=True, timeout=30)
    report = json.loads(result.stdout)
    assert result.returncode != 0
    assert any(row['code'] == 'parser_unavailable' for row in report['findings'])
    assert registry.read_bytes() == before


def test_all_yaml_records_remain_visible_to_atlas():
    """Every current ID, title and description survives the return to YAML; registries are skipped."""
    yaml = pytest.importorskip('yaml')
    expected = {}
    for path in (ROOT / 'docs/agent-memory').rglob('*.a2a.yaml'):
        value = yaml.safe_load(path.read_text(encoding='utf-8'))
        if value.get('schema') == 'agent-memory-object/v1':
            summary = value.get('summary', '').strip()
            payload = ' '.join(_strings(value.get('payload'))).strip()
            description = ' '.join(part for part in (summary, payload) if part)[:1200]
            expected['memory:' + value['id']] = (value['title'], description)
    actual = {node['id']: (node['label'], node['description']) for node in contribute_memory(ROOT)['nodes']}
    assert expected and actual == expected
