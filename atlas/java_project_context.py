"""Capture source-declared Java module facts without resolving or compiling modules."""
from hashlib import sha256
from pathlib import Path, PurePosixPath
import re

from .project_scopes import _safe_captured_path
from .source_viewer import SourceError, _read_regular_file

STRATEGY = 'jpms-context-v1'
MAX_FILES = 256
MAX_BYTES = 64 * 1024
MAX_DIRECTIVES = 192
MAX_DIRECTIVE_CHARS = 3200
MAX_TARGETS = 24
_NAME = r'[A-Za-z_$][A-Za-z0-9_$]*(?:\s*\.\s*[A-Za-z_$][A-Za-z0-9_$]*)*'
_HEADER = re.compile(rf'\A\s*(?P<open>open\s+)?module\s+(?P<name>{_NAME})\s*\{{')
_TAIL = re.compile(r'\}\s*\Z')
_COMMENT = re.compile(r'/\*|//')
_DIRECTIVE = re.compile(r'\s*(requires|exports|opens|uses|provides)\s+(.+?)\s*', re.DOTALL)
_DEPENDENCY = re.compile(rf'((?:(?:static|transitive)\s+)*)({_NAME})')
_QUALIFIED = re.compile(rf'({_NAME})(?:\s+(to|with)\s+(.+?))?', re.DOTALL)
_SIMPLE_NAME = re.compile(_NAME)
_DIRECTIVE_KEYS = ('requires', 'provides', 'uses', 'opens', 'exports')


def _erase_comments(text: str) -> str | None:
    """Replace comments in order, preserving line offsets without rescanning their bodies."""
    result = []
    position = 0
    while match := _COMMENT.search(text, position):
        start = match.start()
        if match[0] == '/*':
            end = text.find('*/', match.end())
            if end < 0:
                return None
            end += 2
        else:
            end = text.find('\n', match.end())
            if end < 0:
                end = len(text)
        result.append(text[position:start])
        result.append(''.join('\n' if char == '\n' else ' ' for char in text[start:end]))
        position = end
    result.append(text[position:])
    return ''.join(result)


def _qualified_name(value: str) -> str | None:
    """Read an unescaped dotted Java identifier and keep it within the fact budget."""
    if len(value) > 400 or not _SIMPLE_NAME.fullmatch(value):
        return None
    return ''.join(value.split())


def _directive(kind: str, argument: str) -> dict | None:
    """Capture only the known literal JPMS directive shapes."""
    if kind == 'requires':
        match = _DEPENDENCY.fullmatch(argument)
        if match is None:
            return None
        modifiers = match[1].split()
        name = _qualified_name(match[2])
        if name is None or len(modifiers) != len(set(modifiers)):
            return None
        return {'module': name, 'modifiers': modifiers}
    if kind == 'uses':
        name = _qualified_name(argument)
        return {'service': name} if name else None

    match = _QUALIFIED.fullmatch(argument)
    if match is None:
        return None
    name = _qualified_name(match[1])
    if name is None or (kind == 'provides' and match[2] != 'with') or (
            kind != 'provides' and match[2] not in {None, 'to'}):
        return None
    targets = []
    if match[3] is not None:
        for index, value in enumerate(match[3].split(',')):
            target = _qualified_name(value.strip())
            if index >= MAX_TARGETS or target is None:
                return None
            targets.append(target)
    if kind == 'provides':
        return {'service': name, 'implementations': targets}
    return {'package': name, 'targets': targets}


def _parse_descriptor(text: str, context: dict, directives: dict, reasons: set[str]) -> None:
    """Store JPMS declarations and flag unsupported syntax without inventing facts."""
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    if re.search(r'\\u+[a-fA-F0-9]{4}', text):
        reasons.add('unicode-escapes-not-interpreted')
        return
    text = _erase_comments(text)
    if text is None:
        reasons.add('unterminated-comment')
        return
    header = _HEADER.match(text)
    tail = _TAIL.search(text)
    if header is None or tail is None or header.end() > tail.start():
        reasons.add('module-declaration-not-captured')
        return
    name = _qualified_name(header['name'])
    if name is None:
        reasons.add('module-declaration-not-captured')
        return
    context['module'] = name
    context['openModule'] = bool(header['open'])
    context['line'] = text.count('\n', 0, header.start('name')) + 1
    body = text[header.end():tail.start()]
    line = text.count('\n', 0, header.end()) + 1
    parts = body.split(';', MAX_DIRECTIVES + 1)
    for raw in parts[:min(MAX_DIRECTIVES, len(parts) - 1)]:
        match = _DIRECTIVE.fullmatch(raw)
        if match is None:
            if raw.strip():
                reasons.add('unsupported-directive')
        else:
            declaration = _directive(match[1], match[2]) if len(match[2]) <= MAX_DIRECTIVE_CHARS else None
            if declaration is None:
                reasons.add('unsupported-directive')
            else:
                declaration['line'] = line + raw.count('\n', 0, match.start(1))
                directives[match[1]].append(declaration)
        line += raw.count('\n')
    if len(parts) > MAX_DIRECTIVES + 1:
        reasons.add('directive-budget')
    elif parts[-1].strip():
        reasons.add('unterminated-directive')


def _capture(root: Path, project: dict) -> dict:
    """Read the exact saved descriptor revision and return static evidence only."""
    manifest = project['manifest']
    context = {'language': 'java', 'strategy': STRATEGY, 'evaluated': False, 'manifest': manifest,
               'sources': []}
    directives = {key: [] for key in _DIRECTIVE_KEYS}
    reasons: set[str] = set()
    try:
        data = _read_regular_file(root, Path(manifest), MAX_BYTES)
        source_hash = sha256(data).hexdigest()
        if source_hash != project.get('sourceHash'):
            reasons.add('project-manifest-changed')
        else:
            context['sources'].append({'file': manifest, 'sourceHash': source_hash})
            _parse_descriptor(data.decode('utf-8-sig'), context, directives, reasons)
    except (OSError, SourceError, UnicodeError):
        reasons.add('module-info-unavailable')
    context.update(status='partial' if reasons else 'declared', reasons=sorted(reasons),
                   capturedDirectiveCounts={key: len(items) for key, items in directives.items()})
    context.update(directives)
    return context


def capture_contexts(root: Path, projects: list[dict], rules: dict) -> dict:
    """Publish bounded JPMS context for descriptor projects from the active Java profile."""
    active = {(rule['modId'], rule['id'], rule['modFingerprint']) for rule in rules.get('projectRules', [])
              if rule.get('runtimeAnalysis') == STRATEGY and rule.get('language') == 'java'}
    result = {}
    if active:
        for project in projects:
            owner = (project.get('modId'), project.get('ruleId'), project.get('modFingerprint'))
            manifest = project.get('manifest')
            if (owner not in active or not _safe_captured_path(manifest)
                    or PurePosixPath(manifest).name != 'module-info.java'):
                continue
            if len(result) >= MAX_FILES:
                break
            result[project['id']] = _capture(root, project)
    return {'projects': result, 'sourceProfile': None}
