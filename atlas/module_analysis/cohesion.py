"""Conservative move-together hypotheses based on internal imports and verified call sites."""

from collections import Counter, defaultdict

from .areas import shared_topic
from .import_graph import _check_cancel, verified_dependency


def _folder(files, parent):
    """Suggest a sibling area only when both basenames share a meaningful prefix."""
    name = shared_topic(*files)
    if not name or name == parent.split('/')[-1]:
        return None
    return name if parent == '.' else parent + '/' + name


def _function(node):
    """Avoid labeling an imported file or class as a callable."""
    name = node.get('name') or node.get('label')
    if not isinstance(name, str) or not name:
        return None
    if node.get('kind') in ('class', 'interface', 'type', 'file', 'module'):
        return None
    if node.get('kind') in ('function', 'method') or name.endswith('()'):
        return name[:120]
    return None


def _neighbor(neighbors, files, a, b):
    """Only the distinction between 1, 2–8 and more than 8 neighbors matters."""
    if a in files and len(neighbors[a]) < 9:
        neighbors[a].add(b)
    if b in files and len(neighbors[b]) < 9:
        neighbors[b].add(a)


def recommendations(block, imports, graph, cancelled=None):
    """Rank small cohesive pairs, suppressing one-way shared utilities and cross-area moves.

    Only suggest a concrete folder when there is corroborating filename evidence.
    Include exact callable pairs when captured calls support the grouping.
    """
    files = set(block['files'])
    if len(files) < 2:
        return []
    links, names, neighbors = Counter(), defaultdict(set), defaultdict(set)
    nodes = {}
    for index, node in enumerate(graph['nodes']):
        _check_cancel(cancelled, index)
        if isinstance(node.get('file'), str) and node['file']:
            nodes[node['id']] = node
    for index, site in enumerate(imports):
        _check_cancel(cancelled, index)
        a, b = site['file'], site['targetFile']
        if a == b:
            continue
        _neighbor(neighbors, files, a, b)
        if a not in files or b not in files:
            continue
        links[a, b] += 1
        pair = tuple(sorted((a, b)))
        for fact in site['facts']:
            function = _function(nodes.get(fact['targetNodeId'], {}))
            if function:
                names[pair].add(function)

    hashes = (graph.get('metadata') or {}).get('sourceFileHashes') or {}
    calls = Counter()
    for index, edge in enumerate(graph['edges']):
        _check_cancel(cancelled, index)
        if (edge.get('relation') != 'calls' or not isinstance(edge.get('source'), str)
                or not isinstance(edge.get('target'), str)):
            continue
        source, target = nodes.get(edge.get('source')), nodes.get(edge.get('target'))
        if not source or not target:
            continue
        a, b = source['file'], target['file']
        if a == b or (a not in files and b not in files):
            continue
        if not verified_dependency(edge, source, a, target, b, hashes):
            continue
        _neighbor(neighbors, files, a, b)
        if a not in files or b not in files:
            continue
        pair = tuple(sorted((a, b)))
        calls[pair] += 1
        for node in (source, target):
            function = _function(node)
            if function:
                names[pair].add(function)

    proposals = _rank(links, calls, names, neighbors, cancelled)
    # A new Python package can shadow a module in this or a different inferred block.
    if any(item['suggestedFolder'] for item in proposals):
        occupied = {node['file'].casefold() for node in nodes.values()}
        for item in proposals:
            folder = item['suggestedFolder']
            if folder and (folder.casefold() in occupied or folder.casefold() + '.py' in occupied):
                item['suggestedFolder'] = None
                item['reason'] += ' Совпадает с именем существующего файла или модуля. Выберите другое имя папки.'
    return proposals


def _rank(links, calls, names, neighbors, cancelled):
    """Choose non-overlapping local pairs, excluding hubs even if an import is mutual."""
    candidates = []
    pairs = {tuple(sorted(key)) for key in links}
    pairs.update(calls)
    for index, (a, b) in enumerate(pairs):
        _check_cancel(cancelled, index)
        if a.rpartition('/')[0] != b.rpartition('/')[0]:
            continue
        mutual = bool(links[a, b] and links[b, a])
        folder = _folder((a, b), a.rpartition('/')[0] or '.')
        isolated = len(neighbors[a]) == len(neighbors[b]) == 1
        if not (mutual or isolated or folder):
            continue
        if max(len(neighbors[a]), len(neighbors[b])) > 8:
            continue
        # Mutual coupling is stronger evidence than many repeated sites in one direction.
        rank = (not mutual, not isolated, not folder, not calls[a, b])
        candidates.append((rank, a, b, folder))
    used, proposals = set(), []
    for _, a, b, folder in sorted(candidates):
        if a in used or b in used:
            continue
        used.update((a, b))
        if links[a, b] and links[b, a]:
            why = 'Взаимные импорты. Сохраните рядом или выделите общий контракт'
        elif folder:
            why = 'Общий префикс и прямая связь. Проверьте перенос вместе'
        else:
            why = 'По учтённым связям файлы образуют пару. Проверьте общую ответственность'
        proposals.append({'files': [a, b], 'functions': sorted(names[a, b])[:8],
                          'reason': f'{why}. Импортов между файлами — {links[a, b] + links[b, a]}, связей вызовов — {calls[a, b]}.',
                          'suggestedFolder': folder, 'advisory': True})
        if len(proposals) == 4:
            break
    return proposals
