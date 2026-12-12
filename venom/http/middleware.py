"""Middleware, Laravel's way.

    class EnsureTokenIsValid(Middleware):
        def handle(this, request: ctx.Request, next):
            if request.input('token') != 'my-secret-token':
                return redirect('/home')
            return next(request)

Middleware is registered in bootstrap/app.py (Laravel 11's shape) or a service provider:

    app.middleware.alias('subscribed', EnsureUserIsSubscribed)
    app.middleware.append(LogRequests)                 # global
    app.middleware.appendToGroup('web', TrackVisits)

Routes name middleware by alias: `Route.get(...).middleware('auth', 'can:update,post')`. A
middleware's `handle` may take the request only, or the request and its parameters; the
part after the colon is split on commas and passed as extra positional strings.

An async middleware is `async def handle(this, request, next)` and awaits the rest of the chain:
`return await next(request)`. Sync and async middleware mix freely in one chain.

A middleware with a terminate(request, response) method has it called after the response has
been sent, for work the visitor should not wait for. The priority list keeps framework middleware
in a stable order (cookies, then the session, then auth...) wherever a route names them.
"""

from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable

from venom.support.asynchronous import isAsync, runSync


class Middleware:
    """Extend this and write handle(this, request, next). Add terminate(this, request, response)
    to run code after the response has gone out."""

    def handle(this, request: Any, next: Callable[[Any], Any], *parameters: str) -> Any:
        return next(request)


class PriorityList(list):
    """The middleware priority list. Call it to replace the order: app.middleware.priority([...])."""

    def __call__(this, middleware: list[Any]) -> "PriorityList":
        this[:] = list(middleware)
        return this


class MiddlewareRegistry:
    def __init__(this) -> None:
        this.globalMiddleware: list[Any] = []
        this.groups: dict[str, list[Any]] = {"web": [], "api": []}
        this.aliases: dict[str, Any] = {}
        this.priority: PriorityList = PriorityList()
        # Middleware that wraps the whole application before routing (CORS, maintenance mode):
        # it sees every request, even one no route matches.
        this.httpMiddleware: list[Any] = []
        this.httpMiddlewareOptions: dict[Any, dict[str, Any]] = {}
        # Names and paths given to encryptCookies(), validateCsrfTokens() and validateSignatures()
        this.exclusions: dict[str, list[str]] = {}

    # Global ---------------------------------------------------------------------------------------

    def append(this, *middleware: Any) -> "MiddlewareRegistry":
        this.globalMiddleware.extend(middleware)
        return this

    def prepend(this, *middleware: Any) -> "MiddlewareRegistry":
        this.globalMiddleware[:0] = list(middleware)
        return this

    def remove(this, *middleware: Any) -> "MiddlewareRegistry":
        this.globalMiddleware = [item for item in this.globalMiddleware if item not in middleware]
        this.httpMiddleware = [item for item in this.httpMiddleware
                               if item not in middleware and not any(isinstance(item, type) and isinstance(removed, type)
                                                                     and issubclass(item, removed) for removed in middleware)]
        for group in this.groups.values():
            group[:] = [item for item in group if item not in middleware]
        return this

    use = append

    # Groups ----------------------------------------------------------------------------------------

    def group(this, name: str, middleware: list[Any]) -> "MiddlewareRegistry":
        this.groups[name] = list(middleware)
        return this

    def appendToGroup(this, name: str, *middleware: Any) -> "MiddlewareRegistry":
        this.groups.setdefault(name, []).extend(middleware)
        return this

    def prependToGroup(this, name: str, *middleware: Any) -> "MiddlewareRegistry":
        this.groups.setdefault(name, [])[:0] = list(middleware)
        return this

    def removeFromGroup(this, name: str, *middleware: Any) -> "MiddlewareRegistry":
        this.groups[name] = [item for item in this.groups.get(name, []) if item not in middleware]
        return this

    def web(this, append: list[Any] | None = None, prepend: list[Any] | None = None, remove: list[Any] | None = None) -> "MiddlewareRegistry":
        return this._adjust("web", append, prepend, remove)

    def api(this, append: list[Any] | None = None, prepend: list[Any] | None = None, remove: list[Any] | None = None) -> "MiddlewareRegistry":
        return this._adjust("api", append, prepend, remove)

    def _adjust(this, name: str, append, prepend, remove) -> "MiddlewareRegistry":
        if prepend:
            this.prependToGroup(name, *prepend)
        if append:
            this.appendToGroup(name, *append)
        if remove:
            this.removeFromGroup(name, *remove)
        return this

    # Laravel 11's shortcuts ---------------------------------------------------------------------------

    def encryptCookies(this, exclude: list[str] | None = None, **options: Any) -> "MiddlewareRegistry":
        """Cookies that stay plain text: encryptCookies(exclude=['theme'])."""
        this.exclusions.setdefault("encryptCookies", []).extend(exclude or options.get("except") or [])
        return this

    def validateCsrfTokens(this, exclude: list[str] | None = None, **options: Any) -> "MiddlewareRegistry":
        """URIs that skip the CSRF check: validateCsrfTokens(exclude=['stripe/*'])."""
        this.exclusions.setdefault("validateCsrfTokens", []).extend(exclude or options.get("except") or [])
        return this

    def validateSignatures(this, exclude: list[str] | None = None, **options: Any) -> "MiddlewareRegistry":
        """Query parameters the `signed` middleware ignores, such as tracking tags."""
        this.exclusions.setdefault("validateSignatures", []).extend(exclude or options.get("except") or [])
        return this

    def preventRequestsDuringMaintenance(this, exclude: list[str] | None = None, **options: Any) -> "MiddlewareRegistry":
        """Paths that keep working while the application is down: (exclude=['webhooks/*'])."""
        from venom.foundation.maintenance import PreventRequestsDuringMaintenance

        settings = this.httpMiddlewareOptions.setdefault(PreventRequestsDuringMaintenance, {})
        settings["exclude"] = list(dict.fromkeys([*settings.get("exclude", []), *(exclude or options.get("except") or [])]))
        return this

    def prependToPriorityList(this, before: Any, prepend: Any) -> "MiddlewareRegistry":
        """Put `prepend` in the priority list just before `before`."""
        if prepend in this.priority:
            this.priority.remove(prepend)
        index = this.priority.index(before) if before in this.priority else 0
        this.priority.insert(index, prepend)
        return this

    def appendToPriorityList(this, after: Any, append: Any) -> "MiddlewareRegistry":
        if append in this.priority:
            this.priority.remove(append)
        index = this.priority.index(after) + 1 if after in this.priority else len(this.priority)
        this.priority.insert(index, append)
        return this

    def configure(this, settings: dict[str, Any] | None) -> "MiddlewareRegistry":
        """config/middleware.py: {'groups': {...}, 'aliases': {...}, 'append': [...], 'priority': [...]}.
        Entries are classes, alias names, or dotted class paths ('app.Http.Middleware.Track')."""
        if not isinstance(settings, dict):
            return this
        for name, members in (settings.get("groups") or {}).items():
            this.group(name, [_importIfDotted(member, this) for member in members])
        for name, middleware in (settings.get("aliases") or {}).items():
            this.alias(name, _importIfDotted(middleware, this))
        for middleware in settings.get("append") or []:
            this.append(_importIfDotted(middleware, this))
        for middleware in settings.get("prepend") or []:
            this.prepend(_importIfDotted(middleware, this))
        if settings.get("priority"):
            this.priority([_importIfDotted(member, this) for member in settings["priority"]])
        return this

    def sortByPriority(this, resolved: list[tuple[Any, list[str]]]) -> list[tuple[Any, list[str]]]:
        """Middleware in the priority list keep its relative order; everything else stays where it was."""
        if not this.priority:
            return resolved

        def rank(item: Any) -> int | None:
            for index, prioritised in enumerate(this.priority):
                if item is prioritised or (isinstance(item, type) and isinstance(prioritised, type) and issubclass(item, prioritised)):
                    return index
            return None

        slots = [index for index, (item, _parameters) in enumerate(resolved) if rank(item) is not None]
        ordered = sorted((resolved[index] for index in slots), key=lambda entry: rank(entry[0]))
        result = list(resolved)
        for slot, entry in zip(slots, ordered):
            result[slot] = entry
        return result

    # Aliases ----------------------------------------------------------------------------------------

    def alias(this, name: str | dict[str, Any], middleware: Any = None) -> "MiddlewareRegistry":
        if isinstance(name, dict):
            this.aliases.update(name)
        else:
            this.aliases[name] = middleware
        return this

    # Resolving ---------------------------------------------------------------------------------------

    def resolve(this, names: list[Any]) -> list[tuple[Any, list[str]]]:
        """Turn route middleware names into (class, parameters), expanding groups and aliases.
        Each middleware runs once even when it is named twice."""
        resolved: list[tuple[Any, list[str]]] = []
        seen: set[Any] = set()

        def add(item: Any, parameters: list[str]) -> None:
            key = (item, tuple(parameters))
            if key in seen:
                return
            seen.add(key)
            resolved.append((item, parameters))

        def expand(item: Any) -> None:
            if isinstance(item, str):
                name, _colon, rawParameters = item.partition(":")
                parameters = [part for part in rawParameters.split(",")] if rawParameters else []
                if name in this.groups:
                    for member in this.groups[name]:
                        expand(member)
                    return
                if name in this.aliases:
                    add(this.aliases[name], parameters)
                    return
                if "." in name:
                    add(_importClass(name), parameters)
                    return
                raise LookupError(
                    f"Middleware [{name}] is not registered. Add `app.middleware.alias('{name}', YourMiddleware)` "
                    f"in bootstrap/app.py or a service provider.")
            add(item, [])

        for item in names:
            expand(item)
        return this.sortByPriority(resolved)


class Pipeline:
    """Send a request through middleware and into a destination.

    A chain with an `async def` action or middleware runs with runAsync() on the event loop: async
    steps are awaited there, sync middleware runs on a worker thread as before, and its next()
    brings the rest of the chain back to the loop. A chain with nothing async runs with run(),
    entirely on a worker thread, exactly as it always has."""

    def __init__(this, middleware: list[tuple[Any, list[str]]], destination: Callable[[Any], Any],
                 asyncDestination: Callable[[Any], Awaitable[Any]] | None = None,
                 watch: Callable[[Awaitable[Any]], Awaitable[Any]] | None = None) -> None:
        this.middleware = middleware
        this.destination = destination
        this.asyncDestination = asyncDestination
        this.watch = watch
        this._isAsync: bool | None = None

    @property
    def isAsync(this) -> bool:
        """True when the action or any middleware in the chain is `async def`."""
        if this._isAsync is None:
            this._isAsync = this.asyncDestination is not None or any(
                _handlesAsync(item) for item, _parameters in this.middleware)
        return this._isAsync

    async def runAsync(this, request: Any, terminable: list[Any] | None = None) -> Any:
        return await this._watched(this._asyncStep(0, terminable), request)

    def _watched(this, step: Callable[[Any], Awaitable[Any]], request: Any) -> Awaitable[Any]:
        return step(request) if this.watch is None else this.watch(step(request))

    def _asyncStep(this, index: int, terminable: list[Any] | None = None) -> Callable[[Any], Awaitable[Any]]:
        if index >= len(this.middleware):
            if this.asyncDestination is not None:
                return this.asyncDestination
            destination = this.destination

            async def runDestination(request: Any) -> Any:
                return await runSync(destination, request)

            return runDestination
        middlewareClass, parameters = this.middleware[index]
        nextStep = this._asyncStep(index + 1, terminable)

        async def runMiddleware(request: Any) -> Any:
            instance = middlewareClass() if isinstance(middlewareClass, type) else middlewareClass
            if terminable is not None and callable(getattr(instance, "terminate", None)):
                terminable.append(instance)
            handler = _asyncHandle(instance) or getattr(instance, "handle", instance)
            extra = list(parameters) if parameters and _acceptsParameters(handler) else []
            if isAsync(handler):
                result = await handler(request, nextStep, *extra)
                while inspect.isawaitable(result):  # `return next(request)` without the await
                    result = await result
                return result

            # A sync middleware runs on a worker thread. Its next() waits there while the rest of
            # the chain runs back on the event loop.
            async def watchedNext(nextRequest: Any) -> Any:
                return await this._watched(nextStep, nextRequest)

            def syncNext(nextRequest: Any) -> Any:
                from anyio.from_thread import run as runOnLoop

                return runOnLoop(watchedNext, nextRequest)

            return await runSync(handler, request, syncNext, *extra)

        return runMiddleware

    def run(this, request: Any, terminable: list[Any] | None = None) -> Any:
        """terminable collects the instances that have terminate(), for after the response is sent."""
        return this._step(0, terminable)(request)

    def _step(this, index: int, terminable: list[Any] | None = None) -> Callable[[Any], Any]:
        if index >= len(this.middleware):
            return this.destination
        middlewareClass, parameters = this.middleware[index]
        nextStep = this._step(index + 1, terminable)

        def runMiddleware(request: Any) -> Any:
            instance = middlewareClass() if isinstance(middlewareClass, type) else middlewareClass
            if terminable is not None and callable(getattr(instance, "terminate", None)):
                terminable.append(instance)
            handler = getattr(instance, "handle", instance)
            if parameters and _acceptsParameters(handler):
                return handler(request, nextStep, *parameters)
            return handler(request, nextStep)

        return runMiddleware


def _handlesAsync(middleware: Any) -> bool:
    """An `async def handle` (or an async callable used as middleware) makes the chain async.
    A handleAsync() alone does not: it is only preferred once the chain is async anyway."""
    return isAsync(getattr(middleware, "handle", middleware))


def _asyncHandle(instance: Any) -> Callable[..., Any] | None:
    """handleAsync(request, next), which framework middleware offers for async chains."""
    method = getattr(instance, "handleAsync", None)
    return method if method is not None and isAsync(method) else None


def _acceptsParameters(handler: Callable) -> bool:
    try:
        parameters = list(inspect.signature(handler).parameters.values())
    except (TypeError, ValueError):
        return True
    named = [parameter for parameter in parameters if parameter.name != "this"]
    return len(named) > 2 or any(parameter.kind is inspect.Parameter.VAR_POSITIONAL for parameter in named)


def _importClass(dotted: str) -> Any:
    """'app.Http.Middleware.TrackVisits' as the class TrackVisits in that module (or its package)."""
    import importlib

    moduleName, _dot, className = dotted.rpartition(".")
    try:
        module = importlib.import_module(dotted)
        found = getattr(module, className, None)
        if found is not None:
            return found
    except ModuleNotFoundError:
        pass
    module = importlib.import_module(moduleName)
    found = getattr(module, className, None)
    if found is None:
        raise LookupError(f"Middleware [{dotted}] was not found: no class {className} in {moduleName}.")
    return found


def _importIfDotted(entry: Any, registry: MiddlewareRegistry) -> Any:
    if isinstance(entry, str) and "." in entry and entry.split(":", 1)[0] not in registry.aliases:
        return _importClass(entry)
    return entry


def registeredExclusions(kind: str) -> list[str]:
    """The exclusions the running application registered for one middleware."""
    try:
        from venom.foundation.application import Application

        return list(Application.current().middleware.exclusions.get(kind, []))
    except Exception:  # noqa: BLE001  (outside an application there are none)
        return []
