"""Contract tests for the source-only CPython compiler and pytest evidence."""

from textwrap import dedent

import pytest

from atlas.language_analysis.python import analyze


def _scan(source, file='tests/test_routes.py'):
    """Feed exact bytes without requiring a target repository or runtime imports."""
    return analyze(file, dedent(source).lstrip().encode())


def _rules(result):
    """Keep ordered coordinates visible in assertions."""
    return [(row['rule'], row['line']) for row in result['diagnostics']]


def test_nested_ownership_no_execution_or_source_body(tmp_path):
    """A top-level side effect stays inert even though the entire module compiles."""
    marker = tmp_path / 'marker'
    result = _scan(f"""
        import unavailable_module
        open({str(marker)!r}, 'w').close()
        class Client:
            async def submit(self):
                def normalize(value):
                    return value
                return normalize('private-payload')
    """)
    assert result['status'] == 'complete' and result['engine'] == 'cpython-ast'
    assert not marker.exists() and str(marker) not in str(result) and 'private-payload' not in str(result)
    assert [(row['qualifiedName'], row['line'], row['kind']) for row in result['declarations']] == [
        ('Client', 3, 'type'), ('Client.submit', 4, 'callable'), ('Client.submit.normalize', 5, 'callable')]


@pytest.mark.parametrize('bad,rule', [
    (b'def broken(:\n', 'python.syntax'),
    (b'\x00', 'python.syntax'),
    (b'# coding: no_such_encoding\npass', 'python.syntax'),
    (b'def broken(arg, arg): pass', 'python.compile'),
    (b'return 42', 'python.compile'),
])
def test_bad_files_are_partial_without_raw_errors(bad, rule):
    """Syntax failures remain explicit and compiler errors preserve AST declarations."""
    result = analyze('app.py', bad)
    assert result['status'] == 'partial'
    assert _rules(result) == [(rule, 1)]
    assert result['diagnostics'][0]['severity'] == 'error'
    assert 'no_such_encoding' not in str(result)
    if bad.startswith(b'def broken(arg'):
        assert result['declarations'][0]['label'] == 'broken'
        assert 'duplicate' in result['diagnostics'][0]['message']


def test_pytest_fixture_alias_and_parameterized_method():
    """Distinguish named fixtures, required arguments and direct or indirect parameters."""
    result = _scan("""
        import pytest as pt
        from pytest import fixture as provide
        @provide(name='account')
        def user(db):
            return db.account()

        class TestPayment:
            @pt.mark.usefixtures("seed")
            @pt.mark.parametrize("price,account", [(1, 2)], indirect=["account"])
            async def test_submit(self, account, price, optional=None, *, clock):
                pass
    """)
    assert result['status'] == 'complete' and not result['diagnostics']
    fixture, test = result['tests']
    assert fixture['role'] == 'fixture' and fixture['name'] == 'account'
    assert fixture['fixtures'] == ['db'] and fixture['qualifiedName'] == 'user'
    assert test['role'] == 'test' and test['qualifiedName'] == 'TestPayment.test_submit'
    assert test['parameters'] == ['price'] and test['fixtures'] == ['seed', 'account', 'clock']


def test_pytest_parametrize_literal_errors_and_unknown_expansions():
    """One tuple value, dynamic cases and unpacked arguments must not yield false errors."""
    result = _scan("""
        from pytest import mark, param
        @mark.parametrize("left,right", [(1,), (2, 3)])
        def test_a(left, right): pass
        @mark.parametrize(("a", "b"), [param(1, id="secret-token")])
        def test_b(a, b): pass
        @mark.parametrize("x,x", [(1, 2)])
        def test_c(x): pass
        @mark.parametrize("pair", [(1, 2)])
        def test_d(pair): pass
        @mark.parametrize("x,y", [(*row,), param(*values), generated()])
        def test_e(x, y): pass
    """)
    assert _rules(result) == [('pytest.param-count', 2), ('pytest.param-count', 4),
                              ('pytest.duplicate-parameter', 6)]
    assert 'secret-token' not in str(result)


def test_pytest_static_method_and_test_name_boundaries():
    """Nested helpers and unrelated classes are not collected as test candidates."""
    result = _scan("""
        class Helper:
            def test_not_collected(self): pass
        def TestFactory():
            def test_inner(): pass
        class TestSuite:
            @staticmethod
            def test_static(cache): pass
    """)
    row, = result['tests']
    assert row['fixtures'] == ['cache']
    assert row['name'] == 'test_static'
    assert _scan('def test_helper(): pass', 'src/service.py')['tests'] == []
    conftest = _scan('import pytest\n@pytest.fixture\ndef db(): pass', 'conftest.py')
    assert conftest['tests'][0]['role'] == 'fixture'


def test_review_signals_use_call_context_and_import_bindings():
    """Hints point at mutable defaults, blocking delays and eager consumption."""
    result = _scan("""
        from time import sleep as delay
        async def route(items, *, history=[]):
            delay(3)
            def sync():
                delay(1)
            thunk = lambda: delay(2)
            return any([item.active for item in items])
    """)
    assert _rules(result) == [('python.mutable-default', 2), ('python.blocking-sleep', 3),
                              ('python.eager-list', 7)]
    assert result['diagnostics'][-1]['severity'] == 'info'


def test_shadowing_async_comprehension_and_stubs_suppress_hints():
    """Avoid relying on names of unrelated local declarations or stub defaults."""
    result = _scan("""
        import time
        import pytest
        pytest = custom
        @pytest.mark.parametrize("a,b", [(1,)])
        def test_handler(a, b): pass
        async def route(time, any):
            time.sleep(2)
            any([x for x in items])
            sum([x async for x in source])
            all([await check(x) for x in items])
    """)
    assert not result['diagnostics']
    stub = _scan('def test_helper(options={}): ...', 'tests/test_submit.pyi')
    assert not stub['tests'] and not stub['diagnostics']
    assert stub['declarations'][0]['label'] == 'test_helper'


def test_resource_limits_do_not_look_like_empty_success():
    """One oversized file or a huge declaration list does not expand the response unboundedly."""
    assert _rules(analyze('app.py', b'#' * (2**20 + 1))) == [('python.limit', 1)]
    result = _scan(''.join(f'def test_{i}(x=[]): pass\n' for i in range(600)))
    assert result['status'] == 'partial'
    assert result['truncated'] is True
    assert len(result['declarations']) == 512
    assert len(result['diagnostics']) == 64
    assert len(result['tests']) == 256


def test_never_resolve_source_selected_codecs(monkeypatch):
    """Only decoded Unicode or a tree reaches compile, even for an encoding declaration."""
    import ast
    import builtins
    import atlas.language_analysis.python as engine

    def checked_compile(value, *args, **kwargs):
        """Guard the exact boundary where CPython can dispatch to a source-selected codec."""
        assert isinstance(value, (str, ast.Module)) and kwargs['dont_inherit']
        return builtins.compile(value, *args, **kwargs)

    monkeypatch.setattr(engine, 'compile', checked_compile, raising=False)
    assert _scan('# coding: utf-8\ndef test_ok(): pass')['status'] == 'complete'
    for content in [b'\xff', b'#!/usr/bin/env python\n# coding: custom_codec\npass']:
        assert _rules(analyze('app.py', content)) == [('python.syntax', 1)]


def test_bad_assert_does_not_log_untrusted_warnings(capsys, recwarn):
    """Expose the always-true assertion as a fixed message through the report only."""
    result = _scan('def test_check():\n    assert (False, "secret-message")')
    assert _rules(result) == [('python.assert-tuple', 2)]
    assert 'secret-message' not in str(result)
    assert not recwarn.list and not capsys.readouterr().err


def test_class_marks_scope_and_indirect_parameters():
    """Class defaults apply to its tests and never leak into neighboring declarations."""
    result = _scan("""
        import pytest
        @pytest.mark.parametrize('currency,db', [('RUB', 0)], indirect=['db'])
        @pytest.mark.usefixtures('seed')
        class TestPayment:
            @pytest.fixture
            def account(self, db): pass
            def test_price(self, db, currency): pass
        def test_neighbor(currency): pass
    """)
    fixture, price, neighbor = result['tests']
    assert fixture['fixtures'] == ['db'] and fixture['parameters'] == []
    assert price['parameters'] == ['currency'] and price['fixtures'] == ['seed', 'db']
    assert neighbor['fixtures'] == ['currency'] and neighbor['parameters'] == []


def test_discarded_coroutine_requires_unique_unwrapped_async_function():
    """Do not confuse async generators, scheduled calls or custom decorators with lost work."""
    result = _scan("""
        async def send(): pass
        async def stream(): yield 1
        @wrapper
        async def custom(): pass
        async def main():
            send()
            await send()
            task = asyncio.create_task(send())
            stream()
            custom()
    """)
    assert _rules(result) == [('python.discarded-coroutine', 6)]
    for extra in ('send = lambda: None', 'def f(send): send()', 'from lib import send',
                  'async def send(): pass', 'from lib import *'):
        assert not _rules(_scan('async def send(): pass\n' + extra + '\nsend()'))
