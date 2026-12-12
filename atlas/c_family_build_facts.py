"""Import source-anchored C/C++ declarations from an explicit compiler export."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re

from .project_scopes import _safe_captured_path
from .source_viewer import SourceError, _read_regular_file

EXPORT_PATH = Path('.atlas/c-family-build')
EXPORT_SCHEMA = 'atlas-c-family-build-v1'
MAX_EXPORT_BYTES = 512 * 1024
MAX_FILES = 64
MAX_DECLARATIONS_PER_FILE = 512
MAX_DECLARATIONS = 4096
CPP_SUFFIXES = {'.cc', '.cpp', '.cxx', '.h', '.hpp'}
HASH = re.compile(r'[a-f0-9]{64}\Z')
IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,127}\Z')
BUILD_LABEL = re.compile(r'[A-Za-z0-9_.-]{1,96}\Z')
NAME_CHARACTERS = b'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_'


def _hash(value):
    """Accept only serialized SHA-256 values."""
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def _export(root):
    """Read a bounded former compiler run instead of executing build metadata."""
    try:
        raw = _read_regular_file(root, EXPORT_PATH, MAX_EXPORT_BYTES)
        data = json.loads(raw)
    except (OSError, SourceError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get('schemaVersion') != EXPORT_SCHEMA:
        return None
    build = data.get('build')
    if (not isinstance(build, dict) or not isinstance(build.get('name'), str)
            or not BUILD_LABEL.fullmatch(build['name']) or not _hash(build.get('configurationHash'))):
        return None
    files = data.get('files')
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        return None
    return {'name': build['name'], 'configurationHash': build['configurationHash'],
            'exportHash': sha256(raw).hexdigest()}, files


def _anchors(source, declarations):
    """Admit only unique ASCII identifiers at exact one-based original byte coordinates."""
    if not isinstance(declarations, list) or not 1 <= len(declarations) <= MAX_DECLARATIONS_PER_FILE:
        return None
    lines = source.split(b'\n')
    anchors = set()
    for value in declarations:
        if not isinstance(value, dict):
            return None
        name, line, column = (value.get(key) for key in ('name', 'line', 'column'))
        if (not isinstance(name, str) or not IDENTIFIER.fullmatch(name)
                or type(line) is not int or not 1 <= line <= len(lines)
                or type(column) is not int or column < 1):
            return None
        text, start = lines[line - 1], column - 1
        end = start + len(name)
        if (text[start:end] != name.encode('ascii')
                or (start > 0 and text[start - 1] in NAME_CHARACTERS)
                or (end < len(text) and text[end] in NAME_CHARACTERS)):
            return None
        anchor = (line, column, name)
        if anchor in anchors:
            return None
        anchors.add(anchor)
    return sorted(anchors)


def _accepted_files(root, files, issues):
    """Use exports only when they match the failed file and snapshot's original bytes."""
    by_path = defaultdict(list)
    for entry in files:
        if isinstance(entry, dict) and isinstance(entry.get('file'), str):
            by_path[entry['file']].append(entry)
    accepted, total = {}, 0
    for path in sorted(issues.keys() & by_path.keys()):
        if not _safe_captured_path(path) or '\x00' in path or len(by_path[path]) != 1:
            continue
        entry = by_path[path][0]
        suffix = Path(path).suffix.lower()
        language = entry.get('language')
        if ((language, suffix) != ('c', '.c') and not (language == 'cpp' and suffix in CPP_SUFFIXES)):
            continue
        digest = entry.get('sourceHash')
        if not _hash(digest) or issues[path].get('sourceHash') != digest:
            continue
        try:
            source = _read_regular_file(root, Path(path))
        except (OSError, SourceError):
            continue
        if sha256(source).hexdigest() != digest:
            continue
        anchors = _anchors(source, entry.get('declarations'))
        if anchors is None or total + len(anchors) > MAX_DECLARATIONS:
            continue
        total += len(anchors)
        accepted[path] = (language, digest, anchors)
    return accepted


def _callable_name(node):
    """Use exact existing names when the captured file and line also agree."""
    member = node.get('memberFacts') or {}
    if member.get('kind') in {'function', 'method', 'constructor'}:
        return member.get('name')
    label = node.get('label', '')
    if isinstance(label, str) and node.get('kind') == 'symbol' and label.endswith('()'):
        return label[:-2].rsplit('::', 1)[-1]
    return None


def attach_c_family_build_facts(graph, root):
    """Recover compiler declarations without asserting inactive branches or call edges."""
    metadata = graph.get('metadata') or {}
    diagnostics = metadata.get('analysisDiagnostics') or {}
    issues = {item['path']: item for item in diagnostics.get('issues', []) if item.get('code') == 'PARSE_ERROR'}
    if not issues:
        return
    exported = _export(root)
    if exported is None:
        return
    build, files = exported
    selected = _accepted_files(root, files, issues)
    if not selected:
        return
    nodes = graph['nodes']
    ids = {node['id'] for node in nodes}
    matches = defaultdict(list)
    diagnostic_nodes = {}
    for node in nodes:
        path = node.get('file')
        if path not in selected:
            continue
        if node.get('kind') == 'analysis-error':
            diagnostic_nodes[path] = node
            continue
        name = _callable_name(node)
        if name:
            matches[(path, node.get('line'), name)].append(node)
    added, confirmed = 0, 0
    for path, (language, digest, anchors) in selected.items():
        named_positions = Counter((line, name) for line, _, name in anchors)
        captured = 0
        for line, column, name in anchors:
            fact = {'name': name, 'language': language, 'sourceHash': digest, 'line': line, 'byteColumn': column,
                    'build': build['name'], 'configurationHash': build['configurationHash'],
                    'exportHash': build['exportHash'], 'scope': 'configured-declaration',
                    'sourceKind': 'imported-compiler-export'}
            existing = matches.get((path, line, name), [])
            if len(existing) == 1 and named_positions[line, name] == 1:
                existing[0]['compilerDeclaration'] = fact
            elif not existing:
                node_id = 'compiler-declaration:' + sha256(f'{path}\0{line}\0{column}\0{name}'.encode()).hexdigest()
                if node_id in ids:
                    continue
                ids.add(node_id)
                nodes.append({'id': node_id, 'kind': 'symbol', 'label': name + '()', 'file': path,
                              'line': line, 'compilerDeclaration': fact})
                added += 1
            else:
                continue
            captured += 1
        confirmed += captured
        issue = issues[path]
        issue['compilerDeclarationCount'] = captured
        issue['compilerDeclarationMessage'] = f'Из выбранной конфигурации сборки импортировано объявлений: {captured}.'
        if path in diagnostic_nodes:
            diagnostic_nodes[path]['analysisIssue'] = dict(issue)
            diagnostic_nodes[path]['description'] = f"{issue['message']} {issue['compilerDeclarationMessage']}"
    diagnostics['compilerDeclarationCoverage'] = {**build, 'files': len(selected), 'declarations': confirmed,
                                                   'addedNodes': added, 'scope': 'configured-declarations-only'}
    metadata['nodeCount'] = len(nodes)
    metadata['programNodeCount'] = len(nodes) - metadata.get('diagnosticNodeCount', len(diagnostics['issues']))
