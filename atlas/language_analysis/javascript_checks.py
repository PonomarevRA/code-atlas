"""Conservative source-only checks for JavaScript and TypeScript callbacks."""

from ..member_declarations import callable_initializer


def _argument(node, index=0):
    """Select a positional argument without losing holes to spreads or comments."""
    arguments = node.child_by_field_name('arguments')
    if arguments is None or arguments.type != 'arguments':
        return None
    for i in range(min(arguments.named_child_count, 16)):
        child = arguments.named_child(i)
        if child.type == 'comment':
            continue
        if child.type == 'spread_element':
            return None
        if index == 0:
            return child
        index -= 1
    return None


def _async_callback(node):
    """Check the async keyword token, excluding ordinary parameters named async."""
    fn = callable_initializer(node)
    return (fn is not None and fn.type != 'generator_function'
            and fn.child_count > 0 and fn.child(0).type == 'async')


def _copies_prefix(callback, initial):
    """Recognize the full growing-array copy in reduce((acc, x) => [...acc, x], [])."""
    if initial is None or initial.type != 'array' or initial.named_child_count:
        return False
    if callback is None or callback.type != 'arrow_function':
        return False
    body = callback.child_by_field_name('body')
    params = callback.child_by_field_name('parameters')
    if not params or not body or body.type != 'array' or body.named_child_count < 2:
        return False
    first = params.named_child(0)
    if first and first.type == 'required_parameter':
        first = first.child_by_field_name('pattern')
    spread = body.named_child(0)
    if not first or first.type != 'identifier' or spread.type != 'spread_element':
        return False
    copied = spread.named_child(0)
    return copied is not None and copied.type == 'identifier' and copied.text == first.text


def callback_issue(node):
    """Suggest checks at call sites. A member name alone cannot establish its receiver type."""
    if node.type == 'new_expression':
        ctor = node.child_by_field_name('constructor')
        if ctor and ctor.type == 'identifier' and ctor.text == b'Promise' and _async_callback(_argument(node)):
            return ('javascript.async-promise-executor',
                    'The native Promise constructor ignores the async executor result. '
                    'Use an async function directly or forward errors to reject.')
        return None

    callee = node.child_by_field_name('function')
    if not callee or callee.type != 'member_expression':
        return None
    name = callee.child_by_field_name('property')
    if not name or name.type != 'property_identifier' or name.end_byte - name.start_byte > 12:
        return None
    method = name.text
    if method == b'reduce':
        if _copies_prefix(_argument(node), _argument(node, 1)):
            return ('javascript.reduce-array-copy',
                    'Array.reduce copies the growing prefix on every iteration here. '
                    'Consider appending to a fresh local array to avoid quadratic copying.')
        return None
    if method not in {b'forEach', b'filter', b'find', b'findIndex', b'every', b'some', b'map'}:
        return None
    if not _async_callback(_argument(node)):
        return None
    if method == b'forEach':
        return ('javascript.async-foreach',
                'Array.forEach ignores returned promises. Use for...of with await for ordered work '
                'or bounded concurrency for independent operations.')
    if method == b'map':
        parent = node.parent
        while parent and parent.type == 'parenthesized_expression':
            parent = parent.parent
        if parent and parent.type == 'await_expression':
            return ('javascript.await-map',
                    'Awaiting the array returned by Array.map does not wait for each promise. '
                    'Consider Promise.all for a bounded batch or await each item in a loop.')
        return None
    return ('javascript.async-array-predicate',
            'Synchronous array predicates treat a promise as truthy. '
            'Await the decisions before filtering or searching.')


def test_case(node, test_file, test_names):
    """Capture literal test names with a callback and a test path or explicit test import."""
    fn = node.child_by_field_name('function')
    mode = 'normal'
    if fn and fn.type == 'member_expression':
        modifier = fn.child_by_field_name('property')
        if not modifier or modifier.text not in {b'only', b'skip'}:
            return None
        mode = modifier.text.decode()
        fn = fn.child_by_field_name('object')
    if not fn or fn.type != 'identifier':
        return None
    if fn.text not in test_names and not (test_file and fn.text in {b'it', b'test'}):
        return None
    title = _argument(node)
    if not title or title.type != 'string' or not 2 < title.end_byte - title.start_byte <= 122:
        return None
    if not callable_initializer(_argument(node, 1)):
        return None
    name = title.text[1:-1].decode().strip()
    if not name or not name.isprintable() or '\\' in name or name.startswith('/'):
        return None
    return {'name': name, 'line': node.start_point.row + 1, 'mode': mode}
