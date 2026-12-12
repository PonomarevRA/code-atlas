"""Small deterministic HNSW for local project names, qualified identifiers and paths.

Use cosine on binary character trigrams. A fixed geometric level generator,
label insertion order and explicit tie breaking make repeated builds reproducible.
The index is immutable after construction; query frontiers are request-local.
"""
from heapq import heappop, heappush, heapreplace, nsmallest
from itertools import chain
from math import sqrt
from random import Random
import re
from sys import getsizeof


_BOUNDARY = re.compile(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')
_WORD = re.compile(r'[^\W_]+')
_M = 8
_CONSTRUCTION_EF = 24
_POSTING_LIMIT = 96
_SEED_FEATURES = 10
_MAX_FEATURES = 32_768
_MAX_VECTOR_BYTES = 20 * 1024 * 1024
_MAX_LABEL_CHARS = 8192


def _grams(text):
    """Match both contiguous names and token edges, including short acronyms like IO."""
    words = _WORD.findall(_BOUNDARY.sub(' ', text).casefold())
    if not words:
        return set()
    joined = ''.join(words)
    grams = {joined[i:i + 3] for i in range(len(joined) - 2)}
    for word in words:
        grams.add('^' + word[:2])
        grams.add(word[-2:] + '$')
    return grams


def similarity(query: str, label: str) -> float:
    """Score one label using the index's exact binary cosine, without building a graph."""
    left, right = _grams(query), _grams(label)
    if not left or not right:
        return 0.0
    return len(left & right) / sqrt(len(left) * len(right))


def _neighbors(links):
    """Insertion needs weighted heaps; completed layers store only vertex numbers."""
    if isinstance(links, tuple):
        return links
    return (neighbor for _, neighbor in links)


class HnswIndex:
    """Insert one vertex per distinct nonempty vector; retain all original label offsets."""

    def __init__(self, labels: list[str]):
        """Build graph layers, raising ValueError so oversized inventories can use exact search."""
        self._features = {}
        self._vectors = []
        self._weights = []
        self._labels = []
        self._layers = []
        self._entry = 0
        self._lookup = {}
        self._postings = []
        self._counts = []
        rng = Random(42)
        vector_bytes = 0
        for offset, label in enumerate(labels):
            if len(label) > _MAX_LABEL_CHARS:
                raise ValueError('HNSW label length exceeds budget')
            vector = 0
            features = [self._features.setdefault(gram, len(self._features)) for gram in sorted(_grams(label))]
            if len(self._features) > _MAX_FEATURES:
                raise ValueError('HNSW trigram vocabulary exceeds budget')
            for feature in features:
                vector |= 1 << feature
            if not vector:
                continue
            index = self._lookup.setdefault(vector, len(self._vectors))
            if index < len(self._vectors):
                self._labels[index].append(offset)
                continue
            vector_bytes += getsizeof(vector)
            if vector_bytes > _MAX_VECTOR_BYTES:
                raise ValueError('HNSW vector memory exceeds budget')
            self._vectors.append(vector)
            self._weights.append(1 / sqrt(vector.bit_count()))
            self._labels.append([offset])
            self._record_seeds(index, features)
            level = 0
            while rng.randrange(_M) == 0:
                level += 1
            self._insert(index, level)
        for layer in self._layers:
            for index, links in layer.items():
                layer[index] = tuple(_neighbors(links))
        for feature, indices in enumerate(self._postings):
            if len(indices) > _POSTING_LIMIT:
                indices.sort(key=self._weights.__getitem__, reverse=True)
                self._postings[feature] = indices[:_POSTING_LIMIT]

    def _record_seeds(self, index, features):
        """Bound frequent postings during insertion, retaining short labels with high cosine."""
        for feature in features:
            if feature == len(self._postings):
                self._postings.append([])
                self._counts.append(0)
            indices = self._postings[feature]
            self._counts[feature] += 1
            indices.append(index)
            if len(indices) == 2 * _POSTING_LIMIT:
                indices.sort(key=self._weights.__getitem__, reverse=True)
                del indices[_POSTING_LIMIT:]

    def _descend(self, vector, stop):
        """Greedily follow improving links above the target layer."""
        entry = self._entry
        vectors, weights = self._vectors, self._weights
        best = (vector & vectors[entry]).bit_count() * weights[entry]
        for level in range(len(self._layers) - 1, stop, -1):
            layer = self._layers[level]
            while True:
                previous = entry
                for other in _neighbors(layer[entry]):
                    score = (vector & vectors[other]).bit_count() * weights[other]
                    if score > best:
                        best, entry = score, other
                if previous == entry:
                    break
        return entry

    def _beam(self, layer, vector, entry, ef, seeds=()):
        """Explore nearest candidates first and keep a bounded heap of the best visited vertices."""
        vectors, weights = self._vectors, self._weights
        score = (vector & vectors[entry]).bit_count() * weights[entry]
        frontier, best = [(-score, entry)], [(score, -entry)]
        seen = {entry}
        while frontier:
            negative, vertex = heappop(frontier)
            if -negative < best[0][0] and len(best) == ef:
                break
            links = _neighbors(layer[vertex])
            if seeds and vertex == entry:
                links = chain(links, seeds)
            for other in links:
                if other in seen:
                    continue
                seen.add(other)
                score = (vector & vectors[other]).bit_count() * weights[other]
                if len(best) < ef:
                    heappush(best, (score, -other))
                elif score > best[0][0] or score == best[0][0] and -other > best[0][1]:
                    heapreplace(best, (score, -other))
                else:
                    continue
                heappush(frontier, (-score, other))
        return sorted(best, reverse=True)

    def _insert(self, vertex, level):
        """Connect to M neighbors per shared layer and prune reciprocal links by similarity."""
        vector = self._vectors[vertex]
        entry = self._descend(vector, level)
        for depth in range(min(level, len(self._layers) - 1), -1, -1):
            layer = self._layers[depth]
            neighbors = self._beam(layer, vector, entry, _CONSTRUCTION_EF)
            entry = -neighbors[0][1]
            links = layer[vertex] = []
            capacity = _M if depth else 2 * _M
            for score, negative in neighbors[:_M]:
                other = -negative
                similarity = score * self._weights[vertex]
                heappush(links, (similarity, other))
                reverse = layer[other]
                if len(reverse) < capacity:
                    heappush(reverse, (similarity, vertex))
                elif similarity > reverse[0][0]:
                    heapreplace(reverse, (similarity, vertex))
        while len(self._layers) <= level:
            self._layers.append({vertex: []})
            self._entry = vertex

    def _query(self, query):
        """Keep unknown features in the denominator without mutating the vocabulary."""
        grams = _grams(query)
        vector = 0
        features = []
        for gram in grams:
            feature = self._features.get(gram)
            if feature is not None:
                vector |= 1 << feature
                features.append(feature)
        return vector, len(grams), features

    def _rank(self, candidates, vector, size, limit):
        """Expand duplicate labels and break cosine ties by the original input position."""
        results = []
        for vertex in candidates:
            other = self._vectors[vertex]
            overlap = (other & vector).bit_count()
            if not overlap:
                continue
            cosine = overlap / sqrt(size * other.bit_count())
            for index in self._labels[vertex][:limit]:
                results.append((index, cosine))
        return nsmallest(limit, results, key=lambda match: (-match[1], match[0]))

    def search(self, query: str, limit: int, ef: int) -> list[tuple[int, float]]:
        """Visit an approximate neighborhood of breadth ef, with at least limit candidates."""
        vector, size, features = self._query(query)
        if not vector or limit <= 0:
            return []
        entry = self._lookup.get(vector)
        if entry is None:
            entry = self._descend(vector, 0)
        # A local project prefix can be a weak match for the entire path. Rarest
        # trigrams seed distant neighborhoods without scanning the full inventory.
        selected = nsmallest(_SEED_FEATURES, features, key=lambda i: (self._counts[i], i))
        seeds = (other for i in selected for other in self._postings[i])
        candidates = self._beam(self._layers[0], vector, entry, max(ef, limit), seeds)
        return self._rank((-negative for _, negative in candidates), vector, size, limit)

    def exact(self, query: str, limit: int) -> list[tuple[int, float]]:
        """Exhaustively evaluate the same metric for recall measurements."""
        vector, size, _ = self._query(query)
        if not vector or limit <= 0:
            return []
        return self._rank(range(len(self._vectors)), vector, size, limit)
