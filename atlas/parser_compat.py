"""Reuse the standalone parser views for later Atlas capture passes."""

from functools import lru_cache
from hashlib import sha256
import runpy
from .runtime_paths import resource_root


@lru_cache(maxsize=1)
def _view_builder():
    """Load the same fixed resource shipped with the standalone provider worker."""
    path = resource_root() / 'resources' / 'integrations' / 'graphify' / 'parser_views.py'
    return runpy.run_path(str(path))['parser_view']


def compatible_tree(language, source, parser):
    """Parse original bytes first; retry only a known bounded grammar incompatibility."""
    tree = parser.parse(source)
    adaptation = None
    if tree.root_node.has_error and language in {'swift', 'c', 'cpp', 'metal', 'typescript', 'scala'}:
        result = _view_builder()(language, source, parser)
        if result is not None:
            tree = parser.parse(result['source'])
            insertions = result.get('insertions', [])
            if insertions:
                from .parser_node_view import mapped_tree
                tree = mapped_tree(tree, source, insertions)
            adaptation = {'policy': result['policy'], 'edits': result['edits'],
                          'sourceHash': sha256(source).hexdigest(),
                          'parserViewHash': sha256(result['source']).hexdigest(),
                          'insertions': insertions, 'byteOffsetsMapped': bool(insertions)}
    return tree, adaptation

@lru_cache(maxsize=1)
def _v8_cpp_detector():
    """Load the same V8 identity check used by the standalone provider."""
    path = resource_root() / 'resources' / 'integrations' / 'graphify' / 'v8_cpp_parser_view.py'
    return runpy.run_path(str(path))['is_v8_cpp']


def is_v8_cpp_header(source: bytes) -> bool:
    """Audit the bytes before opting a failed or adapted .h file into C++ members."""
    return _v8_cpp_detector()(source)
