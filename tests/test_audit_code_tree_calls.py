"""Independent syntax controls and their comparison with hashed directed pairs."""

import json

import pytest

from scripts.audit_code_tree_calls import Controls, SCOPES, audit, digest, summarize


def _scan(scope, source):
    """
    Extract benchmark controls from in-memory source using the selected scope grammar.
    """
    _, suffix, grammar = SCOPES[scope]
    return Controls(suffix, grammar).scan("file" + suffix, source.encode())


@pytest.mark.parametrize("scope, source", [
    ("nats", "package p\nfunc f(a, b int) {}\nfunc g(){ f(1,2); f(2,3) }"),
    ("vscode", "\nexport function f(a:number, b:number) {}\nfunction g(){ f(1,2); f(2,3) }"),
    ("efcore", "class C {\nstatic void f(int a, int b) {}\nvoid g(){ f(1,2); f(2,3); } }"),
    ("kafka", "class C {\nstatic void f(int a, int b) {}\nvoid g(){ f(1,2); f(2,3); } }"),
])
def test_sites_are_not_pairs(scope, source):
    """
    Verify same-line duplicate calls in source for each supported scope.
    """
    path = "file" + SCOPES[scope][1]
    assert _scan(scope, source) == {((path, 3, "g"), (path, 2, "f")): [3, 3]}


@pytest.mark.parametrize("scope, source", [
    ("nats", "package p\nfunc f() {}\nfunc g(f func()){ f() }"),
    ("nats", "package p\nfunc f() {}\nfunc g(){ go func(){f()}() }"),
    ("vscode", "function f(){} function g(){ const f = () => {}; f(); }"),
    ("vscode", "function f(){} function g(f: Function){ function inner(){ f(); } }"),
    ("vscode", "function f(){} function g(){ other.f(); }"),
    ("efcore", "class C {static void f(){} static void f(int i){} void g(){f();}}"),
    ("efcore", "partial class C {static void f(){} void g(){f();}}"),
    ("kafka", "class C {void f(){} void g(){ f(); }}"),
    ("kafka", "class C extends B {static void f(){} void g(){ f(); }}"),
    ("kafka", "class C {static void f(){} void g(){ other.f(); }}"),
])
def test_shadowing_nested_calls_overloads_and_receivers_are_excluded(scope, source):
    """
    Require the scope parser to accept source and still exclude unsafe candidates.
    """
    assert _scan(scope, source) == {}


def test_name_only_fallback_is_separate_from_exact_calls_and_anchor_gaps():
    """
    A reverse edge must not count as a hit even when both declarations exist.
    """
    pair = (("f.go", 2, "g"), ("f.go", 1, "f"))
    anchors = set(map(digest, pair))
    keys = {
        "graphify": {"anchors": anchors, "calls": {digest(pair[::-1])}, "uniqueNameCalls": set()},
        "code-tree": {"anchors": set(), "calls": set(),
                      "uniqueNameCalls": {digest((("f.go", "g"), ("f.go", "f")))}},
    }
    result = summarize(keys, {pair: [3, 3]})
    assert result["providers"]["graphify"] == {"absentWithBothAnchors": 1}
    assert result["providers"]["code-tree"] == {"nameOnly": 1}
    assert result["exactOrUniqueName"] == {"onlyCodeTree": 1}
    assert result["sourceSites"] == 2 and result["directedPairs"] == 1


def test_changed_benchmark_input_is_rejected(tmp_path):
    """
    Reject stale report fingerprints in tmp_path before loading call keys.
    """
    (tmp_path / "report.json").write_text(json.dumps({"input": {"sha256": "stale"}}))
    with pytest.raises(ValueError, match="Input changed"):
        audit(tmp_path, tmp_path, None)
