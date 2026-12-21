"""The missing-await check as a flake8 plugin, so an editor underlines the mistake as you type.

Installing Venom registers it with flake8; there is nothing to configure:

    pip install flake8
    flake8 app routes

    app/Http/Controllers/UserController.py:12:16: VEN001 User.find() is not awaited

Editors that run flake8 (the VS Code Flake8 extension, PyCharm, Neovim) show it inline. When your
flake8 configuration chooses its codes with `select`, add `extend-select = VEN`.

It is the same check as `venom check:async`: inside an `async def`, a call that does I/O through
Venom or VenomORM must be awaited.
"""

from __future__ import annotations

import ast
from typing import Iterator

from venom import __version__
from venom.console.commands.check_async import awaitableNames, findMissingAwaitsInTree

CODE = "VEN001"


class MissingAwaitChecker:
    name = "venom"
    version = __version__

    # Finding the awaitable names imports Venom's packages, so it is done once per flake8 process,
    # not once per file
    _names: set[str] | None = None

    # flake8 reads these parameter names to decide what to pass in, and skips only one named `self`,
    # so this class says self where the rest of Venom says this
    def __init__(self, tree: ast.AST, filename: str = "stdin") -> None:
        self.tree = tree
        self.filename = filename

    @classmethod
    def names(cls) -> set[str]:
        if cls._names is None:
            cls._names = awaitableNames()
        return cls._names

    def run(self) -> Iterator[tuple[int, int, str, type]]:
        for finding in findMissingAwaitsInTree(self.tree, self.filename, self.names()):
            message = f"{CODE} {finding.call}() is not awaited"
            yield finding.line, finding.column, message, type(self)
