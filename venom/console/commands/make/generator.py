"""Base for every make: command. Subclasses name a stub and a destination folder."""

from __future__ import annotations

import re
import runpy
from pathlib import Path

from venom.console import Command
from venom.support.inflection import plural, snake, studly  # noqa: F401  (the make: commands import them from here)
from venom.support.paths import DEFAULT_PATHS, PathsError, moduleFor, pathFor
from venom.support.project import NotAProject, basePath

STUBS = Path(__file__).resolve().parent.parent.parent / "stubs"


def stubPath(stub: str) -> Path:
    """The project's own stubs/<name> (venom stub:publish) wins over the framework's."""
    try:
        custom = basePath() / "stubs" / stub
    except NotAProject:
        return STUBS / stub
    return custom if custom.is_file() else STUBS / stub


def projectUsesAsync(root: Path) -> bool:
    """True once `venom install:async` has set the project up: config/async.py says enabled. It is
    read from the file, as the make: commands run without booting the application."""
    settings = root / "config" / "async.py"
    if not settings.is_file():
        return False
    try:
        values = runpy.run_path(str(settings)).get("config")
    except Exception:  # noqa: BLE001  (a broken config file means sync classes, as before)
        return False
    return isinstance(values, dict) and bool(values.get("enabled"))


def stubModules(root: Path) -> dict[str, str]:
    """{{ modelsModule }}, {{ controllersModule }} and the like for every stub: the dotted module of
    each kind, from [tool.venom.paths], so generated imports follow the app's own layout."""
    return {f"{kind}Module": moduleFor(kind, root=root) for kind in DEFAULT_PATHS}


class GeneratorCommand(Command):
    stub: str = ""
    type: str = "Class"
    # The kind of class, a key of [tool.venom.paths]: where the file goes. A generator written
    # before kinds existed may still name a fixed `folder` instead.
    kind: str = ""
    folder: tuple[str, ...] = ()
    suffix: str = ""
    # Re-export the new class from its package's __init__.py (models, controllers). Tests are not.
    exportClass: bool = True

    def root(this) -> Path:
        try:
            return basePath()
        except NotAProject as e:
            this.fail(str(e))
            raise

    def qualifyClass(this, name: str) -> str:
        """'Api/PostController' means the class PostController inside an Api subfolder, as in Laravel."""
        parts = [part for part in re.split(r"[/\\]", name.strip()) if part]
        if not parts:
            this.fail("A class name is required.")
        className = re.sub(r"\.py$", "", parts[-1])
        if this.suffix and not className.endswith(this.suffix):
            className += this.suffix
        for part in parts[:-1] + [className]:
            if not re.match(r"^[A-Za-z_]\w*$", part):
                this.fail(f"\"{part}\" is not a valid class or folder name.")
        this.subfolders = tuple(parts[:-1])
        return className

    def kindPath(this, kind: str, *parts: str) -> Path:
        """The folder of a kind of class in this project, from [tool.venom.paths]."""
        try:
            return pathFor(kind, *parts, root=this.root())
        except PathsError as problem:
            this.fail(str(problem))
            raise

    def kindModule(this, kind: str, *names: str) -> str:
        try:
            return moduleFor(kind, *names, root=this.root())
        except PathsError as problem:
            this.fail(str(problem))
            raise

    def writesAsync(this) -> bool:
        """Async classes once the project uses async (install:async), unless --sync asks otherwise."""
        return not this.option("sync") and projectUsesAsync(this.root())

    def asyncVersion(this, stub: str) -> str:
        """controller.api.stub becomes controller.api.async.stub when the class is written async."""
        return stub[: -len(".stub")] + ".async.stub" if this.writesAsync() else stub

    def relativePath(this, path: Path) -> str:
        return path.relative_to(this.root()).as_posix()

    def destination(this, className: str) -> Path:
        folder = this.kindPath(this.kind) if this.kind else this.root().joinpath(*this.folder)
        return folder.joinpath(*getattr(this, "subfolders", ())) / f"{className}.py"

    def render(this, stub: str, replacements: dict[str, str]) -> str:
        source = stubPath(stub).read_text(encoding="utf-8")
        try:
            modules = stubModules(this.root())
        except PathsError as problem:
            this.fail(str(problem))
            raise
        for key, value in {**modules, **replacements}.items():
            source = re.sub(r"\{\{\s*" + re.escape(key) + r"\s*\}\}", value, source)
        return source

    def writeClass(this, className: str, stub: str, replacements: dict[str, str]) -> Path | None:
        path = this.destination(className)
        if path.exists() and not this.option("force"):
            this.error(f"{this.type} already exists: {path.relative_to(this.root())}")
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        this._ensurePackage(path.parent)
        path.write_text(this.render(stub, {"class": className, **replacements}), encoding="utf-8", newline="\n")
        if this.exportClass:
            this._export(path.parent, className)
        this.info(f"{this.type} [{this.relativePath(path)}] created successfully.")
        return path

    def _ensurePackage(this, folder: Path) -> None:
        root = this.root()
        current = folder
        while current != root and root in current.parents:
            init = current / "__init__.py"
            if not init.exists():
                init.write_text("", encoding="utf-8")
            current = current.parent

    def _export(this, folder: Path, className: str) -> None:
        """Re-export the class from the package so `from app.Models import Post` works."""
        init = folder / "__init__.py"
        line = f"from .{className} import {className}\n"
        existing = init.read_text(encoding="utf-8") if init.exists() else ""
        if line not in existing:
            # The first import goes below the package's docstring, with a blank line between them
            if existing.strip() and "import " not in existing:
                existing = existing.rstrip("\n") + "\n\n"
            init.write_text(existing + line, encoding="utf-8")

