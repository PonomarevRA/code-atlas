"""Bounded Python declaration parameters; defaults are text, never evaluated values."""

MAX_PARAMETERS = 40
MAX_TEXT = 400


def parameter_facts(source, declaration):
    """Retain positional/keyword roles and default syntax without inferring usage or binding."""
    facts = {'kind': 'lexical-source', 'status': 'declaration-only', 'parameters': [],
             'conditions': [], 'conditionsStatus': 'unavailable', 'truncated': False,
             'limits': {'maxParameters': MAX_PARAMETERS, 'maxExpressionChars': MAX_TEXT},
             'warning': 'Python declaration roles/default expressions only. Parameter usage in conditions, '
                        'runtime values/types and argument binding are not analyzed.'}
    arguments = getattr(declaration, 'args', None)
    if arguments is None:
        facts['status'] = 'unavailable'
        return facts
    positional = [*arguments.posonlyargs, *arguments.args]
    defaults = [None] * (len(positional) - len(arguments.defaults)) + list(arguments.defaults)
    ordered = []
    for index, (argument, default) in enumerate(zip(positional, defaults)):
        kind = 'positional-only' if index < len(arguments.posonlyargs) else 'positional-or-keyword'
        ordered.append((argument, default, kind))
    if arguments.vararg:
        ordered.append((arguments.vararg, None, 'variadic-positional'))
    for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults):
        ordered.append((argument, default, 'keyword-only'))
    if arguments.kwarg:
        ordered.append((arguments.kwarg, None, 'variadic-keyword'))
    facts['truncated'] = len(ordered) > MAX_PARAMETERS
    for argument, default, kind in ordered[:MAX_PARAMETERS]:
        annotation = source.fragment(argument.annotation, limit=MAX_TEXT + 1)
        default_text = source.fragment(default, limit=MAX_TEXT + 1) if default is not None else None
        shortened = len(annotation) > MAX_TEXT or len(default_text or '') > MAX_TEXT or len(argument.arg) > 200
        facts['truncated'] |= shortened
        modifier = None
        if kind == 'variadic-positional':
            modifier = '*'
        elif kind == 'variadic-keyword':
            modifier = '**'
        facts['parameters'].append({
            'name': argument.arg[:200], 'type': annotation[:MAX_TEXT], 'line': argument.lineno,
            'parameterKind': kind, 'required': default is None and not kind.startswith('variadic-'),
            'modifier': modifier,
            'defaultValue': default_text[:MAX_TEXT] if default_text is not None else None,
            'truncated': shortened})
    return facts
