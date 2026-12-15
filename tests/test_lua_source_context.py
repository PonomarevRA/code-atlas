"""Protect the lexical, non-executing Lua module context contract."""
import json
import sys

import pytest

from atlas.lua_source_context import analyze


def test_imports_are_direct_and_keep_original_lines():
    """Skip comments, unrelated methods and string contents. Keep dynamic sites separate."""
    result = analyze('''-- Пример require "fake"
local text = [[require("ignore")]]
local lib = require('net.http')
local json = require "dkjson"
local path = require [=[lib/utils]=]
local computed = require(folder .. ".user")
package.require("indirect")
loader:require("method")
require(--[[ note ]] "another")
'''.replace('\n', '\r\n').encode())
    assert result['status'] == 'complete' and not result['truncated']
    assert result['requires'] == [
        {'module': 'net.http', 'line': 3}, {'module': 'dkjson', 'line': 4},
        {'module': 'lib/utils', 'line': 5}, {'module': 'another', 'line': 9}]
    assert result['dynamicRequireLines'] == [6]
    assert 'moduleReturn' not in result


def test_functions_and_module_return_are_distinct():
    """Do not mistake nested returns or table values for the chunk's public name."""
    result = analyze(b'''local M = {}
local function localFn() return "private" end
function globalFn() return localFn() end
function M.part.make() end
function M:run() return self end
M.close = function() end
local run = function() return M end
return M
''')
    assert result['functions'] == [
        {'name': 'localFn', 'kind': 'local', 'line': 2},
        {'name': 'globalFn', 'kind': 'function', 'line': 3},
        {'name': 'M.part.make', 'kind': 'function', 'line': 4},
        {'name': 'M:run', 'kind': 'method', 'line': 5},
        {'name': 'M.close', 'kind': 'assignment', 'line': 6},
        {'name': 'run', 'kind': 'assignment', 'line': 7}]
    assert result['moduleReturn'] == {'kind': 'name', 'name': 'M', 'line': 8}
    assert 'private' not in json.dumps(result)


@pytest.mark.parametrize('expression,kind', [
    ('{secret="redacted"}', 'table'), ('function() return "redacted" end', 'function'),
    ('foo, "redacted"', 'multiple'), ('"redacted"', 'expression'), ('', 'empty')])
def test_return_summary_hides_values(expression, kind):
    """Only structural return information survives for non-name values."""
    result = analyze(f'return {expression}'.encode())
    assert result['moduleReturn'] == {'line': 1, 'kind': kind}
    assert 'redacted' not in json.dumps(result)


def test_skips_unsupported_module_strings_and_paths():
    """Unsupported literals and ambiguous calls cannot publish guessed modules."""
    result = analyze(b'''require("/secret/data")
require("../outside")
require("token=secret")
require("secret\\n")
require("secret", "second")
''')
    assert result['status'] == 'partial' and result['truncated']
    assert not result['requires'] and not result['dynamicRequireLines']
    assert 'secret' not in json.dumps(result)


@pytest.mark.parametrize('source', [b'require("ok")\nfunction unfinished(', b'--\xff'])
def test_broken_syntax_or_encoding_retains_no_facts(source):
    """Never promote names from an invalid syntax tree."""
    assert analyze(source) == {'status': 'partial', 'truncated': False}


def test_language_binding_is_optional(monkeypatch):
    """The host can report missing support without failing other modules."""
    monkeypatch.setitem(sys.modules, 'tree_sitter_lua', None)
    assert analyze(b'return M') == {'status': 'unavailable', 'truncated': False}


def test_budgets_leave_room_for_final_return():
    """Worst-case name lengths and line numbers stay within the host byte allowance."""
    name = b'a' * 80
    block = b'require("' + name + b'")\n' + name + b' = function() end\nrequire(dynamic)\n'
    result = analyze(b'\n' * 1_000_000 + block * 11 + b'return ' + name)
    assert result['status'] == 'partial' and result['truncated']
    for key in ('requires', 'functions', 'dynamicRequireLines'):
        assert len(result[key]) == 10
    assert result['moduleReturn']['line'] == 1_000_034
    assert len(json.dumps(result).encode()) <= 3200
    assert analyze(b' ' * 1_048_577) == {'status': 'partial', 'truncated': True}
