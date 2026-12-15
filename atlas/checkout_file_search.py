"""Bounded lexical declarations from one working-tree file, independent of a graph."""

from datetime import datetime, timezone
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path

from tree_sitter import Language, Parser

from .code_health_source import language_for
from . import checkout_mod_search
from .checkout_apple import APPLE, check_dialect, objc_declaration
from .parser_compat import compatible_tree
from .checkout_web_search import WEB_TYPES, literal_lines, web_declarations
from .build_progress import progress_for
from .language_analysis.runtime import AnalysisCache, compact, language_name
from .mcp_response_budget import json_bytes
from .interface_source import text as node_text
from .member_declarations import callable_initializer, declaration_name, method_parameters
from .member_languages import spec
from .project_file_inventory import SKIP_DIRECTORIES
from .source_viewer import MAX_SOURCE_BYTES, SourceError, _read_regular_file, _source_path
from .store import StoreError


MAX_AST_NODES = 20_000
MAX_DECLARATION_CHARS = 240
VERSION = 'checkout-file-declarations-v5'
_FILE_ALIASES = {'.pyi': '.py', '.cts': '.ts', '.mts': '.ts'}
# These parsers locate function definitions only. They do not enable code-health
# analysis, run preprocessors or source the shell file.
_FUNCTION_GRAMMARS = {'.c': spec('c', '', 'function_definition', ''),
                      '.sh': spec('bash', '', 'function_definition', '')}


def _file_path(root: Path, name: str) -> Path:
    """Require an exact slash-separated checkout path without aliases or cache directories."""
    parts = name.split('/')
    if (any(part in {'', '.', '..'} or part.endswith((' ', '.')) for part in parts)
            or any(char in name for char in '\\:')
            or any(ord(char) < 32 for char in name)
            or any(part.casefold() in SKIP_DIRECTORIES for part in parts)):
        raise SourceError('Use an exact repository-relative source path.', 403)
    actual_root, relative = _source_path(root, {'file': name})
    if actual_root != root or relative.as_posix() != name:
        raise SourceError('Source path changed or points to a symbolic link.', 403)
    return relative


def _build_info(entry) -> dict:
    """Sample build metadata without reading the graph or extending the session."""
    state = entry.store.list_projects()
    project = next(item for item in state['projects'] if item['id'] == entry.project_id)
    job = state.get('activeJob') or {}
    progress = progress_for(entry.store, job)
    return {'jobId': job.get('id'), 'status': project['status'], **({'progress': progress} if progress else {}),
            'publishedSnapshotId': project.get('snapshotId'),
            'snapshotAvailable': project.get('snapshotAvailable', False)}


def _generation(build: dict) -> str | None:
    """Keep one identity as the active job becomes its published snapshot."""
    return build['jobId'] or build['publishedSnapshotId']


def _c_function(node, source):
    """Follow nested C declarators without visiting every argument or confusing return types."""
    part = node.child_by_field_name('declarator')
    parameters = None
    while part is not None:
        if part.type == 'identifier':
            return node_text(part, source), 'callable', node_text(parameters, source)
        if part.type == 'function_declarator':
            # For a function returning a function pointer, the inner parameters belong to the name.
            parameters = part.child_by_field_name('parameters')
        if part.type == 'parenthesized_declarator':
            # A leading comment is a named child too, ahead of the actual declarator.
            part = part.named_child(0)
            while part is not None and (part.is_extra or part.type == 'comment'):
                part = part.next_named_sibling
        else:
            part = part.child_by_field_name('declarator')
    return '', '', ''


def _declaration(node, source, language) -> tuple[str, str, str]:
    """
    Extract one lexical declaration using bytes or bounded disk-backed slices.

    Args:
        node: Current syntax node from the complete-context tree.
        source: UTF-8 bytes or a source adapter supporting bounded byte slices.
        language: Existing registered language profile and declaration kinds.
    Returns:
        Name, declaration kind and parameter expression; empty strings for other nodes.
    """
    if language.name in {'c', 'objc', 'metal'} and node.type == 'function_definition':
        return _c_function(node, source)
    if language.name == 'objc':
        return objc_declaration(node, source, language, _c_function)
    if not isinstance(source, bytes):
        from .large_source_search import declaration_parts
        if node.type in language.classes:
            name, _ = declaration_parts(node, source)
            return name, 'type', ''
        if node.type in language.methods:
            name, params = declaration_parts(node, source)
            kind = 'constructor' if node.type == 'constructor_declaration' else 'callable'
            return name, kind, params
        if language.name in {'javascript', 'typescript'} and node.type == 'variable_declarator':
            name, params = declaration_parts(node, source, callable_value=True)
            if name:
                return name, 'callable', params
            return _variable(node, source)
        return '', '', ''
    if node.type in language.classes:
        return declaration_name(node, source), 'type', ''
    if node.type in language.methods:
        kind = 'constructor' if node.type == 'constructor_declaration' else 'callable'
        return declaration_name(node, source), kind, method_parameters(node, source)
    if language.name in {'javascript', 'typescript'} and node.type == 'variable_declarator':
        initializer = callable_initializer(node.child_by_field_name('value'))
        if initializer is not None:
            params = method_parameters(initializer, source)
            parameter = initializer.child_by_field_name('parameter')
            if not params and parameter is not None:
                params = source[parameter.start_byte:parameter.end_byte].decode('utf-8')
            return declaration_name(node, source), 'callable', params
        return _variable(node, source)
    return '', '', ''


def _variable(node, source):
    """Report simple JS/TS bindings without leaking initializer text or misnaming destructuring."""
    name = node.child_by_field_name('name')
    if name is None or name.type != 'identifier':
        return '', '', ''
    return source[name.start_byte:name.end_byte].decode('utf-8'), 'variable', ''


def _search_declarations(tree, source, language, query: str, limit: int) -> dict:
    """
    Find source-order declarations without allocating a wide Python sibling frontier.

    Args:
        tree: One complete-context Tree-sitter syntax tree.
        source: Immutable bytes or a bounded disk-backed declaration-slice adapter.
        language: Existing registered declaration-kind profile.
        query: Case-insensitive lexical filter, including its type owner.
        limit: Maximum returned matches; total counts remain limited by AST visits.
    Returns:
        Bounded declarations and explicit syntax, traversal and source-text coverage.
    """
    cursor = tree.walk()
    owners = ['']
    visited = total = 0
    matches = []
    term = query.casefold()
    finished = False
    while not finished and visited < MAX_AST_NODES:
        node, owner = cursor.node, owners[-1]
        skip = not node.is_named or node.is_error or node.is_missing
        if node.is_named:
            visited += 1
        if node.has_error and node.type in language.classes | language.methods:
            skip = True
        if not skip:
            name, kind, params = ('', '', '') if node.has_error else _declaration(node, source, language)
            if name:
                qualified = f'{owner}.{name}' if owner else name
                if not isinstance(source, bytes) and len(qualified) > MAX_DECLARATION_CHARS:
                    source.truncated = True
                    qualified = qualified[:MAX_DECLARATION_CHARS]
                # Keep the default callable overview and avoid matching every local in a named function.
                candidate = name if kind == 'variable' and '.' not in term else qualified
                if (term or kind != 'variable') and term in candidate.casefold():
                    total += 1
                    if len(matches) < limit:
                        matches.append({
                            'name': name[:MAX_DECLARATION_CHARS], 'kind': kind,
                            'owner': owner[:MAX_DECLARATION_CHARS], 'line': node.start_point.row + 1,
                            'endLine': node.end_point.row + 1,
                            'parameterList': params[:MAX_DECLARATION_CHARS],
                            'textTruncated': max(len(name), len(owner), len(params)) > MAX_DECLARATION_CHARS
                                             or getattr(source, 'truncated', False),
                        })
                if kind != 'variable':
                    owner = qualified
            # TreeCursor keeps an O(depth) path rather than allocating all siblings.
            if cursor.goto_first_child():
                owners.append(owner)
                continue
        while not cursor.goto_next_sibling():
            if not cursor.goto_parent():
                finished = True
                break
            owners.pop()
    limited = not finished
    text_limited = getattr(source, 'truncated', False)
    syntax_errors = tree.root_node.has_error
    kinds = ['type', 'callable', 'constructor']
    if language.name in {'c', 'bash'}:
        kinds = ['callable']
    if language.name in {'objc', 'metal'}:
        kinds = ['type', 'callable']
        if 'declaration' in language.methods:
            kinds.append('prototype')
    if term and language.name in {'javascript', 'typescript'}:
        kinds.append('variable')
    return {'declarations': matches, 'total': total,
            'truncated': limited or text_limited or total > limit,
            'coverage': {'status': 'partial' if syntax_errors or limited or text_limited else 'complete',
                         'syntaxErrors': syntax_errors, 'astLimited': limited,
                         'visitedAstNodes': visited, 'maxAstNodes': MAX_AST_NODES,
                         'maxFileBytes': getattr(source, 'max_bytes', MAX_SOURCE_BYTES), 'resultLimit': limit,
                         'declarationKinds': kinds}}


def _next_search(entry, build, result, path, query, limit):
    """Offer the next checkout operation when bounded declaration traversal stops early.

    Graph results belong to a published snapshot. Its source hash must be
    checked independently against the working-tree hash on this file response.
    """
    if not result.get('truncated'):
        return
    session = {'sessionId': entry.session_id}
    if not build.get('snapshotAvailable') or build.get('jobId'):
        result['nextCalls'] = [{'tool': 'get_checkout_map', 'arguments': session}]
        result['nextStep'] = 'После публикации ищите символ в готовой карте и сверьте хеш файла.'
        return
    args = {**session, 'snapshotId': build['publishedSnapshotId'], 'limit': limit,
            'query': query or path[:500], 'compact': True}
    result['nextCalls'] = [{'tool': 'search_checkout_nodes', 'arguments': args}]
    result['nextStep'] = 'Сверьте путь и хеш файла в снимке с текущим файлом.'


def lexical_declarations(content, language, query, limit):
    """Parse bounded UTF-8 bytes with the selected grammar and report recovery limits."""
    try:
        if b'\0' in content:
            raise UnicodeError
        source = content.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n').encode('utf-8')
    except UnicodeError as error:
        raise StoreError('Source must be UTF-8 text.', 415) from error
    try:
        module = import_module(language.module)
        parser = Parser(Language(getattr(module, language.language_function)()))
    except (ImportError, AttributeError, ValueError) as error:
        raise StoreError('Declaration grammar is unavailable.', 503) from error
    return _search_declarations(parser.parse(source), source, language, query, limit)


def search_checkout_file(entry, path: str, query: str, limit: int) -> dict:
    """
    Read one leased source, using block-backed parsing only after the viewer-size refusal.

    Args:
        entry: Live leased checkout session supplied by the existing API boundary.
        path: Exact repository-relative source path without aliases or symlinks.
        query: Case-insensitive declaration or anchor filter. Web queries also return literal lines.
        limit: Existing validated maximum number of returned declarations.
    Returns:
        File-local evidence with raw source hash and a rechecked build generation.
    Raises:
        StoreError: Unsafe, changed, unsupported or over-budget source, unavailable grammar,
            or busy large-input slots. Small sources retain the existing 1 MiB reader.
    """
    root = Path(entry.record['checkout'])
    build_before = _build_info(entry)
    try:
        relative = _file_path(root, path)
        # Additional suffixes use the exact same grammar only for file-local analysis.
        suffix = relative.suffix.lower()
        language = APPLE.get(suffix) or _FUNCTION_GRAMMARS.get(suffix) or language_for('file' + _FILE_ALIASES.get(suffix, suffix))
        web_type = WEB_TYPES.get(suffix)
        mod_source = suffix in checkout_mod_search.SUFFIXES
        if language is None and not web_type and not mod_source:
            raise SourceError('No declaration grammar is available for this source type.', 415)
        try:
            content = _read_regular_file(root, relative)
        except SourceError as error:
            if error.status != 413 or web_type or mod_source:
                raise
            return _large_search(entry, root, relative, path, language, query, limit, build_before)
        if suffix in {'.m', '.h'}:
            check_dialect(content[:65536])
        read_at = datetime.now(timezone.utc).isoformat()
        if b'\0' in content:
            raise SourceError('Source must be UTF-8 text.', 415)
        text = content.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
    except SourceError as error:
        raise StoreError(str(error), error.status) from error
    except UnicodeDecodeError as error:
        raise StoreError('Source must be UTF-8 text.', 415) from error
    if mod_source:
        result = checkout_mod_search.search_mod_source(entry.store.mods, path, content, query, limit)
        if result is None:
            raise StoreError('No active language analysis mod for this file.', 415)
        digest = sha256(content).hexdigest()
    elif web_type:
        result = web_declarations(text, web_type, query, limit)
        digest = sha256(content).hexdigest()
    else:
        result, digest = _code_search(entry, path, language, content, text, query, limit)
    if query and not mod_source and (web_type or suffix in APPLE or language.name in {'javascript', 'typescript'}):
        result['literalMatches'] = literal_lines(text, query, limit)
    try:
        unchanged = _read_regular_file(root, relative) == content
    except SourceError:
        unchanged = False
    if not unchanged:
        raise StoreError('Source changed during file search. Retry with current source.', 409)

    build = _build_info(entry)
    if _generation(build) != _generation(build_before):
        raise StoreError('Checkout map build changed during file search. Retry.', 409)
    _next_search(entry, build, result, path, query, limit)
    identity = [VERSION, entry.session_id, _generation(build), path, digest]
    if mod_source:
        identity.append(result['coverage']['modFingerprint'])
    revision = json.dumps(identity, separators=(',', ':')).encode()
    return {'scope': 'file', 'sourceKind': 'working-tree', 'projectId': entry.project_id,
            'file': path, 'language': result.get('language') or web_type or language.name, 'sourceHash': digest, 'sourceReadAt': read_at,
            'previewRevision': sha256(revision).hexdigest(), 'build': build, **result}


def _code_search(entry, path, language, content, text, query, limit):
    """Reuse the parsed tree for file diagnostics when normalization preserves byte offsets."""
    source = text.encode('utf-8')
    try:
        module = import_module(language.module)
        parser = Parser(Language(getattr(module, language.language_function)()))
    except (ImportError, AttributeError, ValueError) as error:
        raise StoreError('Declaration grammar is unavailable.', 503) from error
    if language.name in {'c', 'metal'}:
        tree, adaptation = compatible_tree(language.name, source, parser)
    else:
        tree, adaptation = parser.parse(source), None
    result = _search_declarations(tree, source, language, query, limit)
    if adaptation:
        result['coverage']['parserView'] = adaptation['policy']
    if language_name(path):
        cache = getattr(entry.store, 'language_cache', None) or AnalysisCache()
        facts, digest, _ = cache.analyze(path, content, tree=tree if source == content else None)
        budget = 60_000 - json_bytes(result) - len(path.encode('utf-8'))
        if budget >= 512:
            result['languageAnalysis'] = compact(facts, budget, query)
    else:
        digest = sha256(content).hexdigest()
    return result, digest


def _large_search(entry, root, relative, path, language, query, limit, before):
    """
    Parse a large file through one disk-backed syntax tree and preserve revision checks.

    Args:
        entry: Leased private checkout session; never a permanent map registration.
        root: Canonical checkout root validated by the ordinary file-search route.
        relative: Exact safe source path relative to root.
        path: Original public repository-relative path for provenance.
        language: Existing registered grammar profile.
        query: Case-insensitive declaration-name filter.
        limit: Existing bounded result count.
        before: Build-generation sample taken before any source read.
    Returns:
        File-local declarations with explicit large-input and partial-text boundaries.
    Raises:
        StoreError: Grammar unavailable, unsafe/changed source, busy slots or generation conflict.
    """
    from .large_source_search import large_source, MAX_LARGE_SOURCE_BYTES, MAX_SLICE_BYTES, BLOCK_BYTES
    try:
        module = import_module(language.module)
        parser = Parser(Language(getattr(module, language.language_function)()))
    except (ImportError, AttributeError, ValueError) as error:
        raise StoreError('Declaration grammar is unavailable.', 503) from error
    try:
        with large_source(root, relative) as (source, digest):
            if relative.suffix.lower() in {'.h', '.m'}:
                check_dialect(source.read(0, (0, 0)))
            source.max_bytes = MAX_LARGE_SOURCE_BYTES
            result = _search_declarations(parser.parse(source.read), source, language, query, limit)
            input_memory = 'Windows source reads use bounded whole-file buffers.' if source.mode == 'bounded-windows-buffer' else 'Input is block-backed.'
            result['coverage'].update(blockBytes=BLOCK_BYTES, maxDeclarationBytes=MAX_SLICE_BYTES,
                                      textLimited=source.truncated, inputMode=source.mode,
                                      memoryScope=input_memory + ' Native AST memory scales with source size.')
    except SourceError as error:
        raise StoreError(str(error), error.status) from error
    build = _build_info(entry)
    if language_name(path):
        result['languageAnalysis'] = {'scope': 'file', 'status': 'unavailable', 'reason': 'size',
                                      'maxFileBytes': MAX_SOURCE_BYTES}
    if _generation(build) != _generation(before):
        raise StoreError('Checkout map build changed during file search. Retry.', 409)
    _next_search(entry, build, result, path, query, limit)
    revision = json.dumps([VERSION, entry.session_id, _generation(build), path, digest],
                          separators=(',', ':')).encode()
    return {'scope': 'file', 'sourceKind': 'working-tree', 'projectId': entry.project_id,
            'file': path, 'language': language.name, 'sourceHash': digest,
            'sourceReadAt': datetime.now(timezone.utc).isoformat(),
            'previewRevision': sha256(revision).hexdigest(), 'build': build, **result}
