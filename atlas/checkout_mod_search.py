"""Offer bounded, non-executing language mod evidence before a checkout has a graph."""

from pathlib import PurePosixPath

from .file_language_context import FILE_STRATEGIES, analyze_file
from .mod_analysis import active_analysis_rules
from .mod_store import ModError

SUFFIXES = frozenset(suffix for _, suffixes, _ in FILE_STRATEGIES.values() for suffix in suffixes)


def _anchors(language, facts):
    """Keep static references distinct from function and resource declarations."""
    if language == 'erlang':
        if facts.get('module'):
            yield 'module', facts['module']['name'], facts['module']['line']
        for key, kind in (('exports', 'export'), ('callbacks', 'callback')):
            for item in facts.get(key, []):
                yield kind, f"{item['name']}/{item['arity']}", item['line']
        for record in facts.get('records', []):
            yield 'record', record['name'], record['line']
    elif language == 'lua':
        for item in facts.get('functions', []):
            yield 'callable', item['name'], item['line']
        for item in facts.get('requires', []):
            yield 'require', item['module'], item['line']
    elif language == 'hcl':
        for item in facts.get('blocks', []):
            name = '.'.join(item[key] for key in ('kind', 'type', 'name') if key in item)
            yield 'block', name, item['line']


def search_mod_source(mods, path, source, query, limit):
    """Select a host strategy through the checkout catalog, including explicit opt-out."""
    inventory = {'files': [path], 'version': 'project-files-v1', 'mode': 'single-file',
                 'truncated': False, 'warnings': []}
    suffix = PurePosixPath(path).suffix.lower()
    try:
        rules = active_analysis_rules(mods, inventory=inventory)
    except ModError:
        return None
    for rule in rules['projectRules']:
        strategy = FILE_STRATEGIES.get(rule.get('runtimeAnalysis'))
        if strategy and suffix in rule['extensions'] and suffix in strategy[1]:
            break
    else:
        return None
    language, _, analyze = strategy
    facts = analyze_file(analyze, source)
    term = query.casefold()
    matches = []
    for kind, name, line in _anchors(language, facts):
        if term in name.casefold():
            matches.append({'kind': kind, 'name': name, 'line': line, 'endLine': line,
                            'owner': '', 'parameterList': '', 'textTruncated': False})
    matches.sort(key=lambda row: row['line'])
    return {'language': language, 'declarations': matches[:limit], 'total': len(matches),
            'truncated': facts['truncated'] or len(matches) > limit,
            'coverage': {'status': facts['status'], 'scope': 'file-mod-anchors', 'resultLimit': limit,
                         'modId': rule['modId'], 'modFingerprint': rule['modFingerprint']},
            'languageRuntimeContext': dict(facts, evaluated=False, sourceKind='working-tree')}
