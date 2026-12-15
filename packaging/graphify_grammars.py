"""Fail before native packaging if a required offline Graphify grammar cannot parse."""

from importlib import import_module, metadata

SQL_DISTRIBUTION = 'tree-sitter-sql'
SQL_VERSION = '0.3.11'
LANGUAGE_PACK = 'tree-sitter-language-pack'
# Only these bindings are frozen. Each requires a parser fixture and a bundled notice.
PACK_FIXTURES = {
    'erlang': b'-module(probe).\n-export([ping/0]).\nping() -> ok.\n',
    'r': b'twice <- function(x) { x * 2 }\n',
}
# The pack imports YAML and embedded templates at module load, even for Erlang and R.
INFRASTRUCTURE_PINS = {
    LANGUAGE_PACK: '0.11.0',
    'tree-sitter-embedded-template': '0.25.0',
    'tree-sitter-yaml': '0.7.2',
    'tree-sitter-hcl': '1.2.0',
}


def _check_pin(distribution, expected):
    """Reject a missing or stale distribution before loading its native code."""
    try:
        version = metadata.version(distribution)
        if version != expected:
            raise ValueError('Expected version ' + expected + ', found ' + version)
    except (metadata.PackageNotFoundError, ValueError) as error:
        raise RuntimeError(f'Required offline dependency {distribution}=={expected} is unavailable. '
                           'Synchronize requirements.lock in the target build environment.') from error


def _check_grammar(name, distribution, version, source):
    """Parse source bytes via Graphify's binding and return the distribution and version.

    Raise RuntimeError if the exact pin is missing, the ABI is incompatible or the
    fixture yields a syntax error or an empty tree. No project files are opened.
    """
    _check_pin(distribution, version)
    try:
        grammar = import_module(distribution.replace('-', '_'))
        runtime = import_module('tree_sitter')
        if distribution == LANGUAGE_PACK:
            language = grammar.get_language(name)
        else:
            language = runtime.Language(grammar.language())
        tree = runtime.Parser(language).parse(source)
        if tree.root_node.has_error or tree.root_node.named_child_count == 0:
            raise ValueError(f'{name} grammar rejected the build fixture')
    except Exception as error:
        raise RuntimeError(f'Required offline {name} grammar {distribution}=={version} is incompatible. '
                           'Synchronize requirements.lock in the target build environment.') from error
    return {'distribution': distribution, 'version': version}


def check_sql_grammar():
    """Verify the pinned SQL grammar offline and return its build manifest entry."""
    return _check_grammar('SQL', SQL_DISTRIBUTION, SQL_VERSION,
                          b'CREATE TABLE atlas_sql_smoke (id INTEGER PRIMARY KEY);')


def check_infrastructure_grammars():
    """Verify the selected language pack bindings and Terraform resources before freezing."""
    for dependency in ('tree-sitter-embedded-template', 'tree-sitter-yaml'):
        _check_pin(dependency, INFRASTRUCTURE_PINS[dependency])
    checks = {}
    for name, source in PACK_FIXTURES.items():
        checks[name] = _check_grammar(name, LANGUAGE_PACK, INFRASTRUCTURE_PINS[LANGUAGE_PACK], source)
    checks['hcl'] = _check_grammar('hcl', 'tree-sitter-hcl', INFRASTRUCTURE_PINS['tree-sitter-hcl'],
                                   b'resource "aws_instance" "worker" {\n  ami = "example"\n}\n')
    return checks
