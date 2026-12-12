"""Disassembly pilot contracts: captured text, no binary execution or guessed calls."""
import json
from pathlib import Path

import pytest

from atlas.document_mods import active_document_rules, select_document_rule
from atlas.documents.models import DocumentError
from atlas.documents.providers import available_providers, resolve_provider
from atlas.documents.store import DocumentStore
from atlas.mod_store import ModStore

ROOT = Path(__file__).resolve().parents[1]
LISTING = '''fixture: file format elf64-x86-64

Disassembly of section .text:

0000000000401000 <main>:
  401000: 85 c0                 test %eax,%eax
  401002: 74 0c                 je 401010 <main+0x10>
  401004: e8 17 00 00 00        callq 401020 <worker>
  401009: eb 05                 jmp 401010 <main+0x10>
  401010: c3                    retq
0000000000401020 <worker>:
  401020: ff d0                 callq *%rax
  401022: c3                    ret
'''


def parse(tmp_path, text=LISTING, options=None):
    """Read one synthetic captured listing and assert original bytes stay unchanged."""
    path = tmp_path / 'fixture.disasm'
    path.write_text(text, encoding='utf-8')
    original = path.read_bytes()
    provider = resolve_provider(path)
    result = provider.parse(path, options or {}, {})
    assert path.read_bytes() == original
    assert len(provider.runtime_fingerprint) == 64
    return result


def test_functions_blocks_direct_references_and_unresolved_indirect(tmp_path):
    result = parse(tmp_path)
    functions = [n for n in result['nodes'] if n['attributes'].get('disassemblyKind') == 'function']
    blocks = [n for n in result['nodes'] if n['attributes'].get('disassemblyKind') == 'basic-block']
    assert [n['label'] for n in functions] == ['main', 'worker']
    assert [n['attributes']['address'] for n in blocks] == ['0x401000', '0x401004', '0x401010', '0x401020']
    assert [e['referenceKind'] for e in result['edges']].count('direct-call') == 1
    assert [e['referenceKind'] for e in result['edges']].count('direct-branch') == 2
    assert result['coverage']['unresolvedTransfers'] == 1
    assert all(e['relation'] == 'references' and e['runtimeConfirmed'] is False for e in result['edges'])
    assert all(n['attributes'].get('targetStatus') == 'unresolved' for n in result['nodes'] if '*%rax' in n['text'])
    source_node = next(n for n in result['nodes'] if 'test %eax' in n['text'])
    loc = source_node['sourceLocator']
    assert LISTING[loc['characterStart']:loc['characterEnd']].rstrip() == source_node['text']
    assert result['coverage']['status'] == 'partial'
    assert result == parse(tmp_path)


def test_intel_syntax_comments_and_numeric_only_targets(tmp_path):
    text = LISTING.replace('test %eax,%eax', 'test eax,eax').replace('callq 401020 <worker>', 'call 0x401020 # worker')
    result = parse(tmp_path, text)
    assert sum(e['referenceKind'] == 'direct-call' for e in result['edges']) == 1
    text = text.replace('call 0x401020 # worker', 'call QWORD PTR [rax+8]')
    assert not any(e['referenceKind'] == 'direct-call' for e in parse(tmp_path, text)['edges'])


@pytest.mark.parametrize('text,code', [
    ('#!/bin/sh\necho do-not-run\n', 'FORMAT_UNSUPPORTED'),
    (LISTING.replace('elf64-x86-64', 'elf64-littleaarch64'), 'FORMAT_UNSUPPORTED'),
    (LISTING.replace('401002:', '401000:'), 'INVALID_DISASSEMBLY'),
    (LISTING.replace('401000: 85', '401001: 85'), 'INVALID_DISASSEMBLY'),
    (LISTING + 'x' * 8193, 'TOKEN_LIMIT'),
])
def test_unsupported_or_malformed_input_fails_explicitly(tmp_path, text, code):
    with pytest.raises(DocumentError) as error:
        parse(tmp_path, text)
    assert error.value.code == code


@pytest.mark.parametrize('options', [{'maxInputBytes': 10}, {'maxNodes': 3}, {'maxDepth': 1}])
def test_existing_document_budgets_apply(tmp_path, options):
    with pytest.raises(DocumentError):
        parse(tmp_path, options=options)


def test_unknown_lines_split_blocks_without_inventing_fallthrough(tmp_path):
    text = LISTING.replace('  401002:', 'unsupported instruction text\n  401002:')
    result = parse(tmp_path, text)
    assert result['coverage']['unsupportedLines'] == 1
    assert not any(e['instructionAddress'] == '0x401000' for e in result['edges'])


def test_duplicate_section_addresses_and_symbol_mismatch_do_not_guess(tmp_path):
    # Repeated addresses across object listings are not a unique call destination.
    duplicated = LISTING + '\n0000000000401020 <other>:\n  401020: c3 ret\n'
    assert not any(e['referenceKind'] == 'direct-call' for e in parse(tmp_path, duplicated)['edges'])
    mismatch = LISTING.replace('callq 401020 <worker>', 'callq 401020 <different>')
    assert not any(e['referenceKind'] == 'direct-call' for e in parse(tmp_path, mismatch)['edges'])


def test_manifest_discovery_auto_rules_and_provider_registry(tmp_path):
    store = ModStore(tmp_path / 'mods-state', ROOT / 'mods')
    item = next(m for m in store.catalog(internal=True)['mods'] if m['id'] == 'language-disassembly')
    assert item['status'] != 'error' and item['manifest']['wiki']['pages']
    inventory = {'files': ['fixture.objdump'], 'truncated': False}
    rules = active_document_rules(store, inventory=inventory)
    assert select_document_rule(rules, 'fixture.objdump')['strategy'] == 'document-disassembly-v1'
    provider = next(p for p in available_providers() if p['id'] == 'document-disassembly')
    assert provider['status'] == 'available'
    assert provider['formats'] == ['.disasm', '.objdump']


def test_real_document_worker_snapshot_queries_and_failure_isolation(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'good.objdump').write_text(LISTING)
    (project / 'bad.objdump').write_text('unsupported format')
    store = DocumentStore(tmp_path / 'storage', project)
    try:
        job = store.ensure('pilot', ['bad.objdump', 'good.objdump'], allow_partial=True)
        result = store.wait(job['id'], 20)
        assert result['status'] == 'completed', result
        graph = store.graph('pilot')
        assert any(n['label'] == 'worker' for n in graph['nodes']), {'job': result, 'graph': graph}
        assert any(e.get('referenceKind') == 'direct-call' for e in graph['edges'])
        assert store.search('pilot', 'worker')['items']
        snapshot = result['snapshotId']
        (project / 'good.objdump').unlink()
        assert store.graph('pilot', snapshot_id=snapshot) == graph
    finally:
        store.close()


@pytest.mark.parametrize('instruction', ['iretq', 'sysretq', 'retf', 'repz retq', 'notrack jmp rax'])
def test_opaque_control_transfers_never_invent_fallthrough(tmp_path, instruction):
    text = (f'fixture: file format elf64-x86-64\nDisassembly of section .text:\n'
            f'0000000000001000 <entry>:\n  1000: 48 cf {instruction}\n'
            '  1002: 90 nop\n  1003: eb fd jmp 1002 <entry+0x2>\n')
    result = parse(tmp_path, text)
    assert not any(e['instructionAddress'] == '0x1000' for e in result['edges'])
    assert result['coverage']['unresolvedTransfers'] == 1
    item = next(n for n in result['nodes'] if n['attributes'].get('address') == '0x1000' and n['kind'] == 'code')
    assert item['attributes']['targetStatus'] == 'unresolved'
