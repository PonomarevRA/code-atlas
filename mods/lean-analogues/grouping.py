"""Partition Atlas IDs by exact, undirected Lean neighbourhoods without executing Lean."""

from collections import defaultdict


def group(graph):
    """Group theorems sharing at least two Lean neighbours, leaving all other IDs separate.

    The v1 projection has no direction or edge kind. Ignore containment hubs such as
    files and namespaces. Equal names, equal degree and one shared helper are too weak.
    Keep full sorted IDs as keys to avoid collisions and pairwise graph comparisons.
    """
    kinds = {node["id"]: node.get("kind") for node in graph["nodes"]}
    neighbours = {key: set() for key, kind in kinds.items() if kind == "lean-theorem"}
    support = {"lean-theorem", "lean-definition", "lean-axiom", "lean-instance"}
    for edge in graph["edges"]:
        source, target = edge["source"], edge["target"]
        if source == target:
            continue
        if source in neighbours and kinds.get(target) in support:
            neighbours[source].add(target)
        if target in neighbours and kinds.get(source) in support:
            neighbours[target].add(source)

    candidates = defaultdict(list)
    partitions = []
    for key in sorted(kinds):
        adjacent = neighbours.get(key)
        if adjacent and len(adjacent) >= 2:
            candidates[tuple(sorted(adjacent))].append(key)
        else:
            partitions.append([key])
    partitions.extend(candidates.values())
    return partitions
