"""What a query or a view reads of what needs people, told from the app's code alone."""

import ast
from collections.abc import Mapping

from cliquet.context import SHOWN

_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def top_definitions(source: str) -> dict[str, list[ast.stmt]]:
    """The functions and classes the app's module defines at its top level, by name: those
    the same name defines again too."""
    definitions: dict[str, list[ast.stmt]] = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            definitions.setdefault(node.name, []).append(node)
    return definitions


def shown_reads(name: str, definitions: Mapping[str, list[ast.stmt]]) -> list[str]:
    """What the query or the view `name` reads of `SHOWN`, sorted: any attribute of that name,
    or `getattr` with that name written out, in its code or in that of the module's functions
    and classes it names, followed through those they name. Its context is its first
    parameter, and in a function of the module it is handed to, the parameter that receives
    it. Counting too much only builds more, so it is all of them when its code isn't found, or
    when the context goes anywhere else, such as into a screen, a class or a lambda."""
    first = [_parameters(one)[0] for one in definitions.get(name, []) if _parameters(one)]
    if not first:
        return list(SHOWN)
    found: set[str] = set()
    todo: list[tuple[str, frozenset[str]]] = [(name, frozenset(first))]
    done: set[tuple[str, frozenset[str]]] = set()
    while todo:
        item = todo.pop()
        if item in done:
            continue
        done.add(item)
        for definition in definitions[item[0]]:
            for node in ast.walk(definition):
                attribute = _read_attribute(node)
                if attribute in SHOWN:
                    found.add(attribute)
                elif isinstance(node, ast.Name) and node.id in definitions:
                    todo.append((node.id, frozenset()))
            handed = _handed(definition, item[1], definitions)
            if handed is None:
                return list(SHOWN)
            todo += handed
    return sorted(found)


def _parameters(node: ast.AST) -> list[str]:
    """The names of a function's parameters that may be given by position, or none for what
    isn't a function."""
    if not isinstance(node, _FUNCTION):
        return []
    return [one.arg for one in [*node.args.posonlyargs, *node.args.args]]


def _read_attribute(node: ast.AST) -> str | None:
    """The attribute `node` reads by name: `x.name`, or `getattr(x, "name")`."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ):
        return node.args[1].value
    return None


def _handed(
    definition: ast.stmt, contexts: frozenset[str], definitions: Mapping[str, list[ast.stmt]]
) -> list[tuple[str, frozenset[str]]] | None:
    """The module's functions a definition hands its `contexts` to, each with the names of the
    parameters that receive them, or None when a context goes where the scan can't follow it:
    anywhere but an attribute read by name, or a function of the module."""
    if not contexts:
        return []
    followed: set[int] = set()
    handed: list[tuple[str, frozenset[str]]] = []
    for node in ast.walk(definition):
        if isinstance(node, ast.Attribute):
            followed.add(id(node.value))
        elif isinstance(node, ast.Call) and _read_attribute(node) is not None:
            followed.add(id(node.args[0]))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            receivers = _receivers(node, contexts, definitions.get(node.func.id, []))
            if receivers is None:
                continue
            followed.update(id(one) for one in [*node.args, *(k.value for k in node.keywords)])
            if receivers:
                handed.append((node.func.id, receivers))
    lost = [
        node
        for node in ast.walk(definition)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and node.id in contexts
        and id(node) not in followed
    ]
    return None if lost else handed


def _receivers(
    call: ast.Call, contexts: frozenset[str], functions: list[ast.stmt]
) -> frozenset[str] | None:
    """The parameters of the module's functions `functions` that receive one of the `contexts`
    in `call`, or None when it can't be told, such as for a class, a starred argument or one
    caught by `*args` or `**kwargs`."""
    if not functions or not all(isinstance(one, _FUNCTION) for one in functions):
        return None
    receivers: set[str] = set()
    for function in functions:
        assert isinstance(function, _FUNCTION)
        positional = _parameters(function)
        by_name = {one.arg for one in function.args.kwonlyargs} | set(positional)
        for index, argument in enumerate(call.args):
            if isinstance(argument, ast.Starred):
                return None
            if isinstance(argument, ast.Name) and argument.id in contexts:
                if index >= len(positional):
                    return None
                receivers.add(positional[index])
        for given in call.keywords:
            if given.arg is None:
                return None
            if isinstance(given.value, ast.Name) and given.value.id in contexts:
                if given.arg not in by_name:
                    return None
                receivers.add(given.arg)
    return frozenset(receivers)
