"""
Bound local file scheduling without resetting whole-snapshot fact budgets.
"""

from hashlib import sha256

from .code_tree_incremental import read_fenced_source, source_identity
from .source_viewer import MAX_SOURCE_BYTES, _check_capture


class EnrichmentTrees:
    """Retain bounded read-only ASTs for the same project's lexical passes."""

    def __init__(self, budget=24 * 1024 * 1024):
        """Set the memory budget for retained source bytes and native trees."""
        self.budget = budget
        self.project = None
        self.entries = {}
        self.size = 0
        self.hits = self.parsed = self.source_hits = 0

    def start(self, project):
        """Reset build counters and release trees when switching projects."""
        if self.project != project:
            self.entries.clear()
            self.size = 0
            self.project = project
        self.hits = self.parsed = self.source_hits = 0

    def source(self, root, relative, filename, grammar):
        """Read only when the current path cannot reuse verified bytes for this AST."""
        old = self.entries.get((filename, grammar))
        if old is not None and old[4] is not None and old[4] == source_identity(root, relative):
            # The file may be stable while this build expects a different revision.
            _check_capture(root, relative, old[3])
            self.source_hits += 1
            return old[3], old[4]
        return read_fenced_source(root, relative, MAX_SOURCE_BYTES)

    def parse(self, filename, grammar, source, parse, *, identity=None, parser=None):
        """Return a read-only (tree, adaptation) for this filename, grammar and source bytes.

        parse builds the pair on a miss. With a Tree-sitter parser, also check
        its actual language and included ranges. identity identifies a fenced
        source read and is optional when a stage already read its own bytes.
        """
        key = filename, grammar
        digest = sha256(source).digest()
        old = self.entries.get(key)
        if old and old[0] == digest and old[3] == source and _compatible_parser(old[1][0], parser):
            self.hits += 1
            if identity is not None and old[4] != identity:
                self.entries[key] = (*old[:4], identity)
            return old[1]
        if old:
            self.size -= old[2]
            del self.entries[key]
        result = parse()
        self.parsed += 1
        tree, adaptation = result
        # Retain a stable prefix of opted-in files when the working set exceeds RAM.
        # Adapted trees keep extra source coordinates and are rebuilt on demand.
        if adaptation is None:
            cost = len(source) + 256 + 128 * tree.root_node.descendant_count
            if self.size + cost <= self.budget:
                self.entries[key] = digest, result, cost, source, identity
                self.size += cost
        return result


def _compatible_parser(tree, parser):
    """Match the UTF-8 parser settings when supplied by a lexical analyzer."""
    if parser is None:
        return True
    return tree.language == parser.language and tree.included_ranges == parser.included_ranges


def parse_tree(trees, filename, grammar, source, parser, *, identity=None):
    """Parse the exact UTF-8 source for filename or borrow matching syntax from trees.

    grammar names the parser family. An optional fenced identity enables
    later source reuse. Each analyzer gets a private Tree-sitter handle, so
    its edits cannot affect retained syntax or other analyzers' cursors.
    """
    if trees is None:
        return parser.parse(source)
    tree, _ = trees.parse(filename, grammar, source, lambda: (parser.parse(source), None),
                          identity=identity, parser=parser)
    return tree.copy()


def file_batches(files, max_files=32):
    """
    Yield ordered whole-file batches; the caller retains one shared capture.

    max_files limits scheduling granularity, not the total source allowance.
    The original order is preserved because enrichment IDs and evidence must not
    depend on how files are assigned to worker batches.
    """
    if type(max_files) is not int or not 1 <= max_files <= 1024:
        raise ValueError('Enrichment batch size must be between 1 and 1024')
    batch = []
    for filename in files:
        batch.append(filename)
        if len(batch) == max_files:
            yield batch
            batch = []
    if batch:
        yield batch
