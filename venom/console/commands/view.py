"""view:clear and view:cache, as Artisan has them."""

from __future__ import annotations

from venom.console import Command
from venom.support.project import bootApplication
from venom.view import VIEWS_CACHED_MARKER


class ViewClearCommand(Command):
    signature = "view:clear"
    description = "Clear all compiled view files"

    def handle(this) -> int:
        application = bootApplication()
        cache = application.storagePath("framework", "views")
        removed = 0
        if cache.is_dir():
            for file in cache.glob("*.py"):
                file.unlink()
                removed += 1
            (cache / VIEWS_CACHED_MARKER).unlink(missing_ok=True)
        from venom.view import Fang

        Fang.flushCache()
        Fang.watchFiles = True
        this.info(f"Compiled views cleared successfully. ({removed} files removed)")
        return 0


class ViewCacheCommand(Command):
    signature = "view:cache"
    description = "Compile all of the application's Fang templates"

    def handle(this) -> int:
        application = bootApplication()
        from venom.view import Fang

        cache = application.storagePath("framework", "views")
        cache.mkdir(parents=True, exist_ok=True)
        Fang.cachePath = cache
        compiled = 0
        for base in Fang.paths:
            for file in sorted(base.rglob("*.fang.html")):
                name = file.relative_to(base).as_posix()[: -len(".fang.html")].replace("/", ".")
                Fang.compiled(name)
                compiled += 1
        # While this marker is there, templates are read once per process and not checked again
        (cache / VIEWS_CACHED_MARKER).write_text("Written by venom view:cache. Remove with venom view:clear." + chr(10), encoding="utf-8")
        this.info(f"Fang templates cached successfully. ({compiled} views)")
        return 0
