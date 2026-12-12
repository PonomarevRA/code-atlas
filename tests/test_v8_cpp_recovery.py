"""Recognized V8 macros recover declarations while damaged C++ remains partial."""
from atlas.enrichment_pipeline import enrich_snapshot
from atlas.graphify_adapter import build_graph

V8 = '// Copyright 2026 the V8 project authors. All rights reserved.\n'


def test_v8_annotation_fence_retains_original_source_bytes(tmp_path):
    """Retry C++ declaration markers and C++ headers without masking invalid bodies."""
    source = tmp_path / 'sources'
    source.mkdir()
    files = {
        'annotated.cc': V8 + 'namespace v8 {\nV8_WARN_UNUSED_RESULT int parse() { return 7; }\n}\n',
        'namespace.h': V8 + '#include "src/builtins/header.h"\nnamespace/**/v8 {\nstruct Demo { int Value() { return 1; } };\n}\n',
        'damaged.cc': V8 + 'namespace v8 {\nint valid() { return 7; }\nV8_WARN_UNUSED_RESULT int broken() { return ; ] }\n}\n',
        'unrelated.cc': 'namespace unrelated {\nV8_WARN_UNUSED_RESULT int unrelated() { return 7; }\n}\n',
    }
    for file, text in files.items():
        (source / file).write_text(text)
    raw = build_graph(source, tmp_path / 'output')
    diagnostics = raw['metadata']['analysisDiagnostics']
    assert {issue['path'] for issue in diagnostics['issues']} == {'damaged.cc', 'unrelated.cc'}
    evidence = {entry['path']: entry for entry in raw['metadata']['parserAdaptations']['files']}
    assert evidence['annotated.cc']['policy'] == 'v8-cpp-declaration-annotations-v1'
    assert evidence['annotated.cc']['byteOffsetsPreserved']
    assert evidence['namespace.h']['policy'] == 'v8-cpp-header-grammar-v1'
    assert evidence['namespace.h']['sourceHash'] == evidence['namespace.h']['parserViewHash']

    graph = enrich_snapshot(raw, source)
    issue = next(item for item in graph['metadata']['analysisDiagnostics']['issues'] if item['path'] == 'damaged.cc')
    assert issue['recoveredMemberCount'] >= 1
    assert any(node['file'] == 'damaged.cc' and node['label'] == 'valid()' for node in graph['nodes'])
    assert not any(node['file'] == 'damaged.cc' and node['label'] == 'broken()' for node in graph['nodes'])
    assert {file: (source / file).read_text() for file in files} == files
