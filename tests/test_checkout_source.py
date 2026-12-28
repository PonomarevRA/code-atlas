"""Source reads must reproduce whole syntax ranges or report why they cannot."""

from hashlib import sha256
import json

import pytest

from atlas.checkout_source import SourceRequest, read_source
from atlas.store import StoreError


def fixture(root, filename, text, name, line, bom=False):
    """Make independently hashed source bytes and a minimal pinned graph."""
    content = (b'\xef\xbb\xbf' if bom else b'') + text.encode()
    (root / filename).write_bytes(content)
    node = dict(id='n', file=filename, line=line, label=name + '()', kind='method')
    return {'metadata': {'sourceFileHashes': {filename: sha256(content).hexdigest()},
                         'analysisDiagnostics': {'analysisStatus': 'partial', 'failedFileCount': 1}},
            'nodes': [node], 'edges': []}


def read(root, graph, **options):
    """Run one private read with deterministic scope and verify its serialized budget."""
    request = SourceRequest(**{'nodeId': 'n', 'snapshotId': 's', **options})
    result = read_source(root, graph, 'a' * 32, request)
    assert result['cost']['bytes'] == len(json.dumps(result, ensure_ascii=False).encode()) <= request.capacity
    return result


def test_field_unavailable_points_to_signature_instead_of_repeating_search(tmp_path):
    """A field has no method span, but a caller can inspect the static initializer."""
    graph = fixture(tmp_path, 'file.py', 'WAIT_SECONDS = 12', 'WAIT_SECONDS', 1)
    graph['nodes'][0]['kind'] = 'field'
    result = read(tmp_path, graph)
    assert result['status'] == 'unavailable' and not result['complete']
    assert result['retry'] == 'describe_checkout_node' and result['sections'] == ['signature']


@pytest.mark.parametrize('filename,before,body,after,line,owners', [
    ('f.py', 'def outer():\r\n', '    @cache\r\n    def run(\r\n        x):\r\n        return "Привет"\r\n',
     '    return run\r\n', 3, ['outer']),
    ('f.ts', 'class X {\n', '  @memo()\n  run(x: string) { return x; }\n', '}\n', 3, ['X']),
    ('f.tsx', '', 'export const run = (n: number) => <div>{n}</div>;', '', 1, []),
    ('f.js', '', 'export function run(n) { return n; }', ' function other(){}', 1, []),
    ('f.cs', 'partial class C {\n#if DEBUG\n', ' [A]\n public void run(\n int x) {}\n',
     '#endif\n void run(string x) {}\n}', 4, ['C']),
])
def test_exact_ranges(tmp_path, filename, before, body, after, line, owners):
    """Adjacent declarations and overloads never leak into the selected source."""
    graph = fixture(tmp_path, filename, before + body + after, 'run', line, bom=True)
    result = read(tmp_path, graph)
    assert result['complete'] and result['text'] == body
    assert result['line'] == before.count('\n') + 1
    assert result['owners'] == owners
    assert result['conditions'] == (['#if DEBUG'] if filename == 'f.cs' else [])
    assert result['sourceByteHash'] == sha256((tmp_path / filename).read_bytes()).hexdigest()
    assert result['analysis']['failedFileCount'] == 1


def test_long_line_and_cursor(tmp_path):
    """Character offsets reconstruct a long escaped Unicode line without overlap."""
    source = '# docs\n@tag\ndef run():\n    return "' + '雪😀'*1400 + '"'
    graph = fixture(tmp_path, 'f.py', source, 'run', 3)
    assert read(tmp_path, graph)['text'] == source[len('# docs\n'):]
    chunks, cursor = [], None
    while True:
        page = read(tmp_path, graph, cursor=cursor, includeDocumentation=True, maxBytes=1280)
        assert page['charOffset'] == sum(map(len, chunks))
        chunks.append(page['text'])
        cursor = page['nextCursor']
        if not cursor:
            break
        assert page['status'] == 'partial' and not page['complete']
        with pytest.raises(StoreError):
            read(tmp_path, graph, includeDocumentation=True, cursor=cursor.split('.')[0] + '.1')
        with pytest.raises(StoreError) as error:
            read(tmp_path, graph, cursor=cursor)
        assert error.value.status == 409
    assert len(chunks) > 1 and ''.join(chunks) == source
    with pytest.raises(StoreError) as error:
        read(tmp_path, graph, maxTokens=0)
    assert error.value.status == 413


@pytest.mark.parametrize('source,line,reason', [
    ('def run(): pass', 3, 'declaration_not_found'),
    ('def run(:', 1, 'incomplete_syntax'),
    ('def run():\x00', 1, 'source_unavailable'),
    ('def other(): pass', 1, 'declaration_not_found'),
])
def test_no_guess(tmp_path, source, line, reason):
    """Malformed or stale coordinates must not fall back to a neighboring method."""
    result = read(tmp_path, fixture(tmp_path, 'f.py', source, 'run', line))
    assert not result['complete'] and result['reason'] == reason and 'text' not in result


def test_reject_snapshot_conflicts_and_escape(tmp_path):
    """Caller hash, snapshot hash, node membership and confinement are independent."""
    root = tmp_path / 'project'
    root.mkdir()
    graph = fixture(root, 'f.py', 'def run(): pass', 'run', 1)
    for options in ({'expectedSourceHash': '0'*64}, {'nodeId': 'other'}):
        with pytest.raises(StoreError):
            read(root, graph, **options)
    path = root / 'f.py'
    path.write_text('def run(): return 1')
    with pytest.raises(StoreError):
        read(root, graph)
    path.rename(tmp_path / 'outside')
    path.symlink_to(tmp_path / 'outside')
    result = read(root, graph)
    assert result['reason'] == 'source_unavailable' and 'text' not in result


def test_replaced_after_read(tmp_path, monkeypatch):
    """Even a byte-identical replacement invalidates a pinned file descriptor."""
    from atlas import checkout_source
    original = checkout_source.read_node_source
    graph = fixture(tmp_path, 'f.py', 'def run(): pass', 'run', 1)

    def swap(*args, **kwargs):
        """Replace a file between the verified read and publication."""
        result = original(*args, **kwargs)
        (tmp_path / 'other').write_text(result['text'])
        (tmp_path / 'other').replace(tmp_path / 'f.py')
        return result

    monkeypatch.setattr(checkout_source, 'read_node_source', swap)
    with pytest.raises(StoreError) as error:
        read(tmp_path, graph)
    assert error.value.status == 409


@pytest.mark.parametrize('body', ['def run():', 'def run():\n    if True:\n'])
def test_empty_python_suite_is_unavailable(tmp_path, body):
    """Do not accept the parser's empty block recovery as a complete method."""
    graph = fixture(tmp_path, 'file.py', body, 'run', 1)
    assert read(tmp_path, graph)['reason'] == 'incomplete_syntax'


@pytest.mark.parametrize('filename,body,owners', [
    ('file.js', 'const outer = () => {\n function run() {}\n};', ['outer']),
    ('file.cs', 'namespace Ns.One;\nclass X { public void run() {} }', ['Ns.One', 'X']),
])
def test_non_block_owners(tmp_path, filename, body, owners):
    """Arrow bindings and file-scoped namespaces supply lexical context."""
    graph = fixture(tmp_path, filename, body, 'run', 2)
    assert read(tmp_path, graph)['owners'] == owners


@pytest.mark.parametrize('file,body,line,owner,params,reason', [
    ('f.py', 'class A:\n    def run(self): return 1\nclass B:\n    def run(self): return 2\n',
     4, 'A', '(self)', 'owner_mismatch'),
    ('f.cs', 'class C {\n int run(int n) => 1;\n int run(string s) => 2;\n}',
     3, 'C', '(int n)', 'overload_mismatch'),
])
def test_reject_conflicting_snapshot_anchor(tmp_path, file, body, line, owner, params, reason):
    """A correct file hash cannot validate a stale coordinate pointing at another method."""
    graph = fixture(tmp_path, file, body, 'run', line)
    graph['nodes'][0]['callableFacts'] = dict(sourceKind='snapshot-captured-source',
                                             declaringType=owner, parameterList=params)
    assert read(tmp_path, graph)['reason'] == reason
    graph['nodes'][0]['line'] = 2
    assert read(tmp_path, graph)['status'] == 'exact'


@pytest.mark.parametrize('file,body,correct,wrong,owner,params', [
    ('f.py', 'def run(): return 1\ndef outer():\n    def run(): return 2\n    return run()\n',
     1, 3, 'f.py', '()'),
    ('f.py', 'class A:\n    def run(self): return 1\n    def other(self):\n        def run(self): return 2\n',
     2, 4, 'A', '(self)'),
    ('f.ts', 'export function run() {}\nfunction outer() {\n function run() {}\n}',
     1, 3, 'f.ts', '()'),
    ('f.py', 'class A:\n    def run(self): return 1\nclass B:\n    class A:\n        def run(self): return 2\n',
     2, 5, 'A', '(self)'),
    ('f.ts', 'export function run(): number {return 1;}\nclass B {\n run(): number {return 2;}\n}',
     1, 3, 'f.ts', '()'),
])
def test_owner_identity_is_not_a_suffix(tmp_path, file, body, correct, wrong, owner, params):
    """Treat a module, top-level class, and nested namesake as distinct scopes."""
    graph = fixture(tmp_path, file, body, 'run', wrong)
    graph['nodes'][0]['callableFacts'] = dict(sourceKind='snapshot-captured-source',
                                             declaringType=owner, parameterList=params)
    assert read(tmp_path, graph)['reason'] == 'owner_mismatch'
    graph['nodes'][0]['line'] = correct
    assert read(tmp_path, graph)['status'] == 'exact'
