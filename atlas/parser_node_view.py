"""Project insertion-only parser AST coordinates back onto the original source bytes."""

from bisect import bisect_left, bisect_right
from tree_sitter import Node, Point


class SourceCoordinates:
    """One immutable source/map shared by the small adapted file's node wrappers."""
    def __init__(self, source, insertions):
        """Use validated original positions; inserted punctuation never enters source evidence."""
        self.source = source
        self.insertions = tuple(insertions)
        self.view_positions = tuple(position + number for number, position in enumerate(insertions))
        self.lines = [0] + [index + 1 for index, value in enumerate(source) if value == 10]

    def original(self, offset):
        """An inserted punctuation position maps to the adjacent original boundary."""
        return offset - bisect_left(self.view_positions, offset)

    def point(self, offset):
        """Columns are UTF-8 bytes, matching tree-sitter's source coordinate convention."""
        row = bisect_right(self.lines, offset) - 1
        return Point(row, offset - self.lines[row])

    def wrap(self, value):
        """Wrap only native AST nodes/collections; scalar identities remain unchanged."""
        if isinstance(value, Node):
            return SourceNode(value, self)
        if isinstance(value, list):
            return [self.wrap(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.wrap(item) for item in value)
        return value


class SourceNode:
    """Read-only member-capture node surface with original byte/line/text coordinates."""
    def __init__(self, node, coordinates):
        """Retain the native semantic structure and one shared source coordinate map."""
        self.node, self.coordinates = node, coordinates

    @property
    def start_byte(self):
        return self.coordinates.original(self.node.start_byte)

    @property
    def end_byte(self):
        return self.coordinates.original(self.node.end_byte)

    @property
    def start_point(self):
        return self.coordinates.point(self.start_byte)

    @property
    def end_point(self):
        return self.coordinates.point(self.end_byte)

    @property
    def text(self):
        return self.coordinates.source[self.start_byte:self.end_byte]

    def __getattr__(self, name):
        """Adapt field/child/parent traversal used by member capture, never leak a cursor."""
        if (name in {'walk', 'edit', 'range'} or 'descendant_for_' in name
                or '_byte' in name or '_point' in name):
            raise AttributeError('Unsupported mapped-node operation: ' + name)
        value = getattr(self.node, name)
        if callable(value):
            def invoke(*args, **kwargs):
                """Forward named-field/child access and map its returned nodes."""
                arguments = [arg.node if isinstance(arg, SourceNode) else arg for arg in args]
                return self.coordinates.wrap(value(*arguments, **kwargs))
            return invoke
        return self.coordinates.wrap(value)

    def __eq__(self, other):
        return isinstance(other, SourceNode) and self.node == other.node and self.coordinates is other.coordinates

    def __hash__(self):
        return hash((self.node.id, id(self.coordinates)))


def mapped_tree(tree, source, insertions):
    """Expose the root surface needed by member capture; native tree remains owned by it."""
    from types import SimpleNamespace
    coordinates = SourceCoordinates(source, insertions)
    return SimpleNamespace(root_node=coordinates.wrap(tree.root_node))
