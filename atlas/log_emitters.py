"""Shared syntax rules for diagnostic candidates. A name alone never proves execution."""

import ast

EMITTERS = frozenset({'event', 'emit', 'log', 'debug', 'info', 'warning', 'warn', 'error', 'exception',
                      'critical', 'trace', 'stage', 'logerror', 'logwarning', 'loginformation', 'fatal'})


def message_arguments(call, emitter):
    """Identify message positions without treating every string in metadata as an event."""
    if emitter not in EMITTERS:
        return
    if call.args:
        yield call.args[0]
    if emitter in ('stage', 'log') and len(call.args) > 1:
        yield call.args[1]
    for item in call.keywords:
        if item.arg in ('message', 'event', 'name', 'msg'):
            yield item.value


def python_log_sites(declaration, limit=32):
    """Collect bounded lexical sites inside a checked Python AST, independent of flow support.

    The caller has already bounded the entire file to 20,000 nodes. Skip nested
    declarations. Store coordinates only, never log arguments or runtime claims.
    """
    pending = list(reversed(declaration.body))
    sites = []
    while pending:
        item = pending.pop()
        if isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(item, ast.Call):
            name = item.func.id if isinstance(item.func, ast.Name) else getattr(item.func, 'attr', '')
            emitter = name.lower()
            if emitter in EMITTERS:
                # An event name and its message may occupy different lines of one call.
                lines = set()
                for arg in message_arguments(item, emitter):
                    if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str) or arg.lineno in lines:
                        continue
                    if len(sites) >= limit:
                        return sites, True
                    lines.add(arg.lineno)
                    sites.append(dict(callee=name, line=item.lineno, messageLine=arg.lineno))
        pending.extend(reversed(list(ast.iter_child_nodes(item))))
    return sites, False
