"""Capture JavaScript package declarations and distinguish V8 source layers."""

import json
import re

from .python_javascript_context import (
    capture_contexts, literal_text, match_role, node_facts, read_evidence,
)

STRATEGY = 'v8-source-v1'
VERSION_FILE = 'include/v8-version.h'
API_FILE = 'include/v8.h'
VERSION = re.compile(rb'^[ \t]*#[ \t]*define[ \t]+(V8_MAJOR_VERSION|V8_MINOR_VERSION|V8_BUILD_NUMBER|V8_PATCH_LEVEL)[ \t]+([0-9]{1,8})\b', re.MULTILINE)
VERSION_PARTS = (b'V8_MAJOR_VERSION', b'V8_MINOR_VERSION', b'V8_BUILD_NUMBER', b'V8_PATCH_LEVEL')
PACKAGE_EXTENSIONS = {'.js', '.jsx', '.mjs', '.cjs'}
NATIVE_EXTENSIONS = {'.cc', '.cpp', '.cxx', '.c', '.h', '.hpp', '.inc'}
V8_SOURCE_EXTENSIONS = PACKAGE_EXTENSIONS | NATIVE_EXTENSIONS | {'.py'}
AREAS = (
    ('test', 'engine-tests', 'Тесты V8'),
    ('src/torque', 'torque-compiler', 'Компилятор Torque'),
    ('src/builtins', 'builtins', 'Встроенные операции JavaScript'),
    ('src/objects', 'object-model', 'Объектная модель V8'),
    ('src/interpreter', 'interpreter', 'Интерпретатор'),
    ('src/compiler', 'compiler', 'Компилятор'),
    ('src/execution', 'execution', 'Исполнение в V8'),
    ('src/heap', 'heap', 'Куча и сборка мусора'),
    ('include', 'embedder-api', 'Заголовки API встраивания'),
    ('tools', 'tools', 'Инструменты разработки V8'),
    ('src', 'engine-source', 'Исходники движка'),
)


def _manifest_fields(payload):
    """Extract literal package metadata without selecting a resolver or running npm."""
    try:
        document = json.loads(payload.decode('utf-8-sig'))
    except (UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    declarations = {}
    name = literal_text(document.get('name'))
    if name is not None:
        declarations['name'] = name
    module_type = document.get('type')
    if module_type in ('module', 'commonjs'):
        declarations['type'] = module_type
    engines = document.get('engines')
    if isinstance(engines, dict):
        node_engine = literal_text(engines.get('node'))
        if node_engine is not None:
            declarations['nodeEngine'] = node_engine
    return declarations


def _source_profile(root):
    """Recognize a V8 source snapshot using its version and public API headers."""
    header = read_evidence(root, VERSION_FILE, 16 * 1024)
    if not header:
        return None
    definitions = VERSION.findall(header[0])
    parts = dict(definitions)
    if len(definitions) != len(VERSION_PARTS) or not all(key in parts for key in VERSION_PARTS):
        return None
    api = read_evidence(root, API_FILE, 64 * 1024)
    if not api or b'INCLUDE_V8_H_' not in api[0]:
        return None
    return {
        'name': 'V8',
        'declaredVersion': b'.'.join(parts[key] for key in VERSION_PARTS).decode('ascii'),
        'sourceKind': 'snapshot-captured-source',
        'sources': [header[1], api[1]],
    }


def _area(path):
    """Distinguish Torque source, C++ implementation and test or tooling files."""
    suffix = path.suffix.lower()
    directory = path.parts[0]
    if suffix == '.tq' and directory == 'src':
        return 'src', 'torque-source', 'Декларации Torque'
    if suffix in PACKAGE_EXTENSIONS:
        if directory == 'test':
            return 'test', 'javascript-tests', 'Тесты движка на JavaScript'
        if directory == 'src':
            return 'src', 'engine-javascript', 'JavaScript в исходниках движка'
    if suffix in V8_SOURCE_EXTENSIONS:
        return match_role(path, AREAS)
    return None


def capture_javascript_runtime(root, projects, rules):
    """Capture active JavaScript facts once during snapshot enrichment."""
    return capture_contexts(root, projects, rules, 'javascript', STRATEGY, 'package.json',
                            _manifest_fields, _source_profile)


def javascript_runtime_facts(node, captures):
    """Return JavaScript manifest context or a saved V8 engine source role."""
    return node_facts(node, captures, 'javascript', STRATEGY, _area, PACKAGE_EXTENSIONS)
