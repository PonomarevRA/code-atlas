"""Static Apple source adapters shared by file previews and the isolated graph worker."""

from dataclasses import replace
from functools import lru_cache
import re

# Skip strings, comments and preprocessor lines. Never erase an identifier used
# as a call, member name, or expression just because it resembles an address space.
_TOKENS = re.compile(
    rb'//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)|"(?:\\.|[^"\\])*"|'
    rb"'(?:\\.|[^'\\])*'|^[ \t]*\#[^\r\n]*|"
    rb'(?P<qualifier>\b(?:kernel|vertex|fragment|device|constant|threadgroup|thread|threadgroup_imageblock)\b)'
    rb'(?=\s+[a-zA-Z_])', re.MULTILINE)
_OBJC = re.compile(
    rb'//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)|^[ \t]*%[^\r\n]*|"(?:\\.|[^"\\])*"|'
    rb'(?P<marker>^[ \t]*(?:#\s*import\b|@(?:interface|implementation|protocol|import|class)\b)'
    rb'|\bid\s*<\s*[A-Za-z_]\w*\s*>|@"|@autoreleasepool\b)', re.MULTILINE)
_MAX_BYTES = 1024 * 1024


def normalize(source, parser):
    """Mask MSL declaration qualifiers only if the resulting C++ tree parses in full."""
    if len(source) > _MAX_BYTES:
        return None
    edits = []
    view = bytearray(source)
    for match in _TOKENS.finditer(source):
        if not match.lastgroup:
            continue
        if len(edits) >= 512:
            return None
        start, end = match.span()
        view[start:end] = b' ' * (end - start)
        edits.append({'startByte': start, 'endByte': end})
    if not edits:
        return None
    data = bytes(view)
    if parser.parse(data).root_node.has_error:
        return None
    return {'source': data, 'edits': edits, 'policy': 'metal-qualifiers-v1'}


def objc_source(source):
    """Require a language marker before assigning ambiguous .m or .h inputs to Objective-C."""
    return any(match.lastgroup == 'marker' for match in _OBJC.finditer(source))


def objc_extractor(provider, original):
    """Keep Graphify's selector resolver and supplement it with C entry points on the ObjC AST."""
    config = replace(provider._C_CONFIG, ts_module='tree_sitter_objc')

    def extract(path):
        """Preserve native class edges and add only distinct function facts and their calls."""
        result = provider.extract_objc(path)
        if result.get('error') or result.get('parse_errors'):
            return result
        with path.open('rb') as stream:
            source = stream.read(_MAX_BYTES + 1)
        if len(source) > _MAX_BYTES:
            return result
        functions = provider._extract_generic(path, config, source_override=source)
        if functions.get('error') or functions.get('parse_errors'):
            # Graphify also supports ObjC++ and strips selected annotation macros.
            # A failed supplemental pass cannot disprove its original selector evidence.
            if path.suffix.lower() == '.m' and len(result.get('nodes', [])) == 1:
                return functions
            return result
        known = {node['id'] for node in result['nodes']}
        extra = [node for node in functions['nodes'] if node['id'] not in known]
        if extra:
            ids = {node['id'] for node in extra}
            result['nodes'].extend(extra)
            result['edges'].extend(edge for edge in functions['edges']
                                   if edge['source'] in ids or edge['target'] in ids)
            result.setdefault('raw_calls', []).extend(functions.get('raw_calls', []))
        return result

    @lru_cache(maxsize=256)
    def recognized(path):
        """Limit prefix reads to ambiguous files and this extraction job."""
        try:
            with path.open('rb') as stream:
                return objc_source(stream.read(65536))
        except OSError:
            return False

    def choose(path):
        """Also recognize a Metal host using id<MTL…> through a local C header."""
        selected = original(path)
        suffix = path.suffix.lower()
        if suffix in {'.m', '.mm'} and selected is provider.extract_objc:
            return extract
        if suffix == '.m' and selected is None and recognized(path):
            return extract
        return selected

    return choose
