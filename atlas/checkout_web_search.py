"""Find markup anchors, selector tokens and literal lines without returning raw source."""

from html.parser import HTMLParser
import re

import tinycss2

from .source_viewer import MAX_SOURCE_BYTES


WEB_TYPES = {'.html': 'html', '.htm': 'html', '.css': 'css'}
_MAX_ITEMS = 20_000
_MAX_NAME = 180
_HTML_KINDS = ['id', 'class', 'data-msg', 'data-i18n', 'script', 'stylesheet']
_CSS_KINDS = ['id-selector', 'class-selector']
_GROUP_RULES = {'media', 'supports', 'layer', 'container', 'scope', 'starting-style'}


def literal_lines(text, query, limit):
    """Report one-based lines containing the literal, including comments and strings, without excerpts."""
    term = query.casefold()
    position, line = 0, 1
    lines = []
    folded = text.casefold()
    while term:
        index = folded.find(term, position)
        if index < 0:
            break
        line += folded.count('\n', position, index)
        if len(lines) == limit:
            return {'lines': lines, 'truncated': True}
        lines.append(line)
        end = folded.find('\n', index)
        if end < 0:
            break
        position = end + 1
        line += 1
    return {'lines': lines, 'truncated': False}


class _Limit(Exception):
    """Stop collecting anchors at a fixed work budget."""


class _Anchors:
    """Count matching occurrences separately from the bounded response page."""

    def __init__(self, query, limit):
        self.term = query.casefold()
        self.limit = limit
        self.visited = self.total = 0
        self.rows = []
        self.errors = False

    def add(self, name, kind, owner, line):
        """Keep names only, with the opening tag or selector line as evidence."""
        if self.visited >= _MAX_ITEMS:
            raise _Limit
        self.visited += 1
        term = self.term
        if (kind == 'id' and term.startswith('#')) or (kind == 'class' and term.startswith('.')):
            term = term[1:]
        if not name or term not in name.casefold():
            return
        self.total += 1
        if len(self.rows) < self.limit:
            self.rows.append({'name': name[:_MAX_NAME], 'kind': kind, 'owner': owner[:40],
                              'line': line, 'endLine': line, 'parameterList': '',
                              'textTruncated': len(name) > _MAX_NAME or len(owner) > 40})


class _Markup(HTMLParser):
    """Read static start tags only. Never fetch resources or expose arbitrary attributes."""

    def __init__(self, anchors):
        super().__init__()
        self.anchors = anchors

    def handle_starttag(self, tag, attrs):
        """Include only local script and stylesheet paths without URL parameters."""
        line = self.getpos()[0]
        attributes = dict(attrs)
        for key in ('id', 'data-msg', 'data-i18n'):
            if attributes.get(key):
                self.anchors.add(attributes[key], key, tag, line)
        for token in re.finditer(r'\S+', attributes.get('class') or ''):
            self.anchors.add(token.group(), 'class', tag, line)
        if tag == 'script':
            path = attributes.get('src')
        elif tag == 'link' and 'stylesheet' in (attributes.get('rel') or '').lower().split():
            path = attributes.get('href')
        else:
            return
        path = (path or '').strip().partition('?')[0].partition('#')[0]
        if path and not path.startswith('//') and not any(c in path for c in ':@\\'):
            self.anchors.add(path, 'script' if tag == 'script' else 'stylesheet', tag, line)


def _css_rules(rules, anchors, depth=0):
    """Visit selector preludes and bounded grouping rules, skipping property values and URLs."""
    if depth > 16:
        raise _Limit
    for rule in rules:
        if rule.type == 'error':
            anchors.errors = True
        elif rule.type == 'at-rule' and rule.lower_at_keyword in _GROUP_RULES and rule.content is not None:
            _css_rules(tinycss2.parse_rule_list(rule.content), anchors, depth + 1)
        elif rule.type == 'qualified-rule':
            dot = False
            for token in rule.prelude:
                if token.type == 'hash' and token.is_identifier:
                    anchors.add('#' + token.value, 'id-selector', '', token.source_line)
                elif dot and token.type == 'ident':
                    anchors.add('.' + token.value, 'class-selector', '', token.source_line)
                dot = token.type == 'literal' and token.value == '.'


def web_declarations(text, language, query, limit):
    """Return bounded static anchors, with explicit scope for tolerant HTML and CSS tokenization."""
    found = _Anchors(query, limit)
    limited = False
    try:
        if language == 'html':
            parser = _Markup(found)
            parser.feed(text)
            parser.close()
        else:
            _css_rules(tinycss2.parse_stylesheet(text, skip_comments=True, skip_whitespace=True), found)
    except _Limit:
        limited = True
    except (AssertionError, ValueError, RecursionError):
        # Malformed markup can stop HTMLParser after earlier valid start tags.
        found.errors = True
    return {'declarations': found.rows, 'total': found.total,
            'truncated': limited or found.total > limit,
            'coverage': {'status': 'partial' if limited or found.errors else 'complete',
                         'scope': 'static-start-tags' if language == 'html' else 'top-level-selector-tokens',
                         'declarationKinds': _HTML_KINDS if language == 'html' else _CSS_KINDS,
                         'parseErrors': found.errors, 'visitedAnchors': found.visited,
                         'anchorLimit': _MAX_ITEMS, 'resultLimit': limit, 'maxFileBytes': MAX_SOURCE_BYTES}}
