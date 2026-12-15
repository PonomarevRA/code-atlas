"""Language selection and selector names for file-local Apple source navigation."""

from dataclasses import replace
from functools import lru_cache
import runpy

from .interface_source import text
from .member_languages import CPP, spec
from .runtime_paths import resource_root
from .source_viewer import SourceError

_OBJC = spec('objc', 'class_interface class_implementation protocol_declaration',
             'function_definition method_definition method_declaration', '')
_HEADER = replace(_OBJC, methods=_OBJC.methods | {'declaration'})
APPLE = {'.m': _OBJC, '.mm': _OBJC, '.h': _HEADER, '.metal': replace(CPP, name='metal')}


@lru_cache(maxsize=1)
def _objc_detector():
    """Load the same fixed language detector shipped with the standalone worker."""
    path = resource_root() / 'resources/integrations/graphify/apple_sources.py'
    return runpy.run_path(str(path))['objc_source']


def check_dialect(prefix):
    """Keep ambiguous MATLAB files and ordinary headers outside the ObjC profile."""
    if not _objc_detector()(prefix):
        raise SourceError('No Objective-C markers in this ambiguous source type.', 415)


def objc_declaration(node, source, language, c_function):
    """Read direct name components only, excluding parameter names and body identifiers."""
    if node.type == 'declaration' and node.type in language.methods:
        # A header may declare variables and function pointers as well as prototypes.
        part = node.child_by_field_name('declarator')
        while part is not None and part.type == 'pointer_declarator':
            part = part.child_by_field_name('declarator')
        if part is not None and part.type == 'function_declarator':
            name, _, params = c_function(node, source)
            return name, 'prototype', params
    if node.type not in language.classes and node.type not in {'method_definition', 'method_declaration'}:
        return '', '', ''
    parts = []
    child = node.named_child(0)
    while child is not None and len(parts) < 64:
        if child.type == 'identifier':
            name = text(child, source)
            if node.type in language.classes:
                return name, 'type', ''
            parts.append(name)
        elif child.type == 'method_parameter' and parts:
            parts[-1] += ':'
        elif child.type == 'compound_statement':
            break
        child = child.next_named_sibling
    return ''.join(parts), 'callable', ''
