"""Bounded deployment discovery and source-provider adapters; never render a chart."""
from collections import defaultdict
from io import BytesIO
from pathlib import Path, PurePosixPath
import os
import re

from .documents.models import DocumentError
from .documents.provider_helm import HelmProvider
from .documents.provider_yaml import YamlProvider

MAX_FILES, MAX_ENTRIES, MAX_DEPTH = 240, 20000, 14
MAX_NODES = 20000
EXCLUDED = {'.git', '.venv', 'venv', 'node_modules', 'bin', 'obj', 'dist', 'build',
            'vendor', 'tests', 'test', 'testresults', 'test-results', 'fixtures', '__pycache__', '.idea', '.next'}


def deployment_file(path: str) -> bool:
    """Recognize deployment inputs independently of whether code indexing created nodes."""
    item = PurePosixPath(path)
    name = item.name.lower()
    parts = {part.lower() for part in item.parts[:-1]}
    if name.startswith('appsettings') and item.suffix.lower() == '.json':
        return True
    if name.startswith('.env') or name.endswith('.env') or name.endswith('.properties'):
        return True
    if name == 'chart.yaml' or name.endswith('.tpl'):
        return True
    if item.suffix.lower() not in {'.yaml', '.yml'}:
        return False
    return (name.startswith(('values', 'application', 'docker-compose', 'compose')) or
            bool(parts & {'helm', 'charts', 'chart', 'templates', 'k8s', 'kubernetes',
                          'deploy', 'deployment', 'deployments', 'manifests', '.helm'}))


def discover(root: Path) -> tuple[list[str], dict]:
    """Walk bounded directories without following symlinks; expose every discovery cap.

    Deterministic ordering applies within a directory. Oversized directories are
    omitted as a whole instead of silently choosing the filesystem's first files.
    """
    root = root.resolve()
    pending, result, seen = [(root, 0)], [], 0
    coverage = {'candidateFiles': 0, 'discoveryLimited': False, 'unavailableDirectories': 0,
                'unavailablePaths': ()}
    while pending:
        directory, depth = pending.pop()
        entries = []
        try:
            with os.scandir(directory) as stream:
                for entry in stream:
                    seen += 1
                    entries.append(entry)
                    if len(entries) > 2000 or seen > MAX_ENTRIES:
                        coverage['discoveryLimited'] = True
                        entries = []
                        break
        except OSError:
            coverage['unavailableDirectories'] += 1
            if len(coverage['unavailablePaths']) < 24:
                coverage['unavailablePaths'] += (directory.relative_to(root).as_posix(),)
            continue
        if seen > MAX_ENTRIES:
            break
        children = []
        for entry in sorted(entries, key=lambda item: item.name):
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() in EXCLUDED:
                        continue
                    if depth >= MAX_DEPTH:
                        coverage['discoveryLimited'] = True
                    else:
                        children.append((Path(entry.path), depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    relative = Path(entry.path).relative_to(root).as_posix()
                    if deployment_file(relative):
                        coverage['candidateFiles'] += 1
                        if len(result) < MAX_FILES:
                            result.append(relative)
                        else:
                            coverage['discoveryLimited'] = True
            except OSError:
                coverage['unavailableDirectories'] += 1
        pending.extend(reversed(children))
    return sorted(result), coverage


class CapturedPath:
    """Give existing document providers bounded captured bytes instead of reopening a path."""
    def __init__(self, source: dict):
        self.name = PurePosixPath(source['file']).name
        self.suffix = PurePosixPath(source['file']).suffix
        self.content = source['text'].encode('utf-8')

    def open(self, mode: str):
        """Providers may only read the captured buffer; no filesystem operation occurs."""
        if mode != 'rb':
            raise ValueError('Captured source is read only')
        return BytesIO(self.content)


def yaml_documents(source: dict) -> tuple[list[dict], dict, list[dict]]:
    """Reuse YAML/Helm providers, retaining scalar paths and symbolic template references.

    Returns decoded document dictionaries, path-to-line coordinates and public
    reference descriptors. Aliases have bounded expansion; cycles, duplicate and
    complex keys are rejected. No YAML constructors execute.
    """
    options = {'maxNodes': MAX_NODES, 'maxTokens': MAX_NODES * 2,
               'maxDepth': 48, 'maxInputBytes': 1024 * 1024}
    references = []
    original = source['text']
    if '{{' in original:
        tree = HelmProvider().parse(CapturedPath(source), options, {'logicalPath': source['file']})
        replacements = {}
        for node in tree['nodes']:
            attributes = node.get('attributes', {})
            span = node.get('sourceLocator', {})
            if node['kind'] != 'reference' or not span:
                continue
            index = len(references)
            expression = attributes.get('expression', '')
            simple = bool(re.fullmatch(r'\$?\.Values(?:\.[\w-]+)+(?:\s*\|\s*(?:s?quote))?', expression))
            reference = {'token': f'ATLAS_TEMPLATE_{index}',
                         'valuePath': attributes.get('valuePath', []),
                         'resolvable': attributes.get('scope') == 'chart-root' and simple,
                         'line': span.get('lineStart', 1)}
            references.append(reference)
            start, end = span['characterStart'], span['characterEnd']
            line_start = original.rfind('\n', 0, start) + 1
            line_end = original.find('\n', end)
            line_end = len(original) if line_end < 0 else line_end
            standalone = not original[line_start:start].strip() and not original[end:line_end].strip()
            replacements.setdefault((start, end), '' if standalone else reference['token'])
        # Structural actions remain blank; unknown expressions remain symbolic.
        masked = list(original)
        for (start, end), token in sorted(replacements.items(), reverse=True):
            masked[start:end] = token + '\n' * original[start:end].count('\n')
        text = ''.join(masked)
        text = re.sub(r'{{[\s\S]*?}}', lambda match: ''.join('\n' if char == '\n' else ' ' for char in match[0]), text)
        source = {**source, 'text': text}
    if PurePosixPath(source['file']).suffix == '.tpl':
        return [], {}, references
    tree = YamlProvider().parse(CapturedPath(source), options, {'logicalPath': source['file']})
    children = defaultdict(list)
    for node in tree['nodes']:
        children[node.get('parentId')].append(node)
    coordinates = {}
    aliases = {edge['source']: edge['target'] for edge in tree['edges'] if edge['relation'] == 'alias_of'}
    nodes = {node['id']: node for node in tree['nodes']}
    active = set()
    visits = 0

    def decode(node: dict, path: tuple, document_index: int):
        """Resolve captured YAML aliases with depth/work bounds; reject cycles and ambiguous keys."""
        nonlocal visits
        visits += 1
        if visits > MAX_NODES * 2 or len(path) > 48 or node['id'] in active:
            raise DocumentError('STRUCTURE_LIMIT', 'Deployment YAML alias/depth budget exceeded.')
        collection = node['attributes'].get('collection')
        if node['kind'] == 'reference':
            target = aliases.get(node['id'])
            if target is None:
                raise DocumentError('UNRESOLVED_ALIAS', 'Deployment YAML alias remains unresolved.')
            active.add(node['id'])
            try:
                return decode(nodes[target], path, document_index)
            finally:
                active.remove(node['id'])
        if collection == 'mapping':
            value = {}
            items = children[node['id']]
            for index in range(0, len(items) - 1, 2):
                key, child = items[index:index + 2]
                if key['kind'] != 'key' or key['attributes'].get('duplicateKey') or key['text'] in value:
                    code = 'UNRESOLVED_TEMPLATE_BRANCH' if '{{' in original else 'AMBIGUOUS_KEY'
                    raise DocumentError(code, 'Deployment YAML has an ambiguous key or conditional branch.')
                key_path = path + (key['text'],)
                coordinates[(document_index, key_path)] = key['sourceLocator'].get('lineStart', 1)
                value[key['text']] = decode(child, key_path, document_index)
            merged = value.pop('<<', None)
            if merged is not None:
                alternatives = merged if isinstance(merged, list) else [merged]
                defaults = {}
                for item in alternatives:
                    if not isinstance(item, dict):
                        raise DocumentError('AMBIGUOUS_KEY', 'YAML merge requires mappings.')
                    for key, child in item.items():
                        defaults.setdefault(key, child)
                defaults.update(value)
                value = defaults
            return value
        if collection == 'sequence':
            return [decode(child, path + (str(index),), document_index)
                    for index, child in enumerate(children[node['id']])]
        return node.get('text', '')

    documents = []
    for document in children[tree['nodes'][0]['id']]:
        roots = children[document['id']]
        if roots:
            value = decode(roots[0], (), len(documents))
            documents.append(value if isinstance(value, dict) else {})
    return documents, coordinates, references
