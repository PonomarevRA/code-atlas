"""Infer feature boundaries inside flat folders only when names and imports agree."""

from collections import Counter, defaultdict
from pathlib import PurePosixPath
import re

_GENERIC = {'test', 'spec', 'main', 'index', 'base', 'common', 'utils', 'shared', 'lib', 'app', 'code'}


def shared_topic(a, b):
    """Keep up to three matching tokens from sibling filenames, skipping generic names."""
    if a.rpartition('/')[0] != b.rpartition('/')[0]:
        return None
    left, right = (PurePosixPath(path).stem.lower() for path in (a, b))
    matches = []
    for first, second in zip(re.split('[-_.]', left), re.split('[-_.]', right)):
        if first != second or not re.fullmatch('[a-z][a-z0-9]{0,39}', first):
            break
        matches.append(first)
        if len(matches) == 3:
            break
    topic = '_'.join(matches)
    if len(topic) >= 3 and topic not in _GENERIC:
        return topic
    return None


def refine_areas(owners, sites, cancel_event, check_cancel):
    """Partition flat areas by repeated, connected filename themes, with stable tie handling.

    A topic must be supported by a direct import between siblings. Split only
    if the parent contains other files. Never alter actual file identities.
    """
    sizes = Counter(owners.values())
    votes = defaultdict(Counter)
    for i, (a, b, _) in enumerate(sites):
        check_cancel(cancel_event, i)
        if a == b or owners[a] != owners[b] or sizes[owners[a]] < 3:
            continue
        topic = shared_topic(a, b)
        if topic and topic != owners[a].split('/')[-1]:
            votes[a][topic] += 1
            votes[b][topic] += 1

    selected = {}
    for file, choices in votes.items():
        ranked = choices.most_common(2)
        if len(ranked) == 1 or ranked[0][1] > ranked[1][1]:
            selected[file] = ranked[0][0]

    # If a bridge has another dominant topic, do not leave orphan members behind.
    groups = defaultdict(set)
    for i, (a, b, _) in enumerate(sites):
        check_cancel(cancel_event, i)
        if a != b and a in selected and selected[a] == selected.get(b) and owners[a] == owners[b]:
            parent = a.rpartition('/')[0] or '.'
            if parent == (b.rpartition('/')[0] or '.') and len(parent) + len(selected[a]) <= 4094:
                groups[parent + '::' + selected[a]].update((a, b))
    for key, files in groups.items():
        if len(files) < sizes[owners[min(files)]]:
            for file in files:
                owners[file] = key
