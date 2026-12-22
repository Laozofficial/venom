"""A function that always raises is typed NoReturn, so a guard that calls it narrows what follows.

Typed Any or None, a type checker thinks the code after it still runs and reports errors in correct code.
"""

import ast
from pathlib import Path

import venom

# These raise by default and are written over by an app or a driver, where they may well return, so they
# keep the type of what the override gives back. Methods that raise NotImplementedError are the same case.
OVERRIDABLE = {
    "Authenticate.unauthenticated",
    "FormRequest.failedAuthorization",
    "FormRequest.failedValidation",
    "DynamoDbStore.flush",
    "Disk.temporaryUrl",
    "Disk.path",
    "RawConnection.table",
}

# Calls that never come back, besides `raise`
NEVER_RETURNS = {"abort", "throw", "dd"}


def alwaysRaises(statements):
    """Whether every path through the statements ends in a raise."""
    for statement in statements:
        if isinstance(statement, ast.Raise):
            return True
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            called = statement.value.func
            if isinstance(called, ast.Name) and called.id in NEVER_RETURNS:
                return True
        if isinstance(statement, ast.If) and alwaysRaises(statement.body) and alwaysRaises(statement.orelse):
            return True
        if isinstance(statement, (ast.With, ast.AsyncWith)) and alwaysRaises(statement.body):
            return True
    return False


def ownNodes(function):
    """The nodes of a function, without those of the functions and classes inside it."""
    waiting = list(function.body)
    while waiting:
        node = waiting.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            waiting.extend(ast.iter_child_nodes(node))


def isAbstract(function):
    last = function.body[-1]
    raised = last.exc if isinstance(last, ast.Raise) else None
    raised = raised.func if isinstance(raised, ast.Call) else raised
    return isinstance(raised, ast.Name) and raised.id == "NotImplementedError"


def wronglyTyped(source):
    """The functions that never return but are typed as if they did, as Class.name:line."""
    found = []

    def visit(node, owner):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{owner}.{child.name}" if owner else child.name
                returns = any(isinstance(part, (ast.Return, ast.Yield, ast.YieldFrom)) for part in ownNodes(child))
                hint = ast.unparse(child.returns) if child.returns else None
                if (alwaysRaises(child.body) and not returns and hint != "NoReturn"
                        and not isAbstract(child) and name not in OVERRIDABLE and owner != "Pending"):
                    found.append(f"{name}:{child.lineno}")
                visit(child, "")
            else:
                visit(child, child.name if isinstance(child, ast.ClassDef) else owner)

    visit(ast.parse(source), "")
    return found


def test_every_function_that_never_returns_says_so():
    package = Path(venom.__file__).parent
    found = {}
    for path in sorted(package.rglob("*.py")):
        if wrong := wronglyTyped(path.read_text(encoding="utf-8")):
            found[path.relative_to(package).as_posix()] = wrong

    assert found == {}, "These always raise. Type them -> NoReturn, or add them to OVERRIDABLE if apps override them."


def test_the_check_catches_the_mistake():
    assert wronglyTyped("def stop() -> Any:\n    raise ValueError()") == ["stop:1"]
    assert wronglyTyped("def stop(kind) -> None:\n    if kind:\n        abort(404)\n    else:\n        throw(kind)") == ["stop:1"]
    assert wronglyTyped("def stop() -> NoReturn:\n    raise ValueError()") == []
    assert wronglyTyped("def maybe(kind) -> None:\n    if kind:\n        abort(404)") == []
