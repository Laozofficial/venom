"""check:async: find the calls in async code that do I/O without `await`, before they run.

    venom check:async                     # app/ and routes/
    venom check:async app/Http tests      # the folders or files you name

Inside an `async def`, `User.find(1)` without await never runs the query; Venom raises MissingAwait
when the code gets there. This command reads the code instead, so the mistake shows up in CI or an
editor. It knows which calls do I/O (the ones Venom and VenomORM let you await) and lists every
one that is not awaited, with its file and line. It exits with 1 when it finds any.

Names that are also plain Python methods (`get`, `count`, `first`, `update`...) are only reported when
they are called on a class or facade (`Cache.get(...)`, `User.where(...).first()`), so `data.get("k")`
on a dict is left alone.

The same check runs in your editor as you type through flake8: see venom/lint/flake8.py.
"""

from __future__ import annotations

import ast
import importlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from venom.console.commands.auth import ProjectCommand

# The packages whose awaitable calls are looked for. VenomORM is optional.
_MODULES = [
    "venom.auth", "venom.auth.two_factor", "venom.broadcasting", "venom.cache", "venom.cache.limiter",
    "venom.database.raw", "venom.events", "venom.http.client", "venom.http.request", "venom.mail",
    "venom.notifications", "venom.queue", "venom.queue.batching", "venom.session", "venom.storage",
    "venom.validation", "venomorm",
]

# Method names that dicts, lists, strings or collections have as well: only reported on a class or a query
_AMBIGUOUS = {
    "get", "pop", "update", "append", "prepend", "insert", "copy", "count", "index", "clear", "keys", "values",
    "items", "set", "first", "has", "put", "add", "remove", "find", "sum", "min", "max", "avg", "pluck",
    "value", "each", "all", "json", "size", "read", "write", "exists", "missing", "check", "make", "raw",
    "push", "forget", "flush", "increment", "decrement", "move", "files", "select", "run", "is", "id", "user",
    "many", "event", "handle", "statement", "send", "reset", "validated", "safe",
}

# Ambiguous names that a chain of calls does not make I/O on its own (`context().set(...)`,
# `response.throw().json()`): only reported when called straight on a class or facade
_ONLY_ON_A_CLASS = {"set", "json", "raw", "validated", "safe"}

# Calls on a class that build something instead of doing I/O, though another class has the same name
_NOT_IO = {("DB", "raw")}

# Calls that take awaitables and await them for you
_AWAITERS = {"gather", "wait", "wait_for", "shield", "create_task", "ensure_future", "run", "runAsync", "as_completed"}


@dataclass
class MissingAwaitFinding:
    path: str
    line: int
    call: str
    # Where the call starts on its line, counted from 0, for editors and flake8
    column: int = 0

    def __str__(this) -> str:
        return f"{this.path}:{this.line}  {this.call}() is not awaited"


def awaitableNames() -> set[str]:
    """Every method and function name that Venom (and VenomORM, when it is installed) lets you await."""
    for module in _MODULES:
        try:
            importlib.import_module(module)
        except Exception:  # noqa: BLE001 - a missing optional package has nothing to look for
            continue
    names: set[str] = set()
    seen: set[int] = set()
    pending = list(object.__subclasses__())
    while pending:
        cls = pending.pop()
        if id(cls) in seen:
            continue
        seen.add(id(cls))
        try:
            pending.extend(cls.__subclasses__())
            members = vars(cls).items()
        except TypeError:
            continue
        for name, value in members:
            function = getattr(value, "__func__", value)
            if getattr(function, "__venomDual__", False):
                names.add(name)
    from venom.queue import dispatchSync
    from venom.events import event

    names.update(["dispatch", dispatchSync.__name__, event.__name__, "broadcast"])
    return names


def findMissingAwaits(source: str, path: str, names: set[str]) -> list[MissingAwaitFinding]:
    """The awaitable calls in source's `async def` functions that are not awaited."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError:
        return []
    return findMissingAwaitsInTree(tree, path, names)


def findMissingAwaitsInTree(tree: ast.AST, path: str, names: set[str]) -> list[MissingAwaitFinding]:
    """findMissingAwaits for code that is already parsed, as flake8 hands it to its plugins."""
    findings: list[MissingAwaitFinding] = []
    # `import json` makes json a module: json.loads(text).get("k") is a dict, not a query
    modules = {alias.asname or alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
               for alias in node.names}
    for function in ast.walk(tree):
        if isinstance(function, ast.AsyncFunctionDef):
            _Visitor(path, names, findings, modules).visitBody(function.body)
    findings.sort(key=lambda finding: finding.line)
    return findings


class _Visitor(ast.NodeVisitor):
    """Walks one async function body. Nested sync functions, lambdas and `with syncCode():` blocks are
    sync code, where a plain call is right; nested async functions are checked on their own."""

    def __init__(this, path: str, names: set[str], findings: list[MissingAwaitFinding], modules: set[str]) -> None:
        this.path = path
        this.names = names
        this.findings = findings
        this.modules = modules

    def visitBody(this, body: Iterable[ast.stmt]) -> None:
        for statement in body:
            this.visit(statement)

    def visit_FunctionDef(this, node: ast.FunctionDef) -> None:
        return

    def visit_AsyncFunctionDef(this, node: ast.AsyncFunctionDef) -> None:
        return

    def visit_Lambda(this, node: ast.Lambda) -> None:
        return

    def visit_ClassDef(this, node: ast.ClassDef) -> None:
        return

    def visit_With(this, node: ast.With) -> None:
        if any(_calledName(item.context_expr) == "syncCode" for item in node.items):
            return
        this.generic_visit(node)

    def visit_Await(this, node: ast.Await) -> None:
        # The awaited call is fine; what is inside its arguments still has to be awaited itself
        if isinstance(node.value, ast.Call):
            this._visitInside(node.value)
        else:
            this.visit(node.value)

    def visit_AsyncFor(this, node: ast.AsyncFor) -> None:
        if isinstance(node.iter, ast.Call):
            this._visitInside(node.iter)
        else:
            this.visit(node.iter)
        this.visit(node.target)
        this.visitBody(node.body)
        this.visitBody(node.orelse)

    def visit_comprehension(this, node: ast.comprehension) -> None:
        # [post async for post in User.cursor()] iterates it asynchronously
        if node.is_async and isinstance(node.iter, ast.Call):
            this._visitInside(node.iter)
        else:
            this.visit(node.iter)
        this.visit(node.target)
        for condition in node.ifs:
            this.visit(condition)

    def visit_AsyncWith(this, node: ast.AsyncWith) -> None:
        for item in node.items:
            if isinstance(item.context_expr, ast.Call):
                this._visitInside(item.context_expr)
            else:
                this.visit(item.context_expr)
        this.visitBody(node.body)

    def visit_Call(this, node: ast.Call) -> None:
        if _calledName(node) not in _AWAITERS:
            # Http.get(url).throw().json(): the plain json() is fine, the get() before it is not
            missing = node if this._isAwaitableCall(node) else this._awaitableInChain(node)
            if missing is not None:
                this.findings.append(MissingAwaitFinding(
                    this.path, missing.lineno, _described(missing), missing.col_offset))
        this._visitInside(node)

    def _awaitableInChain(this, node: ast.Call) -> ast.Call | None:
        receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
        while isinstance(receiver, (ast.Call, ast.Attribute)):
            if isinstance(receiver, ast.Call):
                if this._isAwaitableCall(receiver):
                    return receiver
                receiver = receiver.func
            else:
                receiver = receiver.value
        return None

    def _visitInside(this, node: ast.Call) -> None:
        """The receiver chain and the arguments of a call, but not the call itself."""
        if _calledName(node) in _AWAITERS:
            # asyncio.gather(User.find(1), Post.count()) awaits them all
            for argument in node.args:
                if isinstance(argument, ast.Call):
                    this._visitInside(argument)
                else:
                    this.visit(argument)
            this.visit(node.func)
            return
        func = node.func
        if isinstance(func, ast.Attribute):
            this._visitChain(func.value)
        for argument in node.args:
            this.visit(argument)
        for keyword in node.keywords:
            this.visit(keyword.value)

    def _visitChain(this, node: ast.expr) -> None:
        # User.where(...).get(): only the last call does I/O; the builder calls before it do not
        while isinstance(node, (ast.Call, ast.Attribute)):
            if isinstance(node, ast.Call):
                for argument in node.args:
                    this.visit(argument)
                for keyword in node.keywords:
                    this.visit(keyword.value)
                node = node.func
            else:
                node = node.value
        this.visit(node)

    def _isAwaitableCall(this, node: ast.Call) -> bool:
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in {"dispatchSync", "event", "broadcast"}
        if not isinstance(func, ast.Attribute) or func.attr not in this.names:
            return False
        if func.attr not in _AMBIGUOUS:
            return True
        if (_rootName(func.value), func.attr) in _NOT_IO:
            return False
        if func.attr in _ONLY_ON_A_CLASS:
            # Storage.json(path), Cache.set(...): straight on the class or facade
            return (isinstance(func.value, ast.Name) and func.value.id[:1].isupper()
                    and func.value.id not in this.modules)
        return _onAClassOrQuery(func.value, this.modules)


def _rootName(receiver: ast.expr) -> str | None:
    root = receiver
    while isinstance(root, (ast.Call, ast.Attribute, ast.Subscript)):
        root = root.func if isinstance(root, ast.Call) else root.value
    return root.id if isinstance(root, ast.Name) else None


def _onAClassOrQuery(receiver: ast.expr, modules: set[str]) -> bool:
    """True for `Cache`, `User.where(...)`, `DB.table("users")`, `this.posts()`: a class or facade, or a
    chain of calls (a query or a relationship). False for a plain name such as a dict."""
    root = receiver
    sawCall = False
    while isinstance(root, (ast.Call, ast.Attribute, ast.Subscript)):
        if isinstance(root, ast.Call):
            sawCall = True
            root = root.func
        elif isinstance(root, ast.Attribute):
            root = root.value
        else:
            root = root.value
    if isinstance(root, ast.Name) and root.id in modules:
        return False
    if isinstance(root, ast.Name) and root.id[:1].isupper():
        return True
    return sawCall


def _calledName(node: ast.expr) -> str | None:
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _described(node: ast.Call) -> str:
    """`User.find`, `Cache.put`, `request.validate`: the call as the code reads, without its arguments."""
    parts: list[str] = []
    current: ast.expr = node.func
    while isinstance(current, (ast.Attribute, ast.Call)):
        if isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        else:
            parts.append("(...)")
            current = current.func
    if isinstance(current, ast.Name):
        parts.append(current.id)
    text = ".".join(reversed(parts)).replace(".(...)", "(...)")
    return text


def checkPaths(paths: Iterable[Path], root: Path, names: set[str] | None = None) -> list[MissingAwaitFinding]:
    known = awaitableNames() if names is None else names
    findings: list[MissingAwaitFinding] = []
    for target in paths:
        files = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for file in files:
            if any(part in {"__pycache__", ".venv", "venv", "node_modules"} for part in file.parts):
                continue
            try:
                relative = str(file.relative_to(root))
            except ValueError:
                relative = str(file)
            findings.extend(findMissingAwaits(file.read_text(encoding="utf-8"), relative.replace("\\", "/"), known))
    return findings


class CheckAsyncCommand(ProjectCommand):
    signature = (
        "check:async"
        " {paths?* : Folders or files to read (app and routes when none are given)}"
    )
    description = "List the calls in async code that do I/O without await"

    def handle(this) -> int:
        root = this.root()
        given = this.argument("paths") or []
        targets = [root / path for path in given] if given else [root / "app", root / "routes"]
        missing = [target for target in targets if not target.exists()]
        for target in missing:
            if given:
                this.error(f"{target} does not exist.")
        if missing and given:
            return 1
        findings = checkPaths([target for target in targets if target.exists()], root)
        if not findings:
            this.info("Every call that does I/O in async code is awaited.")
            return 0
        for finding in findings:
            this.line(str(finding))
        this.newLine()
        count = len(findings)
        this.error(f"{count} call{'s' if count != 1 else ''} in async code {'are' if count != 1 else 'is'} not awaited. "
                   "Add `await` in front of each, or move the code to a sync function.")
        return 1
