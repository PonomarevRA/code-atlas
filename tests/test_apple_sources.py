"""Regression cases for GPU symbols in a working tree and the published graph."""

from hashlib import sha256
import pytest

from atlas.build_progress import early_search_capabilities
from atlas.graphify_adapter import build_graph
from test_checkout_file_search import running_checkout
from test_checkout_web_search import _proxy_search

SHADER = '''// kernel void decoy() {}
inline float square(float x) { return x * x; }
kernel void predict(device float *out [[buffer(0)]], uint i [[thread_position_in_grid]]) {
    out[i] = square(out[i]);
}
'''
HOST = '''#include "bridge.h"
static id<MTLDevice> device;
void load(void) { gpu_pipeline(device, @"predict"); }
'''
MIXED = '''#import <Foundation/Foundation.h>
int encode(int x) { return x; }
@implementation Model
- (int)run:(int)x at:(int)pos { return encode(x); }
@end
'''


@pytest.mark.parametrize('name,source,query,language,symbol,line', [
    ('score.metal', SHADER, 'PREDICT', 'metal', 'predict', 3),
    ('host.m', HOST, 'load', 'objc', 'load', 3),
    ('host.mm', MIXED, 'Model.run:at:', 'objc', 'run:at:', 4),
    ('bridge.h', '#import <Metal/Metal.h>\nvoid load(id<MTLDevice> device);\n', 'load', 'objc', 'load', 2),
])
def test_apple_declarations_while_building(running_checkout, name, source, query, language, symbol, line):
    """The MCP result uses original parameter spelling, coordinates and raw hashes."""
    raw = b'\xef\xbb\xbf' + source.replace('\n', '\r\n').encode()
    running_checkout[3].with_name(name).write_bytes(raw)
    result = _proxy_search(running_checkout, name, query)
    assert result['sourceHash'] == sha256(raw).hexdigest()
    assert result['language'] == language
    assert result['coverage']['status'] == 'complete'
    declaration, = result['declarations']
    assert (declaration['name'], declaration['line']) == (symbol, line)
    if language == 'metal':
        assert 'device float *out' in declaration['parameterList']
        assert result['coverage']['parserView'] == 'metal-qualifiers-v1'
    if name.endswith('.h'):
        assert declaration['kind'] == 'prototype'


def test_metal_binding_is_only_literal_evidence(running_checkout):
    """Looking for a shader string in the host must not manufacture a declaration."""
    running_checkout[3].with_name('gpu.m').write_text(HOST)
    result = _proxy_search(running_checkout, 'gpu.m', 'predict')
    assert result['declarations'] == []
    assert result['literalMatches'] == {'lines': [3], 'truncated': False}
    assert early_search_capabilities({'m': 2, 'metal': 2})['metal']['preview'] == 'file-only'


def test_matlab_is_not_objc(running_checkout):
    """A MATLAB extension without language evidence stays unsupported."""
    client, _, _, source, sid = running_checkout
    source.with_name('matrix.m').write_text('% id<MTLDevice>\nfunction y = square(x)\ny=x*x;\nend\n')
    assert client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': 'matrix.m'}).status_code == 415


def test_apple_graph_and_invalid_shader(tmp_path):
    """The worker keeps selectors and host functions, only recovering valid MSL bodies."""
    root = tmp_path / 'project'
    root.mkdir()
    for file, text in [('gpu.m', HOST), ('model.m', MIXED), ('score.metal', SHADER),
                       ('broken.metal', 'kernel void broken(device float *v) { v[0] = ]; }'),
                       ('sample.m', 'function y = sample(x)\ny=x^2;\nend\n')]:
        (root / file).write_text(text)
    for _ in range(2):
        graph = build_graph(root, tmp_path / 'out')
        issues = graph['metadata']['analysisDiagnostics']['issues']
        assert {item['path'] for item in issues} == {'sample.m', 'broken.metal'}
        view, = graph['metadata']['parserAdaptations']['files']
        assert view['sourceHash'] == sha256(SHADER.encode()).hexdigest()
        assert view['language'] == 'metal' and view['byteOffsetsPreserved']
        assert len(view['edits']) == 2  # Skip the example in the comment.
        labels = {(node['file'], node['label'], node.get('line')) for node in graph['nodes']}
        assert {('score.metal', 'predict()', 3), ('gpu.m', 'load()', 3),
                ('model.m', 'encode()', 2), ('model.m', '-runat', 4)} <= labels
        assert not any('decoy' in name or name == 'broken()' for _, name, _ in labels)
