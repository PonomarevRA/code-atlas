"""Bounded parser-only compatibility views; original source bytes are never rewritten."""

from functools import lru_cache
from pathlib import Path
import runpy

VERSION = 'atlas-parser-views-v11'
POLICIES = {'swift': ('swift-optional-cast-coalescing-v3', 'swift-effect-condition-v2'),
            'c': ('c11-atomic-scalar-v1', 'c-conditional-initializer-v1', 'c-pg-list-iteration-v1'),
            'csharp': ('csharp-contextual-syntax-v1',),
            'java': ('java-flexible-this-constructor-v1',),
            'typescript': ('tsx-text-ampersand-v1',),
            'scala': ('scala-lambda-argument-v1',),
            'metal': ('metal-qualifiers-v1',),
            'cpp': ('v8-cpp-declaration-annotations-v1', 'v8-cpp-header-grammar-v1')}
_NORMALIZERS = {'swift': ('swift_parser_view.py', 'swift_condition_view.py'),
                'c': ('c_atomic_compat.py', 'c_initializer_view.py', 'c_iteration_view.py'),
                'csharp': ('csharp_parser_view.py',),
                'java': ('java_flexible_constructor.py',),
                'typescript': ('tsx_text_view.py',),
                'scala': ('scala_lambda_view.py',),
                'metal': ('apple_sources.py',),
                'cpp': ('v8_cpp_parser_view.py',)}


@lru_cache(maxsize=16)
def _normalizer(filename):
    """Load only fixed reviewed sibling resources in either provider interpreter."""
    return runpy.run_path(str(Path(__file__).with_name(filename)))['normalize']


def parser_view(language, source, parser):
    """Return a fully reparsed static view, or retain the original failure."""
    if language not in POLICIES:
        return None
    result = None
    for filename in _NORMALIZERS[language]:
        result = _normalizer(filename)(source, parser)
        if result is not None:
            break
    if result is None:
        return None
    view = result['source']
    if result.get('policy') not in POLICIES[language]:
        raise ValueError('Unknown parser view policy')
    if language == 'swift':
        insertions = result.get('insertions', [])
        if (not insertions or len(insertions) > 128
                or any(type(i) is not int or not 0 <= i <= len(source) for i in insertions)
                or any(a >= b for a, b in zip(insertions, insertions[1:]))
                or len(view) != len(source) + len(insertions)):
            raise ValueError('Invalid parser insertion map')
        original_start = view_start = 0
        for number, position in enumerate(insertions):
            inserted = position + number
            if (view[view_start:inserted] != source[original_start:position]
                    or view[inserted] != (ord('(') if number % 2 == 0 else ord(')'))):
                raise ValueError('Parser view changed original bytes')
            original_start, view_start = position, inserted + 1
        if view[view_start:] != source[original_start:]:
            raise ValueError('Parser view changed original suffix')
    elif (len(view) != len(source)
          or [i for i, byte in enumerate(view) if byte in (10, 13)]
          != [i for i, byte in enumerate(source) if byte in (10, 13)]):
        raise ValueError('Parser view changed source coordinates')
    return result
