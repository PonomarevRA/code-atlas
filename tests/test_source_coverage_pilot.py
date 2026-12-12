"""Regress exact TS source anchoring and resumable infrastructure file budgets."""
from hashlib import sha256
from pathlib import Path
import pytest
from atlas.position_context import PositionContextInput, build_position_context
from atlas.source_provenance import source_provenance
from atlas.infrastructure.index import infrastructure_index
from atlas.execution_path import ExecutionPathError


def test_typescript_position_uses_file_identity_even_without_member_capture(tmp_path):
    """A raw TS declaration has an exact anchor using extraction-time file proof."""
    code = 'export async function generateValidatedGraph(value: string) {\n return value;\n}\n'
    (tmp_path / 'planner.ts').write_text(code)
    digest = sha256(code.encode()).hexdigest()
    graph = {'nodes': [{'id': 'planner', 'label': 'generateValidatedGraph()', 'kind': 'symbol',
                        'file': 'planner.ts', 'line': 1}], 'edges': [],
             'metadata': {'sourceFileHashes': {'planner.ts': digest}}}
    body = PositionContextInput(snapshotId='s', file='planner.ts', line=2)
    result = build_position_context(tmp_path, graph, body)
    assert result['status'] == 'resolved'
    assert result['anchorId'] == 'planner'
    assert result['sourceProvenance']['status'] == 'match'
    (tmp_path / 'planner.ts').write_text(code.replace('return value', 'return value + value'))
    changed = build_position_context(tmp_path, graph, body)
    assert changed['sourceProvenance']['status'] == 'changed'
    assert changed['status'] == 'unknown'


def test_file_and_node_hash_conflict_cannot_prove_source():
    """File-level fallback must not override conflicting captured symbol bytes."""
    node = {'file': 'code.ts', 'complexity': {'sourceKind':'snapshot-captured-source','sourceHash':'a'*64}}
    result = source_provenance({'metadata':{'sourceFileHashes':{'code.ts':'b'*64}}},node,
                              {'sourceKind':'working-tree','sourceByteHash':'b'*64},'s')
    assert result['reason'] == 'captured-hash-conflict'
    assert result['status'] == 'unknown'


def test_source_pages_reach_file_1201_and_fence_changes(tmp_path):
    """Every candidate has a bounded page; changed sources reject continuation."""
    nodes = []
    for number in range(1205):
        name = f'f{number:04}.py'
        (tmp_path / name).write_text('pass\n')
        nodes.append({'id': name, 'file': name})
    graph = {'nodes': nodes, 'edges': []}
    first = infrastructure_index(tmp_path, graph, 'page-test')
    assert first.coverage['processedFiles'] == 1200
    assert first.coverage['nextFileOffset'] == 1200
    revision = first.coverage['sourceRevision']
    second = infrastructure_index(tmp_path, graph, 'page-test', file_offset=1200, expected_revision=revision)
    assert second.coverage['processedFiles'] == 5
    assert second.coverage['nextFileOffset'] is None
    assert not second.coverage['complete']
    assert not second.coverage['crossPageBindingsComplete']
    assert set(first.sources).isdisjoint(second.sources)
    assert set(first.sources) | set(second.sources) == {n['file'] for n in nodes}
    (tmp_path / 'f1204.py').write_text('changed = True\n')
    with pytest.raises(ExecutionPathError) as error:
        infrastructure_index(tmp_path, graph, 'page-test', file_offset=1200, expected_revision=revision)
    assert error.value.status == 409
    with pytest.raises(ValueError):
        infrastructure_index(tmp_path, graph, 'page-test', file_offset=True)


def test_code_continuation_requires_full_mode_and_source_revision():
    """Reject requests that could silently skip extraction or mix source revisions."""
    from atlas.architecture_overview import build_overview, ArchitectureOverviewInput
    from atlas.store import StoreError
    from pydantic import ValidationError
    for kwargs in ({'discovery':'configuration','code_offset':1}, {'discovery':'full','code_offset':1}):
        with pytest.raises(StoreError):
            build_overview([], 's', [], 'repo', **kwargs)
    with pytest.raises(ValidationError):
        ArchitectureOverviewInput(snapshotId='s', codeOffset=True)
    with pytest.raises(ValidationError):
        ArchitectureOverviewInput(snapshotId='s', expectedCodeRevision='bad')


def test_extraction_report_pins_all_source_hashes_and_rejects_tampering(tmp_path):
    """The worker certifies source bytes even if no member-enrichment pass visits them."""
    import json
    from atlas.integrations.graphify.adapter import build_graph
    from atlas.integrations.graphify.chunking import read_chunk_report
    root = tmp_path / 'repo'
    root.mkdir()
    text = 'export function value(): number { return 1; }\n'
    (root / 'value.ts').write_text(text)
    output = tmp_path / 'map'
    graph = build_graph(root, output)
    assert graph['metadata']['sourceFileHashes']['value.ts'] == sha256(text.encode()).hexdigest()
    report = read_chunk_report(output)
    assert report['sourceFiles'][0]['file'] == 'value.ts'
    report['sourceFiles'][0]['sha256'] = '0' * 64
    path = output / 'graphify-out' / 'atlas-chunks.json'
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match='fingerprint mismatch'):
        read_chunk_report(output)
