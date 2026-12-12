"""Capture Python package declarations and recognize the CPython source layout."""

import re
import tomllib

from .python_javascript_context import (
    capture_contexts, literal_text, match_role, node_facts, read_evidence,
)

STRATEGY = 'cpython-source-v1'
VERSION_FILE = 'Include/patchlevel.h'
EVAL_FILE = 'Python/ceval.c'
VERSION = re.compile(rb'^[ \t]*#[ \t]*define[ \t]+PY_VERSION[ \t]+"([0-9][0-9A-Za-z.+-]{1,39})"', re.MULTILINE)
AREAS = (
    ('Lib/test', 'stdlib-tests', 'Тесты стандартной библиотеки'),
    ('Lib', 'stdlib', 'Стандартная библиотека'),
    ('Objects', 'object-model', 'Реализация объектов'),
    ('Python', 'interpreter', 'Интерпретатор и компилятор'),
    ('Modules', 'native-modules', 'Нативные модули'),
    ('Parser', 'parser', 'Парсер'),
    ('Include', 'c-headers', 'Заголовки C API и внутренние декларации'),
    ('Tools', 'tools', 'Инструменты разработки CPython'),
)


def _manifest_fields(payload):
    """Extract PEP 621 declarations without importing packaging tools."""
    try:
        document = tomllib.loads(payload.decode('utf-8-sig'))
    except (UnicodeError, ValueError, RecursionError):
        return None
    names = {
        'project': {'name': 'name', 'requires-python': 'requiresPython'},
        'build-system': {'build-backend': 'buildBackend'},
    }
    declarations = {}
    for table, fields in names.items():
        data = document.get(table)
        if not isinstance(data, dict):
            continue
        for key, output in fields.items():
            value = literal_text(data.get(key))
            if value is not None:
                declarations[output] = value
    return declarations


def _source_profile(root):
    """Recognize the repository through the version header and frame evaluation source."""
    header = read_evidence(root, VERSION_FILE, 16 * 1024)
    if not header:
        return None
    versions = VERSION.findall(header[0])
    if len(versions) != 1:
        return None
    evaluator = read_evidence(root, EVAL_FILE, 256 * 1024)
    if not evaluator or b'_PyEval_EvalFrameDefault' not in evaluator[0]:
        return None
    return {
        'name': 'CPython',
        'declaredVersion': versions[0].decode('ascii'),
        'sourceKind': 'snapshot-captured-source',
        'sources': [header[1], evaluator[1]],
    }


def _area(path):
    """Classify only source file extensions within an identified CPython repository."""
    if path.suffix.lower() in {'.py', '.pyi', '.c', '.h'}:
        return match_role(path, AREAS)
    return None


def capture_python_runtime(root, projects, rules):
    """Capture active Python facts once during snapshot enrichment."""
    return capture_contexts(root, projects, rules, 'python', STRATEGY, 'pyproject.toml',
                            _manifest_fields, _source_profile)


def python_runtime_facts(node, captures):
    """Return Python manifest context or the saved CPython role of a source file."""
    return node_facts(node, captures, 'python', STRATEGY, _area, {'.py', '.pyi'})
