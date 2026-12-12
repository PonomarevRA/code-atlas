"""Contract checks for safe, file-local Java and Go analysis."""

import json

import pytest

from atlas.language_analysis import java_go as analyzer


def test_java_nested_types_and_tests():
    """Keep lexical owners for constructors and overloaded methods on their own lines."""
    source = b"""package demo.billing;
import org.junit.jupiter.api.Test;
class Invoice {
    Invoice() {}
    record Details(int amount) { Details { } }
    interface Rule { int apply(); }
    int total() { return 0; }
    int total(int tax) { return tax; }
    @Test
    void calculates() {}
    @org.junit.jupiter.params.ParameterizedTest void taxed(int tax) {}
}
"""
    result = analyzer.analyze('src/Invoice.java', source)
    assert (result['engine'], result['status']) == ('tree-sitter-java', 'complete')
    assert [(row['kind'], row['qualifiedName'], row['line']) for row in result['declarations']] == [
        ('class', 'demo.billing.Invoice', 3),
        ('constructor', 'demo.billing.Invoice.Invoice', 4),
        ('record', 'demo.billing.Invoice.Details', 5),
        ('constructor', 'demo.billing.Invoice.Details.Details', 5),
        ('interface', 'demo.billing.Invoice.Rule', 6),
        ('method', 'demo.billing.Invoice.Rule.apply', 6),
        ('method', 'demo.billing.Invoice.total', 7),
        ('method', 'demo.billing.Invoice.total', 8),
        ('method', 'demo.billing.Invoice.calculates', 10),
        ('method', 'demo.billing.Invoice.taxed', 11),
    ]
    assert [(item['framework'], item['name']) for item in result['tests']] == [
        ('junit5', 'calculates'), ('junit5', 'taxed')]


def test_java_local_annotation_is_not_a_junit_candidate():
    """A later local annotation can shadow an earlier import."""
    source = b"""import org.junit.Test;
class Demo {
    @Test void shadowed() {}
    @interface Test {}
    @org.junit.Test void qualified() {}
}"""
    assert [t['name'] for t in analyzer.analyze('Demo.java', source)['tests']] == ['qualified']
    assert not analyzer.analyze('Demo.java', b'class Demo { @Test void foo() {} }')['tests']


def test_java_string_comparison_is_evidence_bounded():
    """Report direct literal/identifier comparisons without returning literal text."""
    result = analyzer.analyze('Safe.java', b"""class Safe {
    boolean check(String label) {
        // label == "comment"
        return label == "private-value" || "private-value" != label
            || label == null || label.equals("literal") || 1 == 2;
    }
}""")
    assert result['status'] == 'complete'
    assert [(d['rule'], d['line']) for d in result['diagnostics']] == [
        ('java.string-reference-equality', 4), ('java.string-reference-equality', 4)]
    assert 'private-value' not in json.dumps(result)


def test_go_receiver_interface_and_deferred_cleanup():
    """The enclosing function for an immediate closure ends before the next iteration."""
    result = analyzer.analyze('data.go', b"""package data
type Reader interface { Read() }
type Key = int
type Cache[T any] struct {}
func (c *Cache[T]) Read() {
    defer cleanup()
    for range items {
        defer cleanup()
        func(){ defer cleanup() }()
    }
    defer cleanup()
}
""")
    assert (result['engine'], result['status']) == ('tree-sitter-go', 'complete')
    assert [row['qualifiedName'] for row in result['declarations']] == [
        'data.Reader', 'data.Reader.Read', 'data.Key', 'data.Cache', 'data.Cache.Read']
    assert [(d['rule'], d['line']) for d in result['diagnostics']] == [('go.defer-in-loop', 8)]


def test_go_tests_require_file_name_import_and_signature():
    """Ignore helper methods, unrelated packages and unrecognized test shapes."""
    source = b"""package data_test
import tt "testing"
func TestRead(t *tt.T) {}
func BenchmarkRead(b *tt.B) {}
func FuzzRead(f *tt.F) {}
func Testhelper(t *tt.T) {}
func TestWrong(t *tt.B) {}
func TestReturn(t *tt.T) int { return 1 }
func TestMany(x, y *tt.T) {}
func (d Data) TestMethod(t *tt.T) {}
"""
    result = analyzer.analyze('data_test.go', source)
    assert [t['name'] for t in result['tests']] == ['TestRead', 'BenchmarkRead', 'FuzzRead']
    assert not analyzer.analyze('data.go', source)['tests']
    assert not analyzer.analyze('data_test.go', source.replace(b'"testing"', b'"demo/testing"'))['tests']


@pytest.mark.parametrize('path,source', [
    ('a.java', b'class A { void ok() {} void fail() { int x = ; } }'),
    ('a.go', b'package demo\nfunc ok() {}\nfunc fail(){ x := }'),
])
def test_syntax_errors_do_not_remove_healthy_siblings(path, source):
    """Mark broken input explicitly while keeping complete sibling declarations."""
    result = analyzer.analyze(path, source)
    assert result['status'] == 'partial'
    assert any(d['rule'].endswith('.syntax') for d in result['diagnostics'])
    assert 'ok' in [item['label'] for item in result['declarations']]


@pytest.mark.parametrize('path', ['a.java', 'a.go'])
def test_invalid_input_and_limits(path, monkeypatch):
    """Keep every escape path explicit and prevent accidental full-file retries."""
    assert analyzer.analyze(path, b'\xff')['status'] == 'partial'
    assert analyzer.analyze(path, b'x' * (analyzer._MAX_BYTES + 1))['status'] == 'partial'
    monkeypatch.setattr(analyzer, '_MAX_DECLARATIONS', 1)
    source = b'package x\nfunc f(){}\nfunc g(){}' if path.endswith('.go') else b'class X { void f() {} }'
    result = analyzer.analyze(path, source)
    assert result['status'] == 'partial' and len(result['declarations']) == 1
    assert result['diagnostics'][0]['rule'].endswith('.limit')


@pytest.mark.parametrize('java,path,data', [
    (True, 'A.java', b'class A { boolean test(String s) { return s == "x"; } }'),
    (False, 'a.go', b'package p\nfunc load(){for {defer f()}}'),
])
def test_host_tree_reuses_exact_grammar_without_reparse(monkeypatch, java, path, data):
    """The host can supply its parsed tree without changing the report."""
    from tree_sitter import Parser

    def unexpected_grammar(_):
        """Catch accidental second parses, even if a parser is inexpensive."""
        pytest.fail('host tree must bypass parser initialization')

    tree = Parser(analyzer._grammar(java)).parse(data)
    expected = analyzer.analyze(path, data)
    monkeypatch.setattr(analyzer, '_grammar', unexpected_grammar)
    assert analyzer.analyze(path, data, tree=tree) == expected


def test_anonymous_implementation_remains_distinct_from_its_owner():
    """A field initializer can introduce an unrelated anonymous method of the same name."""
    report = analyzer.analyze('A.java', b'''class A {
        Runnable r = new Runnable() { public void run() {} };
        void run() {}
    }''')
    names = [entry['qualifiedName'] for entry in report['declarations'] if entry['label'] == 'run']
    assert len(names) == 2 and '<anonymous@' in names[0] and names[1] == 'A.run'


def test_many_diagnostics_preserve_following_names(monkeypatch):
    """Report partial evidence when only the diagnostic list reaches its limit."""
    monkeypatch.setattr(analyzer, '_MAX_DIAGNOSTICS', 1)
    report = analyzer.analyze('a.go', b'package p\nfunc a(){for {defer x(); defer y()}}\nfunc b() {}')
    assert report['status'] == 'partial' and report['truncated']
    assert len(report['diagnostics']) == 1
    assert report['declarations'][-1]['label'] == 'b'
