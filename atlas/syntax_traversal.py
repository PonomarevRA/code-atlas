"""Low-memory Tree-sitter traversal for source inventories."""


def walk_named(root):
    """
    Traverse a syntax subtree without keeping child lists alive on its parent nodes.

    Args:
        root: Tree-sitter node at which to start and stop the cursor.
    Yields:
        The root followed by named descendants in pre-order, as with named_children.
    """
    cursor = root.walk()
    yield root
    if not cursor.goto_first_child():
        return
    while True:
        node = cursor.node
        if node.is_named:
            yield node
            if cursor.goto_first_child():
                continue
        # Unnamed punctuation and its subtree do not contribute to the AST budget.
        while not cursor.goto_next_sibling():
            if not cursor.goto_parent():
                return
