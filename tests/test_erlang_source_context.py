"""Check Erlang metadata, original positions, isolation and output budgets."""

import json
import sys

import pytest

from atlas.erlang_source_context import analyze


@pytest.fixture
def grammar():
    """Only real AST checks require the optional standalone grammar."""
    pytest.importorskip('tree_sitter_language_pack')


def test_bounds_and_missing_grammar(monkeypatch):
    """Missing grammar and excessive source size remain distinguishable."""
    monkeypatch.setitem(sys.modules, 'tree_sitter_language_pack', None)
    assert analyze(b'-module(demo).') == {'status': 'unavailable', 'truncated': False}
    assert analyze(b' ' * (1024 * 1024 + 1)) == {'status': 'partial', 'truncated': True}


@pytest.mark.parametrize('invalid', [b'\xff', b'\0'])
def test_invalid_sources_do_not_publish_a_valid_prefix(invalid):
    """A module header in binary or undecodable input cannot establish an OTP module."""
    assert analyze(b'-module(demo).\n%' + invalid) == {'status': 'partial', 'truncated': False}


def test_otp_attribute_locations(grammar):
    """Preserve distinct exported arities and count only top-level callback arguments."""
    source = b'''-module('demo-name').
-behaviour(gen_server).
-behavior(other).
-export([start/0,
         start/2]).
-include_lib("lib/include/worker.hrl").
-include("local.hrl").
-callback handle({a, b}, % comment
                 integer()) -> ok.
-record(state, {key = "PRIVATE"}).
'''
    facts = analyze(source.replace(b'\n', b'\r\n'))
    assert facts['status'] == 'complete' and not facts['truncated']
    assert facts['module'] == {'name': 'demo-name', 'line': 1}
    assert facts['behaviours'] == [{'name': 'gen_server', 'line': 2}, {'name': 'other', 'line': 3}]
    assert facts['exports'] == [{'name': 'start', 'line': 4, 'arity': 0},
                                {'name': 'start', 'line': 5, 'arity': 2}]
    assert facts['includes'] == [{'name': 'worker.hrl', 'line': 6, 'library': True},
                                 {'name': 'local.hrl', 'line': 7, 'library': False}]
    assert facts['callbacks'] == [{'name': 'handle', 'line': 8, 'arity': 2}]
    assert facts['records'] == [{'name': 'state', 'line': 10}]
    assert 'PRIVATE' not in json.dumps(facts)


def test_header_without_module_and_false_signals(grammar):
    """Record names are useful even when no module is declared."""
    source = b'''% -export([fake/2]).
-record(real, {value = "-module(hidden)."}).
-define(TEXT, "-behaviour(fake).").
'''
    assert analyze(source) == {'status': 'complete', 'truncated': False,
                               'records': [{'name': 'real', 'line': 2}]}


@pytest.mark.parametrize('attribute', [
    b'-export([?SECRET/1]).', b'-export([secret/256]).',
    b'-export([secret/2,]).', b'-include("/private/secret.hrl").',
    b'-include_lib("foo/" "secret.hrl").', b'-include("../secret.hrl").',
    b'-callback secret(?ARGS) -> ok.', b'-module(secret).',
])
def test_decline_uncertain_attributes(grammar, attribute):
    """Ignore dynamic or malformed facts and retain healthy unrelated declarations."""
    facts = analyze(b'-module(first).\n' + attribute + b'\n-record(valid, {n}).')
    assert facts['status'] == 'partial'
    assert 'secret' not in json.dumps(facts).lower()
    assert facts['records'] == [{'name': 'valid', 'line': 3}]
    if attribute.startswith(b'-module'):
        assert 'module' not in facts


def test_output_is_bounded_and_deterministic(grammar):
    """Name limits and per-category budgets bound large public APIs."""
    names = [b'f' * 60 + str(i).encode() + b'/2' for i in range(200)]
    source = b'-module(example).\n-export([' + b','.join(names) + b']).'
    facts = analyze(source)
    assert facts['truncated'] and facts['status'] == 'partial'
    assert 0 < len(facts['exports']) <= 24
    assert len(json.dumps(facts).encode()) <= 3200
    assert analyze(source) == facts
