"""Language-first JS/TS declarations, advisory checks and bounded fallback."""

import json

import pytest

from atlas.language_analysis import javascript


def _scan(text, path='src/demo.ts'):
    """Use the same immutable bytes consumed by the capture pipeline."""
    return javascript.analyze(path, text.encode())


def _rules(report):
    """Expose the exact order of reported rule IDs."""
    return [item['rule'] for item in report['diagnostics']]


@pytest.mark.parametrize('ext', ['js', 'mjs', 'cjs', 'jsx', 'ts', 'mts', 'cts', 'tsx'])
def test_syntax_profiles_and_qualified_bindings(ext):
    """Classes, multiline arrows, nested objects and JS/TS-specific forms retain their owners."""
    typed = ext in {'ts', 'mts', 'cts', 'tsx'}
    extra = 'interface View { render(): void }' if typed else 'exports.save = value => persist(value)'
    jsx = '<button />' if ext.endswith('x') else '42'
    report = _scan(f'''export class Widget {{
  show() {{ return {jsx} }}
  read =
    async (key) => load(key)
}}
const helper = {{ fetch: function() {{}}, submit() {{}} }};
const call = (x) => x;
{extra}
''', 'src/example.' + ext)
    assert report['engine'] == ('tree-sitter-typescript' if typed else 'tree-sitter-javascript')
    assert report['status'] == 'complete'
    names = {row['qualifiedName']: row['line'] for row in report['declarations']}
    assert names['Widget.read'] == 3 and names['Widget.show'] == 2
    assert names['helper.submit'] == names['helper.fetch'] == 6 and names['call'] == 7
    assert names['View.render' if typed else 'save'] == 8
    assert report['diagnostics'] == []


def test_typescript_profiles_and_method_overloads_are_distinct():
    """Preserve signatures and implementation as separate occurrences in source order."""
    source = '''namespace Lib {
    type Key = number | string
    enum Mode { DEFAULT }
    abstract class Store<T> {
        abstract get(key: Key): T
        put(key: number): void
        put(key: Key) {}
    }
}
declare function bind(): void
'''
    declarations = _scan(source)['declarations']
    assert [row['qualifiedName'] for row in declarations] == [
        'Lib', 'Lib.Key', 'Lib.Mode', 'Lib.Store', 'Lib.Store.get',
        'Lib.Store.put', 'Lib.Store.put', 'bind']
    assert [row['line'] for row in declarations if row['label'] == 'put'] == [6, 7]


@pytest.mark.parametrize('ext', ['ts', 'js'])
def test_async_and_copy_diagnostics_are_anchored(ext):
    """Distinguish direct array literals from member calls on unknown receivers."""
    report = _scan('''async function run(xs) {
    xs.forEach(/* note */ async x => save(x));
    await ([1, 2].map(async value => read(value)));
    [1].filter(async function(item) { return keep(item); });
    new Promise(async (resolve) => resolve(1));
    return xs.reduce((acc, x) => [...acc, x], []);
}''', 'src/run.' + ext)
    assert _rules(report) == ['javascript.async-foreach', 'javascript.await-map',
                               'javascript.async-array-predicate', 'javascript.async-promise-executor',
                               'javascript.reduce-array-copy']
    assert [item['line'] for item in report['diagnostics']] == [2, 3, 4, 5, 6]
    assert [item['severity'] for item in report['diagnostics']] == ['info', 'warning', 'warning', 'warning', 'info']


def test_avoids_promises_wrapped_by_aggregation_comments_shadowed_bindings_and_other_spreads():
    """A matching substring, unrelated spread, synchronous callback or custom Promise is insufficient."""
    report = _scan('''class Promise {}
const s = 'xs.forEach(async()=>{})';
// values.find(async x => x)
async function run(xs) {
    await Promise.all(xs.map(async x => x));
    [1].map(async => async);
    xs.forEach(x => x);
    new Promise(async () => {});
    xs.reduce((acc, x) => [...x, acc], []);
    xs.reduce((acc, x) => [...acc, x], initial);
    return xs.map(async x => x);
}''')
    assert report['status'] == 'complete'
    assert report['diagnostics'] == []


def test_test_candidates_are_static_and_scoped():
    """Recognize runner aliases and test file conventions without swallowing arbitrary literals."""
    report = _scan('''import {it as check} from "vitest";
check.skip("handles zero", () => {});
check("computes result", async () => {});
check(dynamicTitle, () => {});
it("not imported", () => {});
''')
    assert report['tests'] == [
        {'name': 'handles zero', 'line': 2, 'mode': 'skip'},
        {'name': 'computes result', 'line': 3, 'mode': 'normal'},
    ]
    assert _scan('test.only("one", () => {});', 'a.spec.ts')['tests'][0]['mode'] == 'only'
    assert _scan('import type {it} from "vitest"; it("ignore", ()=>{});')['tests'] == []
    assert _scan('test("one", () => {});')['tests'] == []


def test_broken_syntax_keeps_other_declarations_without_publishing_source_or_paths():
    """Report partial files, never publish arbitrary expressions or error snippets."""
    source = '''const secret = "PRIVATE_PAYLOAD";
const = ;
function intact() {}
'''
    result = _scan(source)
    assert result['status'] == 'partial'
    assert 'javascript.syntax' in _rules(result)
    assert [row['label'] for row in result['declarations']] == ['intact']
    assert 'PRIVATE_PAYLOAD' not in json.dumps(result)
    assert _rules(javascript.analyze('file.ts', b'\xff')) == ['javascript.encoding']


def test_bounds_are_explicit_and_never_report_success():
    """Cap bytes, declarations and diagnostics independently."""
    for text in ['x' * (1024 * 1024 + 1),
                 ''.join('function f%d(){}\n' % i for i in range(520)),
                 '[].forEach(async x => x);\n' * 100]:
        result = _scan(text)
        assert result['status'] == 'partial' and result['truncated']
        assert len(result['declarations']) <= 512 and len(result['diagnostics']) <= 64


def test_reuses_host_tree_without_parsing_again(monkeypatch):
    """The host can share exactly the same tree and bytes on the file lookup path."""
    data = b'export const Card = () => <div/>;'
    tree = javascript._parser('.tsx').parse(data)
    expected = javascript.analyze('Card.tsx', data)
    monkeypatch.setattr(javascript, '_parser', lambda suffix: pytest.fail('unexpected reparse'))
    assert javascript.analyze('Card.tsx', data, tree=tree) == expected


def test_rejects_nonliteral_long_or_path_like_test_titles():
    """Only compact literal names are safe for the preview payload."""
    text = "test('/private/demo.js', () => {}); test('a\\nb', () => {}); test('" + 'x' * 121 + "', () => {});"
    assert _scan(text, 'input.test.ts')['tests'] == []


def test_grammar_import_failure_is_retryable(monkeypatch):
    """The host must be able to retry after installing a missing grammar."""
    def unavailable(module):
        """Simulate a grammar that cannot be imported, excluding its details from results."""
        raise ImportError('PRIVATE_ERROR')

    monkeypatch.setattr(javascript, 'import_module', unavailable)
    report = _scan('const viewed = () => true;')
    assert report['status'] == 'unavailable'
    assert _rules(report) == ['javascript.grammar']
    assert 'PRIVATE_ERROR' not in json.dumps(report)


def test_sparse_facts_keep_owner_and_count_uninteresting_nodes(monkeypatch):
    """Nested callbacks retain their owner and literal-heavy code cannot bypass the AST budget."""
    report = _scan('function outer() { if (x + 1) { const nested = () => x; } }')
    assert [row['qualifiedName'] for row in report['declarations']] == ['outer', 'outer.nested']
    monkeypatch.setattr(javascript, '_MAX_NODES', 24)
    limited = _scan('[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]; function after() {}')
    assert limited['status'] == 'partial'
    assert _rules(limited) == ['javascript.limit']
    assert limited['declarations'] == []


@pytest.mark.parametrize('ext', ['js', 'ts'])
def test_sparse_facts_preserve_late_shadowing_and_missing_tokens(ext):
    """A later local binding suppresses Promise advice even after the constructor call."""
    source = 'new Promise(async resolve => resolve(1));'
    path = 'example.' + ext
    assert _rules(_scan(source, path)) == ['javascript.async-promise-executor']
    assert _rules(_scan(source + ' const { Promise } = local;', path)) == []
    assert 'javascript.syntax' in _rules(_scan('function incomplete() { return 1;', path))
